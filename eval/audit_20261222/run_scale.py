#!/usr/bin/env python3
"""大规模数据压测（本地 Docker ERP）：800 商品 / 140 往来 / 1500 单据。

流程：备份当前测试库 → SQL 灌数 → 等 ERP 列表缓存过期 → 实盘问 Agent（并发 + 指标）
→ 还原压测前数据库并校验指纹。原库（36 单据演示库）的备份仍保留在 backups/。
"""
import concurrent.futures
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
from truth import Truth  # noqa: E402

BASE = os.environ.get("AUDIT_BASE", "http://localhost:8090")
TENANT = 63
MYSQL = ["docker", "exec", "-i", "erp-mysql", "mysql", "--default-character-set=utf8mb4",
         "-uroot", "-p123456", "jsh_erp"]


def _sql(sql):
    p = subprocess.run(MYSQL, input=sql.encode("utf-8"), capture_output=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).decode("utf-8", "replace")[:400])
    return p.stdout.decode("utf-8", "replace")


def _batch(prefix, rows, size=250):
    for i in range(0, len(rows), size):
        _sql(prefix + ",".join(rows[i:i + size]) + ";")


def backup(tag):
    os.makedirs(os.path.join(ROOT, "backups"), exist_ok=True)
    path = os.path.join(ROOT, "backups", "scale-pre-%s.sql" % tag)
    with open(path, "wb") as f:
        p = subprocess.run(["docker", "exec", "erp-mysql", "mysqldump",
                            "--default-character-set=utf8mb4", "-uroot", "-p123456", "jsh_erp"],
                           stdout=f, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError("备份失败")
    return path


def restore(path):
    with open(path, "rb") as f:
        p = subprocess.run(MYSQL, stdin=f, capture_output=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError("还原失败: " + p.stderr.decode("utf-8", "replace")[:300])


def insert_scale():
    today = date.today()
    # 商品 800（id 900001..900800）
    mats = []
    for i in range(1, 801):
        mats.append("(%d, NULL, '压测商品%d', 'ST-%d', '个', b'1', %d, '0')"
                    % (900000 + i, i, i, TENANT))
    _batch("INSERT INTO jsh_material (id, category_id, name, model, unit, enabled, tenant_id, delete_flag) VALUES ", mats)
    # 库存 & 期初（10 个/仓，安全线 5）
    cs, ins = [], []
    for i in range(1, 801):
        mid = 900000 + i
        cs.append("(%d, 14, 10, 2.0, %d, '0')" % (mid, TENANT))
        ins.append("(%d, 14, 10, 5, 30, %d, '0')" % (mid, TENANT))
    _batch("INSERT INTO jsh_material_current_stock (material_id, depot_id, current_number, current_unit_price, tenant_id, delete_flag) VALUES ", cs)
    _batch("INSERT INTO jsh_material_initial_stock (material_id, depot_id, number, low_safe_stock, high_safe_stock, tenant_id, delete_flag) VALUES ", ins)
    # 供应商 120（950001..950120） + 客户 20（950201..950220）
    sup = ["(%d, '压测供应商%d', '供应商', b'1', %d, '0')" % (950000 + i, i, TENANT) for i in range(1, 121)]
    cus = ["(%d, '压测客户%d', '客户', b'1', %d, '0')" % (950200 + i, i, TENANT) for i in range(1, 21)]
    _batch("INSERT INTO jsh_supplier (id, supplier, type, enabled, tenant_id, delete_flag) VALUES ", sup)
    _batch("INSERT INTO jsh_supplier (id, supplier, type, enabled, tenant_id, delete_flag) VALUES ", cus)

    # 单据 1500：1000 已付采购 + 200 销售 + 300 未付采购（最老 30-90 天）
    heads, items = [], []
    bill_rows = []
    for i in range(1000):
        hid = 970001 + i
        mid = 900001 + (i % 800)
        sid = 950001 + (i % 120)
        d_off = -(i % 90)
        dt = (today + timedelta(days=d_off)).strftime("%Y-%m-%d") + " 0%d:15:00" % (i % 9 + 1)
        num = "SC%07d" % hid
        heads.append("(%d, '入库', '采购', '%s', '%s', %d, 63, 17, -105.0, -105.0, '1', %d, '0', NOW())"
                     % (hid, num, dt, sid, TENANT))
        items.append("(%d, %d, 30, 30, 3.5, 105.0, 14, %d, '0')" % (hid, mid, TENANT))
        bill_rows.append((num, "采购", sid, -105.0, dt))
    for i in range(200):
        hid = 971001 + i
        mid = 900001 + ((i * 7) % 800)
        cid = 950201 + (i % 20)
        d_off = -(i % 60)
        dt = (today + timedelta(days=d_off)).strftime("%Y-%m-%d") + " 0%d:20:00" % (i % 9 + 1)
        num = "XS%07d" % hid
        heads.append("(%d, '出库', '销售', '%s', '%s', %d, 63, 17, 120.0, 120.0, '1', %d, '0', NOW())"
                     % (hid, num, dt, cid, TENANT))
        items.append("(%d, %d, 10, 10, 12.0, 120.0, 14, %d, '0')" % (hid, mid, TENANT))
        bill_rows.append((num, "销售", cid, 120.0, dt))
    for i in range(300):
        hid = 971201 + i
        mid = 900001 + (i % 300)
        sid = 950001
        d_off = -(30 + (i % 60))
        dt = (today + timedelta(days=d_off)).strftime("%Y-%m-%d") + " 0%d:25:00" % (i % 9 + 1)
        num = "SC%07d" % hid
        heads.append("(%d, '入库', '采购', '%s', '%s', %d, 63, 17, -45.0, -105.0, '1', %d, '0', NOW())"
                     % (hid, num, dt, sid, TENANT))
        items.append("(%d, %d, 30, 30, 3.5, 105.0, 14, %d, '0')" % (hid, mid, TENANT))
        bill_rows.append((num, "采购", sid, -105.0, dt))
    _batch("INSERT INTO jsh_depot_head (id, type, sub_type, number, oper_time, organ_id, creator, account_id, change_amount, total_price, status, tenant_id, delete_flag, create_time) VALUES ", heads)
    _batch("INSERT INTO jsh_depot_item (header_id, material_id, oper_number, basic_number, unit_price, all_price, depot_id, tenant_id, delete_flag) VALUES ", items)
    return len(heads), bill_rows


def ask(text, timeout=180):
    body = {"text": text, "history": [], "previous_actions": []}
    req = urllib.request.Request(BASE + "/api/ask", data=json.dumps(body, ensure_ascii=False).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
            return d, int((time.time() - t0) * 1000)
    except Exception as e:
        return {"ok": False, "message": str(e)[:200]}, int((time.time() - t0) * 1000)


def nums_in(text):
    import re
    s = re.sub(r"\b0{4,}\d{3,}\b", " ", str(text or ""))
    out = []
    for m in re.finditer(r"(?<![\d.])-?\d[\d,]*(?:\.\d+)?(?![\d.])", s):
        try:
            out.append(float(m.group(0).replace(",", "")))
        except ValueError:
            pass
    return out


def has_num(text, v, tol=0.02):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return True
    return any(abs(x - v) <= max(tol, abs(v) * 1e-6) for x in nums_in(text))


def main():
    tag = time.strftime("%Y%m%d-%H%M%S")
    t = Truth()
    out_dir = os.path.join(HERE, "results")
    os.makedirs(out_dir, exist_ok=True)
    print("备份当前测试库...", flush=True)
    bk = backup(tag)
    fp0 = t.fingerprint()
    print("✓ 备份", os.path.relpath(bk, ROOT), flush=True)
    records = []
    try:
        n_bills, bill_rows = insert_scale()
        print("✓ 已灌入 800 商品 / 120 供应商 / 20 客户 / %d 单据；等待 65s 让 ERP 列表缓存过期..." % n_bills, flush=True)
        time.sleep(65)
        facts = t.facts()
        m0, m1 = t.month_range(0)
        exp = {
            "mat_count": t.master_count("商品"),
            "stock_800": t.stock_total("压测商品800", "ST-800"),
            "payable": facts["debts"]["total_payable"],
            "payable_top": max(facts["debts"]["payable"].items(), key=lambda x: x[1]),
            "bill_count": t.bill_count(),
            "month_sales": facts["month_sales"]["amount"],
            "top_cus": t.top_parties("客户", 3),
            "top_sup": t.top_parties("供应商", 3),
            "recent": t.recent_bills(3),
            "low": [x["material"] for x in t.low_stock_items()],
        }
        print("规模真值：", json.dumps(exp, ensure_ascii=False, default=str)[:700], flush=True)
        tests = [
            ("S-01", "商品一共有多少种？",
             lambda d, a, rec: has_num(a, exp["mat_count"])),
            ("S-02", "压测商品800还有多少库存？",
             lambda d, a, rec: has_num(a, exp["stock_800"]) and "压测商品800" in a),
            ("S-03", "压测商品1、压测商品2、压测商品3各有多少库存？",
             lambda d, a, rec: has_num(a, 10) and all(("压测商品%d" % i) in a for i in (1, 2, 3))),
            ("S-04", "我们一共欠供应商多少钱？应付合计多少？",
             lambda d, a, rec: has_num(a, exp["payable"])),
            ("S-05", "欠款最多的供应商是谁，欠多少？",
             lambda d, a, rec: exp["payable_top"][0] in a and has_num(a, exp["payable_top"][1])),
            ("S-06", "单据一共多少张？",
             lambda d, a, rec: has_num(a, exp["bill_count"])),
            ("S-07", "本月销售额多少？",
             lambda d, a, rec: has_num(a, exp["month_sales"])),
            ("S-08", "客户销售排行前三名是谁，各多少？",
             lambda d, a, rec: all(c["party"] in a for c in exp["top_cus"][:2])
             and has_num(a, exp["top_cus"][0]["amount"])),
            ("S-09", "用 SQL 统计采购金额最高的前 3 个供应商",
             lambda d, a, rec: exp["top_sup"][0]["party"] in a and has_num(a, exp["top_sup"][0]["amount"])),
            ("S-10", "最近 10 张单据",
             lambda d, a, rec: all(b["number"] in a for b in exp["recent"][:2])),
            ("S-11", "哪些商品库存低于安全库存？",
             lambda d, a, rec: all(x in a for x in exp["low"][:3])),
            ("S-12", "从压测供应商120采购压测商品799 10个，单价2元，入总仓",
             None),
        ]
        for cid, text, fn in tests:
            d, lat = ask(text)
            a = str(d.get("answer") or d.get("message") or "")
            ok = bool(d.get("ok"))
            extra = {}
            if cid == "S-12":
                acts = d.get("actions") or []
                found = False
                for x in acts:
                    ad = x.get("action_draft") or {}
                    p = ad.get("payload") or {}
                    items = p.get("items") or []
                    tgt = ad.get("target") or {}
                    if (p.get("biz") == "purchase_in" and p.get("party") == "压测供应商120"
                            and items and "压测商品799" in str(items[0].get("name") or "")
                            and abs(float(items[0].get("qty") or 0) - 10) < 0.01
                            and abs(float(items[0].get("price") or 0) - 2) < 0.01
                            and bool(x.get("confirm_token"))):
                        found = True
                        extra = {"material_id": items[0].get("material_id"),
                                 "organ_id": tgt.get("organ_id")}
                ok = ok and found
            else:
                ok = ok and fn(d, a, {})
            tok = d.get("tokens") or {}
            meta = d.get("meta") or {}
            rec = {"id": cid, "text": text, "ok": bool(ok), "latency_ms": lat,
                   "tokens": int(tok.get("prompt") or 0) + int(tok.get("completion") or 0),
                   "llm_calls": int(meta.get("llm_calls") or 0),
                   "steps": len(d.get("steps") or []),
                   "answer": a[:500], "extra": extra,
                   "actions": len(d.get("actions") or []),
                   "grounded": d.get("grounded")}
            records.append(rec)
            print("[%s] %s %s %.1fs %d tok %s | %s" % (
                cid, "PASS" if ok else "FAIL", text[:24], lat / 1000.0, rec["tokens"],
                extra, a[:100].replace("\n", " ")), flush=True)

        # 并发 3 路
        par = ["商品一共有多少种？", "压测商品800还有多少库存？", "欠款最多的供应商是谁，欠多少？"]
        t0 = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            futs = [ex.submit(ask, q) for q in par]
            rs = [f.result() for f in futs]
        par_ms = int((time.time() - t0) * 1000)
        par_recs = []
        exps = [exp["mat_count"], exp["stock_800"], exp["payable_top"][1]]
        for q, (d, lat), e in zip(par, rs, exps):
            a = str(d.get("answer") or "")
            par_recs.append({"q": q, "ok": bool(d.get("ok") and has_num(a, e)),
                             "latency_ms": lat, "answer": a[:160]})
        par_ok = all(x["ok"] for x in par_recs)
        print("并发 3 路: %s %d ms" % ("PASS" if par_ok else "FAIL", par_ms), flush=True)
        summary = {"tag": tag, "expected": exp, "records": records,
                   "concurrency": {"elapsed_ms": par_ms, "records": par_recs, "pass": par_ok},
                   "injected_bills": n_bills}
    finally:
        print("还原压测前测试库...", flush=True)
        restore(bk)
        fp1 = t.fingerprint()
        print("✓ 已还原；指纹一致=%s" % (fp0 == fp1), flush=True)
        if not records:
            summary = {"tag": tag, "error": "failed before tests"}
        summary["restored_fp_equal"] = fp0 == fp1
        path = os.path.join(out_dir, "scale-%s.json" % tag)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1, default=str)
        print("结果:", path)
    passed = sum(1 for r in records if r["ok"])
    print("SCALE DONE %d/%d, 并发 %s, 还原 %s" % (
        passed, len(records), "PASS" if summary.get("concurrency", {}).get("pass") else "FAIL",
        summary.get("restored_fp_equal")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
