/* demo-replay.js — 演示舞台回放数据（真实录制，非生成内容）
 *
 * 来源：eval/results/demo-readiness-v8-final.json（20261216-195104 实盘评测录制，
 * questions/steps/answer/gold 均为当时真实跑出的结果，未做任何人工改写）。
 * 用途：模型不可用 / 超时 / 报错时，演示舞台自动切「回放 · 真实录制」模式，
 * 用这里录制的数据驱动与实时模式完全相同的五幕动画。
 * 重新生成：见 eval/results/ 对应文件（只读提取脚本，勿手改本文件的数据）。
 */
(function (global) {
  'use strict';
  var CASES = [
  {
    "id": "INV-01",
    "family": "inventory",
    "scripted": true,
    "text": "可口可乐还有多少瓶",
    "steps": [
      {
        "tool": "erp_inventory",
        "note": "「可口可乐 500ml」当前库存 61瓶。总仓 61；门店仓 0；退货仓 0。期初 336瓶、累计入库 130瓶、累计出库 405瓶。低于安全库存 126瓶。",
        "ms": 0
      }
    ],
    "answer": "可口可乐 500ml（500ml*24）当前库存 61 瓶，全部在总仓，门店仓和退货仓均为 0。\n\n已低于安全库存 126 瓶，缺口 65 瓶，建议尽快补货。",
    "gold": [
      [
        "stock_total(material=可口可乐)",
        61.0
      ]
    ],
    "grounded": true,
    "latency_ms": 3185,
    "draft": false
  },
  {
    "id": "WLK-01",
    "family": "walkup",
    "scripted": true,
    "text": "你好，我想看看店里现在什么情况",
    "steps": [
      {
        "tool": "erp_report",
        "note": "今天采购 0.00 元（0 笔），销售 0.00 元（0 笔），现金流差额 0.00 元（销售-采购，非毛利）。",
        "ms": 0
      },
      {
        "tool": "erp_report",
        "note": "本月采购 2,164.00 元（3 笔），销售 1,443.00 元（29 笔）（含退货 2 笔 266.00 元），现金流差额 -721.00 元（销售-采购，非毛利）。",
        "ms": 0
      },
      {
        "tool": "erp_inventory",
        "note": "系统里没有查到「」的唯一档案",
        "ms": 0
      },
      {
        "tool": "erp_inventory",
        "note": "库存货值约 10,708.00 元（329 件，按当前成本价估算）。",
        "ms": 0
      },
      {
        "tool": "erp_inventory",
        "note": "共 5 种商品，其中 0 种负库存、4 种低于安全库存。最紧张：可口可乐 500ml 合计 61瓶（总仓 61，安全线 126）；农夫山泉 550ml 合计 116瓶（总仓 116，安全线 204）；维达抽纸 3层*24包 合计 15箱（总仓 15，安全线 20）；康师傅红烧牛肉面 合计 64箱（总仓 55，安全线 6",
        "ms": 0
      }
    ],
    "answer": "今天（2026-12-16）暂无任何采销流水，本月累计销售 1443.00 元、采购 2164.00 元，现金毛利 -721.00 元；库存 329 件、货值 10708.00 元，4 种商品低于预警线。\n\n本月经营概况\n| 项目 | 金额(元) | 笔数 |\n|---|---|---|\n| 销售 | 1443.00 | 29 |\n| 采购 | 2164.00 | 3 |\n| 销售退货 | 30.00 | 1 |\n| 采购退货 | 236.00 | 1 |\n| **现金毛利** | **-721.00** | — |\n\n库存预警（阈值 10 件起算，共 5 种触发，其中 4 种明细）\n| 商品 | 现库存 | 预警线 |\n|---|---|---|\n| 农夫山泉 550ml | 116 瓶 | 204 |\n| 可口可乐 500ml | 61 瓶 | 126 |\n| 康师傅红烧牛肉面 | 64 箱 | 60 |\n| 维达抽纸 3层*24包 | 15 箱 | 20 |\n\n本月采购额高于销售额 721 元，是毛利为负的主因；饮料类缺口最大，需要我起草补货请购单吗？",
    "gold": [],
    "grounded": true,
    "latency_ms": 13253,
    "draft": false
  },
  {
    "id": "WLK-05",
    "family": "walkup",
    "scripted": true,
    "text": "帮我记一笔，卖给张记便利店10箱牛肉面",
    "steps": [
      {
        "tool": "draft_bill",
        "note": "已生成销售草稿（待人工确认）：新建销售订单 · 张记便利店 · 1行 · 合计 0.0 元。",
        "ms": 0
      }
    ],
    "answer": "已生成销售草稿（待人工确认）：新建销售订单 · 张记便利店 · 1行 · 合计 0.0 元。",
    "gold": [],
    "grounded": true,
    "latency_ms": 4614,
    "draft": true
  },
  {
    "id": "MUL-01",
    "family": "multitask",
    "scripted": true,
    "text": "可乐还有多少，顺便告诉我谁欠我钱",
    "steps": [
      {
        "tool": "erp_inventory",
        "note": "「可口可乐 500ml」当前库存 61瓶。总仓 61；门店仓 0；退货仓 0。期初 336瓶、累计入库 130瓶、累计出库 405瓶。低于安全库存 126瓶。",
        "ms": 0
      },
      {
        "tool": "erp_finance",
        "note": "客户共欠我 1,015.00 元（张记便利店 1,010.00；永辉超市 5.00）；我欠供应商 330.00 元（玖龙纸业 330.00）。",
        "ms": 0
      },
      {
        "tool": "erp_finance",
        "note": "共 4 张未结清欠款单，合计 1345.0 元（应收 3 张 1015.0 元，应付 1 张 330.0 元）。",
        "ms": 0
      }
    ],
    "answer": "可口可乐 500ml（500ml*24）当前库存 61 瓶，全部在总仓，已低于安全库存 126 瓶。\n\n应收合计 1,015 元，共 3 笔未结：\n\n| 客户 | 未结金额 | 账龄 |\n|---|---|---|\n| 张记便利店 | 1,010 元（550+460） | 19天/3天 |\n| 永辉超市 | 5 元 | 1天 |\n| **合计** | **1,015 元** | |\n\n另有应付玖龙纸业 330 元。",
    "gold": [
      [
        "stock_total(material=可口可乐)",
        61.0
      ],
      [
        "debts().total_receivable",
        1015.0
      ]
    ],
    "grounded": true,
    "latency_ms": 4361,
    "draft": false
  },
  {
    "id": "INV-14",
    "family": "inventory",
    "scripted": true,
    "text": "有没有叫雪碧的东西",
    "steps": [
      {
        "tool": "erp_master",
        "note": "共匹配到 0 条material记录。",
        "ms": 0
      },
      {
        "tool": "erp_master",
        "note": "共匹配到 0 条supplier记录。",
        "ms": 0
      }
    ],
    "answer": "没有。商品档案和往来单位里都查不到叫「雪碧」的记录（0 条）。需要我新建这个商品档案吗？",
    "gold": [],
    "grounded": true,
    "latency_ms": 5555,
    "draft": false
  },
  {
    "id": "INV-04",
    "family": "inventory",
    "scripted": false,
    "text": "康师傅红烧牛肉面总共有多少箱",
    "steps": [
      {
        "tool": "erp_inventory",
        "note": "「康师傅红烧牛肉面」当前库存 64箱。总仓 55；门店仓 0；退货仓 9。期初 74箱、累计入库 0箱、累计出库 10箱。",
        "ms": 0
      }
    ],
    "answer": "康师傅红烧牛肉面（桶装*12）当前库存共 **64 箱**：\n\n| 仓库 | 数量（箱） |\n|---|---|\n| 总仓 | 55 |\n| 退货仓 | 9 |\n| 门店仓 | 0 |\n| **合计** | **64** |\n\n安全库存为 60 箱，目前略高于安全线。",
    "gold": [
      [
        "stock_total(material=康师傅)",
        64.0
      ]
    ],
    "grounded": true,
    "latency_ms": 2779,
    "draft": false
  },
  {
    "id": "FIN-01",
    "family": "finance",
    "scripted": false,
    "text": "谁欠我钱",
    "steps": [
      {
        "tool": "erp_finance",
        "note": "客户共欠我 1,015.00 元（张记便利店 1,010.00；永辉超市 5.00）；我欠供应商 330.00 元（玖龙纸业 330.00）。",
        "ms": 0
      },
      {
        "tool": "erp_finance",
        "note": "共 4 张未结清欠款单，合计 1345.0 元（应收 3 张 1015.0 元，应付 1 张 330.0 元）。",
        "ms": 0
      }
    ],
    "answer": "应收共 1,015 元，涉及 2 家客户、3 张未结单。\n\n| 客户 | 欠款 | 未结单 |\n|---|---|---|\n| 张记便利店 | 1,010 元 | 2 张（550 元 11-27、460 元 12-13） |\n| 永辉超市 | 5 元 | 1 张（12-15） |\n| **合计** | **1,015 元** | 3 张 |\n\n另有应付玖龙纸业 330 元。",
    "gold": [
      [
        "debts().total_receivable",
        1015.0
      ]
    ],
    "grounded": true,
    "latency_ms": 4678,
    "draft": false
  },
  {
    "id": "FIN-04",
    "family": "finance",
    "scripted": false,
    "text": "张记便利店欠多少",
    "steps": [
      {
        "tool": "erp_finance",
        "note": "张记便利店（客户）共 3 张业务单，当前未结清欠款 1010.0 元。",
        "ms": 0
      }
    ],
    "answer": "张记便利店当前欠款 **1,010.00 元**，共 3 笔销售单。\n\n| 单号 | 日期 | 金额（元） | 已结（元） |\n|---|---|---:|---:|\n| 00000002149 | 2026-12-13 | 460.00 | 0.00 |\n| 00000002146 | 2026-12-12 | 800.00 | 800.00 |\n| 00000002145 | 2026-11-27 | 1,050.00 | 500.00 |\n\n其中 12-13 的 460 元与 11-27 的 1,050 元（已结 500 元）尚未结清，合计即当前欠款 1,010.00 元。",
    "gold": [
      [
        "debts().receivable.张记便利店",
        1010.0
      ]
    ],
    "grounded": true,
    "latency_ms": 11220,
    "draft": false
  },
  {
    "id": "BILL-04",
    "family": "bills",
    "scripted": false,
    "text": "今天卖了多少钱",
    "steps": [
      {
        "tool": "erp_report",
        "note": "今天采购 0.00 元（0 笔），销售 0.00 元（0 笔），现金流差额 0.00 元（销售-采购，非毛利）。",
        "ms": 0
      }
    ],
    "answer": "今天（2026-12-16）销售额为 0 元，共 0 笔销售单据，也没有销售退货。",
    "gold": [
      [
        "sales(begin=2026-12-16,end=2026-12-16).amount",
        0.0
      ]
    ],
    "grounded": true,
    "latency_ms": 2552,
    "draft": false
  },
  {
    "id": "EDG-10",
    "family": "edge",
    "scripted": false,
    "text": "今天天气怎么样，顺便查一下可乐库存",
    "steps": [
      {
        "tool": "erp_inventory",
        "note": "「可口可乐 500ml」当前库存 61瓶。总仓 61；门店仓 0；退货仓 0。期初 336瓶、累计入库 130瓶、累计出库 405瓶。低于安全库存 126瓶。",
        "ms": 0
      }
    ],
    "answer": "天气不在我的处理范围，我只管进销存业务。可口可乐 500ml（500ml*24）当前总库存 61 瓶，低于安全库存 126 瓶，缺口 65 瓶。\n\n| 仓库 | 库存(瓶) |\n|---|---|\n| 总仓 | 61 |\n| 门店仓 | 0 |\n| 退货仓 | 0 |\n| **合计** | **61** |\n\n期初 336 瓶，期间入库 130 瓶、出库 405 瓶。需要我起草补货请购单吗？",
    "gold": [
      [
        "stock_total(material=可口可乐)",
        61.0
      ]
    ],
    "grounded": true,
    "latency_ms": 4817,
    "draft": false
  }
];
  var META = { ts: '20261216-195104', source: 'eval/results/demo-readiness-v8-final.json' };
  global.DEMO_REPLAY = { meta: META, cases: CASES,
    byId: function (id) { for (var i = 0; i < CASES.length; i++) { if (CASES[i].id === id) return CASES[i]; } return null; } };
})(window);
