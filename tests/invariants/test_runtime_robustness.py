#!/usr/bin/env python3
"""运行时健壮性 + token 成本账本独立不变量测试（v8 深审修复验收）。

覆盖：
R1 墙钟预算真正约束 LLM 层且预算不足不重试；
R2 native tools → 手写 JSON 续跑保留 steps/observations/tokens/messages 与错误码；
R3 协议 quirk 不因数字型 prose 翻转、带 TTL 且可按请求覆盖；
R4 单核失败路径保留已产出的草稿/动作事件；
R5 单请求 UsageLedger（工具内 LLM 调用记账/cached/reasoning/估算器/tools schema/不擅自提额）；
R6 SSE step 事件只推精简摘要 + 事件写失败传播取消；
R7 附件/图片上下文注入 v8 且精简上下文不丢附件目录；
R8 非对象 JSON / 截断参数 / SSE chunk 解析失败 / length 截断重试；
R9 熔断器配置生效 + 按工具/档案/租户隔离；
R10 context_builder 主数据按行级权限过滤。
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
APP = os.path.join(ROOT, "app")
if APP not in sys.path:
    sys.path.insert(0, APP)

from core import agent as agentmod          # noqa: E402
from core import config as cfgmod           # noqa: E402
from core import context_builder as ctxmod  # noqa: E402
from core import llm as llmmod              # noqa: E402
from core import perms as permsmod          # noqa: E402
from core import tools as toolsmod          # noqa: E402
from core.agents import single_core as scmod  # noqa: E402
from core.runtime import budget as budgetmod  # noqa: E402
from core.runtime import circuit as circuitmod  # noqa: E402
from core.runtime import executor as execmod  # noqa: E402

PROF = {"model": "mock-rt", "base_url": "http://rt.local/v1", "api_key": "k", "temperature": 0}


def _tool(name="t", run=None, read_only=True, **extra):
    t = {
        "desc": "测试工具",
        "args_hint": "{}",
        "read_only": read_only,
        "args_schema": {"type": "object", "properties": {}},
        "compact_schema": {"type": "object", "properties": {}},
        "run": run or (lambda a: ({"v": 1}, "值 1")),
    }
    t.update(extra)
    return {name: t}


class _Clock(object):
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


class _FakeSock(object):
    def __init__(self):
        self.timeout = None

    def settimeout(self, s):
        self.timeout = s


class _SlowSSE(object):
    """按 socket read timeout 推进假时钟的无限心跳响应：证明总耗时被墙钟截断。"""

    def __init__(self, clock, per_line=10.0):
        self.clock = clock
        self.per_line = per_line
        self.sock = _FakeSock()
        self.closed = False

    def readline(self):
        to = self.sock.timeout
        if to is not None and to <= self.per_line:
            self.clock.advance(to)
            raise TimeoutError("timed out")
        self.clock.advance(self.per_line)
        return b'data: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n'

    def close(self):
        self.closed = True


class _FakeConn(object):
    def close(self):
        pass


class TestR1WallDeadline(unittest.TestCase):
    def setUp(self):
        self._saved_quirks = set(llmmod._quirks)
        llmmod._quirks.clear()

    def tearDown(self):
        llmmod._quirks.clear()
        llmmod._quirks.update(self._saved_quirks)

    def test_stream_timeouts_clamped_to_deadline(self):
        clock = _Clock(100.0)
        with mock.patch.object(llmmod, "_now", clock):
            to = llmmod._stream_timeouts({"model": "hy4"}, "agent", deadline_at=clock.t + 3.0)
        self.assertLessEqual(to["wall"], 3.0)
        self.assertLessEqual(to["first_chunk"], 3.0)
        self.assertLessEqual(to["connect"], 3.0)

    def test_llm_total_wall_never_exceeds_budget(self):
        clock = _Clock(0.0)
        deadline = 5.0

        def fresh(*a, **k):
            return _FakeConn(), _SlowSSE(clock, per_line=10.0)

        tools = [{"type": "function", "function": {
            "name": "t", "description": "d",
            "parameters": {"type": "object", "properties": {}}}}]
        with mock.patch.object(llmmod, "_now", clock), \
             mock.patch.object(llmmod, "_backoff_sleep", lambda s: clock.advance(s)), \
             mock.patch.object(llmmod, "_record_usage", lambda *a, **k: None), \
             mock.patch.object(llmmod, "_open_stream", side_effect=fresh):
            with self.assertRaises(llmmod.LLMTimeoutError):
                llmmod._chat_with_tools(PROF, [{"role": "user", "content": "hi"}], tools,
                                        deadline_at=deadline)
        self.assertLessEqual(clock.t, deadline + 1e-9,
                             "单次 LLM 调用总耗时 %.2fs 超出请求预算 %.2fs" % (clock.t, deadline))

    def test_no_retry_when_remaining_budget_insufficient(self):
        clock = _Clock(0.0)
        calls = {"n": 0}

        def fake_post(*a, **k):
            calls["n"] += 1
            raise llmmod.LLMTimeoutError("first_chunk", 1.0)

        with mock.patch.object(llmmod, "_now", clock):
            with mock.patch.object(llmmod, "_post", side_effect=fake_post):
                with self.assertRaises(llmmod.LLMTimeoutError):
                    llmmod._post_retry("http://x", {}, "k", stream=True,
                                       deadline_at=clock.t + 0.5)
        self.assertEqual(calls["n"], 1, "剩余预算不足一次尝试时必须停止重试")


class TestR2NativeJsonStateCarry(unittest.TestCase):
    def setUp(self):
        self._saved_quirks = set(llmmod._quirks)
        llmmod._quirks.clear()

    def tearDown(self):
        llmmod._quirks.clear()
        llmmod._quirks.update(self._saved_quirks)

    def test_partial_native_steps_tokens_messages_carried_to_json(self):
        tools = _tool("stock_query", lambda a: ({"stock": 10}, "库存 10 瓶"))
        tcalls = {"n": 0}

        def fake_tools(prof, messages, openai_tools, collect=None, **kw):
            tcalls["n"] += 1
            if tcalls["n"] == 1:
                if collect is not None:
                    collect.update({"prompt_tokens": 100, "completion_tokens": 20,
                                    "cached_tokens": 60, "reasoning_tokens": 5})
                return {"content": "", "tool_calls": [
                    {"id": "c1", "name": "stock_query", "arguments": {}}]}
            raise llmmod.NativeToolsUnsupportedError("unsupported")

        seen_json_msgs = []

        def fake_chat(prof, messages, collect=None, **kw):
            seen_json_msgs.append([dict(m) for m in messages])
            if collect is not None:
                collect.update({"prompt_tokens": 50, "completion_tokens": 10})
            return json.dumps({"thought": "答", "final": "库存 10 瓶"})

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("查库存", tools, max_steps=3, native_tools="auto")

        self.assertTrue(out["ok"])
        tools_steps = [s for s in out["steps"] if s.get("tool") == "stock_query"]
        self.assertEqual(len(tools_steps), 1, "回落 JSON 后已执行步骤必须保留")
        self.assertEqual(out["meta"]["protocol"], "json_loop")
        self.assertEqual(out["tokens"]["prompt"], 150, "native+JSON token 必须累计不丢")
        self.assertEqual(out["tokens"]["completion"], 30)
        self.assertEqual(out["tokens"]["cached_tokens"], 60)
        self.assertEqual(out["tokens"]["reasoning"], 5)
        self.assertTrue(seen_json_msgs, "JSON 循环必须被调用")
        blob = json.dumps(seen_json_msgs[0], ensure_ascii=False)
        self.assertIn("stock_query", blob, "native 阶段 tool_call 历史消息必须保留给 JSON 续跑")
        self.assertIn('\\"stock\\": 10', blob, "native 阶段工具观察消息必须保留给 JSON 续跑")

    def test_error_code_not_overwritten_by_empty_response(self):
        tools = _tool("stock_query", lambda a: ({"stock": 10}, "库存 10 瓶"))
        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat_with_tools",
                               side_effect=llmmod.NativeToolsUnsupportedError("no tools")), \
             mock.patch.object(llmmod, "_chat", return_value=""):
            out = agentmod.run_agent("查库存", tools, max_steps=2, native_tools="auto")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "NATIVE_TOOLS_UNSUPPORTED",
                         "原始协议错误码不得被 LLM_EMPTY_RESPONSE 覆盖")


class TestR3QuirkEvidenceTTLOverride(unittest.TestCase):
    def setUp(self):
        self._saved = set(llmmod._quirks)
        self._saved_exp = dict(llmmod._quirk_expiry)
        llmmod._quirks.clear()
        llmmod._quirk_expiry.clear()

    def tearDown(self):
        llmmod._quirks.clear()
        llmmod._quirks.update(self._saved)
        llmmod._quirk_expiry.clear()
        llmmod._quirk_expiry.update(self._saved_exp)

    def test_numeric_prose_does_not_flip_native_protocol(self):
        prof = dict(PROF, base_url="http://rt-num.local/v1", model="m-num")
        tools = _tool("stock_query", lambda a: ({"stock": 50}, "库存 50 瓶"))

        def fake_tools(prof_, messages, openai_tools, collect=None, **kw):
            if collect is not None:
                collect.update({"prompt_tokens": 10, "completion_tokens": 5})
            return {"content": "库存大约 50 瓶。", "tool_calls": []}

        calls = {"chat": 0}

        def fake_chat(*a, **k):
            calls["chat"] += 1
            return json.dumps({"thought": "答", "final": "好的"})

        with mock.patch.object(cfgmod, "agent_profile", lambda: prof), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("可乐还有多少库存", tools, max_steps=2, native_tools="auto")
        self.assertFalse(llmmod._has_quirk(prof, "no_native_tools"),
                         "数字型 prose 回答不得添加 no_native_tools quirk 永久翻转协议")
        self.assertEqual(calls["chat"], 0, "无协议证据时不应静默回落 JSON")
        self.assertEqual(out.get("meta", {}).get("protocol"), "native_tools")

    def test_quirk_ttl_and_request_override(self):
        prof = {"base_url": "http://ttl.local/v1", "model": "m-ttl"}
        clock = _Clock(500.0)
        with mock.patch.object(llmmod, "_now", clock):
            llmmod._add_quirk(prof, "no_native_tools", ttl_s=10)
            self.assertTrue(llmmod._has_quirk(prof, "no_native_tools"))
            clock.advance(11)
            self.assertFalse(llmmod._has_quirk(prof, "no_native_tools"),
                             "quirk 必须在 TTL 过期后自动失效（不得永久毒化）")
            llmmod._add_quirk(prof, "no_native_tools", ttl_s=100)
            with llmmod.quirk_override({"no_native_tools": False}):
                self.assertFalse(llmmod._has_quirk(prof, "no_native_tools"),
                                 "请求级 override 必须临时覆盖已记录 quirk")
        self.assertFalse(llmmod._has_quirk(dict(prof, force_native_tools=True),
                                           "no_native_tools"))

    def test_protocol_error_still_records_quirk(self):
        prof = {"base_url": "http://proto.local/v1", "model": "m-proto", "api_key": "k"}
        tools = [{"type": "function", "function": {
            "name": "t", "description": "d",
            "parameters": {"type": "object", "properties": {}}}}]
        err = __import__("urllib.error", fromlist=["HTTPError"]).HTTPError(
            "http://proto.local/v1/chat/completions", 400, "bad", {},
            __import__("io").BytesIO(b'{"error":"tools unsupported"}'))
        with mock.patch.object(llmmod, "_record_usage", lambda *a, **k: None), \
             mock.patch.object(llmmod, "_backoff_sleep", lambda s: None), \
             mock.patch.object(llmmod, "_open_stream", side_effect=err):
            with self.assertRaises(llmmod.NativeToolsUnsupportedError):
                llmmod._chat_with_tools(prof, [{"role": "user", "content": "hi"}], tools)
        self.assertTrue(llmmod._has_quirk(prof, "no_native_tools"))


class TestR4SingleCorePartial(unittest.TestCase):
    def test_failure_path_returns_drafts_actions_and_slots(self):
        draft = {"batch_id": "b1", "bills": [{
            "draft": {"biz": "purchase_in", "party": "美宜佳", "items": []},
            "preview": {"total": 100}}]}
        action = {"action_draft": {"kind": "bill.create", "domain": "purchase",
                                   "title": "采购草稿", "summary": "美宜佳", "risk": "L1"}}
        seen_slots = []

        def build_slots(prev, actions, clars):
            seen_slots.append((list(actions), list(clars)))
            return [{"slot": 0, "actions": len(actions)}]

        def fake_run(*a, **kw):
            return {"ok": False, "error_code": "WALL_TIMEOUT", "message": "超时",
                    "steps": [], "observations": [], "tokens": {"prompt": 10, "completion": 2}}

        def dedup(drafts, actions):
            return list(drafts), list(actions), []

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(scmod, "assemble_single_core_tools", return_value=([], True, [])), \
             mock.patch.object(scmod.agentmod, "run_agent", side_effect=fake_run):
            res = scmod.run_single_core_ask(
                "下采购单", {"model": "m"}, None, None, [], permsmod.PermissionContext(role="admin"),
                {"enabled": True}, "off", lambda e: None, "", None, None, None,
                [draft], [action], dedup_fn=dedup, build_slots_fn=build_slots)
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["drafts"]), 1, "失败路径不得丢已产出草稿")
        self.assertEqual(len(res["actions"]), 1, "失败路径不得丢已产出动作")
        self.assertTrue(res.get("partial"))
        self.assertEqual(res["action_slots"], [{"slot": 0, "actions": 1}])
        self.assertTrue(seen_slots and len(seen_slots[0][0]) == 1)


class TestR5UsageLedgerAndEstimates(unittest.TestCase):
    def setUp(self):
        self._saved = set(llmmod._quirks)
        llmmod._quirks.clear()

    def tearDown(self):
        llmmod._quirks.clear()
        llmmod._quirks.update(self._saved)

    def test_estimate_tokens_by_char_class(self):
        zh = "库存" * 50           # 100 CJK
        ascii_json = json.dumps({"rows": [{"id": i, "name": "item"} for i in range(30)]})
        self.assertGreater(llmmod._estimate_tokens(zh), 50)
        old_ascii = int(round(len(ascii_json) * 0.8))
        self.assertLess(llmmod._estimate_tokens(ascii_json), old_ascii * 0.6,
                        "ASCII/JSON 估算不应再被 0.8*len 高估 2-3 倍")

    def test_usage_jsonl_has_cached_and_reasoning(self):
        tmp = tempfile.mkdtemp(prefix="rt-usage-")
        usage = {"prompt_tokens": 1800, "completion_tokens": 120, "cached_tokens": 1500,
                 "reasoning_tokens": 80, "estimated": False}
        with mock.patch.object(cfgmod, "data_dir", lambda: tmp), \
             mock.patch.object(cfgmod, "current_request_user", lambda: "u1"):
            llmmod._record_usage(PROF, "agent", usage, 123)
        with open(os.path.join(tmp, "usage.jsonl"), encoding="utf-8") as f:
            rec = json.loads(f.readline())
        self.assertEqual(rec["cached_tokens"], 1500)
        self.assertEqual(rec["reasoning_tokens"], 80)

    def test_prompt_estimates_include_tools_schema_and_dynamic_last_msgs(self):
        static_est, dyn0 = agentmod._prompt_estimates("SYS", [{"role": "system", "content": "SYS"}])
        static_tools, dyn1 = agentmod._prompt_estimates(
            "SYS", [{"role": "system", "content": "SYS"}],
            tools_payload=agentmod._tools_payload_for_est(_tool()))
        self.assertGreater(static_tools, static_est, "tools schema 必须计入 prompt 静态估算")
        self.assertGreaterEqual(dyn1, 0)

        # 多步调用后 last_call_msgs 不能因缺 nonlocal 恒为空 → prompt_dynamic_est 必须 > 0
        replies = [json.dumps({"thought": "查", "tool": "t", "args": {}}),
                   json.dumps({"thought": "答", "final": "值 1"})]

        def fake_chat(prof, messages, collect=None, **kw):
            if collect is not None:
                collect.update({"prompt_tokens": 100, "completion_tokens": 10})
            return replies.pop(0)

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("查", _tool(), max_steps=3, native_tools="off")
        self.assertGreater(out["meta"]["prompt_dynamic_est"], 0,
                           "last_call_msgs nonlocal 修复后动态估算不得恒为 0")
        self.assertGreater(out["meta"]["tools_schema_est"], 0)

    def test_tool_internal_llm_call_uses_request_ledger_and_budget(self):
        tool_usage = {"prompt_tokens": 300, "completion_tokens": 40,
                      "cached_tokens": 200, "reasoning_tokens": 15}
        real_chat = llmmod._chat

        def tool_run(a):
            txt = llmmod._chat(PROF, [{"role": "user", "content": "parse"}], purpose="parse")
            return {"parsed": txt}, "解析 1 单"

        tools = _tool("draft_x", tool_run)
        n = {"c": 0}

        def fake_or_real(prof, messages, *a, **kw):
            if kw.get("purpose") == "parse":
                return real_chat(prof, messages, *a, **kw)
            n["c"] += 1
            col = kw.get("collect")
            if n["c"] == 1:
                if col is not None:
                    col.update({"prompt_tokens": 100, "completion_tokens": 20})
                return json.dumps({"thought": "起草", "tool": "draft_x", "args": {}})
            if col is not None:
                col.update({"prompt_tokens": 80, "completion_tokens": 10})
            return json.dumps({"thought": "答", "final": "解析 1 单"})

        budget = budgetmod.ExecutionBudget(token_limit=10000, wall_timeout_s=30)
        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_or_real), \
             mock.patch.object(llmmod, "_post", return_value=("{\"ok\":1}", dict(tool_usage))), \
             mock.patch.object(llmmod, "_record_usage", lambda *a, **k: None):
            out = agentmod.run_agent("起草", tools, max_steps=3, native_tools="off",
                                     token_budget=budget)
        self.assertTrue(out["ok"])
        self.assertEqual(out["tokens"]["prompt"], 480)
        self.assertEqual(out["tokens"]["completion"], 70)
        self.assertEqual(out["tokens"]["cached_tokens"], 200)
        self.assertEqual(out["tokens"]["reasoning"], 15)
        self.assertEqual(budget.spent, 550, "工具内 LLM 调用必须从同一请求预算扣")
        self.assertEqual(budget.get_ledger().calls, 3)
        self.assertEqual(out["meta"]["cached_tokens"], 200)

    def test_single_core_does_not_override_budget_limit(self):
        budget = budgetmod.ExecutionBudget(token_limit=5000, wall_timeout_s=30)
        captured = {}

        def fake_run(goal, tools, **kw):
            captured["limit"] = kw.get("token_budget").limit
            return {"ok": True, "answer": "ok", "steps": [], "tokens": {},
                    "meta": {"budget_consumed": True}, "observations": [], "grounded": True}

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(scmod, "assemble_single_core_tools", return_value=([], True, [])), \
             mock.patch.object(scmod.agentmod, "run_agent", side_effect=fake_run):
            scmod.run_single_core_ask(
                "查", {"model": "m"}, None, None, [], permsmod.PermissionContext(role="admin"),
                {"enabled": True, "max_request_tokens_single_core": 120000}, "off",
                lambda e: None, "", None, None, None, [], [], budget=budget)
        self.assertEqual(captured["limit"], 5000, "single_core 不得擅自把请求预算升到 120k")


class TestR6SSEPayloadAndCancel(unittest.TestCase):
    def setUp(self):
        self._saved = set(llmmod._quirks)
        llmmod._quirks.clear()

    def tearDown(self):
        llmmod._quirks.clear()
        llmmod._quirks.update(self._saved)

    def test_step_event_compact_but_result_step_full(self):
        big = {"rows": [{"id": i, "note": "x" * 80} for i in range(200)]}
        tools = _tool("big", lambda a: (big, "查询完成"))
        replies = [json.dumps({"thought": "查", "tool": "big", "args": {}}),
                   json.dumps({"thought": "答", "final": "完成"})]
        events = []

        def fake_chat(prof, messages, collect=None, **kw):
            if collect is not None:
                collect.update({"prompt_tokens": 10, "completion_tokens": 5})
            return replies.pop(0)

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("查", tools, max_steps=3, native_tools="off",
                                     on_event=events.append)
        step_ev = next(e for e in events if e.get("type") == "step")
        compact = step_ev["step"]["observation"]
        self.assertLess(len(json.dumps(compact, ensure_ascii=False)), 900,
                        "SSE step 事件不得推送完整 200 行观察")
        self.assertIn("_preview", compact)
        self.assertEqual(len(out["steps"][0]["observation"]["rows"]), 200,
                         "完整观察必须仍保留在结果 steps[] 里")

    def test_broken_pipe_stops_agent_and_tool_execution(self):
        called = {"tool": 0}

        def run_tool(a):
            called["tool"] += 1
            return {"v": 1}, "ok"

        tools = _tool("t", run_tool)
        calls = {"llm": 0}

        def fake_chat(prof, messages, collect=None, **kw):
            calls["llm"] += 1
            return json.dumps({"thought": "查", "tool": "t", "args": {}})

        def bad_emit(evt):
            if evt.get("type") in ("action", "step"):
                raise BrokenPipeError("client gone")

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("查", tools, max_steps=4, native_tools="off",
                                     on_event=bad_emit)
        self.assertFalse(out["ok"])
        self.assertEqual(out.get("error_code"), "CANCELLED")
        self.assertEqual(called["tool"], 0, "事件写失败后工具不得继续执行")
        self.assertEqual(calls["llm"], 1, "取消后不得继续调用 LLM")

    def test_executor_event_failure_prevents_handler(self):
        called = {"n": 0}
        tool = _tool("x", lambda a: (called.__setitem__("n", called["n"] + 1) or {"v": 1}, "1"))["x"]

        def boom(evt):
            raise RuntimeError("broken writer")

        data, note, extra, ok, lat, meta = execmod.execute_tool_with_guard(
            "x", {}, tool, on_event=boom)
        self.assertFalse(ok)
        self.assertEqual(called["n"], 0)
        self.assertEqual(data.get("error_code"), "CANCELLED")


class TestR7AttachmentContext(unittest.TestCase):
    def test_single_core_injects_attachment_and_image_context(self):
        captured = {}

        def fake_run(goal, tools, **kw):
            captured.update(kw)
            return {"ok": True, "answer": "ok", "steps": [], "tokens": {},
                    "meta": {"budget_consumed": True}, "observations": [], "grounded": True}

        att = [{"name": "采购单.pdf", "kind": "text", "size": 1234,
                "text": "可乐 10 瓶", "error": ""}]
        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(scmod, "assemble_single_core_tools", return_value=([], True, [])), \
             mock.patch.object(scmod.agentmod, "run_agent", side_effect=fake_run):
            scmod.run_single_core_ask(
                "处理采购单", {"model": "m"}, None, None, [], permsmod.PermissionContext(role="admin"),
                {"enabled": True}, "off", lambda e: None, "", None, None, att, [], [])
        ctx = captured.get("context_block", "")
        self.assertIn("采购单.pdf", ctx)
        self.assertIn("1234", ctx)
        self.assertIn("可乐 10 瓶", ctx)

        # 精简上下文（append-only）必须保留附件目录，不得只剩日期/主数据
        compact = agentmod._compact_context_block(
            "处理采购单", ctx, None, [], None, {"enabled": True, "compact_context": True})
        self.assertIn("采购单.pdf", compact)
        self.assertIn("1234", compact)

        # 图片提示
        captured.clear()
        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(scmod, "assemble_single_core_tools", return_value=([], True, [])), \
             mock.patch.object(scmod.agentmod, "run_agent", side_effect=fake_run):
            scmod.run_single_core_ask(
                "拍了一张单据", {"model": "m"}, None, None, [], permsmod.PermissionContext(role="admin"),
                {"enabled": True}, "off", lambda e: None, "",
                ["data:image/png;base64,AAAA"], None, None, [], [])
        self.assertIn("图片", captured.get("context_block", ""))


class TestR8RobustnessEdges(unittest.TestCase):
    def setUp(self):
        self._saved = set(llmmod._quirks)
        llmmod._quirks.clear()

    def tearDown(self):
        llmmod._quirks.clear()
        llmmod._quirks.update(self._saved)

    def test_non_object_json_is_fed_back_not_crash(self):
        seen = []
        seq = ["[]", "null", '"x"', "123",
               json.dumps({"thought": "答", "final": "完成"})]

        def fake_chat(prof, messages, collect=None, **kw):
            if collect is not None:
                collect.update({"prompt_tokens": 10, "completion_tokens": 5})
            seen.append(messages)
            return seq.pop(0)

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("查", _tool(), max_steps=6, native_tools="off")
        self.assertTrue(out["ok"])
        errs = [s["observation"].get("error_code") for s in out["steps"]
                if isinstance(s.get("observation"), dict)]
        self.assertEqual(errs.count("BAD_ACTION_SHAPE"), 4,
                         "[]/null/\"x\"/123 必须作为形状错误回喂而非 AttributeError 逃逸")
        self.assertTrue(all("correction" in s["observation"]
                            for s in out["steps"]
                            if isinstance(s.get("observation"), dict)
                            and s["observation"].get("error_code") == "BAD_ACTION_SHAPE"))

    def test_truncated_action_args_is_error_observation_not_silent_empty(self):
        called = {"n": 0}
        tools = _tool("t", lambda a: (called.__setitem__("n", called["n"] + 1) or {"v": 1}, "值 1"))
        replies = [json.dumps({"thought": "调", "tool": "t", "args": '{"qty":'}),
                   json.dumps({"thought": "答", "final": "完成"})]

        def fake_chat(prof, messages, collect=None, **kw):
            if collect is not None:
                collect.update({"prompt_tokens": 10, "completion_tokens": 5})
            return replies.pop(0)

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("查", tools, max_steps=3, native_tools="off")
        self.assertEqual(called["n"], 0, "截断的参数 JSON 绝不能被静默当 {} 执行")
        self.assertTrue(any(s.get("observation", {}).get("error_code") == "ARG_JSON_TRUNCATED"
                            for s in out["steps"] if isinstance(s.get("observation"), dict)))

    def test_native_truncated_arguments_is_error_observation(self):
        called = {"n": 0}
        tools = _tool("t", lambda a: (called.__setitem__("n", called["n"] + 1) or {"v": 1}, "值 1"))
        n = {"c": 0}

        def fake_tools(prof, messages, openai_tools, collect=None, **kw):
            n["c"] += 1
            if n["c"] == 1:
                if collect is not None:
                    collect.update({"prompt_tokens": 10, "completion_tokens": 5})
                return {"content": "", "tool_calls": [{
                    "id": "c1", "name": "t", "arguments": {},
                    "parse_error": "工具调用参数 JSON 无法解析（可能被截断）"}]}
            return {"content": "完成", "tool_calls": []}

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat_with_tools", side_effect=fake_tools):
            out = agentmod.run_agent("查", tools, max_steps=3, native_tools="on")
        self.assertTrue(out["ok"])
        self.assertEqual(called["n"], 0)
        self.assertTrue(any(s.get("observation", {}).get("error_code") == "ARG_JSON_TRUNCATED"
                            for s in out["steps"] if isinstance(s.get("observation"), dict)))

    def test_sse_bad_chunk_raises_explicit_error(self):
        class R:
            def __init__(self):
                self.lines = [b'data: {"broken"', b""]
                self.closed = False

            def readline(self):
                return self.lines.pop(0)

            def close(self):
                self.closed = True

        with mock.patch.object(llmmod, "_open_stream", return_value=(_FakeConn(), R())), \
             mock.patch.object(llmmod, "_record_usage", lambda *a, **k: None):
            with self.assertRaises(llmmod.LLMFastFailError) as cm:
                llmmod._post("http://x/v1/chat/completions", {"messages": []}, "k", stream=True)
        self.assertEqual(cm.exception.error_code, "LLM_SSE_BAD_CHUNK")

    def test_length_truncation_retries_once_with_raised_tokens(self):
        calls = {"n": 0, "max_tokens": []}

        def fake_chat(prof, messages, collect=None, **kw):
            calls["n"] += 1
            calls["max_tokens"].append(kw.get("decision_max_tokens"))
            if calls["n"] == 1:
                if collect is not None:
                    collect.update({"prompt_tokens": 100, "completion_tokens": 10,
                                    "finish_reason": "length"})
                return '{"thought":"查","tool":"t","args":{'
            if collect is not None:
                collect.update({"prompt_tokens": 100, "completion_tokens": 10,
                                "finish_reason": "stop"})
            return json.dumps({"thought": "答", "final": "完成"})

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            out = agentmod.run_agent("查", _tool(), max_steps=3, native_tools="off")
        self.assertTrue(out["ok"])
        self.assertEqual(calls["n"], 2, "finish_reason=length 截断必须提额重试一次")
        self.assertEqual(calls["max_tokens"][1], 3000, "截断重试必须把决策输出上限提额")
        self.assertEqual(out["meta"]["length_truncations"], 1)


class TestR9CircuitConfigAndIsolation(unittest.TestCase):
    def test_scope_isolation_and_config_applied(self):
        b = circuitmod.ToolCircuitBreaker(failure_threshold=2, reset_timeout_s=60)
        for _ in range(2):
            b.record_failure("tool_x", True, scope="tenantA|prof")
        self.assertFalse(b.allow("tool_x", "tenantA|prof")[0])
        self.assertTrue(b.allow("tool_x", "tenantB|prof")[0],
                        "一个租户的瞬态故障不得熔断其他租户")
        self.assertTrue(b.allow("tool_y", "tenantA|prof")[0])

        old_thr = circuitmod.TOOL_CIRCUIT_BREAKER.failure_threshold
        old_rst = circuitmod.TOOL_CIRCUIT_BREAKER.reset_timeout_s
        try:
            circuitmod.TOOL_CIRCUIT_BREAKER.reset()
            _, _, _, bk = agentmod._agent_runtime_limits(
                {"circuit_failure_threshold": 1, "circuit_reset_s": 7})
            self.assertIs(bk, circuitmod.TOOL_CIRCUIT_BREAKER)
            self.assertEqual(bk.failure_threshold, 1)
            self.assertEqual(bk.reset_timeout_s, 7.0)
        finally:
            circuitmod.TOOL_CIRCUIT_BREAKER.configure(failure_threshold=old_thr,
                                                      reset_timeout_s=old_rst)
            circuitmod.TOOL_CIRCUIT_BREAKER.reset()


class TestR10ContextBuilderPermissions(unittest.TestCase):
    class _Erp(object):
        def materials(self):
            return [{"id": 1, "name": "可乐", "model": "500ml"}]

        def suppliers(self, stype=None):
            if stype == "客户":
                return [{"id": 10, "supplier": "授权客户"}, {"id": 20, "supplier": "越权客户"}]
            return [{"id": 7, "supplier": "某供应商"}]

        def depots(self):
            return [{"id": 1, "name": "授权仓"}, {"id": 2, "name": "越权仓"}]

        def accounts(self):
            return [{"id": 5, "name": "基本户"}]

        def default_depot_name(self, direction="in"):
            return "越权仓" if direction == "in" else "授权仓"

    def test_restricted_member_does_not_see_unauthorized_master_data(self):
        member = permsmod.PermissionContext(
            login="m1", role="member", depot_flag=True, allowed_depots={1},
            customer_flag=True, allowed_customers={10})
        ctx = ctxmod.build_compact_context(
            self._Erp(), "查越权客户和越权仓还有可乐", perm_ctx=member)
        self.assertNotIn("越权客户", ctx)
        self.assertNotIn("越权仓", ctx)
        self.assertIn("授权客户", ctx)
        self.assertIn("授权仓", ctx)
        self.assertIn("可乐 500ml", ctx)

        admin = permsmod.PermissionContext(login="a", role="admin")
        admin_ctx = ctxmod.build_compact_context(
            self._Erp(), "查越权客户和越权仓", perm_ctx=admin)
        self.assertIn("越权客户", admin_ctx)
        self.assertIn("越权仓", admin_ctx)

    def test_restricted_member_via_agent_prompt_path(self):
        member = permsmod.PermissionContext(
            login="m1", role="member", depot_flag=True, allowed_depots={1},
            customer_flag=True, allowed_customers={10})
        seen = []
        tools = _tool("t", lambda a: ({"v": 1}, "值 1"))

        def fake_chat(prof, messages, collect=None, **kw):
            seen.append(json.dumps(messages, ensure_ascii=False))
            return json.dumps({"thought": "答", "final": "完成"})

        with mock.patch.object(cfgmod, "agent_profile", lambda: PROF), \
             mock.patch.object(llmmod, "_chat", side_effect=fake_chat):
            agentmod.run_agent("查客户", tools, max_steps=2, native_tools="off",
                               erp=self._Erp(), perm_ctx=member)
        blob = "\n".join(seen)
        self.assertNotIn("越权仓", blob)
        self.assertNotIn("客户：越权客户", blob)


if __name__ == "__main__":
    unittest.main()
