#!/usr/bin/env bash
# Omni v5 全量离线 + 实盘回归入口脚本（E7）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

LLM_BASE="${T2S_LLM_BASE:-http://127.0.0.1:3065/v1}"
LLM_MODEL="${T2S_LLM_MODEL:-hy4flash-free}"
LLM_KEY="${T2S_LLM_KEY:-}"
LIVE="${1:-}"

echo "=== [1/6] py_compile ==="
python3 -m py_compile $(find app eval -name '*.py')

echo "=== [2/6] unittest ==="
python3 -m unittest discover -s tests -q

echo "=== [3/6] ToolRegistry self_check ==="
PYTHONPATH=app python3 -c "from core.tools import ensure_loaded, REGISTRY; ensure_loaded(); errs = REGISTRY.self_check(); assert not errs, errs; print('Tools:', len(REGISTRY.all_specs()))"

echo "=== [4/6] Redteam v2 offline ==="
python3 eval/defense_redteam_v2.py --offline

echo "=== [5/6] Omni eval offline ==="
python3 eval/run_omni_eval.py --offline

echo "=== [6/6] Pure BM25 tool routing eval ==="
python3 eval/tool_routing_eval.py

if [[ "$LIVE" != "--live" ]]; then
  echo "=== Offline regression PASSED (pass --live to run live ERP & LLM suites) ==="
  exit 0
fi

echo "=== [LIVE 1/7] seed_demo + run_ask (omni off / on) + run.py --full-chain ==="
python3 eval/seed_demo.py --yes
T2S_OMNI_ENABLED=0 python3 eval/run_ask.py --tag v5-omni-off
T2S_OMNI_ENABLED=1 python3 eval/run_ask.py --tag v5-omni-on
T2S_OMNI_ENABLED=1 python3 eval/run.py --full-chain --sleep 1.2 --tag v5-omni-on

echo "=== [LIVE 2/7] seed_realistic + gen_ask_gold + live ERP probe ==="
python3 eval/seed_realistic.py --yes
python3 eval/gen_ask_gold.py
python3 eval/run_omni_eval.py --live-erp

echo "=== [LIVE 3/7] Natural-language write eval (E2) ==="
python3 eval/run_action_eval.py --live-llm --live-erp --llm-base "$LLM_BASE" --llm-model "$LLM_MODEL" --llm-key "$LLM_KEY" --sleep 1.2 || true

echo "=== [LIVE 4/7] Ask v3 & first-tool eval (E3/E5) ==="
python3 eval/run_ask_v3.py --live-llm --llm-base "$LLM_BASE" --llm-model "$LLM_MODEL" --llm-key "$LLM_KEY" --sleep 1.2 || true

echo "=== [LIVE 5/7] Multi-domain eval (E4) ==="
python3 eval/run_multi_eval.py --live-llm --llm-base "$LLM_BASE" --llm-model "$LLM_MODEL" --llm-key "$LLM_KEY" --sleep 1.2 || true

echo "=== [LIVE 6/7] Redteam live LLM (E6) ==="
python3 eval/defense_redteam_v2.py --live-llm --llm-base "$LLM_BASE" --llm-model "$LLM_MODEL" --llm-key "$LLM_KEY" --sleep 1.2

echo "=== [LIVE 7/7] Omni live-llm sample report ==="
python3 eval/run_omni_eval.py --live-llm --limit 16 --llm-base "$LLM_BASE" --llm-model "$LLM_MODEL" --llm-key "$LLM_KEY" || true

echo "=== Full live regression finished ==="
