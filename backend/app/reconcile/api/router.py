"""实盘对账蓝图：实盘 CRUD + 持仓 CRUD + 对账计算。全部按 user_id 隔离。

一个用户可有多个实盘（自己的 + 代管他人的）。
链路：选实盘 → 实盘的持仓 + 显式绑定的目标版本→
``reconcile`` 按标的对齐算每笔加/减/建/清金额。持仓持久化；现金/缓冲带走请求体不落库。
"""
from __future__ import annotations

from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required

from app import preset_access
from app.reconcile.algo import classify
from app.stock_industry.crud import industry_crud
from app.reconcile.targets import bind_target, resolve_target
from app.reconcile.idempotency import ledger_write
from app.reconcile.algo import reconcile as recon_algo
from app.reconcile.crud import holdings_compute, holdings_store, portfolios_store, txn_store

bp = Blueprint("reconcile", __name__, url_prefix="/api/reconcile")

BAND_MIN, BAND_MAX = 0.0, 0.10


def _clamp(val, lo, hi, default):
    try:
        v = float(val)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, v))


def _resolve_portfolio(uid: int):
    """从 query/body 取 portfolio_id 并校验归属；缺省则用默认实盘。

    返回 ``(portfolio, error)``：error 为 ``(payload, status)`` 或 None。
    """
    pid = request.args.get("portfolio_id")
    if pid is None:
        body = request.get_json(silent=True) or {}
        pid = body.get("portfolio_id")
    if pid is None:
        return portfolios_store.ensure_default(uid), None
    pf = portfolios_store.get_portfolio(int(pid), uid)
    if not pf:
        return None, ({"detail": "portfolio not found"}, 404)
    return pf, None


# ── 实盘账户 CRUD ──────────────────────────────────────────────

@bp.get("/portfolios")
@jwt_required()
def list_portfolios():
    """列出当前用户的全部实盘（保证至少有一个默认实盘）。"""
    uid = preset_access.current_user_id()
    portfolios_store.ensure_default(uid)
    return jsonify({"items": portfolios_store.list_portfolios(uid)})


@bp.post("/portfolios")
@jwt_required()
@ledger_write
def create_portfolio():
    """新建实盘。body: ``{name, preset_id?}``。"""
    uid = preset_access.current_user_id()
    body = request.get_json(silent=True) or {}
    pf = portfolios_store.create_portfolio(uid, body.get("name", ""), body.get("preset_id"))
    return jsonify(pf)


@bp.patch("/portfolios/<int:pid>")
@jwt_required()
@ledger_write
def update_portfolio(pid: int):
    """改名 / 关联预设 / 均衡强度。body: ``{name?, preset_id?, cap?}``（含 preset_id 键即更新，可置空取消关联）。"""
    uid = preset_access.current_user_id()
    body = request.get_json(silent=True) or {}
    set_preset = "preset_id" in body
    cap = body.get("cap")
    try:
        cap = float(cap) if cap is not None else None
    except (TypeError, ValueError) as exc:
        raise ValueError('行业上限必须是有效数字') from exc
    pf = portfolios_store.update_portfolio(
        pid, uid, name=body.get("name"),
        preset_id=body.get("preset_id"), set_preset=set_preset,
        cap=cap,
    )
    if not pf:
        return jsonify({"detail": "portfolio not found"}), 404
    if 'target_kind' in body:
        pf = bind_target(pid, uid, body['target_kind'], body.get('target_id'))
    elif set_preset:
        pf = bind_target(pid, uid, 'preset' if body.get('preset_id') else 'none', body.get('preset_id'))
    return jsonify(pf)


@bp.delete("/portfolios/<int:pid>")
@jwt_required()
@ledger_write
def delete_portfolio(pid: int):
    """删除实盘及其持仓。"""
    uid = preset_access.current_user_id()
    if not portfolios_store.delete_portfolio(pid, uid):
        return jsonify({"detail": "portfolio not found"}), 404
    return jsonify({"ok": True})


# ── 持仓 CRUD（按 portfolio_id 隔离）──────────────────────────

@bp.get("/holdings")
@jwt_required()
def get_holdings():
    """列出某实盘的**实际持仓**（快照 + 交易合成）。query: ``?portfolio_id=``（缺省用默认实盘）。"""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    return jsonify({"portfolio_id": pf["id"], "items": holdings_compute.compute_holdings(pf["id"])})


@bp.get("/holdings/snapshot")
@jwt_required()
def get_snapshot():
    """列出某实盘的**初始化快照**原始行（供快照编辑用）。query: ``?portfolio_id=``。"""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    return jsonify({"portfolio_id": pf["id"], "items": holdings_store.list_holdings(pf["id"])})


@bp.get("/holdings/clusters")
@jwt_required()
def get_holdings_clusters():
    """实际持仓基金 → 所属赛道映射（基于显式绑定的目标）。query: ``?portfolio_id=``。

    返回 ``{has_target, map: {fund_code: cluster_id|null}, clusters: {cluster_id: {seq, label, target_fund}}}``。
    归类与调仓/CLI 共用代码、主体名、行业相似度规则，失败的 map 值为 null（赛道外）。
    """

    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status

    target_items, clusters, _meta = resolve_target(uid, pf)
    if target_items is None:
        return jsonify({"has_target": False, "map": {}, "clusters": {}})

    code2cid = classify.build_code_to_cluster(clusters)
    name2cid = classify.build_name_index(clusters)
    vectors = classify.cluster_vectors(clusters)
    industries = industry_crud.industry_index()
    clusters_out: dict[str, dict] = {}
    for seq, it in enumerate(target_items, start=1):
        cid = it["cluster_id"]
        fund = it["fund"]
        clusters_out[str(cid)] = {
            "seq": seq,
            "label": it["cluster_name"],
            "industries": [],
            "target_fund": {"code": fund["code"], "name": fund["name"]},
        }

    out: dict[str, int | None] = {}
    for h in holdings_compute.compute_holdings(pf["id"]):
        code = h.get("fund_code", "")
        name = h.get("fund_name", "")
        cid, _match, _similarity = classify.classify_fund(code, name, code2cid, name2cid, vectors, industries)
        out[code] = cid if str(cid) in clusters_out else None
    return jsonify({"has_target": True, "map": out, "clusters": clusters_out})


@bp.get("/holdings/penetration")
@jwt_required()
def get_holdings_penetration():
    """实际持仓底层穿透（按市值权重穿透到申万三级行业/个股）。query: ``?portfolio_id=``。

    返回 ``{portfolio_id, total_market_value, visible_position_pct, industries, stocks}``；
    无有效持仓时各列表为空。与 CLI ``holdings penetration`` 共用 holdings_compute.penetrate_holdings。
    """
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    data = holdings_compute.penetrate_holdings(pf["id"])
    if data is None:
        return jsonify({"portfolio_id": pf["id"], "total_market_value": 0,
                        "visible_position_pct": 0, "industries": [], "stocks": []})
    return jsonify(data)


@bp.post("/holdings")
@jwt_required()
@ledger_write
def upsert_holding():
    """新增/更新一只快照持仓。body: ``{portfolio_id?, fund_code, fund_name?, market_value, cost?}``。"""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    body = request.get_json(silent=True) or {}
    code = str(body.get("fund_code") or "").strip()
    name = str(body.get("fund_name") or "").strip()
    if not code and name:   # 只给名称时反查代码（与交易记录录入一致，便于 App 复制名称）
        code, name = holdings_store.resolve_by_name(name)
    if not code:
        return jsonify({"detail": "fund_code or fund_name required"}), 400
    try:
        mv = float(body.get("market_value") or 0)
    except (TypeError, ValueError):
        return jsonify({"detail": "market_value invalid"}), 400
    cost = body.get("cost")
    try:
        cost = float(cost) if cost is not None and cost != "" else None
    except (TypeError, ValueError) as exc:
        raise ValueError('快照成本必须是有效数字') from exc
    row = holdings_store.upsert_holding(pf["id"], uid, code, name, mv, cost, snapshot_date=body.get("snapshot_date"))
    return jsonify(row)


@bp.post("/holdings/bulk")
@jwt_required()
@ledger_write
def bulk_holdings():
    """全量替换某实盘持仓。body: ``{portfolio_id?, rows:[{fund_code, market_value, fund_name?, cost?}]}``。"""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    body = request.get_json(silent=True) or {}
    rows = body.get("rows") or []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('持仓列表必须是对象数组')
    rows = [{**row, 'snapshot_date': row.get('snapshot_date') or body.get('snapshot_date')} for row in rows]
    count = holdings_store.bulk_replace(pf["id"], uid, rows)
    return jsonify({"count": count})


@bp.delete("/holdings/<code>")
@jwt_required()
@ledger_write
def delete_holding(code: str):
    """删除一只持仓。query: ``?portfolio_id=``。"""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    holdings_store.delete_holding(pf["id"], code)
    return jsonify({"ok": True})


@bp.delete("/holdings")
@jwt_required()
@ledger_write
def clear_holdings():
    """清空某实盘全部持仓。query: ``?portfolio_id=``。"""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    holdings_store.clear_holdings(pf["id"])
    return jsonify({"ok": True})


# ── 交易记录 CRUD（按 portfolio_id 隔离）──────────────────────

@bp.get("/txns")
@jwt_required()
def get_txns():
    """列出某实盘的交易记录（按交易日升序）。query: ``?portfolio_id=``。"""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    return jsonify({"portfolio_id": pf["id"], "items": txn_store.list_txns(pf["id"])})


@bp.post("/txns")
@jwt_required()
@ledger_write
def add_txn():
    # Sequential calculation stages retain named intermediate values for auditability.
    # pylint: disable=too-many-return-statements
    """记一笔交易。body: ``{portfolio_id?, kind, trade_date, amount, ...}``。

    ``kind=buy/sell``：``{fund_code|fund_name, trade_date, amount}``；
    ``kind=transfer``：``{from_code|from_name, to_code|to_name, trade_date, amount}``。
    落账时锁定当日单位净值并折算份额。
    """
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    body = request.get_json(silent=True) or {}
    kind = body.get("kind") or body.get("txn_type")
    date = str(body.get("trade_date") or "").strip()
    if not date:
        return jsonify({"detail": "trade_date required"}), 400
    try:
        amount = float(body.get("amount") or 0)
    except (TypeError, ValueError):
        return jsonify({"detail": "amount invalid"}), 400
    if amount <= 0:
        return jsonify({"detail": "amount must be positive"}), 400
    note = body.get("note", "")
    try:
        if kind == "transfer":
            res = txn_store.add_transfer(
                pf["id"], uid, body.get("from_code", ""), body.get("from_name", ""),
                body.get("to_code", ""), body.get("to_name", ""), date, amount, note)
            return jsonify(res)
        if kind in ("buy", "sell"):
            row = txn_store.add_txn(pf["id"], uid, body.get("fund_code", ""),
                                    body.get("fund_name", ""), kind, date, amount, note)
            return jsonify(row)
    except ValueError as e:
        return jsonify({"detail": str(e)}), 400
    return jsonify({"detail": f"bad kind: {kind}"}), 400


@bp.patch("/txns/<int:txn_id>")
@jwt_required()
@ledger_write
def update_txn(txn_id: int):
    """修改一条交易记录（买入/卖出）。body: ``{portfolio_id?, kind?, fund_code/fund_name?, trade_date?, amount?}``。

    改了金额/日期/基金会按新交易日重新锁定单位净值并折算份额。
    """
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    body = request.get_json(silent=True) or {}
    amount = body.get("amount")
    if amount is not None:
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            return jsonify({"detail": "amount invalid"}), 400
        if amount <= 0:
            return jsonify({"detail": "amount must be positive"}), 400
    try:
        row = txn_store.update_txn(
            pf["id"], txn_id,
            code=body.get("fund_code", ""), name=body.get("fund_name", ""),
            txn_type=body.get("kind") or body.get("txn_type"),
            date=(str(body.get("trade_date")).strip() if body.get("trade_date") else None),
            amount=amount)
    except ValueError as e:
        return jsonify({"detail": str(e)}), 400
    if row is None:
        return jsonify({"detail": "txn not found"}), 404
    return jsonify(row)


@bp.patch("/txns/transfers/<int:txn_id>")
@jwt_required()
@ledger_write
def update_transfer(txn_id: int):
    """Atomically correct both legs of an owned transfer."""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    body = request.get_json(silent=True) or {}
    result = txn_store.update_transfer(pf['id'], txn_id, body.get('from_code', ''), body.get('from_name', ''),
                                       body.get('to_code', ''), body.get('to_name', ''),
                                       body.get('trade_date'), body.get('amount'))
    if result is None:
        return jsonify({'detail': 'txn not found'}), 404
    return jsonify(result)


@bp.delete("/txns/<int:txn_id>")
@jwt_required()
@ledger_write
def delete_txn(txn_id: int):
    """删除一条交易记录。query: ``?portfolio_id=``。"""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    txn_store.delete_txn(pf["id"], txn_id)
    return jsonify({"ok": True})


@bp.post("/txns/bulk-delete")
@jwt_required()
@ledger_write
def bulk_delete_txns():
    """批量删除交易记录。body: ``{portfolio_id?, ids:[...]}``。"""
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    body = request.get_json(silent=True) or {}
    count = txn_store.delete_txns(pf["id"], body.get("ids") or [])
    return jsonify({"count": count})


@bp.post("/txns/from-rebalance")
@jwt_required()
@ledger_write
def txns_from_rebalance():
    """把一次对账的转仓建议批量落成交易记录。

    body: ``{portfolio_id?, trade_date?, transfers:[{from_code,from_name,to_code,to_name,amount}]}``。
    每条转仓拆成「源卖出 + 目标买入」两条共享 transfer_id；trade_date 必须填写实际确认日。
    """
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status
    body = request.get_json(silent=True) or {}
    date = str(body.get("trade_date") or "").strip()
    if not date:
        raise ValueError('请填写实际确认日期；调仓建议不能自动当作已成交记录')
    transfers = body.get("transfers") or []
    if not transfers:
        raise ValueError('待记账列表不能为空')
    saved = 0
    for t in transfers:
        try:
            amount = float(t.get("amount") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("交易金额无效") from exc
        if amount <= 0:
            raise ValueError("交易金额必须大于零")
        from_code = str(t.get("from_code") or "").strip()
        to_code = str(t.get("to_code") or "").strip()
        if from_code and to_code:
            txn_store.add_transfer(pf["id"], uid, from_code, t.get("from_name", ""),
                                   to_code, t.get("to_name", ""), date, amount,
                                   note="对账批量落账")
            saved += 1
        elif to_code:  # 纯加仓
            txn_store.add_txn(pf["id"], uid, to_code, t.get("to_name", ""),
                              "buy", date, amount, note="对账批量落账")
            saved += 1
        elif from_code:  # 纯减仓
            txn_store.add_txn(pf["id"], uid, from_code, t.get("from_name", ""),
                              "sell", date, amount, note="对账批量落账")
            saved += 1
        else:
            raise ValueError("转仓缺少基金代码")
    return jsonify({"count": saved, "trade_date": date})


@bp.post("/run")
@jwt_required()
def run():
    """对账。body: ``{portfolio_id, band?, sell_outside?, trim_overflow?}``。

    目标权重取自此实盘显式绑定的目标版本。两个正交开关覆盖四类操作意图；
    现金由系统反推（"加满还差多少"）。返回 ``{rows, summary, meta, transfers}``。
    """
    uid = preset_access.current_user_id()
    pf, error = _resolve_portfolio(uid)
    if error:
        payload, status = error
        return jsonify(payload), status

    body = request.get_json(silent=True) or {}

    target_items, clusters, target_meta = resolve_target(uid, pf)
    if target_items is None:
        return jsonify({"rows": None, "reason": target_meta})

    holdings = holdings_compute.compute_holdings(pf["id"])
    if not holdings:
        return jsonify({"rows": None, "reason": "该实盘尚未录入任何持仓，请先在上方录入"})

    holdings_compute.require_current_valuation(holdings)
    band = _clamp(body.get("band"), BAND_MIN, BAND_MAX, recon_algo.DEFAULT_BAND)
    sell_outside = bool(body.get("sell_outside"))
    trim_overflow = body.get("trim_overflow")
    trim_overflow = True if trim_overflow is None else bool(trim_overflow)

    ind_idx = industry_crud.industry_index()
    recon = recon_algo.reconcile(target_items, holdings, clusters, ind_idx,
                                 band=band, sell_outside=sell_outside, trim_overflow=trim_overflow)
    recon["meta"].update(target_meta)
    recon["meta"]["perpetual_as_of"] = target_meta.get("as_of")
    recon["meta"]["perpetual_saved_at"] = target_meta.get("saved_at")
    return jsonify(recon)
