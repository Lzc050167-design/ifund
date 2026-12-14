"""Saved target binding and subprocess failure regressions."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import requests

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

    def test_detail_connection_failure_surfaces_source_before_optional_requests(self):
        from app.fund_detail.fetch import worker
        with (patch.object(worker.ak, 'fund_individual_basic_info_xq', side_effect=ConnectionError('offline')),
              patch.object(worker.ak, 'fund_individual_achievement_xq') as optional,
              patch.object(worker.ak, 'fund_individual_analysis_xq'),
              patch.object(worker.ak, 'fund_individual_detail_hold_xq')):
            with self.assertRaisesRegex((RuntimeError, ValueError), '雪球'):
                worker._process_one('001171')
            optional.assert_not_called()

    def test_holdings_network_failure_is_not_a_successful_refresh(self):
        from app.fund_holdings.fetch import worker
        with patch('requests.get', side_effect=requests.ConnectionError('offline')):
            with self.assertRaises((requests.ConnectionError, RuntimeError, ValueError)):
                worker._process_one('001171')

    def test_empty_bond_disclosure_does_not_discard_valid_stock_data(self):
        from app.fund_holdings.fetch import worker
        stock = """<div class="boxitem"><h4>2026年3季度股票投资明细</h4><table><tr>
            <th>股票代码</th><th>股票名称</th><th>占净值 比例</th><th>持仓市值 （万元）</th></tr>
            <tr><td>000001</td><td>样本</td><td>4.25%</td><td>1,200</td></tr></table></div>"""

        def upstream(_url, *, params, **_kwargs):
            html = stock if params['type'] == 'jjcc' and str(params['year']) == '2026' else ''
            payload = 'var apidata=' + json.dumps({'content': html}) + ';'
            return Mock(content=payload.encode('utf8'), text=payload, status_code=200)

        import datetime
        with (patch('requests.get', side_effect=upstream), patch.object(worker.datetime, 'date') as date):
            date.today.return_value = datetime.datetime(2026, 12, 4)
            self.assertEqual(worker._process_one('001171'), 'success')
        rows = db.select('fund_holdings', {'fund_code': 'eq.001171'})
        self.assertEqual([(r['quarter'], r['asset_code'], r['hold_ratio'], r['hold_market_value']) for r in rows],
                         [('2026Q3', '000001', 4.25, 1200)])

    def test_industry_progress_refreshes_heartbeat_and_reports_failures(self):
        from app.stock_industry.fetch import sw_worker
        task = db.insert('fetch_tasks', {'task_type': 'fetch_sw_industry', 'status': 'running',
                                         'heartbeat_at': '2000-01-01T00:00:00+00:00'})
        items = [('801001', 'example', 'parent')]
        with (patch.object(sw_worker, '_directory', return_value=items),
              patch.object(sw_worker, '_fetch_cons', return_value=None), patch.object(sw_worker, 'SLEEP_SEC', 0)):
            sw_worker.run(task['id'], [])
        row = db.select_one('fetch_tasks', {'id': task['id']})
        self.assertGreater(row['heartbeat_at'], task['heartbeat_at'])
        self.assertEqual(row['status'], 'failed')
        self.assertTrue(row['last_error'])

    def test_all_funds_collection_requires_a_catalogue(self):
        from app.common import task_support
        from werkzeug.datastructures import MultiDict
        with self.assertRaisesRegex(ValueError, '同步基金名单'):
            task_support.resolve_targets(MultiDict())

    def test_worker_logs_follow_instance_runtime(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as runtime:
            with (patch.dict(os.environ, IFUND_RUNTIME_DIR=runtime),
                  patch('app.common.task_runner.subprocess.Popen', side_effect=OSError('fixture')),
                  self.assertRaises(OSError)):
                task_runner.launch_worker('fixture.py', 'log-routing')
            task = db.select_one('fetch_tasks', {'task_type': 'eq.log-routing'})
            self.assertEqual(Path(task['log_path']).parent, Path(runtime) / 'tasks')

    def test_new_industry_directory_populates_three_levels_and_leading_zero_code(self):
        from app.stock_industry.fetch import sw_worker
        fragment = """<a><div class="lg-industries-item-chinese-title">850111.SI</div>
          <div class="lg-industries-item-number">种子(8)<span class="parent-industry-name">[种植业]</span></div></a>"""
        def serve(url, **_kwargs):
            if 'level=3' in url:
                return Mock(text=fragment)
            if 'level=2' in url:
                return Mock(text=fragment.replace('种植业', '农林牧渔').replace('种子', '种植业'))
            return Mock(text='<table><tr><th>股票代码</th><th>股票简称</th></tr><tr><td>000001</td><td>样本</td></tr></table>')

        task = db.insert('fetch_tasks', {'task_type': 'fetch_sw_industry', 'status': 'running'})
        with patch('requests.get', side_effect=serve), patch.object(sw_worker, 'SLEEP_SEC', 0):
            sw_worker.run(task['id'], ['850111.SI'])
        row = db.select_one('stock_industry', {'stock_code': 'eq.000001'})
        self.assertIsNotNone(row)
        self.assertEqual((row['sw_l1'], row['sw_l2'], row['sw_l3']), ('农林牧渔', '种植业', '种子'))

    def test_failed_market_reference_does_not_hide_successful_hk_update(self):
        from app.stock_industry.fetch import em_worker
        for code in ('600001', '00700'):
            db.insert('fund_holdings', {'fund_code': '001171', 'quarter':'2026Q3', 'holding_type':'stock',
                                         'asset_code':code, 'asset_name':'样本'})
        task = db.insert('fetch_tasks', {'task_type':'fetch_em_industry', 'status':'running'})
        with (patch('requests.get', side_effect=requests.ConnectionError('offline')),
              patch.object(em_worker.ak, 'stock_info_a_code_name', side_effect=ConnectionError('offline')),
              patch.object(em_worker, '_hk_industry', return_value='科技'), patch.object(em_worker, 'SLEEP_SEC', 0),
              patch.object(em_worker, '_log')):
            em_worker.run(task['id'])
        row = db.select_one('fetch_tasks', {'id': task['id']})
        self.assertEqual(row['status'], 'partial')
        self.assertIn('A 股', row['last_error'])
        self.assertEqual(db.select_one('stock_industry', {'stock_code':'eq.00700'})['em_industry'], '科技')
        self.assertIsNone(db.select_one('stock_industry', {'stock_code':'eq.600001'}))

    def test_disclosure_market_listing_can_confirm_domestic_holdings(self):
        from app.stock_industry.fetch import em_worker
        reply = Mock()
        reply.json.return_value = {'stockList': [{'code':'000001','category':'A股'},
                                                  {'code':'689009','category':'CDR'}]}
        with (patch('requests.get', return_value=reply), patch.object(em_worker, '_a_master', return_value=set()),
              patch.object(em_worker, '_log')):
            self.assertEqual(em_worker._reclassify_overseas(['000001','689009'], {}), 0)
            self.assertIsNone(em_worker._reclassify_overseas(['000001','005930'], {}))
        self.assertEqual(db.count('stock_industry'), 0)
