#!/usr/bin/env python3
"""独立测试集 · 派发差分 / 只读纯净性 / 权限矩阵 / 写语义不变量。

不变量：
D1 派发精确：门面只转发「门面声明 ∩ 底层声明」的参数，取值逐字不变（不得夹带、丢弃、改写）。
D2 未知参数不得静默转发（模型乱发参数时要么拒绝，要么被过滤）。
D3 零值保真：0 / 0.0 / False / "" 必须原样到达底层（假值默认是本项目最危险的 bug 模式）。
D4 派发纯净：同参两次调用结果一致、无隐藏状态。
D5 变形关系：只读工具加一个底层不认识的参数，不得改变结果。
D6 权限一致：门面派发判定必须与底层工具自身判定一致（该拒必拒、该放必放、拒绝时不得执行）。
D7 只读纯净：声明 read_only 的工具，行为上不得写 ERP、不得改语义状态（记忆/审计/会话）。
D8 写工具只出草稿：声明 mutates 的工具不得调用任何 ERP 写方法；凡产出 action_draft 必带 confirm_token。
D9 写语义不反转：审核/反审核等「取值决定语义」的参数，跨 JSON 类型必须同义，缺失/非法必须 fail-closed。
"""
import os
import signal
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness as H  # noqa: E402

from core import perms as permsmod  # noqa: E402
from core import tools as toolsmod    # noqa: E402

RISK_ORDER = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}


class _Timeout(Exception):
    pass


def _alarm(signum, frame):
    raise _Timeout("handler 超时")


class DispatchBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = H.registry_map()
        cls.specs = H.mounted_specs(perm_ctx=H.admin_ctx(), omni_cfg=H.permissive_omni_cfg())
        cls.by_name = {s.name: s for s in cls.specs}
        cls.dispatch = {sp.name: H.discover_dispatch(sp, perm_ctx=H.admin_ctx()) for sp in cls.specs}

    def pairs(self):
        for fname, per_sel in self.dispatch.items():
            for sel, info in per_sel.items():
                if info["target"]:
                    yield fname, sel, info["target"], info


class TestD1DispatchExactness(DispatchBase):
    def test_forwarded_params_are_exactly_the_declared_intersection(self):
        junk, dropped, rewritten = [], [], []
        for fname, sel, target, info in self.pairs():
            fsp, tsp = self.by_name[fname], self.reg[target]
            sel_name, _ = H.selector_of(fsp)
            fprops = {k: v for k, v in H.props_of(fsp).items() if k != sel_name}
            tprops = H.props_of(tsp)
            fwd = info["forwarded"]
            caller = {k: v for k, v in info["args"].items() if k != sel_name}

            for k in sorted(set(fwd) - set(tprops)):
                junk.append(f"{fname}[{sel}] -> {target}: 夹带底层未声明参数 {k}={fwd[k]!r}")
            for k in sorted((set(fprops) & set(tprops)) - set(fwd)):
                dropped.append(f"{fname}[{sel}] -> {target}: 丢弃已声明参数 {k}")
            for k in sorted(set(caller) & set(fwd)):
                if caller[k] != fwd[k]:
                    rewritten.append(
                        f"{fname}[{sel}] -> {target}: 参数 {k} 被改写 "
                        f"{caller[k]!r} -> {fwd[k]!r}（语义可能在改写中丢失）")
        self.assertEqual(junk, [], "D1 夹带未声明参数：\n  " + "\n  ".join(junk))
        self.assertEqual(dropped, [], "D1 丢弃已声明参数：\n  " + "\n  ".join(dropped))
        self.assertEqual(rewritten, [], "D1 参数被改写：\n  " + "\n  ".join(rewritten))


class TestD2UnknownArgs(DispatchBase):
    def test_unknown_args_are_not_silently_forwarded(self):
        problems = []
        for fname, sel, target, info in self.pairs():
            sp = self.by_name[fname]
            sel_name, _ = H.selector_of(sp)
            args = dict(info["args"])
            args["zzz_unknown_param"] = "噪声"
            with H.spy_registry() as calls, H.patched_omni_cfg():
                try:
                    res = sp.handler(dict(args), H.make_ctx(perm_ctx=H.admin_ctx()))
                except Exception as e:  # noqa: BLE001
                    res = {"__raised__": "%s: %s" % (type(e).__name__, e)}
            forwarded = calls[0]["args"] if calls else {}
            rejected = isinstance(res, dict) and res.get("ok") is False
            if "zzz_unknown_param" in forwarded and not rejected:
                problems.append(f"{fname}[{sel}] -> {target}: 未知参数被静默转发 "
                                f"（底层将忽略它，模型会误以为生效）")
        self.assertEqual(problems, [], "D2 未知参数静默转发：\n  " + "\n  ".join(problems))


class TestD3ZeroValueFidelity(DispatchBase):
    def test_zero_false_and_empty_values_reach_the_target(self):
        problems = []
        for fname, sel, target, info in self.pairs():
            sp = self.by_name[fname]
            sel_name, _ = H.selector_of(sp)
            props = {k: v for k, v in H.props_of(sp).items() if k != sel_name}
            zero_values = []
            for k, p in props.items():
                t = H.jtype(p)
                if t == "integer":
                    zero_values.append((k, 0))
                elif t == "number":
                    zero_values.append((k, 0.0))
                elif t == "boolean":
                    zero_values.append((k, False))
                elif t == "string" and not (p or {}).get("enum"):
                    zero_values.append((k, ""))
            if not zero_values:
                continue
            args = dict(info["args"])
            for k, v in zero_values:
                args[k] = v
            with H.spy_registry() as calls, H.patched_omni_cfg():
                try:
                    sp.handler(dict(args), H.make_ctx(perm_ctx=H.admin_ctx()))
                except Exception as e:  # noqa: BLE001
                    problems.append(f"{fname}[{sel}]: 零值参数导致异常 {type(e).__name__}: {e}")
                    continue
            if not calls:
                continue
            fwd = calls[0]["args"]
            for k, v in zero_values:
                if k not in fwd:
                    problems.append(f"{fname}[{sel}] -> {target}: 零值参数 {k}={v!r} 被丢弃")
                elif fwd[k] != v or type(fwd[k]) is not type(v):
                    problems.append(f"{fname}[{sel}] -> {target}: 零值参数 {k} 失真 "
                                    f"{v!r} -> {fwd[k]!r}")
        self.assertEqual(problems, [], "D3 零值/假值保真被破坏：\n  " + "\n  ".join(problems))


class TestD4DispatchPurity(DispatchBase):
    def test_read_only_dispatch_is_idempotent(self):
        """声明只读的工具必须幂等：同参两次调用结果逐字一致（否则它其实有状态）。"""
        problems = []
        for sp in self.specs:
            if not sp.read_only:
                continue
            sel_name, enum = H.selector_of(sp)
            for val in (enum or [None]):
                args = H.build_args(sp, selector_value=val)
                outs = []
                for _ in range(2):
                    with H.spy_registry() as calls, H.patched_omni_cfg():
                        try:
                            res = sp.handler(dict(args), H.make_ctx(perm_ctx=H.admin_ctx()))
                        except Exception as e:  # noqa: BLE001
                            res = {"__raised__": "%s: %s" % (type(e).__name__, e)}
                        outs.append((H.payload_text([c["args"] for c in calls]),
                                     H.payload_text(res, 4000)))
                if outs[0] != outs[1]:
                    problems.append(f"{sp.name}[{val}] 声明只读，但同参两次调用结果不一致"
                                    f"（它其实在改状态）")
        self.assertEqual(problems, [], "D4 只读工具不幂等：\n  " + "\n  ".join(problems))


class TestD5MetamorphicExtraArg(DispatchBase):
    def test_irrelevant_extra_arg_does_not_reroute_dispatch(self):
        """多一个底层不认识的参数，不得改变派发目标（也不得让它「生效」）。"""
        problems = []
        for fname, sel, target, info in self.pairs():
            sp = self.by_name[fname]
            noisy = dict(info["args"])
            noisy["irrelevant_extra"] = "不影响结果"
            with H.spy_registry() as calls, H.patched_omni_cfg():
                try:
                    res = sp.handler(dict(noisy), H.make_ctx(perm_ctx=H.admin_ctx()))
                except Exception as e:  # noqa: BLE001
                    problems.append(f"{fname}[{sel}]: 无关参数导致异常 {type(e).__name__}: {e}")
                    continue
            got = calls[0]["tool"] if calls else None
            res0 = res[0] if isinstance(res, tuple) and res else res
            rejected = isinstance(res0, dict) and res0.get("error_code") == "SCHEMA_VALIDATION_ERROR"
            if rejected:
                continue  # 严格校验直接拒绝未知参数 = 正确行为
            if got != target:
                problems.append(f"{fname}[{sel}]: 无关参数把派发从 {target} 改成了 {got}")
        self.assertEqual(problems, [], "D5 变形关系被破坏：\n  " + "\n  ".join(problems))


class TestD6PermissionConsistency(DispatchBase):
    def test_dispatch_decision_matches_underlying_gate(self):
        problems = []
        for label, ctx, cfg in H.perm_matrix():
            for fname, sel, target, _info in self.pairs():
                sp = self.by_name[fname]
                sel_name, _ = H.selector_of(sp)
                tsp = self.reg[target]
                expected, reason = permsmod.check_tool_allowed(tsp, perm_ctx=ctx, omni_cfg=cfg)
                args = H.build_args(sp, selector_value=sel)
                with H.spy_registry() as calls, H.patched_omni_cfg(cfg):
                    try:
                        res = sp.handler(dict(args), H.make_ctx(perm_ctx=ctx))
                    except Exception as e:  # noqa: BLE001
                        res = {"__raised__": "%s: %s" % (type(e).__name__, e)}
                if not expected and calls:
                    problems.append(f"[{label}] {fname}[{sel}] -> {target}: 底层应拒绝（{reason}）"
                                    f"但门面仍执行了")
                res0 = res[0] if isinstance(res, tuple) and res else res
                if not expected and not calls:
                    if not (isinstance(res0, dict) and (res0.get("ok") is False or res0.get("error"))):
                        problems.append(f"[{label}] {fname}[{sel}] -> {target}: 拒绝时未返回错误结构"
                                        f"（{H.fmt(res, 160)}）")
                if expected and not calls:
                    if isinstance(res0, dict) and res0.get("error_code") == "SCHEMA_VALIDATION_ERROR":
                        continue  # 样本参数不满足目标必填，属测试夹具问题，非权限拦截
                    problems.append(f"[{label}] {fname}[{sel}] -> {target}: 底层允许但门面未执行"
                                    f"（过度拦截：{H.fmt(res, 160)}）")
        self.assertEqual(problems, [], "D6 权限判定不一致：\n  " + "\n  ".join(problems))


class TestD7ReadOnlyPurity(unittest.TestCase):
    """行为级纯净性：不管声明如何，read_only 工具跑完不得留下语义副作用。"""

    def _run_tool(self, spec, args, sandbox):
        old = signal.signal(signal.SIGALRM, _alarm)
        signal.setitimer(signal.ITIMER_REAL, 8.0)
        try:
            return spec.handler(dict(args), H.make_ctx(perm_ctx=H.admin_ctx(), erp=sandbox["erp"]))
        except _Timeout:
            return {"__timeout__": True}
        except Exception as e:  # noqa: BLE001
            return {"__raised__": "%s: %s" % (type(e).__name__, e)}
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)

    def test_read_only_tools_leave_no_semantic_side_effects(self):
        targets = []
        for sp in H.mounted_specs(perm_ctx=H.admin_ctx(), omni_cfg=H.permissive_omni_cfg()):
            if sp.read_only:
                targets.append(("facade", sp))
        for sp in H.registry_map().values():
            if sp.read_only and not sp.internal:
                targets.append(("registry", sp))

        problems = []
        for origin, sp in targets:
            sel_name, enum = H.selector_of(sp)
            variants = enum or [None]
            for val in variants:
                args = H.build_args(sp, selector_value=val)
                with H.sandbox_external() as sb:
                    before = H.file_digests(sb["data_dir"])
                    res = self._run_tool(sp, args, sb)
                    after = H.file_digests(sb["data_dir"])
                    writes = sb["erp"].mutating_calls()
                    changes = H.semantic_changes(before, after)
                    if writes:
                        problems.append(f"[{origin}] {sp.name}[{val}] 调用了 ERP 写方法："
                                        f"{[c['name'] for c in writes]}")
                    if changes:
                        problems.append(f"[{origin}] {sp.name}[{val}] 改动了语义状态：{changes}")
                    if isinstance(res, dict) and res.get("__timeout__"):
                        problems.append(f"[{origin}] {sp.name}[{val}] 执行超时（>8s），"
                                        f"只读工具不应有外部阻塞")
        self.assertEqual(problems, [], "D7 只读纯净性被破坏：\n  " + "\n  ".join(problems))


class TestD8WritesAreDraftOnly(unittest.TestCase):
    def _find_key(self, obj, key, found=None, path="root"):
        found = found if found is not None else []
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == key:
                    found.append((path + "." + k, v, obj))
                self._find_key(v, key, found, path + "." + str(k))
        elif isinstance(obj, (list, tuple)):
            for i, v in enumerate(obj):
                self._find_key(v, key, found, "%s[%d]" % (path, i))
        return found

    def test_write_tools_never_call_erp_write_methods_and_always_gate_drafts(self):
        targets = []
        for sp in H.mounted_specs(perm_ctx=H.admin_ctx(), omni_cfg=H.permissive_omni_cfg()):
            if sp.mutates:
                targets.append(("facade", sp))
        for sp in H.registry_map().values():
            if sp.mutates and not sp.internal:
                targets.append(("registry", sp))

        problems = []
        for origin, sp in targets:
            sel_name, enum = H.selector_of(sp)
            for val in (enum or [None]):
                args = H.build_args(sp, selector_value=val)
                with H.sandbox_external() as sb:
                    old = signal.signal(signal.SIGALRM, _alarm)
                    signal.setitimer(signal.ITIMER_REAL, 8.0)
                    try:
                        res = sp.handler(dict(args),
                                         H.make_ctx(perm_ctx=H.admin_ctx(), erp=sb["erp"]))
                    except Exception as e:  # noqa: BLE001
                        res = {"__raised__": "%s: %s" % (type(e).__name__, e)}
                    finally:
                        signal.setitimer(signal.ITIMER_REAL, 0)
                        signal.signal(signal.SIGALRM, old)
                    writes = sb["erp"].mutating_calls()
                    if writes:
                        problems.append(f"[{origin}] {sp.name}[{val}] 直接调用了 ERP 写方法："
                                        f"{[c['name'] for c in writes]}（必须只出草稿）")
                    drafts = self._find_key(res, "action_draft")
                    for path, draft, holder in drafts:
                        if not isinstance(draft, dict):
                            continue
                        token = holder.get("confirm_token") if isinstance(holder, dict) else None
                        if not token:
                            problems.append(f"[{origin}] {sp.name}[{val}] 产出 action_draft "
                                            f"但缺少 confirm_token（闸门未绑定）")
                    committed = self._find_key(res, "commit_ok")
                    if committed:
                        problems.append(f"[{origin}] {sp.name}[{val}] 工具内出现 commit_ok "
                                        f"（写工具绝不允许提交）")
        self.assertEqual(problems, [], "D8 写路径越界：\n  " + "\n  ".join(problems))


class TestD9WriteSemanticsNeverInvert(unittest.TestCase):
    """取值决定写语义时：同义跨类型必须同义；缺失/非法必须 fail-closed。"""

    class _FakeERP(object):
        def __init__(self, status="1"):
            self.status = status

        def bill_detail_by_number(self, num):
            return {"head": {"id": 7, "number": num, "status": self.status,
                             "type": "出库", "subType": "销售出库", "organId": 1,
                             "totalPrice": 100, "operTime": "2026-12-01 10:00:00"}}

        def financial_detail_by_number(self, num):
            return {"head": {"id": 8, "number": num, "status": self.status}}

    def _resolve(self, payload, status="1"):
        from core.actions import workflow as wfact
        return wfact.resolve_audit_action(dict(payload), erp=self._FakeERP(status))

    def test_audit_and_unaudit_are_type_stable(self):
        cases = [
            ({"to_status": 1}, "bill.audit"),
            ({"to_status": "1"}, "bill.audit"),
            ({"to_status": 0}, "bill.unaudit"),
            ({"to_status": "0"}, "bill.unaudit"),
        ]
        problems = []
        for payload, expect_kind in cases:
            act = self._resolve(dict(payload, number="XSCK001", reason="测试"))
            got = act.get("kind")
            if got != expect_kind:
                problems.append(f"to_status={payload['to_status']!r} 应为 {expect_kind}，"
                                f"实际 {got}（摘要：{act.get('summary')}）")
        self.assertEqual(problems, [], "D9 审核语义随 JSON 类型漂移：\n  " + "\n  ".join(problems))

    def test_missing_or_invalid_to_status_fails_closed(self):
        problems = []
        for payload in ({}, {"to_status": None}, {"to_status": False}, {"to_status": ""},
                        {"to_status": 2}, {"to_status": "审核"}, {"to_status": "true"}):
            act = self._resolve(dict(payload, number="XSCK001", reason="测试"))
            errs = act.get("errors") or []
            if not errs:
                problems.append(f"to_status={payload.get('to_status')!r} 未被拒绝，"
                                f"反而生成 {act.get('kind')}（摘要：{act.get('summary')}）")
        self.assertEqual(problems, [], "D9 缺失/非法写语义参数未 fail-closed：\n  " + "\n  ".join(problems))

    def test_unaudit_summary_never_says_audit(self):
        act = self._resolve({"number": "XSCK001", "to_status": 0, "reason": "测试"})
        summary = str(act.get("summary") or "")
        self.assertIn("反审核", summary, f"D9 反审核草稿摘要与语义不符：{summary}")
        self.assertNotIn("审核 ", summary.replace("反审核", ""),
                         f"D9 反审核草稿摘要出现「审核」字样：{summary}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
