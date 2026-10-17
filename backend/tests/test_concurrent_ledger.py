"""Two simultaneous writes must serialize against the same SQLite balance."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import threading
import unittest
import uuid

from app import db
from app.db.migrations import migrate
from app.db.sqlite import SqliteDatabase
from app.reconcile.crud import portfolios_store, txn_store


class ConcurrentLedgerTests(unittest.TestCase):
    def test_two_sales_cannot_spend_the_same_units(self):
        root = Path(__file__).parent / '.scratch' / uuid.uuid4().hex
        root.mkdir(parents=True)
        database = SqliteDatabase(str(root / 'concurrent.db'))
        db._STATE['db'] = database
        try:
            database.init_db((Path(__file__).resolve().parents[1] / 'schema_sqlite.sql').read_text('utf-8'))
            migrate(database)
            pid = portfolios_store.create_portfolio(1, 'concurrent')['id']
            db.insert('fund_nav', {'fund_code': '000001', 'trade_date': '2024-01-02', 'nav': 1})
            txn_store.add_txn(pid, 1, '000001', '', 'buy', '2024-01-02', 100)
            barrier = threading.Barrier(2)

            def sell():
                try:
                    barrier.wait(timeout=5)
                    txn_store.add_txn(pid, 1, '000001', '', 'sell', '2024-01-02', 60)
                    return 'saved'
                except ValueError:
                    return 'rejected'
                finally:
                    database.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(lambda _: sell(), range(2)))
            self.assertEqual(sorted(outcomes), ['rejected', 'saved'])
            self.assertEqual(len(txn_store.list_txns(pid)), 2)
        finally:
            database.close()
            db._STATE.clear()
            assert root.resolve().is_relative_to((Path(__file__).parent / '.scratch').resolve())
            shutil.rmtree(root)
