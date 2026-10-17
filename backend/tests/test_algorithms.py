"""Deterministic numerical regressions; no external market data."""
from __future__ import annotations

from pathlib import Path
import unittest

import numpy as np

from app import db
from app.db.sqlite import SqliteDatabase
from app.perpetual.algo import diversify, replay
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
