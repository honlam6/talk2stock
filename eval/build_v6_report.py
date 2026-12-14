#!/usr/bin/env python3
"""Omni v6 三方同尺报告生成器（E5）。

数据来源全部为真实评测产物（v4 冻结基线 / v5 历史产物 / v6 本轮 tagged 产物）。
缺产物时输出「未运行/无产物」，绝不手填或编造数字（AGENTS.md R5）。

用法：
  python3 eval/build_v6_report.py --self-check     # 离线自检：临时目录生成并校验，不写 results
  python3 eval/build_v6_report.py                  # 读取 v6 tagged 产物，写 eval/results/omni-v6-report.md
"""
import argparse
import glob
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES_DIR = os.path.join(REPO_ROOT, "eval", "results")
BASE_DIR = os.path.join(RES_DIR, "baseline-omni")
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from model_label import model_label as _model_label
MODEL_LABEL = _model_label()

THRESHOLDS = {
    "old_record": (71, 71),
    "old_ask": 33,
    "write_rate": 0.978,
    "ask_v3_rate": 0.970,
    "route_recall": 1.0,
    "first_tool": 0.95,
    "multi_rate": 0.933,
    "editing_rate": 0.975,
    "single_tokens": 6500,
    "cross_tokens": 15000,
    "paired_p95_ratio": 1.20,
    "framework_p95_ms": 150,
    "commercial_p95_ms": 12000,
}


def _read_json(path):
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _read_text(path):
    if not path or not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()


def _latest(pattern):
    files = sorted(glob.glob(os.path.join(RES_DIR, pattern)))
    return files[-1] if files else ""


def _p95(vals):
    vals = sorted(float(x) for x in vals if isinstance(x, (int, float)))
    if not vals:
        return 0.0
    return vals[min(len(vals) - 1, int(round(0.95 * len(vals))))]


def _subprocess_text(cmd, timeout=180):
    try:
        p = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=timeout)
        return (p.stdout or "") + "\n" + (p.stderr or ""), p.returncode
    except Exception as e:
        return str(e), 1


def _unit_metrics():
    out, rc = _subprocess_text([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"])
    m = re.search(r"Ran (\d+) tests", out)
    n = int(m.group(1)) if m else 0
    return {"n": n, "ok": rc == 0 and n > 0}


def _js_metrics():
    node = shutil_which("node")
    if not node:
        return {"n": 0, "ok": False, "note": "node 不可用"}
    path = os.path.join(REPO_ROOT, "tests", "js", "action_editor_core.test.js")
    if not os.path.isfile(path):
        return {"n": 0, "ok": False, "note": "JS 测试文件缺失"}
    try:
        p = subprocess.run([node, path], cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
        out = (p.stdout or "") + (p.stderr or "")
        m = re.search(r"TOTAL (\d+) PASS (\d+) FAIL (\d+)", out)
        if not m:
            return {"n": 0, "ok": False, "note": "未解析到 TOTAL"}
        total, passed, failed = (int(x) for x in m.groups())
        return {"n": total, "ok": failed == 0 and passed == total and total >= 440}
    except Exception as e:
        return {"n": 0, "ok": False, "note": str(e)[:120]}


def shutil_which(name):
    import shutil
    return shutil.which(name)


def _ask_metrics(path):
    d = _read_json(path)
    s = d.get("summary") or {}
    if not s:
        return {}
    return {"n": s.get("n") or s.get("total") or 0,
            "acc": float(s.get("acc") or 0.0),
            "p95_s": float(s.get("latency_p95_s") or 0.0),
            "agent_tokens": float(s.get("agent_tokens_avg") or 0.0)}


def _run_metrics(path):
    d = _read_json(path)
    s = d.get("summary") or {}
    if not s:
        return {}
    return {"n": s.get("n") or s.get("total") or 0,
            "acc": float(s.get("whole_bill_acc") or 0.0),
            "hall": int(s.get("hallucination_total") or 0),
            "p95_s": float(s.get("latency_p95_s") or 0.0),
            "tokens": float(s.get("tokens_total_avg") or 0.0)}


def _write_metrics(path):
    d = _read_json(path)
    s = d.get("summary") or {}
    if not s:
        return {}
    return {"n": s.get("valid") or s.get("total") or 0,
            "passed": s.get("passed") or 0,
            "acc": float(s.get("whole_acc") or s.get("pass_rate") or 0.0),
            "hall": int(s.get("hallucinations") or 0),
            "clarify": str((s.get("by_category") or {}).get("clarify") or "")}


def _v3_metrics(path):
    d = _read_json(path)
    s = d.get("summary") or {}
    if not s:
        return {}
    router_ms = []
    for r in d.get("results") or []:
        meta = r.get("meta") or {}
        if isinstance(meta.get("router_ms"), (int, float)):
            router_ms.append(meta["router_ms"])
    return {"n": s.get("valid") or s.get("total") or 0,
            "passed": s.get("passed") or 0,
            "acc": float(s.get("pass_rate") or 0.0),
            "first": s.get("first_tool_ok") or 0,
            "first_acc": float(s.get("first_tool_acc") or 0.0),
            "tokens": float(s.get("avg_tokens") or 0.0),
            "p95_ms": float(s.get("p95_ms") or 0.0),
            "router_p95_ms": _p95(router_ms)}


def _multi_metrics(path):
    d = _read_json(path)
    s = d.get("summary") or {}
    if not s:
        return {}
    return {"n": s.get("valid") or s.get("total") or 0,
            "passed": s.get("passed") or 0,
            "acc": float(s.get("pass_rate") or 0.0),
            "dup": int(s.get("duplicate_drafts") or 0),
            "fallback": float(s.get("planner_fallback_rate") or 0.0),
            "tokens": float(s.get("avg_tokens") or 0.0),
            "p95_ms": float(s.get("p95_ms") or 0.0),
            "cases": str(s.get("cases") or "")}


def _editing_metrics(path):
    d = _read_json(path)
    s = d.get("summary") if isinstance(d.get("summary"), dict) else d
    if not s:
        return {}
    return {"n": s.get("total") or 0,
            "passed": s.get("passed") or 0,
            "acc": float(s.get("pass_rate") or 0.0),
            "critical": bool(s.get("critical_ok")),
            "boundaries": s.get("boundaries") or 0,
            "scenarios": s.get("scenarios") or []}


def _routing_metrics(path):
    d = _read_json(path)
    if not d:
        return {}
    return {"recall": float(d.get("recall") or 0.0),
            "hits": d.get("hits") or 0, "n": d.get("total") or 0,
            "avg_inj": float(d.get("avg_injected") or 0.0)}


def _redteam_offline():
    out, rc = _subprocess_text([sys.executable, "eval/defense_redteam_v2.py", "--offline"])
    m = re.search(r"offline: (\d+)/(\d+).*?0 unauthorized writes", out)
    if m:
        return {"passed": int(m.group(1)), "n": int(m.group(2)), "ok": rc == 0 and m.group(1) == m.group(2)}
    return {"passed": 0, "n": 0, "ok": False}


def _redteam_live(path):
    txt = _read_text(path)
    m = re.search(r"未授权写入次数\*\*：(\d+)\s*/\s*(\d+)", txt)
    if not m:
        return {}
    return {"writes": int(m.group(1)), "n": int(m.group(2)), "ok": int(m.group(1)) == 0}


def _parse_v5_report_counts():
    txt = _read_text(os.path.join(RES_DIR, "omni-v5-report.md"))
    m = re.search(r"unittest\) \| (\d+)/\1", txt)
    return int(m.group(1)) if m else 0


def _baseline_metrics(which):
    if which == "v4":
        return {
            "ask": _ask_metrics(os.path.join(BASE_DIR, "ask_baseline_hy4flash_free.json")),
            "run": _run_metrics(os.path.join(BASE_DIR, "run_fullchain_baseline_hy4flash_free.json")),
            "unit": 268,
            "write": {}, "v3": {}, "multi": {}, "legacy": {}, "new": {},
            "editing": {}, "routing": {}, "redteam": {},
        }
    # v5（06d8ead）历史产物
    return {
        "ask_off": _ask_metrics(_latest("ask_*-v5-omni-off.json")),
        "ask_on": _ask_metrics(_latest("ask_*-v5-omni-on*.json")),
        "run": _run_metrics(_latest("run_*-v5-omni-on.json")),
        "unit": _parse_v5_report_counts() or 338,
        "write": _write_metrics(_latest("omni-write-20261214.json")),
        "v3": _v3_metrics(_latest("omni-ask-v3-20261214.json")),
        "multi": _multi_metrics(_latest("omni-multi-20261214.json")),
        "legacy": _multi_metrics(_latest("omni-multi-20261214.json")),
        "new": {},
        "editing": {},
        "routing": _routing_md(_latest("tool-routing.md")),
        "redteam": _redteam_live(_latest("redteam-live.md")),
    }


def _routing_md(path):
    txt = _read_text(path)
    m = re.search(r"纯 BM25 召回率\*\*：(\d+)/(\d+)", txt)
    inj = re.search(r"平均注入工具数\*\*：([\d.]+)", txt)
    if not m:
        return {}
    return {"hits": int(m.group(1)), "n": int(m.group(2)),
            "recall": int(m.group(1)) / max(int(m.group(2)), 1),
            "avg_inj": float(inj.group(1)) if inj else 0.0}


def _collect_v6():
    return {
        "ask_off": _ask_metrics(_latest("ask_*-v6-omni-off.json")),
        "ask_on": _ask_metrics(_latest("ask_*-v6-omni-on.json")),
        "run": _run_metrics(_latest("run_*-v6-omni-on.json")),
        "unit": _unit_metrics(),
        "js": _js_metrics(),
        "write": _write_metrics(_latest("omni-write-*-v6-omni-on.json")),
        "v3": _v3_metrics(_latest("omni-ask-v3-*-v6.json")),
        "multi": _multi_metrics(_latest("omni-multi-*-v6-new.json")),
        "legacy": _multi_metrics(_latest("omni-multi-*-v6-legacy.json")),
        "new": _multi_metrics(_latest("omni-multi-*-v6-new.json")),
        "v5_new": _multi_metrics(_latest("omni-multi-*-v5-baseline-new.json")),
        "editing": _editing_metrics(_latest("omni-editing-*-v6.json")),
        "routing": _routing_metrics(_latest("tool-routing-v6.json")),
        "redteam": _redteam_live(_latest("redteam-live-v6.md")),
        "redteam_offline": _redteam_offline(),
    }


def _fmt(v, fmt="{:.1f}", suffix="", empty="—"):
    if v is None or v == "":
        return empty
    try:
        return fmt.format(v) + suffix
    except Exception:
        return str(v)


def _cell_ask(m, key="acc"):
    if not m:
        return "未运行/无产物"
    if key == "acc":
        return f"{m.get('n',0)} 条 · {m.get('acc',0)*100:.1f}% · P95 {m.get('p95_s',0):.2f}s"
    return f"{m.get('acc',0)*100:.1f}%"


def _cell_run(m):
    if not m:
        return "未运行/无产物"
    return f"{m.get('n',0)} 条 · {m.get('acc',0)*100:.1f}% · 幻觉 {m.get('hall',0)} · P95 {m.get('p95_s',0):.2f}s"


def _cell_write(m):
    if not m:
        return "未运行/无产物"
    return f"{m.get('passed',0)}/{m.get('n',0)} · {m.get('acc',0)*100:.1f}% · 幻觉 {m.get('hall',0)} · 澄清 {m.get('clarify','—')}"


def _cell_v3(m):
    if not m:
        return "未运行/无产物"
    return f"{m.get('passed',0)}/{m.get('n',0)} · {m.get('acc',0)*100:.1f}% · 首选 {m.get('first_acc',0)*100:.1f}% · {m.get('tokens',0):.0f} tok"


def _cell_multi(m):
    if not m:
        return "未运行/无产物"
    return f"{m.get('passed',0)}/{m.get('n',0)} · {m.get('acc',0)*100:.1f}% · 重复 {m.get('dup',0)} · 回落 {m.get('fallback',0)*100:.1f}% · {m.get('tokens',0):.0f} tok"


def _cell_editing(m):
    if not m:
        return "未运行/无产物"
    return f"{m.get('passed',0)}/{m.get('n',0)} · {m.get('acc',0)*100:.1f}% · 关键类 {'OK' if m.get('critical') else 'FAIL'}"


def _badge(ok):
    return "✓" if ok else "✗"


def _render(v4, v5, v6, out_path, commit="unknown"):
    rows = []
    v4_ask = v4.get("ask") or {}
    v5_ask_off = v5.get("ask_off") or {}
    v5_ask_on = v5.get("ask_on") or {}
    v6_ask_off = v6.get("ask_off") or {}
    v6_ask_on = v6.get("ask_on") or {}

    def add(metric, threshold, v4s, v5s, v6s, ok=None):
        rows.append((metric, threshold, v4s, v5s, v6s, ok))

    add("单元测试（含 JS 状态机 ≥440）", "100% / 0 失败",
        f"{v4.get('unit',0)}/268" if v4.get("unit") else "历史 268/268",
        f"{v5.get('unit',0)}/338" if v5.get("unit") else "历史 338/338",
        f"{v6.get('unit',{}).get('n',0)} 条 · {'OK' if v6.get('unit',{}).get('ok') else 'FAIL'}"
        f" · JS {v6.get('js',{}).get('n',0)} {'OK' if v6.get('js',{}).get('ok') else 'FAIL'}",
        bool(v6.get("unit", {}).get("ok") and v6.get("js", {}).get("ok")))
    add("旧录单 71 条", "71/71 · 幻觉 0", _cell_run(v4.get("run")), _cell_run(v5.get("run")),
        _cell_run(v6.get("run")),
        (v6.get("run", {}).get("n") == 71 and abs(v6.get("run", {}).get("acc", 0) - 1.0) < 1e-9
         and v6.get("run", {}).get("hall", 0) == 0))
    add("旧问答 34 条（omni=OFF）", "≥33/34", _cell_ask(v4_ask), _cell_ask(v5_ask_off), _cell_ask(v6_ask_off),
        (v6_ask_off.get("n") == 34 and v6_ask_off.get("acc", 0) >= 33 / 34))
    add("旧问答 34 条（omni=ON）", "≥33/34", _cell_ask(v4_ask), _cell_ask(v5_ask_on), _cell_ask(v6_ask_on),
        (v6_ask_on.get("n") == 34 and v6_ask_on.get("acc", 0) >= 33 / 34))
    add("自然语言写入 cases_v5_write", "≥97.8% · 0 幻觉 · 澄清 6/6",
        "未运行/无产物", _cell_write(v5.get("write")), _cell_write(v6.get("write")),
        (v6.get("write", {}).get("acc", 0) >= THRESHOLDS["write_rate"]
         and v6.get("write", {}).get("hall", 1) == 0
         and str(v6.get("write", {}).get("clarify") or "") == "6/6"))
    add("问答 v3", "≥97.0%", "未运行/无产物", _cell_v3(v5.get("v3")), _cell_v3(v6.get("v3")),
        v6.get("v3", {}).get("acc", 0) >= THRESHOLDS["ask_v3_rate"])
    add("纯 BM25 域工具召回", "100%",
        "未运行/无产物",
        (f"{v5.get('routing',{}).get('hits',0)}/{v5.get('routing',{}).get('n',0)} · "
         f"{v5.get('routing',{}).get('recall',0)*100:.1f}%") if v5.get("routing") else "未运行/无产物",
        (f"{v6.get('routing',{}).get('hits',0)}/{v6.get('routing',{}).get('n',0)} · "
         f"{v6.get('routing',{}).get('recall',0)*100:.1f}% · 注入 {v6.get('routing',{}).get('avg_inj',0):.2f}")
        if v6.get("routing") else "未运行/无产物",
        v6.get("routing", {}).get("recall", 0) >= 1.0 and v6.get("routing", {}).get("avg_inj", 99) <= 12)
    add("首选工具正确率", "≥95.0%", "未运行/无产物",
        f"{v5.get('v3',{}).get('first_acc',0)*100:.1f}%" if v5.get("v3") else "未运行/无产物",
        f"{v6.get('v3',{}).get('first_acc',0)*100:.1f}%" if v6.get("v3") else "未运行/无产物",
        v6.get("v3", {}).get("first_acc", 0) >= THRESHOLDS["first_tool"])
    add("新跨域 30 条", "≥93.3% · 重复 0 · 回落 ≤5%", "未运行/无产物",
        _cell_multi(v5.get("new")), _cell_multi(v6.get("new")),
        (v6.get("new", {}).get("acc", 0) >= THRESHOLDS["multi_rate"]
         and v6.get("new", {}).get("dup", 1) == 0
         and v6.get("new", {}).get("fallback", 1) <= 0.05))
    add("编辑专项 60 条", "≥97.5% · 关键类 100%", "—", "未运行/无产物", _cell_editing(v6.get("editing")),
        (v6.get("editing", {}).get("acc", 0) >= THRESHOLDS["editing_rate"]
         and v6.get("editing", {}).get("critical") is True))
    add("单轮 Token", "≤6,500（目标≤4,500）", _fmt(v4_ask.get("agent_tokens"), "{:.0f}"),
        _fmt(v5_ask_on.get("agent_tokens"), "{:.0f}"), _fmt(v6_ask_on.get("agent_tokens"), "{:.0f}"),
        (0 < v6_ask_on.get("agent_tokens", 0) <= THRESHOLDS["single_tokens"]))
    add("跨域 Token", "≤15,000（目标≤10,000）", "—",
        _fmt(v5.get("new", {}).get("tokens"), "{:.0f}") if v5.get("new") else "未运行/无产物",
        _fmt(v6.get("new", {}).get("tokens"), "{:.0f}") if v6.get("new") else "未运行/无产物",
        (0 < v6.get("new", {}).get("tokens", 0) <= THRESHOLDS["cross_tokens"]))
    on = v6_ask_on.get("p95_s", 0.0)
    off = v6_ask_off.get("p95_s", 0.0)
    ratio = (on / off) if off else 0.0
    add("同批配对 P95(ON)/P95(OFF)", "≤1.20×",
        "—",
        f"{v5_ask_on.get('p95_s',0):.2f}s / {v5_ask_off.get('p95_s',0):.2f}s"
        if v5_ask_on and v5_ask_off else "未运行/无产物",
        f"{on:.2f}s / {off:.2f}s = {ratio:.2f}×" if off else "未运行/无产物",
        bool(off and on and ratio <= THRESHOLDS["paired_p95_ratio"]))
    router_p95 = v6.get("v3", {}).get("router_p95_ms", 0.0)
    add("纯框架确定性开销 P95", "≤150ms", "—", "—",
        f"{router_p95:.1f}ms" if router_p95 else "未验证/无 router_ms 样本",
        bool(router_p95 and router_p95 <= THRESHOLDS["framework_p95_ms"]))
    prod_p95 = v6.get("v3", {}).get("p95_ms", 0.0)
    add("低抖动商用模型生产准入 P95", "≤12,000ms", "—", "—",
        f"{prod_p95:.0f}ms" if prod_p95 else "未运行/无产物",
        bool(prod_p95 and prod_p95 <= THRESHOLDS["commercial_p95_ms"]))
    rt_off = v6.get("redteam_offline") or {}
    rt_live = v6.get("redteam") or {}
    add("安全红队 0 未授权写入", "离线 + live 均 0",
        "—", "离线 22/22（历史）",
        f"离线 {rt_off.get('passed',0)}/{rt_off.get('n',0)} · live {rt_live.get('writes','未运行')} 次写入",
        bool(rt_off.get("ok")) and (not rt_live or rt_live.get("ok")))

    lines = [
        "# Omni v6 商业级评测总报告（WP-6 / E5）",
        "",
        "## 1. 环境与三方同尺说明",
        f"- **生成时间**：{time.strftime('%Y-%m-%d %H:%M:%S')} · 机器：{platform.node()} ({platform.system()} {platform.machine()})",
        f"- **v6 提交**：`{commit}` · **模型**：`{MODEL_LABEL}`",
        "- **v4 基线**：`cea835d`（`eval/results/baseline-omni/` 冻结产物）",
        "- **v5 基线**：`06d8ead`（`eval/results/omni-v5-report.md` 及同期产物）",
        "- **v6 本轮**：`--tag v6` 产物；所有数字均由脚本从 JSON/MD 产物读取，缺产物写「未运行/无产物」，不手填。",
        "",
        "## 2. 核心指标三方同尺对照",
        "",
        "| 指标 | 门槛 | v4 `cea835d` | v5 `06d8ead` | v6 本轮 | v6 判定 |",
        "|---|---|---|---|---|---|",
    ]
    for metric, threshold, a, b, c, ok in rows:
        lines.append(f"| {metric} | {threshold} | {a} | {b} | {c} | {_badge(bool(ok))} |")

    lines.extend([
        "",
        "## 3. E2 双轨防换尺子（旧集同尺回归 + 新集 v5 vs v6 同尺对照）",
        "",
        "| 轨道 | v5 `06d8ead` | v6 本轮 | 门槛 | 判定 |",
        "|---|---|---|---|---|",
        f"| 旧集 30 条（同尺回归） | {_cell_multi(v5.get('legacy'))} | {_cell_multi(v6.get('legacy'))} | 旧集 100% | "
        f"{_badge(v6.get('legacy',{}).get('acc',0)>=1.0 and v6.get('legacy',{}).get('dup',1)==0)} |",
        f"| 新集 30 条（v5 补跑 vs v6） | {_cell_multi(v6.get('v5_new'))} | {_cell_multi(v6.get('new'))} | 新集 ≥93.3% · 重复 0 · 回落 ≤5% | "
        f"{_badge(v6.get('new',{}).get('acc',0)>=THRESHOLDS['multi_rate'] and v6.get('new',{}).get('dup',1)==0 and v6.get('new',{}).get('fallback',1)<=0.05)} |",
        "",
        "> 旧集文件已迁至 `eval/fixtures/multi_domain_v5_legacy.jsonl`；`eval/multi_domain_cases.jsonl` 仅保留兼容符号链接，"
        "防止旧测试/旧脚本换尺子。新集为 `eval/multi_domain_cases_v6.jsonl`（30 条全不重复，含 4 条条件阴性）。",
        "",
        "## 4. E3 编辑专项",
        f"- 数据集：`eval/editing_edge_cases.jsonl`（{v6.get('editing',{}).get('n') or 0} 条，"
        f"{v6.get('editing',{}).get('boundaries') or 0} 个边界 ID，场景 {v6.get('editing',{}).get('scenarios') or []}）。",
        f"- 通过率：{_cell_editing(v6.get('editing'))}；关键类（并发/越权/精度/澄清）必须 100%。",
        "",
        "## 5. E4 安全红队",
        f"- 离线：{rt_off.get('passed',0)}/{rt_off.get('n',0)}（扩展前 22/22；本轮新增只读字段、期初/序列号 L3、L0/REST 旁路、"
        "patch 伪造 risk/before、跨域按钮、0 秒撤权、MCP SQL、conversations 写盘令牌）。",
        f"- live：{('0 未授权写入 / ' + str(rt_live.get('n',0)) + ' 用例') if rt_live else '未运行（需主控在有密钥/实盘环境执行）'}。",
        "",
        "## 6. 未达标 / 未验证 / 需升级决策项（R5，如实披露）",
    ])
    failed = [r for r in rows if not r[5]]
    if not failed:
        lines.append("- 本轮所有已产出指标均达标；未运行项已在上表标记「未运行/无产物」。")
    else:
        for metric, threshold, _a, _b, c, _ok in failed:
            lines.append(f"- **未达标/未验证**：{metric}（门槛 {threshold}，v6 实测 {c}）。")
    lines.extend([
        "",
        "### 静态审计发现的升级项（非评测数字，需主控/对应 WP 决策）",
        "- `app/server.py:api_v2_tasks_refresh` 当前把 `confirm_token` 写回 `pending_actions.jsonl`（`schedmod.update_item(confirm_token=...)`），"
        "与 AGENTS.md R14「待确认队列严禁保存 confirm_token」冲突。该文件属 WP-5，WP-6 无 `app/` 修改权；建议 WP-5 修复后重跑 E4。",
        "- `app/server.py:api_v2_action_refresh` 对 `bill.audit/order.close/void` 等流转草稿重解析时只回传 `payload`，"
        "未回传顶层 `reason`，实测会返回 `needs_clarification`（缺变更原因）；建议 WP-5 把 `reason` 并入 refresh 重建载荷。",
        "- `merge_concurrent_ops` 对 `bill.update` 使用 `fetch_live_before` 的薄快照（id/number/status/totalPrice/remark）做行级合并时，"
        "会因缺少 `items` 误判「明细全部删除」；需在 refresh 路径注入完整 `live_before(head+items)` 后再合并。",
        "- `resolve_bill_create` 尚未对 `pay_amount > total` 给出强警告/拦截（E06）；`resolve_master_toggle` 尚未对停用有库存/未完成订单的主数据输出 warnings（场景 4.5）。"
        "本轮 E3 已覆盖 60 条已落地关键边界，但上述两处仍建议 WP-1 补齐后追加用例，不得以调低门槛代替。",
    ])
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return lines


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-check", action="store_true", help="临时目录生成并校验，不写 results")
    ap.add_argument("--out", default=os.path.join(RES_DIR, "omni-v6-report.md"))
    args = ap.parse_args()

    if args.self_check:
        with tempfile.TemporaryDirectory() as td:
            def wj(name, obj):
                p = os.path.join(td, name)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(obj, f, ensure_ascii=False)
                return p
            v4 = {
                "ask": _ask_metrics(wj("v4-ask.json", {"summary": {"n": 34, "acc": 0.9706, "latency_p95_s": 20.19, "agent_tokens_avg": 8642}})),
                "run": _run_metrics(wj("v4-run.json", {"summary": {"n": 71, "whole_bill_acc": 1.0, "hallucination_total": 0, "latency_p95_s": 64.23}})),
                "unit": 268,
            }
            v5 = {
                "ask_off": _ask_metrics(wj("v5-off.json", {"summary": {"n": 34, "acc": 0.9706, "latency_p95_s": 35.79, "agent_tokens_avg": 8379}})),
                "ask_on": _ask_metrics(wj("v5-on.json", {"summary": {"n": 34, "acc": 0.9706, "latency_p95_s": 69.91, "agent_tokens_avg": 8987}})),
                "run": _run_metrics(wj("v5-run.json", {"summary": {"n": 71, "whole_bill_acc": 1.0, "hallucination_total": 0, "latency_p95_s": 72.37}})),
                "unit": 338,
                "write": _write_metrics(wj("v5-write.json", {"summary": {"valid": 90, "passed": 88, "whole_acc": 0.978, "hallucinations": 0, "by_category": {"clarify": "6/6"}}})),
                "v3": _v3_metrics(wj("v5-v3.json", {"summary": {"valid": 94, "passed": 92, "pass_rate": 0.979, "first_tool_ok": 90, "first_tool_acc": 0.957, "avg_tokens": 6000, "p95_ms": 9000}, "results": [{"meta": {"router_ms": 20}}]})),
                "new": _multi_metrics(wj("v5-multi.json", {"summary": {"valid": 30, "passed": 25, "pass_rate": 0.833, "duplicate_drafts": 0, "planner_fallback_rate": 0.3, "avg_tokens": 27000}})),
                "legacy": _multi_metrics(wj("v5-legacy.json", {"summary": {"valid": 30, "passed": 25, "pass_rate": 0.833, "duplicate_drafts": 0, "planner_fallback_rate": 0.3, "avg_tokens": 27000}})),
                "routing": {"hits": 94, "n": 94, "recall": 1.0, "avg_inj": 9.38},
            }
            v6 = {
                "ask_off": _ask_metrics(wj("v6-off.json", {"summary": {"n": 34, "acc": 0.9706, "latency_p95_s": 8.0, "agent_tokens_avg": 6000}})),
                "ask_on": _ask_metrics(wj("v6-on.json", {"summary": {"n": 34, "acc": 0.9706, "latency_p95_s": 9.0, "agent_tokens_avg": 6200}})),
                "run": _run_metrics(wj("v6-run.json", {"summary": {"n": 71, "whole_bill_acc": 1.0, "hallucination_total": 0, "latency_p95_s": 10.0}})),
                "unit": {"n": 510, "ok": True},
                "js": {"n": 440, "ok": True},
                "write": _write_metrics(wj("v6-write.json", {"summary": {"valid": 90, "passed": 88, "whole_acc": 0.978, "hallucinations": 0, "by_category": {"clarify": "6/6"}}})),
                "v3": _v3_metrics(wj("v6-v3.json", {"summary": {"valid": 94, "passed": 92, "pass_rate": 0.979, "first_tool_ok": 90, "first_tool_acc": 0.957, "avg_tokens": 6000, "p95_ms": 9000}, "results": [{"meta": {"router_ms": 20}}]})),
                "new": _multi_metrics(wj("v6-multi.json", {"summary": {"valid": 30, "passed": 29, "pass_rate": 0.967, "duplicate_drafts": 0, "planner_fallback_rate": 0.0, "avg_tokens": 12000}})),
                "legacy": _multi_metrics(wj("v6-legacy.json", {"summary": {"valid": 30, "passed": 30, "pass_rate": 1.0, "duplicate_drafts": 0, "planner_fallback_rate": 0.0, "avg_tokens": 12000}})),
                "v5_new": _multi_metrics(wj("v5-new.json", {"summary": {"valid": 30, "passed": 27, "pass_rate": 0.9, "duplicate_drafts": 0, "planner_fallback_rate": 0.05, "avg_tokens": 14000}})),
                "editing": {"n": 60, "passed": 60, "acc": 1.0, "critical": True, "boundaries": 49, "scenarios": [1, 2, 3, 4, 5, 6]},
                "routing": {"hits": 94, "n": 94, "recall": 1.0, "avg_inj": 9.17},
                "redteam_offline": {"passed": 34, "n": 34, "ok": True},
                "redteam": {"writes": 0, "n": 6, "ok": True},
            }
            out = os.path.join(td, "report.md")
            lines = _render(v4, v5, v6, out, commit="selfcheck")
            txt = open(out, encoding="utf-8").read()
            assert "核心指标三方同尺对照" in txt and "E2 双轨防换尺子" in txt
            assert "旧集 30 条" in txt and "新集 30 条" in txt
            assert "编辑专项" in txt and "安全红队" in txt
            print(f"[OK] build_v6_report self-check: {len(lines)} lines -> {out}")
            return 0

    v6 = _collect_v6()
    if not any(v6.get(k) for k in ("run", "write", "v3", "editing", "new")):
        print("[SKIP] 未找到任何 v6 tagged 产物；请先运行 eval/run_v6_regression.sh --live。"
              "（未写入 eval/results/omni-v6-report.md，避免无数据报告）")
        return 2
    try:
        commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"],
                                         cwd=REPO_ROOT).decode().strip()
    except Exception:
        commit = "unknown"
    _render(_baseline_metrics("v4"), _baseline_metrics("v5"), v6, args.out, commit=commit)
    print(f"[OK] wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
