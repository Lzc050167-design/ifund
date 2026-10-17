"""Confirmed ledger entries: atomic transfers, cent amounts and chronological share validation."""
from __future__ import annotations

import datetime
import uuid

from app import db as database
from app.common.validation import confirmed_date, fund_code, money, number
from app.fund_nav.crud import nav_crud
from app.reconcile.crud import holdings_store
from app.reconcile.crud.ledger_validation import shares_before, validate_ledger

TABLE = 'holding_txns'


def list_txns(pid: int) -> list[dict]:
    """Return all entries in confirmation date and insertion order."""
    return database.select(TABLE, {'portfolio_id': f'eq.{pid}', 'order': 'trade_date.asc,id.asc'})


def _resolve(code: str, name: str) -> tuple[str, str]:
    code, name = (code or '').strip(), (name or '').strip()
    if not code and name:
        code, name = holdings_store.resolve_by_name(name)
    fund_code(code)
    return code, name or holdings_store._fund_name(code) or code  # pylint: disable=protected-access


def _payload(pid, uid, code, name, txn_type, day, amount, note='', transfer_id=None,
             *, correction=None):
    code, name = _resolve(code, name)
    day = confirmed_date(day)
    amount = money(amount, positive=True)
    snap = database.select_one('user_holdings', {'portfolio_id': f'eq.{pid}', 'fund_code': f'eq.{code}'})
    if snap and snap.get('base_date') and day <= snap['base_date']:
        raise ValueError('此日期已包含在日终快照中，请校正快照或填写快照之后的确认日期')
    if txn_type not in ('buy', 'sell'):
        raise ValueError('交易类型必须是 buy 或 sell')
    hit = nav_crud.unit_nav_on(code, day)
    if not hit or hit[0] != day:
        raise ValueError(f'{code} 缺少 {day} 的单位净值，请核实确认日并同步净值后再记账')
    nav = number(hit[1], '单位净值', positive=True)
    shares = amount / nav
    if txn_type == 'sell':
        before_id, exclude_ids = correction or (None, ())
        balance = shares_before(pid, code, day, before_id, exclude_ids)
        # A cent-denominated amount equal to the entire rounded position is a closeout.
        # Freeze the actual held units; do not weaken oversell validation for other amounts.
        if balance > 0 and money(balance * nav) == amount:
            shares = balance
    return {'portfolio_id': pid, 'user_id': uid, 'fund_code': code, 'fund_name': name,
            'txn_type': txn_type, 'trade_date': day, 'amount': float(amount), 'amount_minor': int(amount * 100),
            'nav': float(nav), 'shares': float(shares), 'transfer_id': transfer_id,
            'note': str(note or ''), 'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat()}



def add_txn(pid: int, uid: int, code: str, name: str, txn_type: str,
            date: str, amount: float, note: str = '', transfer_id: str | None = None) -> dict:
    """Record confirmed units times NAV; external fees are outside this ledger's return model."""
    with database.transaction():
        payload = _payload(pid, uid, code, name, txn_type, date, amount, note, transfer_id)
        snap = database.select_one('user_holdings', {'portfolio_id': f'eq.{pid}',
                                                    'fund_code': f"eq.{payload['fund_code']}"})
        if snap and snap.get('base_date') and date <= snap['base_date']:
            raise ValueError('此日期已包含在日终快照中，请校正快照或填写快照之后的确认日期')
        result = database.insert(TABLE, payload)
        validate_ledger(pid)
        return result


def add_transfer(pid: int, uid: int, from_code: str, from_name: str,
                 to_code: str, to_name: str, date: str, amount: float, note: str = '') -> dict:
    """Save both confirmed legs or neither; same-day transfer assumes zero conversion fee."""
    with database.transaction():
        source, _ = _resolve(from_code, from_name)
        destination, _ = _resolve(to_code, to_name)
        if source == destination:
            raise ValueError('转出和转入基金必须不同')
        tid = uuid.uuid4().hex
        sell = add_txn(pid, uid, source, from_name, 'sell', date, amount, note, tid)
        buy = add_txn(pid, uid, destination, to_name, 'buy', date, amount, note, tid)
        return {'transfer_id': tid, 'sell': sell, 'buy': buy}


def bulk_add_txns(pid: int, uid: int, rows: list[dict]) -> int:
    """Reject the whole batch on any invalid entry; never silently skip input."""
    if not isinstance(rows, list) or not rows:
        raise ValueError('交易列表不能为空')
    with database.transaction():
        for row in rows:
            if not isinstance(row, dict) or row.get('transfer_id'):
                raise ValueError('批量交易须为普通买卖；转仓请使用成对转仓接口')
            add_txn(pid, uid, row.get('fund_code'), row.get('fund_name'), row.get('txn_type'),
                    row.get('trade_date'), row.get('amount'), row.get('note', ''))
    return len(rows)


def update_txn(pid: int, txn_id: int, *, code: str = '', name: str = '',
               txn_type: str | None = None, date: str | None = None,
               amount: float | None = None) -> dict | None:
    """Validate the resulting complete ledger before committing a correction."""
    with database.transaction():
        row = database.select_one(TABLE, {'portfolio_id': f'eq.{pid}', 'id': f'eq.{txn_id}'})
        if row is None:
            return None
        if row.get('transfer_id'):
            raise ValueError('转仓不能单边编辑；请使用成对转仓编辑接口')
        fields = _payload(pid, row['user_id'], code or ('' if name else row['fund_code']), name or row['fund_name'],
                          txn_type or row['txn_type'], date or row['trade_date'],
                          row['amount'] if amount is None else amount, row['note'],
                          correction=(txn_id, (txn_id,)))
        fields.pop('created_at')
        database.update(TABLE, {'portfolio_id': pid, 'id': txn_id}, fields)
        validate_ledger(pid)
        return {**row, **fields}


def update_transfer(pid: int, txn_id: int, from_code: str, from_name: str,
                    to_code: str, to_name: str, date: str, amount: float) -> dict | None:
    """Correct a complete transfer atomically without changing its chronological IDs."""
    with database.transaction():
        entry = database.select_one(TABLE, {'portfolio_id': f'eq.{pid}', 'id': f'eq.{txn_id}'})
        if not entry:
            return None
        if not entry.get('transfer_id'):
            raise ValueError('该记录不是转仓')
        rows = database.select(TABLE, {'portfolio_id': f'eq.{pid}',
                                       'transfer_id': f"eq.{entry['transfer_id']}"})
        if len(rows) != 2 or {row['txn_type'] for row in rows} != {'buy', 'sell'}:
            raise ValueError('转仓记录不完整，请先核对账本')
        result = {'transfer_id': entry['transfer_id']}
        exclude_ids = tuple(row['id'] for row in rows)
        changes = []
        for row in rows:
            code, name = (from_code, from_name) if row['txn_type'] == 'sell' else (to_code, to_name)
            fields = _payload(pid, row['user_id'], code, name, row['txn_type'], date, amount,
                              row['note'], row['transfer_id'], correction=(row['id'], exclude_ids))
            fields.pop('created_at')
            changes.append((row['id'], fields))
            result[row['txn_type']] = {**row, **fields}
        if result['sell']['fund_code'] == result['buy']['fund_code']:
            raise ValueError('转出和转入基金必须不同')
        for row_id, fields in changes:
            database.update(TABLE, {'portfolio_id': pid, 'id': row_id}, fields)
        validate_ledger(pid)
        return result


def delete_txn(pid: int, txn_id: int) -> None:
    """Deleting a transfer leg deletes its pair and validates later balances."""
    delete_txns(pid, [txn_id])


def delete_txns(pid: int, ids: list[int]) -> int:
    """Delete a batch atomically; paired transfers are expanded before deletion."""
    with database.transaction():
        selected = {int(value) for value in ids}
        rows = list_txns(pid)
        pairs = {row['transfer_id'] for row in rows if row['id'] in selected and row.get('transfer_id')}
        selected.update(row['id'] for row in rows if row.get('transfer_id') in pairs)
        count = 0
        for row in rows:
            if row['id'] in selected:
                database.delete(TABLE, {'portfolio_id': pid, 'id': row['id']})
                count += 1
        validate_ledger(pid)
        return count
