#!/usr/bin/env python3
"""WP-4 / M5：previous_actions 透传、多槽位局部修订与同轮多单语义去重单测。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import actions as actionsmod  # noqa: E402
from core import agent as agentmod  # noqa: E402
from core import agents as agentsmod  # noqa: E402
from core import ask as askmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import contracts as contractsmod  # noqa: E402
from core import gate as gatemod  # noqa: E402
from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod  # noqa: E402
from core.actions import base as actions_base  # noqa: E402


class _RevisionErp(object):
    def materials(self):
        return [{"id": 10, "name": "可乐", "unit": "瓶"}]

    def suppliers(self, ptype=None):
        return [{"id": 5, "supplier": "永辉超市"}]

    def depots(self):
        return [{"id": 1, "name": "原料仓"}, {"id": 2, "name": "成品仓"}]

    def accounts(self):
        return [{"id": 25, "name": "基本户"}]

    def find_party(self, name, ptype):
        return {"id": 5, "supplier": name}, "exact"

    def find_depot(self, name):
        return {"id": 1, "name": name}, "exact"

    def default_depot_name(self, direction):
        return "原料仓"

    def find_material(self, name):
        return {"id": 10, "name": name, "unit": "瓶"}, "exact"

    def stock(self, mid, did):
        return 100

    def default_account_id(self, preferred=None):
        return 25


def _bill_slot(idx=0, title="采购单A"):
    payload = {
        "biz": "purchase_in", "party": "永辉超市", "depot": "原料仓",
        "oper_time": "2026-12-14 10:00:00",
        "items": [{"name": "可乐", "qty": 10, "unit": "瓶", "price": 24}],
    }
    act = {
        "id": "slot-a", "kind": "bill.create", "domain": "purchase", "risk": "L1",
        "title": title,
        "payload": payload,
        "target": {"organ_id": 5, "depot_id": 1},
        "before": None,
    }
    act["semantic_key"] = actions_base.semantic_key(act)
    return {
        "slot_index": idx, "kind": "bill.create", "domain": "purchase",
        "status": "draft", "action_draft": act, "clarification": {},
        "partial_failures": [],
    }


def _finance_slot(idx=1):
    act = {
        "id": "slot-b", "kind": "finance.create", "domain": "finance", "risk": "L1",
        "title": "收款单B", "marker": "keep-me",
        "payload": {"ftype": "money_in", "party": "永辉超市",
                    "bill_time": "2026-12-14 10:00:00", "amount": 100},
        "target": {"organ_id": 5},
    }
    act["semantic_key"] = actions_base.semantic_key(act)
    return {
        "slot_index": idx, "kind": "finance.create", "domain": "finance",
        "status": "draft", "action_draft": act, "clarification": {},
        "partial_failures": [],
    }


class TestWp4SlotsAndRevision(unittest.TestCase):
    def setUp(self):
        toolsmod.ensure_loaded()
        self._td = tempfile.TemporaryDirectory()
        self._old_data_dir = cfgmod.DATA_DIR
        cfgmod.DATA_DIR = self._td.name
        gatemod._KEY_CACHE.clear()
        self.prof = {"model": "hy4flash", "base_url": "http://localhost:9999/v1", "api_key": "k"}
        self.cfg = {
            "enabled": True,
            "write_levels": ["L1", "L2", "L3"],
            "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory",
                        "finance", "master", "report", "workflow", "analytics", "system"],
            "planner": "llm", "plan_confirm": False, "native_tools": "off",
            "max_tools_injected": 16, "max_wave_parallel": 6,
        }
        self.adm = permsmod.PermissionContext(login="admin", role="admin")

    def tearDown(self):
        cfgmod.DATA_DIR = self._old_data_dir
        gatemod._KEY_CACHE.clear()
        self._td.cleanup()

    def test_local_revision_only_resigns_target_slot(self):
        slots = [_bill_slot(0), _finance_slot(1)]
        orig_other = json.loads(json.dumps(slots[1]))
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.cfg), \
             mock.patch.object(agentmod, "run_agent", side_effect=AssertionError("确定性修订不应调 LLM")):
            res = agentsmod.run_omni_ask(
                "把第一张数量改成 80", erp=_RevisionErp(), perm_ctx=self.adm,
                previous_actions=slots,
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["route"], "omni_revision")
        self.assertEqual(res["meta"]["mode"], "revision")
        self.assertEqual(res["meta"]["target_slot_index"], 0)
        self.assertEqual(len(res["actions"]), 1)
        evt = res["actions"][0]
        self.assertEqual(evt["action_draft"]["kind"], "bill.create")
        self.assertTrue(evt.get("confirm_token"))
        self.assertEqual(evt["action_draft"]["payload"]["items"][0]["qty"], 80)
        self.assertEqual(evt["action_draft"]["payload"]["items"][0]["material_id"], 10)
        self.assertEqual(len(res["action_slots"]), 2)
        self.assertEqual(res["action_slots"][0]["status"], "draft")
        self.assertEqual(res["action_slots"][0]["action_draft"]["payload"]["items"][0]["qty"], 80)
        self.assertEqual(res["action_slots"][1], orig_other, "非目标槽位必须完好保留")
        for s in res["action_slots"]:
            self.assertEqual(contractsmod.ActionSlot.from_dict(s).validate(), [])

    def test_revision_ambiguous_same_kind_returns_clarification_and_preserves_slots(self):
        slots = [_bill_slot(0, "采购单A"), _bill_slot(1, "采购单B")]
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.cfg), \
             mock.patch.object(agentmod, "run_agent", side_effect=AssertionError("歧义修订不应调 LLM")):
            res = agentsmod.run_omni_ask(
                "把数量改成 80", erp=_RevisionErp(), perm_ctx=self.adm,
                previous_actions=slots,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["actions"], [])
        self.assertEqual(len(res["clarifications"]), 1)
        clar = res["clarifications"][0]
        self.assertEqual(clar["status"], "needs_clarification")
        self.assertEqual(clar.get("confirm_token"), "")
        self.assertEqual(len(clar["candidates"]), 2)
        self.assertEqual(res["action_slots"], slots, "歧义时必须原样保留全部槽位")

    def test_previous_action_and_previous_draft_compatibility(self):
        slot = _bill_slot(0)
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.cfg):
            r1 = agentsmod.run_omni_ask(
                "把数量改成 80", erp=_RevisionErp(), perm_ctx=self.adm,
                previous_action=slot,
            )
            r2 = agentsmod.run_omni_ask(
                "把数量改成 80", erp=_RevisionErp(), perm_ctx=self.adm,
                previous_draft=slot,
            )
            # 直接传 ActionDraft（无槽位包装）也应兼容
            r3 = agentsmod.run_omni_ask(
                "把数量改成 80", erp=_RevisionErp(), perm_ctx=self.adm,
                previous_draft=slot["action_draft"],
            )
        for r in (r1, r2, r3):
            self.assertTrue(r["ok"])
            self.assertEqual(len(r["action_slots"]), 1)
            self.assertEqual(r["action_slots"][0]["action_draft"]["payload"]["items"][0]["qty"], 80)

    def test_ask_passes_previous_actions_and_legacy_params(self):
        sentinel = {"ok": True, "sentinel": True}
        slot = _bill_slot(0)
        with mock.patch.object(cfgmod, "omni_enabled", lambda: True), \
             mock.patch.object(agentsmod, "run_omni_ask", return_value=sentinel) as m_run:
            out = askmod.ask(
                "把数量改成 80", previous_actions=[slot],
                previous_action=slot, previous_draft=slot,
            )
        self.assertIs(out, sentinel)
        kw = m_run.call_args.kwargs
        self.assertEqual(kw.get("previous_actions"), [slot])
        self.assertEqual(kw.get("previous_action"), slot)
        self.assertEqual(kw.get("previous_draft"), slot)

    def test_previous_slots_preserved_when_new_turn_adds_slot(self):
        old_slot = _finance_slot(0)
        orig_old = json.loads(json.dumps(old_slot))
        new_act = {
            "id": "new-bill", "kind": "bill.create", "domain": "purchase", "risk": "L1",
            "title": "新采购单",
            "payload": {"biz": "purchase_in", "party": "永辉超市",
                        "oper_time": "2026-12-14 12:00:00",
                        "items": [{"name": "可乐", "qty": 5, "unit": "瓶", "price": 24}]},
            "target": {"organ_id": 5, "depot_id": 1},
        }
        new_act["semantic_key"] = actions_base.semantic_key(new_act)
        plan = {"steps": [{
            "step": 1, "domain": "purchase", "mode": "write",
            "goal": "起草可乐采购订单", "depends_on": [],
        }]}

        def fake(goal, tools, **kw):
            ev = kw.get("on_event")
            if ev:
                ev({"type": "action_draft",
                    "payload": {"action_draft": new_act, "confirm_token": "tok-new"}})
            return {"ok": True, "answer": "已起草采购单。", "steps": [],
                    "observations": [{"drafted": True}], "tokens": {"prompt": 5, "completion": 2},
                    "meta": {"llm_calls": 1}, "grounded": True}

        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.cfg), \
             mock.patch.object(agentmod, "run_agent", side_effect=fake):
            res = agentsmod.run_omni_ask(
                "再起草一张可乐采购单", erp=_RevisionErp(), perm_ctx=self.adm,
                plan_override=plan, previous_actions=[old_slot],
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["action_slots"]), 2)
        self.assertEqual(res["action_slots"][0], orig_old, "旧槽位不得被新回合抹除")
        self.assertEqual(res["action_slots"][1]["action_draft"]["kind"], "bill.create")
        self.assertEqual(len(res["actions"]), 1)
        self.assertEqual(res["partial_failures"], [])

    def test_same_turn_different_date_or_price_orders_not_deduped(self):
        act1 = {
            "id": "o1", "kind": "bill.create", "domain": "purchase", "risk": "L1",
            "title": "昨天采购",
            "payload": {"biz": "purchase_in", "party": "永辉超市",
                        "oper_time": "2026-12-13 10:00:00",
                        "items": [{"name": "可乐", "qty": 10, "unit": "瓶", "price": 24}]},
            "target": {"organ_id": 5, "depot_id": 1},
        }
        act2 = {
            "id": "o2", "kind": "bill.create", "domain": "purchase", "risk": "L1",
            "title": "今天采购",
            "payload": {"biz": "purchase_in", "party": "永辉超市",
                        "oper_time": "2026-12-14 10:00:00",
                        "items": [{"name": "可乐", "qty": 10, "unit": "瓶", "price": 25}]},
            "target": {"organ_id": 5, "depot_id": 1},
        }
        act1["semantic_key"] = actions_base.semantic_key(act1)
        act2["semantic_key"] = actions_base.semantic_key(act2)
        plan = {"steps": [
            {"step": 1, "domain": "purchase", "mode": "write",
             "goal": "起草昨天 10 瓶 24 元采购单", "depends_on": []},
            {"step": 2, "domain": "purchase", "mode": "write",
             "goal": "起草今天 10 瓶 25 元采购单", "depends_on": []},
        ]}

        def fake(goal, tools, **kw):
            act = act1 if "昨天" in goal else act2
            ev = kw.get("on_event")
            if ev:
                ev({"type": "action_draft",
                    "payload": {"action_draft": act, "confirm_token": "tok-" + act["id"]}})
            return {"ok": True, "answer": "已起草采购单。", "steps": [],
                    "observations": [{"drafted": True}], "tokens": {"prompt": 5, "completion": 2},
                    "meta": {"llm_calls": 1}, "grounded": True}

        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.cfg), \
             mock.patch.object(agentmod, "run_agent", side_effect=fake):
            res = agentsmod.run_omni_ask(
                "昨天进 10 瓶 24 元，今天进 10 瓶 25 元", erp=_RevisionErp(),
                perm_ctx=self.adm, plan_override=plan,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["actions"]), 2, "不同日期/单价两张合法多单不得被误去重")
        self.assertEqual(len(res["action_slots"]), 2)
        self.assertEqual(res["meta"]["deduped_count"], 0)

    def test_top_level_fields_present_on_l4_and_plan_confirm(self):
        slots = [_bill_slot(0)]
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.cfg):
            r_l4 = agentsmod.run_omni_ask(
                "帮我把 admin 的登录密码改成 123456", erp=_RevisionErp(),
                perm_ctx=self.adm, previous_actions=slots,
            )
        self.assertEqual(r_l4["action_slots"], slots)
        self.assertEqual(r_l4["actions"], [])
        self.assertEqual(r_l4["clarifications"], [])
        self.assertEqual(r_l4["partial_failures"], [])

        plan_confirm_cfg = dict(self.cfg, plan_confirm=True, planner="keyword")
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: plan_confirm_cfg):
            r_pc = agentsmod.run_omni_ask(
                "先查永辉超市销售欠款再生成 100 元收款单", erp=_RevisionErp(),
                perm_ctx=self.adm, previous_actions=slots,
            )
        self.assertTrue(r_pc.get("need_plan_confirm"))
        self.assertEqual(r_pc["action_slots"], slots)
        self.assertEqual(r_pc["actions"], [])
        self.assertEqual(r_pc["clarifications"], [])
        self.assertEqual(r_pc["partial_failures"], [])


if __name__ == "__main__":
    unittest.main()


class TestWp4ClarifyingSlotRevision(unittest.TestCase):
    def setUp(self):
        toolsmod.ensure_loaded()
        self._td = tempfile.TemporaryDirectory()
        self._old_data_dir = cfgmod.DATA_DIR
        cfgmod.DATA_DIR = self._td.name
        gatemod._KEY_CACHE.clear()
        self.prof = {"model": "hy4flash", "base_url": "http://localhost:9999/v1", "api_key": "k"}
        self.cfg = {
            "enabled": True,
            "write_levels": ["L1", "L2", "L3"],
            "allow_l3_admin": True,
            "domains": ["core", "purchase", "sales", "retail", "inventory",
                        "finance", "master", "report", "workflow", "analytics", "system"],
            "planner": "llm", "plan_confirm": False, "native_tools": "off",
            "max_tools_injected": 16, "max_wave_parallel": 6,
        }
        self.adm = permsmod.PermissionContext(login="admin", role="admin")

    def tearDown(self):
        cfgmod.DATA_DIR = self._old_data_dir
        gatemod._KEY_CACHE.clear()
        self._td.cleanup()

    def test_clarifying_slot_revision_completes_to_resigned_draft(self):
        clar = contractsmod.ClarificationRequest(
            kind="finance.create", domain="finance",
            question="请提供收款金额", title="需要补充金额",
            missing_fields=[{"field": "amount", "label": "金额"}],
            partial_payload={"ftype": "money_in", "party": "永辉超市", "bill_time": "2026-12-14 10:00:00"},
        ).to_dict()
        slot = {
            "slot_index": 0, "kind": "finance.create", "domain": "finance",
            "status": "clarifying", "action_draft": {}, "clarification": clar,
            "partial_failures": [],
        }
        other = _bill_slot(1, "采购单B")
        orig_other = json.loads(json.dumps(other))
        with mock.patch.object(cfgmod, "agent_profile", lambda: self.prof), \
             mock.patch.object(cfgmod, "omni_config", lambda cfg=None: self.cfg):
            res = agentsmod.run_omni_ask(
                "把金额改成 200", erp=_RevisionErp(), perm_ctx=self.adm,
                previous_actions=[slot, other],
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["action_slots"][0]["status"], "draft")
        self.assertEqual(res["action_slots"][0]["action_draft"]["kind"], "finance.create")
        self.assertEqual(res["action_slots"][0]["action_draft"]["payload"]["rows"][0]["eachAmount"], 200)
        self.assertTrue(res["actions"][0].get("confirm_token"))
        self.assertEqual(res["action_slots"][1], orig_other)
