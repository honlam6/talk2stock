#!/usr/bin/env python3
"""Omni v6 Typed DAG RunBlackboard（WP-4 / M3，spec/multi-agent-runtime.md §3.3）。

为什么需要类型化黑板：
- v5 子 Agent 之间只传 `step.note` 或 `json[:300]`，既会丢 `note`（agent.py 曾
  未写该字段），又会把 JSON 拦腰截断，导致下游拿到破损结构或丢关键单号/金额；
- v6 用线程安全的 `RunBlackboard` 汇总 `StepArtifact`，按依赖边只向下游注入
  已核实事实；序列化始终输出**结构完整、可解析的 JSON**，超预算时按
  `resolved_entities > notes > 数值摘要` 优先级整项取舍，绝不切 JSON 中间。

同时支持接收 Mode A `escalate_routing` 前已查证的观察，重路由后仍可复用。
"""
import json
import threading

from ..contracts import StepArtifact

__all__ = ["StepArtifact", "RunBlackboard", "artifact_from_agent_result", "extract_resolved_entities"]


def _to_artifact(obj):
    if isinstance(obj, StepArtifact):
        return obj
    if isinstance(obj, dict):
        return StepArtifact.from_dict(obj)
    raise TypeError("StepArtifact 必须是 StepArtifact 或 dict")


def _merge_unique(dst, src):
    for item in src or []:
        if item not in dst:
            dst.append(item)


def _json_compact(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


class RunBlackboard(object):
    """线程安全的跨步黑板（依赖切片 + 全局接地池 + 逃生事实迁移）。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._artifacts = {}      # step -> StepArtifact
        self._escalations = []    # list[StepArtifact]

    # ---- 写入 ---------------------------------------------------------
    def put(self, artifact):
        art = _to_artifact(artifact)
        with self._lock:
            old = self._artifacts.get(int(art.step))
            if old is None:
                self._artifacts[int(art.step)] = art
            else:
                old.domain = art.domain or old.domain
                old.mode = art.mode or old.mode
                old.ok = bool(old.ok or art.ok)
                if art.answer:
                    old.answer = art.answer
                _merge_unique(old.notes, art.notes)
                _merge_unique(old.structured_facts, art.structured_facts)
                merged_entities = dict(old.resolved_entities or {})
                for k, v in (art.resolved_entities or {}).items():
                    if k not in merged_entities:
                        merged_entities[k] = v
                    elif merged_entities[k] != v:
                        cur = merged_entities[k]
                        if not isinstance(cur, list):
                            cur = [cur]
                        if v not in cur:
                            cur.append(v)
                        merged_entities[k] = cur
                old.resolved_entities = merged_entities
                _merge_unique(old.drafts, art.drafts)
                _merge_unique(old.actions, art.actions)
                _merge_unique(old.clarifications, art.clarifications)
                _merge_unique(old.grounding_observations, art.grounding_observations)
        return art

    add_artifact = put
    record_artifact = put
    commit = put

    def add_escalation_artifact(self, artifact, escalated_from="", reason=""):
        """接收 Mode A `escalate_routing` 前已查证的事实，供重路由后继续引用。"""
        art = _to_artifact(artifact)
        marked = []
        for f in art.structured_facts or []:
            if isinstance(f, dict):
                nf = dict(f)
                nf["escalated"] = True
                if escalated_from:
                    nf["escalated_from"] = str(escalated_from)
                if reason and not nf.get("note"):
                    nf["note"] = str(reason)
                marked.append(nf)
        art.structured_facts = marked
        with self._lock:
            self._escalations.append(art)
        return art

    def record_fact(self, step, fact):
        with self._lock:
            art = self._ensure(step)
            if isinstance(fact, dict) and fact not in art.structured_facts:
                art.structured_facts.append(fact)

    def record_entity(self, step, key, value):
        with self._lock:
            art = self._ensure(step)
            art.resolved_entities[str(key)] = value

    def record_note(self, step, note):
        if not note:
            return
        with self._lock:
            art = self._ensure(step)
            if str(note) not in art.notes:
                art.notes.append(str(note))

    def record_action(self, step, action):
        with self._lock:
            art = self._ensure(step)
            if action not in art.actions:
                art.actions.append(action)

    def record_clarification(self, step, clarification):
        with self._lock:
            art = self._ensure(step)
            if clarification not in art.clarifications:
                art.clarifications.append(clarification)

    def record_grounding(self, step, observation):
        with self._lock:
            art = self._ensure(step)
            art.grounding_observations.append(observation)

    def _ensure(self, step):
        n = int(step)
        art = self._artifacts.get(n)
        if art is None:
            art = StepArtifact(step=n, ok=True)
            self._artifacts[n] = art
        return art

    # ---- 读取 ---------------------------------------------------------
    def get(self, step):
        with self._lock:
            return self._artifacts.get(int(step))

    get_artifact = get

    def artifacts(self):
        with self._lock:
            return [self._artifacts[k] for k in sorted(self._artifacts)]

    def escalation_artifacts(self):
        with self._lock:
            return list(self._escalations)

    @property
    def structured_facts(self):
        with self._lock:
            out = []
            for a in self._all_artifacts_locked():
                out.extend(a.structured_facts or [])
            return out

    @property
    def resolved_entities(self):
        with self._lock:
            out = {}
            for a in self._all_artifacts_locked():
                for k, v in (a.resolved_entities or {}).items():
                    if k not in out:
                        out[k] = v
                    elif out[k] != v:
                        cur = out[k] if isinstance(out[k], list) else [out[k]]
                        if v not in cur:
                            cur.append(v)
                        out[k] = cur
            return out

    @property
    def notes(self):
        with self._lock:
            out = []
            for a in self._all_artifacts_locked():
                for n in a.notes or []:
                    if n not in out:
                        out.append(n)
            return out

    @property
    def actions(self):
        with self._lock:
            out = []
            for a in self._all_artifacts_locked():
                out.extend(a.actions or [])
            return out

    @property
    def clarifications(self):
        with self._lock:
            out = []
            for a in self._all_artifacts_locked():
                out.extend(a.clarifications or [])
            return out

    @property
    def grounding_observations(self):
        with self._lock:
            out = []
            for a in self._all_artifacts_locked():
                out.extend(a.grounding_observations or [])
            return out

    def _all_artifacts_locked(self):
        return [self._artifacts[k] for k in sorted(self._artifacts)] + list(self._escalations)

    def _select(self, depends_on, include_escalations=False):
        with self._lock:
            if depends_on is None:
                selected = []
            else:
                if isinstance(depends_on, (int, str)):
                    deps = [depends_on]
                else:
                    deps = list(depends_on or [])
                selected = []
                for s in deps:
                    try:
                        n = int(s)
                    except (TypeError, ValueError):
                        continue
                    if n in self._artifacts:
                        selected.append(self._artifacts[n])
            if include_escalations:
                selected = selected + list(self._escalations)
            return selected

    def grounding_pool(self, depends_on=None, include_escalations=False):
        """下游接地池：按依赖边合并（depends_on=[] 不混入平行分支事实）。

        显式传 `depends_on=None` 时返回全局所有黑板观察（用于最终整体接地复核）。
        """
        if depends_on is None:
            with self._lock:
                arts = self._all_artifacts_locked()
        else:
            arts = self._select(depends_on, include_escalations=include_escalations)
        out = []
        for a in arts:
            out.extend(a.grounding_observations or [])
        return out

    def slice_for_step(self, depends_on, max_chars=2400, include_escalations=False):
        """返回依赖步骤的完整 JSON 事实切片（严禁 `[:300]` 拦腰截断）。

        结构：`{"steps":[{"step":..,"domain":..,"resolved_entities":{..},"notes":[..],"facts":[..]}]}`
        超预算时按 `resolved_entities > notes > 数值摘要` 优先级整项取舍，始终输出合法 JSON。
        """
        arts = self._select(depends_on, include_escalations=include_escalations)
        if not arts:
            return ""
        limit = max(16, int(max_chars or 2400))
        records = [{
            "step": int(a.step),
            "domain": str(a.domain or ""),
            "resolved_entities": {},
            "notes": [],
            "facts": [],
            "answer": "",
        } for a in arts]

        def render():
            return _json_compact({"steps": records})

        # 1) 先尝试完整输出（绝大多数场景一次命中）
        full = [{
            "step": int(a.step),
            "domain": str(a.domain or ""),
            "resolved_entities": dict(a.resolved_entities or {}),
            "notes": list(a.notes or []),
            "facts": list(a.structured_facts or []),
            "answer": str(a.answer or ""),
        } for a in arts]
        full_text = _json_compact({"steps": full})
        if len(full_text) <= limit:
            return full_text

        # 2) 超预算：按优先级逐项加入，保证每项结构完整
        def fits():
            return len(render()) <= limit

        # 2a) resolved_entities（最高优先级）
        for rec, art in zip(records, arts):
            for k, v in (art.resolved_entities or {}).items():
                rec["resolved_entities"][k] = v
                if not fits():
                    rec["resolved_entities"].pop(k, None)

        # 2b) notes（确定性模板句）
        for rec, art in zip(records, arts):
            for n in art.notes or []:
                rec["notes"].append(n)
                if not fits():
                    rec["notes"].pop()

        # 2c) structured_facts（完整 key_fields；若单条过大先去掉 note 再试，绝不切 JSON）
        for rec, art in zip(records, arts):
            for f in art.structured_facts or []:
                rec["facts"].append(f)
                if fits():
                    continue
                rec["facts"].pop()
                if isinstance(f, dict) and f.get("note"):
                    slim = {k: v for k, v in f.items() if k != "note"}
                    rec["facts"].append(slim)
                    if fits():
                        continue
                    rec["facts"].pop()

        # 2d) answer（最低优先级）
        for rec, art in zip(records, arts):
            if art.answer:
                rec["answer"] = str(art.answer)
                if not fits():
                    rec["answer"] = ""
        return render() if fits() else _json_compact({"steps": []})


# --------------------------------------------------------------------------
# 从子 Agent 结果构造 StepArtifact
# --------------------------------------------------------------------------
_ENTITY_KEYS = (
    "party", "supplier", "customer", "organ_id", "depot", "depot_id",
    "material", "material_id", "bill_number", "billNumber", "number",
    "bill_no", "id", "account", "account_id", "amount", "total", "debt",
    "stock", "qty", "price",
)


def _walk_entities(obj, found):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in _ENTITY_KEYS and v not in (None, ""):
                found.setdefault(k, v)
            if isinstance(v, (dict, list)):
                _walk_entities(v, found)
    elif isinstance(obj, list):
        for x in obj:
            if isinstance(x, (dict, list)):
                _walk_entities(x, found)


def extract_resolved_entities(observations):
    """从完整观察中提取已解析实体/数值（保留原值，不做截断）。"""
    found = {}
    for obs in observations or []:
        _walk_entities(obs, found)
    # 分组常用实体，方便下游稳定读取
    bills = []
    for k in ("bill_number", "billNumber", "number", "bill_no"):
        v = found.get(k)
        if v not in (None, "") and v not in bills:
            bills.append(v)
    materials = []
    for k in ("material", "material_id"):
        v = found.get(k)
        if v not in (None, "") and v not in materials:
            materials.append(v)
    depots = []
    for k in ("depot", "depot_id"):
        v = found.get(k)
        if v not in (None, "") and v not in depots:
            depots.append(v)
    if bills:
        found["bills"] = bills
    if materials:
        found["materials"] = materials
    if depots:
        found["depots"] = depots
    return found


def _obs_for_step(step_rec, sub_obs, fallback_idx):
    obs_idx = step_rec.get("obs_index")
    if isinstance(obs_idx, int) and 0 <= obs_idx < len(sub_obs):
        return sub_obs[obs_idx]
    if isinstance(step_rec.get("observation"), (dict, list)):
        return step_rec.get("observation")
    if fallback_idx < len(sub_obs):
        return sub_obs[fallback_idx]
    return None


def _full_key_fields(obs):
    """完整保留观察 JSON（对象原样、列表包 items、标量包 value），绝不截断。"""
    if isinstance(obs, dict):
        return dict(obs)
    if isinstance(obs, list):
        return {"items": list(obs)}
    if obs is None:
        return {}
    return {"value": obs}


def artifact_from_agent_result(step, domain, mode, out, actions=None, drafts=None,
                               clarifications=None, escalated=False, escalated_from=""):
    """把 `agent.run_agent` 返回（含 WP-3 note/obs_index）转成类型化 StepArtifact。"""
    out = out if isinstance(out, dict) else {}
    sub_steps = out.get("steps") or []
    sub_obs = out.get("observations") or []
    notes, facts = [], []
    obs_cursor = 0
    for st in sub_steps:
        if not isinstance(st, dict):
            continue
        tool = st.get("tool")
        note = str(st.get("note") or "").strip()
        if note and note not in notes:
            notes.append(note)
        if not tool or tool == "escalate_routing":
            continue
        obs = _obs_for_step(st, sub_obs, obs_cursor)
        if obs is not None:
            obs_cursor = min(obs_cursor + 1, len(sub_obs))
        fact = {
            "tool": str(tool),
            "key_fields": _full_key_fields(obs),
            "note": note,
        }
        if escalated:
            fact["escalated"] = True
            if escalated_from:
                fact["escalated_from"] = str(escalated_from)
        facts.append(fact)

    # 接地池包含成功观察 + 已执行工具错误观察（与 agent._grounding_pool 同口径）
    g_pool = list(sub_obs)
    for st in sub_steps:
        if st.get("tool") and not st.get("ok") and isinstance(st.get("observation"), dict):
            g_pool.append(st["observation"])

    clars = list(clarifications or [])
    for c in out.get("clarifications") or []:
        if isinstance(c, dict) and c not in clars:
            clars.append(c)
    for st in sub_steps:
        c = st.get("clarification")
        if isinstance(c, dict) and c not in clars:
            clars.append(c)

    art = StepArtifact(
        step=int(step),
        domain=str(domain or ""),
        mode=str(mode or "read"),
        ok=bool(out.get("ok")),
        answer=str(out.get("answer") or ""),
        notes=notes,
        structured_facts=facts,
        resolved_entities=extract_resolved_entities(g_pool),
        drafts=list(drafts or []),
        actions=list(actions or []),
        clarifications=clars,
        grounding_observations=g_pool,
    )
    return art
