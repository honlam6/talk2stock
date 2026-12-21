#!/usr/bin/env python3
"""纯标准库报表导出（CSV UTF-8 BOM + 最小标准 OOXML XLSX）。"""
import csv
import datetime
import json
import math
import os
import re
import threading
import time
import unicodedata
import zipfile
from xml.sax.saxutils import escape as _xml_escape

from . import config as cfgmod

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\u4e00-\u9fff-]{1,120}\.(xlsx|csv)$")
_XML_BAD_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_INT_PLAIN_RE = re.compile(r"^[+-]?\d+$")
_INT_COMMA_RE = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+$")
_FLOAT_PLAIN_RE = re.compile(r"^[+-]?(?:\d+\.\d+|\.\d+)$")
_FLOAT_COMMA_RE = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+\.\d+$")
_CN_MOBILE_RE = re.compile(r"^1[3-9]\d{9}$")
_ROW_ALIAS_KEYS = ("data", "records", "items")
_DEFAULT_RETENTION_DAYS = 7
_cleanup_lock = threading.Lock()
_cleanup_state = {"at": 0.0, "root": ""}
_cleanup_thread_started = False


def _owner_dir(owner):
    """导出文件按登录者分目录（避免跨用户覆盖/下载）。"""
    o = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(owner or "local")).strip("._-") or "local"
    return o[:40]


def _chmod_private(path, mode=0o600):
    try:
        if not os.path.islink(path):
            os.chmod(path, mode)
    except OSError:
        pass


def exports_dir(owner=None):
    d = os.path.join(cfgmod.data_dir(), "exports", _owner_dir(owner))
    os.makedirs(d, mode=0o700, exist_ok=True)
    _chmod_private(d, 0o700)
    return d


def retention_days():
    """导出文件保留天数（默认 7 天，可用 T2S_EXPORT_RETENTION_DAYS 覆盖）。"""
    try:
        v = float(cfgmod.env("T2S_EXPORT_RETENTION_DAYS", _DEFAULT_RETENTION_DAYS))
        return v if v >= 0 else _DEFAULT_RETENTION_DAYS
    except (TypeError, ValueError):
        return _DEFAULT_RETENTION_DAYS


def cleanup_exports(max_age_days=None, now=None):
    """清理超过保留期的导出文件（启动/定时调用；下载端点仍校验归属）。

    返回被删除的文件数。只处理 data/exports 下（含旧的扁平文件与按用户子目录），
    不跟随符号链接，不动目录本身（保留空目录避免并发导出写入失败）。
    """
    days = retention_days() if max_age_days is None else max_age_days
    try:
        days = float(days)
    except (TypeError, ValueError):
        days = _DEFAULT_RETENTION_DAYS
    if days < 0:
        days = _DEFAULT_RETENTION_DAYS
    cutoff = (time.time() if now is None else float(now)) - days * 86400.0
    root = os.path.join(cfgmod.data_dir(), "exports")
    removed = 0
    if not os.path.isdir(root):
        return 0
    with _cleanup_lock:
        try:
            for cur, dirs, files in os.walk(root):
                if os.path.islink(cur):
                    continue
                _chmod_private(cur, 0o700)
                for d in dirs:
                    p = os.path.join(cur, d)
                    if os.path.isdir(p) and not os.path.islink(p):
                        _chmod_private(p, 0o700)
                for fn in files:
                    p = os.path.join(cur, fn)
                    try:
                        if os.path.islink(p) or not os.path.isfile(p):
                            continue
                        if os.path.getmtime(p) < cutoff:
                            os.remove(p)
                            removed += 1
                    except OSError:
                        continue
        except OSError:
            pass
        _cleanup_state["at"] = time.time()
        _cleanup_state["root"] = os.path.abspath(root)
    return removed


def start_cleanup_thread(interval=3600, initial_days=None):
    """后台定时清理导出目录（daemon；失败不影响主服务）。返回是否已启动。"""
    global _cleanup_thread_started
    if _cleanup_thread_started:
        return False

    def _loop():
        while True:
            try:
                cleanup_exports(max_age_days=initial_days)
            except Exception:
                pass
            time.sleep(max(60, int(interval)))

    try:
        th = threading.Thread(target=_loop, name="t2s-export-cleanup", daemon=True)
        th.start()
        _cleanup_thread_started = True
        return True
    except Exception:
        return False


def sanitize_filename(filename, ext="xlsx"):
    ext = "csv" if str(ext).lower() == "csv" else "xlsx"
    base = os.path.basename(str(filename or "report")).strip()
    if "." in base:
        stem, old_ext = base.rsplit(".", 1)
        if old_ext.lower() in ("xlsx", "csv"):
            base = stem
    stem = re.sub(r"[^A-Za-z0-9_.\u4e00-\u9fff-]+", "_", base).strip("._-")
    if not stem:
        stem = "report_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{stem[:90]}.{ext}"


def safe_export_path(filename, owner=None):
    """严格防止路径穿越，仅允许该登录者 exports 目录内合法文件名。"""
    name = str(filename or "").strip()
    if "/" in name or "\\" in name or ".." in name or not _SAFE_NAME_RE.match(name):
        return None
    root = os.path.abspath(exports_dir(owner))
    full = os.path.abspath(os.path.join(root, name))
    if not full.startswith(root + os.sep):
        return None
    return full


#: CSV 公式注入防护：以这些字符开头的文本单元格会被 Excel 当公式执行
_FORMULA_HEADS = ("=", "+", "@", "\t", "\r")


def _csv_safe(v):
    """文本单元格防公式注入；数值原样（负数不能被误伤）。"""
    if not isinstance(v, str) or not v:
        return v
    if v[0] in _FORMULA_HEADS:
        return "'" + v
    if v[0] == "-" and not (len(v) > 1 and (v[1].isdigit() or v[1] == ".")):
        return "'" + v
    return v


def _safe_json_loads(raw):
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or s[0] not in "[{":
        return None
    try:
        return json.loads(s)
    except Exception:
        return None


def coerce_excel_cell(val):
    """将纯数字/千分位数字字符串转为 int/float；保留前导零单号、手机号(>11位或11位中国手机)、日期等为字符串。"""
    if val is None:
        return ""
    if isinstance(val, bool):
        return "是" if val else "否"
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else ""
    if not isinstance(val, str):
        return str(val)
    s = val.strip()
    if not s:
        return ""
    if _INT_PLAIN_RE.match(s) or _INT_COMMA_RE.match(s):
        digits_only = s.lstrip("+-").replace(",", "")
        if len(digits_only) > 1 and digits_only.startswith("0"):
            return val
        if "," not in s and (len(digits_only) > 11 or _CN_MOBILE_RE.match(digits_only)):
            return val
        try:
            return int(s.replace(",", ""))
        except ValueError:
            return val
    if _FLOAT_PLAIN_RE.match(s) or _FLOAT_COMMA_RE.match(s):
        int_part = s.lstrip("+-").split(".", 1)[0].replace(",", "")
        if len(int_part) > 1 and int_part.startswith("0"):
            return val
        try:
            fv = float(s.replace(",", ""))
            return fv if math.isfinite(fv) else val
        except ValueError:
            return val
    return val


def _extract_raw_rows(raw):
    if isinstance(raw, list):
        return raw
    if isinstance(raw, tuple):
        return list(raw)
    if isinstance(raw, str):
        parsed = _safe_json_loads(raw)
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            for k in ("rows",) + _ROW_ALIAS_KEYS:
                if isinstance(parsed.get(k), list):
                    return parsed[k]
    return []


def normalize_export_table(args):
    """归一化导出参数：(headers: list[str], rows: list[list]).

    支持：
    - rows 为二维数组、对象数组、或两者的 JSON 字符串；
    - rows 缺失/为空时按顺序回退检查 data / records / items；
    - headers 为空且 rows 为对象数组时自动从对象键推导表头；
    - 纯数字/千分位数字自动转为 int/float，同时保留前导零单号、手机号、日期为字符串。
    """
    a = args if isinstance(args, dict) else {}
    raw_headers = a.get("headers")
    if isinstance(raw_headers, str):
        parsed_h = _safe_json_loads(raw_headers)
        raw_headers = parsed_h if isinstance(parsed_h, list) else []
    headers = [str(h) for h in (raw_headers or []) if h is not None] if isinstance(raw_headers, (list, tuple)) else []

    raw_rows = _extract_raw_rows(a.get("rows"))
    if not raw_rows:
        for alias in _ROW_ALIAS_KEYS:
            cand = _extract_raw_rows(a.get(alias))
            if cand:
                raw_rows = cand
                break
    if not raw_rows:
        return headers, []

    unwrapped = []
    for item in raw_rows:
        if isinstance(item, str):
            parsed_item = _safe_json_loads(item)
            if isinstance(parsed_item, (list, dict)):
                unwrapped.append(parsed_item)
                continue
        unwrapped.append(item)

    if not headers:
        derived = []
        seen = set()
        for item in unwrapped:
            if isinstance(item, dict):
                for k in item.keys():
                    ks = str(k)
                    if ks not in seen:
                        seen.add(ks)
                        derived.append(ks)
        if derived:
            headers = derived

    norm_rows = []
    for item in unwrapped:
        if isinstance(item, dict):
            if headers:
                norm_rows.append([coerce_excel_cell(item.get(h, "")) for h in headers])
            else:
                norm_rows.append([coerce_excel_cell(v) for v in item.values()])
        elif isinstance(item, (list, tuple)):
            norm_rows.append([coerce_excel_cell(v) for v in item])
        else:
            norm_rows.append([coerce_excel_cell(item)])

    return headers, norm_rows


def export_csv(headers, rows, filename="report.csv", owner=None):
    name = sanitize_filename(filename, "csv")
    path = os.path.join(exports_dir(owner), name)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if headers:
            w.writerow([_csv_safe(str(h)) for h in headers])
        for r in rows or []:
            if isinstance(r, dict) and headers:
                w.writerow([_csv_safe(r.get(h, "")) for h in headers])
            else:
                w.writerow([_csv_safe("" if v is None else v) for v in r])
    _chmod_private(path, 0o600)
    size_bytes = os.path.getsize(path)
    return {"ok": True, "filename": name, "path": path, "format": "csv",
            "rows": len(rows or []), "size_bytes": size_bytes,
            "download_url": "/api/v2/exports/%s/%s" % (_owner_dir(owner), name)}


def _col_letter(idx):
    s = ""
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def _display_width(val):
    if val is None:
        return 0
    if isinstance(val, bool):
        text = "是" if val else "否"
    elif isinstance(val, int):
        text = f"{val:,}"
    elif isinstance(val, float):
        text = f"{val:,.2f}" if math.isfinite(val) else ""
    else:
        text = str(val)
    max_w = 0
    for line in text.splitlines() or [""]:
        w = 0
        for ch in line:
            ea = unicodedata.east_asian_width(ch)
            w += 2 if ea in ("W", "F") or ord(ch) > 127 else 1
        if w > max_w:
            max_w = w
    return max_w


def _clean_xml_text(text):
    return _xml_escape(_XML_BAD_CTRL_RE.sub("", str(text)))


def _cell_xml(row_idx, col_idx, val, style_idx=2, is_header=False, even_row=False):
    ref = f"{_col_letter(col_idx)}{row_idx}"
    if is_header:
        txt = _clean_xml_text("" if val is None else val)
        return f'<c r="{ref}" s="1" t="inlineStr"><is><t xml:space="preserve">{txt}</t></is></c>'
    if val is None:
        st = 4 if even_row else 2
        return f'<c r="{ref}" s="{st}" t="inlineStr"><is><t></t></is></c>'
    if isinstance(val, bool):
        st = 4 if even_row else 2
        txt = "是" if val else "否"
        return f'<c r="{ref}" s="{st}" t="inlineStr"><is><t>{txt}</t></is></c>'
    if isinstance(val, int):
        st = 7 if even_row else 6
        return f'<c r="{ref}" s="{st}"><v>{val}</v></c>'
    if isinstance(val, float):
        if not math.isfinite(val):
            st = 4 if even_row else 2
            return f'<c r="{ref}" s="{st}" t="inlineStr"><is><t></t></is></c>'
        st = 5 if even_row else 3
        return f'<c r="{ref}" s="{st}"><v>{val}</v></c>'
    st = 4 if even_row else style_idx
    txt = _clean_xml_text(val)
    return f'<c r="{ref}" s="{st}" t="inlineStr"><is><t xml:space="preserve">{txt}</t></is></c>'


def _sheet_xml(headers, rows):
    norm_rows = []
    for row in rows or []:
        if isinstance(row, dict) and headers:
            norm_rows.append([row.get(h, "") for h in headers])
        elif isinstance(row, (list, tuple)):
            norm_rows.append(list(row))
        else:
            norm_rows.append([row])

    num_cols = max(
        len(headers or []),
        max((len(r) for r in norm_rows), default=0),
    )
    col_widths = [0] * num_cols
    for c_idx, h in enumerate(headers or []):
        col_widths[c_idx] = max(col_widths[c_idx], _display_width(h))
    for r in norm_rows:
        for c_idx, v in enumerate(r):
            if c_idx < num_cols:
                col_widths[c_idx] = max(col_widths[c_idx], _display_width(v))

    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    ]
    if headers:
        lines.append(
            '<sheetViews><sheetView workbookViewId="0">'
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            '</sheetView></sheetViews>'
        )
    else:
        lines.append('<sheetViews><sheetView workbookViewId="0"/></sheetViews>')
    lines.append('<sheetFormatPr defaultRowHeight="20"/>')
    if num_cols > 0:
        cols_xml = "".join(
            f'<col min="{i + 1}" max="{i + 1}" width="{min(max(col_widths[i] + 4, 10), 42)}" customWidth="1"/>'
            for i in range(num_cols)
        )
        lines.append(f"<cols>{cols_xml}</cols>")

    lines.append("<sheetData>")
    r_idx = 1
    if headers:
        cells = "".join(_cell_xml(r_idx, c_idx, h, is_header=True) for c_idx, h in enumerate(headers))
        lines.append(f'<row r="{r_idx}" ht="26" customHeight="1">{cells}</row>')
        r_idx += 1
    for body_i, vals in enumerate(norm_rows):
        even_row = (body_i % 2 == 1)
        cells = "".join(
            _cell_xml(r_idx, c_idx, v, style_idx=2, even_row=even_row)
            for c_idx, v in enumerate(vals)
        )
        lines.append(f'<row r="{r_idx}" ht="20" customHeight="1">{cells}</row>')
        r_idx += 1
    lines.append("</sheetData>")
    if headers and norm_rows and num_cols > 0:
        last_col = _col_letter(num_cols - 1)
        last_row = 1 + len(norm_rows)
        lines.append(f'<autoFilter ref="A1:{last_col}{last_row}"/>')
    lines.append("</worksheet>")
    return "\n".join(lines)


_CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""

_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

_WB_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="2">
    <font>
      <sz val="10"/>
      <color rgb="FF171916"/>
      <name val="Microsoft YaHei"/>
      <charset val="134"/>
    </font>
    <font>
      <b/>
      <sz val="10"/>
      <color rgb="FF171916"/>
      <name val="Microsoft YaHei"/>
      <charset val="134"/>
    </font>
  </fonts>
  <fills count="4">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF3ECE0"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFAF8F4"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="3">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left/><right/>
      <top style="thin"><color rgb="FFE4DACB"/></top>
      <bottom style="thin"><color rgb="FFCBBBA0"/></bottom>
      <diagonal/>
    </border>
    <border>
      <left/><right/><top/>
      <bottom style="thin"><color rgb="FFEAE5DC"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="8">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="2" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>
    <xf numFmtId="4" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
    <xf numFmtId="0" fontId="0" fillId="3" borderId="2" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>
    <xf numFmtId="4" fontId="0" fillId="3" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
    <xf numFmtId="3" fontId="0" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
    <xf numFmtId="3" fontId="0" fillId="3" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
  </cellXfs>
  <cellStyles count="1">
    <cellStyle name="Normal" xfId="0" builtinId="0"/>
  </cellStyles>
</styleSheet>"""


def export_xlsx(headers, rows, filename="report.xlsx", sheet_name="报表", owner=None):
    name = sanitize_filename(filename, "xlsx")
    path = os.path.join(exports_dir(owner), name)
    safe_sheet = _clean_xml_text(str(sheet_name or "Sheet1")[:31])
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{safe_sheet}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _RELS_XML)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", _WB_RELS_XML)
        zf.writestr("xl/styles.xml", _STYLES_XML)
        zf.writestr("xl/worksheets/sheet1.xml", _sheet_xml(headers, rows))
    _chmod_private(path, 0o600)
    size_bytes = os.path.getsize(path)
    return {"ok": True, "filename": name, "path": path, "format": "xlsx",
            "rows": len(rows or []), "size_bytes": size_bytes,
            "download_url": "/api/v2/exports/%s/%s" % (_owner_dir(owner), name)}
