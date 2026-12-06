# UI evidence manifest (2026-12-01, latest `HEAD` unified UI)

All screenshots were captured from the live unified UI (`http://127.0.0.1:8090/`) running the `8a9f527` codebase with the reconciled demo dataset. Read-only operations only: no bill was committed to the ERP.

| File | Page / action | Viewport | State shown |
|---|---|---|---|
| `01-home.png` | `/ask` → “新对话” | 1440×900 (2×) | Unified entry: sidebar history, cat avatar, six capability cards, two quick-import pills, single input |
| `03b-confirm.png` | `/ask` → draft → “核对草稿” | 1440×900 (2×) | Batch confirmation modal: `美宜佳商贸` / `总仓` / `可口可乐 500ml`, `已有` source labels, 30 瓶 × ¥3.5 = ¥105.00, full unclipped footer |
| `04-sidebar.png` | `/ask` → restored history session | 1440×900 (2×) | Persisted conversation sidebar + restored grounded Q&A (`美宜佳商贸` 2 bills, ¥830) + 2-step execution panel |
| `05-mobile.png` | `/ask` → “新对话” | 390×844 (2×) | Mobile first screen: compact header, 6 cards + 2 quick pills, zero overlap above bottom single-line input |
| `07-diagnosis.png` | `/dashboard` → “深度诊断” | 1440×900 (2×) | Read-only AI insight + deep diagnosis (`7 步调查 · 7 个工具 · 34.3s · 全程只读`) with `调查链` evidence step chips |
