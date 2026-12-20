"""ATS-friendly single-column resume DOCX (no tables, no images, standard headings)."""
from __future__ import annotations

import logging
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches, Pt

from src.config import Profile, parse_ym

log = logging.getLogger(__name__)


def _fmt_date(value: str) -> str:
    if str(value).lower() in ("present", "current", "now", ""):
        return "Present"
    d = parse_ym(value)
    return d.strftime("%b %Y") if d else str(value)


def _heading(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(8)
    p.paragraph_format.space_after = Pt(2)
    run = p.add_run(text.upper())
    run.bold = True
    run.font.size = Pt(11.5)


def build(tailored, prof: Profile, path: Path) -> Path:
    doc = Document()
    for section in doc.sections:
        section.top_margin = section.bottom_margin = Inches(0.6)
        section.left_margin = section.right_margin = Inches(0.7)
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)
    normal.paragraph_format.space_after = Pt(1)

    name = doc.add_paragraph()
    name.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = name.add_run(prof.name)
    run.bold = True
    run.font.size = Pt(18)
    contact = " | ".join(filter(None, [prof.location, prof.phone, prof.email, prof.linkedin, prof.github, prof.website]))
    c = doc.add_paragraph(contact)
    c.alignment = WD_ALIGN_PARAGRAPH.CENTER

    _heading(doc, "Professional Summary")
    doc.add_paragraph(tailored.summary)

    _heading(doc, "Skills")
    doc.add_paragraph(", ".join(tailored.skills))

    _heading(doc, "Professional Experience")
    for role in tailored.roles:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(4)
        p.add_run(f"{role.title} — {role.company}").bold = True
        p.add_run(f"    {', '.join(filter(None, [role.location]))}  |  {_fmt_date(role.start)} – {_fmt_date(role.end)}")
        for bullet in role.bullets:
            doc.add_paragraph(bullet, style="List Bullet")

    if prof.projects:
        _heading(doc, "Projects")
        for proj in prof.projects:
            p = doc.add_paragraph(style="List Bullet")
            p.add_run(proj.name).bold = True
            tech = f" ({', '.join(proj.tech)})" if proj.tech else ""
            p.add_run(f"{tech}: {proj.description}" if proj.description else tech)

    if prof.education:
        _heading(doc, "Education")
        for edu in prof.education:
            doc.add_paragraph(", ".join(filter(None, [edu.degree, edu.institution, edu.location, edu.year])))

    if prof.certifications:
        _heading(doc, "Certifications")
        for cert in prof.certifications:
            doc.add_paragraph(cert, style="List Bullet")

    if prof.languages:
        _heading(doc, "Languages")
        doc.add_paragraph(", ".join(prof.languages))

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    return path


def to_pdf(docx_path: Path) -> Path | None:
    """Convert via Microsoft Word (docx2pdf). Returns None when Word isn't available."""
    pdf_path = docx_path.with_suffix(".pdf")
    try:
        import pythoncom  # noqa: F401  (present with pywin32, required by docx2pdf on Windows)
        from docx2pdf import convert

        pythoncom.CoInitialize()
        try:
            convert(str(docx_path), str(pdf_path))
        finally:
            pythoncom.CoUninitialize()
        return pdf_path if pdf_path.exists() else None
    except Exception as exc:
        log.info("PDF conversion skipped (%s); DOCX will be used", exc)
        return None
