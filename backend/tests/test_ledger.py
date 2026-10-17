"""Ledger regressions: exact confirmation dates, atomic writes and read-only valuation."""
from __future__ import annotations

from pathlib import Path
import unittest

from app import db
from app.db.sqlite import SqliteDatabase
from app.reconcile.crud import holdings_compute, holdings_store, portfolios_store, txn_store


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.database = SqliteDatabase(':memory:')
        db._STATE['db'] = self.database
        db.init_db((Path(__file__).resolve().parents[1] / 'schema_sqlite.sql').read_text('utf-8'))
        from app.db.migrations import migrate
        migrate(self.database)
        self.pid = portfolios_store.create_portfolio(1, 'synthetic')['id']
        for code in ('000001', '000002'):
            db.insert('funds', {'code': code, 'name': code, 'type': 'test'})
            for day, nav in [('2024-01-02', 1), ('2024-01-04', 2)]:
                db.insert('fund_nav', {'fund_code': code, 'trade_date': day, 'nav': nav})

    def tearDown(self):
        self.database.close()
        db._STATE.clear()

    def buy(self, amount=100, date='2024-01-02'):
        return txn_store.add_txn(self.pid, 1, '000001', '', 'buy', date, amount)

    def test_invalid_numbers_dates_and_missing_exact_nav_rejected(self):
        for amount, day in [(float('nan'), '2024-01-02'), (float('inf'), '2024-01-02'),
                            (-1, '2024-01-02'), (0, '2024-01-02'),
                            (10, '2024-02-30'), (10, '2024-01-03')]:
            with self.subTest(amount=amount, day=day), self.assertRaises(ValueError):
                self.buy(amount, day)
        self.assertEqual(txn_store.list_txns(self.pid), [])

    def test_transfer_failure_rolls_back_both_sides(self):
        self.buy()
        with self.assertRaises(ValueError):
            txn_store.add_transfer(self.pid, 1, '000001', '', '', '', '2024-01-02', 20)
        self.assertEqual(len(txn_store.list_txns(self.pid)), 1)

    def test_oversell_and_retroactive_edits_rejected(self):
        purchase = self.buy()
        sale = txn_store.add_txn(self.pid, 1, '000001', '', 'sell', '2024-01-04', 150)
        with self.assertRaises(ValueError):
            txn_store.add_txn(self.pid, 1, '000001', '', 'sell', '2024-01-04', 51)
        with self.assertRaises(ValueError):
            txn_store.update_txn(self.pid, purchase['id'], amount=50)
        with self.assertRaises(ValueError):
            txn_store.delete_txn(self.pid, purchase['id'])
        self.assertEqual(len(txn_store.list_txns(self.pid)), 2)
        self.assertEqual(txn_store.list_txns(self.pid)[1]['id'], sale['id'])

    def test_transfer_delete_is_paired_and_single_leg_edit_rejected(self):
        self.buy()
        transfer = txn_store.add_transfer(self.pid, 1, '000001', '', '000002', '', '2024-01-02', 20)
        with self.assertRaises(ValueError):
            txn_store.update_txn(self.pid, transfer['sell']['id'], amount=10)
        txn_store.delete_txn(self.pid, transfer['buy']['id'])
        self.assertEqual(len(txn_store.list_txns(self.pid)), 1)

    def test_invalid_bulk_does_not_erase_snapshot(self):
        db.insert('user_holdings', {'portfolio_id': self.pid, 'user_id': 1, 'fund_code': '000001',
                                   'market_value': 100})
        with self.assertRaises(ValueError):
            holdings_store.bulk_replace(self.pid, 1, [{'fund_code': '000002', 'market_value': 'invalid'}])
        self.assertEqual(holdings_store.list_holdings(self.pid)[0]['market_value'], 100)

    def test_snapshot_is_explicit_and_read_only_and_includes_prior_transactions(self):
        self.buy()
        holdings_store.upsert_holding(self.pid, 1, '000001', '', 200, 100, snapshot_date='2024-01-04')
        before = holdings_store.list_holdings(self.pid)
        result = holdings_compute.compute_holdings(self.pid)
        self.assertEqual(result[0]['shares'], 100)
        self.assertEqual(result[0]['market_value'], 200)
        self.assertEqual(holdings_store.list_holdings(self.pid), before)

    def test_legacy_snapshot_not_silently_assumed_current(self):
        db.insert('user_holdings', {'portfolio_id': self.pid, 'user_id': 1, 'fund_code': '000001',
                                   'market_value': 100})
        result = holdings_compute.compute_holdings(self.pid)[0]
        self.assertFalse(result['valuation_ok'])
        self.assertIsNone(holdings_store.list_holdings(self.pid)[0]['base_shares'])

    def test_portfolio_deletion_removes_ledger(self):
        self.buy()
        portfolios_store.delete_portfolio(self.pid, 1)
        self.assertEqual(txn_store.list_txns(self.pid), [])

    def test_transfer_edit_is_atomic_and_preserves_pair_ids(self):
        self.buy()
        pair = txn_store.add_transfer(self.pid, 1, '000001', '', '000002', '', '2024-01-02', 20)
        result = txn_store.update_transfer(self.pid, pair['sell']['id'], '000001', '', '000002', '',
                                          '2024-01-02', 30)
        self.assertEqual(result['sell']['id'], pair['sell']['id'])
        self.assertEqual(result['buy']['amount'], 30)
        before = txn_store.list_txns(self.pid)
        with self.assertRaises(ValueError):
            txn_store.update_transfer(self.pid, pair['sell']['id'], '000001', '', '000002', '',
                                      '2024-01-02', 101)
        self.assertEqual(txn_store.list_txns(self.pid), before)

    def test_snapshot_removal_cannot_create_oversell(self):
        holdings_store.upsert_holding(self.pid, 1, '000001', '', 100, snapshot_date='2024-01-02')
        txn_store.add_txn(self.pid, 1, '000001', '', 'sell', '2024-01-04', 100)
        for operation in (lambda: holdings_store.delete_holding(self.pid, '000001'),
                          lambda: holdings_store.clear_holdings(self.pid)):
            with self.assertRaises(ValueError):
                operation()
            self.assertEqual(len(holdings_store.list_holdings(self.pid)), 1)

    def test_fund_name_field_accepts_code_and_edits_resolve_new_name(self):
        purchase = txn_store.add_txn(self.pid, 1, '', '000001', 'buy', '2024-01-02', 100)
        edited = txn_store.update_txn(self.pid, purchase['id'], name='000002')
        self.assertEqual(edited['fund_code'], '000002')
