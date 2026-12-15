#!/usr/bin/env python3
"""纯标准库报表导出（CSV UTF-8 BOM + 最小标准 OOXML XLSX）。"""
import csv
import datetime
import os
import re
import zipfile
from xml.sax.saxutils import escape as _xml_escape

from . import config as cfgmod

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\u4e00-\u9fff-]{1,120}\.(xlsx|csv)$")


def exports_dir():
    d = os.path.join(cfgmod.data_dir(), "exports")
    os.makedirs(d, exist_ok=True)
    return d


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


def safe_export_path(filename):
    """严格防止路径穿越，仅允许 exports 目录内合法文件名。"""
    name = str(filename or "").strip()
    if "/" in name or "\\" in name or ".." in name or not _SAFE_NAME_RE.match(name):
        return None
    root = os.path.abspath(exports_dir())
    full = os.path.abspath(os.path.join(root, name))
    if not full.startswith(root + os.sep):
        return None
    return full


def export_csv(headers, rows, filename="report.csv"):
    name = sanitize_filename(filename, "csv")
    path = os.path.join(exports_dir(), name)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if headers:
            w.writerow([str(h) for h in headers])
        for r in rows or []:
            if isinstance(r, dict) and headers:
                w.writerow([r.get(h, "") for h in headers])
            else:
                w.writerow(["" if v is None else v for v in r])
    return {"ok": True, "filename": name, "path": path, "format": "csv",
            "rows": len(rows or []), "download_url": f"/api/v2/exports/{name}"}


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


def export_xlsx(headers, rows, filename="report.xlsx", sheet_name="报表"):
    name = sanitize_filename(filename, "xlsx")
    path = os.path.join(exports_dir(), name)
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
    return {"ok": True, "filename": name, "path": path, "format": "xlsx",
            "rows": len(rows or []), "download_url": f"/api/v2/exports/{name}"}
