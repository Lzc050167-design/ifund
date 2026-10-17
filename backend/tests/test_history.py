"""Past decisions must not use future holdings or implicit example trades."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from app.historical import backtest, screen


class HistoricalTests(unittest.TestCase):
    def test_future_quarter_never_substitutes_for_missing_history(self):
        with patch.object(screen, '_available_quarters', return_value=['2025Q4']):
            with self.assertRaises(ValueError):
                screen._resolve_quarter('2024-06-01')

    def test_missing_external_strategy_does_not_return_sample_trades(self):
        with patch.object(backtest.urllib.request, 'urlopen', side_effect=OSError('offline')):
            with self.assertRaises(RuntimeError):
                backtest.fetch_trade_pairs()
