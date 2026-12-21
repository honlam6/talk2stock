#!/usr/bin/env python3
"""ERP 全库只读查询（零第三方依赖）——问答 agent 的「全局视野」。

为什么需要它：/ask 早期工具箱只有库存/单据统计/文档检索几个窄工具，
「有多少个供应商」「上个月谁买得最多」「某商品的采购明细」这类问题
模型没有可用工具，只能在无关工具里空转，最终答不上来。

做法：通过 `docker exec -i` 调用 erp-mysql 容器内的 mysql CLI（纯标准库
subprocess，不引入 pymysql，保持项目「零第三方依赖」承诺），把模型生成的
只读 SQL 送进数据库。四道护栏保证「有权限了解」但「绝不写」：

1. SQL 文本校验：只 SELECT/WITH、单语句、无注释、无客户端命令、无系统库。
2. 只读事务：连接即 `START TRANSACTION READ ONLY`，任何 DML/DDL 直接被
   MySQL 拒绝（ERROR 1792），校验被绕过也写不进去。
3. 语句超时：SET SESSION MAX_EXECUTION_TIME=8000 + subprocess timeout。
4. 行数/单元格上限：结果最多 200 行，超长文本截断，避免撑爆 prompt。

表结构（schema）从 information_schema 动态读取并缓存——不硬编码表清单，
换库/加表后自动可见；低基数字段的取值由 db_schema 按需 DISTINCT 采样，
让模型自己从数据里学口径，而不是靠人写死的说明书。
"""
import json
import os
import re
import subprocess
import threading
import time

from . import config as cfgmod

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMPOSE_PATH = os.path.join(REPO_ROOT, "jshERP-latest", "deploy", "docker-compose.yml")

ROW_LIMIT = 200
CELL_MAX = 300
SQL_TIMEOUT = 25
SCHEMA_TTL = 600
MAX_SQL_CHARS = 2000

# 只读白名单之外的动作词（只读事务是兜底，这里是第一道快速拦截）
_DENY = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|call|"
    r"load_file|outfile|dumpfile|into|lock|handler|benchmark|sleep|shutdown|"
    r"kill|flush|reset|optimize|repair|rename|execute|prepare|deallocate|delimiter)\b",
    re.I)
_SYS_DB = re.compile(r"\b(mysql|sys|performance_schema|information_schema)\s*\.", re.I)
_CLIENT_CMD = re.compile(r"(?:^|\s)\\[gGsS!]")

_lock = threading.Lock()
_cache = {"schema": None, "schema_at": 0.0, "tables": None, "index": None, "index_at": 0.0}

# --------------------------------------------------------------------------
# T5：Mode B 懒加载注入用的「表名 + 一句话功能」索引（~400 字，替代 6,714 字全库 DDL）
# --------------------------------------------------------------------------
INDEX_MAX_CHARS = 800
CORE_TABLES = (
    "jsh_depot_head", "jsh_depot_item", "jsh_supplier", "jsh_material",
    "jsh_material_current_stock", "jsh_material_initial_stock", "jsh_material_extend",
    "jsh_depot", "jsh_account", "jsh_account_head", "jsh_account_item",
    "jsh_person", "jsh_in_out_item", "jsh_unit", "jsh_user_business", "jsh_system_config",
)
_TABLE_HINTS = {
    "jsh_depot_head": "出入库/业务单表头",
    "jsh_depot_item": "单据明细行",
    "jsh_supplier": "供应商/客户/会员",
    "jsh_material": "商品主数据",
    "jsh_material_current_stock": "实时库存",
    "jsh_material_initial_stock": "期初库存与安全线",
    "jsh_material_extend": "多单位/条码/价格",
    "jsh_depot": "仓库",
    "jsh_account": "资金账户",
    "jsh_account_head": "财务单表头",
    "jsh_account_item": "财务单明细/核销",
    "jsh_person": "经手人",
    "jsh_in_out_item": "收支项目",
    "jsh_unit": "计量单位",
    "jsh_user_business": "角色/仓库/客户权限",
    "jsh_system_config": "系统配置开关",
    "jsh_function": "菜单与按钮权限",
    "jsh_log": "操作日志",
    "jsh_msg": "站内消息",
    "jsh_sequence": "单号序列",
    "jsh_serial_number": "序列号",
}


class DbError(Exception):
    pass


# --------------------------------------------------------------------------
# 连接配置：config.json 的 db 段 > compose 文件 > 内置默认
# --------------------------------------------------------------------------
def _creds():
    conf = (cfgmod.load() or {}).get("db") or {}
    mode = (os.environ.get("T2S_DB_MODE") or conf.get("mode") or "auto").strip().lower()
    host = (os.environ.get("T2S_DB_HOST") or conf.get("host") or "").strip()
    port = os.environ.get("T2S_DB_PORT") or conf.get("port") or "3306"
    pwd = os.environ.get("T2S_DB_PASS") or conf.get("pass") or conf.get("password")
    dbname = os.environ.get("T2S_DB_NAME") or conf.get("name") or conf.get("database")
    user = os.environ.get("T2S_DB_USER") or conf.get("user")
    container = os.environ.get("T2S_DB_CONTAINER") or conf.get("container")
    ssl_mode = (os.environ.get("T2S_DB_SSL_MODE") or conf.get("ssl_mode") or "").strip()
    try:
        with open(COMPOSE_PATH, encoding="utf-8") as f:
            text = f.read()
        m = re.search(r"MYSQL_ROOT_PASSWORD:\s*[\"']?([^\"'\s]+)", text)
        n = re.search(r"MYSQL_DATABASE:\s*[\"']?([^\"'\s]+)", text)
        if not pwd and m:
            pwd = m.group(1)
        if not dbname and n:
            dbname = n.group(1)
    except OSError:
        pass
    return {
        "mode": mode,
        "host": host,
        "port": str(port or "3306"),
        "ssl_mode": ssl_mode,
        "container": container or "erp-mysql",
        "user": user or "root",
        "password": pwd or "123456",
        "name": dbname or "jsh_erp",
    }


def _mysql_cmd(extra_init=""):
    c = _creds()
    init = "START TRANSACTION READ ONLY; SET SESSION MAX_EXECUTION_TIME=8000"
    if extra_init:
        init += "; " + extra_init
    common_args = [
        "-u" + c["user"], "-D" + c["name"],
        "--default-character-set=utf8mb4", "--batch", "--raw",
        "--connect-timeout=5", "--init-command=" + init,
    ]
    use_tcp = (c["mode"] == "tcp") or (c["mode"] != "docker" and bool(c["host"]))
    if use_tcp:
        tcp_host = c["host"] or "127.0.0.1"
        ssl_args = ["--ssl-mode=" + c["ssl_mode"]] if c["ssl_mode"] else []
        cmd = ["mysql", "-h", tcp_host, "-P", c["port"]] + ssl_args + common_args
    else:
        cmd = [
            "docker", "exec", "-i", "-e", "MYSQL_PWD=" + c["password"], c["container"],
            "mysql",
        ] + common_args
    return cmd, c


def _unescape(s):
    """mysql --batch 会把值里的 tab/换行/反斜杠转义成 \\t \\n \\\\。"""
    return s.replace("\\t", "\t").replace("\\n", "\n").replace("\\\\", "\\")


def _parse_rows(out, limit=ROW_LIMIT):
    lines = out.splitlines()
    if not lines:
        return [], [], False
    cols = [_unescape(x) for x in lines[0].split("\t")]
    rows, truncated = [], False
    for line in lines[1:]:
        if len(rows) >= limit:
            truncated = True
            break
        vals = [_unescape(x) for x in line.split("\t")]
        row = {}
        for i, col in enumerate(cols):
            v = vals[i] if i < len(vals) else None
            if v == "NULL":
                v = None
            if isinstance(v, str):
                if len(v) > CELL_MAX:
                    v = v[:CELL_MAX] + "…"
            row[col] = v
        rows.append(row)
    return cols, rows, truncated


def _run(sql, limit=ROW_LIMIT):
    """执行一条只读 SQL，返回 {columns, rows, row_count, truncated}。"""
    cmd, c = _mysql_cmd()
    env = os.environ.copy()
    env["MYSQL_PWD"] = c["password"]
    try:
        p = subprocess.run(cmd, input=(sql.rstrip(";") + ";\n").encode("utf-8"),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=SQL_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        raise DbError("查询超时（超过 %d 秒），请加条件或 LIMIT 缩小范围" % SQL_TIMEOUT)
    except OSError as e:
        raise DbError("无法连接 ERP 数据库：%s" % e)
    err = p.stderr.decode("utf-8", "replace").strip()
    if p.returncode != 0:
        raise DbError((err or p.stdout.decode("utf-8", "replace"))[:300])
    cols, rows, truncated = _parse_rows(p.stdout.decode("utf-8", "replace"), limit)
    return {"columns": cols, "rows": rows, "row_count": len(rows), "truncated": truncated}


# --------------------------------------------------------------------------
# SQL 校验（模型生成 → 落地执行前的唯一入口）
# --------------------------------------------------------------------------
def validate_sql(sql):
    s = (sql or "").strip()
    if not s:
        raise DbError("SQL 不能为空")
    if len(s) > MAX_SQL_CHARS:
        raise DbError("SQL 过长（最多 %d 字符）" % MAX_SQL_CHARS)
    # 末尾最多一个分号；中间出现分号一律拒绝（多语句）
    s = s.rstrip()
    if s.endswith(";"):
        s = s[:-1].rstrip()
    if ";" in s:
        raise DbError("只允许一条 SELECT 语句（不要写分号）")
    if re.search(r"--|/\*|\*/|(?:^|\s)#", s):
        raise DbError("SQL 里不允许注释")
    if _CLIENT_CMD.search(s):
        raise DbError("不允许 mysql 客户端命令")
    if not re.match(r"^(select|with)\b", s, re.I):
        raise DbError("只允许 SELECT / WITH 查询")
    if _DENY.search(s):
        raise DbError("只允许只读查询（检测到写操作或危险函数）")
    if _SYS_DB.search(s):
        raise DbError("业务表结构已在上下文里，直接写业务表（jsh_*）的 SQL；information_schema 不可查，也不要再用探查语句")
    # 无 LIMIT 且非聚合的大结果集，自动加 LIMIT，避免拖垮 / 撑爆上下文
    if not re.search(r"\blimit\b", s, re.I) and not re.search(
            r"\b(count|sum|avg|min|max|group\s+by)\b", s, re.I):
        s += " LIMIT %d" % ROW_LIMIT
    return s


def _table_candidates(err):
    """从 MySQL 1146（表不存在）错误里提取表名，返回相近的真实表名。

    没有这个提示时，模型会在表名上反复猜（线上诊断实测连挂两次、烧掉 3 步）；
    一次给出候选表名，下一步就能改对。"""
    m = re.search(r"Table '([^']+)' doesn't exist", err or "")
    if not m:
        return []
    raw = m.group(1)
    name = raw.split(".")[-1].strip("` ")
    if not name:
        return []
    import difflib
    return difflib.get_close_matches(name, table_names(), n=3, cutoff=0.35)


def _column_hint(sql, err):
    """从 MySQL 1054（Unknown column）错误里提取关联表并附上真实列名，
    避免模型再花一轮去调 db_schema 探字段或重复写错列名。"""
    if not re.search(r"Unknown column '([^']+)'", err or ""):
        return ""
    tables = list(dict.fromkeys(
        re.findall(r"\b(?:from|join)\s+`?([A-Za-z0-9_]+)`?", sql or "", re.I)
    ))[:3]
    if not tables:
        return ""
    try:
        rows = _schema_rows()
    except Exception:
        return ""
    cols_by_table = {}
    for r in rows:
        t = r.get("table_name")
        if t in tables:
            cols_by_table.setdefault(t, []).append(r.get("column_name"))
    parts = []
    for t in tables:
        cols = [c for c in (cols_by_table.get(t) or []) if c][:40]
        if cols:
            parts.append(f"{t}({', '.join(cols)})")
    if not parts:
        return ""
    return ("字段不存在。相关表真实字段：%s——直接改用真实字段重写 SQL，不必再调 db_schema"
            % "；".join(parts))


_SOFT_DELETE_TABLES = {
    "jsh_depot_head", "jsh_depot_item", "jsh_supplier", "jsh_material",
    "jsh_material_current_stock", "jsh_material_initial_stock", "jsh_material_extend",
    "jsh_depot", "jsh_account", "jsh_account_head", "jsh_account_item",
}


def lint_sql_semantics(sql):
    """jshERP 业务口径静态自检（Semantic Layer 护栏）：
    拦截三类会导致「SQL 语法全对但业务数字全错」的隐性幻觉，并返回可执行的修正提示。"""
    s = str(sql or "")
    low = s.lower()
    errs = []
    tables = list(dict.fromkeys(
        t.lower() for t in re.findall(r"\b(?:from|join)\s+`?([A-Za-z0-9_]+)`?", s, re.I)
    ))
    # 1) jsh_depot_head 禁止拿 create_time 过滤业务日期（批量导入同日时间戳）
    if "jsh_depot_head" in tables:
        where_part = low.split("where", 1)[1] if "where" in low else ""
        if "create_time" in where_part and "oper_time" not in where_part:
            errs.append("jsh_depot_head.create_time 在本库常为批量导入时间，按日期过滤必须改用 oper_time")
    # 2) jsh_account.current_amount 是静态旧列，不反映实时流水余额
    if "jsh_account" in tables and re.search(r"\bcurrent_amount\b", low):
        errs.append("jsh_account.current_amount 是静态旧列，不反映实时资金余额；请改用 account_balance 工具，或按 initial_amount + 流水汇总计算")
    # 3) 软删除核心业务表必须带 delete_flag 过滤（放行 SELECT DISTINCT 枚举探查）
    is_distinct_probe = bool(re.match(r"^\s*select\s+distinct\b", low))
    sd_hits = [t for t in tables if t in _SOFT_DELETE_TABLES]
    if sd_hits and not is_distinct_probe and "delete_flag" not in low:
        errs.append("查询涉及软删除业务表（%s）但未过滤 delete_flag='0'，结果会混入已删除记录，请加上 delete_flag='0'" % "、".join(sd_hits[:4]))
    return errs


def sql_query(args):
    """agent 工具：只读 SQL 查全库。返回 (data, 模板句)。"""
    clean = str(args.get("sql") or "")
    try:
        clean = validate_sql(clean)
        res = _run(clean)
    except DbError as e:
        msg = str(e)
        hint = "只查业务表；计数用 COUNT(*)；软删除字段 delete_flag='0'"
        cands = _table_candidates(msg)
        if cands:
            hint = ("表名不存在。相近的业务表：%s——直接用其中的表名重写 SQL，"
                    "不要再猜或查 information_schema" % "、".join(cands))
        else:
            col_hint = _column_hint(clean, msg)
            if col_hint:
                hint = col_hint
        return {"error": msg, "hint": hint}, None
    sem_errs = lint_sql_semantics(clean)
    if sem_errs:
        return {
            "error": "SQL 业务口径校验未通过：" + "；".join(sem_errs),
            "hint": "请按上述业务口径修正 SQL 后重新查询，避免返回含已删除数据或错误日期口径的数字。",
            "semantic_errors": sem_errs,
            "sql": clean,
        }, None
    data = {"sql": clean, "columns": res["columns"], "rows": res["rows"],
            "row_count": res["row_count"], "truncated": res["truncated"]}
    head = "只读查询返回 %d 行" % res["row_count"]
    if res["truncated"]:
        head += "（已截断到前 %d 行）" % ROW_LIMIT
    if res["rows"]:
        if res["row_count"] <= 12:
            compact = "；".join(json.dumps(r, ensure_ascii=False)[:150] for r in res["rows"])
            head += "，结果：%s" % compact[:900]
        else:
            sample = json.dumps(res["rows"][0], ensure_ascii=False)
            head += "，首行：%s" % sample[:CELL_MAX]
    return data, head + "。"


# --------------------------------------------------------------------------
# 表结构：动态从 information_schema 读，缓存 10 分钟
# --------------------------------------------------------------------------
_SCHEMA_SQL = """
SELECT t.table_name AS table_name, t.table_comment AS table_comment,
       c.column_name AS column_name, c.column_comment AS column_comment,
       c.data_type AS data_type, c.ordinal_position AS ordinal_position
FROM information_schema.tables t
JOIN information_schema.columns c
  ON c.table_schema = t.table_schema AND c.table_name = t.table_name
WHERE t.table_schema = '%s'
ORDER BY t.table_name, c.ordinal_position
"""


def _schema_rows():
    with _lock:
        if _cache["schema"] is not None and time.time() - _cache["schema_at"] < SCHEMA_TTL:
            return _cache["schema"]
        c = _creds()
        name = c["name"].replace("'", "''")
        # 内部固定 SQL 不走模型校验（要查 information_schema 才能拿到表结构）
        cmd, _ = _mysql_cmd()
        # 内部查询需要跨库读 information_schema，去掉只读事务之外的限制不影响
        p = subprocess.run(cmd, input=(_SCHEMA_SQL % name).encode("utf-8"),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=SQL_TIMEOUT)
        if p.returncode != 0:
            raise DbError(p.stderr.decode("utf-8", "replace")[:200])
        _, rows, _ = _parse_rows(p.stdout.decode("utf-8", "replace"), limit=10000)
        _cache["schema"] = rows
        _cache["schema_at"] = time.time()
        return rows


def table_names():
    try:
        return list(dict.fromkeys(r["table_name"] for r in _schema_rows()))
    except Exception:
        return []


CORE_SQL_CHEATSHEET = (
    "# 核心业务表关联速查（写 SQL 严格按此列名，禁止猜字段）\n"
    "- jsh_depot_head(id, type, sub_type, number, oper_time, organ_id, account_id, change_amount, total_price, discount_last_money, status, delete_flag)：往来单位一律用 organ_id 关联 jsh_supplier.id（无 supplier_id/customer_id 列）；sub_type 取值含 采购/采购退货/销售/销售退货/零售/零售退货\n"
    "- jsh_supplier(id, supplier, type, delete_flag)：供应商(type='供应商')与客户(type='客户')都在本表，名称列是 supplier（绝不查 jsh_user）\n"
    "- jsh_depot_item(id, header_id, material_id, oper_number, basic_number, unit_price, all_price, depot_id, delete_flag)：header_id=jsh_depot_head.id，material_id=jsh_material.id\n"
    "- jsh_material(id, name, model, unit, unit_id, delete_flag)：无 ratio 列（多单位换算在 jsh_unit.ratio）\n"
    "- jsh_material_current_stock(material_id, depot_id, current_number, delete_flag)\n"
    "# 黄金 SQL 蓝本（直接套用口径，防漏 delete_flag / oper_time / 退货负向）：\n"
    "- 期间净销售额：SELECT ROUND(SUM(CASE WHEN sub_type IN ('销售','零售') THEN ABS(CASE WHEN discount_last_money!=0 THEN discount_last_money ELSE total_price END) WHEN sub_type IN ('销售退货','零售退货') THEN -ABS(CASE WHEN discount_last_money!=0 THEN discount_last_money ELSE total_price END) ELSE 0 END),2) AS net_sell FROM jsh_depot_head WHERE delete_flag='0' AND status IN ('1','2','3') AND oper_time>=DATE_FORMAT(CURDATE(),'%Y-%m-01') AND oper_time<DATE_ADD(DATE_FORMAT(CURDATE(),'%Y-%m-01'), INTERVAL 1 MONTH)\n"
    "- 客户消费排行：SELECT s.supplier AS party, COUNT(h.id) AS cnt, ROUND(SUM(CASE WHEN h.sub_type IN ('销售','零售') THEN ABS(CASE WHEN h.discount_last_money!=0 THEN h.discount_last_money ELSE h.total_price END) ELSE -ABS(CASE WHEN h.discount_last_money!=0 THEN h.discount_last_money ELSE h.total_price END) END),2) AS net_amt FROM jsh_depot_head h JOIN jsh_supplier s ON s.id=h.organ_id WHERE h.delete_flag='0' AND s.delete_flag='0' AND h.status IN ('1','2','3') AND h.sub_type IN ('销售','零售','销售退货','零售退货') GROUP BY s.id, s.supplier ORDER BY net_amt DESC LIMIT 10\n"
    "- 商品期间销量：SELECT m.name, ROUND(SUM(CASE WHEN h.sub_type IN ('销售','零售') THEN IFNULL(i.basic_number,i.oper_number) ELSE -IFNULL(i.basic_number,i.oper_number) END),2) AS net_qty FROM jsh_depot_item i JOIN jsh_depot_head h ON h.id=i.header_id JOIN jsh_material m ON m.id=i.material_id WHERE h.delete_flag='0' AND i.delete_flag='0' AND m.delete_flag='0' AND h.status IN ('1','2','3') AND h.sub_type IN ('销售','零售','销售退货','零售退货') AND h.oper_time>=DATE_FORMAT(CURDATE(),'%Y-%m-01') GROUP BY m.id, m.name ORDER BY net_qty DESC LIMIT 20"
)


def sql_cheatsheet():
    """动态 SQL 口径速查（按系统当前 force_approval 配置切换审核过滤口径）。"""
    force = True
    try:
        from . import ledger as ledgermod
        force = bool(ledgermod.force_approval())
    except Exception:
        force = True
    status_cond = " AND status IN ('1','2','3')" if force else ""
    h_status_cond = " AND h.status IN ('1','2','3')" if force else ""
    audit_note = (
        "- 审核状态口径：当前系统已开启强审核，正式统计须加 status IN ('1','2','3')（待审核单据为 status='0'）。\n"
        if force
        else "- 审核状态口径：当前系统未开启强审核，正式口径统计全部未删除单据（delete_flag='0'）；仅当用户明确要求『已审核』或『待审核/草稿』时才过滤 status='1'/'0'。\n"
    )
    return (
        "# 核心业务表关联速查（写 SQL 严格按此列名，禁止猜字段）\n"
        "- jsh_depot_head(id, type, sub_type, number, oper_time, organ_id, account_id, change_amount, total_price, discount_last_money, status, delete_flag)：往来单位一律用 organ_id 关联 jsh_supplier.id（无 supplier_id/customer_id 列）；sub_type 取值含 采购/采购退货/销售/销售退货/零售/零售退货\n"
        "- jsh_supplier(id, supplier, type, delete_flag)：供应商(type='供应商')与客户(type='客户')都在本表，名称列是 supplier（绝不查 jsh_user）\n"
        "- jsh_depot_item(id, header_id, material_id, oper_number, basic_number, unit_price, all_price, depot_id, delete_flag)：header_id=jsh_depot_head.id，material_id=jsh_material.id\n"
        "- jsh_material(id, name, model, unit, unit_id, delete_flag)：无 ratio 列（多单位换算在 jsh_unit.ratio）\n"
        "- jsh_material_current_stock(material_id, depot_id, current_number, delete_flag)\n"
        "# 金额与退货铁律（必守）：\n"
        + audit_note +
        "- jsh_depot_head.total_price 对采购入库与销售退货存**负数**，比较单据金额大小/按金额筛选**必须用 `ABS(CASE WHEN discount_last_money!=0 THEN discount_last_money ELSE total_price END)`**！\n"
        "- `销售退货`/`零售退货` 的 `type='入库'`、`采购退货` 的 `type='出库'`，统计净销售/净采购**严禁按 `type='出库'` 筛退货，必须按 `sub_type` 筛**！\n"
        "- 库存货值以 `erp_inventory(action=\"value\")` 官方口径为准，勿用 SQL 覆盖。\n"
        "# 黄金 SQL 蓝本（直接套用口径，防漏 delete_flag / oper_time / 退货负向）：\n"
        f"- 期间净销售额：SELECT ROUND(SUM(CASE WHEN sub_type IN ('销售','零售') THEN ABS(CASE WHEN discount_last_money!=0 THEN discount_last_money ELSE total_price END) WHEN sub_type IN ('销售退货','零售退货') THEN -ABS(CASE WHEN discount_last_money!=0 THEN discount_last_money ELSE total_price END) ELSE 0 END),2) AS net_sell FROM jsh_depot_head WHERE delete_flag='0'{status_cond} AND oper_time>=DATE_FORMAT(CURDATE(),'%Y-%m-01') AND oper_time<DATE_ADD(DATE_FORMAT(CURDATE(),'%Y-%m-01'), INTERVAL 1 MONTH)\n"
        f"- 客户消费排行：SELECT s.supplier AS party, COUNT(h.id) AS cnt, ROUND(SUM(CASE WHEN h.sub_type IN ('销售','零售') THEN ABS(CASE WHEN h.discount_last_money!=0 THEN h.discount_last_money ELSE h.total_price END) ELSE -ABS(CASE WHEN h.discount_last_money!=0 THEN h.discount_last_money ELSE h.total_price END) END),2) AS net_amt FROM jsh_depot_head h JOIN jsh_supplier s ON s.id=h.organ_id WHERE h.delete_flag='0' AND s.delete_flag='0'{h_status_cond} AND h.sub_type IN ('销售','零售','销售退货','零售退货') GROUP BY s.id, s.supplier ORDER BY net_amt DESC LIMIT 10\n"
        f"- 商品期间销量：SELECT m.name, ROUND(SUM(CASE WHEN h.sub_type IN ('销售','零售') THEN IFNULL(i.basic_number,i.oper_number) ELSE -IFNULL(i.basic_number,i.oper_number) END),2) AS net_qty FROM jsh_depot_item i JOIN jsh_depot_head h ON h.id=i.header_id JOIN jsh_material m ON m.id=i.material_id WHERE h.delete_flag='0' AND i.delete_flag='0' AND m.delete_flag='0'{h_status_cond} AND h.sub_type IN ('销售','零售','销售退货','零售退货') AND h.oper_time>=DATE_FORMAT(CURDATE(),'%Y-%m-01') GROUP BY m.id, m.name ORDER BY net_qty DESC LIMIT 20"
    )


def schema_index(max_chars=INDEX_MAX_CHARS):
    """表名 + 一句话功能索引（≤800 字符），供 Mode B 懒加载注入。

    - 复用 dbread 现有 schema 缓存机制（SCHEMA_TTL）；
    - 数据库不可达时返回空串，绝不拖累问答；
    - 核心表排在最前，超预算时先丢描述再截断，保证核心表名不丢；
    - 完整字段结构仍用 `schema_brief()`（显式需要或兼容旧路径）。
    """
    now = time.time()
    with _lock:
        cached = _cache.get("index")
        if cached is not None and now - float(_cache.get("index_at") or 0) < SCHEMA_TTL:
            return cached[:max_chars]
    try:
        rows = _schema_rows()
    except Exception:
        return ""
    names = list(dict.fromkeys(r["table_name"] for r in rows))
    comments = {}
    for r in rows:
        comments.setdefault(r["table_name"], r.get("table_comment") or "")
    core = [t for t in CORE_TABLES if t in names]
    rest = [t for t in names if t not in CORE_TABLES]
    head = "# ERP 表索引（%d 张，表名=功能；字段用 db_schema 查）" % len(names)

    def build(with_hints, tables=None):
        parts = []
        for t in (tables if tables is not None else core + rest):
            hint = _TABLE_HINTS.get(t) or str(comments.get(t) or "")[:8]
            parts.append("%s=%s" % (t, hint) if (with_hints and hint) else t)
        return head + "\n" + "；".join(parts)

    text = build(True)
    if len(text) > max_chars:
        text = build(False)
    if len(text) > max_chars:
        text = build(False, tables=core)     # 只保留核心表，绝不截断核心表名
    if len(text) > max_chars:
        text = text[:max_chars]
    with _lock:
        _cache["index"] = text
        _cache["index_at"] = now
    return text


def schema_brief(max_cols=18):
    """注入 agent context 的压缩表结构：表名【表注释】：列名..."""
    try:
        rows = _schema_rows()
    except Exception:
        return ""      # 数据库不可达时绝不拖累问答，旧工具照常可用
    groups = {}
    for r in rows:
        g = groups.setdefault(r["table_name"], {"comment": r.get("table_comment") or "", "cols": []})
        g["cols"].append((r["column_name"], r.get("column_comment") or ""))
    lines = ["# ERP 全库只读表结构（共 %d 张表，用 sql_query 查任意表；字段取值不确定先用 SELECT DISTINCT 探查）" % len(groups)]
    for t, g in groups.items():
        cols = [c for c, _ in g["cols"][:max_cols]]
        more = "…（共%d列，用 db_schema 看全字段）" % len(g["cols"]) if len(g["cols"]) > max_cols else ""
        lines.append("- %s【%s】：%s%s" % (t, g["comment"], ", ".join(cols), more))
    lines.append(sql_cheatsheet())
    lines.append("# 通用口径：软删除表加 delete_flag='0'；大表查明细带 LIMIT。")
    lines.append("# 业务关键规范（必守）：")
    lines.append("#   1) 业务日期一律用 jsh_depot_head.oper_time（绝不用 create_time 过滤今天/本月/区间，create_time 常为批量导入同日时间戳）；")
    lines.append("#   2) 审核过滤严格跟随上方 sql_cheatsheet() 的当前系统 force_approval 口径；")
    lines.append("#   3) 采购/销售退货在库内 total_price/change_amount 常存负数，计算金额请用 ABS(CASE WHEN discount_last_money!=0 THEN discount_last_money ELSE total_price END) 并结合 sub_type 区分采购/销售/退货；统计某月或某段期间的销售额/采购额时，默认按扣除退货后的净额计算（销售/零售计正、销售退货/零售退货计负；采购计正、采购退货计负），并与看板统计口径一致；")
    lines.append("#   4) 实时库存查 jsh_material_current_stock.current_number（已含 jsh_material_initial_stock.number 期初）；单据数量用 IFNULL(basic_number, oper_number)；")
    lines.append("#   5) 资金账户余额优先调用 account_balance 工具；若写 SQL，不可读 jsh_account.current_amount（静态旧列），须由 jsh_account.initial_amount 加上 jsh_depot_head.change_amount（单账户按 account_id、多账户按 account_id_list/account_money_list，绝不重复计）及 jsh_account_head/jsh_account_item 流水；")
    lines.append("#   6) 待审核/待收款/待付款张数优先调用 ops_summary 工具；若写 SQL，未结清不是 pay_type='月结'，而是单据 ABS(CASE WHEN discount_last_money!=0 THEN discount_last_money ELSE total_price END) - ABS(IFNULL(change_amount,0)) 减去 jsh_account_item 已核销金额 > 0.01。")
    return "\n".join(lines)


def db_schema(args):
    """agent 工具：看某张表的完整字段 + 低基数字段真实取值采样。

    不传 table 时返回「SQL 速查 + 全部业务表清单」——把参考材料改成按需获取，
    不再每轮无条件注入（省 ~740 tok/次）。
    """
    table = str(args.get("table") or "").strip()
    if not table:
        return ({"cheatsheet": sql_cheatsheet(),
                 "tables": table_names()[:60],
                 "hint": "先看 cheatsheet 的口径与表名，再写单条 SELECT；需要某表字段时再带 table 参数"},
                "已返回 SQL 速查与业务表清单。")
    if not re.fullmatch(r"[A-Za-z0-9_]+", table):
        return {"error": "表名非法（只允许字母数字下划线）"}, None
    try:
        rows = _schema_rows()
    except Exception as e:
        return {"error": "读取表结构失败：%s" % str(e)[:120]}, None
    mine = [r for r in rows if r["table_name"] == table]
    if not mine:
        return {"error": "没有这张表：%s；可用：%s" % (table, "、".join(table_names()[:40]))}, None
    cols = [{"name": r["column_name"], "type": r["data_type"],
             "comment": r["column_comment"]} for r in mine]
    # 低基数字段：从数据自动采样取值（不硬编码口径）
    samples = {}
    has_delete = any(c["name"] == "delete_flag" for c in cols)
    for c in cols:
        n = c["name"]
        if not re.search(r"(type|status|enabled|flag|state|level|kind)$", n, re.I) and c["type"] not in ("enum", "set"):
            continue
        where = " WHERE delete_flag='0'" if has_delete and n != "delete_flag" else ""
        try:
            r = _run("SELECT DISTINCT `%s` AS v FROM `%s`%s LIMIT 8" % (n, table, where), limit=8)
            samples[n] = [x.get("v") for x in r["rows"]]
        except Exception:
            continue
    data = {"table": table, "columns": cols, "column_count": len(cols), "value_samples": samples}
    return data, None
