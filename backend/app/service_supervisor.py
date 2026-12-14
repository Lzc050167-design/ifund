"""Bounded service recovery with an authenticated, graceful stop during startup or backoff."""
from __future__ import annotations

import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from app.local_service import database_lock, database_path, runtime_path


def _record(path: Path) -> dict:
    try:
        return json.loads(path.read_text('utf-8'))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _requested(path: Path, instance: str) -> bool:
    try:
        return path.read_text('utf-8').strip() == instance
    except FileNotFoundError:
        return False


def _remove_record(path: Path, instance: str) -> None:
    if _record(path).get('instance') == instance:
        path.unlink(missing_ok=True)


def _forward_stop(runtime: Path, instance: str) -> None:
    if _record(runtime / 'server.json').get('instance') == instance:
        (runtime / 'stop.request').write_text(instance, encoding='utf-8')


def _run_children(runtime: Path, instance: str, port: int, retries: int, delay: float) -> None:
    stop_path = runtime / 'supervisor.stop'
    command = [sys.executable, '-X', 'utf8', '-m', 'app.local_service', 'serve', '--port', str(port)]
    environment = {**os.environ, 'IFUND_START_TOKEN': instance}
    for attempt in range(retries + 1):
        if _requested(stop_path, instance):
            return
        with (runtime / 'supervisor-child.log').open('ab') as output, subprocess.Popen(
            command, cwd=Path(__file__).resolve().parents[1], env=environment,
            stdout=output, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        ) as child:
            while child.poll() is None:
                if _requested(stop_path, instance):
                    _forward_stop(runtime, instance)
                time.sleep(.25)
            exit_code = child.returncode
        _remove_record(runtime / 'server.json', instance)
        if exit_code == 0 or _requested(stop_path, instance):
            return
        logging.warning('Service exited with code %s; restart %s/%s', exit_code, attempt + 1, retries)
        if attempt == retries:
            raise RuntimeError('Service restart limit reached; inspect runtime/supervisor-child.log')
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if _requested(stop_path, instance):
                return
            time.sleep(min(.25, max(0, deadline - time.monotonic())))


def supervise(port: int = 8000, retries: int = 3, delay: float = 60) -> None:
    """Own one supervisor per database and retry abnormal child exits a bounded number of times."""
    path = database_path()
    runtime = runtime_path()
    runtime.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(runtime / 'supervisor.log', maxBytes=1_000_000, backupCount=2, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    with database_lock(path.with_suffix(path.suffix + '.supervisor')):
        # A manually started service must not acquire an unexpected second recovery owner.
        with database_lock(path):
            pass
        instance = uuid.uuid4().hex
        record_path = runtime / 'supervisor.json'
        temporary = record_path.with_suffix('.new')
        temporary.write_text(json.dumps({'pid': os.getpid(), 'instance': instance}), encoding='utf-8')
        temporary.replace(record_path)
        logging.info('Supervising local service on port %s; retries=%s interval=%ss', port, retries, delay)
        try:
            _run_children(runtime, instance, port, retries, delay)
        finally:
            _remove_record(record_path, instance)
            _remove_record(runtime / 'server.json', instance)
            for name in ('supervisor.stop', 'stop.request'):
                candidate = runtime / name
                if _requested(candidate, instance):
                    candidate.unlink(missing_ok=True)
            logging.info('Supervisor stopped')


def main() -> None:
    """Task Scheduler entry point; normal manual stops return success."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    supervise(args.port)


if __name__ == '__main__':
    main()
