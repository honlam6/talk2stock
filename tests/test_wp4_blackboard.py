#!/usr/bin/env python3
"""WP-4 / M3：Typed DAG RunBlackboard 与 StepArtifact 单测。"""
import json
import os
import sys
import threading
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core.agents.blackboard import (  # noqa: E402
    RunBlackboard,
    StepArtifact,
    artifact_from_agent_result,
)


class TestWp4Blackboard(unittest.TestCase):
    def _artifact(self, step, amount=1664.0, bill="00000001203", note="永辉超市应收欠款 1664 元"):
        return StepArtifact(
            step=step,
            domain="finance",
            mode="read",
            ok=True,
            answer="永辉超市当前应收欠款 1664 元。",
            notes=[note],
            structured_facts=[{
                "tool": "debts",
                "key_fields": {
                    "party": "永辉超市",
                    "bill_number": bill,
                    "amount": amount,
                    "rows": [{"billNumber": bill, "eachAmount": 123.45, "remark": "x" * 420}],
                },
                "note": note,
            }],
            resolved_entities={
                "party": "永辉超市",
                "bill_number": bill,
                "amount": amount,
                "bills": [bill],
            },
            grounding_observations=[{
                "party": "永辉超市", "unpaid": amount, "bill_number": bill,
                "rows": [{"billNumber": bill, "eachAmount": 123.45}],
            }],
        )

    def test_slice_keeps_complete_json_facts_and_dependency_isolation(self):
        bb = RunBlackboard()
        bb.put(self._artifact(1))
        bb.put(self._artifact(2, amount=999.0, bill="00000009999", note="平行分支 999 元"))

        text = bb.slice_for_step([1], max_chars=2400)
        self.assertTrue(text)
        obj = json.loads(text)
        self.assertEqual(len(obj["steps"]), 1)
        rec = obj["steps"][0]
        self.assertEqual(rec["step"], 1)
        fact = rec["facts"][0]
        self.assertEqual(fact["key_fields"]["bill_number"], "00000001203")
        self.assertEqual(fact["key_fields"]["amount"], 1664.0)
        self.assertEqual(fact["key_fields"]["rows"][0]["eachAmount"], 123.45)
        self.assertEqual(len(fact["key_fields"]["rows"][0]["remark"]), 420, "禁止 [:300] 拦腰截断")
        self.assertNotIn("00000009999", text, "平行分支事实不得污染下游")
        self.assertEqual(bb.slice_for_step([]), "")
        self.assertEqual(bb.slice_for_step(None), "")

        pool1 = bb.grounding_pool([1])
        self.assertEqual(len(pool1), 1)
        self.assertEqual(pool1[0]["unpaid"], 1664.0)
        self.assertEqual(bb.grounding_pool([]), [])
        self.assertEqual(len(bb.grounding_pool(None)), 2)

    def test_over_budget_slice_is_valid_json_with_priority(self):
        bb = RunBlackboard()
        art = StepArtifact(
            step=1, domain="finance", mode="read", ok=True,
            resolved_entities={"party": "永辉超市", "bill_number": "00000001203", "amount": 1664.0},
            notes=["应收欠款 1664 元", "未结单据 00000001203"],
            structured_facts=[{
                "tool": "debts",
                "key_fields": {"rows": [{"i": i, "amount": 10.5, "text": "n" * 80} for i in range(80)]},
                "note": "长事实",
            }],
            grounding_observations=[{"unpaid": 1664.0}],
        )
        bb.put(art)
        text = bb.slice_for_step([1], max_chars=700)
        self.assertLessEqual(len(text), 700)
        obj = json.loads(text)  # 必须是完整合法 JSON
        self.assertEqual(obj["steps"][0]["resolved_entities"]["bill_number"], "00000001203")
        self.assertEqual(obj["steps"][0]["resolved_entities"]["amount"], 1664.0)

    def test_escalation_artifact_preserves_verified_facts_and_grounding(self):
        bb = RunBlackboard()
        bb.add_escalation_artifact(self._artifact(1), escalated_from="purchase", reason="需要财务域")
        text = bb.slice_for_step([], include_escalations=True)
        obj = json.loads(text)
        fact = obj["steps"][0]["facts"][0]
        self.assertTrue(fact.get("escalated"))
        self.assertEqual(fact.get("escalated_from"), "purchase")
        self.assertEqual(fact["key_fields"]["bill_number"], "00000001203")
        pool = bb.grounding_pool([], include_escalations=True)
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0]["unpaid"], 1664.0)
        self.assertEqual(len(bb.grounding_pool(None)), 1)

    def test_artifact_from_agent_result_uses_obs_index_and_error_observations(self):
        out = {
            "ok": True,
            "answer": "查到欠款 1664 元，另一单未找到。",
            "steps": [
                {"step": 1, "tool": "debts", "ok": True, "note": "永辉超市应收欠款 1664 元", "obs_index": 0},
                {"step": 2, "tool": "bill_detail", "ok": False, "note": "",
                 "observation": {"error": "未找到单据 XSCK999"}, "obs_index": None},
                {"step": 3, "tool": "escalate_routing", "ok": True, "note": "触发重路由"},
            ],
            "observations": [{
                "party": "永辉超市", "unpaid": 1664.0, "bill_number": "00000001203",
                "detail": {"nested": "z" * 500},
            }],
            "clarifications": [],
        }
        art = artifact_from_agent_result(1, "finance", "read", out)
        self.assertEqual(art.notes[0], "永辉超市应收欠款 1664 元")
        self.assertEqual(len(art.structured_facts), 2, "escalate_routing 不污染事实")
        self.assertEqual(art.structured_facts[0]["key_fields"]["bill_number"], "00000001203")
        self.assertEqual(len(art.structured_facts[0]["key_fields"]["detail"]["nested"]), 500)
        self.assertIn("未找到单据 XSCK999", json.dumps(art.grounding_observations, ensure_ascii=False))
        self.assertEqual(art.resolved_entities["party"], "永辉超市")
        self.assertIn("00000001203", art.resolved_entities["bills"])

    def test_thread_safe_concurrent_records(self):
        bb = RunBlackboard()
        errs = []

        def worker(i):
            try:
                bb.record_fact(1, {"tool": "debts", "key_fields": {"amount": i}, "note": f"n{i}"})
                bb.record_note(1, f"note-{i}")
                bb.record_entity(1, "party", f"p-{i}")
                bb.record_grounding(1, {"amount": i})
            except Exception as e:  # pragma: no cover
                errs.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errs, [])
        self.assertEqual(len(bb.structured_facts), 12)
        self.assertEqual(len(bb.notes), 12)
        self.assertEqual(len(bb.grounding_observations), 12)
        self.assertTrue(bb.get(1))


if __name__ == "__main__":
    unittest.main()
