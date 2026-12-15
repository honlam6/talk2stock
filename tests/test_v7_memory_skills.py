#!/usr/bin/env python3
"""v7 业务规则记忆（Business Memory）与经营 SOP 技能库单元测试。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
APP_DIR = os.path.join(ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from app.core import config as cfgmod
from app.core import memory as memmod
from app.core import skills as skillmod
from app.core import tools as toolsmod
from app.core.agents import single_core as scmod
import server as srvmod


class TestV7MemoryAndSkills(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._patcher = mock.patch.object(cfgmod, "data_dir", return_value=self._tmp.name)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        self._tmp.cleanup()

    def test_memory_crud_and_matching(self):
        r1 = memmod.save_memory("美宜佳默认月结30天，入库优先放一仓", category="party_rule", subject="美宜佳")
        self.assertTrue(r1["ok"] and r1["created"])
        r2 = memmod.save_memory("金额汇报优先附带万元换算", category="ops_pref", subject="全局")
        self.assertTrue(r2["ok"] and r2["created"])
        # 去重更新
        r1_dup = memmod.save_memory("美宜佳默认月结30天，入库优先放一仓", category="party_rule", subject="美宜佳")
        self.assertTrue(r1_dup["ok"] and not r1_dup["created"])
        self.assertEqual(len(memmod.list_memories()), 2)

        # 问美宜佳：两条都命中，美宜佳专属规则排第一
        matched, block = memmod.match_memory_for_prompt("从美宜佳进货30箱可乐")
        self.assertEqual(len(matched), 2)
        self.assertEqual(matched[0]["subject"], "美宜佳")
        self.assertIn("美宜佳默认月结30天", block)
        self.assertIn("万元换算", block)

        # 删一条
        dres = memmod.delete_memory(r1["item"]["id"])
        self.assertTrue(dres["ok"])
        self.assertEqual(len(memmod.list_memories()), 1)

    def test_skills_builtin_custom_and_matching(self):
        all_sk = skillmod.list_skills()
        self.assertGreaterEqual(len(all_sk), 4)
        ids = {s["id"] for s in all_sk}
        self.assertIn("low_stock_restock", ids)
        self.assertIn("daily_boss_brief", ids)

        # 内置不可删除
        del_b = skillmod.delete_skill("low_stock_restock")
        self.assertFalse(del_b["ok"])

        # 匹配内置 SOP
        sk, blk = skillmod.match_skill_for_prompt("帮我做一次低库存补货巡检")
        self.assertIsNotNone(sk)
        self.assertEqual(sk["id"], "low_stock_restock")
        self.assertIn("low_stock", blk)

        # 新增自定义 SOP 并触发匹配
        cs = skillmod.save_skill(
            name="周五库存资金核对",
            prompt="1. 查低库存；2. 查资金余额；3. 输出总结",
            triggers=["周五核对", "周末盘点"],
            tools_hint=["low_stock", "account_balance"],
        )
        self.assertTrue(cs["ok"] and cs["created"])
        sk2, blk2 = skillmod.match_skill_for_prompt("执行周五核对")
        self.assertIsNotNone(sk2)
        self.assertEqual(sk2["id"], cs["item"]["id"])
        self.assertIn("周五库存资金核对", blk2)

        # 删除自定义 SOP
        del_c = skillmod.delete_skill(cs["item"]["id"])
        self.assertTrue(del_c["ok"])

    def test_memory_skills_tools_registered_in_deferred_pool(self):
        toolsmod.ensure_loaded()
        for tname in ("memory_list", "memory_save", "memory_delete", "skill_list", "skill_save"):
            sp = toolsmod.REGISTRY.get(tname)
            self.assertIsNotNone(sp, f"缺少工具 {tname}")
            self.assertTrue(sp.read_only)
            self.assertEqual(sp.risk, "L0")
            # 确保不占常驻 CORE_READONLY_TOOLS 槽位（零日常 token 开销）
            self.assertNotIn(tname, scmod.CORE_READONLY_TOOLS)

        # 端到端调用工具
        ctx = toolsmod.ToolContext()
        obs, note = toolsmod.REGISTRY.get("memory_save").handler(
            {"rule": "张记超市默认走二仓", "category": "party_rule", "subject": "张记超市"}, ctx
        )
        self.assertTrue(obs["ok"])
        self.assertIn("张记超市", note)
        obs_l, _ = toolsmod.REGISTRY.get("memory_list").handler({"query": "张记"}, ctx)
        self.assertEqual(obs_l["count"], 1)

    def test_server_v2_memory_and_skills_endpoints(self):
        res_post = srvmod.api_v2_memory_post({}, {
            "rule": "可乐默认单位为箱",
            "category": "material_alias",
            "subject": "可乐",
        })
        self.assertTrue(res_post["ok"])
        mid = res_post["item"]["id"]

        res_get = srvmod.api_v2_memory_get({"query": ["可乐"]}, {})
        self.assertTrue(res_get["ok"])
        self.assertEqual(res_get["count"], 1)

        res_del = srvmod.api_v2_memory_delete({"id": [mid]}, {})
        self.assertTrue(res_del["ok"])

        sk_get = srvmod.api_v2_skills_get({}, {})
        self.assertTrue(sk_get["ok"])
        self.assertGreaterEqual(sk_get["count"], 4)

        sk_post = srvmod.api_v2_skills_post({}, {
            "name": "临时巡检SOP",
            "prompt": "查看今日销售和低库存预警",
            "triggers": ["临时巡检"],
        })
        self.assertTrue(sk_post["ok"])
        sid = sk_post["item"]["id"]
        sk_del = srvmod.api_v2_skills_delete({"id": [sid]}, {})
        self.assertTrue(sk_del["ok"])

    def test_single_core_injects_memory_and_skill_into_rules_and_span(self):
        memmod.save_memory("美宜佳默认月结30天", category="party_rule", subject="美宜佳")
        captured = {}
        events = []

        def fake_run_agent(goal, run_tools, **kw):
            captured["domain_rules"] = kw.get("domain_rules", "")
            captured["deferred_tools"] = list((kw.get("deferred_tools") or {}).keys())
            return {
                "ok": True,
                "answer": "已完成低库存补货巡检。",
                "steps": [],
                "observations": [],
                "tokens": {"prompt": 100, "completion": 20},
                "meta": {"llm_calls": 1, "deferred_tools_loaded": []},
            }

        with mock.patch("app.core.agent.run_agent", side_effect=fake_run_agent):
            res = scmod.run_single_core_ask(
                text="帮我做一次低库存补货巡检，重点看美宜佳供货",
                prof={"model": "test-model"},
                erp=None,
                history=[],
                prev_slots=[],
                eff_perm=None,
                omni_cfg={"single_core_lazy_tools": True, "compact_context": True},
                native_mode="auto",
                emit=events.append,
                base_context="",
                images=None,
                previous_draft=None,
                attachments=None,
                draft_events=[],
                action_events=[],
            )
        self.assertTrue(res["ok"])
        self.assertIn("美宜佳默认月结30天", captured["domain_rules"])
        self.assertIn("低库存补货巡检", captured["domain_rules"])
        self.assertIn("memory_save", captured["deferred_tools"])
        self.assertIn("skill_save", captured["deferred_tools"])
        self.assertEqual(res["meta"]["matched_skill"], "low_stock_restock")
        self.assertEqual(len(res["meta"]["matched_memories"]), 1)
        span_starts = [e for e in events if e.get("type") == "span_start"]
        self.assertEqual(len(span_starts), 1)
        self.assertEqual(span_starts[0]["architecture"], "single_core")
        self.assertEqual(span_starts[0]["matched_skill"]["id"], "low_stock_restock")


if __name__ == "__main__":
    unittest.main()
