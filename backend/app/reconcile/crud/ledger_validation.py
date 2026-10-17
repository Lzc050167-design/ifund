"""Chronological validation shared by snapshot and transaction writes."""
from __future__ import annotations

from decimal import Decimal

from app import db as database
from app.common.validation import number


def shares_before(pid: int, code: str, day: str, before_id: int | None = None,
                  exclude_ids: tuple[int, ...] = ()) -> Decimal:
    """Read the confirmed balance immediately before a new or corrected entry."""
    snap = database.select_one('user_holdings', {'portfolio_id': f'eq.{pid}', 'fund_code': f'eq.{code}'})
    if snap and (not snap.get('snapshot_verified') or snap.get('base_shares') is None):
        raise ValueError(f'{code} 快照日期/份额待校正，请先保存已确认的快照')
    balance = number(snap['base_shares'], '快照份额') if snap else Decimal(0)
    for row in database.select('holding_txns', {'portfolio_id': f'eq.{pid}', 'fund_code': f'eq.{code}',
                                               'order': 'trade_date.asc,id.asc'}):
        if row['id'] in exclude_ids or (snap and row['trade_date'] <= snap['base_date']):
            continue
        if row['trade_date'] > day or (row['trade_date'] == day and before_id is not None and row['id'] >= before_id):
            break
        units = number(row.get('shares'), '交易份额', positive=True)
        balance += units if row['txn_type'] == 'buy' else -units
    return balance


def validate_ledger(pid: int) -> None:
    """Replay every balance, including transactions after a retroactive edit."""
    snaps = {row['fund_code']: row for row in database.select('user_holdings', {'portfolio_id': f'eq.{pid}'})}
    balances = {}
    for row in database.select('holding_txns', {'portfolio_id': f'eq.{pid}', 'order': 'trade_date.asc,id.asc'}):
        code = row['fund_code']
        snap = snaps.get(code)
        if snap:
            if not snap.get('snapshot_verified') or snap.get('base_shares') is None:
                raise ValueError(f'{code} 快照日期/份额待校正，请先保存已确认的快照')
            if row['trade_date'] <= snap['base_date']:
                continue
        if code not in balances:
            balances[code] = number(snap['base_shares'], '快照份额') if snap else Decimal(0)
        shares = number(row.get('shares'), '交易份额', positive=True)
        balances[code] += shares if row['txn_type'] == 'buy' else -shares
        if balances[code] < Decimal('-0.00000001'):
            raise ValueError(f"{code} 在 {row['trade_date']} 卖出份额超过持有份额")
