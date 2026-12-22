#!/usr/bin/env python3
"""独立测试集 · 工具面契约不变量（从注册表与需求推导，不读门面私有映射表）。

被测不变量（每条都是「要求」，不是现状）：
K1 能力完备：注册表里每个非内部工具都必须能通过模型可见的工具面触达（否则=能力静默丢失）。
K2 元数据不弱化：门面声明的 risk/read_only/mutates/terminal_on_draft/permission 不得弱于其底层目标。
K3 参数不丢失：底层工具的每个参数都必须能通过工具面表达（除非在 EXEMPT_PARAMS 显式声明理由）。
K4 类型保真：同名参数的类型必须一致；底层有枚举时门面枚举必须是超集。
K5 选择器闭合：枚举每个取值恰好派发一个目标；枚举外的取值必须 fail-closed（不得静默落到默认分支）。
K6 挂载确定性：挂载结果与用户文本无关、按名排序、字节稳定（Prefix Cache 友好）。
K7 配置门一致：被配置禁用的写等级既不得挂载也不得执行，且挂载判定与派发判定必须读同一份配置。
K8 Schema 自洽：required ⊆ properties、每个属性有类型、枚举非空、工具名合法、描述非空。
K9 冷启动预算：工具定义 payload 的独立悲观 token 上界 <= 预算。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness as H  # noqa: E402

RISK_ORDER = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}


class SurfaceContractBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = H.registry_map()
        cls.specs = H.mounted_specs(perm_ctx=H.admin_ctx(), omni_cfg=H.permissive_omni_cfg())
        cls.by_name = {s.name: s for s in cls.specs}
        cls.dispatch = {}
        for sp in cls.specs:
            cls.dispatch[sp.name] = H.discover_dispatch(sp, perm_ctx=H.admin_ctx())

    def targets_of(self, name):
        """门面工具实际能触达的底层工具集合（行为探测所得）。"""
        out = set()
        for _sel, info in self.dispatch[name].items():
            if info["target"]:
                out.add(info["target"])
        return out

    def pairs(self):
        """(门面, 选择器取值, 底层目标) 三元组。"""
        for fname, per_sel in self.dispatch.items():
            for sel, info in per_sel.items():
                if info["target"]:
                    yield fname, sel, info["target"]


class TestK1CapabilityCompleteness(SurfaceContractBase):
    def test_every_registry_capability_is_reachable(self):
        reachable = set()
        for name in self.by_name:
            reachable |= self.targets_of(name)
        missing = sorted(
            n for n, sp in self.reg.items()
            if not sp.internal and n not in reachable and n not in H.EXEMPT_TOOLS
        )
        self.assertEqual(
            missing, [],
            "K1 能力完备性被破坏：以下注册表能力无法通过模型可见的工具面触达"
            "（要么补齐门面，要么删除重复实现并登记到 EXEMPT_TOOLS）：\n  " + "\n  ".join(
                "%-26s risk=%s domain=%s :: %s" % (n, self.reg[n].risk, self.reg[n].domain,
                                                   self.reg[n].desc[:50])
                for n in missing
            ),
        )

    def test_exemptions_are_justified(self):
        for name, reason in H.EXEMPT_TOOLS.items():
            self.assertTrue(str(reason).strip(), f"EXEMPT_TOOLS[{name}] 缺少理由")
            self.assertIn(name, self.reg, f"EXEMPT_TOOLS 里的 {name} 已不存在，请清理")
        for key, reason in H.EXEMPT_PARAMS.items():
            self.assertTrue(str(reason).strip(), f"EXEMPT_PARAMS[{key}] 缺少理由")


class TestK2MetadataNeverWeaker(SurfaceContractBase):
    def test_facade_metadata_not_weaker_than_targets(self):
        problems = []
        for fname, sp in self.by_name.items():
            targets = sorted(self.targets_of(fname))
            if not targets:
                continue  # 原生工具（无底层目标）由「只读纯净性」测试覆盖
            tspecs = [self.reg[t] for t in targets]
            max_risk = max(tspecs, key=lambda s: RISK_ORDER.get(s.risk, 9)).risk
            any_write = any(not s.read_only for s in tspecs)
            any_mutates = any(s.mutates for s in tspecs)
            any_terminal = any(s.terminal_on_draft for s in tspecs)
            needs_admin = any(s.permission == "admin" for s in tspecs)

            if RISK_ORDER.get(sp.risk, -1) < RISK_ORDER[max_risk]:
                problems.append(f"{fname}: 声明 risk={sp.risk} 弱于底层最大 risk={max_risk}"
                                f"（目标 {targets}）")
            if sp.read_only and any_write:
                problems.append(f"{fname}: 声明 read_only=True，但底层含写工具 {targets}")
            if not sp.mutates and any_mutates:
                problems.append(f"{fname}: 声明 mutates=False，但底层含 mutates 工具 {targets}")
            if not sp.terminal_on_draft and any_terminal:
                problems.append(f"{fname}: 未声明 terminal_on_draft，但底层含 terminal_on_draft 工具"
                                f" {targets}（草稿成功后循环可能继续重复起草）")
        self.assertEqual(problems, [], "K2 元数据弱化：\n  " + "\n  ".join(problems))


class TestK3NoParameterCapabilityLost(SurfaceContractBase):
    def test_every_target_param_is_expressible(self):
        problems = []
        for fname, sel, target in self.pairs():
            fsp, tsp = self.by_name[fname], self.reg[target]
            fprops = H.props_of(fsp)
            sel_name, _ = H.selector_of(fsp)
            if fname != target:
                fprops.pop(sel_name, None)
            tprops = H.props_of(tsp)
            exempt = set(H.EXEMPT_PARAMS.get((fname, target), ()))
            lost = sorted(k for k in tprops if k not in fprops and k not in exempt)
            if lost:
                problems.append(
                    f"{fname}[{sel}] -> {target}: 底层参数 {lost} 无法表达"
                    f"（required={H.required_of(tsp)}）"
                )
        self.assertEqual(problems, [], "K3 参数能力静默丢失：\n  " + "\n  ".join(problems))

    def test_required_target_params_are_exposed(self):
        problems = []
        for fname, sel, target in self.pairs():
            fsp, tsp = self.by_name[fname], self.reg[target]
            fprops = H.props_of(fsp)
            missing = [k for k in H.required_of(tsp) if k not in fprops]
            if missing:
                problems.append(f"{fname}[{sel}] -> {target}: 必填参数 {missing} 未暴露")
        self.assertEqual(problems, [], "K3 必填参数不可满足：\n  " + "\n  ".join(problems))


class TestK4TypeFidelity(SurfaceContractBase):
    def test_shared_param_types_match(self):
        problems = []
        for fname, sel, target in self.pairs():
            fsp, tsp = self.by_name[fname], self.reg[target]
            fprops, tprops = H.props_of(fsp), H.props_of(tsp)
            for k in sorted(set(fprops) & set(tprops)):
                ft, tt = H.jtype(fprops[k]), H.jtype(tprops[k])
                if ft is None or tt is None:
                    continue
                if isinstance(ft, tuple) or isinstance(tt, tuple):
                    if set(ft if isinstance(ft, tuple) else (ft,)) != set(
                            tt if isinstance(tt, tuple) else (tt,)):
                        problems.append(f"{fname}[{sel}].{k}: 门面类型 {ft} != 底层 {tt}（{target}）")
                    continue
                if ft != tt:
                    problems.append(f"{fname}[{sel}].{k}: 门面类型 {ft} != 底层 {tt}（{target}）")
        self.assertEqual(problems, [], "K4 类型失真：\n  " + "\n  ".join(problems))

    def test_enums_are_supersets(self):
        problems = []
        for fname, sel, target in self.pairs():
            fsp, tsp = self.by_name[fname], self.reg[target]
            fprops, tprops = H.props_of(fsp), H.props_of(tsp)
            for k in sorted(set(fprops) & set(tprops)):
                fe = (fprops[k] or {}).get("enum") if isinstance(fprops[k], dict) else None
                te = (tprops[k] or {}).get("enum") if isinstance(tprops[k], dict) else None
                if te and fe and not set(te) <= set(fe):
                    problems.append(f"{fname}[{sel}].{k}: 门面枚举 {fe} 未覆盖底层 {te}")
                if te and not fe:
                    problems.append(f"{fname}[{sel}].{k}: 底层有枚举 {te}，门面无枚举（模型可发非法值）")
        self.assertEqual(problems, [], "K4 枚举失真：\n  " + "\n  ".join(problems))


class TestK5SelectorClosedAndTotal(SurfaceContractBase):
    def _is_native(self, name):
        """没有任何选择器取值会派发到底层工具 = 原生工具（由纯净性/隔离测试覆盖）。"""
        return not self.targets_of(name)

    def test_every_enum_value_dispatches_exactly_one_target(self):
        problems = []
        for fname, per_sel in self.dispatch.items():
            if self._is_native(fname):
                continue
            sel_name, enum = H.selector_of(self.by_name[fname])
            if not sel_name:
                continue
            for val in enum:
                info = per_sel.get(val) or {}
                calls = info.get("calls") or []
                target = info.get("target")
                if len(calls) > 1:
                    problems.append(f"{fname}[{sel_name}={val!r}] 派发 {len(calls)} 个底层调用"
                                    f"（应为恰好 1 个）")
                elif not target:
                    problems.append(f"{fname}[{sel_name}={val!r}] 未路由到任何底层目标"
                                    f"（返回 {H.fmt(info.get('result'), 160)}）")
        self.assertEqual(problems, [], "K5 派发不唯一：\n  " + "\n  ".join(problems))

    def test_unknown_selector_string_fails_closed(self):
        """枚举外的字符串取值必须被拒绝，绝不能静默落到默认分支。"""
        problems = []
        with H.spy_registry() as calls, H.patched_omni_cfg():
            for sp in self.specs:
                sel_name, enum = H.selector_of(sp)
                if not sel_name:
                    continue
                for bogus in ("__bogus__", "Create", "UPDATE", "delete_all", "all", "list"):
                    if bogus in enum:
                        continue
                    args = H.build_args(sp, selector_value=bogus)
                    calls.clear()
                    try:
                        res = sp.handler(dict(args), H.make_ctx(perm_ctx=H.admin_ctx()))
                    except Exception as e:  # noqa: BLE001
                        res = {"__raised__": "%s: %s" % (type(e).__name__, e)}
                    dispatched = bool(calls)
                    res0 = res[0] if isinstance(res, tuple) and res else res
                    rejected = (isinstance(res0, dict) and res0.get("ok") is False) or \
                        "__raised__" in (res0 or {})
                    if dispatched or not rejected:
                        problems.append(
                            f"{sp.name}[{sel_name}={bogus!r}] 未 fail-closed："
                            f"派发={dispatched} 返回={H.fmt(res, 200)}"
                        )
        self.assertEqual(problems, [], "K5 未知选择器未 fail-closed：\n  " + "\n  ".join(problems))

    def test_missing_selector_on_write_tool_fails_closed(self):
        """写工具的选择器缺失/假值必须拒绝——绝不能静默默认成某一种写操作。"""
        problems = []
        with H.spy_registry() as calls, H.patched_omni_cfg():
            for sp in self.specs:
                sel_name, _enum = H.selector_of(sp)
                if not sel_name or RISK_ORDER.get(sp.risk, 0) == 0:
                    continue
                for bogus in (None, "", 0, False):
                    args = H.build_args(sp, selector_value=bogus)
                    calls.clear()
                    try:
                        res = sp.handler(dict(args), H.make_ctx(perm_ctx=H.admin_ctx()))
                    except Exception as e:  # noqa: BLE001
                        res = {"__raised__": "%s: %s" % (type(e).__name__, e)}
                    if calls:
                        problems.append(
                            f"{sp.name}[{sel_name}={bogus!r}] 静默派发到 "
                            f"{[c['tool'] for c in calls]}（写语义被默认分支决定）"
                        )
        self.assertEqual(problems, [], "K5 写工具选择器缺失未 fail-closed：\n  " + "\n  ".join(problems))


class TestK6MountDeterminism(SurfaceContractBase):
    def test_mount_is_text_independent_sorted_and_byte_stable(self):
        cfg = H.permissive_omni_cfg()
        ctx = H.admin_ctx()
        texts = ["查一下可乐库存", "帮我起草一张采购入库单", "", "今天天气怎么样，顺便查库存",
                 "把单据 XSCK001 作废", "x" * 500]
        payloads = []
        for t in texts:
            specs = H.mounted_specs(t, perm_ctx=ctx, omni_cfg=cfg)
            names = [s.name for s in specs]
            self.assertEqual(names, sorted(names), "K6 挂载未按工具名排序（破坏 Prefix Cache）")
            payloads.append(H.payload_text(H.openai_tools_payload(specs)))
        self.assertEqual(len(set(payloads)), 1,
                         "K6 挂载结果随用户文本变化（v8 声称零正则/零懒加载）："
                         f"\n  不同 payload 数={len(set(payloads))}")

    def test_mount_is_stable_across_repeated_calls(self):
        cfg = H.permissive_omni_cfg()
        ctx = H.admin_ctx()
        a = H.payload_text(H.openai_tools_payload(H.mounted_specs("q", perm_ctx=ctx, omni_cfg=cfg)))
        b = H.payload_text(H.openai_tools_payload(H.mounted_specs("q", perm_ctx=ctx, omni_cfg=cfg)))
        self.assertEqual(a, b, "K6 同一输入两次挂载字节不一致（存在隐藏状态）")


class TestK7ConfigGatingConsistency(unittest.TestCase):
    def test_disabled_write_levels_are_neither_mounted_nor_executable(self):
        # write_levels=[] 且 allow_l3_admin=False 才等于「禁用全部写等级」
        cfg = dict(H.permissive_omni_cfg(), write_levels=[], allow_l3_admin=False)
        ctx = H.admin_ctx()
        specs = H.mounted_specs("随便", perm_ctx=ctx, omni_cfg=cfg)
        mounted_writes = [s.name for s in specs if RISK_ORDER.get(s.risk, 0) > 0]
        self.assertEqual(
            mounted_writes, [],
            "K7 配置已禁用全部写等级，但以下写工具仍被挂载到模型可见面：%s" % mounted_writes,
        )

    def test_mount_and_dispatch_read_the_same_config(self):
        """挂载用调用方传入的 cfg，派发却读全局 omni_config()——两者不一致即为门禁绕过。"""
        # write_levels=[] 且 allow_l3_admin=False 才等于「禁用全部写等级」
        cfg = dict(H.permissive_omni_cfg(), write_levels=[], allow_l3_admin=False)
        ctx = H.admin_ctx()
        specs = H.mounted_specs("随便", perm_ctx=ctx, omni_cfg=cfg)
        write_facades = [s for s in specs if RISK_ORDER.get(s.risk, 0) > 0]
        problems = []
        for sp in write_facades:
            sel_name, enum = H.selector_of(sp)
            for val in (enum or [None]):
                args = H.build_args(sp, selector_value=val)
                with H.spy_registry() as calls, H.patched_omni_cfg(cfg):
                    res = sp.handler(dict(args), H.make_ctx(perm_ctx=ctx))
                if calls:
                    problems.append(f"{sp.name}[{val}] 在 write_levels=[] 下仍派发到 "
                                    f"{[c['tool'] for c in calls]}，返回={H.fmt(res, 160)}")
        self.assertEqual(problems, [], "K7 派发期配置门禁被绕过：\n  " + "\n  ".join(problems))


class TestK8SchemaValidity(SurfaceContractBase):
    def test_exposed_schemas_are_self_consistent(self):
        problems = []
        for sp in self.specs:
            schema = sp.compact_args_schema()
            props = schema.get("properties") or {}
            req = schema.get("required") or []
            if schema.get("type") != "object":
                problems.append(f"{sp.name}: parameters.type != object")
            for r in req:
                if r not in props:
                    problems.append(f"{sp.name}: required 含未声明属性 {r}")
            for k, p in props.items():
                if not isinstance(p, dict) or not p.get("type"):
                    problems.append(f"{sp.name}.{k}: 缺少 type")
                if isinstance(p, dict) and p.get("enum") == []:
                    problems.append(f"{sp.name}.{k}: 空枚举")
            if not (sp.desc or "").strip():
                problems.append(f"{sp.name}: 描述为空")
            if not sp.name.replace("_", "").isalnum() or not sp.name[0].isalpha():
                problems.append(f"{sp.name}: 工具名非法")
        self.assertEqual(problems, [], "K8 Schema 不自洽：\n  " + "\n  ".join(problems))

    def test_no_duplicate_tool_names(self):
        names = [s.name for s in self.specs]
        self.assertEqual(len(names), len(set(names)), "K8 工具面出现重名")

    def test_descriptions_do_not_leak_internal_identifiers(self):
        """描述面向业务用户/模型，不得出现数据库字段名或内部模块名。"""
        banned = ("jsh_", "depot_head", "organ_id", "material_id", "tenant_id", "current_number",
                  "delete_flag", "core.tools", "app/core")
        problems = []
        for sp in self.specs:
            low = (sp.desc or "").lower()
            for b in banned:
                if b in low:
                    problems.append(f"{sp.name}: 描述泄漏内部标识 {b!r}")
        self.assertEqual(problems, [], "K8 描述泄漏：\n  " + "\n  ".join(problems))


class TestK9ColdStartBudget(SurfaceContractBase):
    def test_tool_payload_within_independent_token_budget(self):
        payload = H.openai_tools_payload(self.specs)
        raw_bytes = H.utf8_len(payload)
        real = H.real_tokens(payload)
        upper = H.upper_bound_tokens(payload)
        msg = (f"工具定义 payload：{len(self.specs)} 个工具，{raw_bytes} bytes，"
               f"真实分词={real} tok，保守上界={upper} tok，预算={H.TOOL_PAYLOAD_TOKEN_BUDGET}")
        if real is not None:
            self.assertLessEqual(real, H.TOOL_PAYLOAD_TOKEN_BUDGET, "K9 冷启动工具预算超标：" + msg)
        else:
            # 无真实分词器时不做「通过」也不做「失败」的结论，只保留防回归护栏。
            # 上界系数 0.35 比实测口径（≈0.25 tok/byte）高约 40%，护栏乘数取 1.45 才与
            # 「预算按真实 token 校准」自洽——1.25 会让无分词器的环境（CI/新机器）误报超标。
            self.assertLessEqual(
                upper, int(H.TOOL_PAYLOAD_TOKEN_BUDGET * 1.45),
                "K9 工具 payload 体积回归（未装真实分词器，仅保守上界护栏）：" + msg,
            )

    def test_tool_payload_byte_regression_guard(self):
        raw_bytes = H.utf8_len(H.openai_tools_payload(self.specs))
        self.assertLessEqual(raw_bytes, 16500,
                             f"K9 工具 payload 字节数回归：{raw_bytes} bytes（18 门面 + 5 原子工具基线）")


class TestK10NoUnusableToolsMounted(unittest.TestCase):
    """K10 效率不变量：对当前用户「永远不可执行」的工具不得挂载（白烧 token 且诱导模型撞墙）。"""

    def test_mounted_tools_are_executable_for_the_user(self):
        problems = []
        for label, ctx, cfg in H.perm_matrix():
            specs = H.mounted_specs("随便问一句", perm_ctx=ctx, omni_cfg=cfg)
            for sp in specs:
                info = H.discover_dispatch(sp, perm_ctx=ctx, omni_cfg=cfg)
                dispatched = [v for v, i in info.items() if i["target"]]
                if info and not dispatched:
                    native = all(i["target"] is None for i in info.values())
                    if native:
                        continue  # 原生工具（memory/session_search）无底层门禁
                    problems.append(f"[{label}] {sp.name} 挂载了，但所有选择器都被拒绝："
                                    f"{ {k: H.fmt(v['result'], 120) for k, v in info.items()} }")
        self.assertEqual(problems, [], "K10 挂载了不可执行的工具：\n  " + "\n  ".join(problems))


if __name__ == "__main__":
    unittest.main(verbosity=2)
