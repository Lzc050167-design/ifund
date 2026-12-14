#!/usr/bin/env python3
"""东财兜底 worker：校正海外误判 + 补港股行业。

申万体系只含 A 股。本 worker 做两件事：
1. **校正市场**：用 A 股全集（``stock_info_a_code_name``）把「6 位数字但不在全集」的持仓
   （韩股如 005930 三星、或已退市）改判 market=OTHER（归海外/其他）；
2. **补港股**：``stock_hk_company_profile_em`` 取「所属行业」写 em_industry（datacenter 域名，可直连）。

A 股缺口（北交所 920 段 + 个别特钢）不走东财：其个股接口在 push2 域名、常被网络策略拦截，
且北交所在申万体系外。这部分留「未覆盖」，由人工修正处理。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_BACKEND_DIR = os.getenv("IFUND_BACKEND_DIR") or str(Path(__file__).resolve().parents[3])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
os.chdir(_BACKEND_DIR)

# pylint: disable=wrong-import-position
import time

import requests

import akshare as ak  # pylint: disable=import-error

from app import db as database
from app.common import worker_base
from app.common.parent_watch import watch_parent
from app.stock_industry.crud import industry_crud

SLEEP_SEC = 0.6


def _log(msg: str) -> None:
    """worker 子进程 stderr 被父进程 DEVNULL 吞掉，关键诊断信息单独落文件。"""
    path = Path(os.getenv("IFUND_RUNTIME_DIR") or Path(_BACKEND_DIR) / "runtime") / "industry_worker.log"
    path.parent.mkdir(exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"[em] {msg}\n")


def _a_master() -> set[str]:
    """A 股代码全集（用于把误判成 A 股的韩股/退市剔出）；失败返回空集（则不校正）。"""
    try:
        return set(ak.stock_info_a_code_name()["code"].astype(str))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        _log(f"获取 A 股全集失败（本轮跳过市场校正）：{exc}")
        return set()


def _hk_industry(code: str) -> str:
    """港股「所属行业」：东财港股公司资料（宽表单行，取「所属行业」列）。"""
    try:
        frame = ak.stock_hk_company_profile_em(symbol=code)
    except Exception:  # pylint: disable=broad-exception-caught
        return ""
    if frame is None or frame.empty or "所属行业" not in frame.columns:
        return ""
    return str(frame["所属行业"].iloc[0] or "").strip()


def _is_terminated(task_id: int) -> bool:
    task = database.select_one("fetch_tasks", {"id": f"eq.{task_id}"})
    return task is None or task.get("status") != "running"


def _reclassify_overseas(candidates, names) -> int | None:
    """把「6 位数字但不在 A 股全集」的持仓改判海外（韩股/退市）；离线，不计采集进度。"""
    # The disclosure directory contains mainland A shares and listed depositary receipts.
    # Only positive matches are conclusive here. Absences still require the exchange master.
    try:
        response = requests.get("https://www.cninfo.com.cn/new/data/szse_stock.json", timeout=(5, 20))
        response.raise_for_status()
        domestic = {row["code"] for row in response.json()["stockList"] if row["category"] in ("A股", "CDR")}
        candidates = [code for code in candidates if code not in domestic]
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        _log(f"巨潮证券目录不可用，使用交易所名单：{exc}")
    if not candidates:
        return 0
    master = _a_master()
    if not master:
        return None
    moved = 0
    for code in candidates:
        if code not in master:
            industry_crud.upsert_industry(code, names.get(code, ""), market="OTHER")
            moved += 1
    return moved


def run(task_id: int) -> None:
    """先校正海外误判，再补未覆盖港股的行业。"""
    held = industry_crud.held_codes()
    names = industry_crud.held_names()

    candidates = industry_crud.uncovered_held(held, markets=("A",))
    targets = industry_crud.uncovered_held(held, markets=("HK",))
    worker_base.record_progress(task_id, {"target_count": len(targets) + int(bool(candidates))})
    success = fail = current = 0
    errors = []
    if candidates:
        moved = _reclassify_overseas(candidates, names)
        current = 1
        if moved is None:
            fail = 1
            errors.append("A 股名单未能取得，已保留原市场分类")
        else:
            success = 1
            _log(f"校验 A 股名单，改判海外 {moved} 只")
        worker_base.record_progress(task_id, {"current_count": current, "success_count": success,
                                             "fail_count": fail, "last_error": "；".join(errors)})
    terminated = False
    for code in targets:
        current += 1
        industry = _hk_industry(code)
        if industry:
            industry_crud.upsert_industry(
                code, names.get(code, ""), market="HK", em=industry, source="eastmoney")
            success += 1
        else:
            fail += 1
        worker_base.record_progress(task_id, {
            "current_count": current, "success_count": success, "fail_count": fail,
        })
        if _is_terminated(task_id):
            terminated = True
            break
        time.sleep(SLEEP_SEC)
    if not terminated:
        missing_hk = fail - len(errors)
        if missing_hk:
            errors.append(f"有 {missing_hk} 只港股的行业未能取得")
        worker_base.finish_task(task_id, current, fail, "；".join(errors))


if __name__ == "__main__":
    watch_parent()
    _task_id, _, _ = worker_base.parse_args(sys.argv[1:])
    try:
        run(_task_id)
    except Exception as _exc:  # pylint: disable=broad-exception-caught
        _log(f"worker 异常退出：{_exc}")
        worker_base.finish_task(_task_id, 1, 1, f"行业采集失败：{_exc}")
        raise
