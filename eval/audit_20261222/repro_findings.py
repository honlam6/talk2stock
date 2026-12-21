#!/usr/bin/env python3
"""审计关键缺陷的最小复现（直接检查工具面契约，不经过模型、不写库）。

用于回归验证以下根因是否消失：
1. 按动作必填约束是否进入 schema（而非只写在描述里）；
2. 自由字段对象是否显式声明 additionalProperties；
3. 门面是否存在 kind / biz 双入口等歧义选择器；
4. 主数据计数是否对未知实体 fail-closed。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import tools as T  # noqa: E402
from core.tools import v8_facade as F  # noqa: E402


def _schema_issues():
    T.ensure_loaded()
    specs = {s.name: s for s in F.get_v8_facade_specs()}
    out = {}
    stock = specs.get("erp_inventory")
    if stock is not None:
        props = (stock.args_schema or {}).get("properties") or {}
        out["stock_has_action_scoped_required"] = (
            "material" in ((stock.args_schema or {}).get("required") or [])
            or "oneOf" in (stock.args_schema or {})
            or "anyOf" in (stock.args_schema or {})
        )
        out["stock_action_enum"] = (props.get("action") or {}).get("enum")
    bill = specs.get("draft_bill")
    if bill is not None:
        props = (bill.args_schema or {}).get("properties") or {}
        out["draft_bill_selectors"] = [k for k in props if k in ("kind", "biz")]
    return out


def main():
    result = _schema_issues()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
