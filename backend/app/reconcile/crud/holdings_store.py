"""Explicit end-of-day snapshots, with exact fund identity and atomic ledger validation."""
from __future__ import annotations

import datetime

from app import db as database
from app.common.validation import confirmed_date, fund_code, money, number
from app.fund_nav.crud import nav_crud
from app.reconcile.crud.ledger_validation import validate_ledger

TABLE = "user_holdings"


def _now() -> str:
    return datetime.datetime.now().isoformat()


def list_holdings(pid: int) -> list[dict]:
    """该实盘全部持仓，按市值降序。"""
    return database.select(TABLE, {
        "portfolio_id": f"eq.{pid}", "order": "market_value.desc",
    })


def _fund_name(code: str) -> str:
    """从 funds 表取基金名（用于录入时未提供名称的兜底）。"""
    row = database.select_one("funds", {"code": f"eq.{code}"})
    return row.get("name", "") if row else ""


def resolve_by_name(name: str) -> tuple[str, str]:
    """Resolve an exact share-class name or a six-digit code; never guess a class."""
    name = (name or "").strip()
    if not name:
        return "", ""
    if len(name) == 6 and name.isascii() and name.isdigit():
        return name, _fund_name(name) or name
    exact = database.select_one("funds", {"name": f"eq.{name}"})
    if exact:
        return exact["code"], exact["name"]
    raise ValueError('基金名称未精确匹配，请输入对应份额类别的六位基金代码')


def _snapshot_fields(code, name, mv, cost, snapshot_date):
    code = fund_code((code or '').strip())
    day = confirmed_date(snapshot_date)
    market_value = money(mv, '快照市值')
    cost = money(cost, '快照成本') if cost is not None else None
    hit = nav_crud.unit_nav_on(code, day)
    if not hit or hit[0] != day:
        raise ValueError(f'{code} 缺少快照日期 {day} 的单位净值，请先同步或更正日期')
    nav = number(hit[1], '单位净值', positive=True)
    return {'fund_code': code, 'fund_name': name or _fund_name(code),
            'market_value': float(market_value), 'cost': float(cost) if cost is not None else None,
            'base_shares': float(market_value / nav), 'base_date': day,
            'snapshot_verified': 1, 'updated_at': _now()}


def upsert_holding(pid: int, uid: int, code: str, name: str, mv: float,
                   cost: float | None = None, *, snapshot_date: str | None = None) -> dict:
    """Save an explicit end-of-day snapshot including all transactions through its date."""
    with database.transaction():
        fields = _snapshot_fields(code, name, mv, cost, snapshot_date)
        existing = database.select_one(TABLE, {'portfolio_id': f'eq.{pid}', 'fund_code': f'eq.{code}'})
        last = database.select_one('holding_txns', {'portfolio_id': f'eq.{pid}', 'order': 'id.desc'})
        fields['snapshot_through_id'] = last['id'] if last else 0
        if existing:
            database.update(TABLE, {'id': existing['id']}, fields)
            result = {**existing, **fields}
        else:
            result = database.insert(TABLE, {'portfolio_id': pid, 'user_id': uid, **fields})
        validate_ledger(pid)
        return result


def bulk_replace(pid: int, uid: int, rows: list[dict]) -> int:
    """Validate the entire import before replacing snapshots; empty import is not a delete action."""
    if not isinstance(rows, list) or not rows:
        raise ValueError('导入列表为空；清空持仓请使用清空操作')
    prepared = []
    codes = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('每条持仓必须是对象')
        code, name = str(row.get('fund_code') or '').strip(), str(row.get('fund_name') or '').strip()
        if not code:
            code, name = resolve_by_name(name)
        if code in codes:
            raise ValueError(f'重复基金代码 {code}')
        codes.add(code)
        prepared.append(_snapshot_fields(code, name, row.get('market_value'), row.get('cost'),
                                         row.get('snapshot_date')))
    with database.transaction():
        database.delete(TABLE, {'portfolio_id': pid})
        for fields in prepared:
            database.insert(TABLE, {'portfolio_id': pid, 'user_id': uid, **fields})
        validate_ledger(pid)
    return len(prepared)


def delete_holding(pid: int, code: str) -> None:
    """删除该实盘的一只持仓。"""
    with database.transaction():
        database.delete(TABLE, {"portfolio_id": pid, "fund_code": fund_code(code)})
        validate_ledger(pid)


def clear_holdings(pid: int) -> None:
    """清空该实盘全部持仓。"""
    with database.transaction():
        database.delete(TABLE, {"portfolio_id": pid})
        validate_ledger(pid)
