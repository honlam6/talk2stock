#!/usr/bin/env python3
"""WP-3 / R3：精简上下文、Prefix Cache 布局与 Append-Only 写入即定型单测。

验收硬要求（§5.3 R3）：
- messages[0] 跨请求无动态内容（100% 静态 system）；
- 早期 role="tool" 消息在后续轮次字节完全不变（永不回改历史）；
- Token 较旧 ask._context 降幅 ≥ 60%；
- 默认 0 字节 SQL DDL；活跃 ActionSlot 摘要不含令牌；接地仍用全量 observations。
"""
import copy
import json
import os
import sys
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agent as agentmod            # noqa: E402
from core import ask as askmod                # noqa: E402
from core import config as cfgmod             # noqa: E402
from core import context_builder as ctxmod    # noqa: E402
from core import llm as llmmod                # noqa: E402


class _StubErp(object):
    """离线主数据替身：量级对齐 v5 实盘（80 商品 / 20 仓 / 30 供 / 30 客 / 10 账户）。"""

    def materials(self):
        return [{"id": i, "name": "商品%03d" % i, "model": "M%d" % i} for i in range(1, 81)] + \
               [{"id": 900, "name": "可口可乐", "model": "500ml"}]

    def suppliers(self, stype=None):
        if stype == "供应商":
            return [{"id": i, "supplier": "供应商%03d" % i} for i in range(1, 31)] + \
                   [{"id": 900, "supplier": "美宜佳商贸"}]
        return [{"id": i, "supplier": "客户%03d" % i} for i in range(1, 31)] + \
               [{"id": 900, "supplier": "永辉超市"}]

    def depots(self):
        return [{"id": i, "name": "仓库%02d" % i} for i in range(1, 21)] + [{"id": 900, "name": "原料仓"}]

    def accounts(self):
        return [{"id": i, "name": "账户%02d" % i} for i in range(1, 11)]

    def default_depot_name(self, direction="in"):
        return "原料仓" if direction == "in" else "成品仓"


class _BoomErp(object):
    """任何读取都抛错：验证上下文构建绝不因 ERP 异常而失败。"""

    def materials(self):
        raise RuntimeError("ERP 不可达")

    def suppliers(self, stype=None):
        raise RuntimeError("ERP 不可达")

    def depots(self):
        raise RuntimeError("ERP 不可达")

    def accounts(self):
        raise RuntimeError("ERP 不可达")

    def default_depot_name(self, direction="in"):
        raise RuntimeError("ERP 不可达")


def _omni_on():
    return mock.patch.object(cfgmod, "omni_config",
                             lambda: {"enabled": True, "compact_context": True})


def _prof():
    return {"model": "mock-native", "base_url": "http://x", "api_key": "k"}


class TestCompactContext(unittest.TestCase):
    def test_no_sql_ddl_by_default(self):
        ctx = ctxmod.build_compact_context(_StubErp(), "查一下可口可乐库存")
        self.assertFalse(ctxmod.contains_sql_ddl(ctx))
        self.assertNotIn("CREATE TABLE", ctx.upper())

    def test_only_2gram_hit_master_data_injected(self):
        ctx = ctxmod.build_compact_context(_StubErp(), "可口可乐还有多少库存")
        self.assertIn("可口可乐 500ml", ctx)
        self.assertNotIn("商品017", ctx)          # 未命中实体不得注入
        self.assertIn("今天：", ctx)
        self.assertIn("默认入库仓：原料仓", ctx)

    def test_master_section_capped_around_300_chars(self):
        ctx = ctxmod.build_compact_context(_StubErp(), "商品001 商品002 商品003 商品004 商品005")
        master = ctx.split("# 相关主数据参考", 1)[1]
        self.assertLessEqual(len(master), 400)

    def test_active_actions_summary_has_no_token(self):
        slots = [{
            "slot_index": 0, "kind": "bill.create", "domain": "purchase", "status": "draft",
            "action_draft": {"kind": "bill.create", "title": "采购订单草稿",
                             "summary": "新建采购订单 · 美宜佳商贸", "confirm_token": "SECRET-TOKEN-123"},
            "clarification": {},
        }]
        ctx = ctxmod.build_compact_context(_StubErp(), "把数量改成 60", active_actions=slots)
        self.assertIn("槽位#0", ctx)
        self.assertIn("bill.create", ctx)
        self.assertNotIn("SECRET-TOKEN-123", ctx)
        self.assertNotIn("confirm_token", ctx)

    def test_history_trimmed_to_recent_turns(self):
        hist = [{"role": "user", "content": "第%d轮" % i} for i in range(1, 11)]
        ctx = ctxmod.build_compact_context(None, "继续", history=hist)
        self.assertIn("第10轮", ctx)
        self.assertNotIn("第1轮", ctx)

    def test_erp_failure_degrades_to_minimal_context(self):
        ctx = ctxmod.build_compact_context(_BoomErp(), "查库存")
        self.assertIn("今天：", ctx)
        self.assertIn("未命中任何主数据", ctx)

    def test_legacy_context_conversation_bridge(self):
        legacy = ("# 当前日期\n今天：2026-12-14\n\n"
                  "# 当前会话（供代词、追问和草稿修正使用）\n用户：买 10 箱可乐\n助手：已生成草稿\n\n"
                  "# 系统主数据参考\n商品：可乐")
        hist = ctxmod.history_from_legacy_context(legacy)
        self.assertEqual([h["role"] for h in hist], ["user", "assistant"])
        self.assertIn("买 10 箱可乐", hist[0]["content"])

    def test_token_reduction_at_least_60_percent_vs_legacy_context(self):
        """精简上下文较旧 ask._context 降幅 ≥ 60%（Token 口径）。"""
        erp = _StubErp()
        query = "可口可乐还有多少库存"
        with mock.patch.object(askmod.dbmod, "schema_brief", lambda: ""):
            legacy = askmod._context(erp)
        compact = ctxmod.build_compact_context(erp, query)
        legacy_tok = llmmod._estimate_tokens(legacy)
        compact_tok = llmmod._estimate_tokens(compact)
        self.assertGreater(legacy_tok, 0)
        self.assertLessEqual(compact_tok, legacy_tok * 0.4,
                             "compact=%d legacy=%d" % (compact_tok, legacy_tok))
        # 旧基线在线上还额外注入 ~6.7KB 全库 DDL，实际降幅只会更大
        self.assertFalse(ctxmod.contains_sql_ddl(compact))


class TestPrefixCacheLayout(unittest.TestCase):
    def setUp(self):
        llmmod._quirks.clear()

    def _tools(self, obs=None):
        data = obs if obs is not None else {"stock": 50}
        return {
            "stock_query": {
                "desc": "查库存", "args_hint": "{}", "read_only": True,
                "args_schema": {"type": "object", "properties": {}},
                "run": lambda a: (data, "可乐库存 50 瓶"),
            },
        }

    def test_system_message_identical_across_requests(self):
        """messages[0] 必须 100% 静态：两次不同请求（不同 goal/工具/上下文）字节一致。"""
        seen = []

        def fake_tools(prof, messages, openai_tools, **kw):
            seen.append(messages[0]["content"])
            # 首轮零观察且正文带数字会被判为「网关静默忽略 tools」，这里用无数字正文
            return {"content": "库存已查到，详见观察", "tool_calls": []}

        with _omni_on(), mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            agentmod.run_agent("查可口可乐库存", self._tools(), max_steps=2, native_tools="auto",
                               context_block="# 当前日期\n今天：2026-12-14\n商品：可乐", erp=_StubErp())
            agentmod.run_agent("给美宜佳下采购单", self._tools({"debt": 100}), max_steps=3,
                               native_tools="auto", context_block="完全不同的旧上下文", erp=_StubErp())
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1], "system 消息跨请求必须字节一致")
        self.assertNotIn("2026-12-14", seen[0])
        self.assertNotIn("可口可乐", seen[0])

    def test_dynamic_context_lives_in_second_user_message(self):
        captured = {}

        def fake_tools(prof, messages, openai_tools, **kw):
            captured["messages"] = copy.deepcopy(messages)
            # 首轮零观察且正文带数字会被判为「网关静默忽略 tools」，这里用无数字正文
            return {"content": "库存已查到，详见观察", "tool_calls": []}

        with _omni_on(), mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            agentmod.run_agent("查可口可乐库存", self._tools(), max_steps=2, native_tools="auto",
                               context_block="# 当前日期\n今天：2026-12-14", erp=_StubErp())
        msgs = captured["messages"]
        self.assertEqual(msgs[0]["role"], "system")
        self.assertEqual(msgs[1]["role"], "user")
        self.assertIn("可口可乐 500ml", msgs[1]["content"])
        self.assertIn("# 用户需求", msgs[1]["content"])

    def test_history_messages_are_append_only(self):
        """早期 role="tool" 消息在后续轮次字节完全不变（KV Prefix Cache 不失效）。"""
        snapshots = []

        def fake_tools(prof, messages, openai_tools, **kw):
            snapshots.append(copy.deepcopy(messages))
            if len(snapshots) == 1:
                return {"content": "", "tool_calls": [
                    {"id": "c1", "name": "stock_query", "arguments": {}}]}
            if len(snapshots) == 2:
                return {"content": "", "tool_calls": [
                    {"id": "c2", "name": "stock_query", "arguments": {"material": "可乐"}}]}
            # 首轮零观察且正文带数字会被判为「网关静默忽略 tools」，这里用无数字正文
            return {"content": "库存已查到，详见观察", "tool_calls": []}

        with _omni_on(), mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            out = agentmod.run_agent("查可口可乐库存", self._tools(), max_steps=4,
                                     native_tools="auto", erp=_StubErp())
        self.assertTrue(out["ok"])
        self.assertGreaterEqual(len(snapshots), 3)
        first_tool = None
        for i in range(1, len(snapshots)):
            prev, cur = snapshots[i - 1], snapshots[i]
            self.assertEqual(cur[:len(prev)], prev,
                             "第 %d 轮不得回改任何早期消息" % (i + 1))
        for m in snapshots[1]:
            if m.get("role") == "tool":
                first_tool = m
                break
        self.assertIsNotNone(first_tool)
        for snap in snapshots[2:]:
            self.assertIn(first_tool, snap, "首轮 tool 消息必须原样保留")

    def test_write_once_ingestion_cap_and_full_grounding(self):
        """观察首次入栈裁剪到 ≤1500 字/≤20 行，但接地仍用全量 observations（R10）。"""
        big_rows = [{"idx": i, "val": i * 10} for i in range(1, 51)]
        big_rows[44]["val"] = 98765.43
        full_obs = {"rows": big_rows}
        captured = []

        def fake_tools(prof, messages, openai_tools, **kw):
            captured.append(copy.deepcopy(messages))
            if len(captured) == 1:
                return {"content": "", "tool_calls": [
                    {"id": "c1", "name": "stock_query", "arguments": {}}]}
            return {"content": "第 45 行的金额为 98765.43 元。", "tool_calls": []}

        with _omni_on(), mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            out = agentmod.run_agent("查第45行", self._tools(full_obs), max_steps=3,
                                     native_tools="auto", erp=_StubErp())
        tool_msgs = [m for m in captured[1] if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        content = tool_msgs[0]["content"]
        self.assertLessEqual(len(content), agentmod.INGEST_MAX_CHARS + 20)
        self.assertIn('"_truncated": 50', content)
        self.assertNotIn("98765.43", content)          # 裁剪只影响 LLM 上下文
        self.assertTrue(out["grounded"])               # 接地仍用全量观察
        self.assertIn("98765.43", out["answer"])

    def test_legacy_layout_unchanged_when_omni_disabled(self):
        """omni.enabled=False：system 仍带 sticky、上下文仍在首条 user（R6 向后兼容）。"""
        captured = []

        def fake_tools(prof, messages, openai_tools, **kw):
            captured.append(copy.deepcopy(messages))
            # 首轮零观察且正文带数字会被判为「网关静默忽略 tools」，这里用无数字正文
            return {"content": "库存已查到，详见观察", "tool_calls": []}

        with mock.patch.object(cfgmod, "omni_config", lambda: {"enabled": False}), \
             mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            agentmod.run_agent("查库存", self._tools(), max_steps=2, native_tools="auto",
                               context_block="LEGACY_CTX", sticky_context="STICKY_SQL")
        self.assertIn("STICKY_SQL", captured[0][0]["content"])
        self.assertIn("LEGACY_CTX", captured[0][1]["content"])


class TestJsonLoopAppendOnly(unittest.TestCase):
    def setUp(self):
        llmmod._quirks.clear()

    def test_json_loop_static_system_and_append_only(self):
        tools = {"echo": {"desc": "回显", "args_hint": "{}",
                          "run": lambda a: ({"value": 102}, "库存 102 瓶")}}
        snapshots = []

        def fake_chat(prof, msgs, **kw):
            snapshots.append(copy.deepcopy(msgs))
            if len(snapshots) == 1:
                return json.dumps({"thought": "查", "tool": "echo", "args": {}}, ensure_ascii=False)
            return json.dumps({"thought": "答", "final": "还有 102 瓶"}, ensure_ascii=False)

        with _omni_on(), mock.patch.object(cfgmod, "agent_profile", lambda: _prof()), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("库存还有多少", tools, max_steps=3, native_tools="off")
        self.assertTrue(out["ok"])
        self.assertEqual(snapshots[0][0]["role"], "system")
        self.assertEqual(snapshots[0][1]["role"], "user")
        # v8 起 JSON 循环与 native 共用同一份系统提示（core.prompts.V8_JSON_SYSTEM）
        self.assertIn("铁律", snapshots[0][0]["content"])
        self.assertIn("# 工具目录", snapshots[0][1]["content"])
        self.assertEqual(snapshots[0][0]["content"], agentmod._STATIC_LOOP_SYSTEM)
        for i in range(1, len(snapshots)):
            prev, cur = snapshots[i - 1], snapshots[i]
            self.assertEqual(cur[:len(prev)], prev, "JSON 循环同样不得回改早期消息")


if __name__ == "__main__":
    unittest.main()
