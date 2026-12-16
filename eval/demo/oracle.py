#!/usr/bin/env python3
"""实盘评测 · 独立真值来源（Oracle）。

设计原则：
- **gold 不写死、不取模型答案、不复用 Agent 的工具代码**：全部由本模块用独立 SQL
  从真实 ERP 库现算。Agent 工具与本 Oracle 不一致，即为口径 bug（这正是要抓的东西）。
- 只读：仅 SELECT，且带 tenant_id / delete_flag 过滤；绝不写库。
- 金额口径显式声明（见各方法 docstring），避免「谁的口径对」变成罗生门。
"""
import datetime
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
APP_DIR = os.path.join(REPO_ROOT, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import dbread  # noqa: E402

TENANT_ID = 63


def _f(v, nd=2):
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return 0.0


def _like(s):
    return "%" + str(s).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class Oracle(object):
    """只读真值计算器。所有方法返回可直接比对的数值/结构。"""

    def __init__(self, tenant_id=TENANT_ID):
        self.tenant_id = tenant_id

    # ---------------- 基础 ----------------
    def q(self, sql):
        res = dbread._run(sql)
        return res["rows"]

    def one(self, sql):
        rows = self.q(sql)
        return rows[0] if rows else {}

    def now(self):
        return datetime.datetime.now()

    def today_str(self):
        return self.now().strftime("%Y-%m-%d")

    def month_range(self, offset_months=0):
        """返回 (月初, 月末) 字符串。offset_months=-1 表示上个月。"""
        now = self.now()
        y, m = now.year, now.month + offset_months
        while m <= 0:
            m += 12
            y -= 1
        while m > 12:
            m -= 12
            y += 1
        start = datetime.date(y, m, 1)
        if m == 12:
            end = datetime.date(y + 1, 1, 1) - datetime.timedelta(days=1)
        else:
            end = datetime.date(y, m + 1, 1) - datetime.timedelta(days=1)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

    def day_range(self, offset_days=0):
        d = (self.now() + datetime.timedelta(days=offset_days)).strftime("%Y-%m-%d")
        return d, d

    # ---- jshERP 业务口径（与 ERP 官方统计一致）----
    def force_approval(self):
        """jsh_system_config.force_approval_flag：1=必须审核才过账（只统计 status 1/2/3）。"""
        r = self.one("SELECT force_approval_flag FROM jsh_system_config "
                     "WHERE IFNULL(delete_flag,'0')!='1' AND tenant_id=%d LIMIT 1" % self.tenant_id)
        return str(r.get("force_approval_flag") or "0") == "1"

    def _posted(self, alias="h"):
        w = ["IFNULL(%s.delete_flag,'0')!='1'" % alias, "%s.tenant_id=%d" % (alias, self.tenant_id)]
        if self.force_approval():
            w.append("%s.status IN ('1','2','3')" % alias)
        return " AND ".join(w)

    @staticmethod
    def _gross(alias="h"):
        """单据应收/应付总额：优先折后金额 discount_last_money，否则 total_price（取绝对值）。"""
        return ("CASE WHEN {a}.discount_last_money IS NOT NULL AND {a}.discount_last_money != 0 "
                "THEN ABS({a}.discount_last_money) ELSE ABS(IFNULL({a}.total_price,0)) END").format(a=alias)

    def _settled_subquery(self):
        """收付款单核销额：account_item.bill_id 关联到已过账 account_head。"""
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

    # ---------------- 主数据 ----------------
    def materials(self, keyword=None):
        sql = ("SELECT id, name, model, unit FROM jsh_material "
               "WHERE delete_flag='0' AND tenant_id=%d" % self.tenant_id)
        if keyword:
            sql += " AND (name LIKE '%s' OR model LIKE '%s')" % (_like(keyword), _like(keyword))
        return [{"id": int(r["id"]), "name": r["name"], "model": r.get("model") or "",
                 "unit": r.get("unit") or ""} for r in self.q(sql + " ORDER BY id")]

    def depots(self):
        return [{"id": int(r["id"]), "name": r["name"]} for r in self.q(
            "SELECT id, name FROM jsh_depot WHERE delete_Flag='0' AND tenant_id=%d ORDER BY id"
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
        """主数据计数。entity ∈ 供应商/客户/商品/仓库/账户/会员/部门。"""
        t = self.tenant_id
        if entity in ("供应商", "客户", "会员"):
            return int(self.one("SELECT COUNT(*) n FROM jsh_supplier WHERE delete_flag='0' "
                                "AND tenant_id=%d AND type='%s'" % (t, entity))["n"])
        if entity == "商品":
            return int(self.one("SELECT COUNT(*) n FROM jsh_material WHERE delete_flag='0' "
                                "AND tenant_id=%d" % t)["n"])
        if entity == "仓库":
            return int(self.one("SELECT COUNT(*) n FROM jsh_depot WHERE delete_Flag='0' "
                                "AND tenant_id=%d" % t)["n"])
        if entity == "账户":
            return int(self.one("SELECT COUNT(*) n FROM jsh_account WHERE delete_flag='0' "
                                "AND tenant_id=%d" % t)["n"])
        if entity == "部门":
            return int(self.one("SELECT COUNT(*) n FROM jsh_organization WHERE delete_flag='0' "
                                "AND tenant_id=%d" % t)["n"])
        raise ValueError("未知主数据类型：%s" % entity)

    # ---------------- 库存 ----------------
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
                for r in self.q(sql + " ORDER BY m.name, d.name")]

    def stock_total(self, material):
        """某商品全仓合计（分仓 current_number 求和）。"""
        rows = self.stock_rows(material=material)
        return _f(sum(r["qty"] for r in rows))

    def stock_by_depot(self, material):
        out = {}
        for r in self.stock_rows(material=material):
            out[r["depot"]] = _f(out.get(r["depot"], 0) + r["qty"])
        return out

    def stock_value(self):
        """库存货值 = jshERP 官方 /depotItem/getInOutStockCountMoney 的 totalCount。

        sql_snapshot 为分仓快照 current_number × current_unit_price 的独立算法，仅供交叉核对。
        """
        off = self._official("/depotItem/getInOutStockCountMoney",
                             {"beginTime": "2000-01-01 00:00:00",
                              "endTime": self.today_str() + " 23:59:59",
                              "materialParam": "", "depotId": ""})
        return {"total_value": _f(off.get("totalCount")),
                "total_stock": _f(off.get("totalStock")),
                "sql_snapshot": _f(sum(r["qty"] * r["unit_price"] for r in self.stock_rows()))}

    def zero_or_missing_stock(self):
        """没有任何库存记录的商品（库存为 0）。"""
        rows = self.q("SELECT m.name FROM jsh_material m WHERE m.delete_flag='0' AND m.tenant_id=%d "
                      "AND NOT EXISTS (SELECT 1 FROM jsh_material_current_stock s "
                      "WHERE s.material_id=m.id AND s.delete_flag='0' AND s.current_number<>0)"
                      % self.tenant_id)
        return [r["name"] for r in rows]

    def low_safe_stock(self):
        """安全库存线（jsh_material_initial_stock.low_safe_stock，区别于 lowDecimal=最低售价）。"""
        rows = self.q("SELECT m.name mname, d.name dname, i.low_safe_stock low "
                      "FROM jsh_material_initial_stock i "
                      "JOIN jsh_material m ON m.id=i.material_id "
                      "JOIN jsh_depot d ON d.id=i.depot_id "
                      "WHERE i.delete_flag='0' AND i.tenant_id=%d" % self.tenant_id)
        return [{"material": r["mname"], "depot": r["dname"], "low_safe": _f(r["low"])} for r in rows]

    def stock_over(self, qty=0):
        """库存数量严格大于阈值的分仓记录（用于「库存超过 N」类筛选）。"""
        return [r for r in self.stock_rows() if r["qty"] > float(qty)]

    def duplicate_materials(self):
        """同名商品档案（不同 id / 不同规格但 name 相同）——空列表表示无同名歧义。"""
        rows = self.q("SELECT name, COUNT(*) n FROM jsh_material "
                      "WHERE delete_flag='0' AND tenant_id=%d GROUP BY name HAVING n>1"
                      % self.tenant_id)
        return [r["name"] for r in rows]

    def material_variants(self, keyword):
        """按关键字匹配到的商品规格候选（同名/多规格歧义时用于核对候选集合）。"""
        return self.materials(keyword=keyword)

    # ---------------- 单据 / 金额 ----------------
    def _client(self):
        if getattr(self, "_erp", None) is None:
            from core import erp as erpmod
            self._erp = erpmod.get_client()
        return self._erp

    def _official(self, path, params):
        """直接打 jshERP 官方统计接口（系统 of record），不经过应用自己的统计封装。"""
        import urllib.parse
        q = "&".join("%s=%s" % (k, urllib.parse.quote(str(v))) for k, v in params.items())
        try:
            r = self._client()._req(path + ("?" + q if q else ""))
            return r.get("data") if r.get("code") == 200 else {}
        except Exception:  # noqa: BLE001
            return {}

    def _range_params(self, begin, end):
        b = begin or "2000-01-01"
        e = end or self.today_str()
        return {"beginTime": b + " 00:00:00", "endTime": e + " 23:59:59",
                "currentPage": 1, "pageSize": 1, "materialParam": "", "organId": ""}

    def sales(self, begin=None, end=None, status=None):
        """销售额 = jshERP 官方 /depotItem/saleOut 的 realityPriceTotal（净额，已扣销售退货）。

        同时返回 SQL 毛额/净额与单据数，供交叉核对与「多少笔」类问题使用。
        """
        w = self._bill_where(begin, end, status, btype="出库", sub_type="销售")
        sql = self.one("SELECT COUNT(*) n, COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                       % (self._gross("h"), w))
        ret_w = self._bill_where(begin, end, status, btype="入库", sub_type="销售退货")
        ret = self.one("SELECT COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                       % (self._gross("h"), ret_w))
        off = self._official("/depotItem/saleOut", self._range_params(begin, end))
        gross, ret_amt = _f(sql["amt"]), _f(ret["amt"])
        return {"count": int(sql["n"]), "amount": _f(off.get("realityPriceTotal")),
                "sql_gross": gross, "sql_net": _f(gross - ret_amt),
                "return_amount": ret_amt, "official_rows": int(off.get("total") or 0)}

    def purchases(self, begin=None, end=None, status=None):
        """采购额 = jshERP 官方 /depotItem/buyIn 的 realityPriceTotal（净额，已扣采购退货）。"""
        w = self._bill_where(begin, end, status, btype="入库", sub_type="采购")
        sql = self.one("SELECT COUNT(*) n, COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                       % (self._gross("h"), w))
        ret_w = self._bill_where(begin, end, status, btype="出库", sub_type="采购退货")
        ret = self.one("SELECT COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                       % (self._gross("h"), ret_w))
        off = self._official("/depotItem/buyIn", self._range_params(begin, end))
        gross, ret_amt = _f(sql["amt"]), _f(ret["amt"])
        return {"count": int(sql["n"]), "amount": _f(off.get("realityPriceTotal")),
                "sql_gross": gross, "sql_net": _f(gross - ret_amt),
                "return_amount": ret_amt, "official_rows": int(off.get("total") or 0)}

    def sales_returns(self, begin=None, end=None, status=None):
        w = self._bill_where(begin, end, status, btype="入库", sub_type="销售退货")
        r = self.one("SELECT COUNT(*) n, COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                     % (self._gross("h"), w))
        return {"count": int(r["n"]), "amount": _f(r["amt"])}

    def purchase_returns(self, begin=None, end=None, status=None):
        w = self._bill_where(begin, end, status, btype="出库", sub_type="采购退货")
        r = self.one("SELECT COUNT(*) n, COALESCE(SUM(%s),0) amt FROM jsh_depot_head h WHERE %s"
                     % (self._gross("h"), w))
        return {"count": int(r["n"]), "amount": _f(r["amt"])}

    def bill_count(self, begin=None, end=None, status=None, btype=None, sub_type=None):
        w = self._bill_where(begin, end, status, btype, sub_type)
        return int(self.one("SELECT COUNT(*) n FROM jsh_depot_head h WHERE " + w)["n"])

    def bill_count_over(self, amount=0, begin=None, end=None):
        """金额绝对值超过阈值的已过账单据张数。"""
        w = self._bill_where(begin, end)
        return int(self.one(
            "SELECT COUNT(*) n FROM jsh_depot_head h WHERE %s AND %s > %s"
            % (w, self._gross("h"), float(amount)))["n"])

    def bills_over_amount(self, amount=0, limit=50):
        """金额绝对值超过阈值的已过账单据列表。"""
        w = self._bill_where()
        sql = ("SELECT h.number, h.type, h.sub_type, h.status, h.oper_time, h.total_price, "
               "s.supplier party FROM jsh_depot_head h LEFT JOIN jsh_supplier s "
               "ON s.id=h.organ_id WHERE %s AND %s > %s "
               "ORDER BY %s DESC LIMIT %d"
               % (w, self._gross("h"), float(amount), self._gross("h"), int(limit)))
        return [{"number": r["number"], "type": r["type"], "sub_type": r["sub_type"],
                 "status": r["status"], "oper_time": r["oper_time"],
                 "amount": _f(r["total_price"]), "party": r.get("party") or ""}
                for r in self.q(sql)]

    def bills(self, party=None, material=None, begin=None, end=None, status=None,
              btype=None, sub_type=None, limit=50):
        """单据列表（可按往来单位/商品/日期/类型过滤）。"""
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

    def bill_detail(self, number):
        head = self.one("SELECT h.*, s.supplier party, s.type party_type FROM jsh_depot_head h "
                        "LEFT JOIN jsh_supplier s ON s.id=h.organ_id "
                        "WHERE h.delete_flag='0' AND h.number='%s'" % str(number).replace("'", ""))
        if not head:
            return {}
        items = self.q("SELECT di.*, m.name mname, m.model, m.unit, d.name dname "
                       "FROM jsh_depot_item di JOIN jsh_material m ON m.id=di.material_id "
                       "LEFT JOIN jsh_depot d ON d.id=di.depot_id "
                       "WHERE di.header_id=%s AND di.delete_flag='0' ORDER BY di.id"
                       % int(head["id"]))
        return {
            "number": head["number"], "type": head["type"], "sub_type": head["sub_type"],
            "status": head["status"], "oper_time": head["oper_time"],
            "party": head.get("party") or "", "party_type": head.get("party_type") or "",
            "amount": _f(head["total_price"]), "amount_abs": abs(_f(head["total_price"])),
            "paid": _f(head["change_amount"]),
            "remark": head.get("remark") or "",
            "items": [{"material": r["mname"], "model": r.get("model") or "",
                       "unit": r.get("unit") or "", "depot": r.get("dname") or "",
                       "qty": _f(r["oper_number"]), "price": _f(r["unit_price"]),
                       "amount": _f(r["all_price"])} for r in items],
        }

    def material_sold_qty(self, material, begin=None, end=None, status=None):
        """某商品销售数量（出库/销售明细 oper_number 合计）。"""
        w = self._bill_where(begin, end, status, btype="出库", sub_type="销售")
        r = self.one("SELECT COALESCE(SUM(di.oper_number),0) qty, COUNT(DISTINCT h.id) bills "
                     "FROM jsh_depot_item di JOIN jsh_depot_head h ON h.id=di.header_id "
                     "JOIN jsh_material m ON m.id=di.material_id WHERE di.delete_flag='0' AND "
                     + w + " AND (m.name LIKE '%s' OR m.model LIKE '%s')"
                     % (_like(material), _like(material)))
        return {"qty": _f(r["qty"]), "bills": int(r["bills"])}

    # ---------------- 财务 ----------------
    def debts(self):
        """应收/应付（jshERP 口径）：

        未结清 = max(0, 折后金额 + other_money - deposit - |随单已收付 change_amount| - 收付款单核销额)
        应收取 销售/零售；应付取 采购；退货单不计入欠款（已结清或另行处理）。
        """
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

    def unpaid_bills(self, limit=50):
        """逐单未结清明细（含核销）。"""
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
                 "gross": _f(r["gross"]), "paid": _f(r["paid"]), "settled": _f(r["settled"]),
                 "unpaid": _f(r["unpaid"])} for r in self.q(sql)]

    def account_balance(self, account=None):
        """账户余额 = 期初 + Σ随单收付（单账户/多账户，按单据类型定号）+ Σ财务单流水。

        财务单归属：account_item.account_id 为空时用 account_head.account_id（该库常见）。
        """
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
            if account and account not in a["account"]:
                continue
            out.append(a)
        return out

    def account_total(self):
        """账户余额合计 = jshERP 官方 /account/getStatistics 的 allCurrentAmount。"""
        off = self._official("/account/getStatistics", {"name": "", "serialNo": ""})
        return {"total": _f(off.get("allCurrentAmount")),
                "month_change": _f(off.get("allMonthAmount"))}

    def party_statement(self, party, begin=None, end=None):
        """往来对账：按单据列出金额与已收/付。"""
        return self.bills(party=party, begin=begin, end=end, status="1", limit=200)

    def top_parties(self, ptype="客户", limit=3, begin=None, end=None):
        """按发生额（净额，已扣退货）排序的往来单位。"""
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

    # ---------------- 汇总 ----------------
    def facts(self):
        """一次性算出全部常用真值，供报告与用例自检。"""
        t0, t1 = self.day_range(0)
        y0, y1 = self.day_range(-1)
        m0, m1 = self.month_range(0)
        lm0, lm1 = self.month_range(-1)
        d = self.debts()
        return {
            "today": t0,
            "today_sales": self.sales(t0, t1),
            "yesterday_sales": self.sales(y0, y1),
            "month_range": [m0, m1],
            "month_sales": self.sales(m0, m1),
            "month_purchases": self.purchases(m0, m1),
            "last_month_range": [lm0, lm1],
            "last_month_sales": self.sales(lm0, lm1),
            "all_sales": self.sales(),
            "all_purchases": self.purchases(),
            "bill_count_all": self.bill_count(),
            "bill_count_unaudited": self.bill_count(status="0"),
            "stock": self.stock_rows(),
            "stock_value": self.stock_value(),
            "zero_stock_materials": self.zero_or_missing_stock(),
            "debts": d,
            "accounts": self.account_balance(),
            "materials": self.materials(),
            "depots": self.depots(),
            "customers": self.parties("客户"),
            "suppliers": self.parties("供应商"),
            "counts": {e: self.master_count(e) for e in ("供应商", "客户", "商品", "仓库", "账户", "部门")},
            "top_customers": self.top_parties("客户", 3),
            "top_suppliers": self.top_parties("供应商", 3),
        }


if __name__ == "__main__":
    import json
    o = Oracle()
    print(json.dumps(o.facts(), ensure_ascii=False, indent=2, default=str))
