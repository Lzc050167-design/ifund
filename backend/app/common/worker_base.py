"""Sequential isolated collection with bounded retry, progress and cooperative cancellation."""
from __future__ import annotations

import argparse
import datetime
import logging
import math
import sys
import time

from app import db as database
from app.config import load_config
from app.common.parent_watch import watch_parent

CONCURRENCY = 1


def safe_float(value):
    """Convert finite upstream numbers only."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_args(argv):
    """None means all; an explicit empty selection means no targets."""
    parser = argparse.ArgumentParser()
    parser.add_argument('task_id', type=int)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--codes', default=None)
    selection.add_argument('--codes-stdin', action='store_true')
    parser.add_argument('--fund-types', default='', dest='fund_types')
    args = parser.parse_args(argv)
    raw = sys.stdin.buffer.read().decode('utf-8') if args.codes_stdin else args.codes
    codes = [code.strip() for code in raw.split(',') if code.strip()] if raw is not None else None
    return args.task_id, codes, [value.strip() for value in args.fund_types.split(',') if value.strip()]


def resolve_codes(codes: list[str] | None, fund_types: list[str]) -> list[str]:
    """Keep empty filtered results distinct from omitted scope."""
    if codes is not None:
        return list(codes)
    params = {'type': f"in.({','.join(fund_types)})"} if fund_types else None
    return [row['code'] for row in database.select('funds', params)]


def _is_terminated(task_id):
    row = database.select_one('fetch_tasks', {'id': f'eq.{task_id}'})
    return not row or row['status'] != 'running'


def _safe_process(process_one, code):
    error = ''
    for attempt in range(3):
        try:
            result = process_one(code) or 'success'
            if result != 'fail':
                return result, ''
            error = f'{code}: 上游采集返回失败，详情见任务日志'
        except Exception as exc:  # pylint: disable=broad-exception-caught
            error = f'{code}: {type(exc).__name__}: {exc}'[:1000]
            logging.exception('Collection failed for %s, attempt %s', code, attempt + 1)
        if attempt < 2:
            time.sleep(attempt + 1)
    return 'fail', error


def run_worker(task_id, codes, fund_types, process_one) -> None:
    """Persist every outcome separately; a restart/termination stops new work."""
    load_config()
    watch_parent()
    targets = resolve_codes(codes, fund_types)
    database.update('fetch_tasks', {'id': task_id, 'status': 'running'}, {'target_count': len(targets)})
    counts = {'success_count': 0, 'fail_count': 0, 'skip_count': 0, 'current_count': 0}
    for code in targets:
        if _is_terminated(task_id):
            return
        status, error = _safe_process(process_one, code)
        counts['current_count'] += 1
        counts[{'success': 'success_count', 'skip': 'skip_count', 'fail': 'fail_count'}[status]] += 1
        fields = counts.copy()
        if error:
            fields['last_error'] = error
        record_progress(task_id, fields)
    finish_task(task_id, counts['current_count'], counts['fail_count'])


def record_progress(task_id, fields):
    """Only live progress extends the supervisor's idle deadline."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    database.update('fetch_tasks', {'id': task_id, 'status': 'running'},
                    {**fields, 'heartbeat_at': now, 'updated_at': now})


def finish_task(task_id, total, failed, detail=''):
    """Preserve cancellation and distinguish partial data from complete success."""
    status = 'finished'
    if failed:
        status = 'failed' if failed >= total else 'partial'
    fields = {'status': status}
    if detail:
        fields['last_error'] = detail
    record_progress(task_id, fields)


def main(process_one) -> None:
    """Worker entrypoint."""
    task_id, codes, fund_types = parse_args(sys.argv[1:])
    run_worker(task_id, codes, fund_types, process_one)
