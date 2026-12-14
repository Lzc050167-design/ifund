#!/usr/bin/env python3
"""申万三级行业映射 worker：遍历 336 个三级行业（legulegu），逐行业拉成分股。

legulegu 对高频连续请求限流严重，故本 worker 串行 + 限速 + 退避重试，并支持**续采**：
已采到记录的三级行业整体跳过，重跑只补未采/失败的行业（配合页面可分批慢采）。
成分股的申万一/二级由 ``sw_index_third_info`` 的「上级行业」链回溯得到。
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
from io import StringIO

from bs4 import BeautifulSoup
import pandas as pd  # pylint: disable=import-error
import requests  # pylint: disable=import-error

from app import db as database
from app.common import worker_base
from app.common.parent_watch import watch_parent
from app.stock_industry.crud import industry_crud

SLEEP_SEC = 2.0          # 行业间隔，规避 legulegu 限流
RETRY = 3
HDR = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"}


def _get_html(url):
    for attempt in range(RETRY):
        try:
            response = requests.get(url, headers=HDR, timeout=(5, 20))
            response.raise_for_status()
            return response.text
        except requests.RequestException:
            if attempt == RETRY - 1:
                raise
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("未取得行业数据")


def _directory(level):
    url = f"https://legulegu.com/stockdata/sw-industry-overview/items?level={level}"
    soup = BeautifulSoup(_get_html(url), "lxml")
    rows = []
    for link in soup.select("a"):
        code = link.select_one(".lg-industries-item-chinese-title")
        name = link.select_one(".lg-industries-item-number")
        parent = link.select_one(".parent-industry-name")
        if code and name and parent:
            rows.append((code.get_text(strip=True), name.get_text(strip=True).split("(")[0],
                         parent.get_text(strip=True).strip("[]")))
    if not rows:
        raise ValueError(f"申万{level}级目录为空，请检查上游数据")
    return rows


def _fetch_cons(industry_code: str):
    url = f"https://legulegu.com/stockdata/index-composition?industryCode={industry_code}"
    try:
        frame = pd.read_html(StringIO(_get_html(url)), converters={"股票代码": str})[0]
        if not frame.empty and {"股票代码", "股票简称"}.issubset(frame.columns):
            return frame
    except (requests.RequestException, ValueError, IndexError) as exc:
        _log(f"{industry_code} 成分获取失败：{exc}")
    return None


def _log(msg: str) -> None:
    """worker 子进程 stderr 被父进程 DEVNULL 吞掉，关键诊断信息单独落文件。"""
    path = Path(os.getenv("IFUND_RUNTIME_DIR") or Path(_BACKEND_DIR) / "runtime") / "industry_worker.log"
    path.parent.mkdir(exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"[sw] {msg}\n")


def _is_terminated(task_id: int) -> bool:
    task = database.select_one("fetch_tasks", {"id": f"eq.{task_id}"})
    return task is None or task.get("status") != "running"


def _save_cons(frame, sw_chain) -> None:
    """把一个行业的成分股写入映射表（保留东财字段、跳过人工修正）。"""
    for raw_code, raw_name in zip(frame["股票代码"], frame["股票简称"]):
        code = str(raw_code).split(".", maxsplit=1)[0].strip()
        if not code:
            continue
        industry_crud.upsert_industry(
            code, str(raw_name).strip(),
            market=industry_crud.classify_market(code), sw=sw_chain, source="legulegu",
        )


def run(task_id: int, only_codes: list[str]) -> None:
    """主循环：遍历三级行业，续采跳过已采行业，持续更新任务进度，支持协作式终止。

    顶层捕获所有异常：失败时落日志并把任务置 terminated，避免卡在 running / 0/0。
    """
    try:
        targets = _directory(3)
        l2_to_l1 = {name: parent for _, name, parent in _directory(2)}
    except Exception as exc:  # pylint: disable=broad-exception-caught
        _log(f"获取申万三级目录失败（legulegu 不可达？）：{exc}")
        worker_base.finish_task(task_id, 1, 1, f"申万行业目录请求失败：{exc}")
        return

    if only_codes:
        wanted = set(only_codes)
        targets = [t for t in targets if t[0] in wanted]
    worker_base.record_progress(task_id, {"target_count": len(targets)})

    if not targets:
        worker_base.finish_task(task_id, 1, 1, "申万目录没有匹配的行业代码")
        return
    covered = industry_crud.sw_covered_l3()
    success = fail = current = 0
    terminated = False
    for icode, l3name, l2name in targets:
        current += 1
        if l3name in covered:                       # 续采：已采行业整体跳过
            success += 1
        else:
            frame = _fetch_cons(icode)
            if frame is None:
                fail += 1
            else:
                with database.transaction():
                    _save_cons(frame, (l2_to_l1.get(l2name, ""), l2name, l3name))
                success += 1
            time.sleep(SLEEP_SEC)
        worker_base.record_progress(task_id, {
            "current_count": current, "success_count": success, "fail_count": fail,
        })
        if _is_terminated(task_id):
            terminated = True
            break
    if not terminated:
        worker_base.finish_task(task_id, current, fail, f"有 {fail} 项行业数据未能取得，请重试" if fail else "")


if __name__ == "__main__":
    watch_parent()
    _task_id, _codes, _ = worker_base.parse_args(sys.argv[1:])
    try:
        run(_task_id, _codes)
    except Exception as _exc:  # pylint: disable=broad-exception-caught
        _log(f"worker 异常退出：{_exc}")
        worker_base.finish_task(_task_id, 1, 1, f"行业采集失败：{_exc}")
        raise
