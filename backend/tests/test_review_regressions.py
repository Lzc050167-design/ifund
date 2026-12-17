"""Independent-review regressions, using synthetic data and the real calculation engines."""
from __future__ import annotations

import datetime
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from app import db
from app.db.migrations import migrate
from app.db.sqlite import SqliteDatabase
from app.historical import backtest, perpetual_backtest
from app.perpetual.api import router as perpetual_router
from app.reconcile.crud import holdings_compute, portfolios_store, txn_store
from cli import holdings, output, trade
import test_security


class GenerationTests(unittest.TestCase):
    def test_real_pipeline_can_publish_stable_input_hash(self):
        universe = [
            dict(code=f'{i + 1:06d}', name=f'fund-{i}', company=f'company-{i // 2}',
                 scale=10, pos=80, sharpe_3y=1, mdd_3y=10, ytd=1, manager='test')
            for i in range(12)
        ]
        rng = np.random.default_rng(312)
        series = {
            fund['code']: [
                ((datetime.date(2023, 1, 1) + datetime.timedelta(days=j)).isoformat(), float(value))
                for j, value in enumerate(np.cumprod(1 + rng.normal(.0003, .01, 1200)))
            ] for fund in universe
        }
        with (
            patch.object(perpetual_router.liquidity, 'snapshot', return_value=({
                'rows': {f['code']: [f['name'], '开放申购', '开放赎回', '', ''] for f in universe},
                'checked': 100}, False)),
            patch.object(perpetual_router.loader, 'load_universe', side_effect=lambda _: [dict(f) for f in universe]),
            patch.object(perpetual_router.loader, 'load_nav_with_basis',
                         side_effect=lambda code, as_of: (series[code], 'synthetic')),
            patch.object(perpetual_router.loader, 'current_tenure_days', return_value=2000),
            patch.object(perpetual_router.loader, 'load_quarter_holdings', return_value={}),
        ):
            result = perpetual_router.build_result()
            again = perpetual_router.build_result()
        self.assertNotIn('error', result)
        self.assertEqual(len(result['holdings']), 10)
        self.assertEqual(result['meta']['data_version'], again['meta']['data_version'])
        json.dumps(result, allow_nan=False)


class AccountingRegressionTests(unittest.TestCase):
    def setUp(self):
        self.database = SqliteDatabase(':memory:')
        db._STATE['db'] = self.database
        self.database.init_db((Path(__file__).resolve().parents[1] / 'schema_sqlite.sql').read_text('utf-8'))
        migrate(self.database)
        self.pid = portfolios_store.create_portfolio(1, 'review')['id']

    def tearDown(self):
        self.database.close()
        db._STATE.clear()

    def _returns(self):
        for day, growth in [('2024-01-01', None), ('2024-01-02', 10), ('2024-01-03', 10)]:
            db.insert('fund_nav', {'fund_code': '000001', 'trade_date': day, 'nav': 1, 'daily_return': growth})
        for day, cumulative in [('2024-01-02', 100), ('2024-01-03', 120)]:
            db.insert('fund_cum_return', {'fund_code': '000001', 'trade_date': day, 'cum_return': cumulative})

    def _backtests(self, buy, sell):
        funds = [{'code': '000001', 'name': 'synthetic', 'weight': 1}]
        pairs = [{'buy': buy, 'sell': sell}]
        with (
            patch.object(backtest, '_fetch_510300_prices', return_value={}),
            patch.object(perpetual_backtest, '_fetch_510300_prices', return_value={}),
            patch.object(backtest, 'screen_at_date', return_value={'funds': funds, 'quarter': '2023Q4', 'stats': {}}),
            patch.object(perpetual_backtest, 'build_result', return_value={'holdings': funds}),
        ):
            return [backtest.run_backtest(pairs), perpetual_backtest.run_perpetual_backtest(pairs)]

    def test_buy_and_sell_use_one_return_index(self):
        self._returns()
        for result in self._backtests('2024-01-02', '2024-01-03'):
            self.assertAlmostEqual(result['trades'][0]['portfolio_return_pct'], 10)
            self.assertIsNone(result['aggregate']['benchmark_total_pct'])
            self.assertIsNone(result['aggregate']['excess_total_pct'])

    def test_missing_or_invalid_return_is_not_a_successful_zero(self):
        self._returns()
        db.insert('fund_cum_return', {'fund_code': '000001', 'trade_date': '2024-01-04', 'cum_return': -100})
        for result in self._backtests('2024-01-03', '2024-01-04'):
            interval = result['trades'][0]
            self.assertIsNone(interval['portfolio_return_pct'])
            self.assertIsNone(interval['funds'][0]['return_pct'])
            self.assertTrue(interval['funds'][0]['reason'])
            self.assertEqual(result['aggregate']['rounds'], 0)
            self.assertIsNone(result['aggregate']['total_return_pct'])

    def _rounding_buy(self):
        for day, nav in [('2024-01-02', 1.1111), ('2024-01-03', 1.2345)]:
            db.insert('fund_nav', {'fund_code': '000002', 'trade_date': day, 'nav': nav})
        return txn_store.add_txn(self.pid, 1, '000002', '', 'buy', '2024-01-02', 100)

    def test_cent_rounded_full_sale_closes_shares_but_extra_cent_is_rejected(self):
        bought = self._rounding_buy()
        with self.assertRaises(ValueError):
            txn_store.add_txn(self.pid, 1, '000002', '', 'sell', '2024-01-03', 111.12)
        sold = txn_store.add_txn(self.pid, 1, '000002', '', 'sell', '2024-01-03', 111.11)
        self.assertAlmostEqual(sold['shares'], bought['shares'])
        value = holdings_compute.compute_holdings(self.pid)[0]
        self.assertEqual(value['shares'], 0)
        self.assertEqual(value['market_value'], 0)
        self.assertEqual(value['pnl'], 11.11)
        # Editing the sale must exclude itself, but still validate later balances.
        edited = txn_store.update_txn(self.pid, sold['id'], amount=111.11)
        self.assertEqual(edited['shares'], sold['shares'])
        with self.assertRaises(ValueError):
            txn_store.update_txn(self.pid, bought['id'], amount=99)

    def test_closed_fund_needs_no_current_nav_but_preserves_realized_pnl(self):
        for day, nav in [('2024-01-02', 1), ('2024-01-03', 2)]:
            db.insert('fund_nav', {'fund_code': '000002', 'trade_date': day, 'nav': nav})
        txn_store.add_txn(self.pid, 1, '000002', '', 'buy', '2024-01-02', 100)
        txn_store.add_txn(self.pid, 1, '000002', '', 'sell', '2024-01-03', 200)
        value = holdings_compute.compute_holdings(self.pid)[0]
        holdings_compute.require_current_valuation([value])
        self.assertEqual(value['shares'], 0)
        self.assertEqual(value['pnl'], 100)

    def test_closed_loss_remains_valid_and_visible(self):
        for day, nav in [('2024-01-02', 2), ('2024-01-03', 1)]:
            db.insert('fund_nav', {'fund_code': '000002', 'trade_date': day, 'nav': nav})
        txn_store.add_txn(self.pid, 1, '000002', '', 'buy', '2024-01-02', 100)
        txn_store.add_txn(self.pid, 1, '000002', '', 'sell', '2024-01-03', 50)
        value = holdings_compute.compute_holdings(self.pid)[0]
        self.assertTrue(value['valuation_ok'], value)
        self.assertEqual(value['pnl'], -50)

    def test_cli_cannot_invent_confirmation_date(self):
        with self.assertRaises(ValueError):
            trade._trade_date(None)


class MigrationTests(unittest.TestCase):
    def test_ambiguous_legacy_target_remains_unbound_and_preserved(self):
        database = SqliteDatabase(':memory:')
        try:
            database.init_db((Path(__file__).resolve().parents[1] / 'schema_sqlite.sql').read_text('utf-8'))
            for uid in (1, 2):
                database.insert('query_presets', {'id': uid, 'user_id': uid, 'name': 'legacy'})
                database.insert('portfolios', {'user_id': uid, 'name': 'legacy', 'preset_id': uid})
            database.insert('perpetual_portfolio', {'user_id': 1, 'result_json': '{}'})
            migrate(database)
            rows = database.select('portfolios', {'order': 'user_id.asc'})
            self.assertEqual(rows[0]['target_kind'], 'none')
            self.assertEqual(rows[0]['preset_id'], 1)
            self.assertEqual(rows[1]['target_kind'], 'preset')
        finally:
            database.close()


class IndustryParityTests(unittest.TestCase):
    setUp = test_security.SecurityTests.setUp
    tearDown = test_security.SecurityTests.tearDown

    def test_industry_only_classification_agrees_between_web_and_cli(self):
        from app.reconcile.api import router
        from app.stock_industry.crud import industry_crud
        uid = db.select_one('users', {'username': 'eq.local-test'})['id']
        portfolio = portfolios_store.create_portfolio(uid, 'industry')
        clusters = [
            {'cluster_id': i, 'name': label, 'funds': [{'code': code, 'name': label}],
             'top_industries': [{'label': label, 'ratio': 10}]}
            for i, label, code in [(1, 'bank', '100001'), (2, 'tech', '100002')]
        ]
        targets = [
            {'cluster_id': c['cluster_id'], 'cluster_name': c['name'], 'weight': .5, 'fund': c['funds'][0]}
            for c in clusters
        ]
        positions = [
            {'fund_code': code, 'fund_name': name, 'market_value': 1000, 'cost': 1000, 'valuation_ok': True}
            for code, name in [('100003', 'alternative'), ('100002', 'tech')]
        ]
        resolved = (targets, clusters, {'target_id': 1, 'target_kind': 'preset'})
        buffer = io.StringIO()
        with (
            patch.object(router, 'resolve_target', return_value=resolved),
            patch('app.reconcile.targets.resolve_target', return_value=resolved),
            patch.object(holdings_compute, 'compute_holdings', return_value=positions),
            patch.object(industry_crud, 'industry_index', return_value={'600001': {'sw_l3': 'bank'}}),
            patch('app.reconcile.algo.classify.holdings_crud.top_holdings',
                  return_value=[{'asset_code': '600001', 'hold_ratio': 10}]),
            patch.object(output, 'JSON_STREAM', buffer),
        ):
            web = self.client.post('/api/reconcile/run', json={'portfolio_id': portfolio['id'], 'band': .05},
                                   headers=self.headers)
            classified = self.client.get(f"/api/reconcile/holdings/clusters?portfolio_id={portfolio['id']}",
                                         headers=self.headers)
            holdings.cmd_rebalance(SimpleNamespace(user=uid, pid=portfolio['id'], cap=None, preset=None,
                band=.05, sell_outside=False, trim_overflow=True, json=True))
        self.assertEqual(web.status_code, 200, web.json)
        cli = json.loads(buffer.getvalue())
        self.assertEqual(web.json['summary'], cli['summary'])
        self.assertEqual(web.json['transfers'], cli['transfers'])
        self.assertEqual(cli['summary']['matched_total'], 2000)
        self.assertEqual(classified.json['map']['100003'], 1)
