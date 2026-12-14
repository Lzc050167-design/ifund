"""Browser API and CLI share one owned portfolio and numerical command contract."""
from __future__ import annotations

import datetime
import io
import json
import unittest

import numpy as np
from types import SimpleNamespace
from unittest.mock import patch

from flask import jsonify
from app import db
from app.reconcile.idempotency import ledger_write
from cli import holdings, output
import test_security


class IntegrationTests(unittest.TestCase):
    setUp = test_security.SecurityTests.setUp
    tearDown = test_security.SecurityTests.tearDown

    def test_registered_user_snapshot_binding_trade_and_cli_agree(self):
        today = datetime.date.today().isoformat()
        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        portfolio = self.client.post('/api/reconcile/portfolios', json={'name': 'integration'},
                                     headers=self.headers).json
        pid = portfolio['id']
        for code in [f'{i:06}' for i in range(1, 6)]:
            db.insert('funds', {'code': code, 'name': 'Synthetic ' + code, 'type': 'test'})
            for day in (yesterday, today):
                db.insert('fund_nav', {'fund_code': code, 'trade_date': day, 'nav': 1})
        snapshot = self.client.post('/api/reconcile/holdings/bulk', json={
            'portfolio_id': pid, 'snapshot_date': yesterday,
            'rows': [{'fund_code': '000001', 'market_value': 1000, 'cost': 800}]}, headers=self.headers)
        self.assertEqual(snapshot.status_code, 200, snapshot.json)
        saved = self.client.post('/api/perpetual/save', json={'result': {'holdings': [
            {'code': f'{i:06}', 'name': 'Synthetic ' + f'{i:06}', 'weight': .2} for i in range(1, 6)]}},
                                 headers=self.headers)
        self.assertEqual(saved.status_code, 200, saved.json)
        binding = self.client.patch(f'/api/reconcile/portfolios/{pid}', json={
            'target_kind': 'perpetual', 'target_id': saved.json['id']}, headers=self.headers)
        self.assertEqual(binding.status_code, 200, binding.json)
        trade = self.client.post('/api/reconcile/txns', json={'portfolio_id': pid, 'kind': 'buy',
            'fund_name': '000002', 'trade_date': today, 'amount': 100}, headers=self.headers)
        self.assertEqual(trade.status_code, 200, trade.json)
        api = self.client.post('/api/reconcile/run', json={'portfolio_id': pid, 'band': .05}, headers=self.headers)
        self.assertEqual(api.status_code, 200, api.json)
        buffer = io.StringIO()
        uid = db.select_one('users', {'username': 'eq.local-test'})['id']
        with patch.object(output, 'JSON_STREAM', buffer):
            holdings.cmd_rebalance(SimpleNamespace(user=uid, pid=pid, cap=None, preset=None,
                band=.05, sell_outside=False, trim_overflow=True, json=True))
        cli = json.loads(buffer.getvalue())
        self.assertEqual(cli['summary'], api.json['summary'])
        self.assertEqual(cli['transfers'], api.json['transfers'])
        self.assertEqual(cli['meta']['target_id'], saved.json['id'])
        self.assertEqual(cli['rows'], [{k: v for k, v in r.items() if k != 'user_funds'} for r in api.json['rows']])

    def test_http_error_response_rolls_back_partial_command(self):
        @ledger_write
        def command():
            db.insert('funds', {'code': '999999', 'name': 'temporary', 'type': 'test'})
            return jsonify({'detail': 'invalid later item'}), 400
        with self.app.test_request_context('/api/reconcile/test', method='POST', json={}):
            with patch('app.preset_access.current_user_id', return_value=1):
                self.assertEqual(command().status_code, 400)
        self.assertIsNone(db.select_one('funds', {'code': 'eq.999999'}))

    def test_latest_saved_target_breaks_timestamp_ties_by_id(self):
        uid = db.select_one('users', {'username': 'eq.local-test'})['id']
        row = {'user_id': uid, 'result_json': '{"holdings":[]}', 'created_at': '2026-01-01 10:00:00'}
        db.insert('perpetual_portfolio', row)
        newer = db.insert('perpetual_portfolio', row)
        self.assertEqual(self.client.get('/api/perpetual/latest', headers=self.headers).json['id'], newer['id'])

    def test_completed_industry_outcome_remains_visible(self):
        task = db.insert('fetch_tasks', {'task_type': 'fetch_sw_industry', 'status': 'partial',
                                         'last_error': 'incomplete'})
        result = self.client.get('/api/stock_industry/task/latest?type=sw', headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json['id'], task['id'])
        self.assertEqual(result.json['last_error'], 'incomplete')

    def test_replay_honors_selected_cutoff_before_later_missing_prices(self):
        from app.perpetual.algo import replay
        series = {'A': [('2024-01-01', 1), ('2024-01-02', 1.1), ('2024-07-01', 1.2)],
                  'B': [('2024-01-01', 1), ('2024-01-02', 1), ('2024-07-01', 1), ('2024-07-02', 1)]}
        with (patch.object(replay.loader, 'load_universe', return_value=[{'code': c} for c in series]),
              patch.object(replay.loader, 'load_nav_series', side_effect=lambda c, *a, **kw: series[c]),
              patch.object(replay.loader, 'current_tenure_days', return_value=5000),
              patch.object(replay.loader, 'load_quarter_holdings', return_value={}),
              patch.object(replay, '_select_at', return_value={'holdings': [{'code':'A','name':'Sample'}]}),
              patch.object(replay, '_weights_at', return_value=np.array([1.0]))):
            result = self.client.post('/api/perpetual/replay', headers=self.headers,
                                      json={'start': '2024-01-01', 'as_of': '2024-07-01'})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json['replay']['curve'][-1]['date'], '2024-07-01')
        self.assertEqual(result.json['buyhold']['curve'][-1]['date'], '2024-07-01')
        self.assertEqual(result.json['meta']['anchors'], ['2024-01-01', '2024-07-01'])
