#!/usr/bin/env python3
"""审计测试用真实感数据播种器（仅本地 Docker ERP，先完整备份原库）。

目标：把 5 商品 / 4 往来 / 36 单据的演示小库替换成贴近真实商业环境的测试库，
覆盖多规格同名商品、多仓库存、跨月/今日/昨日、部分收付款欠款、退货、核销、
未审核草稿单、零库存商品、低安全库存商品、多单位销售。

用法:
    python3 eval/audit_20261222/seed_audit_data.py --yes
"""
import argparse
import json
import os
import random
import subprocess
import sys
import time
from datetime import date, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
APP_DIR = os.path.join(ROOT, "app")
sys.path.insert(0, APP_DIR)

from core import config as cfgmod  # noqa: E402
from core import erp as erpmod  # noqa: E402

MYSQL_CONTAINER = "erp-mysql"
MYSQL_DB = "jsh_erp"


def _sql(sql):
    cmd = ["docker", "exec", "-i", MYSQL_CONTAINER, "mysql",
           "--default-character-set=utf8mb4", "-uroot", "-p123456", MYSQL_DB]
    p = subprocess.run(cmd, input=sql.encode("utf-8"), capture_output=True)
    if p.returncode != 0:
        raise RuntimeError("MySQL 失败: %s" % p.stderr.decode("utf-8", "replace")[:400])
    return p.stdout.decode("utf-8", "replace")


def backup():
    os.makedirs(os.path.join(ROOT, "backups"), exist_ok=True)
    path = os.path.join(ROOT, "backups", "audit-original-%s.sql" % time.strftime("%Y%m%d-%H%M%S"))
    with open(path, "wb") as f:
        p = subprocess.run(["docker", "exec", MYSQL_CONTAINER, "mysqldump",
                            "--default-character-set=utf8mb4", "-uroot", "-p123456", MYSQL_DB],
                           stdout=f, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError("备份失败: %s" % p.stderr.decode("utf-8", "replace")[:200])
    # 稳定别名，便于还原
    alias = os.path.join(ROOT, "backups", "audit-original-latest.sql")
    try:
        if os.path.lexists(alias):
            os.remove(alias)
        os.symlink(os.path.basename(path), alias)
    except OSError:
        pass
    return path


# 31 个商品（含两对同名不同规格 + 1 个零库存）
# (name, unit, model, cost, sale, init_total, low_safe, split)
# split: {"总仓": 比例, "门店仓": 比例, "退货仓": 比例}
MATERIALS = [
    ("可口可乐 500ml", "瓶", "500ml*12", 2.0, 3.0, 900, 200, {"总仓": 0.7, "门店仓": 0.3}),
    ("可口可乐 1.25L", "瓶", "1.25L*12", 3.5, 5.0, 300, 80, {"总仓": 1.0}),
    ("农夫山泉", "瓶", "550ml*12", 1.2, 2.0, 1200, 300, {"总仓": 0.8, "门店仓": 0.2}),
    ("农夫山泉", "瓶", "1.5L*12", 2.5, 3.5, 220, 60, {"总仓": 1.0}),
    ("雪碧 330ml", "瓶", "330ml*12", 1.8, 2.8, 400, 100, {"总仓": 1.0}),
    ("百事可乐 500ml", "瓶", "500ml*12", 2.0, 3.0, 150, 180, {"总仓": 1.0}),
    ("统一冰红茶 500ml", "瓶", "500ml*12", 2.2, 3.5, 320, 60, {"总仓": 1.0}),
    ("康师傅红烧牛肉面", "箱", "桶装*12", 38.0, 46.0, 120, 35, {"总仓": 0.85, "退货仓": 0.15}),
    ("统一老坛酸菜面", "箱", "桶装*12", 36.0, 44.0, 60, 20, {"总仓": 1.0}),
    ("维达抽纸", "箱", "3层*24包", 42.0, 55.0, 45, 15, {"总仓": 1.0}),
    ("清风卷纸", "提", "10卷/提", 18.0, 25.0, 90, 20, {"总仓": 1.0}),
    ("海天生抽 500ml", "瓶", "500ml*12", 6.0, 9.0, 160, 40, {"总仓": 1.0}),
    ("金龙鱼调和油 5L", "桶", "5L*4", 55.0, 72.0, 40, 10, {"总仓": 1.0}),
    ("蒙牛纯牛奶 250ml", "箱", "250ml*24", 48.0, 62.0, 50, 15, {"总仓": 1.0}),
    ("伊利安慕希酸奶 205g", "箱", "205g*12", 52.0, 68.0, 30, 40, {"总仓": 1.0}),
    ("太太乐鸡精 200g", "袋", "200g*20", 8.0, 12.0, 100, 25, {"总仓": 1.0}),
    ("雕牌洗衣粉 2kg", "袋", "2kg*6", 15.0, 22.0, 75, 20, {"总仓": 1.0}),
    ("牛皮纸 80g", "卷", "1.2m*100m", 118.0, 145.0, 28, 8, {"总仓": 1.0}),
    ("得力A4复印纸", "包", "70g*500张", 18.0, 26.0, 220, 50, {"总仓": 1.0}),
    ("晨光中性笔", "盒", "0.5mm*12支", 10.0, 16.0, 65, 20, {"总仓": 1.0}),
    ("得力订书机", "个", "标准型", 12.0, 20.0, 40, 10, {"总仓": 1.0}),
    ("公牛插座", "个", "3米5位", 28.0, 42.0, 25, 30, {"总仓": 1.0}),
    ("南孚电池 5号", "板", "4粒装", 8.0, 13.0, 95, 20, {"总仓": 1.0}),
    ("螺丝", "盒", "M8×20", 12.0, 18.0, 55, 15, {"总仓": 1.0}),
    ("螺丝", "盒", "M10×30", 15.0, 22.0, 48, 15, {"总仓": 1.0}),
    ("纸箱", "个", "60*40*40", 3.0, 5.0, 320, 80, {"总仓": 1.0}),
    ("胶带", "卷", "5cm*100m", 4.0, 7.0, 130, 30, {"总仓": 1.0}),
    ("垃圾袋", "卷", "45*50", 2.5, 4.0, 220, 50, {"总仓": 1.0}),
    ("一次性纸杯", "包", "200ml*50", 6.0, 10.0, 90, 20, {"总仓": 1.0}),
    ("垃圾桶", "个", "10L", 18.0, 28.0, 20, 25, {"总仓": 1.0}),
    ("蓝色文件夹", "个", "A4", 3.0, 5.0, 0, 10, {"总仓": 1.0}),
]

SUPPLIERS = ["美宜佳商贸", "玖龙纸业", "华润饮料批发", "宝洁日化代理",
             "得力办公用品", "金龙鱼粮油经销", "蒙牛乳业经销", "恒安纸业"]
CUSTOMERS = ["永辉超市", "张记便利店", "幸福里社区店", "阳光便利店", "惠民超市",
             "万家福超市", "好邻居便利店", "校园生活超市", "城东批发部",
             "老王杂货铺", "汇通商贸", "乐购便利店"]

DEPOT_IDS = {"总仓": 14, "门店仓": 15, "退货仓": 17}


def _dt(days_off, hour=10, minute=30):
    d = date.today() + timedelta(days=days_off)
    return "%s %02d:%02d:00" % (d.strftime("%Y-%m-%d"), hour, minute)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()
    if not args.yes:
        if input("将备份并重置本地 Docker MySQL 为真实感测试库，继续？(yes/no) ").strip().lower() not in ("y", "yes"):
            return 1

    bk = backup()
    print("✓ 已备份原库: %s" % os.path.relpath(bk, ROOT))

    user = str((cfgmod.load().get("erp") or {}).get("user") or "jsh")
    out = _sql("SELECT tenant_id FROM jsh_user WHERE login_name='%s' ORDER BY id LIMIT 1;" % user)
    tenant = int(out.strip().splitlines()[-1])
    print("✓ tenant_id = %d" % tenant)

    # 清空租户业务数据（保留用户/角色/系统配置）
    _sql(f"""
        DELETE FROM jsh_account_item WHERE tenant_id={tenant};
        DELETE FROM jsh_account_head WHERE tenant_id={tenant};
        DELETE FROM jsh_depot_item WHERE tenant_id={tenant};
        DELETE FROM jsh_depot_head WHERE tenant_id={tenant};
        DELETE FROM jsh_material_current_stock WHERE tenant_id={tenant};
        DELETE FROM jsh_material_initial_stock WHERE tenant_id={tenant};
        DELETE FROM jsh_material_extend WHERE tenant_id={tenant};
        DELETE FROM jsh_material WHERE tenant_id={tenant};
        DELETE FROM jsh_supplier WHERE tenant_id={tenant};
        UPDATE jsh_depot SET name='总仓', is_default=1, delete_flag='0' WHERE id=14;
        UPDATE jsh_depot SET name='门店仓', is_default=0, delete_flag='0' WHERE id=15;
        UPDATE jsh_depot SET name='退货仓', is_default=0, delete_flag='0' WHERE id=17;
        UPDATE jsh_depot SET delete_flag='1' WHERE tenant_id={tenant} AND id NOT IN (14,15,17);
        UPDATE jsh_account SET initial_amount=50000.00, current_amount=0, delete_flag='0' WHERE id=17;
        UPDATE jsh_account SET initial_amount=5000.00, current_amount=0, delete_flag='0' WHERE id=18;
        UPDATE jsh_account SET initial_amount=5000.00, current_amount=0, delete_flag='0' WHERE id=24;
        UPDATE jsh_account SET delete_flag='1' WHERE tenant_id={tenant} AND id NOT IN (17,18,24);
        UPDATE jsh_system_config SET force_approval_flag='0' WHERE tenant_id={tenant};
    """)

    erp = erpmod.get_client(force=True)
    erp.invalidate("")

    # 1) 往来单位
    sup_rows = {}
    for nm in SUPPLIERS:
        row, _ = erp.ensure_party(nm, "供应商")
        sup_rows[nm] = row
    cus_rows = {}
    for nm in CUSTOMERS:
        row, _ = erp.ensure_party(nm, "客户")
        cus_rows[nm] = row
    print("✓ 往来单位：供应商 %d / 客户 %d" % (len(sup_rows), len(cus_rows)))

    # 2) 商品
    mats = {}
    for nm, unit, model, cost, sale, init, low, split in MATERIALS:
        row = erp.add_material(nm, unit=unit, model=model)
        bc = row.get("barCode") or erp.material_barcode(row["id"], unit)
        key = (nm, model)
        mats[key] = {"row": dict(row, barCode=bc), "unit": unit, "cost": cost,
                     "sale": sale, "init": init, "low": low, "split": split}
    print("✓ 商品：%d 个" % len(mats))

    # 3) 期初库存 + 安全线
    init_sql = []
    for key, m in mats.items():
        row = m["row"]
        if m["init"] <= 0:
            # 零库存商品也建一条 0 期初记录与安全线（安全库存测试需要）
            init_sql.append(
                "INSERT INTO jsh_material_initial_stock (material_id, depot_id, number, low_safe_stock, high_safe_stock, tenant_id, delete_flag) "
                "VALUES (%d, 14, 0, %d, %d, %d, '0');" % (row["id"], m["low"], max(10, m["low"] * 3), tenant))
            init_sql.append(
                "INSERT INTO jsh_material_current_stock (material_id, depot_id, current_number, current_unit_price, tenant_id, delete_flag) "
                "VALUES (%d, 14, 0, %.2f, %d, '0');" % (row["id"], m["cost"], tenant))
            continue
        left = m["init"]
        items = list(m["split"].items())
        for i, (dname, ratio) in enumerate(items):
            qty = left if i == len(items) - 1 else int(round(m["init"] * ratio))
            left -= qty
            did = DEPOT_IDS[dname]
            low = m["low"] if dname == "总仓" else 0
            init_sql.append(
                "INSERT INTO jsh_material_initial_stock (material_id, depot_id, number, low_safe_stock, high_safe_stock, tenant_id, delete_flag) "
                "VALUES (%d, %d, %d, %d, %d, %d, '0');" % (row["id"], did, qty, low, max(qty, low * 3), tenant))
            init_sql.append(
                "INSERT INTO jsh_material_current_stock (material_id, depot_id, current_number, current_unit_price, tenant_id, delete_flag) "
                "VALUES (%d, %d, %d, %.2f, %d, '0');" % (row["id"], did, qty, m["cost"], tenant))
    _sql("\n".join(init_sql))
    print("✓ 期初库存与安全线：%d 条" % len(init_sql))

    rng = random.Random(42)
    mat_keys = list(mats.keys())
    sup_names = list(sup_rows.keys())
    cus_names = list(cus_rows.keys())
    bill_no = [0]

    def bill(biz, party_row, depot_id, items, d_off, hour=10, minute=30,
             account_id=17, pay_amount=None, pay_type="现付", status="1"):
        rows = []
        for key, qty, unit, price in items:
            m = mats[key]
            rows.append({
                "materialId": m["row"]["id"], "barCode": m["row"]["barCode"],
                "name": m["row"]["name"], "operNumber": qty, "unit": unit,
                "unitPrice": price, "allPrice": round(qty * price, 2),
                "depotId": depot_id, "remark": "",
            })
        r = erp.create_bill(biz, party_row["id"], rows, oper_time=_dt(d_off, hour, minute),
                            account_id=account_id, pay_type=pay_type,
                            pay_amount=pay_amount, status=status)
        if not r.get("ok"):
            raise RuntimeError("建单失败 %s %s: %s" % (biz, items, r))
        bill_no[0] += 1
        if bill_no[0] % 25 == 0:
            print("  ... 已建 %d 张单据" % bill_no[0])
        return r

    def pick_mat():
        return rng.choice(mat_keys)

    # 4) 采购入库：60 张，跨 75 天
    purchase_bills = []
    for i in range(60):
        d_off = -rng.randint(0, 75)
        n_items = rng.randint(1, 3)
        chosen = rng.sample(mat_keys, n_items)
        items = []
        for key in chosen:
            m = mats[key]
            qty = rng.choice([10, 20, 30, 40, 50, 60, 80, 100])
            price = round(m["cost"] * rng.uniform(0.94, 1.06), 2)
            items.append((key, qty, m["unit"], price))
        total = sum(q * p for _, q, _, p in items)
        if i % 6 == 0:
            pay = round(total * rng.uniform(0.3, 0.7), 2)
            r = bill("purchase_in", sup_rows[rng.choice(sup_names)], 14, items, d_off,
                     account_id=rng.choice([17, 18]), pay_amount=pay, pay_type="月结")
        else:
            r = bill("purchase_in", sup_rows[rng.choice(sup_names)], 14, items, d_off,
                     account_id=rng.choice([17, 18]))
        purchase_bills.append(r)
    print("✓ 采购入库 60 张")

    # 5) 销售出库：160 张；12 张集中在今天/昨天，其余跨 75 天
    sale_bills = []
    for i in range(160):
        if i < 6:
            d_off = 0
        elif i < 12:
            d_off = -1
        else:
            d_off = -rng.randint(2, 75)
        n_items = rng.randint(1, 3)
        chosen = rng.sample(mat_keys, n_items)
        items = []
        for key in chosen:
            m = mats[key]
            if m["init"] <= 0:
                qty = rng.randint(1, 3)
            else:
                qty = rng.choice([1, 2, 3, 5, 8, 10, 15, 20, 25, 30])
            price = round(m["sale"] * rng.uniform(0.95, 1.08), 2)
            items.append((key, qty, m["unit"], price))
        total = sum(q * p for _, q, _, p in items)
        if i % 4 == 0:
            pay = round(total * rng.choice([0.0, 0.3, 0.5, 0.8]), 2)
            r = bill("sale_out", cus_rows[rng.choice(cus_names)], 14, items, d_off,
                     account_id=rng.choice([17, 18, 24]), pay_amount=pay, pay_type="月结")
        else:
            r = bill("sale_out", cus_rows[rng.choice(cus_names)], 14, items, d_off,
                     account_id=rng.choice([17, 18, 24]))
        sale_bills.append(r)
    print("✓ 销售出库 160 张")

    # 6) 退货：销售退货 10 / 采购退货 8
    for i in range(10):
        key = pick_mat()
        m = mats[key]
        qty = rng.randint(1, 3)
        price = round(m["sale"] * 0.95, 2)
        bill("sale_return", cus_rows[rng.choice(cus_names)], 14,
             [(key, qty, m["unit"], price)], -rng.randint(1, 40),
             account_id=17, pay_amount=round(qty * price, 2))
    for i in range(8):
        key = pick_mat()
        m = mats[key]
        qty = rng.randint(1, 2)
        price = round(m["cost"], 2)
        bill("purchase_return", sup_rows[rng.choice(sup_names)], 14,
             [(key, qty, m["unit"], price)], -rng.randint(1, 40),
             account_id=17)
    print("✓ 退货：销售退货 10 / 采购退货 8")

    # 7) 收款/付款核销：选前几张有欠款的单据做部分核销
    #    通过 create_payment 关联 bill_no，真实走 ERP 财务单
    made_pay = 0
    for r in sale_bills[:40]:
        if made_pay >= 8:
            break
        if r.get("number") and rng.random() < 0.35:
            cus = None
            # 从 result 里拿不到 organ；按金额小的单据随机挑客户核销
            cus = cus_rows[rng.choice(cus_names)]
            amt = round(rng.choice([5, 10, 20, 30, 50]), 2)
            pr = erp.create_payment("收款", cus["id"], amt, target_bill_no=r["number"],
                                    account_id=17, remark="部分回款")
            if pr.get("ok"):
                made_pay += 1
    for r in purchase_bills[:30]:
        if made_pay >= 13:
            break
        if r.get("number") and rng.random() < 0.3:
            sup = sup_rows[rng.choice(sup_names)]
            amt = round(rng.choice([20, 50, 100]), 2)
            pr = erp.create_payment("付款", sup["id"], amt, target_bill_no=r["number"],
                                    account_id=18, remark="支付货款")
            if pr.get("ok"):
                made_pay += 1
    print("✓ 收付款核销 %d 张" % made_pay)

    # 8) 未审核草稿单 4 张（status='0'）
    draft_specs = [
        ("sale_out", cus_names[0], [((mat_keys[0]), 5, mats[mat_keys[0]]["unit"], 3.0)]),
        ("sale_out", cus_names[1], [((mat_keys[2]), 8, mats[mat_keys[2]]["unit"], 2.0)]),
        ("purchase_in", sup_names[0], [((mat_keys[17]), 2, mats[mat_keys[17]]["unit"], 118.0)]),
        ("purchase_in", sup_names[1], [((mat_keys[9]), 3, mats[mat_keys[9]]["unit"], 42.0)]),
    ]
    for biz, pname, items in draft_specs:
        prow = cus_rows[pname] if biz == "sale_out" else sup_rows[pname]
        bill(biz, prow, 14, items, 0, account_id=17, status="0")
    print("✓ 未审核草稿单 4 张")

    erp.invalidate("")
    summary = {
        "seeded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tenant_id": tenant,
        "backup": os.path.relpath(bk, ROOT),
        "materials": len(mats),
        "suppliers": len(sup_rows),
        "customers": len(cus_rows),
        "bills_created": bill_no[0],
    }
    out_dir = os.path.join(ROOT, "eval", "audit_20261222", "results")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "seed-manifest.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print("✓ 完成:", json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
