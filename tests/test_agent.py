#!/usr/bin/env python3
"""agent loop 离线单测：mock 掉 LLM 调用，验证控制流不变量。

跑法：python3 -m unittest tests.test_agent -v   （或 pytest tests/test_agent.py）
"""
import os
import sys
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import agent                       # noqa: E402
from core import llm as llmmod               # noqa: E402


def _resp(payload):
    """构造 mock _chat 的返回（_chat 返回纯文本，agent 里再 _extract_json）。"""
    import json
    return json.dumps(payload, ensure_ascii=False)


TOOLS = {
    "echo": {
        "desc": "回显数据",
        "args_hint": '{"x": 1}',
        "run": lambda args: ({"value": 102, "unit": "瓶"}, "库存 102 瓶"),
    },
    "boom": {
        "desc": "必定抛错",
        "args_hint": "{}",
        "run": lambda args: (_ for _ in ()).throw(RuntimeError("挂了")),
    },
}


class TestGrounding(unittest.TestCase):
    def test_numeric_grounded_ok(self):
        self.assertTrue(agent.numeric_grounded("还有 102 瓶", [{"value": 102}]))

    def test_numeric_grounded_reject_invented(self):
        # 99 不在任何观察里 → 不可信
        self.assertFalse(agent.numeric_grounded("还有 99 瓶", [{"value": 102}]))

    def test_numeric_grounded_empty_obs(self):
        # 没有观察时任何带数字的回答都不可信；无数字回答可信
        self.assertFalse(agent.numeric_grounded("还有 5 瓶", []))
        self.assertTrue(agent.numeric_grounded("系统里没有记录", []))

    def test_thousand_separator_normalized(self):
        self.assertTrue(agent.numeric_grounded("欠款 1,234.00 元", [{"amount": 1234}]))


class TestLoop(unittest.TestCase):
    def _run(self, replies):
        with mock.patch.object(cfgmod_holder(), "active_profile", lambda: {"model": "mock"}), \
             mock.patch.object(llmmod, "_chat", side_effect=replies):
            return agent.run_agent("库存还有多少", TOOLS, max_steps=4)


def cfgmod_holder():
    from core import config as cfgmod_
    return cfgmod_


class TestFlow(TestLoop):
    def test_two_step_then_final(self):
        replies = [
            _resp({"thought": "先查库存", "tool": "echo", "args": {"x": 1}}),
            _resp({"thought": "够了", "final": "还有 102 瓶"}),
        ]
        out = self._run(replies)
        self.assertTrue(out["ok"])
        self.assertEqual(out["answer"], "还有 102 瓶")
        self.assertTrue(out["grounded"])
        self.assertEqual(len(out["steps"]), 2)
        self.assertEqual(out["steps"][0]["tool"], "echo")
        self.assertEqual(out["steps"][0]["observation"]["value"], 102)

    def test_invented_number_is_returned_for_correction(self):
        # v9 根因：即使有真实工具观察，最终回答里的业务数字也必须可追溯到观察；
        # 编造的 55 不得返回，应回退到已由同一 FactLedger 校验的确定性兜底并保留 evidence。
        replies = [
            _resp({"thought": "查", "tool": "echo", "args": {}}),
            _resp({"thought": "作答", "final": "还有 55 瓶"}),
        ]
        out = self._run(replies)
        self.assertFalse(out["grounded"])
        self.assertNotIn("55", out["answer"])
        self.assertIn("102", out["answer"])
        self.assertTrue(out.get("evidence"))
        self.assertEqual(out["evidence"][0]["tool"], "echo")

    def test_unrepairable_answer_falls_back_to_template(self):
        # v9 根因：未接地回答回退到观察派生的兜底句，而不是把编造数字直接返回。
        replies = [
            _resp({"thought": "查", "tool": "echo", "args": {}}),
            _resp({"thought": "作答", "final": "还有 55 瓶"}),
        ]
        out = self._run(replies)
        self.assertFalse(out["grounded"])
        self.assertNotIn("55", out["answer"])
        self.assertIn("102", out["answer"])
        self.assertTrue(out.get("evidence"))
        self.assertFalse(out["meta"]["forced"])

    def test_unknown_tool_becomes_observation(self):
        replies = [
            _resp({"thought": "调错", "tool": "nope", "args": {}}),
            _resp({"thought": "改用 echo", "tool": "echo", "args": {}}),
            _resp({"thought": "答", "final": "102 瓶"}),
        ]
        out = self._run(replies)
        self.assertTrue(out["ok"])
        self.assertEqual(out["steps"][0]["ok"], False)
        self.assertIn("没有这个工具", out["steps"][0]["observation"]["error"])

    def test_tool_exception_recorded_not_raised(self):
        replies = [
            _resp({"thought": "调用会炸的工具", "tool": "boom", "args": {}}),
            _resp({"thought": "换一个", "tool": "echo", "args": {}}),
            _resp({"thought": "答", "final": "102 瓶"}),
        ]
        out = self._run(replies)
        self.assertTrue(out["ok"])
        self.assertFalse(out["steps"][0]["ok"])
        self.assertIn("挂了", out["steps"][0]["observation"]["error"])

    def test_budget_exhaust_forces_final(self):
        # 每轮都选工具（不同参数，避免误触发死循环检测）→ 步数预算耗尽 → 第 5 次调用是"只准作答"的收尾
        replies = [
            _resp({"thought": "查", "tool": "echo", "args": {"x": 1}}),
            _resp({"thought": "再查", "tool": "echo", "args": {"x": 2}}),
            _resp({"thought": "还查", "tool": "echo", "args": {"x": 3}}),
            _resp({"thought": "继续", "tool": "echo", "args": {"x": 4}}),
            _resp({"thought": "被迫作答", "final": "102 瓶"}),
        ]
        out = self._run(replies)
        self.assertTrue(out["ok"])
        self.assertTrue(any(s.get("forced_final") for s in out["steps"]))
        self.assertEqual(out["meta"]["forced"], False)
        self.assertEqual(out["answer"], "102 瓶")

    def test_total_failure_returns_template(self):
        # 4 步全选工具 + 收尾也抛错 → 模板句兜底
        def exploding(prompt_side=None):
            return None
        replies = [
            _resp({"thought": "查", "tool": "echo", "args": {}}),
            _resp({"thought": "再查", "tool": "echo", "args": {}}),
            _resp({"thought": "还查", "tool": "echo", "args": {}}),
            _resp({"thought": "继续", "tool": "echo", "args": {}}),
            RuntimeError("收尾也炸"),
        ]
        out = self._run(replies)
        self.assertTrue(out["ok"])
        self.assertEqual(out["answer"], "库存 102 瓶")
        self.assertTrue(out["meta"]["forced"])

    def test_terminal_tool_exits_without_extra_llm_call(self):
        """terminal=True 的工具成功返回后立刻结束循环，不再多调一次 LLM。"""
        box = {}
        tools = {
            "echo": TOOLS["echo"],
            "submit": {
                "desc": "提交结论", "args_hint": "{}", "terminal": True,
                "run": lambda a: (box.update(a) or {"accepted": True}, "已收"),
            },
        }
        replies = [
            _resp({"thought": "先查", "tool": "echo", "args": {}}),
            _resp({"thought": "交卷", "tool": "submit", "args": {"verdict": "ok"}}),
            AssertionError("terminal 工具返回后不应再调用 LLM"),
        ]
        with mock.patch.object(cfgmod_holder(), "active_profile", lambda: {"model": "mock"}), \
             mock.patch.object(llmmod, "_chat", side_effect=replies) as chat:
            out = agent.run_agent("测试", tools, max_steps=4)
        self.assertTrue(out["ok"])
        self.assertEqual(chat.call_count, 2)
        self.assertEqual(box["verdict"], "ok")
        self.assertTrue(out["meta"]["terminal"])

    def test_error_observation_marks_step_failed_and_internal_note_excluded(self):
        tools = {
            "bad_sql": {"desc": "报错工具", "args_hint": "{}",
                        "run": lambda a: ({"error": "ERROR 1054"}, None)},
            "internal_probe": {"desc": "内部探查", "args_hint": "{}", "internal": True,
                               "run": lambda a: ({"cols": ["id"]}, "内部字段样本：{\"a\": 1}")},
        }
        replies = [
            _resp({"thought": "探一下", "tool": "internal_probe", "args": {}}),
            _resp({"thought": "试一下", "tool": "bad_sql", "args": {}}),
            RuntimeError("收尾失败"),
        ]
        with mock.patch.object(cfgmod_holder(), "active_profile", lambda: {"model": "mock"}), \
             mock.patch.object(llmmod, "_chat", side_effect=replies):
            out = agent.run_agent("查排名", tools, max_steps=2)
        self.assertTrue(out["steps"][0]["ok"])
        self.assertFalse(out["steps"][1]["ok"])
        self.assertNotIn("样本", out["answer"])
        self.assertNotIn("{", out["answer"])

    def test_sticky_context_sent_on_second_step(self):
        seen = []
        def fake_chat(prof, msgs, **kw):
            seen.append(msgs[1]["content"])
            if len(seen) == 1:
                return _resp({"thought": "先查", "tool": "echo", "args": {}})
            return _resp({"thought": "答", "final": "102 瓶"})
        # 显式传 prompt_template 测试旧版重建式布局（首轮 FULL_CTX，次轮仅 STICKY_SQL）
        tpl = "{tool_catalog}\n{history}\n{max_steps}\n{goal}"
        with mock.patch.object(cfgmod_holder(), "active_profile", lambda: {"model": "mock"}), \
             mock.patch.object(cfgmod_holder(), "omni_config", lambda: {"enabled": False}), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agent.run_agent("库存", {"echo": TOOLS["echo"]}, max_steps=3,
                                  context_block="FULL_CTX", sticky_context="STICKY_SQL",
                                  prompt_template=tpl)
        self.assertTrue(out["ok"])
        self.assertIn("FULL_CTX", seen[0])
        self.assertNotIn("FULL_CTX", seen[1])
        self.assertIn("STICKY_SQL", seen[1])


if __name__ == "__main__":
    unittest.main()
