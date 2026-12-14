"""Local subprocess supervision. Cancellation only uses handles created by this process."""
from __future__ import annotations

from contextlib import nullcontext
import datetime
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from app import db as database
from app.config import BACKEND_DIR, load_config, runtime_path
from app.common.network import collection_environment

_processes: dict[int, subprocess.Popen] = {}
_guard = threading.RLock()


def get_local_ip() -> str:
    """Local-only service has no remote executor protocol."""
    return '127.0.0.1'


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _supervise(task_id, process):
    started = time.monotonic()
    while process.poll() is None:
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            row = database.select_one('fetch_tasks', {'id': f'eq.{task_id}'})
            heartbeat = row.get('heartbeat_at') if row else None
            idle = ((datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(heartbeat))
                    .total_seconds()) if heartbeat else time.monotonic() - started
            if not row or row['status'] != 'running' or idle > 300:
                terminate_task(task_id)
                if row and row['status'] == 'running':
                    database.update('fetch_tasks', {'id': task_id, 'status': 'running'},
                                    {'status': 'failed', 'last_error': '采集超过 300 秒无进展，已停止', 'updated_at': _now()})
                break
    database.update('fetch_tasks', {'id': task_id, 'status': 'running'},
                    {'status': 'failed', 'last_error': f'worker 提前退出，退出码 {process.returncode}', 'updated_at': _now()})
    with _guard:
        _processes.pop(task_id, None)
    database.get_db().close()


def launch_worker(worker_script, task_type, *, extra_args=None, python_exe=None, env=None, stderr=None,
                  input_text=None) -> int:
    """Create task, capture logs, start a hidden worker and supervise its lifetime."""
    load_config()
    logs = runtime_path() / 'tasks'
    logs.mkdir(parents=True, exist_ok=True)
    task = database.insert('fetch_tasks', {'task_type': task_type, 'status': 'running',
                                         'executor_ip': get_local_ip(), 'heartbeat_at': _now()})
    task_id = task['id']
    log_path = logs / f'task-{task_id}.log'
    command = [python_exe or sys.executable, str(Path(worker_script).resolve()), str(task_id), *(extra_args or [])]
    environment = {**collection_environment(), **(env or {}), 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
                   'IFUND_PARENT_PID': str(os.getpid())}
    try:
        # The child inherits a seekable handle so even large selections bypass the Windows argv limit.
        source = nullcontext(subprocess.DEVNULL) if input_text is None else tempfile.TemporaryFile()
        with source as stdin, log_path.open('ab') as log:
            if input_text is not None:
                stdin.write(input_text.encode('utf-8'))
                stdin.seek(0)
            process = subprocess.Popen(  # pylint: disable=consider-using-with
                command, cwd=BACKEND_DIR, env=environment, stdin=stdin,
                stdout=log, stderr=stderr if stderr is not None else subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        with _guard:
            _processes[task_id] = process
        database.update('fetch_tasks', {'id': task_id},
                        {'executor_thread': str(process.pid), 'log_path': str(log_path)})
        threading.Thread(target=_supervise, args=(task_id, process), daemon=True).start()
        return task_id
    except OSError as exc:
        database.update('fetch_tasks', {'id': task_id}, {'status': 'failed', 'last_error': str(exc)[:1000],
                                                       'log_path': str(log_path), 'updated_at': _now()})
        raise


def terminate_task(task_id: int) -> None:
    """Stop our own live handle; never trust a PID read back from the database."""
    with _guard:
        process = _processes.get(task_id)
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    except OSError:
        logging.exception('Could not terminate owned worker %s', task_id)


def recover_abandoned() -> int:
    """Mark pre-restart tasks interrupted; stale PIDs are never signalled."""
    rows = database.select('fetch_tasks', {'status': 'eq.running'})
    count = 0
    for row in rows:
        if row['id'] not in _processes:
            database.update('fetch_tasks', {'id': row['id'], 'status': 'running'},
                            {'status': 'interrupted', 'last_error': '服务已重启，请手动重试此任务', 'updated_at': _now()})
            count += 1
    return count


def stop_all_workers() -> None:
    """Graceful service shutdown cancels only its own registered child handles."""
    with _guard:
        owned = list(_processes)
    for task_id in owned:
        database.update('fetch_tasks', {'id': task_id, 'status': 'running'},
                        {'status': 'interrupted', 'last_error': '服务停止，采集已中断', 'updated_at': _now()})
        terminate_task(task_id)
