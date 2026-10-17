"""Saved target binding and subprocess failure regressions."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from app import db
from app.db.sqlite import SqliteDatabase
from app.db.migrations import migrate
from app.common import task_runner, worker_base
from app.reconcile.crud import portfolios_store


class TargetWorkerTests(unittest.TestCase):
    def setUp(self):
        db._STATE['db'] = SqliteDatabase(':memory:')
        db.init_db((Path(__file__).resolve().parents[1] / 'schema_sqlite.sql').read_text('utf-8'))
        migrate(db.get_db())

    def tearDown(self):
        db.get_db().close()
        db._STATE.clear()

    def test_saving_new_result_does_not_rebind_portfolio(self):
        from app.reconcile.targets import bind_target, resolve_target
        portfolio = portfolios_store.create_portfolio(1, 'test')
        result = {'holdings': [{'code': f'{i:06}', 'name': str(i), 'weight': .2} for i in range(5)]}
        first = db.insert('perpetual_portfolio', {'user_id': 1, 'result_json': json.dumps(result)})
        portfolio = bind_target(portfolio['id'], 1, 'perpetual', first['id'])
        db.insert('perpetual_portfolio', {'user_id': 1, 'result_json': json.dumps(result)})
        items, _, metadata = resolve_target(1, portfolio)
        self.assertEqual(len(items), 5)
        self.assertEqual(metadata['target_id'], first['id'])
        with self.assertRaises(ValueError):
            bind_target(portfolio['id'], 1, 'perpetual', 999)
        self.assertEqual(resolve_target(1, portfolios_store.get_portfolio(portfolio['id'], 1))[2]['target_id'], first['id'])

    def test_cannot_bind_another_users_saved_result(self):
        from app.reconcile.targets import bind_target
        portfolio = portfolios_store.create_portfolio(1, 'test')
        other = db.insert('perpetual_portfolio', {'user_id': 2, 'result_json': '{}'})
        with self.assertRaises(ValueError):
            bind_target(portfolio['id'], 1, 'perpetual', other['id'])

    def test_failed_process_launch_is_not_permanently_running(self):
        with patch('app.common.task_runner.subprocess.Popen', side_effect=OSError('synthetic launch failure')):
            with self.assertRaises(OSError):
                task_runner.launch_worker('missing-worker.py', 'synthetic')
        row = db.select_one('fetch_tasks', {'task_type': 'eq.synthetic'})
        self.assertEqual(row['status'], 'failed')
        self.assertIn('synthetic', row['last_error'])

    def test_explicit_empty_codes_never_mean_all_codes(self):
        db.insert('funds', {'code': '000001', 'name': 'test', 'type': 'test'})
        self.assertEqual(worker_base.resolve_codes([], []), [])
        self.assertEqual(worker_base.resolve_codes(None, []), ['000001'])

    def test_nonfinite_upstream_numbers_rejected(self):
        self.assertIsNone(worker_base.safe_float('inf'))
        self.assertIsNone(worker_base.safe_float('-inf'))
