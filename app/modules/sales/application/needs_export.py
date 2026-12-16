"""Needs-analysis exports for the dashboard: one person's version (or unsent answers).

- Excel: a real .xlsx written with the standard library (two right-to-left sheets: answers and
  progress). No spreadsheet dependency.
- PDF: HTML rendered by WeasyPrint with the bundled IBM Plex Sans Arabic (Pango shapes Arabic),
  in the company's colours with its logo next to Mastery's.

Both take the report built by ``NeedsPageService.export_report``.
"""

from __future__ import annotations

import base64
import io
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from jinja2 import Environment, FileSystemLoader, select_autoescape

REPORTS = Path(__file__).resolve().parent.parent / "reports"
STATUS_AR = {"new": "لم يبدأ", "draft": "قيد التعبئة", "submitted": "أُرسل"}
NOT_ANSWERED = "—"

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def filename(report: dict[str, Any], ext: str) -> str:
    slug = re.sub(r"[^a-z0-9-]", "", (report.get("slug") or "").lower()) or report["hash"]
    who = re.sub(r"[^a-z0-9]+", "-", str(report.get("respondent_email") or "").split("@")[0].lower()).strip("-")
    version = f"v{report['version']}" if report.get("version") else ("draft" if report["status"] == "draft" else "")
    return "-".join(part for part in ("needs-analysis", slug, who, version) if part) + f".{ext}"


def _when(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return str(value or "")[:16].replace("T", " ")


# --------------------------------------------------------------------------- xlsx


def _col(i: int) -> str:
    out = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        out = chr(65 + r) + out
    return out


def _cell(ref: str, value: Any, style: int) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'<c r="{ref}" s="{style}"><v>{value}</v></c>'
    text = escape(_CONTROL.sub("", str(value if value is not None else "")))[:32000]
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


def _sheet(rows: list[tuple[list[Any], int]], widths: list[int]) -> str:
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths))
    body = []
    for r, (values, style) in enumerate(rows, start=1):
        cells = "".join(_cell(f"{_col(c)}{r}", v, style) for c, v in enumerate(values) if v not in (None, ""))
        body.append(f'<row r="{r}">{cells}</row>')
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView workbookViewId="0" rightToLeft="1"/></sheetViews>'
        f"<cols>{cols}</cols><sheetData>{''.join(body)}</sheetData></worksheet>"
    )


# styles: 0 text (wrapped, top), 1 header (bold, filled), 2 title (bold, large), 3 label (bold), 4 muted
_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="4"><font><sz val="11"/><name val="Arial"/></font>'
    '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Arial"/></font>'
    '<font><b/><sz val="15"/><name val="Arial"/></font>'
    '<font><b/><sz val="11"/><name val="Arial"/></font></fonts>'
    '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FF17161B"/><bgColor indexed="64"/></patternFill></fill></fills>'
    '<borders count="2"><border/><border><bottom style="thin"><color rgb="FFDDDDDD"/></bottom></border></borders>'
    '<cellStyleXfs count="1"><xf/></cellStyleXfs>'
    '<cellXfs count="5">'
    '<xf xfId="0" fontId="0" fillId="0" borderId="1" applyAlignment="1" applyBorder="1"><alignment wrapText="1" vertical="top" readingOrder="2"/></xf>'
    '<xf xfId="0" fontId="1" fillId="2" borderId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="center" readingOrder="2"/></xf>'
    '<xf xfId="0" fontId="2" fillId="0" borderId="0" applyFont="1" applyAlignment="1"><alignment readingOrder="2"/></xf>'
    '<xf xfId="0" fontId="3" fillId="0" borderId="0" applyFont="1" applyAlignment="1"><alignment vertical="top" readingOrder="2"/></xf>'
    '<xf xfId="0" fontId="0" fillId="0" borderId="1" applyAlignment="1"><alignment wrapText="1" vertical="top" readingOrder="2"/></xf>'
    "</cellXfs>"
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    "</styleSheet>"
)


def xlsx_bytes(report: dict[str, Any]) -> bytes:
    head: list[tuple[list[Any], int]] = [
        ([f"نموذج تحليل الاحتياج — {report.get('company') or ''}"], 2),
        ([], 0),
        (["الحالة", STATUS_AR.get(report["status"], report["status"]), "نسبة الإكمال", f"{report['progress_pct']}%"], 3),
        (["المرسل", report.get("respondent_name") or "", "البريد", report.get("respondent_email") or ""], 3),
        (["المسمى الوظيفي", report.get("respondent_job_title") or "", "الجوال", report.get("respondent_phone") or ""], 3),
        (["النسخة", report.get("version") or "لم تُرسل بعد"], 3),
        (["تاريخ الإرسال" if report.get("submitted_at") else "آخر حفظ",
          _when(report.get("submitted_at") or report.get("updated_at")), "تاريخ التصدير", _when(report["generated_at"])], 3),
        ([], 0),
        (["القسم", "الرقم", "السؤال", "الإجابة"], 1),
    ]
    rows = list(head)
    for block in report["sections"]:
        for item in block["items"]:
            label = item["label"] + (" *" if item["required"] else "")
            rows.append(([f"{block['section']} {block['title']}", item["code"], label,
                          item["value"] if item["value"] is not None else NOT_ANSWERED], 0))
    answers = _sheet(rows, [30, 8, 60, 60])

    progress_rows: list[tuple[list[Any], int]] = [(["الخطوة", "القسم", "المُجاب", "الإجمالي", "الحالة"], 1)]
    for block in report["sections"]:
        state = "مكتملة" if block["answered"] == block["total"] else ("بدأت" if block["answered"] else "لم تبدأ")
        progress_rows.append(([block["title"], block["section"], block["answered"], block["total"], state], 0))
    progress = _sheet(progress_rows, [40, 8, 10, 10, 14])

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                   '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   "</Relationships>")
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                   '<sheets><sheet name="الإجابات" sheetId="1" r:id="rId1"/><sheet name="التقدم" sheetId="2" r:id="rId2"/></sheets>'
                   "</workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                   '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
                   '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                   "</Relationships>")
        z.writestr("xl/styles.xml", _STYLES)
        z.writestr("xl/worksheets/sheet1.xml", answers)
        z.writestr("xl/worksheets/sheet2.xml", progress)
    return buffer.getvalue()


# --------------------------------------------------------------------------- pdf

_env = Environment(loader=FileSystemLoader(str(REPORTS)), autoescape=select_autoescape(["html", "j2"]))


def report_html(report: dict[str, Any]) -> str:
    brand = report.get("brand") or {}
    logo = brand.get("logo")
    return _env.get_template("needs_report.html.j2").render(
        report=report,
        status=STATUS_AR.get(report["status"], report["status"]),
        when=_when,
        primary=brand.get("primary") or "#FF6555",
        ink=brand.get("ink") or "#17161B",
        logo=f"data:{logo[1]};base64,{base64.b64encode(logo[0]).decode()}" if logo else None,
        fonts=(REPORTS / "fonts").as_uri(),
        not_answered=NOT_ANSWERED,
        is_ltr=_is_ltr,
    )


_ARABIC = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")


def _is_ltr(value: Any) -> bool:
    """Values with no Arabic letters (phones, emails, URLs) are laid out left-to-right."""
    text = str(value or "")
    return bool(text.strip()) and not _ARABIC.search(text)


def pdf_bytes(report: dict[str, Any]) -> bytes:
    """CPU-bound (≈0.3–1 s): call it in a thread."""
    from weasyprint import HTML  # imported lazily: needs Pango, present in the image

    return HTML(string=report_html(report), base_url=str(REPORTS)).write_pdf()


XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


async def render(report: dict[str, Any], fmt: str) -> tuple[bytes, str, str]:
    """(body, media type, file name) for ``xlsx`` or ``pdf``."""
    import asyncio

    if fmt == "pdf":
        return await asyncio.to_thread(pdf_bytes, report), "application/pdf", filename(report, "pdf")
    return xlsx_bytes(report), XLSX_TYPE, filename(report, "xlsx")


__all__ = ["XLSX_TYPE", "filename", "pdf_bytes", "render", "report_html", "xlsx_bytes"]
