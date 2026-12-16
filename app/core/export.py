#!/usr/bin/env python3
"""纯标准库报表导出（CSV UTF-8 BOM + 最小标准 OOXML XLSX）。"""
import csv
import datetime
import os
import re
import threading
import time
import zipfile
from xml.sax.saxutils import escape as _xml_escape

from . import config as cfgmod

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\u4e00-\u9fff-]{1,120}\.(xlsx|csv)$")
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
    return {"ok": True, "filename": name, "path": path, "format": "csv",
            "rows": len(rows or []),
            "download_url": "/api/v2/exports/%s/%s" % (_owner_dir(owner), name)}


def _col_letter(idx):
    s = ""
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def _cell_xml(row_idx, col_idx, val):
    ref = f"{_col_letter(col_idx)}{row_idx}"
    if val is None:
        return f'<c r="{ref}" t="inlineStr"><is><t></t></is></c>'
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f'<c r="{ref}"><v>{val}</v></c>'
    txt = _xml_escape(str(val))
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{txt}</t></is></c>'


def _sheet_xml(headers, rows):
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        "<sheetData>",
    ]
    r_idx = 1
    if headers:
        cells = "".join(_cell_xml(r_idx, c_idx, str(h)) for c_idx, h in enumerate(headers))
        lines.append(f'<row r="{r_idx}">{cells}</row>')
        r_idx += 1
    for row in rows or []:
        vals = [row.get(h, "") for h in headers] if (isinstance(row, dict) and headers) else list(row)
        cells = "".join(_cell_xml(r_idx, c_idx, v) for c_idx, v in enumerate(vals))
        lines.append(f'<row r="{r_idx}">{cells}</row>')
        r_idx += 1
    lines.append("</sheetData></worksheet>")
    return "\n".join(lines)


_CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""

_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

_WB_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""


def export_xlsx(headers, rows, filename="report.xlsx", sheet_name="报表", owner=None):
    name = sanitize_filename(filename, "xlsx")
    path = os.path.join(exports_dir(owner), name)
    safe_sheet = _xml_escape(str(sheet_name or "Sheet1")[:31])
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
        zf.writestr("xl/worksheets/sheet1.xml", _sheet_xml(headers, rows))
    _chmod_private(path, 0o600)
    return {"ok": True, "filename": name, "path": path, "format": "xlsx",
            "rows": len(rows or []),
            "download_url": "/api/v2/exports/%s/%s" % (_owner_dir(owner), name)}
