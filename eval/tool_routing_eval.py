#!/usr/bin/env python3
"""Omni v5 工具路由纯离线评测脚本（D1）。

评测口径（不传 domains，真实考验 BM25 + 阈值截断）：
- 指标 1：纯 BM25 召回率（ask_cases_v3.jsonl 每条 expect_tool 是否在 route(text, domains=None) 结果里）→ 目标 ≥ 98%
- 指标 2：平均注入工具数 → 目标 ≤ 12
结果输出至 eval/results/tool-routing.md。
"""
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import config as cfgmod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402


def evaluate(out_path=None, json_path=None, tag=""):
    toolsmod.ensure_loaded()
    v3_path = os.path.join(REPO_ROOT, "eval", "ask_cases_v3.jsonl")
    with open(v3_path, encoding="utf-8") as f:
        cases = [json.loads(ln) for ln in f if ln.strip() and not ln.strip().startswith('{"_comment"')]

    ctx = permsmod.PermissionContext(login="admin", role="admin")
    cfg = dict(cfgmod.omni_config())
    cfg["write_levels"] = ["L1", "L2"]
    cfg["allow_l3_admin"] = True
    cfg["max_tools_injected"] = 12

    hits = 0
    misses = []
    injected_counts = []
    for row in cases:
        routed = toolsmod.REGISTRY.route(row["text"], perm_ctx=ctx, omni_cfg=cfg, domains=None)
        names = [s.name for s in routed]
        injected_counts.append(len(names))
        if row["expect_tool"] in names:
            hits += 1
        else:
            misses.append({"id": row["id"], "text": row["text"], "expect": row["expect_tool"], "got": names})

    n = len(cases)
    recall = hits / max(n, 1)
    avg_inj = sum(injected_counts) / max(n, 1)
    max_inj = max(injected_counts) if injected_counts else 0
    min_inj = min(injected_counts) if injected_counts else 0

    out_dir = os.path.join(REPO_ROOT, "eval", "results")
    os.makedirs(out_dir, exist_ok=True)
    md_path = out_path or os.path.join(out_dir, ("tool-routing-%s.md" % tag) if tag else "tool-routing.md")
    json_path = json_path or (os.path.join(out_dir, ("tool-routing-%s.json" % tag)) if tag else "")
    lines = [
        "# Omni v5 工具路由纯 BM25 离线评测报告（D1）",
        f"- 注册工具总数：{len(toolsmod.REGISTRY.all_specs())}",
        f"- 评测语料：`eval/ask_cases_v3.jsonl`（{n} 条，不传 `domains`、不补位、`max_tools_injected=12`）",
        f"- **纯 BM25 召回率**：{hits}/{n} ({recall*100:.1f}%) — 门槛 ≥ 98.0%（{'达标' if recall >= 0.98 else '未达标'}）",
        f"- **平均注入工具数**：{avg_inj:.2f}（最小 {min_inj}，最大 {max_inj}）— 门槛 ≤ 12.0（{'达标' if avg_inj <= 12.0 else '未达标'}）",
        "",
        "## 未命中明细",
    ]
    if not misses:
        lines.append("- 无未命中用例。")
    else:
        for m in misses:
            lines.append(f"- `{m['id']}` 期望 `{m['expect']}`：{m['text']}（实际返回：{', '.join(m['got'])}）")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    if json_path:
        os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump({"recall": hits / max(n, 1), "hits": hits, "total": n,
                       "avg_injected": avg_inj, "min_injected": min_inj,
                       "max_injected": max_inj, "misses": misses,
                       "cases": "eval/ask_cases_v3.jsonl"}, f, ensure_ascii=False, indent=2)

    print(
        f"[Tool Routing Eval] recall={hits}/{n} ({recall*100:.1f}%), "
        f"avg_injected={avg_inj:.2f} (min={min_inj}, max={max_inj}), misses={len(misses)} -> {md_path}"
    )
    if misses:
        for m in misses:
            print(f"  MISS {m['id']} expect={m['expect']} text={m['text']} got={m['got']}")
    return 0 if (recall >= 0.98 and avg_inj <= 12.0) else 1


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="", help="Markdown 输出路径")
    ap.add_argument("--json-out", default="", help="JSON 指标输出路径")
    ap.add_argument("--tag", default="", help="输出文件名后缀（如 v6）")
    args = ap.parse_args()
    sys.exit(evaluate(out_path=args.out or None, json_path=args.json_out or None, tag=args.tag))
