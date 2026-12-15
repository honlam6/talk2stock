#!/usr/bin/env python3
"""ActionDraft 解析/执行契约单测（14 类单据、6 类财务、主数据、流转与权限约束）。"""
import json
import os
import sys
import tempfile
import unittest

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import actions as actmod  # noqa: E402
from core import config as cfgmod  # noqa: E402
from core import erp as erpmod  # noqa: E402
from core import gate as gatemod  # noqa: E402
from core import perms  # noqa: E402


class _FakeOmniErp(object):
    def __init__(self):
        self.calls = []
        self.bills_by_no = {
            "XSCK001": {"id": 101, "number": "XSCK001", "status": "0", "totalPrice": 100, "remark": "orig"},
            "XSCK002": {"id": 102, "number": "XSCK002", "status": "1", "totalPrice": 200, "remark": "audited"},
        }
        self.fin_by_no = {
            "SK001": {"id": 201, "billNo": "SK001", "status": "0", "totalPrice": 300, "remark": "old_fin"},
        }
        self.masters = {"supplier": {5: {"id": 5, "supplier": "永辉超市", "telephone": "13800000000", "enabled": True}}}

    def ensure_login(self):
        return True

    def price_tax_flag(self):
        return False

    def default_account_id(self, preferred=None):
        return preferred or 25

    def default_depot_name(self, direction="in"):
        return "原料仓" if direction == "in" else "成品仓"

    def find_party(self, name, ptype):
        return {"id": 5, "supplier": name}, "exact"

    def ensure_party(self, name, ptype):
        return {"id": 5, "supplier": name}, False

    def find_depot(self, name):
        ids = {"原料仓": 1, "成品仓": 2}
        return {"id": ids.get(name, 3), "name": name}, "exact"

    def ensure_depot(self, name):
        return self.find_depot(name)[0], False

    def find_material(self, name):
        return {"id": 10, "name": name, "unit": "瓶", "unitId": 99, "barCode": "BC10"}, "exact"

    def material_by_id(self, mid):
        return {"id": mid, "name": "可乐", "unit": "瓶", "unitId": 99, "barCode": "BC10"}

    def ensure_material(self, name, unit="个"):
        return {"id": 10, "name": name, "unit": unit, "unitId": 99, "barCode": "BC10"}, False

    def unit_group_by_id(self, uid):
        return {"id": 99, "name": "瓶/箱", "basicUnit": "瓶", "otherUnit": "箱", "ratio": 12}

    def unit_allowed(self, grp, unit):
        return unit in ("瓶", "箱")

    def unit_ratio(self, grp, unit):
        return 12 if unit == "箱" else 1

    def material_barcode(self, mid, unit="个"):
        return "BC10_BOX" if unit == "箱" else "BC10"

    def _norm(self, s):
        return str(s or "").strip().lower()

    def stock(self, mid, did=None):
        return 100

    def accounts(self):
        return [{"id": 25, "name": "基本户"}, {"id": 26, "name": "微信账户"}]

    def in_out_items(self):
        return [{"id": 7, "name": "货款"}]

    def _req(self, path, method="GET", body=None):
        self.calls.append((method, path, body))
        if "/sequence/buildNumber" in path:
            return {"code": 200, "data": {"defaultNumber": "AUTO001"}}
        return {"code": 200, "data": {"ok": True}}

    def invalidate(self, prefix=""):
        pass

    def create_bill_v2(self, *a, **kw):
        return erpmod.JshERP.create_bill_v2(self, *a, **kw)

    def create_financial(self, *a, **kw):
        return erpmod.JshERP.create_financial(self, *a, **kw)

    def set_bill_status(self, ids, status):
        return erpmod.JshERP.set_bill_status(self, ids, status)

    def delete_bill(self, hid):
        return erpmod.JshERP.delete_bill(self, hid)

    def bill_detail_by_number(self, number):
        h = self.bills_by_no.get(number)
        return {"head": dict(h), "items": []} if h else None

    def master_get(self, ent, rid):
        return dict((self.masters.get(ent) or {}).get(rid) or {}) or None

    def master_update(self, ent, body):
        self.calls.append(("PUT", f"/{ent}/update", body))
        return {"ok": True, "entity": ent, "id": body.get("id")}

    def master_set_status(self, ent, ids, enabled):
        self.calls.append(("POST", f"/{ent}/batchSetStatus", {"ids": ids, "status": bool(enabled)}))
        return {"ok": True, "entity": ent, "ids": ids, "enabled": bool(enabled)}

    def financial_detail_by_number(self, bill_no):
        h = self.fin_by_no.get(bill_no)
        return {"head": dict(h), "items": []} if h else None

    def update_financial(self, hid, info, rows):
        self.calls.append(("PUT", "/accountHead/updateAccountHeadAndDetail", {"id": hid, "info": info}))
        return {"ok": True, "id": hid, "number": info.get("billNo", "")}


class TestActionsV2(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._old = cfgmod.DATA_DIR
        cfgmod.DATA_DIR = self._td.name
        gatemod._KEY_CACHE.clear()
        self.erp = _FakeOmniErp()
        self.admin_ctx = perms.PermissionContext(login="admin", role="admin")
        self.omni_cfg = {"enabled": True, "write_levels": ["L1", "L2"], "allow_l3_admin": True,
                         "domains": ["purchase", "sales", "retail", "inventory", "finance", "master", "workflow"]}

    def tearDown(self):
        cfgmod.DATA_DIR = self._old
        gatemod._KEY_CACHE.clear()
        self._td.cleanup()

    def test_money_out_rows_must_be_positive_while_header_negative(self):
        action = actmod.resolve_action("finance.create", {
            "ftype": "money_out", "party": "华南原料厂", "amount": 800,
            "account": "基本户", "target_bill_no": "CGRK001",
        }, erp=self.erp)
        prep = actmod.prepare_action(action, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(prep["ok"], prep.get("message"))
        res = actmod.execute_action(prep["confirm_token"], prep["action"], erp=self.erp,
                                    role="admin", perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(res["ok"])
        post = [c for c in self.erp.calls if c[0] == "POST" and "addAccountHeadAndDetail" in c[1]][-1]
        info = json.loads(post[2]["info"])
        rows = json.loads(post[2]["rows"])
        self.assertEqual(info["type"], "付款")
        self.assertEqual(info["totalPrice"], -800.0)
        self.assertEqual(info["changeAmount"], -800.0)
        self.assertEqual(rows[0]["eachAmount"], 800.0)   # 绝不能传负数
        self.assertEqual(rows[0]["billNumber"], "CGRK001")
        self.assertNotIn("tenantId", info)

    def test_giro_rejects_same_account(self):
        action = actmod.resolve_action("finance.create", {
            "ftype": "giro", "account": "基本户", "to_account_id": 25, "amount": 100,
        }, erp=self.erp)
        self.assertTrue(any("不能相同" in e for e in action["errors"]))

    def test_allocation_rejects_same_depot_and_executes_when_valid(self):
        bad = actmod.resolve_action("bill.create", {
            "biz": "allocation_out", "depot": "原料仓", "to_depot": "原料仓",
            "items": [{"name": "可乐", "qty": 5, "price": 2}],
        }, erp=self.erp)
        self.assertTrue(any("不能相同" in e for e in bad["errors"]))

        good = actmod.resolve_action("bill.create", {
            "biz": "allocation_out", "depot": "原料仓", "to_depot": "成品仓",
            "items": [{"name": "可乐", "qty": 5, "price": 2}],
        }, erp=self.erp)
        prep = actmod.prepare_action(good, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(prep["ok"], prep.get("message"))
        res = actmod.execute_action(prep["confirm_token"], prep["action"], erp=self.erp,
                                    role="admin", perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(res["ok"])
        post = [c for c in self.erp.calls if c[0] == "POST" and "addDepotHeadAndDetail" in c[1]][-1]
        info = json.loads(post[2]["info"])
        rows = json.loads(post[2]["rows"])
        self.assertEqual(info["subType"], "调拨")
        self.assertEqual(rows[0]["depotId"], 1)
        self.assertEqual(rows[0]["anotherDepotId"], 2)

    def test_assemble_requires_both_mtypes(self):
        action = actmod.resolve_action("bill.create", {
            "biz": "assemble", "depot": "成品仓",
            "items": [
                {"name": "礼盒", "qty": 1, "price": 20, "m_type": "组合件"},
                {"name": "可乐", "qty": 2, "price": 3, "m_type": "普通子件"},
            ],
        }, erp=self.erp)
        self.assertEqual(action["errors"], [])

    def test_void_audited_bill_rejected_and_unaudited_requires_admin_confirm_code(self):
        audited = actmod.resolve_action("bill.void", {"number": "XSCK002", "reason": "误录"}, erp=self.erp)
        self.assertTrue(any("已审核" in e for e in audited["errors"]))

        unaudited = actmod.resolve_action("bill.void", {"number": "XSCK001", "reason": "误录"}, erp=self.erp)
        self.assertEqual(unaudited["errors"], [])
        self.assertEqual(unaudited["confirm_code"], "XSCK001")
        prep = actmod.prepare_action(unaudited, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(prep["ok"])

        # 错误确认码被拦
        bad = actmod.execute_action(prep["confirm_token"], prep["action"], erp=self.erp,
                                    confirm_code="BAD", role="admin",
                                    perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertFalse(bad["ok"])
        # 正确确认码放行
        ok = actmod.execute_action(prep["confirm_token"], prep["action"], erp=self.erp,
                                   confirm_code="XSCK001", role="admin",
                                   perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(ok["ok"])

    def test_master_update_diff_and_optimistic_lock(self):
        act = actmod.resolve_action("master.update", {
            "entity": "supplier", "id": 5, "changes": {"telephone": "13900001111"}, "reason": "客户换号",
        }, erp=self.erp)
        self.assertEqual(act["diff"][0]["before"], "13800000000")
        self.assertEqual(act["diff"][0]["after"], "13900001111")
        prep = actmod.prepare_action(act, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(prep["ok"])
        # 并发修改了源档案
        self.erp.masters["supplier"][5]["telephone"] = "13799998888"
        res = actmod.execute_action(prep["confirm_token"], prep["action"], erp=self.erp,
                                    role="admin", perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertFalse(res["ok"])
        self.assertIn("修改", res["message"])

    def test_all_14_bill_types_and_6_financial_types_resolve_and_execute(self):
        for biz in erpmod.BILL_TYPES_EXTENDED:
            payload = {
                "biz": biz,
                "party": "测试往来单位",
                "depot": "原料仓",
                "to_depot": "成品仓",
                "items": [{"name": "可乐", "qty": 2, "price": 5, "m_type": "组合件"}],
            }
            if biz in ("assemble", "disassemble"):
                payload["items"].append({"name": "瓶盖", "qty": 2, "price": 1, "m_type": "普通子件"})
            act = actmod.resolve_action("bill.create", payload, erp=self.erp)
            self.assertEqual(act["errors"], [], f"{biz} errors: {act['errors']}")
            prep = actmod.prepare_action(act, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
            self.assertTrue(prep["ok"], f"{biz} prepare failed: {prep.get('message')}")
            res = actmod.execute_action(prep["confirm_token"], prep["action"], erp=self.erp,
                                        role="admin", perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
            self.assertTrue(res["ok"], f"{biz} execute failed: {res.get('message')}")

        for ftype in erpmod.FINANCIAL_TYPES:
            payload = {
                "ftype": ftype,
                "party": "测试往来单位",
                "account": "基本户",
                "to_account_id": 26,
                "in_out_item_id": 7,
                "amount": 50,
            }
            act = actmod.resolve_action("finance.create", payload, erp=self.erp)
            self.assertEqual(act["errors"], [], f"{ftype} errors: {act['errors']}")
            prep = actmod.prepare_action(act, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
            self.assertTrue(prep["ok"], f"{ftype} prepare failed: {prep.get('message')}")
            res = actmod.execute_action(prep["confirm_token"], prep["action"], erp=self.erp,
                                        role="admin", perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
            self.assertTrue(res["ok"], f"{ftype} execute failed: {res.get('message')}")

    def test_multi_unit_sub_barcode_link_conflict_finance_update_and_master_toggle(self):
        # 1. 副单位条码应命中 BC10_BOX 而非基本单位 BC10
        act_box = actmod.resolve_action("bill.create", {
            "biz": "sale_out", "party": "永辉超市", "depot": "成品仓",
            "items": [{"name": "可乐", "qty": 2, "unit": "箱", "price": 36}],
        }, erp=self.erp)
        prep_box = actmod.prepare_action(act_box, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(prep_box["ok"])
        res_box = actmod.execute_action(prep_box["confirm_token"], prep_box["action"], erp=self.erp,
                                        role="admin", perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(res_box["ok"])
        last_post = [c for c in self.erp.calls if c[0] == "POST" and "addDepotHeadAndDetail" in c[1]][-1]
        rows = json.loads(last_post[2]["rows"])
        self.assertEqual(rows[0]["unit"], "箱")
        self.assertEqual(rows[0]["barCode"], "BC10_BOX")

        # 2. 同时传入 link_number 与 link_apply 必须拒绝
        with self.assertRaises(erpmod.ErpError):
            self.erp.create_bill_v2("purchase_in", 5, rows, link_number="CGDD1", link_apply="QGD1")

        # 3. finance.update L2
        fin_u = actmod.resolve_action("finance.update", {
            "number": "SK001", "changes": {"remark": "new_fin"}, "reason": "补全摘要",
        }, erp=self.erp)
        self.assertEqual(fin_u["errors"], [])
        self.assertEqual(fin_u["diff"][0]["after"], "new_fin")
        prep_fu = actmod.prepare_action(fin_u, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(prep_fu["ok"])
        res_fu = actmod.execute_action(prep_fu["confirm_token"], prep_fu["action"], erp=self.erp,
                                       role="admin", perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(res_fu["ok"])

        # 4. master.toggle L2
        mt = actmod.resolve_action("master.toggle", {
            "entity": "supplier", "id": 5, "enabled": False, "reason": "暂停合作",
        }, erp=self.erp)
        self.assertEqual(mt["errors"], [])
        prep_mt = actmod.prepare_action(mt, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(prep_mt["ok"])
        res_mt = actmod.execute_action(prep_mt["confirm_token"], prep_mt["action"], erp=self.erp,
                                       role="admin", perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(res_mt["ok"])

    def test_execute_l2_fails_closed_when_erp_lookup_raises(self):
        from unittest import mock
        act = actmod.resolve_action("bill.audit", {"number": "XSCK001", "reason": "复核"}, erp=self.erp)
        prep = actmod.prepare_action(act, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(prep["ok"])
        before_calls = len(self.erp.calls)
        with mock.patch("core.actions.fetch_live_before", side_effect=RuntimeError("ERP timeout")):
            res = actmod.execute_action(prep["confirm_token"], prep["action"], erp=self.erp,
                                        role="admin", perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertFalse(res["ok"])
        self.assertIn("无法现查", res["message"])
        self.assertEqual(len(self.erp.calls), before_calls)
        audit_path = os.path.join(cfgmod.data_dir(), "audit.jsonl")
        with open(audit_path, encoding="utf-8") as f:
            events = [json.loads(ln)["event"] for ln in f if ln.strip()]
        self.assertIn("action_commit_rejected", events)

    def test_snapshot_roundtrip_stable_for_every_l2_l3_kind(self):
        from core.actions.workflow import fetch_live_before
        self.erp.fin_by_no["SK002"] = {"id": 202, "billNo": "SK002", "status": "1", "totalPrice": 400, "remark": "audited_fin"}
        cases = [
            ("bill.update", {"number": "XSCK001", "changes": {"remark": "new"}, "reason": "改备注"}),
            ("bill.audit", {"number": "XSCK001", "reason": "审核"}),
            ("bill.unaudit", {"number": "XSCK002", "reason": "反审核"}),
            ("finance.audit", {"number": "SK001", "reason": "审核财务"}),
            ("finance.unaudit", {"number": "SK002", "reason": "反审核财务"}),
            ("finance.update", {"number": "SK001", "changes": {"remark": "new_f"}, "reason": "改财务"}),
            ("order.close", {"number": "XSCK002", "order_kind": "sale", "reason": "强结案"}),
            ("bill.void", {"number": "XSCK001", "reason": "作废单据"}),
            ("finance.void", {"number": "SK001", "reason": "作废财务"}),
            ("master.update", {"entity": "supplier", "id": 5, "changes": {"telephone": "13911112222"}, "reason": "改电话"}),
            ("master.toggle", {"entity": "supplier", "id": 5, "enabled": False, "reason": "停用"}),
        ]
        for kind, payload in cases:
            act = actmod.resolve_action(kind, payload, erp=self.erp)
            self.assertEqual(act["errors"], [], f"{kind} resolve errors: {act['errors']}")
            self.assertTrue(act.get("before"), f"{kind} missing before snapshot")
            live = fetch_live_before(act, self.erp)
            self.assertIsNotNone(live, f"{kind} fetch_live_before returned None")
            self.assertEqual(
                gatemod.digest_of(act["before"]),
                gatemod.digest_of(live),
                f"{kind} snapshot digest mismatch: {act['before']} vs {live}",
            )

    def test_batch_escalation_threshold_and_hard_cap(self):
        for i in range(1, 55):
            no = f"BATCH{i:03d}"
            self.erp.bills_by_no[no] = {"id": 1000 + i, "number": no, "status": "0", "totalPrice": 10, "remark": ""}
        cfg = dict(self.omni_cfg, l3_batch_threshold=5)

        # 4 条 <= 阈值 5 -> 保持 L2
        act4 = actmod.resolve_action("bill.audit", {"numbers": [f"BATCH{i:03d}" for i in range(1, 5)], "reason": "批量审核4条"}, erp=self.erp, omni_cfg=cfg)
        self.assertEqual(act4["risk"], "L2")
        self.assertEqual(act4["errors"], [])

        # 6 条 > 阈值 5 -> 升级为 L3，confirm_code = 批量6条
        act6 = actmod.resolve_action("bill.audit", {"numbers": [f"BATCH{i:03d}" for i in range(1, 7)], "reason": "批量审核6条"}, erp=self.erp, omni_cfg=cfg)
        self.assertEqual(act6["risk"], "L3")
        self.assertEqual(act6["confirm_code"], "批量6条")
        self.assertTrue(any("L3" in w for w in act6["warnings"]))
        self.assertEqual(act6["errors"], [])

        # 51 条 > 50 硬上限 -> 直接报错
        act51 = actmod.resolve_action("bill.audit", {"numbers": [f"BATCH{i:03d}" for i in range(1, 52)], "reason": "批量审核51条"}, erp=self.erp, omni_cfg=cfg)
        self.assertTrue(any("最多批量处理 50 条" in e for e in act51["errors"]))

    def test_reverse_hint_present_for_all_kinds_and_logged_in_audit(self):
        from core.actions.base import ACTION_KINDS, make_action_draft
        for kind in ACTION_KINDS:
            risk = "L3" if kind.endswith(".void") else ("L1" if kind.endswith(".create") else "L2")
            d = make_action_draft(kind, "workflow", risk, kind, {})
            self.assertTrue(d.get("reverse_hint"), f"{kind} missing reverse_hint")
        act = actmod.resolve_action("bill.void", {"number": "XSCK001", "reason": "误录"}, erp=self.erp)
        self.assertIn("数据层面恢复", act["reverse_hint"])
        prep = actmod.prepare_action(act, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        res = actmod.execute_action(prep["confirm_token"], prep["action"], erp=self.erp,
                                    confirm_code="XSCK001", role="admin",
                                    perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertTrue(res["ok"])
        audit_path = os.path.join(cfgmod.data_dir(), "audit.jsonl")
        with open(audit_path, encoding="utf-8") as f:
            recs = [json.loads(ln) for ln in f if ln.strip()]
        ok_recs = [r for r in recs if r.get("event") == "action_commit_ok"]
        self.assertTrue(ok_recs and "数据层面恢复" in ok_recs[-1].get("reverse_hint", ""))


class TestContractsK0(unittest.TestCase):
    """K0 契约冻结：core.contracts 零循环依赖 + 字段合法性校验。"""

    def test_contracts_module_is_stdlib_only_and_importable(self):
        import inspect as _inspect

        from core import contracts as cmod
        src = _inspect.getsource(cmod)
        for line in src.splitlines():
            stripped = line.strip()
            if stripped.startswith(("import ", "from ")):
                self.assertNotIn("core", stripped, f"contracts.py 不得依赖 core 包：{stripped}")
        self.assertEqual(len(cmod.ACTION_KINDS), 14)
        self.assertEqual(cmod.RISK_LEVELS, ("L1", "L2", "L3"))
        self.assertEqual(cmod.CLARIFICATION_STATUS, "needs_clarification")

    def test_action_draft_v2_field_legality(self):
        from core import contracts as cmod

        ok = cmod.ActionDraftV2(kind="bill.create", domain="purchase", risk="L1", title="起草采购订单")
        self.assertEqual(ok.validate(), [])
        # L2 缺 reason / before 必须报错
        bad_l2 = cmod.ActionDraftV2(kind="bill.update", domain="workflow", risk="L2")
        errs = bad_l2.validate()
        self.assertTrue(any("reason" in e for e in errs))
        self.assertTrue(any("before" in e for e in errs))
        # L3 缺 confirm_code 必须报错
        bad_l3 = cmod.ActionDraftV2(kind="bill.void", domain="workflow", risk="L3",
                                    reason="误录", before={"id": 1})
        self.assertTrue(any("confirm_code" in e for e in bad_l3.validate()))
        # L4 与未知 kind 永久禁止
        self.assertTrue(any("非法风险等级" in e for e in
                            cmod.ActionDraftV2(kind="bill.create", risk="L4").validate()))
        self.assertTrue(any("未知操作类型" in e for e in
                            cmod.ActionDraftV2(kind="sys.user", risk="L1").validate()))
        # to_dict 是 v5 键的超集（向后兼容 R6）
        d = ok.to_dict()
        for key in ("id", "kind", "domain", "risk", "title", "target", "payload", "before",
                    "diff", "reason", "summary", "warnings", "errors", "confirm_code",
                    "reverse_hint", "semantic_key", "editable_fields", "field_provenance",
                    "suggestions", "dedupe_hits"):
            self.assertIn(key, d)
        self.assertEqual(cmod.ActionDraftV2.from_dict(d).to_dict(), d)

    def test_clarification_request_never_carries_token_or_snapshot(self):
        from core import contracts as cmod

        clar = cmod.ClarificationRequest(
            kind="bill.create", domain="purchase", question="还缺供应商与数量",
            missing_fields=[{"field": "party", "label": "供应商", "reason": "必须指定供应商", "required": True}],
            candidates=[{"field": "party", "options": [{"id": 256, "label": "美宜佳商贸"}]}],
            partial_payload={"biz": "purchase_order"},
        )
        self.assertEqual(clar.validate(), [])
        d = clar.to_dict()
        self.assertEqual(d["status"], "needs_clarification")
        self.assertEqual(d["confirm_token"], "")
        self.assertEqual(d["confirm_code"], "")
        self.assertIsNone(d["before"])
        self.assertTrue(cmod.is_clarification(d))
        self.assertFalse(cmod.is_clarification({"kind": "bill.create"}))
        self.assertTrue(d["errors"])

    def test_slot_route_artifact_and_tool_meta_validation(self):
        from core import contracts as cmod

        slot = cmod.ActionSlot(slot_index=0, kind="bill.create", domain="purchase",
                               status="draft", action_draft={"kind": "bill.create"})
        self.assertEqual(slot.validate(), [])
        self.assertTrue(any("clarification" in e for e in
                            cmod.ActionSlot(status="clarifying").validate()))

        rd = cmod.RouteDecision(mode="single", domain="purchase", domains=["purchase"])
        self.assertEqual(rd.validate(), [])
        self.assertTrue(any("domain" in e for e in cmod.RouteDecision(mode="single").validate()))
        self.assertTrue(any("plan" in e for e in cmod.RouteDecision(mode="dag").validate()))
        self.assertTrue(any("target_slot_index" in e for e in
                            cmod.RouteDecision(mode="revision", domain="purchase",
                                               active_action_revision=True).validate()))

        art = cmod.StepArtifact(step=1, domain="inventory", mode="read", ok=True)
        self.assertEqual(art.validate(), [])
        self.assertTrue(any("step" in e for e in cmod.StepArtifact(step=0).validate()))
        self.assertTrue(any("只读域" in e for e in
                            cmod.StepArtifact(step=1, domain="report", mode="write").validate()))

        tm = cmod.ToolMeta(name="stock_query", domain="inventory", risk="L0", read_only=True)
        self.assertEqual(tm.validate(), [])
        self.assertTrue(any("read_only" in e for e in
                            cmod.ToolMeta(name="x", risk="L0", read_only=False).validate()))
        self.assertTrue(any("L4" in e for e in cmod.ToolMeta(name="x", risk="L4").validate()))
        self.assertTrue(any("mutates" in e for e in
                            cmod.ToolMeta(name="x", risk="L1", read_only=False, mutates=False).validate()))

    def test_signature_conventions_frozen(self):
        from core import contracts as cmod

        def patch_action(action_draft, edits, erp=None, omni_cfg=None):
            return {}

        def escalate_routing(reason, suggested_domains=None, ctx=None):
            return {}

        self.assertTrue(cmod.assert_signature(patch_action, "patch_action"))
        self.assertTrue(cmod.assert_signature(escalate_routing, "escalate_routing"))

        def drifted(action_draft, edits, erp=None):
            return {}

        with self.assertRaises(TypeError):
            cmod.assert_signature(drifted, "patch_action")


class _MasterFakeErp(object):
    """K1 主数据白名单测试专用假 ERP（不碰真实 ERP / DB）。"""

    def __init__(self):
        self.masters = {
            "supplier": {5: {"id": 5, "supplier": "永辉超市", "type": "客户",
                             "phoneNum": "13800000000", "telephone": "020-8888",
                             "description": "老客户", "enabled": True,
                             "allNeedGet": 100, "beginNeedGet": 0}},
            "depot": {3: {"id": 3, "name": "退货仓", "address": "旧地址", "enabled": True}},
            "account": {25: {"id": 25, "name": "基本户", "currentAmount": 5000,
                             "initialAmount": 1000, "enabled": True}},
            "material": {7: {"id": 7, "name": "可乐", "unit": "瓶", "unitId": 99,
                             "enableSerialNumber": "0", "enableBatchNumber": "0",
                             "meList": [
                                 {"barCode": "B1", "commodityUnit": "瓶", "purchaseDecimal": "2",
                                  "commodityDecimal": "3", "wholesaleDecimal": "2.5",
                                  "lowDecimal": "2", "defaultFlag": "1"},
                                 {"barCode": "B2", "commodityUnit": "箱", "purchaseDecimal": "24",
                                  "commodityDecimal": "36", "wholesaleDecimal": "30",
                                  "lowDecimal": "24", "defaultFlag": "0"},
                             ]}},
        }
        self.stock_value = 0
        self.flow_count = 0
        self.updated = []

    def master_get(self, ent, rid):
        row = (self.masters.get(ent) or {}).get(int(rid))
        return dict(row) if row else None

    def master_update(self, ent, body):
        self.updated.append((ent, body))
        return {"ok": True, "entity": ent, "id": body.get("id")}

    # —— K2 resolver 需要的列表读取器 ——
    def depots(self):
        return [{"id": 1, "name": "原料仓"}, {"id": 3, "name": "退货仓"},
                {"id": 4, "name": "退货仓库"}, {"id": 5, "name": "门店仓"}]

    def suppliers(self, stype=None):
        rows = list((self.masters.get("supplier") or {}).values())
        return rows if not stype else [r for r in rows if r.get("type") == stype]

    def materials(self):
        return list((self.masters.get("material") or {}).values())

    def accounts(self):
        return list((self.masters.get("account") or {}).values())

    def stock(self, mid, did=None):
        return self.stock_value

    def material_flow_count(self, mid):
        return self.flow_count


class TestMasterSchemaK1(unittest.TestCase):
    """K1：8 大主数据 Java 字段白名单、别名规范化、只读/未知拦截与 L3 升级。"""

    def setUp(self):
        self.erp = _MasterFakeErp()

    def _update(self, entity, rid, changes, **extra):
        payload = {"entity": entity, "id": rid, "changes": changes, "reason": "测试变更"}
        payload.update(extra)
        return actmod.resolve_action("master.update", payload, erp=self.erp)

    def test_w5_061_alias_normalization_to_java_camel_case(self):
        """w5_061：snake_case / 中文别名必须规范化为真实 Java 字段，杜绝静默假成功。"""
        act = self._update("supplier", 5, {
            "phone_num": "13900139000", "联系电话": "020-9999", "remark": "新备注",
        })
        self.assertEqual(act["errors"], [], act["errors"])
        fields = act["payload"]["fields"]
        self.assertEqual(fields["phoneNum"], "13900139000")
        self.assertEqual(fields["telephone"], "020-9999")
        self.assertEqual(fields["description"], "新备注")
        self.assertNotIn("phone_num", fields)
        changed = {d["field"] for d in act["diff"]}
        self.assertEqual(changed, {"phoneNum", "telephone", "description"})

    def test_readonly_and_unknown_fields_hard_rejected(self):
        """B01/B02：只读汇总字段与未知字段必须硬拦截，不得生成可提交草稿。"""
        ro = self._update("account", 25, {"currentAmount": 99999})
        self.assertTrue(any("只读" in e for e in ro["errors"]), ro["errors"])
        sup = self._update("supplier", 5, {"allNeedGet": 0})
        self.assertTrue(any("只读" in e for e in sup["errors"]), sup["errors"])
        unknown = self._update("supplier", 5, {"phone_num_x": "1"})
        self.assertTrue(any("不支持字段" in e for e in unknown["errors"]), unknown["errors"])
        sys_field = self._update("supplier", 5, {"tenantId": 63})
        self.assertTrue(any("系统字段" in e for e in sys_field["errors"]), sys_field["errors"])

    def test_initial_amount_fields_auto_escalate_to_l3(self):
        """B03：期初余额类字段自动升 L3，并强制 confirm_code。"""
        acc = self._update("account", 25, {"initial_amount": 2000})
        self.assertEqual(acc["errors"], [], acc["errors"])
        self.assertEqual(acc["risk"], "L3")
        self.assertEqual(acc["confirm_code"], "initialAmount")
        self.assertEqual(acc["payload"]["fields"]["initialAmount"], 2000)

        sup = self._update("supplier", 5, {"beginNeedGet": 500})
        self.assertEqual(sup["risk"], "L3")
        self.assertEqual(sup["confirm_code"], "beginNeedGet")

    def test_multi_unit_price_change_requires_unit_or_barcode(self):
        """B11：多单位商品改价缺 unit/barCode 必须澄清，严禁静默写默认行。"""
        act = self._update("material", 7, {"进价": "25"})
        self.assertEqual(act.get("status"), "needs_clarification")
        self.assertEqual(act.get("confirm_token"), "")
        self.assertIsNone(act.get("before"))
        opts = act["candidates"][0]["options"]
        self.assertEqual({o["unit"] for o in opts}, {"瓶", "箱"})

        ok = self._update("material", 7, {"purchase_price": "25", "unit": "箱"})
        self.assertEqual(ok["errors"], [], ok["errors"])
        me = ok["payload"]["fields"]["meList"]
        self.assertEqual(me[1]["purchaseDecimal"], "25")
        self.assertEqual(me[0]["purchaseDecimal"], "2")     # 瓶价未被污染
        self.assertNotIn("unit", {d["field"] for d in ok["diff"]})   # 定位符不写回主表

    def test_serial_batch_unit_guard_rejects_with_flow_and_escalates_when_clean(self):
        """B11：有库存/流水硬拒；零库存零流水自动升 L3。"""
        self.erp.stock_value = 12
        self.erp.flow_count = 3
        blocked = self._update("material", 7, {"enableSerialNumber": "1"})
        self.assertTrue(any("禁止修改" in e for e in blocked["errors"]), blocked["errors"])

        self.erp.stock_value = 0
        self.erp.flow_count = 0
        clean = self._update("material", 7, {"enableBatchNumber": "1"})
        self.assertEqual(clean["errors"], [], clean["errors"])
        self.assertEqual(clean["risk"], "L3")
        self.assertIn("enableBatchNumber", clean["confirm_code"])

    def test_depot_name_over_20_chars_rejected(self):
        """B04：仓库名超过 20 字符在 resolve 阶段直接拦截。"""
        bad = self._update("depot", 3, {"name": "超长仓库名称一二三四五六七八九十甲乙丙丁戊"})
        self.assertTrue(any("20" in e for e in bad["errors"]), bad["errors"])
        good = self._update("depot", 3, {"地址": "天河路88号"})
        self.assertEqual(good["errors"], [], good["errors"])
        self.assertEqual(good["payload"]["fields"]["address"], "天河路88号")

    def test_master_create_normalizes_and_rejects_unknown(self):
        act = actmod.resolve_action("master.create", {
            "entity": "supplier", "fields": {"name": "天河商贸", "type": "客户", "phone_num": "13800001111"},
        }, erp=self.erp)
        self.assertEqual(act["errors"], [], act["errors"])
        self.assertEqual(act["payload"]["fields"]["supplier"], "天河商贸")
        self.assertEqual(act["payload"]["fields"]["phoneNum"], "13800001111")

        bad = actmod.resolve_action("master.create", {
            "entity": "depot", "fields": {"name": "冷链仓", "未知字段": 1},
        }, erp=self.erp)
        self.assertTrue(any("不支持字段" in e for e in bad["errors"]), bad["errors"])

        # 往来单位漏传 type 必须硬拦截，不能静默建成供应商/无类型档案
        missing = actmod.resolve_action("master.create", {
            "entity": "supplier", "fields": {"supplier": "cuhksz"},
        }, erp=self.erp)
        self.assertTrue(any("类型" in e for e in missing["errors"]), missing["errors"])

        # entity=customer/member 别名与英文 type 值统一映射到 jshERP 的供应商/客户/会员
        cust = actmod.resolve_action("master.create", {
            "entity": "customer", "fields": {"name": "cuhksz"},
        }, erp=self.erp)
        self.assertEqual(cust["errors"], [], cust["errors"])
        self.assertEqual(cust["payload"]["entity"], "supplier")
        self.assertEqual(cust["payload"]["fields"]["type"], "客户")
        self.assertIn("新建客户", cust["title"])

        en_type = actmod.resolve_action("master.create", {
            "entity": "supplier", "fields": {"supplier": "宏远包装", "type": "supplier"},
        }, erp=self.erp)
        self.assertEqual(en_type["errors"], [], en_type["errors"])
        self.assertEqual(en_type["payload"]["fields"]["type"], "供应商")

    def test_master_type_correction_revision(self):
        """「不是供应商是客户」走确定性修订快路径，把往来单位 type 改对。"""
        from core import agents as agentsmod
        from core.agents import router as routermode
        act = actmod.resolve_action("master.create", {
            "entity": "supplier", "fields": {"supplier": "cuhksz", "type": "供应商"},
        }, erp=self.erp)
        slot = {"slot_index": 0, "kind": "master.create", "domain": "master",
                "status": "draft", "action_draft": act}
        target = routermode.resolve_revision_target("不是供应商是客户", [slot])
        self.assertTrue(target["is_revision"])
        self.assertEqual(target["target_slot_index"], 0)
        edits = agentsmod._parse_revision_edits("不是供应商是客户", slot)
        self.assertEqual(edits.get("fields"), {"type": "客户"})
        new_act = actmod.patch_action(act, edits, erp=self.erp)
        self.assertEqual(new_act["payload"]["fields"]["type"], "客户")
        self.assertIn("新建客户", new_act["summary"])


class TestResolverK2(unittest.TestCase):
    """K2：name / number → id 自动解析（唯一命中绑定、多命中澄清、0 命中候选错误）。"""

    def setUp(self):
        self.erp = _MasterFakeErp()

    def test_master_toggle_by_name_without_id(self):
        """传 entity=depot, name=退货仓 且不传 id，一步生成正确 master.toggle 草稿。"""
        act = actmod.resolve_action("master.toggle", {
            "entity": "depot", "name": "退货仓", "enabled": False, "reason": "停用退货仓",
        }, erp=self.erp)
        self.assertEqual(act["errors"], [], act["errors"])
        self.assertEqual(act["kind"], "master.toggle")
        self.assertEqual(act["target"]["id"], 3)
        self.assertEqual(act["payload"]["id"], 3)
        self.assertTrue(act["before"])
        self.assertEqual(act["before"]["name"], "退货仓")
        self.assertEqual(act["risk"], "L2")

    def test_master_update_by_name_resolves_id(self):
        act = actmod.resolve_action("master.update", {
            "entity": "depot", "name": "退货仓", "changes": {"地址": "天河路88号"}, "reason": "搬迁",
        }, erp=self.erp)
        self.assertEqual(act["errors"], [], act["errors"])
        self.assertEqual(act["target"]["id"], 3)
        self.assertEqual(act["diff"][0]["after"], "天河路88号")

    def test_duplicate_names_trigger_ambiguous_clarification(self):
        """同名/近似多档案必须澄清，绝不静默挑第一个。"""
        act = actmod.resolve_action("master.toggle", {
            "entity": "depot", "name": "退货", "enabled": False, "reason": "停用",
        }, erp=self.erp)
        self.assertEqual(act.get("status"), "needs_clarification")
        self.assertEqual(act.get("confirm_token"), "")
        self.assertIsNone(act.get("before"))
        opts = act["candidates"][0]["options"]
        self.assertGreaterEqual(len(opts), 2)
        self.assertTrue(all("id" in o and "label" in o for o in opts))

    def test_zero_hit_returns_candidate_error_not_silent_match(self):
        act = actmod.resolve_action("master.toggle", {
            "entity": "depot", "name": "火星仓", "enabled": False, "reason": "停用",
        }, erp=self.erp)
        self.assertNotEqual(act.get("status"), "needs_clarification")
        self.assertTrue(any("未找到" in e for e in act["errors"]), act["errors"])
        self.assertTrue(any("最接近" in e for e in act["errors"]), act["errors"])

    def test_resolver_id_path_and_bill_target(self):
        from core.actions import resolver as rmod

        ok = rmod.resolve_master_target("depot", target_id=3, erp=self.erp)
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["id"], 3)
        missing = rmod.resolve_master_target("depot", target_id=999, erp=self.erp)
        self.assertEqual(missing["status"], "not_found")

        class _BillErp(object):
            def bill_detail_by_number(self, num):
                if num == "XSCK001":
                    return {"head": {"id": 11, "number": "XSCK001", "status": "0"}, "items": []}
                return None

        hit = rmod.resolve_bill_target("bill", "XSCK001", erp=_BillErp())
        self.assertEqual(hit["status"], "ok")
        self.assertEqual(hit["head"]["id"], 11)
        miss = rmod.resolve_bill_target("bill", "XSCK999", erp=_BillErp())
        self.assertEqual(miss["status"], "not_found")
        self.assertIn("未找到单据", miss["message"])


class _PatchFakeErp(object):
    """K3 patch_action 专用假 ERP：material_id 按商品名解析，便于验证锁定/解锁。"""

    def __init__(self):
        self.masters = {"supplier": {5: {"id": 5, "supplier": "永辉超市", "telephone": "13800000000",
                                         "phoneNum": "13800000000", "enabled": True}}}
        self.live_calls = 0

    def master_get(self, ent, rid):
        self.live_calls += 1
        row = (self.masters.get(ent) or {}).get(int(rid))
        return dict(row) if row else None

    def default_depot_name(self, direction="in"):
        return "原料仓"

    def find_depot(self, name):
        return {"id": 1, "name": name}, "exact"

    def find_party(self, name, ptype):
        return {"id": 5, "supplier": name}, "exact"

    def find_material(self, name):
        mid = 20 if str(name) == "雪碧" else 10
        return {"id": mid, "name": name, "unit": "瓶", "unitId": 99, "barCode": f"BC{mid}"}, "exact"

    def stock(self, mid, did=None):
        return 100

    def accounts(self):
        return [{"id": 25, "name": "基本户"}]


class TestClarificationGateK3(unittest.TestCase):
    """K3：Clarification Gate（ADR-16）与零信任 patch_action。"""

    def setUp(self):
        self.erp = _FakeOmniErp()
        self.patch_erp = _PatchFakeErp()
        self.admin_ctx = perms.PermissionContext(login="admin", role="admin")
        self.omni_cfg = {"enabled": True, "write_levels": ["L1", "L2"], "allow_l3_admin": True,
                         "domains": ["purchase", "sales", "inventory", "finance", "master", "workflow"]}

    def test_purchase_order_missing_party_and_qty_returns_clarification_without_draft(self):
        act = actmod.resolve_action("bill.create", {
            "biz": "purchase_order", "items": [{"name": "可乐"}],
        }, erp=self.erp)
        self.assertEqual(act.get("status"), "needs_clarification")
        self.assertEqual(act.get("confirm_token"), "")
        self.assertIsNone(act.get("before"))
        fields = {m["field"] for m in act["missing_fields"]}
        self.assertIn("party", fields)
        self.assertIn("items[0].qty", fields)
        self.assertIn("往来单位", act["question"])

    def test_money_in_missing_amount_returns_clarification(self):
        act = actmod.resolve_action("finance.create", {
            "ftype": "money_in", "party": "永辉超市",
        }, erp=self.erp)
        self.assertEqual(act.get("status"), "needs_clarification")
        self.assertEqual(act.get("confirm_token"), "")
        self.assertTrue(any(m["field"] == "amount" for m in act["missing_fields"]))

    def test_clarification_never_issues_token_and_cannot_execute(self):
        clar = actmod.resolve_action("bill.create", {"biz": "sale_out", "items": []}, erp=self.erp)
        prep = actmod.prepare_action(clar, perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertFalse(prep["ok"])
        self.assertEqual(prep["confirm_token"], "")
        self.assertEqual(prep["status"], "needs_clarification")
        res = actmod.execute_action("", clar, erp=self.erp, role="admin",
                                    perm_ctx=self.admin_ctx, omni_cfg=self.omni_cfg)
        self.assertFalse(res["ok"])

    def test_hard_required_table_covers_all_14_kinds(self):
        from core.actions.base import ACTION_KINDS, HARD_REQUIRED

        self.assertEqual(set(HARD_REQUIRED), set(ACTION_KINDS))

    def test_patch_action_zero_trust_ignores_forged_risk_and_refetches_live_before(self):
        draft = actmod.resolve_action("master.update", {
            "entity": "supplier", "id": 5, "changes": {"telephone": "13900001111"}, "reason": "客户换号",
        }, erp=self.patch_erp)
        self.assertEqual(draft["risk"], "L2")
        self.patch_erp.live_calls = 0
        # 客户端伪造：risk 降级、伪造 before / confirm_code / diff
        patched = actmod.patch_action(draft, {
            "risk": "L1", "before": {"id": 5, "telephone": "伪造"},
            "confirm_code": "FAKE", "diff": [{"field": "telephone", "before": "x", "after": "y"}],
            "errors": [], "warnings": [],
            "telephone": "13700007777",
        }, erp=self.patch_erp)
        self.assertEqual(patched["risk"], "L2")                       # 伪造 risk 被丢弃
        self.assertNotEqual(patched["before"].get("telephone"), "伪造")   # 伪造 before 被丢弃
        self.assertEqual(patched["before"]["telephone"], "13800000000")   # 现查 live_before
        self.assertGreaterEqual(self.patch_erp.live_calls, 1)
        self.assertEqual(patched["before_hash"], gatemod.digest_of(patched["before"]))
        self.assertEqual(patched["payload"]["fields"]["telephone"], "13700007777")
        self.assertEqual(patched.get("confirm_code", ""), "")           # 伪造确认码被丢弃

    def test_patch_action_qty_only_keeps_material_lock_and_name_change_unlocks(self):
        draft = actmod.resolve_action("bill.create", {
            "biz": "purchase_in", "party": "永辉超市", "depot": "原料仓",
            "items": [{"name": "可乐", "qty": 10, "price": 3}],
        }, erp=self.patch_erp)
        self.assertEqual(draft["payload"]["items"][0]["material_id"], 10)

        # E03：只改数量 → 保留 material_id 锁定
        qty_only = actmod.patch_action(draft, {"items": [{"qty": 80}]}, erp=self.patch_erp)
        self.assertEqual(qty_only["payload"]["items"][0]["material_id"], 10)
        self.assertEqual(qty_only["payload"]["items"][0]["qty"], 80)

        # E04：改商品名 → 解锁并重新三级匹配
        renamed = actmod.patch_action(draft, {"items": [{"name": "雪碧", "qty": 10}]}, erp=self.patch_erp)
        self.assertEqual(renamed["payload"]["items"][0]["material_id"], 20)

    def test_patch_action_returns_clarification_instead_of_draft(self):
        draft = actmod.resolve_action("bill.create", {
            "biz": "purchase_in", "party": "永辉超市", "depot": "原料仓",
            "items": [{"name": "可乐", "qty": 10, "price": 3}],
        }, erp=self.patch_erp)
        clar = actmod.patch_action(draft, {"items": [{"qty": 0}]}, erp=self.patch_erp)
        self.assertEqual(clar.get("status"), "needs_clarification")
        self.assertEqual(clar.get("confirm_token"), "")


class _OpsFakeErp(object):
    """K4 行级编辑/并发合并专用假 ERP（明细行绑定 depot_item.id）。"""

    def __init__(self):
        self.head = {
            "id": 101, "number": "XSCK001", "status": "0", "type": "出库", "subType": "销售",
            "totalPrice": 100, "changeAmount": 100, "discountLastMoney": 100,
            "payType": "现收", "remark": "orig",
        }
        self.items = [
            {"id": 1, "materialId": 10, "name": "可乐", "unit": "瓶", "barCode": "BC10",
             "operNumber": 10, "unitPrice": 5, "allPrice": 50, "depotId": 1},
            {"id": 2, "materialId": 20, "name": "雪碧", "unit": "瓶", "barCode": "BC20",
             "operNumber": 10, "unitPrice": 5, "allPrice": 50, "depotId": 1},
        ]

    def bill_detail_by_number(self, number):
        if number != "XSCK001":
            return None
        return {"head": dict(self.head), "items": [dict(r) for r in self.items]}

    def find_material(self, name):
        mid = 20 if str(name) == "雪碧" else 10
        return {"id": mid, "name": name, "unit": "瓶", "unitId": None, "barCode": f"BC{mid}"}, "exact"

    def material_by_id(self, mid):
        return {"id": mid, "name": "可乐" if int(mid) == 10 else "雪碧", "unit": "瓶",
                "barCode": f"BC{mid}"}

    def find_depot(self, name):
        return {"id": 1, "name": name}, "exact"

    def price_tax_flag(self):
        return False


class TestRowLevelOpsK4(unittest.TestCase):
    """K4：header_ops + item_ops 行级增删改、确定性重算与真行级并发合并。"""

    def setUp(self):
        self.erp = _OpsFakeErp()

    def _update(self, **kw):
        payload = {"number": "XSCK001", "reason": "改单"}
        payload.update(kw)
        return actmod.resolve_action("bill.update", payload, erp=self.erp)

    def test_item_qty_change_recomputes_row_and_header_totals(self):
        act = self._update(item_ops=[{"op": "update", "id": 1, "qty": 20}])
        self.assertEqual(act["errors"], [], act["errors"])
        rows = {str(r["id"]): r for r in act["payload"]["rows"]}
        self.assertEqual(rows["1"]["operNumber"], 20)
        self.assertEqual(rows["1"]["allPrice"], 100.0)          # 行级重算
        self.assertEqual(rows["2"]["allPrice"], 50.0)           # 未改行保持
        self.assertEqual(act["payload"]["info"]["totalPrice"], 150.0)   # 表头同步重算
        self.assertEqual(act["payload"]["info"]["changeAmount"], 150.0)
        self.assertTrue(any(d["field"].endswith("operNumber") for d in act["diff"]))

    def test_item_add_and_delete_and_empty_rows_blocked(self):
        act = self._update(item_ops=[
            {"op": "delete", "id": 2},
            {"op": "add", "name": "雪碧", "qty": 4, "price": 5, "depot_id": 1},
        ])
        self.assertEqual(act["errors"], [], act["errors"])
        ids = [str(r.get("id") or "") for r in act["payload"]["rows"]]
        self.assertNotIn("2", ids)
        self.assertEqual(len(act["payload"]["rows"]), 2)
        self.assertEqual(act["payload"]["info"]["totalPrice"], 70.0)

        empty = self._update(item_ops=[{"op": "delete", "id": 1}, {"op": "delete", "id": 2}])
        self.assertTrue(any("至少需要一项商品明细" in e for e in empty["errors"]), empty["errors"])

    def test_non_positive_qty_and_negative_price_blocked(self):
        act = self._update(item_ops=[{"op": "update", "id": 1, "qty": 0}])
        self.assertTrue(any("数量必须大于 0" in e for e in act["errors"]), act["errors"])
        act2 = self._update(item_ops=[{"op": "update", "id": 1, "price": -1}])
        self.assertTrue(any("单价不能为负" in e for e in act2["errors"]), act2["errors"])

    def test_audited_bill_blocked_with_dual_path_alternatives(self):
        self.erp.head["status"] = "1"
        act = self._update(header_ops=[{"field": "remark", "value": "x"}])
        self.assertTrue(any("不能直接修改" in e for e in act["errors"]), act["errors"])
        paths = {a["path"] for a in act["alternatives"]}
        self.assertEqual(paths, {"A", "B"})
        self.assertTrue(any("unaudit" in a["action"] for a in act["alternatives"]))

    def test_disjoint_rows_auto_merge(self):
        """A 改第 1 行单价 + B 改第 2 行数量 → 真行级自动合并，保留双方改动。"""
        action_a = self._update(item_ops=[{"op": "update", "id": 1, "unitPrice": 6}])
        self.assertEqual(action_a["errors"], [], action_a["errors"])
        # B 已提交：第 2 行数量 10 → 20
        live_items = [dict(r) for r in self.erp.items]
        live_items[1]["operNumber"] = 20
        live_items[1]["allPrice"] = 100.0
        live_head = dict(self.erp.head, totalPrice=150.0, changeAmount=150.0)
        res = actmod.merge_concurrent_ops(action_a, {"head": live_head, "items": live_items})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["merge_status"], "auto_merged_disjoint")
        self.assertEqual(res["conflicts"], [])
        merged = {str(r["id"]): r for r in res["merged"]["items"]}
        self.assertEqual(merged["1"]["unitPrice"], 6)        # A 的改动生效
        self.assertEqual(merged["2"]["operNumber"], 20)      # B 的改动保留
        self.assertEqual(res["merged"]["head"]["totalPrice"], 160.0)

    def test_same_row_conflict_requires_choice(self):
        """改同一行单价 → 强制三方对照，严禁静默覆写。"""
        action_a = self._update(item_ops=[{"op": "update", "id": 1, "unitPrice": 6}])
        live_items = [dict(r) for r in self.erp.items]
        live_items[0]["unitPrice"] = 7
        live_items[0]["allPrice"] = 70.0
        res = actmod.merge_concurrent_ops(action_a, {"head": dict(self.erp.head), "items": live_items})
        self.assertEqual(res["merge_status"], "conflict_requires_choice")
        self.assertIsNone(res["merged"])
        self.assertTrue(any(c["target"] == "item:1" and c["field"] == "unitPrice" for c in res["conflicts"]))
        c = [c for c in res["conflicts"] if c["field"] == "unitPrice"][0]
        self.assertEqual((c["base"], c["live_by_other"], c["yours"]), (5, 7, 6))

    def test_obsolete_when_target_audited_by_other(self):
        action_a = self._update(item_ops=[{"op": "update", "id": 1, "unitPrice": 6}])
        res = actmod.merge_concurrent_ops(action_a, {"head": dict(self.erp.head, status="1"),
                                                     "items": [dict(r) for r in self.erp.items]})
        self.assertFalse(res["ok"])
        self.assertTrue(res["obsolete"])
        self.assertEqual(res["merge_status"], "obsolete")

    def test_finance_item_ops_recompute_header_sign(self):
        class _FinErp(object):
            def financial_detail_by_number(self, no):
                if no != "FK001":
                    return None
                return {"head": {"id": 201, "billNo": "FK001", "status": "0", "type": "付款",
                                 "totalPrice": -300, "changeAmount": -300, "discountMoney": 0},
                        "items": [{"id": 9, "eachAmount": 300, "remark": ""}]}

        act = actmod.resolve_action("finance.update", {
            "number": "FK001", "reason": "改金额",
            "item_ops": [{"op": "update", "id": 9, "eachAmount": 500}],
        }, erp=_FinErp())
        self.assertEqual(act["errors"], [], act["errors"])
        self.assertEqual(act["payload"]["rows"][0]["eachAmount"], 500.0)      # 明细传正数
        self.assertEqual(act["payload"]["info"]["totalPrice"], -500.0)        # 表头负
        self.assertEqual(act["payload"]["info"]["changeAmount"], -500.0)


class TestOfficialReportK6(unittest.TestCase):
    """K6：official_report("stock_warning") 必须显式传 mpList=""（根治 Java NPE）。"""

    class _Erp(object):
        def __init__(self, code=200, data=None):
            self.urls = []
            self._code = code
            self._data = data if data is not None else {"total": 1, "rows": [{"name": "可乐"}]}

        def ensure_login(self):
            return True

        def find_depot(self, name):
            return None, "none"

        def find_party(self, name, ptype):
            return None, "none"

        def _req(self, path, method="GET", data=None):
            self.urls.append(path)
            return {"code": self._code, "data": self._data}

    def _report(self, key="stock_warning", **kw):
        erp = self._Erp(**kw)
        res = erpmod.JshERP.official_report(erp, key)
        return res, erp.urls

    def test_stock_warning_sends_mp_list(self):
        res, urls = self._report()
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(urls), 1)
        self.assertIn("/depotItem/findStockWarningCount", urls[0])
        self.assertIn("mpList=", urls[0])
        query = urls[0].split("?", 1)[1]
        params = dict(kv.split("=", 1) for kv in query.split("&"))
        self.assertIn("mpList", params)
        self.assertEqual(params["mpList"], "")

    def test_stock_warning_ok_when_backend_returns_rows(self):
        res, _ = self._report(data={"total": 2, "rows": [{"name": "可乐"}, {"name": "雪碧"}]})
        self.assertTrue(res["ok"])
        self.assertEqual(res["report_key"], "stock_warning")
        self.assertEqual(res["total"], 2)

    def test_other_reports_unchanged(self):
        res, urls = self._report(key="buy_in")
        self.assertTrue(res["ok"])
        self.assertNotIn("mpList", urls[0])


class TestKernelContractConformance(unittest.TestCase):
    """WP-1 收口：内核实现必须与 K0 冻结签名/契约一致，防止跨包接口漂移。"""

    def test_patch_action_matches_frozen_signature(self):
        from core import contracts as cmod
        self.assertTrue(cmod.assert_signature(actmod.patch_action, "patch_action"))
        self.assertTrue(cmod.assert_signature(actmod.merge_concurrent_ops,
                                              cmod.inspect.Signature([
                                                  cmod.inspect.Parameter("action", cmod.inspect.Parameter.POSITIONAL_OR_KEYWORD),
                                                  cmod.inspect.Parameter("live_before", cmod.inspect.Parameter.POSITIONAL_OR_KEYWORD),
                                              ])))

    def test_resolve_action_returns_contract_shapes(self):
        from core import contracts as cmod
        clar = actmod.resolve_action("bill.create", {"biz": "purchase_order", "items": []}, erp=_FakeOmniErp())
        self.assertTrue(cmod.is_clarification(clar))
        self.assertEqual(cmod.ClarificationRequest.from_dict(clar).validate(), [])
        draft = actmod.resolve_action("bill.create", {
            "biz": "purchase_in", "party": "永辉超市", "depot": "原料仓",
            "items": [{"name": "可乐", "qty": 2, "price": 5}],
        }, erp=_FakeOmniErp())
        self.assertFalse(cmod.is_clarification(draft))
        self.assertEqual(cmod.ActionDraftV2.from_dict(draft).validate(), [])
        self.assertTrue(draft["semantic_key"].startswith("bill.create:purchase_in"))


if __name__ == "__main__":
    unittest.main()
