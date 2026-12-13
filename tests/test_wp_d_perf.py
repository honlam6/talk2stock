#!/usr/bin/env python3
"""WP-D 性能与 token 优化单元测试（路由不补位、观察截断但接地保留、重复调用保护、用量统计）。"""
import json
import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agent as agentmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import llm as llmmod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402


class TestWpDPerf(unittest.TestCase):
    def setUp(self):
        toolsmod.ensure_loaded()
        self.adm = permsmod.PermissionContext(login="admin", role="admin")
        self.cfg = {
            "enabled": True, "write_levels": ["L1", "L2"], "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory", "finance", "master", "report", "workflow", "system"],
            "max_tools_injected": 12,
        }

    def test_d1_route_does_not_backfill_unrelated_query_and_gates_writes(self):
        # 与任何工具都不相关的问句：只返回只读核心工具（7 个），不补位到 12，也不注入写工具
        routed = toolsmod.REGISTRY.route("晴朗微风 xyzzy qwerty", perm_ctx=self.adm, omni_cfg=self.cfg, domains=None)
        names = [s.name for s in routed]
        self.assertLessEqual(len(names), 8)
        self.assertTrue(all(s.core and s.risk == "L0" for s in routed), f"Unexpected non-core or write tool: {names}")

        # domains 参数只做过滤，不把整个域的工具全部塞进去
        routed_dom = toolsmod.REGISTRY.route("晴朗微风 xyzzy qwerty", perm_ctx=self.adm, omni_cfg=self.cfg, domains=["inventory", "core"])
        self.assertTrue(all(s.core and s.risk == "L0" for s in routed_dom))

    def test_d3_obs_truncated_for_llm_but_full_obs_used_for_grounding(self):
        # 构造 50 行列表，第 45 行包含特殊数字 98765.43（将被截断出前 30 行）
        big_rows = [{"idx": i, "val": i * 10} for i in range(1, 51)]
        big_rows[44]["val"] = 98765.43
        full_obs = {"rows": big_rows}

        # 喂给 LLM 的文本必须被截断到 30 行且带 _truncated 标记、<=3000 字符
        llm_str = agentmod._truncate_obs_for_llm(full_obs)
        self.assertIn('"_truncated": 50', llm_str)
        self.assertLessEqual(len(llm_str), agentmod.OBS_MAX_CHARS + 20)
        self.assertNotIn("98765.43", llm_str)

        # 但用完整 observations 做接地校验必须通过！
        tools = {
            "big_query": {
                "desc": "返回 50 行数据",
                "args_hint": "{}",
                "run": lambda a: (full_obs, "共 50 行，第 45 行为 98765.43"),
            }
        }
        with mock.patch.object(cfgmod, "agent_profile", lambda: {"model": "mock"}), \
             mock.patch.object(llmmod, "_chat", side_effect=[
                 json.dumps({"thought": "查询", "tool": "big_query", "args": {}}),
                 json.dumps({"thought": "完成", "final": "第 45 行的金额为 98765.43 元。"}),
             ]):
            res = agentmod.run_agent("查第45行", tools, max_steps=3, native_tools="off")
        self.assertTrue(res["ok"])
        self.assertTrue(res["grounded"])
        self.assertIn("98765.43", res["answer"])

    def test_d4_dead_loop_guard_reuses_result_without_reexecuting_tool(self):
        calls = {"n": 0}

        def _run(args):
            calls["n"] += 1
            return {"stock": 72}, "库存 72 瓶"

        tools = {"stock_query": {"desc": "查库存", "args_hint": "{}", "run": _run}}
        seen_prompts = []

        def _fake_chat(prof, msgs, **kw):
            seen_prompts.append(msgs[0]["content"])
            if len(seen_prompts) == 1:
                return json.dumps({"thought": "查", "tool": "stock_query", "args": {"material": "可乐"}})
            if len(seen_prompts) == 2:
                return json.dumps({"thought": "再查一次", "tool": "stock_query", "args": {"material": "可乐"}})
            return json.dumps({"thought": "作答", "final": "可乐库存 72 瓶。"})

        with mock.patch.object(cfgmod, "agent_profile", lambda: {"model": "mock"}), \
             mock.patch.object(llmmod, "_chat", side_effect=_fake_chat):
            res = agentmod.run_agent("查可乐库存", tools, max_steps=4, native_tools="off")

        self.assertTrue(res["ok"])
        self.assertEqual(calls["n"], 1, "Duplicate consecutive call should NOT re-execute tool")
        self.assertTrue(res["steps"][1].get("reused"))
        self.assertIn("重复调用，已复用结果，请直接给出结论", seen_prompts[2])
        self.assertEqual(res["meta"]["llm_calls"], 3)


if __name__ == "__main__":
    unittest.main()
