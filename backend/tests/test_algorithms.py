"""Deterministic numerical regressions; no external market data."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import unittest

import numpy as np

from app import db
from app.db.sqlite import SqliteDatabase
from app.perpetual.algo import diversify, loader, pipeline, replay
from app.perpetual.algo.params import MIN_NAV_DAYS
from app.perpetual.api.router import build_result
from app.fund_nav.crud import nav_crud


class WeightTests(unittest.TestCase):
    def test_low_volatility_fund_never_breaks_weight_cap(self):
        x = np.arange(600)
        returns = np.array([np.sin(x * (i + 1) * .1) * (.0001 if i == 0 else .01) for i in range(10)])
        weights = diversify.risk_parity(returns, .2)
        self.assertTrue(np.all(np.isfinite(weights)))
        self.assertAlmostEqual(weights.sum(), 1, places=9)
        self.assertLessEqual(float(weights.max()), .200000001)
        self.assertGreaterEqual(float(weights.min()), 0)

    def test_negative_correlation_and_zero_variance_are_finite(self):
        x = np.sin(np.arange(100)) * .01
        for returns in [np.array([x, -x, x * .5, -x * .2, x * 2]), np.zeros((5, 120))]:
            weights = diversify.risk_parity(returns, .3)
            self.assertTrue(np.isfinite(weights).all())
            self.assertAlmostEqual(weights.sum(), 1, places=9)
            self.assertLessEqual(weights.max(), .300000001)

    def test_impossible_cap_and_bad_data_rejected(self):
        with self.assertRaises(ValueError):
            diversify.risk_parity(np.zeros((3, 120)), .2)
        with self.assertRaises(ValueError):
            diversify.risk_parity(np.full((5, 120), np.nan), .3)


class ReturnSeriesTests(unittest.TestCase):
    def setUp(self):
        db._STATE['db'] = SqliteDatabase(':memory:')
        db.init_db((Path(__file__).resolve().parents[1] / 'schema_sqlite.sql').read_text('utf-8'))

    def tearDown(self):
        db.get_db().close()
        db._STATE.clear()

    def test_dividend_is_not_a_unit_nav_loss_or_mixed_basis_jump(self):
        for day, unit, cumulative, growth in [('2024-01-02', 2, 2, None),
                                               ('2024-01-03', 1, None, 0),
                                               ('2024-01-04', 1.1, 2.1, 10)]:
            db.insert('fund_nav', {'fund_code': '000001', 'trade_date': day, 'nav': unit,
                                  'acc_nav': cumulative, 'daily_return': growth})
        values = nav_crud.recent_series('000001')
        self.assertEqual(len(values), 3)
        self.assertAlmostEqual(values[1] / values[0], 1)
        self.assertAlmostEqual(values[2] / values[1], 1.1)

    def test_future_invalid_return_cannot_change_past_series(self):
        for day, value in [('2024-01-02', 10), ('2024-01-03', 20), ('2024-01-04', -100)]:
            db.insert('fund_cum_return', {'fund_code': '000001', 'trade_date': day, 'cum_return': value})
        values, _ = nav_crud.return_series('000001', as_of='2024-01-03')
        self.assertEqual(values, [('2024-01-02', 1.1), ('2024-01-03', 1.2)])

    def test_perpetual_selects_daily_chain_when_cumulative_history_is_too_short(self):
        code = '000001'
        days = [(date(2021, 1, 1) + timedelta(days=i)).isoformat() for i in range(MIN_NAV_DAYS)]
        db.insert('fund_details', {'fund_code': code, 'fund_name': 'Sample', 'fund_type': '股票型', 'scale': 10})
        db.batch_insert('fund_nav', [{'fund_code': code, 'trade_date': day, 'daily_return': 0.1} for day in days])
        db.batch_insert('fund_cum_return', [{'fund_code': code, 'trade_date': day, 'cum_return': 10}
                                           for day in (days[0], days[1])])

        series = loader.load_nav_series(code, days[-1])
        self.assertEqual(len(series), MIN_NAV_DAYS)
        self.assertAlmostEqual(series[-1][1], 1.001 ** (MIN_NAV_DAYS - 1))
        [basis] = build_result([code], as_of=days[-1])['meta']['data_basis']
        self.assertEqual(basis['return_source'], 'provider_daily_growth_chain')
        self.assertEqual(basis['nav_date'], days[-1])
        self.assertEqual(nav_crud.return_series(code, as_of=days[-1])[1], 'provider_cumulative_return')

        db.batch_insert('fund_cum_return', [{'fund_code': code, 'trade_date': day, 'cum_return': 10}
                                           for day in days[2:]])
        [basis] = build_result([code], as_of=days[-1])['meta']['data_basis']
        self.assertEqual(basis['return_source'], 'provider_daily_growth_chain')

        db.update('fund_nav', {'fund_code': code, 'trade_date': days[-1]}, {'daily_return': None})
        [basis] = build_result([code], as_of=days[-1])['meta']['data_basis']
        self.assertEqual(basis['return_source'], 'provider_cumulative_return')

    def test_perpetual_rejects_sparse_cumulative_chart_with_enough_points(self):
        days = [(date(2021, 1, 1) + timedelta(days=2 * i)).isoformat() for i in range(MIN_NAV_DAYS)]
        db.batch_insert('fund_cum_return', [{'fund_code': '000001', 'trade_date': day, 'cum_return': 10}
                                           for day in days])
        self.assertEqual(loader.load_nav_series('000001', days[-1]), [])

    def test_perpetual_reports_funds_below_the_600_record_gate(self):
        dates = [(date(2023, 7, 1) + timedelta(days=i)).isoformat() for i in range(600)]
        funds = [{'code': code} for code in ('passes', 'short', 'new-manager')]
        nav = [(day, 1) for day in dates]
        result = pipeline.run(funds, {'passes': nav, 'short': nav[:-1], 'new-manager': nav},
                              {'passes': 1095, 'short': 1095, 'new-manager': 1094}, {})
        self.assertIn('过门 1', result['error'])
        self.assertIn('记录不足 600 条 1 只', result['error'])
        self.assertIn('任期不足 1095 天 1 只', result['error'])


class ReplayTests(unittest.TestCase):
    def test_boundary_returns_preserved_and_trade_executes_after_signal(self):
        prices = {'A': [('2024-01-01', 1), ('2024-01-02', 1.1), ('2024-01-03', 1.21), ('2024-01-04', 1.331)]}
        schedules = [{'signal_date': '2023-12-31', 'codes': ['A'], 'weights': [1]},
                     {'signal_date': '2024-01-02', 'codes': ['A'], 'weights': [1]}]
        curve, events = replay.simulate(prices, schedules, '2024-01-01', '2024-01-04')
        self.assertAlmostEqual(curve[-1][1], 1.331)
        self.assertEqual([e['execution_date'] for e in events], ['2024-01-01', '2024-01-03'])

    def test_failed_selection_keeps_previous_holdings(self):
        prices = {'A': [('2024-01-01', 1), ('2024-01-02', 1.1), ('2024-01-03', 1.21)]}
        schedules = [{'signal_date': '2023-12-31', 'codes': ['A'], 'weights': [1]},
                     {'signal_date': '2024-01-01', 'error': 'insufficient history'}]
        curve, _ = replay.simulate(prices, schedules, '2024-01-01', '2024-01-03')
        self.assertAlmostEqual(curve[-1][1], 1.21)

    def test_missing_held_price_is_reported_not_silently_redistributed(self):
        prices = {'A': [('2024-01-01', 1), ('2024-01-03', 1.2)],
                  'B': [('2024-01-01', 1), ('2024-01-02', 1), ('2024-01-03', 1)]}
        schedules = [{'signal_date': '2023-12-31', 'codes': ['A'], 'weights': [1]}]
        with self.assertRaises(ValueError):
            replay.simulate(prices, schedules, '2024-01-01', '2024-01-03')
