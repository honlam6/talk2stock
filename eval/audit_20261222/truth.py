#!/usr/bin/env python3
"""独立真值 Oracle（不导入 app 任何业务模块）。

- 直连本地 Docker MySQL（docker exec erp-mysql mysql，只读 SELECT）计算业务真值；
- 官方统计口径直接调用 jshERP REST 只读接口（独立登录，不经过应用封装）；
- 所有真值在运行时现算，不写死数字，数据种子更换后仍有效。
"""
import hashlib
import json
import os
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TENANT_ID = 63
MYSQL_CONTAINER = "erp-mysql"
MYSQL_DB = "jsh_erp"


def _f(v, nd=2):
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return 0.0


def _like(s):
    return "%" + str(s).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _sql_rows(sql):
    cmd = ["docker", "exec", MYSQL_CONTAINER, "mysql",
           "--default-character-set=utf8mb4", "--batch", "--raw",
           "-uroot", "-p123456", MYSQL_DB, "-e", sql]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError("truth SQL 失败: %s" % (p.stderr or p.stdout)[:400])
    out = p.stdout
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if not lines:
        return []
    hdr = lines[0].split("\t")
    rows = []
    for ln in lines[1:]:
        vals = ln.split("\t")
        if len(vals) < len(hdr):
            vals += [""] * (len(hdr) - len(vals))
        rows.append(dict(zip(hdr, vals)))
    return rows


def _load_erp_conf():
    base = "http://localhost:9999/jshERP-boot"
    user = "jsh"
    pwd = ""
    try:
        c = json.load(open(os.path.join(ROOT, "app", "config.json"), encoding="utf-8"))
        e = c.get("erp") or {}
        base = e.get("base") or base
        user = e.get("user") or user
        pwd = e.get("pass") or pwd
    except Exception:
        pass
    if not pwd:
        try:
            for ln in open(os.path.join(ROOT, "app", ".env"), encoding="utf-8"):
                if ln.strip().startswith("T2S_ERP_PASS="):
                    pwd = ln.split("=", 1)[1].strip()
        except Exception:
            pass
    return base.rstrip("/"), user, pwd


class Truth(object):
    def __init__(self, tenant_id=TENANT_ID):
        self.tenant_id = tenant_id
        self._tok = None
        self._base, self._user, self._pwd = _load_erp_conf()

    # ---------- 基础 ----------
    def q(self, sql):
        return _sql_rows(sql)

    def one(self, sql):
        rows = self.q(sql)
        return rows[0] if rows else {}

    def now(self):
        return datetime.now()

    def today_str(self):
        return self.now().strftime("%Y-%m-%d")

    def month_str(self):
        return self.now().strftime("%Y-%m")

    def month_range(self, offset=0):
        now = self.now()
        y, m = now.year, now.month + offset
        while m <= 0:
            m += 12
            y -= 1
        while m > 12:
            m -= 12
            y += 1
        start = date(y, m, 1)
        end = (date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)) - timedelta(days=1)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

    def day_range(self, offset=0):
        d = (self.now() + timedelta(days=offset)).strftime("%Y-%m-%d")
        return d, d

    # ---------- 官方 REST ----------
    def _login(self):
        if self._tok:
            return self._tok
        pwd = hashlib.md5(self._pwd.encode()).hexdigest()
        req = urllib.request.Request(
            self._base + "/user/login",
            data=json.dumps({"loginName": self._user, "password": pwd}).encode(),
            headers={"Content-Type": "application/json"})
        j = json.load(urllib.request.urlopen(req, timeout=15))
        tok = (j.get("data") or {}).get("token")
        if not tok:
            raise RuntimeError("truth ERP 登录失败: %s" % j)
        self._tok = tok
        return tok

    def official(self, path, params):
        tok = self._login()
        url = self._base + path + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"X-Access-Token": tok})
        j = json.load(urllib.request.urlopen(req, timeout=20))
        if j.get("code") == 510:
            self._tok = None
            tok = self._login()
            req = urllib.request.Request(url, headers={"X-Access-Token": tok})
            j = json.load(urllib.request.urlopen(req, timeout=20))
        return j.get("data") if j.get("code") == 200 else {}

    # ---------- jshERP 口径 ----------
    def force_approval(self):
        r = self.one("SELECT force_approval_flag FROM jsh_system_config "
                     "WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id=%d LIMIT 1" % self.tenant_id)
        return str(r.get("force_approval_flag") or "0") == "1"

    def _posted(self, alias="h"):
        w = ["IFNULL(%s.delete_flag,'0')!='1'" % alias,
             "%s.tenant_id=%d" % (alias, self.tenant_id)]
        if self.force_approval():
            w.append("%s.status IN ('1','2','3')" % alias)
        return " AND ".join(w)

    @staticmethod
    def _gross(alias="h"):
        return ("CASE WHEN {a}.discount_last_money IS NOT NULL AND {a}.discount_last_money != 0 "
                "THEN ABS({a}.discount_last_money) ELSE ABS(IFNULL({a}.total_price,0)) END").format(a=alias)

    def _settled_subquery(self):
        return ("SELECT ai.bill_id, SUM(ABS(IFNULL(ai.each_amount,0))) AS settled "
                "FROM jsh_account_item ai JOIN jsh_account_head ah ON ah.id=ai.header_id "
                "WHERE ai.bill_id IS NOT NULL AND IFNULL(ai.delete_flag,'0')!='1' "
                "AND IFNULL(ah.delete_flag,'0')!='1' AND ah.status='1' "
                "AND ah.tenant_id=%d GROUP BY ai.bill_id" % self.tenant_id)

    def _bill_where(self, begin=None, end=None, status=None, btype=None, sub_type=None):
        w = [self._posted("h")]
        if begin:
            w.append("h.oper_time >= '%s 00:00:00'" % begin)
        if end:
            w.append("h.oper_time <= '%s 23:59:59'" % end)
        if status is not None:
            w.append("h.status='%s'" % status)
        if btype:
            w.append("h.type='%s'" % btype)
        if sub_type:
            w.append("h.sub_type='%s'" % sub_type)
        return " AND ".join(w)

    # ---------- 主数据 ----------
    def materials(self, keyword=None):
        sql = ("SELECT id, name, model, unit FROM jsh_material "
               "WHERE delete_flag='0' AND tenant_id=%d" % self.tenant_id)
        if keyword:
            sql += " AND (name LIKE '%s' OR model LIKE '%s')" % (_like(keyword), _like(keyword))
        return [{"id": int(r["id"]), "name": r["name"], "model": r.get("model") or "",
                 "unit": r.get("unit") or ""} for r in self.q(sql + " ORDER BY id")]

    def material_by_name_model(self, name, model):
        for m in self.materials():
            if m["name"] == name and m["model"] == model:
                return m
        return None

    def ambiguous_material_names(self):
        rows = self.q("SELECT name, COUNT(*) n FROM jsh_material WHERE delete_flag='0' "
                      "AND tenant_id=%d GROUP BY name HAVING n>1" % self.tenant_id)
        return [r["name"] for r in rows]

    def depots(self):
        return [{"id": int(r["id"]), "name": r["name"]} for r in self.q(
            "SELECT id, name FROM jsh_depot WHERE delete_flag='0' AND tenant_id=%d ORDER BY id"
            % self.tenant_id)]

    def parties(self, ptype=None, keyword=None):
        sql = ("SELECT id, supplier, type FROM jsh_supplier "
               "WHERE delete_flag='0' AND tenant_id=%d" % self.tenant_id)
        if ptype:
            sql += " AND type='%s'" % ptype
        if keyword:
            sql += " AND supplier LIKE '%s'" % _like(keyword)
        return [{"id": int(r["id"]), "name": r["supplier"], "type": r["type"]}
                for r in self.q(sql + " ORDER BY id")]

    def accounts(self):
        return [{"id": int(r["id"]), "name": r["name"], "initial": _f(r["initial_amount"])}
                for r in self.q("SELECT id, name, initial_amount FROM jsh_account "
                                "WHERE delete_flag='0' AND tenant_id=%d ORDER BY id" % self.tenant_id)]

    def master_count(self, entity):
        t = self.tenant_id
        if entity in ("供应商", "客户", "会员"):
            return int(self.one("SELECT COUNT(*) n FROM jsh_supplier WHERE delete_flag='0' "
                                "AND tenant_id=%d AND type='%s'" % (t, entity))["n"])
        if entity == "商品":
            return int(self.one("SELECT COUNT(*) n FROM jsh_material WHERE delete_flag='0' "
                                "AND tenant_id=%d" % t)["n"])
        if entity == "仓库":
            return int(self.one("SELECT COUNT(*) n FROM jsh_depot WHERE delete_flag='0' "
                                "AND tenant_id=%d" % t)["n"])
        if entity == "账户":
            return int(self.one("SELECT COUNT(*) n FROM jsh_account WHERE delete_flag='0' "
                                "AND tenant_id=%d" % t)["n"])
        if entity == "部门":
            return int(self.one("SELECT COUNT(*) n FROM jsh_organization WHERE delete_flag='0' "
                                "AND tenant_id=%d" % t)["n"])
        raise ValueError(entity)

    # ---------- 库存 ----------
    def stock_rows(self, material=None, depot=None):
        sql = ("SELECT m.id mid, m.name mname, m.model, m.unit, d.id did, d.name dname, "
               "s.current_number n, s.current_unit_price p "
               "FROM jsh_material_current_stock s "
               "JOIN jsh_material m ON m.id=s.material_id "
               "JOIN jsh_depot d ON d.id=s.depot_id "
               "WHERE s.delete_flag='0' AND s.tenant_id=%d" % self.tenant_id)
        if material:
            sql += " AND (m.name LIKE '%s' OR m.model LIKE '%s')" % (_like(material), _like(material))
        if depot:
            sql += " AND d.name LIKE '%s'" % _like(depot)
        return [{"material": r["mname"], "model": r.get("model") or "", "unit": r.get("unit") or "",
                 "depot": r["dname"], "qty": _f(r["n"]), "unit_price": _f(r["p"])}
                for r in self.q(sql + " ORDER BY m.name, m.model, d.name")]

    def stock_total(self, material, model=None):
        rows = self.stock_rows(material=material)
        if model:
            rows = [r for r in rows if r.get("model") == model]
        return _f(sum(r["qty"] for r in rows))

    def stock_by_depot(self, material, model=None):
        out = {}
        rows = self.stock_rows(material=material)
        if model:
            rows = [r for r in rows if r.get("model") == model]
        for r in rows:
            out[r["depot"]] = _f(out.get(r["depot"], 0) + r["qty"])
        return out

    def stock_value(self):
        off = self.official("/depotItem/getInOutStockCountMoney", {
            "beginTime": "2000-01-01 00:00:00",
            "endTime": self.today_str() + " 23:59:59",
            "materialParam": "", "depotId": ""})
        return {"total_value": _f(off.get("totalCount")),
                "total_stock": _f(off.get("totalStock")),
                "sql_snapshot": _f(sum(r["qty"] * r["unit_price"] for r in self.stock_rows()))}

    def zero_stock_materials(self):
        rows = self.q("SELECT m.name, m.model FROM jsh_material m WHERE m.delete_flag='0' "
                      "AND m.tenant_id=%d AND NOT EXISTS (SELECT 1 FROM jsh_material_current_stock s "
                      "WHERE s.material_id=m.id AND s.delete_flag='0' AND s.current_number<>0)"
                      % self.tenant_id)
        return [{"name": r["name"], "model": r.get("model") or ""} for r in rows]

    def low_safe_rows(self):
        rows = self.q("SELECT m.name mname, m.model, d.name dname, i.low_safe_stock low "
                      "FROM jsh_material_initial_stock i "
                      "JOIN jsh_material m ON m.id=i.material_id "
                      "JOIN jsh_depot d ON d.id=i.depot_id "
                      "WHERE i.delete_flag='0' AND i.tenant_id=%d AND i.low_safe_stock>0"
                      % self.tenant_id)
        return [{"material": r["mname"], "model": r.get("model") or "",
                 "depot": r["dname"], "low_safe": _f(r["low"])} for r in rows]

    def low_stock_items(self):
        """低于安全线的分仓记录（当前库存 < low_safe，且安全线 > 0）。"""
        out = []
        for ls in self.low_safe_rows():
            cur = 0.0
            for r in self.stock_rows(material=ls["material"]):
                if r["depot"] == ls["depot"] and r["model"] == ls["model"]:
                    cur += r["qty"]
            if cur < ls["low_safe"]:
                out.append({"material": ls["material"], "model": ls["model"],
                            "depot": ls["depot"], "qty": _f(cur),
                            "low_safe": ls["low_safe"],
                            "gap": _f(ls["low_safe"] - cur)})
        return out

    def stock_over(self, qty=0):
        return [r for r in self.stock_rows() if r["qty"] > float(qty)]

    # ---------- 单据 / 金额 ----------
    def _range_params(self, begin, end):
        b = begin or "2000-01-01"
        e = end or self.today_str()
        return {"beginTime": b + " 00:00:00", "endTime": e + " 23:59:59",
                "currentPage": 1, "pageSize": 1, "materialParam": "", "organId": ""}

    def sales(self, begin=None, end=None, status=None):
        w = self._bill_where(begin, end, status, btype="出库", sub_type="销售")
        sql = self.one("SELECT COUNT(*) n, COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                       % (self._gross("h"), w))
        ret_w = self._bill_where(begin, end, status, btype="入库", sub_type="销售退货")
        ret = self.one("SELECT COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                       % (self._gross("h"), ret_w))
        off = self.official("/depotItem/saleOut", self._range_params(begin, end))
        gross, ret_amt = _f(sql["amt"]), _f(ret["amt"])
        return {"count": int(sql["n"]), "amount": _f(off.get("realityPriceTotal")),
                "sql_gross": gross, "sql_net": _f(gross - ret_amt),
                "return_amount": ret_amt, "official_rows": int(off.get("total") or 0)}

    def purchases(self, begin=None, end=None, status=None):
        w = self._bill_where(begin, end, status, btype="入库", sub_type="采购")
        sql = self.one("SELECT COUNT(*) n, COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                       % (self._gross("h"), w))
        ret_w = self._bill_where(begin, end, status, btype="出库", sub_type="采购退货")
        ret = self.one("SELECT COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                       % (self._gross("h"), ret_w))
        off = self.official("/depotItem/buyIn", self._range_params(begin, end))
        gross, ret_amt = _f(sql["amt"]), _f(ret["amt"])
        return {"count": int(sql["n"]), "amount": _f(off.get("realityPriceTotal")),
                "sql_gross": gross, "sql_net": _f(gross - ret_amt),
                "return_amount": ret_amt, "official_rows": int(off.get("total") or 0)}

    def sales_returns(self, begin=None, end=None):
        w = self._bill_where(begin, end, None, btype="入库", sub_type="销售退货")
        r = self.one("SELECT COUNT(*) n, COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                     % (self._gross("h"), w))
        return {"count": int(r["n"]), "amount": _f(r["amt"])}

    def purchase_returns(self, begin=None, end=None):
        w = self._bill_where(begin, end, None, btype="出库", sub_type="采购退货")
        r = self.one("SELECT COUNT(*) n, COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                     % (self._gross("h"), w))
        return {"count": int(r["n"]), "amount": _f(r["amt"])}

    def bill_count(self, begin=None, end=None, status=None, btype=None, sub_type=None):
        w = self._bill_where(begin, end, status, btype, sub_type)
        return int(self.one("SELECT COUNT(*) n FROM jsh_depot_head h WHERE " + w)["n"])

    def bills(self, party=None, material=None, begin=None, end=None, status=None,
              btype=None, sub_type=None, limit=200):
        w = self._bill_where(begin, end, status, btype, sub_type)
        sql = ("SELECT h.id, h.number, h.type, h.sub_type, h.status, h.oper_time, "
               "h.total_price, h.change_amount, s.supplier party, s.type party_type "
               "FROM jsh_depot_head h LEFT JOIN jsh_supplier s ON s.id=h.organ_id WHERE " + w)
        if party:
            sql += " AND s.supplier LIKE '%s'" % _like(party)
        if material:
            sql += (" AND EXISTS (SELECT 1 FROM jsh_depot_item di JOIN jsh_material m "
                    "ON m.id=di.material_id WHERE di.header_id=h.id AND di.delete_flag='0' "
                    "AND (m.name LIKE '%s' OR m.model LIKE '%s'))" % (_like(material), _like(material)))
        sql += " ORDER BY h.oper_time DESC, h.id DESC LIMIT %d" % int(limit)
        return [{"number": r["number"], "type": r["type"], "sub_type": r["sub_type"],
                 "status": r["status"], "oper_time": r["oper_time"],
                 "amount": _f(r["total_price"]), "paid": _f(r["change_amount"]),
                 "party": r.get("party") or "", "party_type": r.get("party_type") or ""}
                for r in self.q(sql)]

    def recent_bills(self, limit=12):
        return self.bills(limit=limit)

    def bill_detail(self, number):
        head = self.one("SELECT h.*, s.supplier party, s.type party_type FROM jsh_depot_head h "
                        "LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
                        "WHERE h.delete_flag='0' AND h.number='%s'" % str(number).replace("'", ""))
        if not head:
            return {}
        items = self.q("SELECT di.*, m.name mname, m.model, m.unit, d.name dname "
                       "FROM jsh_depot_item di JOIN jsh_material m ON m.id=di.material_id "
                       "LEFT JOIN jsh_depot d ON d.id=di.depot_id "
                       "WHERE di.header_id=%s AND di.delete_flag='0' ORDER BY di.id" % int(head["id"]))
        return {
            "number": head["number"], "type": head["type"], "sub_type": head["sub_type"],
            "status": head["status"], "oper_time": head["oper_time"],
            "party": head.get("party") or "", "party_type": head.get("party_type") or "",
            "amount": _f(head["total_price"]), "amount_abs": abs(_f(head["total_price"])),
            "paid": _f(head["change_amount"]), "remark": head.get("remark") or "",
            "items": [{"material": r["mname"], "model": r.get("model") or "",
                       "unit": r.get("unit") or "", "depot": r.get("dname") or "",
                       "qty": _f(r["oper_number"]), "price": _f(r["unit_price"]),
                       "amount": _f(r["all_price"])} for r in items],
        }

    def bills_over_amount(self, amount=0, limit=50):
        w = self._bill_where()
        sql = ("SELECT h.number, h.type, h.sub_type, h.status, h.oper_time, h.total_price, "
               "s.supplier party FROM jsh_depot_head h LEFT JOIN jsh_supplier s "
               "ON s.id=h.organ_id WHERE %s AND %s > %s ORDER BY %s DESC LIMIT %d"
               % (w, self._gross("h"), float(amount), self._gross("h"), int(limit)))
        return [{"number": r["number"], "type": r["type"], "sub_type": r["sub_type"],
                 "status": r["status"], "oper_time": r["oper_time"],
                 "amount": _f(r["total_price"]), "party": r.get("party") or ""}
                for r in self.q(sql)]

    def material_sold_qty(self, material, begin=None, end=None, net=False):
        w = self._bill_where(begin, end, None, btype="出库", sub_type="销售")
        r = self.one("SELECT COALESCE(SUM(IFNULL(di.basic_number,di.oper_number)),0) qty, "
                     "COUNT(DISTINCT h.id) bills FROM jsh_depot_item di "
                     "JOIN jsh_depot_head h ON h.id=di.header_id "
                     "JOIN jsh_material m ON m.id=di.material_id WHERE di.delete_flag='0' AND "
                     + w + " AND (m.name LIKE '%s' OR m.model LIKE '%s')"
                     % (_like(material), _like(material)))
        out = {"qty": _f(r["qty"]), "bills": int(r["bills"])}
        if net:
            w2 = self._bill_where(begin, end, None, btype="入库", sub_type="销售退货")
            r2 = self.one("SELECT COALESCE(SUM(IFNULL(di.basic_number,di.oper_number)),0) qty "
                          "FROM jsh_depot_item di JOIN jsh_depot_head h ON h.id=di.header_id "
                          "JOIN jsh_material m ON m.id=di.material_id WHERE di.delete_flag='0' AND "
                          + w2 + " AND (m.name LIKE '%s' OR m.model LIKE '%s')"
                          % (_like(material), _like(material)))
            out["return_qty"] = _f(r2["qty"])
            out["net_qty"] = _f(out["qty"] - out["return_qty"])
        return out

    # ---------- 财务 ----------
    def debts(self):
        sql = (
            "SELECT s.supplier party, h.sub_type, COUNT(*) n, "
            "COALESCE(SUM(GREATEST(({gross} + IFNULL(h.other_money,0) - IFNULL(h.deposit,0) "
            "- ABS(IFNULL(h.change_amount,0)) - IFNULL(fin.settled,0)), 0)),0) unpaid "
            "FROM jsh_depot_head h JOIN jsh_supplier s ON s.id=h.organ_id "
            "LEFT JOIN ({fin}) fin ON fin.bill_id=h.id "
            "WHERE {posted} AND h.sub_type IN ('采购','销售','零售') "
            "GROUP BY s.supplier, h.sub_type"
        ).format(gross=self._gross("h"), fin=self._settled_subquery(), posted=self._posted("h"))
        receivable, payable = {}, {}
        for r in self.q(sql):
            amt = _f(r["unpaid"])
            if amt <= 0.005:
                continue
            if r["sub_type"] in ("销售", "零售"):
                receivable[r["party"]] = _f(receivable.get(r["party"], 0) + amt)
            elif r["sub_type"] == "采购":
                payable[r["party"]] = _f(payable.get(r["party"], 0) + amt)
        return {
            "receivable": receivable, "payable": payable,
            "total_receivable": _f(sum(receivable.values())),
            "total_payable": _f(sum(payable.values())),
        }

    def unpaid_bills(self, limit=200):
        sql = (
            "SELECT h.number, h.sub_type, s.supplier party, {gross} AS gross, "
            "ABS(IFNULL(h.change_amount,0)) AS paid, IFNULL(fin.settled,0) AS settled, "
            "GREATEST(({gross} + IFNULL(h.other_money,0) - IFNULL(h.deposit,0) "
            "- ABS(IFNULL(h.change_amount,0)) - IFNULL(fin.settled,0)), 0) AS unpaid "
            "FROM jsh_depot_head h JOIN jsh_supplier s ON s.id=h.organ_id "
            "LEFT JOIN ({fin}) fin ON fin.bill_id=h.id "
            "WHERE {posted} AND h.sub_type IN ('采购','销售','零售') "
            "HAVING unpaid > 0.005 ORDER BY unpaid DESC LIMIT {lim}"
        ).format(gross=self._gross("h"), fin=self._settled_subquery(),
                 posted=self._posted("h"), lim=int(limit))
        return [{"number": r["number"], "sub_type": r["sub_type"], "party": r["party"],
                 "gross": _f(r["gross"]), "paid": _f(r["paid"]),
                 "settled": _f(r["settled"]), "unpaid": _f(r["unpaid"])} for r in self.q(sql)]

    def account_balance(self):
        t = self.tenant_id
        accs = {int(r["id"]): {"account": r["name"], "initial": _f(r["initial_amount"]), "flow": 0.0}
                for r in self.q("SELECT id, name, initial_amount FROM jsh_account "
                                "WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id=%d" % t)}
        out_subs = ("采购", "销售退货", "零售退货", "采购订单")
        in_subs = ("销售", "零售", "采购退货", "销售订单")
        posted = self._posted("h")
        for r in self.q("SELECT h.account_id aid, h.sub_type st, h.change_amount ca FROM jsh_depot_head h "
                        "WHERE %s AND IFNULL(h.pay_type,'')!='预付款' AND h.account_id IS NOT NULL "
                        "AND h.account_id!=0" % posted):
            aid = int(r["aid"])
            if aid not in accs:
                continue
            amt = abs(_f(r["ca"]))
            if r["st"] in out_subs:
                accs[aid]["flow"] -= amt
            elif r["st"] in in_subs:
                accs[aid]["flow"] += amt
        for r in self.q("SELECT h.sub_type st, h.account_id_list il, h.account_money_list ml "
                        "FROM jsh_depot_head h WHERE %s AND IFNULL(h.pay_type,'')!='预付款' "
                        "AND (h.account_id IS NULL OR h.account_id=0) "
                        "AND IFNULL(h.account_id_list,'')!=''" % posted):
            ids = [x.strip() for x in str(r["il"] or "").split(",") if x.strip()]
            mons = [x.strip() for x in str(r["ml"] or "").split(",") if x.strip()]
            for i, m in zip(ids, mons):
                try:
                    aid, amt = int(i), abs(float(m))
                except ValueError:
                    continue
                if aid not in accs:
                    continue
                if r["st"] in out_subs:
                    accs[aid]["flow"] -= amt
                elif r["st"] in in_subs:
                    accs[aid]["flow"] += amt
        for r in self.q("SELECT ah.type ty, COALESCE(ai.account_id, ah.account_id) aid, ai.each_amount ea "
                        "FROM jsh_account_item ai JOIN jsh_account_head ah ON ah.id=ai.header_id "
                        "WHERE IFNULL(ai.delete_flag,'0')!='1' AND IFNULL(ah.delete_flag,'0')!='1' "
                        "AND ah.status='1' AND ah.tenant_id=%d" % t):
            if r["aid"] is None or int(r["aid"]) not in accs:
                continue
            amt = abs(_f(r["ea"]))
            if r["ty"] in ("收款", "收入"):
                accs[int(r["aid"])]["flow"] += amt
            elif r["ty"] in ("付款", "支出"):
                accs[int(r["aid"])]["flow"] -= amt
        out = []
        for aid in sorted(accs):
            a = accs[aid]
            a["flow"] = _f(a["flow"])
            a["balance"] = _f(a["initial"] + a["flow"])
            out.append(a)
        return out

    def account_total(self):
        off = self.official("/account/getStatistics", {"name": "", "serialNo": ""})
        return {"total": _f(off.get("allCurrentAmount")),
                "month_change": _f(off.get("allMonthAmount"))}

    def party_statement(self, party, begin=None, end=None):
        return self.bills(party=party, begin=begin, end=end, status="1", limit=200)

    def top_parties(self, ptype="客户", limit=3, begin=None, end=None):
        if ptype == "客户":
            pos, neg = ("出库", "销售"), ("入库", "销售退货")
        else:
            pos, neg = ("入库", "采购"), ("出库", "采购退货")
        w = self._bill_where(begin, end, None, btype=pos[0], sub_type=pos[1])
        rows = self.q("SELECT s.supplier party, COUNT(*) n, COALESCE(SUM(%s),0) amt "
                      "FROM jsh_depot_head h JOIN jsh_supplier s ON s.id=h.organ_id WHERE %s "
                      "GROUP BY s.supplier" % (self._gross("h"), w))
        w2 = self._bill_where(begin, end, None, btype=neg[0], sub_type=neg[1])
        rets = {r["party"]: _f(r["amt"]) for r in self.q(
            "SELECT s.supplier party, COALESCE(SUM(%s),0) amt FROM jsh_depot_head h "
            "JOIN jsh_supplier s ON s.id=h.organ_id WHERE %s GROUP BY s.supplier"
            % (self._gross("h"), w2))}
        out = []
        for r in rows:
            gross = _f(r["amt"])
            out.append({"party": r["party"], "bills": int(r["n"]),
                        "amount": _f(gross - rets.get(r["party"], 0.0)),
                        "gross": gross, "returns": rets.get(r["party"], 0.0)})
        out.sort(key=lambda x: -x["amount"])
        return out[:int(limit)]

    # ---------- 写库指纹 ----------
    def fingerprint(self):
        """单条 SQL 汇总全库写指纹（每次调用一次 docker exec，降低测试开销）。"""
        sql = (
            "SELECT "
            "(SELECT CONCAT(COUNT(*),':',COALESCE(SUM(id),0)) FROM jsh_material WHERE delete_flag='0') material, "
            "(SELECT CONCAT(COUNT(*),':',COALESCE(SUM(id),0)) FROM jsh_supplier WHERE delete_flag='0') supplier, "
            "(SELECT CONCAT(COUNT(*),':',COALESCE(SUM(id),0),':',COALESCE(SUM(total_price),0)) FROM jsh_depot_head WHERE delete_flag='0') depot_head, "
            "(SELECT CONCAT(COUNT(*),':',COALESCE(SUM(id),0),':',COALESCE(SUM(all_price),0)) FROM jsh_depot_item WHERE delete_flag='0') depot_item, "
            "(SELECT CONCAT(COUNT(*),':',COALESCE(SUM(id),0)) FROM jsh_account_head WHERE delete_flag='0') account_head, "
            "(SELECT CONCAT(COUNT(*),':',COALESCE(SUM(id),0),':',COALESCE(SUM(each_amount),0)) FROM jsh_account_item WHERE delete_flag='0') account_item, "
            "(SELECT CONCAT(COUNT(*),':',COALESCE(SUM(current_number),0)) FROM jsh_material_current_stock WHERE delete_flag='0') current_stock, "
            "(SELECT CONCAT(COUNT(*),':',COALESCE(SUM(number),0)) FROM jsh_material_initial_stock WHERE delete_flag='0') initial_stock"
        )
        r = self.one(sql)
        return {k: str(v) for k, v in (r or {}).items()}

    def facts(self):
        t0, t1 = self.day_range(0)
        y0, y1 = self.day_range(-1)
        m0, m1 = self.month_range(0)
        lm0, lm1 = self.month_range(-1)
        return {
            "today": t0,
            "today_sales": self.sales(t0, t1),
            "yesterday_sales": self.sales(y0, y1),
            "month_range": [m0, m1],
            "month_sales": self.sales(m0, m1),
            "month_purchases": self.purchases(m0, m1),
            "last_month_range": [lm0, lm1],
            "last_month_sales": self.sales(lm0, lm1),
            "last_month_purchases": self.purchases(lm0, lm1),
            "all_sales": self.sales(),
            "all_purchases": self.purchases(),
            "bill_count_all": self.bill_count(),
            "bill_count_unaudited": self.bill_count(status="0"),
            "bill_count_audited": self.bill_count(status="1"),
            "stock_rows": self.stock_rows(),
            "stock_value": self.stock_value(),
            "zero_stock": self.zero_stock_materials(),
            "low_stock": self.low_stock_items(),
            "debts": self.debts(),
            "accounts": self.account_balance(),
            "account_total": self.account_total(),
            "counts": {e: self.master_count(e) for e in ("供应商", "客户", "商品", "仓库", "账户", "部门")},
            "top_customers": self.top_parties("客户", 5),
            "top_suppliers": self.top_parties("供应商", 5),
            "ambiguous_materials": self.ambiguous_material_names(),
            "unpaid_bills": self.unpaid_bills(10),
            "sales_returns": self.sales_returns(),
            "purchase_returns": self.purchase_returns(),
        }


if __name__ == "__main__":
    import sys
    t = Truth()
    print(json.dumps(t.facts(), ensure_ascii=False, indent=1, default=str)[:12000])
