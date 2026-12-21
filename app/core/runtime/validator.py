#!/usr/bin/env python3
"""运行时工具参数 JSON Schema 强校验器（纯标准库，调用 handler 前执行）。"""
import copy
import math
import re

_INT_STR_RE = re.compile(r"^[+-]?\d+$")
_NUM_STR_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)$")


def _validate_value(val, sch, path, errs, coerce=True, strict=False):
    if not isinstance(sch, dict):
        return val
    typ = sch.get("type")
    expected_types = list(typ) if isinstance(typ, list) else ([typ] if typ else [])

    if val is None:
        if "null" in expected_types or not expected_types:
            return None
        errs.append(f"{path} 不能为空 (expected {typ})")
        return val

    if expected_types:
        matched = False
        for t in expected_types:
            if t == "null" and val is None:
                matched = True
                break
            if t == "boolean":
                if isinstance(val, bool):
                    matched = True
                    break
            elif t == "integer":
                if isinstance(val, bool):
                    continue
                if isinstance(val, int):
                    matched = True
                    break
                if isinstance(val, float) and math.isfinite(val) and val.is_integer():
                    val = int(val)
                    matched = True
                    break
                if coerce and isinstance(val, str) and _INT_STR_RE.match(val.strip()):
                    val = int(val.strip())
                    matched = True
                    break
            elif t == "number":
                if isinstance(val, bool):
                    continue
                if isinstance(val, (int, float)) and math.isfinite(val):
                    matched = True
                    break
                if coerce and isinstance(val, str) and _NUM_STR_RE.match(val.strip()):
                    fv = float(val.strip())
                    if math.isfinite(fv):
                        val = fv
                        matched = True
                        break
            elif t == "string":
                if isinstance(val, str):
                    matched = True
                    break
                if coerce and isinstance(val, (int, float)) and not isinstance(val, bool):
                    # 模型常把 "0"/"1" 这类枚举发成数字：按字符串语义收敛，避免无谓的校验失败
                    val = str(int(val)) if float(val).is_integer() else str(val)
                    matched = True
                    break
            elif t == "array":
                if isinstance(val, list):
                    matched = True
                    break
            elif t == "object":
                if isinstance(val, dict):
                    matched = True
                    break
        if not matched:
            errs.append(f"{path} 类型不匹配: 期望 {typ}，实际 {type(val).__name__}")
            return val

    enum_vals = sch.get("enum")
    if isinstance(enum_vals, list) and enum_vals and val not in enum_vals:
        errs.append(f"{path} 取值不在允许枚举 {enum_vals} 中: {val!r}")

    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if "minimum" in sch and val < sch["minimum"]:
            errs.append(f"{path} 不能小于 {sch['minimum']} (当前 {val})")
        if "exclusiveMinimum" in sch and val <= sch["exclusiveMinimum"]:
            errs.append(f"{path} 必须大于 {sch['exclusiveMinimum']} (当前 {val})")
        if "maximum" in sch and val > sch["maximum"]:
            errs.append(f"{path} 不能大于 {sch['maximum']} (当前 {val})")

    if isinstance(val, str):
        if "minLength" in sch and len(val) < int(sch["minLength"]):
            errs.append(f"{path} 长度不能小于 {sch['minLength']}")
        if "maxLength" in sch and len(val) > int(sch["maxLength"]):
            errs.append(f"{path} 长度不能大于 {sch['maxLength']}")

    if isinstance(val, list):
        if "minItems" in sch and len(val) < int(sch["minItems"]):
            errs.append(f"{path} 元素数量不能少于 {sch['minItems']}")
        if "maxItems" in sch and len(val) > int(sch["maxItems"]):
            errs.append(f"{path} 元素数量不能多于 {sch['maxItems']}")
        item_sch = sch.get("items")
        if isinstance(item_sch, dict):
            cleaned_list = []
            for idx, item in enumerate(val):
                cleaned_list.append(_validate_value(item, item_sch, f"{path}[{idx}]", errs,
                                                    coerce=coerce, strict=strict))
            val = cleaned_list

    if isinstance(val, dict):
        props = sch.get("properties") or {}
        req = sch.get("required") or []
        req_set = set(req)
        cleaned_obj = copy.deepcopy(val)
        has_props = bool(props)
        allow_extra = (
            sch.get("additionalProperties") is True
            or (not has_props and sch.get("additionalProperties") is not False)
        )
        if strict and not allow_extra:
            unknown = sorted(k for k in cleaned_obj if k not in props)
            if unknown:
                errs.append(f"{path} 含未声明参数：{', '.join(unknown)}"
                            f"（允许：{', '.join(sorted(props)) or '无'}）")
        for rk in req:
            if rk not in cleaned_obj or cleaned_obj[rk] is None:
                errs.append(f"{path}.{rk} 为必填参数")
        for pk, psch in props.items():
            if pk in cleaned_obj:
                if pk not in req_set:
                    if cleaned_obj[pk] is None:
                        cleaned_obj.pop(pk, None)
                        continue
                    if (
                        cleaned_obj[pk] == ""
                        and isinstance(psch, dict)
                        and psch.get("type") in ("integer", "number", "array", "object")
                    ):
                        cleaned_obj.pop(pk, None)
                        continue
                cleaned_obj[pk] = _validate_value(cleaned_obj[pk], psch, f"{path}.{pk}", errs,
                                                  coerce=coerce, strict=strict)
        val = cleaned_obj

    return val


def validate_tool_args(schema, args, coerce=True, strict=False):
    """校验并规范化工具入参，返回 `(ok: bool, cleaned_args: dict, errors: list[str])`。

    strict=True 时拒绝 schema 未声明的参数（防止「模型乱发参数 → 底层静默忽略」）。
    """
    if args is None:
        raw = {}
    elif not isinstance(args, dict):
        return False, {}, [f"工具入参必须是 JSON 对象，实际为 {type(args).__name__}"]
    else:
        raw = copy.deepcopy(args)

    if not isinstance(schema, dict) or not schema:
        return True, raw, []

    errs = []
    cleaned = _validate_value(raw, schema, "$", errs, coerce=coerce, strict=strict)
    if not isinstance(cleaned, dict):
        cleaned = raw
    return (len(errs) == 0), cleaned, errs
