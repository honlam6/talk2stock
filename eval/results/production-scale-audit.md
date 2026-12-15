# 生产规模商业验收报告（2,500 SKU / 500 往来单位 / 12,000+ 单据）

- 时间：2026-12-15 12:41:52
- 结论：**ALL PASS**

| 检查项 | 结果 | 耗时 | 详情 |
|---|---|---:|---|
| Profit 4-Tier Multi-Unit Truth | PASS | 223.4 ms | rev=324.0 cost=192.0 profit=132.0 |
| Unlimited query_bills (>=12k) | PASS | 139.7 ms | total_count=12109 (gt=12109), total_amt=1408033.0 (gt=1408033.0) |
| O(1) recent_bills & Tie-Break | PASS | 149.2 ms | top3=['TIE_BILL_3', 'TIE_BILL_2', 'TIE_BILL_1'], len=12 |
| Indexed master_search (2,500 SKUs) | PASS | 130.9 ms | all_cnt=2505, page=30, hit=PROD_SKU_2500 |
| Ledger Scale Truth (period/debt/acct) | PASS | 459.7 ms | sell=1159957.0 (gt=1159957.0), recv+pay=250905.0 (gt=250905.0) |
| Multi-Tenant & Row-Level Isolation | PASS | 183.9 ms | t999_sell=10000000.0, cust_sc=1, sc_rev=126.0 |
