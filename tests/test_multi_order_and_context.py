#!/usr/bin/env python3
"""v8 多单起草、上下文管理、门面参数合成与结构化澄清回归测试。"""
import json
import os
import sys
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agent as agentmod
from core import ask as askmod
from core import config as cfgmod
from core import context_builder as ctxmod
from core import llm as llmmod
from core import tools as toolsmod
from core.tools import v8_facade as facademod


class TestMultiOrderAndContext(unittest.TestCase):
    def setUp(self):
        toolsmod.ensure_loaded()

    def test_v8_facade_structured_params_synthesize_text_without_stray_error(self):
        """v9：draft_bill 收到结构化字段（biz/party/items/depot）时直达 bill.create；无 items 时仍合成 text 派发 legacy draft_order。"""
        from core import actions as actmod
        sp = next(s for s in facademod.V8_FACADE_SPECS if s.name == "draft_bill")
        captured = {}

        def fake_resolve(kind, payload, erp, **kw):
            captured["kind"] = kind
            captured["payload"] = dict(payload)
            return {
                "kind": kind, "domain": "purchase", "risk": "L1", "title": "采购入库单",
                "summary": "向华东商贸采购可口可乐 100 瓶", "payload": payload,
                "warnings": [], "errors": [],
            }

        ctx = toolsmod.ToolContext(erp=None, omni_cfg={"enabled": True, "write_levels": ["L1", "L2"], "domains": ["core", "purchase", "sales"]})
        with mock.patch.object(actmod, "resolve_action", side_effect=fake_resolve), \
             mock.patch("core.gate.issue_v2", return_value="T1"):
            res = sp.handler(
                {
                    "kind": "order",
                    "biz": "purchase_in",
                    "party": "华东商贸",
                    "depot": "总仓",
                    "items": [{"name": "可口可乐 500ml", "qty": 100, "unit": "瓶", "price": 3.5}],
                },
                ctx,
            )
        self.assertIsInstance(res, tuple)
        self.assertNotIn("error", res[0])
        self.assertEqual(captured["kind"], "bill.create")
        self.assertEqual(captured["payload"]["party"], "华东商贸")
        self.assertEqual(captured["payload"]["items"][0]["name"], "可口可乐 500ml")

    def test_multi_order_goal_does_not_terminate_after_first_draft(self):
        """v9：移除 _is_multi_order_goal 正则与首单强截断，连续起草多张单后再统一汇总。"""
        calls = []

        def fake_draft(args):
            calls.append(args)
            idx = len(calls)
            return (
                {"drafted": True, "summary": f"单据{idx}"},
                f"已生成草稿{idx}",
                {"action_draft": {"kind": "bill.create", "summary": f"单据{idx}", "semantic_key": f"k{idx}"},
                 "confirm_token": f"TOK{idx}"},
            )

        tools = {
            "draft_bill": {
                "desc": "起草单据",
                "args_hint": "{}",
                "read_only": False,
                "terminal_on_draft": True,
                "args_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
                "run": fake_draft,
            }
        }
        replies = [
            {"content": "", "tool_calls": [{"id": "c1", "name": "draft_bill", "arguments": {"text": "采购可乐100瓶"}}]},
            {"content": "", "tool_calls": [{"id": "c2", "name": "draft_bill", "arguments": {"text": "卖给永辉抽纸20箱"}}]},
            {"content": "已为您起草两张草稿（单据1、单据2），请核对确认。", "tool_calls": []},
        ]
        prof = {"base_url": "http://mock", "model": "mock-m"}
        with mock.patch.object(cfgmod, "agent_profile", return_value=prof), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=replies) as m_chat:
            res = agentmod.run_agent(
                "采购可乐100瓶，同时卖给永辉超市抽纸20箱",
                tools,
                max_steps=5,
                native_tools="on",
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(m_chat.call_count, 3)
        self.assertIn("两张草稿", res["answer"])

    def test_ask_user_terminates_cleanly_with_clarification(self):
        """ask_user 结构化澄清应干净收尾并透传 clarifications。"""
        sp = next(s for s in facademod.V8_FACADE_SPECS if s.name == "ask_user")
        ctx = toolsmod.ToolContext(erp=None)
        tools = toolsmod.to_agent_tools([sp], ctx)
        replies = [
            {
                "content": "",
                "tool_calls": [{
                    "id": "c1",
                    "name": "ask_user",
                    "arguments": {
                        "question": "请问要查哪一个规格的可乐？",
                        "field": "material",
                        "options": [
                            {"label": "可口可乐 500ml", "value": "可口可乐 500ml"},
                            {"label": "可口可乐 330ml", "value": "可口可乐 330ml"},
                        ],
                    },
                }],
            },
            {"content": "请点击下方选项选择要查询的可乐规格。", "tool_calls": []},
        ]
        prof = {"base_url": "http://mock", "model": "mock-m"}
        with mock.patch.object(cfgmod, "agent_profile", return_value=prof), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=replies) as m_chat:
            res = agentmod.run_agent("查可乐库存", tools, max_steps=4, native_tools="on")
        self.assertTrue(res["ok"])
        # v9：ask_user 不再直接短路丢弃已读结果，而是触发一次无工具合成收尾
        self.assertEqual(m_chat.call_count, 2)
        self.assertTrue(res["meta"].get("synthesized"))
        self.assertEqual(len(res.get("clarifications") or []), 1)
        self.assertEqual(res["clarifications"][0]["question"], "请问要查哪一个规格的可乐？")

    def test_compact_context_carries_over_recent_turn_entities_and_slot_details(self):
        """上下文构建应利用 recent_text 命中前序轮次实体，并在活跃草稿摘要中保留关键业务字段且不泄露 token。"""
        class _FakeErp:
            def materials(self):
                return [{"id": 1, "name": "可口可乐", "model": "500ml", "unit": "瓶"}]
            def depots(self):
                return [{"id": 1, "name": "总仓"}]
            def suppliers(self, ptype):
                return [{"id": 10, "supplier": "永辉超市"}] if ptype == "客户" else [{"id": 20, "supplier": "华东商贸"}]
            def accounts(self):
                return [{"id": 1, "name": "对公银行"}]

        active = [{
            "slot_index": 0,
            "status": "draft",
            "confirm_token": "SECRET_TOK_123",
            "action_draft": {
                "kind": "bill.create",
                "summary": "销售出库单",
                "payload": {
                    "party": "永辉超市",
                    "depot": "总仓",
                    "total": 350.0,
                    "items": [{"name": "可口可乐 500ml", "qty": 100, "unit": "瓶", "price": 3.5}],
                },
            },
        }]
        ctx_text = ctxmod.build_compact_context(
            _FakeErp(),
            "把它改成80瓶",
            None,
            active,
            recent_text="卖给永辉超市100瓶可口可乐",
        )
        self.assertIn("可口可乐", ctx_text)
        self.assertIn("永辉超市", ctx_text)
        self.assertIn("总仓", ctx_text)
        self.assertNotIn("SECRET_TOK_123", ctx_text)

    def test_stock_query_variants_compat_and_sse_clarification(self):
        """_stock_query_variants 保持 2 元组兼容，同时 _t_stock_query 透传 clarification 3 元组。"""
        class _VarErp:
            def find_material(self, name):
                return {"id": 1, "name": "可口可乐", "model": "500ml", "unit": "瓶"}, "exact"
            def materials(self):
                return [
                    {"id": 1, "name": "可口可乐", "model": "500ml", "unit": "瓶"},
                    {"id": 2, "name": "可口可乐", "model": "330ml", "unit": "罐"},
                ]
            def depots(self):
                return [{"id": 1, "name": "总仓"}]
            def stock(self, mid, did):
                return 50.0 if mid == 1 else 20.0

        res2 = askmod._stock_query({"material": "可口可乐"}, _VarErp())
        self.assertEqual(len(res2), 2)
        self.assertIn("clarification", res2[0])

        sp = toolsmod.REGISTRY.get("stock_query")
        ctx = toolsmod.ToolContext(erp=_VarErp())
        res3 = sp.handler({"material": "可口可乐"}, ctx)
        self.assertEqual(len(res3), 3)
        self.assertIn("clarification", res3[2])


if __name__ == "__main__":
    unittest.main()
