#!/usr/bin/env python3
"""评测数据自洽性校验（E1/E2/E3 防自相矛盾与换尺子）。"""
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agents as agentsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402

ASK = os.path.join(REPO_ROOT, "eval", "ask_cases_v3.jsonl")
LEGACY = os.path.join(REPO_ROOT, "eval", "fixtures", "multi_domain_v5_legacy.jsonl")
V6_MULTI = os.path.join(REPO_ROOT, "eval", "multi_domain_cases_v6.jsonl")
EDIT = os.path.join(REPO_ROOT, "eval", "editing_edge_cases.jsonl")


def _load(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip() and not x.strip().startswith('{"_comment"')]


def _check_ask(errs):
    rows = _load(ASK)
    if len(rows) != 94:
        errs.append(f"ask_cases_v3 必须 94 条，实际 {len(rows)}")
    if len({r["id"] for r in rows}) != len(rows):
        errs.append("ask_cases_v3 id 重复")
    if len({r["text"] for r in rows}) != len(rows):
        errs.append("ask_cases_v3 text 重复")
    toolsmod.ensure_loaded()
    names = {s.name for s in toolsmod.REGISTRY.all_specs()}
    for r in rows:
        e = r.get("expect_tool")
        alt = r.get("alt_tools") or []
        if e not in names:
            errs.append(f"{r['id']} expect_tool 未注册：{e}")
        if e in alt:
            errs.append(f"{r['id']} expect_tool 同时出现在 alt_tools：{e}")
        for a in alt:
            if a not in names:
                errs.append(f"{r['id']} alt_tool 未注册：{a}")
        # 历史工具重叠：订单转单唯一入口必须是 draft_order_to_bill，不得把 draft_sales_order 标成转单
        if any(k in r["text"] for k in ("按销售订单", "按采购订单", "订单转销售", "订单转采购")) \
                or ("订单" in r["text"] and "转" in r["text"] and "出库" in r["text"]):
            if e != "draft_order_to_bill":
                errs.append(f"{r['id']} 订单转单期望必须是 draft_order_to_bill：{e}")
            if "draft_sales_order" in alt:
                errs.append(f"{r['id']} 转单不得把 draft_sales_order 作为 alt")


def _check_multi(errs):
    legacy = _load(LEGACY)
    big = _load(V6_MULTI)
    if len(legacy) != 30:
        errs.append(f"旧跨域集必须 30 条，实际 {len(legacy)}")
    if len(big) != 30:
        errs.append(f"v6 跨域集必须 30 条，实际 {len(big)}")
    if len({r["text"] for r in big}) != len(big):
        errs.append("v6 跨域集存在重复任务文本")
    if sum(1 for r in big if r.get("negative")) < 3:
        errs.append("v6 跨域集条件阴性用例不足 3 条")
    for r in big:
        det = agentsmod.detect_domains(r["text"])
        pl = agentsmod.plan_task(r["text"]) or {}
        for d in r.get("expect_domains") or []:
            if d not in det:
                errs.append(f"{r['id']} detect_domains 缺 {d}：{det}")
            if d not in (pl.get("domains") or []):
                errs.append(f"{r['id']} plan_task 缺 {d}：{pl.get('domains')}")


def _check_editing(errs):
    rows = _load(EDIT)
    if len(rows) < 40:
        errs.append(f"editing_edge_cases 必须 ≥40 条，实际 {len(rows)}")
    if len({r["id"] for r in rows}) != len(rows):
        errs.append("editing_edge_cases id 重复")
    boundaries = {r.get("boundary") for r in rows}
    for need in ("E01", "E03", "E09", "C01", "C08", "B11", "Q01", "N01", "S01", "S07"):
        if need not in boundaries:
            errs.append(f"editing_edge_cases 缺关键边界 {need}")
    scenarios = {r.get("scenario") for r in rows}
    for need in (1, 2, 3, 4, 5, 6):
        if need not in scenarios:
            errs.append(f"editing_edge_cases 缺场景 {need}")
    if not any("多草稿" in r.get("text", "") or "第一张" in r.get("text", "") for r in rows):
        errs.append("editing_edge_cases 缺多草稿修订指代")
    if not any("同一明细行" in r.get("text", "") or "并发" in r.get("text", "") for r in rows):
        errs.append("editing_edge_cases 缺真行级并发合并")
    if not any("多单位" in r.get("text", "") for r in rows):
        errs.append("editing_edge_cases 缺多单位改价澄清")
    if not any("序列号" in r.get("text", "") for r in rows):
        errs.append("editing_edge_cases 缺序列号流水保护")


def main():
    errs = []
    _check_ask(errs)
    _check_multi(errs)
    _check_editing(errs)
    if errs:
        print("[FAIL] eval data validation")
        for e in errs:
            print(" -", e)
        return 1
    print("[OK] eval data validation: ask 94 / legacy 30 / v6 30 / editing >=40, no contradictions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
