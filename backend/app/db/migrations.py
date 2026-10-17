"""Additive SQLite migrations. Unknown failures abort startup instead of being hidden."""
from __future__ import annotations

from .sqlite import SqliteDatabase, _quote_col

SCHEMA_VERSION = 2

ADDITIONS = {
    'fund_ai_analysis': {'prompt_version': 'TEXT', 'data_version': 'TEXT'},
    'portfolios': {'cap': 'REAL DEFAULT 0.18', 'target_kind': "TEXT NOT NULL DEFAULT 'none'",
                   'target_perpetual_id': 'INTEGER'},
    'user_holdings': {'snapshot_verified': 'INTEGER NOT NULL DEFAULT 0', 'snapshot_through_id': 'INTEGER DEFAULT 0'},
    'holding_txns': {'amount_minor': 'INTEGER'},
    'fetch_tasks': {'skip_count': 'INTEGER DEFAULT 0', 'last_error': 'TEXT',
                    'heartbeat_at': 'TEXT', 'log_path': 'TEXT'},
}


def migrate(db: SqliteDatabase) -> None:
    """Upgrade in a single transaction, preserving legacy rows for explicit correction."""
    with db.transaction():
        conn = db._conn()  # pylint: disable=protected-access
        conn.execute('CREATE TABLE IF NOT EXISTS schema_versions(version INTEGER PRIMARY KEY, applied_at TEXT)')
        current = conn.execute('SELECT MAX(version) FROM schema_versions').fetchone()[0] or 0
        if current > SCHEMA_VERSION:
            raise ValueError('数据库版本高于当前程序，拒绝降级启动；请恢复配套版本')
        for table, fields in ADDITIONS.items():
            columns = {row['name'] for row in conn.execute(f'PRAGMA table_info({_quote_col(table)})')}
            for field, definition in fields.items():
                if field not in columns:
                    conn.execute(f'ALTER TABLE {_quote_col(table)} ADD COLUMN {_quote_col(field)} {definition}')
        conn.execute('''CREATE TABLE IF NOT EXISTS request_results (
            user_id INTEGER NOT NULL, request_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
            result_json TEXT NOT NULL, status_code INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now')), PRIMARY KEY(user_id, request_key))''')
        if not conn.execute('SELECT 1 FROM schema_versions WHERE version=1').fetchone():
            conn.execute("""UPDATE portfolios SET target_kind='preset' WHERE preset_id IS NOT NULL
                AND EXISTS (SELECT 1 FROM query_presets q
                            WHERE q.id=portfolios.preset_id AND q.user_id=portfolios.user_id)
                AND NOT EXISTS (SELECT 1 FROM perpetual_portfolio p WHERE p.user_id=portfolios.user_id)""")
            conn.execute("INSERT INTO schema_versions VALUES(1, datetime('now'))")
        conn.execute("INSERT OR IGNORE INTO schema_versions VALUES(?, datetime('now'))", (SCHEMA_VERSION,))
