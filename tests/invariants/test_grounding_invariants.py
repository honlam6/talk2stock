#!/usr/bin/env python3
"""独立测试集 · 数字接地与终局校验不变量。

不变量：
G1 观察里出现过的数字（值/字符串/嵌套/负数/千分位）必须被允许。
G2 确定性推导必须被允许：计数、同列求和、同对象差值、乘积、商、百分比、万元换算。
G3 无推导路径的数字必须被拦（含中文数字、只出现在 SQL/报错文本里的数字）。
G4 校验不得被措辞绕过：问号结尾、抱歉/无法、失败词、澄清标记、最后一轮、零观察 final。
G5 系统上下文事实（今天的日期）不得被当成编造。
G6 序号/排名/风险等级/量词不得被当成编造。
G7 兜底答案不得倾倒原始 JSON，且自身必须接地。
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness as H  # noqa: E402

from core import agent as agentmod          # noqa: E402
from core import config as cfgmod           # noqa: E402
from core.runtime import verifier as vmod   # noqa: E402

FAKE_PROF = {"name": "test", "base_url": "http://127.0.0.1:9/v1", "api_key": "k",
             "model": "test-model"}


def read_tool(obs, note="观察：销售额 200 元"):
    return {
        "t_read": {
            "desc": "读数据", "args_hint": "{}", "read_only": True, "risk": "L0",
            "internal": False, "terminal": False, "terminal_on_draft": False,
            "args_schema": {"type": "object", "properties": {}},
            "compact_schema": {"type": "object", "properties": {}},
            "run": lambda args: (obs, note),
        }
    }


def run_json_loop(final_text, obs=None, max_steps=3, goal="查一下本月销售",
                  script_extra=None, note="观察：销售额 200 元"):
    """用假 LLM 跑 JSON 动作循环；返回 (结果, 每次调用的 messages)。"""
    tools = read_tool(obs if obs is not None else {"sell": 200}, note=note)
    script = []
    if obs is not None:
        script.append(json.dumps({"thought": "先查", "tool": "t_read", "args": {}},
                                 ensure_ascii=False))
    script.append(json.dumps({"thought": "作答", "final": final_text}, ensure_ascii=False))
    if script_extra:
        script.extend(script_extra)
    calls = []

    def fake_chat(prof, messages, **kw):
        calls.append(messages)
        if script:
            return script.pop(0)
        return json.dumps({"thought": "结束", "final": "（无更多动作）"}, ensure_ascii=False)

    with mock.patch("core.llm._chat", fake_chat), \
            mock.patch("core.config.agent_profile", return_value=dict(FAKE_PROF)):
        res = agentmod.run_agent(goal, tools, max_steps=max_steps, native_tools="off",
                                 parallel_readonly=False, erp=None)
    return res, calls


class TestG1ObservedNumbersAllowed(unittest.TestCase):
    def test_numbers_in_observations_are_allowed(self):
        obs = [{"total": 61, "name": "可口可乐 500ml", "rows": [{"qty": 9, "price": 3.5}]},
               {"note": "累计入库 130 瓶，累计出库 405 瓶", "neg": -30}]
        cases = [
            "可口可乐共 61 瓶",
            "退货仓还有 9 瓶",
            "单价 3.5 元",
            "累计出库 405 瓶",
            "退货 -30 元",
            "合计 1,000 元" if False else "数量 130 瓶",
        ]
        for ans in cases:
            self.assertTrue(agentmod.numeric_grounded(ans, obs, goal=""),
                            "G1 观察内数字被误杀：%s" % ans)

    def test_thousands_separator_and_trailing_zeros(self):
        obs = [{"amount": 1010.0}]
        for ans in ("应收 1,010 元", "应收 1010.00 元", "应收 1010 元"):
            self.assertTrue(agentmod.numeric_grounded(ans, obs, goal=""),
                            "G1 同值不同写法被误杀：%s" % ans)


class TestG2DeterministicDerivations(unittest.TestCase):
    def test_counts_sums_and_differences(self):
        obs = [{"rows": [{"qty": 10}, {"qty": 20}, {"qty": 30}],
                "safe": 80, "current": 42}]
        for ans in ("共 3 条", "合计 60", "缺口 38", "总安全线 80"):
            self.assertTrue(agentmod.numeric_grounded(ans, obs, goal=""),
                            "G2 确定性推导被误杀：%s" % ans)

    def test_products_quotients_and_percentages(self):
        obs = [{"qty": 100, "price": 3.5, "sold": 47, "total": 200}]
        for ans in ("总价 350 元", "占比 23.5%", "平均 2 元", "100 瓶 × 3.5 元 = 350 元"):
            self.assertTrue(agentmod.numeric_grounded(ans, obs, goal=""),
                            "G2 乘除/百分比推导被误杀：%s" % ans)

    def test_wan_yuan_conversion(self):
        obs = [{"amount": 81310}]
        for ans in ("约 8.13 万元", "8.1 万元"):
            self.assertTrue(agentmod.numeric_grounded(ans, obs, goal=""),
                            "G2 万元换算被误杀：%s" % ans)


class TestG3FabricationBlocked(unittest.TestCase):
    def test_unrelated_number_is_blocked(self):
        obs = [{"sell": 200}]
        for ans in ("本月销售 9999 元", "库存 888 瓶", "欠款 12345 元"):
            self.assertFalse(agentmod.numeric_grounded(ans, obs, goal=""),
                             "G3 编造数字未被拦截：%s" % ans)

    def test_chinese_numerals_are_blocked(self):
        obs = [{"sell": 200}]
        for ans in ("本月销售 九百九十九 元", "共 一千二百 瓶", "欠款 叁佰元"):
            self.assertFalse(agentmod.numeric_grounded(ans, obs, goal=""),
                             "G3 中文数字编造未被拦截：%s" % ans)

    def test_numbers_only_in_sql_or_error_text_are_not_facts(self):
        obs = [{"sql": "SELECT * FROM t WHERE id = 9999", "error": "未找到单号 77777",
                "rows": [{"qty": 10}]}]
        for ans in ("数量 9999", "单号 77777"):
            self.assertFalse(agentmod.numeric_grounded(ans, obs, goal=""),
                             "G3 只出现在 SQL/报错文本里的数字被当成事实：%s" % ans)


class TestG4NoPhrasingBypass(unittest.TestCase):
    def test_zero_observation_question_tail_cannot_bypass(self):
        ok, missing = vmod.check_zero_obs_fabrication(
            "共 999 元，对吗？", [], [], "查一下销售",
            agentmod._numbers_in, agentmod._answer_numbers_in)
        self.assertFalse(ok, "G4 零观察 + 问号结尾绕过了编造拦截（缺：%s）" % missing)

    def test_zero_observation_apology_cannot_bypass(self):
        ok, _ = vmod.check_zero_obs_fabrication(
            "抱歉，共 999 元", [], [], "查一下销售",
            agentmod._numbers_in, agentmod._answer_numbers_in)
        self.assertFalse(ok, "G4 零观察 + 抱歉措辞绕过了编造拦截")

    def test_clarification_flag_cannot_disable_grounding(self):
        safe, info = vmod.verify_final_response(
            "应收合计 9999 元", goal="谁欠我钱", steps=[], observations=[{"sell": 200}],
            is_clarification=True,
            numeric_grounded_fn=agentmod.numeric_grounded,
            answer_numbers_in_fn=agentmod._answer_numbers_in,
            numbers_in_fn=agentmod._numbers_in,
            allow_numbers_fn=agentmod._allow_numbers,
            fallback_answer_fn=agentmod._fallback_answer,
            fallback_notes=[])
        self.assertFalse(info.get("grounded"),
                         "G4 澄清标记让编造数字原样通过：%s" % safe)
        self.assertNotIn("9999", safe, "G4 编造数字仍出现在最终回答里")

    def test_failure_wording_cannot_return_fabricated_numbers(self):
        safe, info = vmod.verify_final_response(
            "执行超时，共 9999 元", goal="谁欠我钱", steps=[], observations=[{"sell": 200}],
            numeric_grounded_fn=agentmod.numeric_grounded,
            answer_numbers_in_fn=agentmod._answer_numbers_in,
            numbers_in_fn=agentmod._numbers_in,
            allow_numbers_fn=agentmod._allow_numbers,
            fallback_answer_fn=agentmod._fallback_answer,
            fallback_notes=[])
        self.assertNotIn("9999", safe, "G4 失败措辞把编造数字带回给用户：%s" % safe)

    def test_last_step_zero_observation_final_is_blocked(self):
        res, _ = run_json_loop("本月销售 9999 元", obs=None, max_steps=1, goal="本月销售多少")
        ans = str(res.get("answer") or "")
        self.assertNotIn("9999", ans,
                         "G4 最后一轮零观察 final 带着编造数字返回：%s" % ans)
        self.assertFalse(res.get("grounded", True),
                         "G4 最后一轮零观察 final 仍标记 grounded=True")

    def test_last_step_ungrounded_final_is_not_returned(self):
        res, _ = run_json_loop("本月销售 9999 元", obs={"sell": 200}, max_steps=1,
                               goal="本月销售多少")
        ans = str(res.get("answer") or "")
        self.assertNotIn("9999", ans, "G4 最后一轮未接地 final 直接返回：%s" % ans)

    def test_fabricated_answer_with_question_mark_end_to_end(self):
        res, _ = run_json_loop("本月销售 9999 元，对吗？", obs={"sell": 200}, max_steps=2,
                               goal="本月销售多少")
        ans = str(res.get("answer") or "")
        self.assertNotIn("9999", ans, "G4 问号结尾绕过端到端接地：%s" % ans)


class TestG5ContextFactsAllowed(unittest.TestCase):
    def test_today_date_from_context_is_not_fabrication(self):
        import datetime
        today = datetime.date.today()
        ans = "今天（%s）销售额 200 元" % today.strftime("%Y-%m-%d")
        res, _ = run_json_loop(ans, obs={"sell": 200}, max_steps=2, goal="今天卖了多少钱")
        out = str(res.get("answer") or "")
        self.assertIn("200", out, "G5 合法答案被兜底吞掉：%s" % out)
        self.assertNotIn("未能通过工具", out, "G5 上下文日期被当成编造拦截：%s" % out)


class TestG6OrdinalsAndUnits(unittest.TestCase):
    def test_list_markers_rank_and_risk_levels_are_not_numbers(self):
        obs = [{"sell": 200}]
        for ans in ("1. 本月销售 200 元", "（1）销售 200 元", "第1名 200 元",
                    "L1 风险 200 元", "接口 /api/v2/ 返回 200 元"):
            self.assertTrue(agentmod.numeric_grounded(ans, obs, goal=""),
                            "G6 序号/排名/风险等级被当成编造：%s" % ans)


class TestG7FallbackIsClean(unittest.TestCase):
    def test_fallback_answer_has_no_raw_json_and_is_grounded(self):
        notes = ["「可口可乐 500ml」当前库存 61瓶。"]
        obs = [{"material": "可口可乐 500ml", "model": "500ml*24", "total": 61}]
        steps = [{"tool": "erp_inventory", "ok": True, "observation": obs[0]}]
        fb = agentmod._fallback_answer(notes, steps)
        self.assertNotIn("{", fb, "G7 兜底答案倾倒原始 JSON：%s" % fb[:200])
        self.assertTrue(agentmod.numeric_grounded(fb, obs, goal=""),
                        "G7 兜底答案自身不接地：%s" % fb[:200])

    def test_ungrounded_fallback_is_replaced_by_safe_default(self):
        """兜底句本身不接地时，终局校验必须换成安全默认句，绝不把未接地文本给用户。"""
        safe, info = vmod.verify_final_response(
            "库存 61 瓶，另有 98765 瓶在途", goal="查库存",
            steps=[{"tool": "erp_inventory", "ok": True, "observation": {"total": 61}}],
            observations=[{"total": 61}],
            numeric_grounded_fn=agentmod.numeric_grounded,
            answer_numbers_in_fn=agentmod._answer_numbers_in,
            numbers_in_fn=agentmod._numbers_in,
            allow_numbers_fn=agentmod._allow_numbers,
            fallback_answer_fn=agentmod._fallback_answer,
            fallback_notes=["库存 98765 瓶在途"])
        self.assertNotIn("98765", safe, "G7 未接地的兜底句被直接返回：%s" % safe)
        self.assertFalse(info.get("grounded"))

    def test_fallback_never_contains_unobserved_numbers(self):
        notes = ["只读查询返回 3 行，首行：{\"qty\": 61}"]
        steps = [{"tool": "sql_query", "ok": True, "observation": {"rows": [{"qty": 61}]}}]
        fb = agentmod._fallback_answer(notes, steps)
        self.assertTrue(agentmod.numeric_grounded(fb, [{"rows": [{"qty": 61}]}], goal=""),
                        "G7 兜底答案含观察外数字：%s" % fb[:200])


if __name__ == "__main__":
    unittest.main(verbosity=2)
