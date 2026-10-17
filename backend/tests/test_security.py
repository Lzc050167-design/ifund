"""Authenticated routes and synthetic process handles only."""
from __future__ import annotations

import os
from pathlib import Path
import unittest
from unittest.mock import patch

from app import db
from app.db.sqlite import SqliteDatabase


class SecurityTests(unittest.TestCase):
    def setUp(self):
        os.environ['SECRET_KEY'] = 'test-only-secret-' * 4
        self.database = SqliteDatabase(':memory:')
        db._STATE['db'] = self.database
        self.database.init_db((Path(__file__).resolve().parents[1] / 'schema_sqlite.sql').read_text('utf-8'))
        from app.main import create_app
        self.app = create_app()
        self.client = self.app.test_client()
        self.client.post('/api/auth/register', json={'username': 'local-test', 'password': 'long-password-123'})
        response = self.client.post('/api/auth/login', json={'username': 'local-test', 'password': 'long-password-123'})
        self.headers = {'Authorization': 'Bearer ' + response.json['access_token']}

    def tearDown(self):
        self.database.close()
        db._STATE.clear()

    def test_bare_pid_endpoint_never_calls_process_termination(self):
        with patch('app.common.task_runner.terminate_by_pid', create=True) as terminate:
            for module in ('fund_detail', 'fund_holdings', 'fund_nav', 'stock_industry'):
                response = self.client.post(f'/api/{module}/terminate', json={'pid': 123456})
                self.assertEqual(response.status_code, 401)
                response = self.client.post(f'/api/{module}/terminate', json={'pid': 123456}, headers=self.headers)
                self.assertEqual(response.status_code, 410)
            terminate.assert_not_called()

    def test_task_cannot_be_cancelled_through_unrelated_module(self):
        row = db.insert('fetch_tasks', {'task_type': 'fetch_fund_nav', 'status': 'running'})
        with patch('app.common.task_runner.terminate_task') as terminate:
            response = self.client.post(f"/api/fund_detail/task/{row['id']}/terminate", headers=self.headers)
            self.assertEqual(response.status_code, 404)
            terminate.assert_not_called()
        with patch('app.common.task_runner.terminate_task') as terminate:
            response = self.client.post(f"/api/fund_manager/task/{row['id']}/terminate", headers=self.headers)
            self.assertEqual(response.status_code, 404)
            terminate.assert_not_called()

    def test_pat_revokes_derived_jwt_immediately(self):
        pat = self.client.post('/api/auth/tokens', json={'name': 'test'}, headers=self.headers).json
        token = self.client.post('/api/auth/token/exchange', headers={'Authorization': 'Bearer ' + pat['token']}).json
        derived = {'Authorization': 'Bearer ' + token['access_token']}
        self.assertEqual(self.client.get('/api/auth/me', headers=derived).status_code, 200)
        self.client.delete(f"/api/auth/tokens/{pat['id']}", headers=self.headers)
        self.assertEqual(self.client.get('/api/auth/me', headers=derived).status_code, 401)
        self.assertEqual(self.client.get('/api/auth/me', headers=self.headers).status_code, 200)

    def test_empty_filtered_selection_does_not_launch_all(self):
        with patch('app.common.task_runner.launch_worker') as launch:
            response = self.client.post('/api/fund_nav/sync?keyword=does-not-exist', headers=self.headers)
            self.assertEqual(response.status_code, 400)
            launch.assert_not_called()

    def test_prompt_reset_removes_override(self):
        from app.ai_analyze.service import get_prompt, reset_prompt, set_prompt
        set_prompt('test_prompt', 'override')
        reset_prompt('test_prompt')
        self.assertEqual(get_prompt('test_prompt', 'default'), 'default')

    def test_retried_trade_is_idempotent_and_changed_payload_rejected(self):
        user = db.select_one('users', {'username': 'eq.local-test'})
        portfolio = self.client.post('/api/reconcile/portfolios', json={'name': 'test'}, headers=self.headers).json
        db.insert('funds', {'code': '000001', 'name': 'test', 'type': 'test'})
        db.insert('fund_nav', {'fund_code': '000001', 'trade_date': '2024-01-02', 'nav': 1})
        payload = {'portfolio_id': portfolio['id'], 'kind': 'buy', 'fund_code': '000001',
                   'trade_date': '2024-01-02', 'amount': 100}
        headers = {**self.headers, 'Idempotency-Key': 'synthetic-retry-001'}
        first = self.client.post('/api/reconcile/txns', json=payload, headers=headers)
        second = self.client.post('/api/reconcile/txns', json=payload, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.json, first.json)
        self.assertEqual(db.count('holding_txns', {'user_id': f"eq.{user['id']}"}), 1)
        third = self.client.post('/api/reconcile/txns', json={**payload, 'amount': 200}, headers=headers)
        self.assertEqual(third.status_code, 409)
