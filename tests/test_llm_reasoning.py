#!/usr/bin/env python3
"""LLM 请求体构造（推理强度 / 厂商参数透传）单测。

背景（2026-11-09 F12）：不同厂商对「推理强度」的叫法与形态不一——OpenAI 系
reasoning_effort(minimal/low/medium/high) 已成事实标准；Qwen 等只有开/关思考
（enable_thinking）；Claude 系用 thinking 配置对象。方案：档案级
reasoning_effort + extra_body 透传两个旋钮；agent 决策步默认 low（档案显式
设置优先），配合 agent_max_tokens 输出封顶（F10）。端点不认的参数 400 一次
后记入 _quirks 自动摘除。
"""
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import llm as llmmod      # noqa: E402

MSG = [{"role": "user", "content": "hi"}]


class TestBasePayload(unittest.TestCase):
    def setUp(self):
        self._saved = set(llmmod._quirks)

    def tearDown(self):
        llmmod._quirks.clear()
        llmmod._quirks.update(self._saved)

    def _payload(self, prof=None, **kw):
        return llmmod._base_payload(prof or {"model": "m", "temperature": 0}, MSG, **kw)

    def test_plain_profile_has_no_optional_params(self):
        p = self._payload()
        self.assertNotIn("reasoning_effort", p)
        self.assertNotIn("max_tokens", p)

    def test_profile_effort_explicit(self):
        p = self._payload({"model": "m", "temperature": 0, "reasoning_effort": "high"})
        self.assertEqual(p["reasoning_effort"], "high")

    def test_extra_effort_used_when_profile_unset(self):
        """agent 决策步的建议值：档案没设置时才生效。"""
        p = self._payload(extra_effort="low")
        self.assertEqual(p["reasoning_effort"], "low")

    def test_profile_effort_wins_over_extra(self):
        p = self._payload({"model": "m", "temperature": 0, "reasoning_effort": "medium"},
                          extra_effort="low")
        self.assertEqual(p["reasoning_effort"], "medium")

    def test_quirk_no_reasoning_drops_param(self):
        llmmod._quirks.add("no_reasoning_effort")
        p = self._payload({"model": "m", "temperature": 0, "reasoning_effort": "high"},
                          extra_effort="low")
        self.assertNotIn("reasoning_effort", p)

    def test_extra_body_merged_and_reserved_filtered(self):
        prof = {"model": "m", "temperature": 0,
                "extra_body": {"enable_thinking": False, "model": "hijack", "x": None}}
        p = self._payload(prof)
        self.assertFalse(p["enable_thinking"])
        self.assertEqual(p["model"], "m")          # 保留键不许被覆盖
        self.assertNotIn("x", p)                   # None 值不透传

    def test_quirk_no_extra_body_drops(self):
        llmmod._quirks.add("no_extra_body")
        p = self._payload({"model": "m", "temperature": 0,
                           "extra_body": {"enable_thinking": False}})
        self.assertNotIn("enable_thinking", p)

    def test_agent_purpose_caps_output(self):
        p = self._payload(purpose="agent")
        self.assertEqual(p["max_tokens"], 2000)    # 默认封顶（hy4 高推理需思考余量）
        p2 = self._payload({"model": "m", "temperature": 0, "agent_max_tokens": 300},
                           purpose="agent")
        self.assertEqual(p2["max_tokens"], 300)

    def test_force_json_adds_response_format(self):
        p = self._payload(force_json=True)
        self.assertEqual(p["response_format"], {"type": "json_object"})
        p2 = self._payload(force_json=False)
        self.assertNotIn("response_format", p2)

    def test_quirks_scoped_per_profile(self):
        """某端点不认 reasoning_effort 不应污染另一个端点/模型。"""
        prof_a = {"base_url": "https://a.example/v1", "model": "m1", "temperature": 0, "reasoning_effort": "low"}
        prof_b = {"base_url": "https://b.example/v1", "model": "m2", "temperature": 0, "reasoning_effort": "low"}
        llmmod._add_quirk(prof_a, "no_reasoning_effort")
        pa = llmmod._base_payload(prof_a, MSG)
        pb = llmmod._base_payload(prof_b, MSG)
        self.assertNotIn("reasoning_effort", pa)
        self.assertEqual(pb.get("reasoning_effort"), "low")

    def test_extract_json_with_braces_in_string(self):
        """JSON 字符串字面量里含花括号 { } 时，括号扫描不能提前截断。"""
        raw = '前置说明 {"thought": "备注含 {测试} 括号", "final": "答案是 {A}"} 尾部'
        obj = llmmod._extract_json(raw)
        self.assertEqual(obj["thought"], "备注含 {测试} 括号")
        self.assertEqual(obj["final"], "答案是 {A}")

    def test_fallback3_preserves_decision_max_tokens(self):
        """_chat 降级分支 #3（撤掉 response_format）仍必须透传 decision_max_tokens。"""
        from unittest import mock
        import urllib.error
        seen = []

        def fake_post(url, payload, api_key, **kw):
            seen.append(dict(payload))
            if payload.get("response_format"):
                raise urllib.error.HTTPError(url, 400, "bad", {}, None)
            return '{"ok":1}', {"prompt_tokens": 10, "completion_tokens": 5}

        prof = {"base_url": "https://x.example/v1", "model": "mx", "api_key": "k", "temperature": 0}
        with mock.patch.object(llmmod, "_post_retry", side_effect=fake_post):
            llmmod._chat(prof, MSG, purpose="agent", decision_max_tokens=2600)
        self.assertGreaterEqual(len(seen), 2)
        self.assertEqual(seen[-1]["max_tokens"], 2600)


class _FakeClock(object):
    """可控单调时钟：让流式超时测试无需真实等待。"""

    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class _FakeStreamResp(object):
    """按脚本吐 SSE 行的假响应；每读一行可推进假时钟，并可模拟 socket 超时。"""

    def __init__(self, lines, clock=None, per_line=0.0, raise_after=None):
        self._lines = list(lines)
        self._clock = clock
        self._per = per_line
        self._raise_after = raise_after
        self.reads = 0
        self.closed = False

    def readline(self):
        self.reads += 1
        if self._clock is not None and self._per:
            self._clock.advance(self._per)
        if self._raise_after is not None and self.reads > self._raise_after:
            raise TimeoutError("timed out")
        if not self._lines:
            return b""
        return self._lines.pop(0)

    def close(self):
        self.closed = True


class _FakeConn(object):
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _sse(obj):
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")


_TOOLS = [{"type": "function", "function": {"name": "stock_query", "description": "查库存",
                                           "parameters": {"type": "object", "properties": {}}}}]
_PROF = {"base_url": "http://x/v1", "model": "hy4", "api_key": "k", "temperature": 0}


class TestWp3R2StreamingTimeouts(unittest.TestCase):
    """WP-3 / R2：四段式流式超时 + 精准降级（spec/multi-agent-runtime.md §6.2）。"""

    def setUp(self):
        self._saved = set(llmmod._quirks)
        llmmod._quirks.clear()

    def tearDown(self):
        llmmod._quirks.clear()
        llmmod._quirks.update(self._saved)

    def _patches(self):
        return (
            mock.patch.object(llmmod, "_backoff_sleep", lambda s: None),
            mock.patch.object(llmmod, "_record_usage", lambda *a, **k: None),
        )

    def test_timeout_constants_match_spec(self):
        self.assertEqual(llmmod.CONNECT_TIMEOUT, 8.0)
        self.assertEqual(llmmod.FIRST_CHUNK_TIMEOUT, 35.0)
        self.assertEqual(llmmod.FIRST_CHUNK_TIMEOUT_PLAIN, 15.0)
        self.assertEqual(llmmod.INTER_CHUNK_TIMEOUT, 25.0)
        self.assertEqual(llmmod.WALL_TIMEOUT, 60.0)
        self.assertEqual(llmmod.PLANNER_WALL_TIMEOUT, 30.0)
        self.assertEqual(llmmod.PROTOCOL_FALLBACK_STATUS, (400, 404, 422))
        self.assertEqual(llmmod.MAX_FAST_RETRIES, 1)

    def test_stream_timeouts_thinking_vs_plain_and_planner(self):
        self.assertEqual(llmmod._stream_timeouts({"model": "hy4"}, "agent")["first_chunk"], 35.0)
        self.assertEqual(
            llmmod._stream_timeouts({"model": "gpt-4o", "thinking": False}, "agent")["first_chunk"], 15.0)
        self.assertEqual(llmmod._stream_timeouts({"model": "x"}, "agent")["wall"], 60.0)
        self.assertEqual(llmmod._stream_timeouts({"model": "x"}, "omni_plan")["wall"], 30.0)

    def test_stream_timeout_never_falls_back_to_blocking_non_stream(self):
        """流式超时 → 快速熔断，绝不调用 _post_raw_json（120s 阻塞非流式）。"""
        resp = _FakeStreamResp([], raise_after=0)
        p1, p2 = self._patches()
        with p1, p2, \
             mock.patch.object(llmmod, "_open_stream", return_value=(_FakeConn(), resp)), \
             mock.patch.object(llmmod, "_post_raw_json",
                               side_effect=AssertionError("超时严禁回落阻塞非流式")):
            with self.assertRaises(llmmod.LLMTimeoutError) as ctx:
                llmmod._chat_with_tools(_PROF, MSG, _TOOLS)
        self.assertEqual(ctx.exception.error_code, "LLM_TIMEOUT")
        self.assertEqual(ctx.exception.phase, "first_chunk")

    def test_reasoning_content_heartbeat_20s_not_killed(self):
        """连续 20s 推送 delta.reasoning_content 思考流 → 不得被首块/块间超时误杀。"""
        clock = _FakeClock()
        lines = [_sse({"choices": [{"delta": {"reasoning_content": "思考中…"}}]}) for _ in range(4)]
        lines.append(_sse({"choices": [{"delta": {"content": "可乐库存 50 瓶"}}]}))
        lines.append(_sse({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "function": {"name": "stock_query", "arguments": "{}"}}]}}]}))
        lines.append(b"data: [DONE]\n\n")
        resp = _FakeStreamResp(lines, clock=clock, per_line=5.0)
        u = {}
        p1, p2 = self._patches()
        with p1, p2, \
             mock.patch.object(llmmod, "_now", clock), \
             mock.patch.object(llmmod, "_open_stream", return_value=(_FakeConn(), resp)), \
             mock.patch.object(llmmod, "_post_raw_json",
                               side_effect=AssertionError("不应回落非流式")):
            out = llmmod._chat_with_tools(_PROF, MSG, _TOOLS, collect=u)
        self.assertGreaterEqual(clock.t, 20.0, "测试必须真实模拟 ≥20s 的思考流")
        self.assertEqual(out["content"], "可乐库存 50 瓶")
        self.assertEqual(out["tool_calls"][0]["name"], "stock_query")
        self.assertGreater(u.get("ttfb_ms", 0), 0)

    def test_wall_timeout_kills_endless_heartbeat(self):
        """持续心跳超过墙钟 60s → 必须熔断（防线程泄漏）。"""
        clock = _FakeClock()
        lines = [_sse({"choices": [{"delta": {"reasoning_content": "思考中…"}}]}) for _ in range(12)]

        def _fresh_stream(*a, **kw):     # 每次尝试都给一条新的流（含 1 次短退避重试）
            return _FakeConn(), _FakeStreamResp(list(lines), clock=clock, per_line=10.0)

        p1, p2 = self._patches()
        with p1, p2, \
             mock.patch.object(llmmod, "_now", clock), \
             mock.patch.object(llmmod, "_open_stream", side_effect=_fresh_stream), \
             mock.patch.object(llmmod, "_post_raw_json",
                               side_effect=AssertionError("墙钟超时严禁回落")):
            with self.assertRaises(llmmod.LLMTimeoutError) as ctx:
                llmmod._chat_with_tools(_PROF, MSG, _TOOLS)
        self.assertEqual(ctx.exception.phase, "wall")
        self.assertGreaterEqual(clock.t, 60.0)

    def test_http_5xx_and_429_fast_fail_without_non_stream(self):
        """5xx / 429：最多短退避重试 1 次后快速失败，绝不回落阻塞非流式。"""
        for code, err_code in ((503, "LLM_UPSTREAM_ERROR"), (429, "LLM_RATE_LIMITED")):
            err = urllib.error.HTTPError("http://x/v1/chat/completions", code, "bad", {},
                                         io.BytesIO(b"upstream"))
            p1, p2 = self._patches()
            with p1, p2, \
                 mock.patch.object(llmmod, "_open_stream", side_effect=err), \
                 mock.patch.object(llmmod, "_post_raw_json",
                                   side_effect=AssertionError("5xx/429 严禁回落阻塞非流式")):
                with self.assertRaises(llmmod.LLMFastFailError) as ctx:
                    llmmod._chat_with_tools(_PROF, MSG, _TOOLS)
            self.assertEqual(ctx.exception.error_code, err_code)

    def test_protocol_400_stream_hint_allows_non_stream(self):
        """仅 400/404/422 且报错体含 stream 协议特征时，才允许切非流式。"""
        err = urllib.error.HTTPError("http://x/v1/chat/completions", 400, "bad", {},
                                     io.BytesIO(b'{"error": "stream not supported"}'))
        p1, p2 = self._patches()
        with p1, p2, \
             mock.patch.object(llmmod, "_open_stream", side_effect=err), \
             mock.patch.object(llmmod, "_post_raw_json", return_value={
                 "choices": [{"message": {"content": "ok", "tool_calls": []}}], "usage": None}):
            out = llmmod._chat_with_tools(_PROF, MSG, _TOOLS)
        self.assertEqual(out["content"], "ok")

    def test_bare_400_without_protocol_hint_does_not_fall_back(self):
        """普通 400（参数错误）不是协议不兼容：不得切非流式。"""
        err = urllib.error.HTTPError("http://x/v1/chat/completions", 400, "bad", {},
                                     io.BytesIO(b'{"error": "invalid model"}'))
        p1, p2 = self._patches()
        with p1, p2, \
             mock.patch.object(llmmod, "_open_stream", side_effect=err), \
             mock.patch.object(llmmod, "_post_raw_json",
                               side_effect=AssertionError("非协议不兼容不得回落")):
            with self.assertRaises(RuntimeError):
                llmmod._chat_with_tools(_PROF, MSG, _TOOLS)

    def test_empty_stream_is_not_treated_as_protocol_error(self):
        """流式 200 但零事件 → 空响应（交 R1 自愈），绝不回落阻塞非流式。"""
        resp = _FakeStreamResp([])
        p1, p2 = self._patches()
        with p1, p2, \
             mock.patch.object(llmmod, "_open_stream", return_value=(_FakeConn(), resp)), \
             mock.patch.object(llmmod, "_post_raw_json",
                               side_effect=AssertionError("零事件不得回落")):
            out = llmmod._chat_with_tools(_PROF, MSG, _TOOLS)
        self.assertEqual(out["content"], "")
        self.assertEqual(out["tool_calls"], [])

    def test_chat_timeout_retries_once_and_never_goes_non_stream(self):
        """_chat：流式超时最多短退避重试 1 次，且从不进入非流式分支。"""
        seen = []

        def fake_post(url, payload, api_key, stream=False, **kw):
            seen.append(stream)
            raise llmmod.LLMTimeoutError("first_chunk", llmmod.FIRST_CHUNK_TIMEOUT)

        p1, p2 = self._patches()
        with p1, p2, mock.patch.object(llmmod, "_post", side_effect=fake_post):
            with self.assertRaises(llmmod.LLMTimeoutError):
                llmmod._chat(_PROF, MSG, purpose="agent")
        self.assertEqual(seen, [True, True], "只允许 1 次重试，且绝不调用非流式")

    def test_chat_5xx_fast_fail_without_non_stream(self):
        seen = []

        def fake_post(url, payload, api_key, stream=False, **kw):
            seen.append(stream)
            raise urllib.error.HTTPError(url, 502, "bad", {}, io.BytesIO(b"bad gateway"))

        p1, p2 = self._patches()
        with p1, p2, mock.patch.object(llmmod, "_post", side_effect=fake_post):
            with self.assertRaises(llmmod.LLMFastFailError) as ctx:
                llmmod._chat(_PROF, MSG, purpose="agent")
        self.assertEqual(ctx.exception.error_code, "LLM_UPSTREAM_ERROR")
        self.assertNotIn(False, seen, "5xx 严禁回落阻塞非流式")

    def test_chat_protocol_400_still_allows_non_stream_fallback(self):
        """协议不兼容（400 + stream 特征）时保留既有三级降级能力（R6 兼容）。"""
        seen = []

        def fake_post(url, payload, api_key, stream=False, **kw):
            seen.append(stream)
            if stream:
                raise urllib.error.HTTPError(url, 400, "bad", {},
                                             io.BytesIO(b"stream not supported"))
            return "兜底文本", {"prompt_tokens": 10, "completion_tokens": 5}

        p1, p2 = self._patches()
        with p1, p2, mock.patch.object(llmmod, "_post", side_effect=fake_post):
            text = llmmod._chat(_PROF, MSG, purpose="agent")
        self.assertEqual(text, "兜底文本")
        self.assertEqual(seen[-1], False, "协议不兼容时允许最终切非流式")


if __name__ == "__main__":
    unittest.main()
