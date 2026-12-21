#!/usr/bin/env python3
"""jshERP REST 客户端 —— 纯标准库（urllib），带缓存与主数据 ensure 能力。

关键规范（实测固化，勿改）：
- 登录密码必须 MD5
- body 绝不传 tenantId
- 建商品后必须建 materialsExtend 条码，否则建单报 barCode cannot be null
- 列表查询条件必须包进 search JSON 参数
- info/rows 是"字符串化的 JSON"
"""
import hashlib
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TIMEOUT = 30

# 单据前缀
PREFIX = {
    "采购": "CGRK", "销售": "XS", "采购退货": "CGTH", "销售退货": "XSTH",
    "其它": "QTRK", "调拨": "DBCK", "盘点录入": "PD",
    "采购订单": "CGDD", "销售订单": "XSDD",
}

# 业务类型 → (type, subType, 往来单位类型, 出入方向)
BILL_TYPES = {
    "purchase_in":     ("入库", "采购",     "供应商", "in"),
    "sale_out":        ("出库", "销售",     "客户",   "out"),
    "purchase_return": ("出库", "采购退货", "供应商", "out"),
    "sale_return":     ("入库", "销售退货", "客户",   "in"),
    "other_in":        ("入库", "其它",     "供应商", "in"),
    "other_out":       ("出库", "其它",     "客户",   "out"),
}

# 查单据时 subType 必传（后端 getBillCategory 空指针），这里列全
SUB_TYPES_OF = {
    "入库": ["采购", "销售退货", "其它", "盘点录入", "组装单", "拆卸单"],
    "出库": ["销售", "采购退货", "其它", "调拨", "组装单", "拆卸单"],
    "其它": ["采购订单", "销售订单", "采购申请"],
}
ALL_SUB_TYPES = ["采购", "销售", "采购退货", "销售退货", "其它", "调拨",
                 "盘点录入", "采购订单", "销售订单", "零售", "零售退货",
                 "组装单", "拆卸单", "采购申请"]

# v5 全量单据与财务扩展映射（不破坏原 BILL_TYPES / PREFIX / SUB_TYPES_OF 兼容契约）
PREFIX_EXTENDED = dict(PREFIX, **{
    "销售": "XSCK",
    "请购单": "QGD",
    "零售": "LSCK",
    "零售退货": "LSTH",
    "组装单": "ZZD",
    "拆卸单": "CXD",
    "其它出库": "QTCK",
    "盘点录入": "PDLR",
    "收款": "SK",
    "付款": "FK",
    "收入": "SR",
    "支出": "ZC",
    "转账": "ZZ",
    "收预付款": "SYF",
})

# biz -> (type, subType, partyType_or_empty, direction, neg_total, neg_change, has_account)
BILL_TYPES_EXTENDED = {
    "purchase_apply":  ("其它", "请购单",   "",       "in",  True,  False, False),
    "purchase_order":  ("其它", "采购订单", "供应商", "in",  True,  True,  True),
    "purchase_in":     ("入库", "采购",     "供应商", "in",  True,  True,  True),
    "purchase_return": ("出库", "采购退货", "供应商", "out", False, False, True),
    "sale_order":      ("其它", "销售订单", "客户",   "out", False, False, True),
    "sale_out":        ("出库", "销售",     "客户",   "out", False, False, True),
    "sale_return":     ("入库", "销售退货", "客户",   "in",  True,  True,  True),
    "retail_out":      ("出库", "零售",     "会员",   "out", False, False, True),
    "retail_back":     ("入库", "零售退货", "会员",   "in",  True,  True,  True),
    "other_in":        ("入库", "其它",     "供应商", "in",  True,  False, False),
    "other_out":       ("出库", "其它",     "客户",   "out", False, False, False),
    "allocation_out":  ("出库", "调拨",     "",       "out", False, False, False),
    "assemble":        ("其它", "组装单",   "",       "in",  False, False, False),
    "disassemble":     ("其它", "拆卸单",   "",       "out", False, False, False),
    "stocktake":       ("其它", "盘点录入", "",       "in",  False, False, False),
}

# 官方 14 张报表映射：report_key -> (中文名, REST路径, 默认固定参数)
OFFICIAL_REPORTS = {
    "account_balance_report": ("账户统计", "/account/listWithBalance", {}),
    "allocation_detail":      ("调拨明细", "/depotHead/findAllocationDetail", {"subType": "调拨"}),
    "buy_in":                 ("采购统计", "/depotItem/buyIn", {}),
    "customer_statement":     ("客户对账", "/depotHead/getStatementAccount", {"supplierType": "客户"}),
    "supplier_statement":     ("供应商对账", "/depotHead/getStatementAccount", {"supplierType": "供应商"}),
    "in_detail":              ("入库明细", "/depotHead/findInOutDetail", {"type": "入库"}),
    "out_detail":             ("出库明细", "/depotHead/findInOutDetail", {"type": "出库"}),
    "in_summary":             ("入库汇总", "/depotHead/findInOutMaterialCount", {"type": "入库"}),
    "out_summary":            ("出库汇总", "/depotHead/findInOutMaterialCount", {"type": "出库"}),
    "in_out_stock":           ("进销存统计", "/depotItem/getInOutStock", {}),
    "material_stock":         ("商品库存", "/material/getListWithStock", {"zeroStock": 0}),
    "retail_out":             ("零售统计", "/depotItem/retailOut", {}),
    "sale_out":               ("销售统计", "/depotItem/saleOut", {}),
    "stock_warning":          ("库存预警", "/depotItem/findStockWarningCount", {}),
}

# ftype -> (jshERP_type, prefix, party_type, header_negative)
FINANCIAL_TYPES = {
    "money_in":   ("收款",   "SK",  "客户",   False),
    "money_out":  ("付款",   "FK",  "供应商", True),
    "item_in":    ("收入",   "SR",  "客户",   False),
    "item_out":   ("支出",   "ZC",  "供应商", True),
    "giro":       ("转账",   "ZZ",  "",       True),
    "advance_in": ("收预付款", "SYF", "会员",  False),
}


class ErpError(Exception):
    pass


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


def parallel(fns, workers=6):
    """并行执行一组无参函数，保持顺序；单个失败该位为 None，不中断其它。
    纯标准库（concurrent.futures），用于把对 ERP 的多次独立请求并行化。"""
    fns = list(fns)
    if len(fns) <= 1:
        return [_safe(fn) for fn in fns]
    with ThreadPoolExecutor(max_workers=min(workers, len(fns))) as ex:
        return list(ex.map(_safe, fns))


# ---------- 商品匹配（纯函数，无网络，便于单测） ----------
def _norm_text(s):
    """匹配用归一：去首尾、去空格、去全半角括号、乘号归一成 x、小写。
    括号要删：主数据常写成「螺丝(M8)」；乘号要归一：档案写 M8×20、用户敲 M8x20。"""
    for ch in "()（）":
        s = str(s or "").replace(ch, "")
    for ch in "×✕ｘ":
        s = s.replace(ch, "x")
    return s.strip().lower().replace(" ", "")


def _mat_composite(row):
    """名字+型号+标准合成串。规格放在型号/标准字段（而非名字里）的档案，
    靠这个也能被「螺丝M8」这类输入命中。"""
    return _norm_text("".join(
        str(p) for p in (row.get("name"), row.get("model"), row.get("standard")) if p))


def match_material_rows(rows, name):
    """在 rows 里找 name。返回 (row, kind)：exact / ambiguous / fuzzy / none。
    同名多档案（一个配件多个规格）返回 ambiguous，绝不静默挑第一个——
    歧义交上层走候选点选（预览卡会列出各档案的型号让人点）。"""
    if not name:
        return None, "none"
    q = str(name).strip()
    # 条码直达：扫码枪/单据上抄来的编号（EAN-13 或自建的 BC<id>，最短 3 位）
    # 是 3-20 位含数字的字母数字串，按条码（列表行字段叫 mBarCode）精确对档案
    if re.fullmatch(r"[0-9A-Za-z]{3,20}", q) and any(c.isdigit() for c in q):
        bc = [r for r in rows
              if str(r.get("mBarCode") or r.get("barCode") or "").strip() == q]
        if len(bc) == 1:
            return bc[0], "exact"
        if len(bc) > 1:
            return None, "ambiguous"
    n = _norm_text(q)
    exact = [r for r in rows if str(r.get("name", "")).strip() == q]
    if not exact:
        exact = [r for r in rows if _norm_text(r.get("name")) == n]
    if len(exact) == 1:
        return exact[0], "exact"
    if len(exact) > 1:
        return None, "ambiguous"
    comp = [r for r in rows if _mat_composite(r) == n]
    if len(comp) == 1:
        return comp[0], "exact"
    if len(comp) > 1:
        return None, "ambiguous"
    # 包含匹配只看合成串（名字+型号）：纯名字包含在同名多档案下永远歧义，
    # 「螺丝M8」in「螺丝+M8×20」才能把规格对上
    cands = [r for r in rows if n and (n in _mat_composite(r) or _mat_composite(r) in n)]
    if len(cands) == 1:
        return cands[0], "fuzzy"
    return None, "none"


def match_depot_rows(rows, name):
    """在 rows 里找仓库。返回 (row, kind)：exact / fuzzy / none。
    双向包含：「原料仓库」（多一个字）也能命中档案「原料仓」——实测教训：
    单向包含会让用户多打一个字就查空，问答层误报「没有库存记录」。"""
    if not name:
        return None, "none"
    n = _norm_text(name)
    exact = [r for r in rows if _norm_text(r.get("name")) == n]
    if len(exact) == 1:
        return exact[0], "exact"
    if len(exact) > 1:
        return exact[0], "exact"   # 仓库名极少同名；同名时取第一个（与旧 find_depot 行为一致）
    cands = [r for r in rows
             if n and (n in _norm_text(r.get("name")) or _norm_text(r.get("name")) in n)]
    if len(cands) == 1:
        return cands[0], "fuzzy"
    return None, "none"


def rank_material_rows(rows, name, n=3, min_score=0.35):
    """候选排序（供点选）：对「名字」与「名字×型号」合成串各算编辑相似度取高者。
    与输入完全同名的档案（同名不同规格）全部进候选且排最前——必须让人看全。"""
    import difflib
    q = _norm_text(name)
    if not q:
        return []
    same, scored = [], []
    for r in rows:
        nm = _norm_text(r.get("name"))
        if not nm:
            continue
        if nm == q:
            same.append(r)
            continue
        score = max(difflib.SequenceMatcher(None, q, nm).ratio(),
                    difflib.SequenceMatcher(None, q, _mat_composite(r)).ratio())
        if nm.startswith(q) or q.startswith(nm) or _mat_composite(r).startswith(q):
            score += 0.15
        scored.append((score, r))
    scored.sort(key=lambda x: (-x[0], str(x[1].get("name") or "")))
    others = [r for sc, r in scored if sc >= min_score]
    return (same + others)[:n]


def material_candidate_info(row):
    """候选点选条目：同名档案靠型号/标准/单位区分，缺了用户只能瞎点。"""
    return {"id": row.get("id"), "name": str(row.get("name") or "").strip(),
            "model": str(row.get("model") or "").strip(),
            "standard": str(row.get("standard") or "").strip(),
            "unit": row.get("unit") or ""}


class JshERP:
    def __init__(self, base="http://localhost:9999/jshERP-boot", user="jsh", password="123456"):
        self.base = base.rstrip("/")
        self.user = user
        self.password = password
        self.token = None
        self._cache = {}
        self._cache_at = {}
        self._login_lock = threading.Lock()
        self._stock_tbl = None          # (条码 → 仓库 → 净库存) 聚合表，见 stock_table()
        self._stock_tbl_at = 0.0
        self._stock_lock = threading.Lock()
        self._depot_stk = {}            # material_id → (ts, {depot_id → 库存})，见 depot_stock_map()

    # ---------- 底层请求 ----------
    def _req(self, path, method="GET", data=None, retry_login=True):
        url = f"{self.base}{path}"
        body = None
        headers = {"Content-Type": "application/json"}
        if self.token and path != "/user/login":
            headers["X-Access-Token"] = self.token
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
        except Exception as e:
            raise ErpError(f"无法连接 ERP（{self.base}）：{e}")
        try:
            j = json.loads(raw)
        except Exception:
            # 会话失效时后端可能直接回 "loginOut" 纯文本而非 JSON code——重登一次再试
            if retry_login and "loginOut" in raw:
                self.login()
                return self._req(path, method, data, retry_login=False)
            raise ErpError(f"ERP 返回非 JSON：{raw[:200]}")
        # token 过期自动重登
        if retry_login and isinstance(j, dict) and j.get("code") in (510, 401):
            self.login()
            return self._req(path, method, data, retry_login=False)
        return j

    def login(self):
        # 加锁：ThreadingHTTPServer 下多线程共用本实例，token 过期时
        # 并发 401 重登会互相踩踏（后者可能顶掉前者刚拿到的会话）
        with self._login_lock:
            pwd = hashlib.md5(self.password.encode()).hexdigest()
            # 不预先清空 self.token，避免并发在途请求在重登成功/失败瞬间丢失可用令牌
            j = self._req("/user/login", "POST",
                          {"loginName": self.user, "password": pwd}, retry_login=False)
            tok = (j.get("data") or {}).get("token")
            if j.get("code") == 200 and tok:
                self.token = tok
                self._cache.clear()
                self._stock_tbl = None
                self._depot_stk.clear()
                return True
            raise ErpError(f"ERP 登录失败：{j.get('data', {}).get('msgTip') or j}")

    def ensure_login(self):
        if not self.token:
            self.login()

    # ---------- 列表查询（带 60s 缓存；自动翻页取全量） ----------
    def _list_page(self, path, search, page, page_size, param):
        url = path
        if search:
            url += "?search=" + urllib.parse.quote(json.dumps(search, ensure_ascii=False))
        sep = "&" if "?" in url else "?"
        url += f"{sep}{param}={page}&pageSize={page_size}"
        return self._req(url).get("data") or {}

    def list(self, path, search=None, page_size=500, use_cache=True, max_pages=20):
        """列表查询。⚠ 历史教训（规模基准 P2/P4 实测）：只取第一页时，商品超 500
        静默丢 38%、真实欠款单漏 23%。且两个端点认的分页参数不同——/material/list
        认 currentPage（pageNo 会重复第一页）、/depotHead/list 认 pageNo（currentPage
        翻第二页直接空）——这里自适应：空页续翻失败或整页重复时换参数重跑。
        total 只作提前停的双保险（backend 偶发少报 total，信它会丢最后一页）。"""
        ck = f"{path}|{json.dumps(search or {}, sort_keys=True, ensure_ascii=False)}"
        now = time.time()
        if use_cache and ck in self._cache and now - self._cache_at.get(ck, 0) < 60:
            return self._cache[ck]
        self.ensure_login()
        rows = []
        for param in ("currentPage", "pageNo"):
            rows, seen_ids, total = [], set(), None
            stuck = False
            for page in range(1, max_pages + 1):
                data = self._list_page(path, search, page, page_size, param)
                batch = data.get("rows") or []
                rows.extend(batch)
                if total is None:
                    try:
                        total = int(data.get("total"))
                    except (TypeError, ValueError):
                        total = None
                ids = {str(r.get("id")) for r in batch if r.get("id") is not None}
                if page > 1 and (not batch or ids and ids.issubset(seen_ids)):
                    stuck = True   # 空页（参数不认）或整页重复 → 换分页参数重来
                    break
                seen_ids |= ids
                if not batch or len(batch) < page_size or (total is not None and len(rows) >= total):
                    break
            if not stuck:
                break
        self._cache[ck] = rows
        self._cache_at[ck] = now
        return rows

    def invalidate(self, prefix=""):
        for k in list(self._cache):
            if k.startswith(prefix):
                self._cache.pop(k, None)
                self._cache_at.pop(k, None)
        # 单据/明细可能变了，库存聚合表一并作废
        self._stock_tbl = None
        self._depot_stk.clear()

    # ---------- 主数据读取 ----------
    def suppliers(self, stype=None):
        rows = self.list("/supplier/list", {"type": stype} if stype else {})
        return [r for r in rows if str(r.get("enabled", 1)) not in ("0", "False", "false")]

    def materials(self):
        rows = self.list("/material/list", {})
        for r in rows:
            if not str(r.get("unit") or "").strip():
                un = str(r.get("unitName") or "").strip()
                if un:
                    r["unit"] = un.split("/")[0].strip()
        return rows

    def depots(self):
        return self.list("/depot/list", {})

    def accounts(self):
        return self.list("/account/list", {})

    def units(self):
        return self.list("/unit/list", {})

    def unit_group(self, unit_name):
        """按单位名找到它所属的单位组。

        两遍匹配：先认「名称 / 基本单位」，再认「副单位1-3」。
        否则 "箱" 会先命中别人的副单位（如 瓶/(箱=12瓶)），
        给新商品建错基本单位。
        """
        n = self._norm(unit_name)
        if not n:
            return None
        rows = self.units()
        for u in rows:
            if self._norm(u.get("name")) == n or self._norm(u.get("basicUnit")) == n:
                return u
        for u in rows:
            for k in ("otherUnit", "otherUnitTwo", "otherUnitThree"):
                if self._norm(u.get(k)) == n:
                    return u
        return None

    def unit_group_by_id(self, uid):
        if not uid:
            return None
        for u in self.units():
            if str(u.get("id")) == str(uid):
                return u
        return None

    def unit_allowed(self, group, unit_name):
        """该单位是否属于这个单位组（可参与换算）。"""
        if not group:
            return False
        n = self._norm(unit_name)
        return any(self._norm(group.get(k)) == n for k in
                   ("basicUnit", "otherUnit", "otherUnitTwo", "otherUnitThree") if group.get(k))

    def unit_ratio(self, group, unit_name):
        """单位相对基本单位的换算系数（基本单位=1）。"""
        if not group:
            return 1.0
        n = self._norm(unit_name)
        for key, ratio_key in (("otherUnit", "ratio"), ("otherUnitTwo", "ratioTwo"),
                               ("otherUnitThree", "ratioThree")):
            if self._norm(group.get(key)) == n:
                try:
                    return float(group.get(ratio_key) or 1) or 1.0
                except (TypeError, ValueError):
                    return 1.0
        return 1.0

    def price_tax_flag(self):
        """系统是否按含税价录入（materialPriceTaxFlag=1 表示含税）。"""
        if getattr(self, "_tax_flag", None) is None:
            flag = False
            try:
                j = self._req("/systemConfig/getCurrentInfo")
                flag = str((j.get("data") or {}).get("materialPriceTaxFlag") or "0") == "1"
            except Exception:
                flag = False
            self._tax_flag = flag
        return self._tax_flag

    def categories(self):
        """商品分类列表（扁平）。getAllList 需要 parentId，从根 0 递归取两层。"""
        out = []
        seen = set()

        def walk(pid, depth=0):
            if depth > 3:
                return
            j = self._req(f"/materialCategory/getAllList?parentId={pid}")
            rows = j.get("data")
            if not isinstance(rows, list):
                return
            for r in rows:
                rid = r.get("id")
                if rid in seen:
                    continue
                seen.add(rid)
                out.append(r)
                walk(rid, depth + 1)

        walk(0)
        return out

    def in_out_items(self):
        return self.list("/inOutItem/list", {})

    # ---------- 主数据匹配 ----------
    @staticmethod
    def _norm(s):
        return (str(s or "")).strip().lower().replace(" ", "")

    def _ranked_candidates(self, rows, field, name, n=3, min_score=0.35):
        """没匹配上时给 top-N 相似候选（编辑相似度 + 前缀加分），供用户点选。"""
        import difflib
        q = self._norm(name)
        if not q:
            return []
        scored = []
        for r in rows:
            v = str(r.get(field) or "").strip()
            nv = self._norm(v)
            if not nv or nv == q:
                continue
            score = difflib.SequenceMatcher(None, q, nv).ratio()
            if nv.startswith(q) or q.startswith(nv):
                score += 0.15
            scored.append((score, v))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [v for sc, v in scored[:n] if sc >= min_score]

    def party_candidates(self, name, ptype, n=3):
        return self._ranked_candidates(self.suppliers(ptype), "supplier", name, n)

    def material_candidates(self, name, n=3):
        """商品候选：带 id/型号/标准/单位的 dict 列表（同名档案靠型号区分）。"""
        return [material_candidate_info(r)
                for r in rank_material_rows(self.materials(), name, n)]

    def material_by_id(self, mid):
        for r in self.materials():
            if r.get("id") == mid:
                return r
        return None

    def find_party(self, name, ptype):
        """精确 → 忽略大小写空格 → 包含。返回 (row, match_kind)。
        同名多档案返回 ambiguous（与商品同规则：绝不静默挑第一个）。"""
        if not name:
            return None, "none"
        rows = self.suppliers(ptype)
        n = self._norm(name)
        exact = [r for r in rows
                 if str(r.get("supplier", "")).strip() == str(name).strip()
                 or self._norm(r.get("supplier")) == n]
        if len(exact) == 1:
            return exact[0], "exact"
        if len(exact) > 1:
            return None, "ambiguous"
        cands = [r for r in rows if n and (n in self._norm(r.get("supplier")) or self._norm(r.get("supplier")) in n)]
        if len(cands) == 1:
            return cands[0], "fuzzy"
        if len(cands) > 1:
            return None, "ambiguous"
        return None, "none"

    def find_material(self, name):
        """委托纯函数 match_material_rows：exact / ambiguous / fuzzy / none。"""
        return match_material_rows(self.materials(), name)

    def find_depot(self, name):
        """委托纯函数 match_depot_rows：exact / fuzzy / none（双向包含）。"""
        return match_depot_rows(self.depots(), name)

    # ---------- 主数据创建（ensure_*） ----------
    def ensure_unit(self, name):
        name = (name or "个").strip()
        u = self.unit_group(name)
        if u:
            return u
        self._req("/unit/add", "POST", {
            "basicUnit": name, "otherUnit": "", "ratio": 0,
            "name": name, "enabled": True,
        })
        self.invalidate("/unit/list")
        return self.unit_group(name) or {"name": name, "basicUnit": name}

    def ensure_party(self, name, ptype):
        row, kind = self.find_party(name, ptype)
        if kind == "ambiguous":
            # 同名多档案绝不替用户挑：预览候选点选后由名称唯一化/人工确认
            raise ErpError(f"{ptype}「{name}」有多个同名档案，请先点选对应的那个再写入")
        if row:
            return row, False
        res = self._req("/supplier/add", "POST",
                        {"supplier": name, "type": ptype, "enabled": 1})
        if res.get("code") != 200:
            raise ErpError(f"新建{ptype}「{name}」失败：{res}")
        self.invalidate("/supplier/list")
        row, _ = self.find_party(name, ptype)
        if not row:
            raise ErpError(f"新建{ptype}「{name}」后查不到")
        return row, True

    def ensure_depot(self, name):
        row, _ = self.find_depot(name)
        if row:
            return row, False
        res = self._req("/depot/add", "POST", {"name": name, "enabled": 1, "type": 0, "sort": "1"})
        if res.get("code") != 200:
            raise ErpError(f"新建仓库「{name}」失败：{res}")
        self.invalidate("/depot/list")
        row, _ = self.find_depot(name)
        if not row:
            raise ErpError(f"新建仓库「{name}」后查不到")
        return row, True

    def _default_category_id(self):
        cats = self.categories()
        if cats:
            return cats[0].get("id")
        return None

    def material_barcode(self, material_id, unit="个"):
        """取商品条码（优先匹配 commodityUnit == unit，防止副单位建单覆写基本单位成本价）；
        完全无条码时建一个 BC<id>。
        注意 getDetailList 用平铺 materialId 参数，不能包 search（会 500）。"""
        want = self._norm(unit)
        try:
            j = self._req(f"/materialsExtend/getDetailList?materialId={material_id}")
            rows = (j.get("data") or {}).get("rows") or []
            if want:
                for r in rows:
                    if r.get("barCode") and self._norm(r.get("commodityUnit")) == want:
                        return r["barCode"]
            for r in rows:
                if r.get("barCode") and str(r.get("defaultFlag") or "") == "1":
                    return r["barCode"]
            for r in rows:
                if r.get("barCode"):
                    return r["barCode"]
        except Exception:
            pass
        bc = f"BC{material_id}"
        self._req("/materialsExtend/add", "POST", {
            "materialId": material_id, "barCode": bc,
            "commodityUnit": unit, "defaultFlag": 1,
        })
        return bc

    def add_material(self, name, unit="个", category_id=None, model="", standard=""):
        """直接建档（不去重）。同名不同规格要建第二个档案时只能走这里。
        返回新建行（barCode 已补齐，建单不会报 barCode cannot be null）。"""
        known = {r.get("id") for r in self.materials()
                 if self._norm(r.get("name")) == self._norm(name)}
        urow = self.ensure_unit(unit)
        basic = urow.get("basicUnit") or unit
        other_u = str(urow.get("otherUnit") or "").strip()
        has_multi = bool(urow.get("id") and other_u)
        body = {
            "name": name, "model": model, "standard": standard,
            "unit": "" if has_multi else basic, "enabled": 1,
            "categoryId": category_id or self._default_category_id(),
        }
        if has_multi:
            # 仅真正多单位组带 unitId（且 m.unit 留空，对齐 jshERP 原生约定，避免拼出「瓶瓶[多单位]」）
            body["unitId"] = urow["id"]
        res = self._req("/material/add", "POST", body)
        if res.get("code") != 200:
            raise ErpError(f"新建商品「{name}」失败：{res}")
        self.invalidate("/material/list")
        # 响应里没有可靠 id 时，按「同名且不在旧集合」识别新行（同名多规格场景）
        row = None
        data = res.get("data")
        if isinstance(data, dict) and data.get("id"):
            row = self.material_by_id(data["id"])
        if row is None:
            for r in self.materials():
                if r.get("id") not in known and self._norm(r.get("name")) == self._norm(name):
                    row = r
                    break
        if row is None:
            raise ErpError(f"新建商品「{name}」后查不到")
        bc = row.get("barCode") or self.material_barcode(row["id"], row.get("unit") or basic)
        if has_multi:
            try:
                self._req("/materialsExtend/add", "POST", {
                    "materialId": row["id"], "barCode": f"BC{row['id']}-2",
                    "commodityUnit": other_u, "defaultFlag": 0,
                })
            except Exception:
                pass
        return dict(row, barCode=bc)

    def ensure_material(self, name, unit="个", category_id=None, model="", standard=""):
        row, kind = self.find_material(name)
        if kind == "ambiguous":
            # 同名多档案（一个配件多个规格）绝不替用户挑：预览层会列候选让人点，
            # 点选后 draft.items[].material_id 直达档案，不走名字匹配
            raise ErpError(f"商品「{name}」有多个同名档案（规格不同），请点选对应规格后再写入")
        created = False
        if not row:
            row = self.add_material(name, unit, category_id, model, standard)
            created = True
        else:
            bc = row.get("barCode") or self.material_barcode(row["id"], row.get("unit") or unit)
            row = dict(row, barCode=bc)
        return row, created

    # ---------- 库存 ----------
    # 分仓库存的扫描口径（type, subType, 方向），与出入库明细一致
    STOCK_SCAN = [
        ("入库", ["采购", "其它", "盘点录入", "销售退货"], 1.0),
        ("出库", ["销售", "采购退货", "其它", "调拨"], -1.0),
    ]

    def stock_table(self, max_age=60):
        """一次性把全部出入库明细拉平，按 (条码 → 仓库 → 期末流水净额) 聚合。

        ⚠️ 重要口径：本表仅统计 jsh_depot_item 出入库流水净额，**不含期初库存**
        （jsh_material_initial_stock），只能作流水/趋势参考或终极降级兜底，
        绝不能代替实时库存（实时库存走 depot_stock_map / jsh_material_current_stock）。
        优先取 basicNumber（已按单位换算为基本单位），缺失时回退 operNumber。
        """
        now = time.time()
        if self._stock_tbl is not None and now - self._stock_tbl_at < max_age:
            return self._stock_tbl
        with self._stock_lock:
            if self._stock_tbl is not None and time.time() - self._stock_tbl_at < max_age:
                return self._stock_tbl
            sweeps = [(btype, st, sign)
                      for btype, subs, sign in self.STOCK_SCAN for st in subs]
            bill_lists = parallel([
                lambda bt=bt, st=st: self.bills(btype=bt, sub_type=st, page_size=500)
                for bt, st, _ in sweeps
            ], workers=8)
            sign_of = {(bt, st): sign for bt, st, sign in sweeps}
            all_bills_ = []
            for rows in bill_lists:
                if rows:
                    all_bills_.extend(rows)
            details = parallel([
                lambda b=b: self._bill_details(b.get("id")) for b in all_bills_
            ], workers=8)
            tbl = {}
            for b, rows in zip(all_bills_, details):
                sign = sign_of.get((b.get("type") or "", b.get("subType") or ""), 0.0)
                if not sign:
                    continue
                for r in rows or []:
                    bc = str(r.get("barCode") or "")
                    if not bc:
                        continue
                    try:
                        raw_q = r.get("basicNumber")
                        if raw_q in (None, ""):
                            raw_q = r.get("operNumber")
                        qty = sign * float(raw_q or 0)
                    except Exception:
                        continue
                    depot = str(r.get("depotId") or "")
                    tbl.setdefault(bc, {}).setdefault(depot, 0.0)
                    tbl[bc][depot] += qty
            self._stock_tbl = tbl
            self._stock_tbl_at = time.time()
            return tbl

    def _bill_details(self, header_id):
        try:
            j = self._req(f"/depotItem/getDetailList?headerId={header_id}")
            return (j.get("data") or {}).get("rows") or []
        except Exception:
            return []

    def _barcode_of(self, material_id):
        """商品条码（BC<id>），从 materials 列表行取，不额外发请求。"""
        for m in self.materials():
            if str(m.get("id")) == str(material_id):
                return str(m.get("mBarCode") or m.get("barCode") or "")
        return ""

    def depot_stock_map(self, material_id, max_age=60):
        """某商品的「分仓库存」权威口径（含期初库存）。

        优先级：
        1. REST `/material/getMaterialDepotStock?materialId=X`（jsh_material_current_stock，含期初）；
        2. DB 只读降级 `ledger.depot_stock_sql(material_id)`（同源表）；
        3. 二者皆不可用时返回 None（由调用方决定是否退回不含期初的 stock_table）。
        """
        key = str(material_id)
        now = time.time()
        with self._stock_lock:
            hit = self._depot_stk.get(key)
            if hit and now - hit[0] < max_age:
                return hit[1]
        out = None
        try:
            j = self._req(f"/material/getMaterialDepotStock?materialId={material_id}")
            rows = ((j.get("data") or {}).get("rows"))
            if rows is not None:
                out = {}
                for r in rows or []:
                    try:
                        out[str(r.get("depotId"))] = float(r.get("currentNumber") or 0)
                    except (TypeError, ValueError):
                        continue
        except Exception:
            out = None
        if out is None:
            try:
                from . import ledger as ledgermod
                out = ledgermod.depot_stock_sql(material_id)
            except Exception:
                out = None
        if out is None:
            return None
        with self._stock_lock:
            self._depot_stk[key] = (time.time(), out)
        return out

    def stock(self, material_id, depot_id=None):
        """返回某商品（指定仓库时按仓库）的实时库存数量（含期初）。"""
        try:
            if depot_id:
                dm = self.depot_stock_map(material_id)
                if dm is not None:
                    return float(dm.get(str(depot_id), 0.0))
                bc = self._barcode_of(material_id)
                if not bc:
                    return None
                per_depot = self.stock_table().get(bc) or {}
                total = sum(v for k, v in per_depot.items() if str(k) == str(depot_id))
                return float(total)
            rows = self.materials()
            for m in rows:
                if str(m.get("id")) == str(material_id):
                    s = m.get("stock")
                    if s is not None:
                        return float(s)
            dm = self.depot_stock_map(material_id)
            if dm is not None:
                return float(sum(dm.values()))
            bc = self._barcode_of(material_id)
            if not bc:
                return None
            per_depot = self.stock_table().get(bc) or {}
            return float(sum(per_depot.values()))
        except Exception:
            return None

    # ---------- 默认主数据解析（防幽灵账户/幽灵仓库） ----------
    def default_account_id(self, preferred=None):
        """解析可用的默认结算账户 ID，防止落到不存在的硬编码 ID（如 25）。"""
        try:
            rows = [a for a in (self.accounts() or [])
                    if str(a.get("enabled", 1)) not in ("0", "False", "false")]
        except Exception:
            rows = []
        valid_ids = {r.get("id"): r for r in rows if r.get("id") is not None}
        candidates = [preferred]
        try:
            from . import config as cfgmod
            candidates.append((cfgmod.load().get("ui") or {}).get("default_account_id"))
        except Exception:
            pass
        for cand in candidates:
            if cand not in (None, ""):
                try:
                    cid = int(cand)
                except (TypeError, ValueError):
                    continue
                if cid in valid_ids or not valid_ids:
                    return cid
        for r in rows:
            if str(r.get("isDefault", "")).lower() in ("1", "true"):
                return r["id"]
        if rows and rows[0].get("id") is not None:
            return rows[0]["id"]
        try:
            return int(preferred) if preferred not in (None, "") else 25
        except (TypeError, ValueError):
            return 25

    def default_depot_name(self, direction="in"):
        """解析默认仓库名：配置仓存在则用配置仓；否则复用已有默认仓/首仓，绝不误建幽灵仓。"""
        from . import config as cfgmod
        ui = (cfgmod.load().get("ui") or {})
        cfg_name = str(ui.get("default_depot_in") if direction == "in"
                       else ui.get("default_depot_out") or "").strip()
        try:
            deps = self.depots() or []
        except Exception:
            deps = []
        if cfg_name:
            hit, _ = match_depot_rows(deps, cfg_name)
            if hit:
                return hit.get("name") or cfg_name
        for d in deps:
            if str(d.get("isDefault", "")).lower() in ("1", "true") and d.get("name"):
                return d["name"]
        if deps and deps[0].get("name"):
            return deps[0]["name"]
        return cfg_name or ("原料仓" if direction == "in" else "成品仓")

    # ---------- 建单 ----------
    def build_number(self, sub_type):
        pre = PREFIX.get(sub_type, "BILL")
        try:
            j = self._req(f"/sequence/buildNumber?type={pre}")
            n = (j.get("data") or {}).get("defaultNumber")
            if n:
                return n
        except Exception:
            pass
        return pre + time.strftime("%Y%m%d%H%M%S") + f"{secrets.randbelow(1000):03d}"

    def create_bill(self, biz, organ_id, rows, oper_time=None, number=None,
                    account_id=None, pay_type="现付", remark="", status="1",
                    another_depot_id=None, file_name="", pay_amount=None):
        """rows: [{materialId, barCode, name, operNumber, unit, unitPrice, allPrice, depotId, remark}]

        完全对齐 jshERP Web 端（PurchaseInModal / SaleOutModal / SaleBackModal /
        PurchaseBackModal / OtherInModal / OtherOutModal）写入契约：
        1. 资金流出单（purchase_in / sale_return）totalPrice 与 changeAmount 存负数，
           discountLastMoney 存正数；other_in totalPrice 存负数且无账户结算；
        2. 单账户只传 accountId，accountIdList / accountMoneyList 传空串——
           禁止同时写 accountId 与 accountIdList，否则 jshERP /account/getStatistics
           会按单账户+多账户累加两遍（余额翻倍 BUG）。
        """
        self.ensure_login()
        btype, sub_type, _, _ = BILL_TYPES[biz]

        tax_inclusive = self.price_tax_flag()
        for r in rows:
            try:
                rate = float(r.get("taxRate") or r.get("tax_rate") or 0) or 0.0
            except (TypeError, ValueError):
                rate = 0.0
            if rate <= 0:
                continue
            all_price = round(float(r.get("allPrice") or 0), 2)
            if tax_inclusive:
                real = round(all_price / (1 + rate / 100.0), 2)
                tax_money = round(real * rate / 100.0, 2)
                tax_last = all_price
            else:
                tax_money = round(all_price * rate / 100.0, 2)
                tax_last = round(all_price + tax_money, 2)
            r["taxRate"] = rate
            r["taxMoney"] = tax_money
            r["taxLastMoney"] = tax_last

        total = round(sum(
            float(r["taxLastMoney"]) if r.get("taxLastMoney") is not None
            else float(r.get("allPrice") or 0)
            for r in rows), 2)
        is_cash_bill = biz in ("purchase_in", "sale_out", "purchase_return", "sale_return")
        if is_cash_bill:
            if pay_amount not in (None, ""):
                change = round(float(pay_amount), 2)
            elif str(pay_type or "").strip() in ("记账", "挂账", "赊账"):
                change = 0.0
            else:
                change = total
            acc_id = self.default_account_id(account_id)
        else:
            change = 0.0
            acc_id = ""

        # 与 jshERP Web Modal 符号完全一致
        neg_total = biz in ("purchase_in", "sale_return", "other_in")
        neg_change = biz in ("purchase_in", "sale_return")
        stored_total = -abs(total) if neg_total else abs(total)
        stored_change = -abs(change) if neg_change else abs(change)
        discount_last = abs(total) if is_cash_bill else 0

        info = {
            "type": btype,
            "subType": sub_type,
            "organId": organ_id,
            "operTime": oper_time or time.strftime("%Y-%m-%d %H:%M:%S"),
            "number": number or self.build_number(sub_type),
            "accountId": acc_id,
            "accountIdList": "",
            "accountMoneyList": "",
            "changeAmount": stored_change,
            "discountLastMoney": discount_last,
            "totalPrice": stored_total,
            "payType": pay_type,
            "remark": remark,
            "status": status,
        }
        if file_name:
            info["fileName"] = file_name
        if another_depot_id:
            for r in rows:
                r["anotherDepotId"] = another_depot_id
        res = self._req("/depotHead/addDepotHeadAndDetail", "POST", {
            "info": json.dumps(info, ensure_ascii=False),
            "rows": json.dumps(rows, ensure_ascii=False),
        })
        ok = res.get("code") == 200
        return {"ok": ok, "number": info["number"], "total": total,
                "raw": res, "message": "" if ok else str(res)}

    def create_payment(self, ptype, organ_id, amount, bill_no="", target_bill_no="",
                       account_id=None, in_out_item_id=None, remark="货款",
                       bill_time=None, status="1"):
        """ptype: 收款 / 付款（传 target_bill_no 可按单号关联核销具体欠款单据）。"""
        self.ensure_login()
        amt = abs(round(float(amount or 0), 2))
        acc_id = self.default_account_id(account_id)
        num = bill_no or (
            ("SK" if ptype == "收款" else "FK")
            + time.strftime("%Y%m%d%H%M%S")
            + f"{secrets.randbelow(1000):03d}"
        )
        neg = ptype in ("付款", "支出", "转账")
        stored = -amt if neg else amt
        now_str = bill_time or time.strftime("%Y-%m-%d %H:%M:%S")
        info = {
            "type": ptype,
            "organId": organ_id,
            "billTime": now_str,
            "billNo": num,
            "accountId": acc_id,
            "changeAmount": stored,
            "totalPrice": stored,
            "remark": remark,
            "status": status,
        }
        row = {"eachAmount": amt, "remark": remark}
        if target_bill_no:
            row["billNumber"] = target_bill_no
        else:
            if in_out_item_id is None:
                items = self.in_out_items()
                in_out_item_id = items[0]["id"] if items else 1
            row["inOutItemId"] = in_out_item_id
        res = self._req("/accountHead/addAccountHeadAndDetail", "POST", {
            "info": json.dumps(info, ensure_ascii=False),
            "rows": json.dumps([row], ensure_ascii=False),
        })
        return {"ok": res.get("code") == 200, "number": num, "amount": amt, "raw": res}

    # ---------- v5 全量写扩展（14类单据/6类财务/主数据/流转/消息） ----------
    def create_bill_v2(self, biz, organ_id, rows, oper_time=None, number=None,
                       account_id=None, pay_type="现付", remark="", status="0",
                       another_depot_id=None, file_name="", pay_amount=None,
                       link_number="", link_apply="", sales_man="", deposit=0.0):
        """覆盖全量 14 类单据创建，遵守 jshERP 源码符号与字段规则（不传 tenantId）。"""
        if biz not in BILL_TYPES_EXTENDED:
            raise ErpError(f"不支持的单据类型：{biz}")
        if link_number and link_apply:
            raise ErpError("不可同时指定 link_number 与 link_apply")
        self.ensure_login()
        btype, sub_type, _pt, _dir, neg_total, neg_change, has_acc = BILL_TYPES_EXTENDED[biz]
        if biz == "allocation_out":
            for r in rows:
                dep1 = r.get("depotId")
                dep2 = r.get("anotherDepotId") or another_depot_id
                if not dep1 or not dep2:
                    raise ErpError("调拨单必须同时指定调出仓(depotId)和调入仓(anotherDepotId)")
                if str(dep1) == str(dep2):
                    raise ErpError("调拨单调出仓与调入仓不能相同")
                r["anotherDepotId"] = dep2
        elif another_depot_id:
            for r in rows:
                r["anotherDepotId"] = another_depot_id

        if biz in ("assemble", "disassemble"):
            mtypes = {str(r.get("mType") or "") for r in rows}
            if not ("组合件" in mtypes and "普通子件" in mtypes):
                raise ErpError(f"{sub_type}明细必须同时包含「组合件」与「普通子件」")

        tax_inclusive = self.price_tax_flag()
        for r in rows:
            try:
                rate = float(r.get("taxRate") or r.get("tax_rate") or 0) or 0.0
            except (TypeError, ValueError):
                rate = 0.0
            if rate > 0:
                all_price = round(float(r.get("allPrice") or 0), 2)
                if tax_inclusive:
                    real = round(all_price / (1 + rate / 100.0), 2)
                    tax_money = round(real * rate / 100.0, 2)
                    tax_last = all_price
                else:
                    tax_money = round(all_price * rate / 100.0, 2)
                    tax_last = round(all_price + tax_money, 2)
                r["taxRate"] = rate
                r["taxMoney"] = tax_money
                r["taxLastMoney"] = tax_last

        if biz in ("assemble", "disassemble"):
            total = round(sum(float(r.get("allPrice") or 0) for r in rows), 2)
        else:
            total = round(sum(
                float(r["taxLastMoney"]) if r.get("taxLastMoney") is not None
                else float(r.get("allPrice") or 0)
                for r in rows), 2)

        if has_acc:
            if biz in ("purchase_order", "sale_order"):
                change = round(float(deposit or pay_amount or 0), 2)
            elif pay_amount not in (None, ""):
                change = round(float(pay_amount), 2)
            elif str(pay_type or "").strip() in ("记账", "挂账", "赊账"):
                change = 0.0
            else:
                change = total
            acc_id = self.default_account_id(account_id) if change != 0 or account_id else (self.default_account_id(account_id) if biz not in ("purchase_order", "sale_order") else "")
        else:
            change = 0.0
            acc_id = ""

        stored_total = -abs(total) if neg_total else abs(total)
        stored_change = -abs(change) if neg_change else abs(change)
        pre = PREFIX_EXTENDED.get(sub_type, "BILL")
        if not number:
            try:
                j = self._req(f"/sequence/buildNumber?type={pre}")
                number = (j.get("data") or {}).get("defaultNumber")
            except Exception:
                number = None
        number = number or (pre + time.strftime("%Y%m%d%H%M%S") + f"{secrets.randbelow(1000):03d}")

        info = {
            "type": btype,
            "subType": sub_type,
            "defaultNumber": number,
            "operTime": oper_time or time.strftime("%Y-%m-%d %H:%M:%S"),
            "number": number,
            "accountId": acc_id,
            "accountIdList": "",
            "accountMoneyList": "",
            "changeAmount": stored_change,
            "discountLastMoney": abs(total) if biz not in ("other_in", "other_out", "allocation_out", "assemble", "disassemble") else 0,
            "totalPrice": stored_total,
            "payType": pay_type if has_acc else "",
            "remark": remark,
            "status": str(status),
        }
        if organ_id:
            info["organId"] = organ_id
        if link_number:
            info["linkNumber"] = link_number
        if link_apply:
            info["linkApply"] = link_apply
        if sales_man:
            info["salesMan"] = sales_man
        if biz in ("purchase_order", "sale_order") and deposit:
            info["deposit"] = abs(round(float(deposit), 2))
        if file_name:
            info["fileName"] = file_name
        info.pop("tenantId", None)

        res = self._req("/depotHead/addDepotHeadAndDetail", "POST", {
            "info": json.dumps(info, ensure_ascii=False),
            "rows": json.dumps(rows, ensure_ascii=False),
        })
        ok = res.get("code") == 200
        return {"ok": ok, "number": number, "total": total, "sub_type": sub_type,
                "raw": res, "message": "" if ok else str(res.get("data") or res)}

    def update_bill(self, head_id, info, rows):
        self.ensure_login()
        clean_info = {k: v for k, v in dict(info or {}).items() if k != "tenantId"}
        clean_info["id"] = int(head_id)
        res = self._req("/depotHead/updateDepotHeadAndDetail", "PUT", {
            "info": json.dumps(clean_info, ensure_ascii=False),
            "rows": json.dumps(list(rows or []), ensure_ascii=False),
        })
        ok = res.get("code") == 200
        return {"ok": ok, "id": head_id, "number": clean_info.get("number", ""),
                "raw": res, "message": "" if ok else str(res.get("data") or res)}

    def set_bill_status(self, ids, status):
        self.ensure_login()
        id_str = ",".join(str(x) for x in ids) if isinstance(ids, (list, tuple)) else str(ids)
        res = self._req("/depotHead/batchSetStatus", "POST", {
            "status": str(status),
            "ids": id_str,
        })
        ok = res.get("code") == 200
        return {"ok": ok, "ids": id_str, "status": str(status),
                "raw": res, "message": "" if ok else str(res.get("data") or res)}

    def delete_bill(self, head_id):
        self.ensure_login()
        res = self._req(f"/depotHead/delete?id={int(head_id)}", "DELETE")
        ok = res.get("code") == 200
        return {"ok": ok, "id": int(head_id), "raw": res,
                "message": "" if ok else str(res.get("data") or res)}

    def force_close_orders(self, ids, kind="sale"):
        self.ensure_login()
        id_str = ",".join(str(x) for x in ids) if isinstance(ids, (list, tuple)) else str(ids)
        path = "/depotHead/forceClosePurchaseBatch" if kind == "purchase" else "/depotHead/forceCloseBatch"
        res = self._req(path, "POST", {"ids": id_str})
        ok = res.get("code") == 200
        return {"ok": ok, "ids": id_str, "kind": kind, "raw": res,
                "message": "" if ok else str(res.get("data") or res)}

    def bill_detail_by_number(self, number):
        self.ensure_login()
        res = self._req(f"/depotHead/getDetailByNumber?number={urllib.parse.quote(str(number))}")
        if res.get("code") != 200 or not isinstance(res.get("data"), dict):
            return None
        head = res["data"]
        items = []
        if head.get("id"):
            try:
                det = self._req(f"/depotItem/getDetailList?headerId={int(head['id'])}&mpList=")
                items = ((det.get("data") or {}).get("rows") or []) if isinstance(det, dict) else []
            except Exception:
                items = []
        return {"head": head, "items": items}

    def create_financial(self, ftype, organ_id, rows, bill_no="", account_id=None,
                         hands_person_id=None, discount_money=0.0, remark="",
                         bill_time=None, status="0", file_name=""):
        """全量 6 类财务单创建：遵守付款行 eachAmount 传正数、转账双账户防重等源码规则。"""
        if ftype not in FINANCIAL_TYPES:
            raise ErpError(f"不支持的财务单类型：{ftype}")
        self.ensure_login()
        ptype, pre, _pt, neg = FINANCIAL_TYPES[ftype]
        acc_id = self.default_account_id(account_id) if ftype != "advance_in" else (account_id or "")
        clean_rows = []
        total_amt = 0.0
        for r in (rows or []):
            ea = abs(round(float(r.get("eachAmount") or 0), 2))
            if ea <= 0:
                raise ErpError("财务明细金额 eachAmount 必须大于 0")
            if ftype == "giro":
                to_acc = r.get("accountId")
                if not to_acc:
                    raise ErpError("转账单明细必须指定转入账户 accountId")
                if str(to_acc) == str(acc_id):
                    raise ErpError("转账单转出账户与转入账户不能相同")
            row_out = {"eachAmount": ea, "remark": str(r.get("remark") or remark or "")}
            for k in ("accountId", "inOutItemId", "billNumber", "billId", "needDebt", "finishDebt"):
                if r.get(k) not in (None, ""):
                    row_out[k] = r[k]
            clean_rows.append(row_out)
            total_amt += ea
        if not clean_rows:
            raise ErpError("财务单至少需要一行明细")

        total_amt = round(total_amt, 2)
        disc = abs(round(float(discount_money or 0), 2))
        change_amt = round(max(total_amt - disc, 0.0), 2) if ftype in ("money_in", "money_out") else total_amt
        stored_total = -total_amt if neg else total_amt
        stored_change = -change_amt if neg else change_amt

        if not bill_no:
            try:
                j = self._req(f"/sequence/buildNumber?type={pre}")
                bill_no = (j.get("data") or {}).get("defaultNumber")
            except Exception:
                bill_no = None
        bill_no = bill_no or (pre + time.strftime("%Y%m%d%H%M%S") + f"{secrets.randbelow(1000):03d}")

        info = {
            "type": ptype,
            "billTime": bill_time or time.strftime("%Y-%m-%d %H:%M:%S"),
            "billNo": bill_no,
            "changeAmount": stored_change,
            "totalPrice": stored_total,
            "remark": remark,
            "status": str(status),
        }
        if ftype != "giro" and organ_id:
            info["organId"] = organ_id
        if acc_id not in (None, ""):
            info["accountId"] = acc_id
        if hands_person_id:
            info["handsPersonId"] = int(hands_person_id)
        if disc > 0:
            info["discountMoney"] = disc
        if file_name:
            info["fileName"] = file_name
        info.pop("tenantId", None)

        res = self._req("/accountHead/addAccountHeadAndDetail", "POST", {
            "info": json.dumps(info, ensure_ascii=False),
            "rows": json.dumps(clean_rows, ensure_ascii=False),
        })
        ok = res.get("code") == 200
        return {"ok": ok, "number": bill_no, "amount": total_amt, "type": ptype,
                "raw": res, "message": "" if ok else str(res.get("data") or res)}

    def update_financial(self, head_id, info, rows):
        self.ensure_login()
        clean_info = {k: v for k, v in dict(info or {}).items() if k != "tenantId"}
        clean_info["id"] = int(head_id)
        res = self._req("/accountHead/updateAccountHeadAndDetail", "PUT", {
            "info": json.dumps(clean_info, ensure_ascii=False),
            "rows": json.dumps(list(rows or []), ensure_ascii=False),
        })
        ok = res.get("code") == 200
        return {"ok": ok, "id": head_id, "number": clean_info.get("billNo", ""),
                "raw": res, "message": "" if ok else str(res.get("data") or res)}

    def set_financial_status(self, ids, status):
        self.ensure_login()
        id_str = ",".join(str(x) for x in ids) if isinstance(ids, (list, tuple)) else str(ids)
        res = self._req("/accountHead/batchSetStatus", "POST", {
            "status": str(status),
            "ids": id_str,
        })
        ok = res.get("code") == 200
        return {"ok": ok, "ids": id_str, "status": str(status),
                "raw": res, "message": "" if ok else str(res.get("data") or res)}

    def delete_financial(self, head_id):
        self.ensure_login()
        res = self._req(f"/accountHead/delete?id={int(head_id)}", "DELETE")
        ok = res.get("code") == 200
        return {"ok": ok, "id": int(head_id), "raw": res,
                "message": "" if ok else str(res.get("data") or res)}

    def financial_detail_by_number(self, bill_no):
        self.ensure_login()
        res = self._req(f"/accountHead/getDetailByNumber?billNo={urllib.parse.quote(str(bill_no))}")
        if res.get("code") != 200 or not isinstance(res.get("data"), dict):
            return None
        head = res["data"]
        items = []
        if head.get("id"):
            try:
                det = self._req(f"/accountItem/getDetailList?headerId={int(head['id'])}")
                items = ((det.get("data") or {}).get("rows") or []) if isinstance(det, dict) else []
            except Exception:
                items = []
        return {"head": head, "items": items}

    _MASTER_ENTITY_PREFIX = {
        "material": "/material",
        "supplier": "/supplier",
        "depot": "/depot",
        "account": "/account",
        "person": "/person",
        "in_out_item": "/inOutItem",
        "unit": "/unit",
        "category": "/materialCategory",
    }

    def master_get(self, entity, record_id):
        prefix = self._MASTER_ENTITY_PREFIX.get(entity)
        if not prefix:
            raise ErpError(f"不支持的主数据实体：{entity}")
        self.ensure_login()
        res = self._req(f"{prefix}/info?id={int(record_id)}")
        if res.get("code") == 200 and isinstance(res.get("data"), dict):
            return res["data"].get("info") or res["data"]
        return None

    def master_create(self, entity, body):
        prefix = self._MASTER_ENTITY_PREFIX.get(entity)
        if not prefix:
            raise ErpError(f"不支持的主数据实体：{entity}")
        self.ensure_login()
        payload = {k: v for k, v in dict(body or {}).items() if k != "tenantId"}
        if entity == "material" and not payload.get("meList"):
            bc = f"BC{int(time.time() * 1000) % 10000000}"
            payload["meList"] = [{
                "barCode": bc, "commodityUnit": payload.get("unit") or "个",
                "purchaseDecimal": str(payload.get("purchaseDecimal") or 0),
                "commodityDecimal": str(payload.get("commodityDecimal") or 0),
                "wholesaleDecimal": str(payload.get("wholesaleDecimal") or 0),
                "lowDecimal": str(payload.get("lowDecimal") or 0),
                "defaultFlag": "1",
            }]
        res = self._req(f"{prefix}/add", "POST", payload)
        ok = res.get("code") == 200
        if ok:
            self.invalidate(prefix)
        return {"ok": ok, "entity": entity, "raw": res,
                "message": "" if ok else str(res.get("data") or res)}

    def master_update(self, entity, body):
        prefix = self._MASTER_ENTITY_PREFIX.get(entity)
        if not prefix:
            raise ErpError(f"不支持的主数据实体：{entity}")
        self.ensure_login()
        payload = {k: v for k, v in dict(body or {}).items() if k != "tenantId"}
        if not payload.get("id"):
            raise ErpError("修改主数据必须携带 id")
        res = self._req(f"{prefix}/update", "PUT", payload)
        ok = res.get("code") == 200
        if ok:
            self.invalidate(prefix)
        return {"ok": ok, "entity": entity, "id": payload.get("id"), "raw": res,
                "message": "" if ok else str(res.get("data") or res)}

    def master_set_status(self, entity, ids, enabled):
        prefix = self._MASTER_ENTITY_PREFIX.get(entity)
        if not prefix or entity == "category":
            raise ErpError(f"实体 {entity} 不支持启用/停用")
        self.ensure_login()
        id_str = ",".join(str(x) for x in ids) if isinstance(ids, (list, tuple)) else str(ids)
        res = self._req(f"{prefix}/batchSetStatus", "POST", {
            "status": bool(enabled),
            "ids": id_str,
        })
        ok = res.get("code") == 200
        if ok:
            self.invalidate(prefix)
        return {"ok": ok, "entity": entity, "ids": id_str, "enabled": bool(enabled),
                "raw": res, "message": "" if ok else str(res.get("data") or res)}

    def send_msg(self, title, content, msg_type="系统消息", user_id=None):
        self.ensure_login()
        body = {
            "msgTitle": str(title or "通知")[:100],
            "msgContent": str(content or "")[:500],
            "type": str(msg_type or "系统消息"),
            "status": "1",
        }
        if user_id:
            body["userId"] = int(user_id)
        res = self._req("/msg/add", "POST", body)
        ok = res.get("code") == 200
        return {"ok": ok, "raw": res, "message": "" if ok else str(res.get("data") or res)}

    # ---------- 单据查询 ----------
    def bills(self, btype=None, sub_type=None, page_size=50, **extra):
        """查单据。
        ⚠️ subType 必传！后端 getBillCategory() 对 subType 直接 .equals()，
        为 null 时抛 NullPointerException → 返回 code:300 数据查询异常。
        不指定 sub_type 时自动遍历该 type 下所有子类型（并行请求）。
        ⚠️ 规模边界（stress_scale P4，2026-11-09 实测）：/depotHead/list 带
        search 时 currentPage/pageNo 翻页均不可靠（page2 空/重复）+ 时间窗
        二分 sweep 也未收敛——单类超 200 张时本查询只覆盖最新一页，欠款合计
        会漏老账（open item，见 eval/results/stress_*.md）。"""
        search = dict(extra)
        if btype:
            search["type"] = btype
        if sub_type:
            search["subType"] = sub_type
            return self.list("/depotHead/list", search, page_size=page_size, use_cache=False)
        # 未指定 subType：并行遍历全部子类型合并
        subs = SUB_TYPES_OF.get(btype) if btype else ALL_SUB_TYPES
        results = parallel([
            lambda st=st: self.list("/depotHead/list", dict(search, subType=st),
                                    page_size=page_size, use_cache=False)
            for st in (subs or ALL_SUB_TYPES)
        ])
        out = []
        for rows in results:
            if rows:
                out.extend(rows)
        return out

    def all_bills(self, page_size=200, **extra):
        """全部单据（并行遍历所有 type/subType 组合）。规模边界同 bills()。"""
        results = parallel([
            lambda st=st: self.list("/depotHead/list", dict(extra, subType=st),
                                    page_size=page_size, use_cache=False)
            for st in ALL_SUB_TYPES
        ], workers=8)
        out = []
        for rows in results:
            if rows:
                out.extend(rows)
        seen, uniq = set(), []
        for b in out:
            if b.get("id") not in seen:
                seen.add(b.get("id"))
                uniq.append(b)
        return uniq

    # ---------- 附件上传（对应原版 /systemConfig/upload） ----------
    def upload_file(self, file_path, biz="bill"):
        """上传单据附件到 ERP。file_path 为本地文件路径。
        返回 ERP 保存的相对路径（如 "bill/xxx.jpg"），失败抛 ErpError。
        原版限制：biz ∈ {bill, financial, material}，单单据最多 4 份。
        """
        self.ensure_login()
        import os
        if not os.path.isfile(file_path):
            raise ErpError(f"附件不存在：{file_path}")
        url = f"{self.base}/systemConfig/upload?biz={biz}"
        boundary = "----jshERPboundary%d" % int(time.time() * 1000)
        fname = os.path.basename(file_path)
        # 文件名转 ASCII 安全（保留中文需用 RFC5987，这里用简单 filename*）
        from urllib.parse import quote
        safe_name = quote(fname)
        body = []
        body.append(("--" + boundary).encode())
        body.append(('Content-Disposition: form-data; name="file"; '
                     'filename="%s"; filename*=UTF-8\'\'%s' % (fname, safe_name)).encode("utf-8"))
        body.append(b"Content-Type: application/octet-stream")
        body.append(b"")
        with open(file_path, "rb") as f:
            body.append(f.read())
        body.append(("--" + boundary + "--").encode())
        body.append(b"")
        data = b"\r\n".join(body)
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "X-Access-Token": self.token or "",
        })
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
        except Exception as e:
            raise ErpError(f"附件上传失败：{e}")
        try:
            j = json.loads(raw)
        except Exception:
            raise ErpError(f"附件上传返回异常：{raw[:200]}")
        if j.get("code") == 200 and j.get("data"):
            return j["data"]
        raise ErpError(f"附件上传失败：{j.get('data') or j}")

    def official_report(self, report_key, begin_date="", end_date="", depot="", party="", material="", page_size=50):
        """调用 jshERP 官方 14 张报表 REST 接口，返回统一 {ok, report_key, title, total, rows, summary}。"""
        if report_key not in OFFICIAL_REPORTS:
            return {"ok": False, "error": f"不支持的官方报表：{report_key}"}
        self.ensure_login()
        title, path, fixed = OFFICIAL_REPORTS[report_key]
        now_y = time.strftime("%Y")
        bdate = str(begin_date or f"{now_y}-01-01").strip()
        edate = str(end_date or time.strftime("%Y-%m-%d")).strip()
        if len(bdate) == 10:
            btime = bdate + " 00:00:00"
        else:
            btime = bdate
        if len(edate) == 10:
            etime = edate + " 23:59:59"
        else:
            etime = edate

        depot_id = ""
        if depot:
            drow, dkind = self.find_depot(depot)
            if drow and drow.get("id"):
                depot_id = str(drow["id"])
            else:
                all_deps = self.depots() or []
                cands = self._ranked_candidates(all_deps, "name", depot, n=5)
                if dkind == "ambiguous":
                    msg = f"仓库「{depot}」匹配到多个档案，请指定更精确的仓库名"
                else:
                    msg = f"未找到仓库「{depot}」，已阻止回退为全仓汇总"
                if cands:
                    msg += f"（候选：{'、'.join(cands)}）"
                return {"ok": False, "error": msg, "candidates": cands}
        organ_id = ""
        if party:
            matched_parties = []
            ambiguous_party = False
            for pt in ("客户", "供应商", "会员"):
                prow, pkind = self.find_party(party, pt)
                if pkind == "ambiguous":
                    ambiguous_party = True
                elif prow and prow.get("id"):
                    matched_parties.append((prow, pt))
            if ambiguous_party or len(matched_parties) > 1:
                cands = []
                for pt in ("客户", "供应商", "会员"):
                    for c in self.party_candidates(party, pt, n=3):
                        if c not in cands:
                            cands.append(c)
                msg = f"往来单位「{party}」匹配到多个档案，请指定更精确的名称"
                if cands:
                    msg += f"（候选：{'、'.join(cands[:5])}）"
                return {"ok": False, "error": msg, "candidates": cands[:5]}
            if len(matched_parties) == 1:
                organ_id = str(matched_parties[0][0]["id"])
            else:
                cands = []
                for pt in ("客户", "供应商", "会员"):
                    for c in self.party_candidates(party, pt, n=3):
                        if c not in cands:
                            cands.append(c)
                msg = f"未找到往来单位「{party}」，已阻止回退为全公司汇总"
                if cands:
                    msg += f"（候选：{'、'.join(cands[:5])}）"
                return {"ok": False, "error": msg, "candidates": cands[:5]}

        ps = min(max(int(page_size or 50), 1), 100)
        if report_key == "account_balance_report":
            params = {"name": str(material or party or ""), "serialNo": ""}
        else:
            params = {"currentPage": 1, "pageSize": ps}
            params.update(fixed)
            if report_key in ("buy_in", "sale_out", "retail_out", "in_out_stock"):
                params["beginTime"] = btime
                params["endTime"] = etime
                params["materialParam"] = str(material or "")
                if depot_id:
                    params["depotIds" if report_key == "in_out_stock" else "depotId"] = depot_id
                if organ_id and report_key != "in_out_stock":
                    params["organId"] = organ_id
            elif report_key in ("customer_statement", "supplier_statement"):
                params["beginTime"] = btime
                params["endTime"] = etime
                if organ_id:
                    params["organId"] = organ_id
            elif report_key in ("in_detail", "out_detail", "allocation_detail"):
                params["number"] = ""
                params["materialParam"] = str(material or "")
                params["beginTime"] = btime
                params["endTime"] = etime
                params["remark"] = ""
                if depot_id:
                    params["depotId"] = depot_id
                if organ_id and report_key != "allocation_detail":
                    params["organId"] = organ_id
            elif report_key in ("in_summary", "out_summary"):
                params["materialParam"] = str(material or "")
                params["beginTime"] = btime
                params["endTime"] = etime
                if depot_id:
                    params["depotId"] = depot_id
                if organ_id:
                    params["organId"] = organ_id
            elif report_key == "material_stock":
                params["materialParam"] = str(material or "")
                if depot_id:
                    params["depotIds"] = depot_id
            elif report_key == "stock_warning":
                params["materialParam"] = str(material or "")
                if depot_id:
                    params["depotId"] = depot_id
                # K6：DepotItemController.findStockWarningCount 第 911 行直接执行
                # `mpList.split(",")` 且未判空，不传该参数会触发服务端 NPE（code=500
                # 「获取数据失败」，v3_92 实盘失败根因）。显式传空串根治。
                params["mpList"] = ""

        qs = urllib.parse.urlencode(params)
        j = self._req(f"{path}?{qs}")
        if not isinstance(j, dict):
            return {"ok": False, "error": "报表返回异常"}
        if j.get("code") not in (200, None):
            return {"ok": False, "error": str(j.get("data") or j.get("msg") or j)[:180]}
        data = j.get("data")
        if isinstance(data, dict):
            rows = data.get("rows") or data.get("list") or []
            total = data.get("total", len(rows))
            summary = {k: v for k, v in data.items() if k not in ("rows", "list") and not isinstance(v, (list, dict))}
        elif isinstance(data, list):
            rows = data
            total = len(rows)
            summary = {}
        else:
            rows = j.get("rows") or []
            total = j.get("total", len(rows))
            summary = {}
        return {
            "ok": True,
            "report_key": report_key,
            "title": title,
            "total": int(total or 0),
            "rows": list(rows)[:50],
            "summary": summary,
        }


_client = None


def get_client(force=False):
    """全局单例，从 config.py 读连接信息。"""
    global _client
    from . import config as cfgmod
    c = cfgmod.load()["erp"]
    if (force or _client is None or _client.base != c["base"].rstrip("/")
            or _client.user != c["user"] or _client.password != c["pass"]):
        _client = JshERP(c["base"], c["user"], c["pass"])
        _client.login()
    return _client
