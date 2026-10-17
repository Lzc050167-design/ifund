"""One target resolver for browser and CLI. Saving a result never changes a binding."""
from __future__ import annotations

import json

from app import db as database, preset_access
from app.common.validation import fund_code, number
from app.perpetual.algo.params import WMAX
from app.reconcile.crud import portfolios_store


def validate_result(result: dict) -> list[dict]:
    """Validate saved holdings before they can become an actionable target."""
    rows = result.get('holdings') if isinstance(result, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError('组合持仓不能为空')
    codes, total = set(), 0.0
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('组合持仓结构无效')
        code = fund_code(row.get('code'))
        weight = float(number(row.get('weight'), '目标权重', positive=True))
        if code in codes or weight > WMAX + 1e-9:
            raise ValueError('组合包含重复代码或单基权重超过上限')
        codes.add(code)
        total += weight
    if abs(total - 1) > 1e-6:
        raise ValueError('目标权重之和必须为 1')
    return rows


def bind_target(pid: int, uid: int, kind: str, target_id: int | None) -> dict:
    """Explicitly bind a portfolio to an owned saved result or a legacy preset."""
    with database.transaction():
        portfolio = portfolios_store.get_portfolio(pid, uid)
        if not portfolio:
            raise ValueError('实盘不存在')
        if kind == 'perpetual':
            row = database.select_one('perpetual_portfolio', {'id': f'eq.{target_id}', 'user_id': f'eq.{uid}'})
            if not row:
                raise ValueError('已保存组合不存在或不属于此用户')
            validate_result(json.loads(row['result_json']))
        elif kind == 'preset':
            if not preset_access.owned_preset(target_id, uid):
                raise ValueError('预设不存在或不属于此用户')
        elif kind != 'none':
            raise ValueError('未知目标来源')
        fields = {'target_kind': kind, 'target_perpetual_id': target_id if kind == 'perpetual' else None,
                  'preset_id': target_id if kind == 'preset' else None}
        database.update('portfolios', {'id': pid, 'user_id': uid}, fields)
        return {**portfolio, **fields}


def resolve_target(uid: int, portfolio: dict, *, preset_override: int | None = None, cap=None):
    # Sequential calculation stages retain named intermediate values for auditability.
    # pylint: disable=too-many-return-statements
    """Return (items, clusters, provenance), or (None, None, a user-facing reason)."""
    if portfolio.get('user_id') != uid:
        raise ValueError('实盘不属于此用户')
    kind = 'preset' if preset_override else portfolio.get('target_kind', 'none')
    if kind == 'perpetual':
        target_id = portfolio.get('target_perpetual_id')
        row = database.select_one('perpetual_portfolio', {'id': f'eq.{target_id}', 'user_id': f'eq.{uid}'})
        if not row:
            return None, None, '绑定的组合已不存在，请重新选择目标'
        result = json.loads(row['result_json'])
        rows = validate_result(result)
        items, clusters = [], []
        for index, holding in enumerate(rows, 1):
            code, name = holding['code'], holding.get('name', holding['code'])
            items.append({'cluster_id': index, 'cluster_name': name, 'weight': holding['weight'],
                          'fund': {'code': code, 'name': name}})
            clusters.append({'cluster_id': index, 'name': name, 'funds': [{'code': code, 'name': name}],
                             'top_industries': []})
        return items, clusters, {'target_kind': kind, 'target_id': target_id, 'as_of': row.get('as_of'),
                                 'saved_at': row.get('created_at'), 'algorithm_version':
                                 result.get('meta', {}).get('algorithm_version', 'legacy_unversioned')}
    if kind == 'preset':
        from app.position.api.router import compute_position  # pylint: disable=import-outside-toplevel
        target_id = preset_override or portfolio.get('preset_id')
        if not preset_access.owned_preset(target_id, uid):
            return None, None, '绑定的预设不存在或不属于此用户'
        snapshot = preset_access.snapshot_items(target_id, uid)
        if not snapshot:
            return None, None, '预设镜像为空，请先保存镜像'
        result, clusters = compute_position(snapshot, cap or portfolio.get('cap') or .18)
        if not result or not result.get('items'):
            return None, None, '预设有效数据不足，无法生成目标'
        return result['items'], clusters, {'target_kind': kind, 'target_id': target_id,
                                          'algorithm_version': 'legacy-position', 'as_of': None, 'saved_at': None}
    return None, None, '请先为此实盘选择并绑定调仓目标'
