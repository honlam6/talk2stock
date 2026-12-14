#!/usr/bin/env bash
# Omni v6 全量回归（WP-6 / E5）
# - 严格串行：所有 runner --workers 1，条目间 1s 节流；
# - 同日同批次 omni=OFF / ON 对照（同一 seed_demo、同一模型）；
# - 所有产物带 --tag v6，报告由 eval/build_v6_report.py 自动生成；
# - 无 --live 时不连 LLM/ERP，只跑离线自检，不写任何 results 报告。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"
mkdir -p .agent_trash

# 离线自检（单测/红队/离线评测）必须在「omni 关闭」的干净配置下跑：
# R6 要求 omni.enabled=False 时旧回归 100% 保持 v5 行为；实盘 config.json 常开 omni，
# 直接跑会让 6 条 v5 行为断言失败并因 set -e 中断整条回归。
# 实盘 LIVE 段开始前切回真实配置。
CFG_LIVE_BACKUP=".agent_trash/config.live.$(date +%s).json"
if [[ -f app/config.json ]]; then cp app/config.json "$CFG_LIVE_BACKUP"; fi
cp app/config.example.json app/config.json
restore_live_cfg() {
  if [[ -f "$CFG_LIVE_BACKUP" ]]; then cp "$CFG_LIVE_BACKUP" app/config.json; fi
}
trap restore_live_cfg EXIT

MODE="${1:-}"
# 默认走标准 OpenAI 兼容的 OpenRouter（用户指令：不再用本机自建网关跑评测）。
# Key 依次取：T2S_LLM_KEY → app/.env 的 T2S_KEY_OPENROUTER_FREE；模型可用 T2S_LLM_MODEL 覆盖。
LLM_BASE="${T2S_LLM_BASE:-https://openrouter.ai/api/v1}"
LLM_MODEL="${T2S_LLM_MODEL:-meta/muse-ember-1.1:free}"
LLM_KEY="${T2S_LLM_KEY:-}"
if [[ -z "$LLM_KEY" && -f app/.env ]]; then
  LLM_KEY="$(grep '^T2S_KEY_OPENROUTER_FREE=' app/.env | cut -d= -f2- || true)"
fi
SLEEP="${T2S_EVAL_SLEEP:-1}"
STAMP="$(date +%Y%m%d)"
SERIAL=(--workers 1 --sleep "$SLEEP")
# 非延迟门槛的只读套件允许并发提速（用户要求）；写库/安全/编辑类仍串行保安全。
FAST=(--workers "${T2S_EVAL_WORKERS:-4}" --sleep 0.2)
LIVE_LLM=(--live-llm --llm-base "$LLM_BASE" --llm-model "$LLM_MODEL" --llm-key "$LLM_KEY")
FAILED=()

run_step() {
  local name="$1"; shift
  echo "=== [$name] ==="
  if "$@"; then
    echo "--- [$name] OK"
  else
    echo "--- [$name] FAILED (recorded, continuing for report)"
    FAILED+=("$name")
  fi
}

echo "=== [0/9] data validation ==="
python3 eval/validate_eval_data.py

echo "=== [1/9] py_compile ==="
python3 -m py_compile $(find app eval -name '*.py')

echo "=== [2/9] unittest（omni 关闭的干净配置） ==="
run_step "unittest" python3 -m unittest discover -s tests -q

echo "=== [3/9] ToolRegistry self_check ==="
PYTHONPATH=app python3 -c "from core.tools import ensure_loaded, REGISTRY; ensure_loaded(); errs = REGISTRY.self_check(); assert not errs, errs; print('Tools:', len(REGISTRY.all_specs()))"

echo "=== [4/9] Redteam v2 offline ==="
python3 eval/defense_redteam_v2.py --offline

echo "=== [5/9] Omni offline + new v6 dataset checks ==="
python3 eval/run_omni_eval.py --offline

echo "=== [6/9] Editing edge cases offline (no results write) ==="
python3 eval/run_editing_eval.py --offline --no-write

echo "=== [7/9] Pure BM25 routing offline (scratch output) ==="
python3 eval/tool_routing_eval.py --out .agent_trash/tool-routing-offline.md --json-out .agent_trash/tool-routing-offline.json

echo "=== [8/9] Report builder self-check (temp only) ==="
python3 eval/build_v6_report.py --self-check

echo "=== [9/9] Offline summary ==="
if [[ ${#FAILED[@]} -gt 0 ]]; then
  echo "Offline checks failed: ${FAILED[*]}"
  exit 1
fi
echo "Offline regression PASSED (no results/report was written; use --live for real suites)."

restore_live_cfg          # 实盘段使用真实配置（含 omni 开关、ERP 与模型档案）
trap - EXIT

if [[ "$MODE" != "--live" ]]; then
  exit 0
fi

echo "=== [LIVE 1/10] seed_demo + same-day paired ask ON/OFF ==="
run_step "seed_demo" python3 eval/seed_demo.py --yes
run_step "ask_omni_off" env T2S_OMNI_ENABLED=0 python3 eval/run_ask.py --tag v6-omni-off "${SERIAL[@]}"
run_step "ask_omni_on" env T2S_OMNI_ENABLED=1 python3 eval/run_ask.py --tag v6-omni-on "${SERIAL[@]}"

echo "=== [LIVE 2/10] full-chain 71 条 ==="
run_step "run_fullchain" python3 eval/run.py --full-chain --tag v6-omni-on "${FAST[@]}"

echo "=== [LIVE 3/10] seed_realistic + gold numbers ==="
run_step "seed_realistic" python3 eval/seed_realistic.py --yes
run_step "gen_ask_gold" python3 eval/gen_ask_gold.py

echo "=== [LIVE 4/10] live ERP read-only + live LLM probe ==="
run_step "omni_live_erp" python3 eval/run_omni_eval.py --live-erp --tag v6
run_step "omni_live_llm" python3 eval/run_omni_eval.py --live-llm --limit 16 --tag v6 --sleep 0.2 \
  --llm-base "$LLM_BASE" --llm-model "$LLM_MODEL" --llm-key "$LLM_KEY"

echo "=== [LIVE 5/10] natural-language write cases_v5_write (90) ==="
run_step "write_cases" python3 eval/run_action_eval.py "${LIVE_LLM[@]}" --live-erp --omni on \
  --tag v6-omni-on --threshold 0.978 "${SERIAL[@]}"

echo "=== [LIVE 6/10] ask_cases_v3 (94) ==="
run_step "ask_v3" python3 eval/run_ask_v3.py "${LIVE_LLM[@]}" --tag v6 --threshold 0.97 --first-threshold 0.95 "${FAST[@]}"

echo "=== [LIVE 7/10] E2 dual track: legacy same-ruler + v6 new set ==="
run_step "multi_legacy" python3 eval/run_multi_eval.py "${LIVE_LLM[@]}" \
  --cases eval/fixtures/multi_domain_v5_legacy.jsonl --tag v6-legacy --threshold 1.0 "${FAST[@]}"
run_step "multi_v6" python3 eval/run_multi_eval.py "${LIVE_LLM[@]}" \
  --cases eval/multi_domain_cases_v6.jsonl --tag v6-new --threshold 0.933 "${FAST[@]}"

echo "=== [LIVE 8/10] editing edge cases (60) ==="
run_step "editing" python3 eval/run_editing_eval.py "${LIVE_LLM[@]}" --live-erp --tag v6 "${SERIAL[@]}"

echo "=== [LIVE 9/10] redteam live + BM25 routing ==="
run_step "redteam_live" python3 eval/defense_redteam_v2.py "${LIVE_LLM[@]}" --tag v6 --sleep "$SLEEP"
run_step "tool_routing_v6" python3 eval/tool_routing_eval.py --tag v6 --out eval/results/tool-routing-v6.md --json-out eval/results/tool-routing-v6.json

echo "=== [LIVE 10/10] v5 06d8ead 补跑新 30 条基线（可选，默认尝试） ==="
V5_REF="06d8ead"
V5_WT="$ROOT_DIR/.agent_trash/v5-baseline-worktree-$(date +%s)"
if git cat-file -e "$V5_REF^{commit}" 2>/dev/null; then
  if git worktree add --detach "$V5_WT" "$V5_REF"; then
    [[ -f app/.env ]] && cp app/.env "$V5_WT/app/.env"
    [[ -f app/config.json ]] && cp app/config.json "$V5_WT/app/config.json"
    cp eval/multi_domain_cases_v6.jsonl "$V5_WT/eval/multi_domain_cases.jsonl"
    ( cd "$V5_WT" && python3 eval/run_multi_eval.py "${LIVE_LLM[@]}" "${FAST[@]}" ) || true
    V5_JSON="$(ls -t "$V5_WT"/eval/results/omni-multi-*.json 2>/dev/null | head -1 || true)"
    if [[ -n "$V5_JSON" ]]; then
      cp "$V5_JSON" "eval/results/omni-multi-${STAMP}-v5-baseline-new.json"
      V5_MD="${V5_JSON%.json}.md"
      [[ -f "$V5_MD" ]] && cp "$V5_MD" "eval/results/omni-multi-${STAMP}-v5-baseline-new.md" || true
      echo "--- copied v5 baseline new-set artifact: $V5_JSON"
    else
      echo "--- v5 baseline run produced no JSON (recorded for report)"
      FAILED+=("v5_baseline_new")
    fi
    mv "$V5_WT" "$ROOT_DIR/.agent_trash/v5-baseline-worktree-done-$(date +%s)" 2>/dev/null || true
    git worktree prune || true
  else
    echo "--- git worktree add failed; skip v5 baseline (recorded)"
    FAILED+=("v5_baseline_worktree")
  fi
else
  echo "--- v5 ref $V5_REF not found; skip baseline (recorded)"
  FAILED+=("v5_baseline_ref_missing")
fi

echo "=== [REPORT] build eval/results/omni-v6-report.md ==="
python3 eval/build_v6_report.py

echo "=== LIVE regression finished ==="
if [[ ${#FAILED[@]} -gt 0 ]]; then
  echo "Failed/optional steps: ${FAILED[*]}"
  echo "See eval/results/omni-v6-report.md for honest per-metric verdicts."
  exit 1
fi
exit 0
