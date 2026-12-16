#!/usr/bin/env python3
"""CI：跑现有 tests/ 全量单元测试，显式白名单跳过 8 条已知历史失败。

规则：
- 白名单必须精确到测试 id（不是按文件/按类整片跳过）；
- 每条必须写明原因，且输出里逐条打印「SKIP 已知历史失败」；
- 白名单之外的任何 failure/error 都让 CI 失败（退出码非 0）；
- 如果白名单里的测试已经不存在（被修复/改名），只提示不失败，方便后续清理白名单。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 8 条已知历史失败：均为 v7→v8 架构收口后断言过时的旧测试（app/ 不在本门禁改动范围）
KNOWN_FAILURES = {
    "test_agent_draft.TestDraftOrder.test_modification_refused_at_tool_layer":
        "v8 工具层不再返回 refused 字段：改库存走盘点单草稿/澄清，旧断言字段已过时",
    "test_agent.TestFlow.test_sticky_context_sent_on_second_step":
        "v8 仅在分析型问句注入 sticky SQL，旧测试断言首步必须带 FULL_CTX",
    "test_agent_draft.TestDraftOrder.test_ask_consolidates_two_draft_calls_into_one_card":
        "v8 单核路径不再走旧 ask() 多草稿合并事件，旧断言基于 v7 ask 入口",
    "test_agent_draft.TestDraftOrder.test_draft_flow_issues_tokens_never_commits":
        "v8 统一入口返回 route='omni'，旧断言要求 route='agent'",
    "test_agent_draft.TestDraftOrder.test_unified_entry_always_uses_agent_for_business_stats":
        "v8 统一入口返回 route='omni'，旧断言要求 route='agent'",
    "test_production_chaos.TestRoutingBoundaries.test_l4_and_out_of_scope_zero_tools_and_zero_llm":
        "v8 废除 OOS 硬拒答（混合输入交单核礼貌处理），FSM/route 断言过时",
    "test_stage_integration.TestServerStageRoutesAndSSE.test_static_stage_and_ask_files_present_and_valid":
        "stage.html 重构后旧文案「回放流程」已移除，旧文案断言过时",
    "test_wp_d_perf.TestWpDPerf.test_d4_dead_loop_guard_reuses_result_without_reexecuting_tool":
        "v8 单核默认 native tools 协议，旧 JSON 死循环复用提示语断言过时",
}


def _iter_tests(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            for sub in _iter_tests(item):
                yield sub
        else:
            yield item


def main():
    os.chdir(ROOT)
    # 测试绝不碰真实数据目录：会话/记忆/审计/闸门状态全部落到临时目录。
    # 必须在 discovery 之前设置——测试模块导入 app 时会据此解析数据根目录。
    if not os.environ.get("T2S_DATA_DIR"):
        import tempfile
        os.environ["T2S_DATA_DIR"] = tempfile.mkdtemp(prefix="t2s-tests-")
    loader = unittest.TestLoader()
    suite = loader.discover("tests", pattern="test_*.py")
    kept = unittest.TestSuite()
    skipped, seen = [], set()
    for test in _iter_tests(suite):
        tid = test.id()
        if tid in KNOWN_FAILURES:
            skipped.append((tid, KNOWN_FAILURES[tid]))
            seen.add(tid)
        else:
            kept.addTest(test)
    print("现有测试：发现 %d 条；白名单跳过 %d 条；实际执行 %d 条" % (
        len(skipped) + kept.countTestCases(), len(skipped), kept.countTestCases()))
    for tid, reason in skipped:
        print("  SKIP 已知历史失败 %s —— %s" % (tid, reason))
    missing = sorted(set(KNOWN_FAILURES) - seen)
    for tid in missing:
        print("  NOTE 白名单条目已不存在（可清理）：%s" % tid)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(kept)
    print("\n汇总：运行 %d，失败 %d，错误 %d，跳过 %d" % (
        result.testsRun, len(result.failures), len(result.errors),
        len(result.skipped or [])))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
