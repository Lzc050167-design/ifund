"""Local-only Waitress lifecycle, database lock and verified SQLite online backups."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, closing
import datetime
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import threading
import time
import uuid

from app.config import BACKEND_DIR, load_config, runtime_path


def database_path() -> Path:
    """Use the same fixed path as API, CLI and collection workers."""
    load_config()
    return Path(os.getenv('DB_PATH') or BACKEND_DIR / 'data.db').resolve()


@contextmanager
def database_lock(path: Path):
    """A process-owned OS lock follows the database, including across application copies."""
    lock_path = path.with_suffix(path.suffix + '.service.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+b') as handle:
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt  # pylint: disable=import-outside-toplevel
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl  # pylint: disable=import-outside-toplevel,import-error
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('此数据库已有服务运行；请使用 status/stop，勿重复启动') from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=30)


def _check(conn):
    if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        raise ValueError('SQLite 完整性校验失败')


def backup_database(path: Path, directory: Path, reason: str = 'manual') -> Path:
    """Snapshot committed WAL data, verify it, and publish without replacing a valid backup."""
    if not path.is_file():
        raise ValueError('数据库尚未创建')
    if reason not in ('manual', 'daily', 'pre-upgrade', 'pre-restore'):
        raise ValueError('未知备份类型')
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    output = directory / f'{reason}-{stamp}-{uuid.uuid4().hex[:8]}.sqlite'
    scratch = output.with_suffix('.partial')
    try:
        with closing(_readonly(path)) as source, closing(sqlite3.connect(scratch)) as target:
            source.backup(target)
            _check(target)
            version_table = target.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_versions'").fetchone()
            schema_version = (target.execute('SELECT MAX(version) FROM schema_versions').fetchone()[0]
                              if version_table else 0)
        scratch.replace(output)
        metadata = {'created_at': stamp, 'reason': reason, 'source': str(path),
                    'application_version': (BACKEND_DIR.parent / 'VERSION').read_text('utf-8').strip(),
                    'schema_version': schema_version,
                    'sha256': hashlib.sha256(output.read_bytes()).hexdigest(), 'integrity_check': 'ok'}
        output.with_suffix('.json').write_text(json.dumps(metadata, indent=2), 'utf-8')
    finally:
        if scratch.exists():
            scratch.unlink()
    if reason == 'daily':
        for old in sorted(directory.glob('daily-*.sqlite'), reverse=True)[7:]:
            old.unlink()
            old.with_suffix('.json').unlink(missing_ok=True)
    return output


def restore_database(path: Path, backup: Path, directory: Path) -> None:
    """Require stopped service, validate first, and save current data before restoring."""
    if path.resolve() == backup.resolve():
        raise ValueError('恢复源不能是当前数据库')
    with database_lock(path), closing(_readonly(backup)) as source:
        _check(source)
        manifest = backup.with_suffix('.json')
        if manifest.exists():
            expected = json.loads(manifest.read_text('utf-8'))['sha256']
            if hashlib.sha256(backup.read_bytes()).hexdigest() != expected:
                raise ValueError('备份校验值不匹配')
        if path.exists():
            backup_database(path, directory, 'pre-restore')
        with closing(sqlite3.connect(path, timeout=30)) as destination:
            source.backup(destination)
            _check(destination)


class _RedactedFormatter(logging.Formatter):
    def format(self, record):
        text = super().format(record)
        return re.sub(r'(?i)(Bearer\s+|(?:api[_-]?key|secret|token)\s*[=:]\s*)[^\s,;]+', r'\1[redacted]', text)


def _maintenance(server, runtime, instance, path, stop):
    last_day = None
    while not stop.is_set():
        request_path = runtime / 'stop.request'
        if request_path.exists() and request_path.read_text('utf-8').strip() == instance:
            from app.common.task_runner import stop_all_workers  # pylint: disable=import-outside-toplevel
            stop_all_workers()
            server.task_dispatcher.shutdown()
            server.close()
            for channel in list(server._map.values()):  # pylint: disable=protected-access
                channel.close()
            stop.set()
            return
        day = datetime.datetime.now(datetime.timezone.utc).date()
        if day != last_day:
            try:
                backups = runtime.parent / 'backups'
                if not list(backups.glob(f"daily-{day.strftime('%Y%m%d')}*.sqlite")):
                    backup_database(path, backups, 'daily')
                last_day = day
            except (OSError, ValueError, sqlite3.Error):
                logging.exception('Daily backup failed; previous verified backups retained')
        stop.wait(10)


def serve(port: int = 8000) -> None:
    """Run one production instance on loopback; stop requests carry its random identity."""
    # pylint: disable=import-outside-toplevel,too-many-locals
    path = database_path()
    runtime = runtime_path()
    runtime.mkdir(parents=True, exist_ok=True)
    with database_lock(path):
        with socket.socket() as probe:
            try:
                probe.bind(('127.0.0.1', port))
            except OSError as exc:
                raise RuntimeError(f'127.0.0.1:{port} 已被占用，未停止占用它的程序') from exc
        if path.exists():
            backup_database(path, runtime_path().parent / 'backups', 'pre-upgrade')
        handler = RotatingFileHandler(runtime / 'server.log', maxBytes=2_000_000, backupCount=5, encoding='utf-8')
        handler.setFormatter(_RedactedFormatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
        logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
        from app.main import app
        from app.common.task_runner import recover_abandoned, stop_all_workers
        from waitress import create_server
        recover_abandoned()
        server = create_server(app, host='127.0.0.1', port=port, threads=6, channel_timeout=120)
        instance = os.environ.pop('IFUND_START_TOKEN', None) or uuid.uuid4().hex
        record = {'pid': os.getpid(), 'instance': instance, 'executable': sys.executable,
                  'started_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  'url': f'http://127.0.0.1:{port}', 'database': str(path)}
        (runtime / 'stop.request').unlink(missing_ok=True)
        (runtime / 'server.json').write_text(json.dumps(record, indent=2), 'utf-8')
        stop = threading.Event()
        keeper = threading.Thread(target=_maintenance, args=(server, runtime, instance, path, stop), daemon=True)
        keeper.start()
        logging.info('Serving on %s', record['url'])
        try:
            server.run()
        finally:
            stop.set()
            stop_all_workers()
            server.close()
            server.task_dispatcher.shutdown()
            keeper.join(timeout=15)
            (runtime / 'server.json').unlink(missing_ok=True)
            (runtime / 'stop.request').unlink(missing_ok=True)


def stop_supervisor(runtime: Path) -> bool:
    """Stop the identified supervisor and its child without terminating a PID from disk."""
    record_path = runtime / 'supervisor.json'
    try:
        instance = json.loads(record_path.read_text('utf-8'))['instance']
    except FileNotFoundError:
        return False
    path = database_path()
    try:
        with database_lock(path.with_suffix(path.suffix + '.supervisor')):
            # Acquiring the OS lock proves the recorded supervisor is no longer running.
            # Preserve server.json: a manually started or surviving child server may own it.
            record_path.unlink(missing_ok=True)
            stop_path = runtime / 'supervisor.stop'
            if stop_path.exists() and stop_path.read_text('utf-8').strip() == instance:
                stop_path.unlink(missing_ok=True)
            return False
    except RuntimeError:
        pass  # A live supervisor owns the lock; request an acknowledged graceful stop.
    (runtime / 'supervisor.stop').write_text(instance, encoding='utf-8')
    for _ in range(100):
        try:
            if json.loads(record_path.read_text('utf-8')).get('instance') != instance:
                return True
        except FileNotFoundError:
            return True
        time.sleep(.5)
    raise RuntimeError('Supervisor stop was not acknowledged; inspect runtime/supervisor.log')


def main() -> None:
    """Management commands are intentionally local filesystem operations, not API routes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['serve', 'status', 'stop', 'backup', 'restore'])
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--source', type=Path)
    args = parser.parse_args()
    runtime = runtime_path()
    record_path = runtime / 'server.json'
    if args.command == 'serve':
        serve(args.port)
    elif args.command == 'backup':
        print(backup_database(database_path(), runtime_path().parent / 'backups'))
    elif args.command == 'restore':
        if not args.source:
            parser.error('restore 需要 --source 已验证备份路径')
        restore_database(database_path(), args.source, runtime_path().parent / 'backups')
        print('恢复并校验完成；原数据库已备份为 pre-restore')
    elif args.command == 'status':
        print(record_path.read_text('utf-8') if record_path.exists() else '{"status": "stopped"}')
    else:
        if stop_supervisor(runtime) or not record_path.exists():
            print('服务已停止')
            return
        record = json.loads(record_path.read_text('utf-8'))
        (runtime / 'stop.request').write_text(record['instance'], 'utf-8')
        for _ in range(100):
            if not record_path.exists():
                print('服务已停止')
                return
            time.sleep(.5)
        raise RuntimeError('未收到停止确认；请检查 runtime/server.log，未按旧 PID 终止任何进程')


if __name__ == '__main__':
    main()
