"""实际持仓合成引擎：初始化快照(user_holdings) + 交易回放(holding_txns) → 当前持仓。

会计模型（移动平均成本）：
- 快照：用户填市值 + 盈亏，存为 ``market_value`` + ``cost``(=市值−盈亏)。份额基准
  ``base_shares = market_value ÷ 基准日单位净值``，在显式保存日终快照时冻结。
- 交易按 ``trade_date`` 升序回放：买入 ``shares += amount÷nav, cost += amount``；
  卖出 ``avg = cost÷shares, cost -= avg×卖出份额, shares -= 卖出份额``。
- 当前市值 = 合成份额 × 最新单位净值；未实现盈亏 = 当前市值 − 合成成本。
- 无效快照或净值缺失时标记 ``valuation_ok=False``，不生成调仓建议。

输出与旧持仓**同形状**（``fund_code/fund_name/market_value/cost``，供对账与前端复用），
额外带 ``shares/latest_nav/nav_date/pnl/valuation_ok``。
"""
from __future__ import annotations

import datetime
from decimal import Decimal, ROUND_HALF_UP

from app.common.validation import money, number
from app.fund_holdings.crud import holdings_crud
from app.stock_industry.crud import industry_crud

from app.fund_nav.crud import nav_crud
from app.reconcile.crud import holdings_store, txn_store


def _one_holding(code, snap, txns):
    name = snap.get('fund_name') or next((t.get('fund_name') for t in txns if t.get('fund_name')), code)
    result = {'fund_code': code, 'fund_name': name, 'market_value': snap.get('market_value') or 0,
              'cost': snap.get('cost'), 'shares': None, 'latest_nav': None, 'nav_date': None,
              'pnl': None, 'total_invested': None, 'valuation_ok': False}
    try:
        if snap and (not snap.get('snapshot_verified') or not snap.get('base_date')):
            raise ValueError('旧快照日期和份额待校正')
        shares = number(snap.get('base_shares', 0), '快照份额')
        cost_known = not snap or snap.get('cost') is not None
        cost = number(snap.get('cost') or 0, '快照成本')
        invested, realized = cost, Decimal(0)
        for row in txns:
            if snap and row['trade_date'] <= snap['base_date']:
                continue
            units = number(row.get('shares'), '交易份额', positive=True)
            amount = (Decimal(row['amount_minor']) / 100 if row.get('amount_minor') is not None
                      else number(row['amount'], '交易金额', positive=True))
            if row['txn_type'] == 'buy':
                shares += units
                cost += amount
                invested += amount
            else:
                if units > shares + Decimal('0.00000001') or shares <= 0:
                    raise ValueError('历史交易存在超卖，请校正记录')
                basis = cost * units / shares
                realized += amount - basis
                shares -= units
                cost -= basis
        if abs(shares) <= Decimal('0.00000001'):
            result.update(market_value=0, shares=0, cost=0 if cost_known else None,
                          pnl=float(realized.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)) if cost_known else None,
                          total_invested=float(money(invested)) if cost_known else None,
                          valuation_ok=True, stale=False)
            return result
        hit = nav_crud.latest_unit_nav(code)
        if not hit:
            raise ValueError('缺少最新单位净值')
        day, nav = hit
        nav = number(nav, '单位净值', positive=True)
        market_value = shares * nav
        result.update(market_value=float(money(market_value)), shares=float(shares), latest_nav=float(nav),
                      nav_date=day, cost=float(round(cost, 2)) if cost_known else None,
                      pnl=float(round(realized + market_value - cost, 2)) if cost_known else None,
                      total_invested=float(round(invested, 2)) if cost_known else None, valuation_ok=True,
                      stale=(datetime.date.today() - datetime.date.fromisoformat(day)).days > 7)
    except ValueError as exc:
        result['valuation_error'] = str(exc)
    return result


def compute_holdings(pid: int) -> list[dict]:
    """Read-only valuation of explicit snapshots and confirmed transactions."""
    snaps = {row['fund_code']: row for row in holdings_store.list_holdings(pid)}
    grouped = {}
    for row in txn_store.list_txns(pid):
        grouped.setdefault(row['fund_code'], []).append(row)
    codes = sorted(set(snaps) | set(grouped))
    result = [_one_holding(code, snaps.get(code, {}), grouped.get(code, [])) for code in codes]
    return sorted(result, key=lambda row: row['market_value'], reverse=True)


def require_current_valuation(holdings: list[dict]) -> None:
    """Prevent actionable advice based on incomplete or stale valuations."""
    bad = [row['fund_code'] for row in holdings if not row.get('valuation_ok') or row.get('stale')]
    if bad:
        raise ValueError('以下持仓待校正或净值超过七天未更新，暂不生成调仓建议：' + ', '.join(bad))


def penetrate_holdings(pid: int) -> dict | None:
    """实际持仓底层穿透：各基金前十大持仓按市值权重穿透累加，聚合到申万三级行业/个股。

    每只股票占整个组合的比例 = Σ(基金市值权重 × 该股占该基金净值%)。返回
    ``{portfolio_id, total_market_value, visible_position_pct, industries:[{industry,ratio,stock_count}],
    stocks:[{code,name,industry,ratio,fund_count,funds:[{fund,fund_weight,stock_ratio}]}]}``；
    无有效持仓返回 None。CLI 与网页端共用此函数，避免穿透逻辑两处实现。
    """

    holdings = compute_holdings(pid)
    require_current_valuation(holdings)
    holdings = [h for h in holdings if (h.get("market_value") or 0) > 0]
    total_mv = sum(h["market_value"] for h in holdings)
    if total_mv <= 0:
        return None
    ind_idx = industry_crud.industry_index()
    stock_agg: dict[str, dict] = {}
    for h in holdings:
        w = h["market_value"] / total_mv  # 基金市值权重（小数）
        for s in holdings_crud.top_holdings(h["fund_code"], "stock"):
            scode = (s.get("asset_code") or "").strip()
            if not scode:
                continue
            sratio = s.get("hold_ratio") or 0.0  # 占该基金净值 %
            slot = stock_agg.setdefault(scode, {
                "code": scode, "name": s.get("asset_name") or scode,
                "industry": industry_crud.label_of(scode, ind_idx), "ratio": 0.0, "funds": []})
            slot["ratio"] += w * sratio  # 占整个组合 %
            slot["funds"].append({"fund": h["fund_name"], "fund_weight": round(w * 100, 2),
                                  "stock_ratio": round(sratio, 2)})
    stocks = sorted(stock_agg.values(), key=lambda x: x["ratio"], reverse=True)
    for s in stocks:
        s["ratio"] = round(s["ratio"], 3)
        s["fund_count"] = len(s["funds"])
    ind_agg: dict[str, dict] = {}
    for s in stocks:
        slot = ind_agg.setdefault(s["industry"],
                                  {"industry": s["industry"], "ratio": 0.0, "stock_count": 0})
        slot["ratio"] += s["ratio"]
        slot["stock_count"] += 1
    industries = sorted(ind_agg.values(), key=lambda x: x["ratio"], reverse=True)
    for x in industries:
        x["ratio"] = round(x["ratio"], 3)
    return {"portfolio_id": pid, "total_market_value": round(total_mv, 2),
            "visible_position_pct": round(sum(s["ratio"] for s in stocks), 2),
            "industries": industries, "stocks": stocks}
