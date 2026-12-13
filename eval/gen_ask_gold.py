#!/usr/bin/env python3
"""辅助脚本：从当前 jshERP 数据库（seed_realistic.py）确定性计算 eval/ask_cases_v3.jsonl 的 expect_numbers（E3）。"""
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import ask as askmod  # noqa: E402
from core import dbread as dbmod  # noqa: E402
from core import erp as erpmod  # noqa: E402
from core import ledger as ledgermod  # noqa: E402


def main():
    v3_path = os.path.join(REPO_ROOT, "eval", "ask_cases_v3.jsonl")
    rows = [json.loads(ln) for ln in open(v3_path, encoding="utf-8") if ln.strip()]

    erp = erpmod.get_client(force=True)
    # 确定性计算关键指标
    ops_data, _ = askmod._ops_summary({}, erp)
    ops = ops_data if isinstance(ops_data, dict) else {}
    acc = ledgermod.account_summary() or {}
    st_period = ledgermod.period_stats() or {}
    unpaid = ledgermod._unpaid_rows() or []
    recv_tot = round(sum(float(r.get("unpaid") or 0) for r in unpaid if r.get("direction") == "recv"), 2)
    pay_tot = round(sum(float(r.get("unpaid") or 0) for r in unpaid if r.get("direction") == "pay"), 2)
    mats = erp.materials() or []
    sups = erp.suppliers("供应商") or []

    gold_nums = {
        "v3_41": [x for x in (recv_tot, pay_tot) if x > 0],
        "v3_42": [round(float(acc.get("current") or 0), 2)] if acc.get("current") is not None else [],
        "v3_51": [len(sups), len(mats)],
        "v3_71": [int(ops.get("wait_bills") or 0)],
    }

    updated = 0
    for r in rows:
        if r["id"] in gold_nums and gold_nums[r["id"]]:
            r["expect_numbers"] = gold_nums[r["id"]]
            updated += 1

    with open(v3_path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"[gen_ask_gold] updated {updated} cases with deterministic SQL gold numbers: {gold_nums}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
