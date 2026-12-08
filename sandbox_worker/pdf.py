"""Render plain structured text to PDF without filesystem or network inputs."""
from __future__ import annotations

from datetime import datetime
from io import BytesIO
from typing import Any, Dict, List

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase._fontdata import standardFonts
from reportlab.pdfbase.cidfonts import UnicodeCIDFont, allowedTypeFaces
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer


def _font_name(name: str) -> str:
    # Fixed ReportLab fonts only; never accept font paths or URLs.
    if not isinstance(name, str) or name not in (*standardFonts, *allowedTypeFaces):
        raise ValueError("PDF font must be a standard or built-in CJK CID font")
    if name in allowedTypeFaces:
        try:
            pdfmetrics.getFont(name)
        except KeyError:
            pdfmetrics.registerFont(UnicodeCIDFont(name))
    return name


class _LimitedBuffer(BytesIO):
    def __init__(self, max_bytes: int):
        super().__init__()
        self.max_bytes = max_bytes

    def write(self, data):
        if self.tell() + len(data) > self.max_bytes:
            raise ValueError("PDF output exceeds the configured size limit")
        return super().write(data)


def validate_input(title: str, sections: list, font_name: str) -> None:
    if not isinstance(title, str) or not title.strip():
        raise ValueError("PDF title must be non-empty text")
    if not isinstance(sections, list) or not sections:
        raise ValueError("PDF sections must be a non-empty array")
    for section in sections:
        if (not isinstance(section, dict) or not {'heading', 'body'}.issubset(section)
                or set(section) - {'heading', 'body', 'citations'}):
            raise ValueError("PDF sections must contain only heading, body and citations")
        if not isinstance(section['heading'], str) or not isinstance(section['body'], str):
            raise ValueError("PDF section heading and body must be text")
        citations = section.get('citations', [])
        if not isinstance(citations, list) or any(not isinstance(c, str) for c in citations):
            raise ValueError("PDF citations must be an array of text labels")
    _font_name(font_name)


def _styles(name: str) -> Dict[str, ParagraphStyle]:
    """Build the four paragraph styles we use, all CJK-safe."""
    base = getSampleStyleSheet()["Normal"]
    font_name = _font_name(name)
    return {
        "title": ParagraphStyle(
            "TitleCJK", parent=base,
            fontName=font_name, fontSize=20, leading=26,
            spaceAfter=14, textColor=colors.HexColor("#1a1a1a"),
        ),
        "h1": ParagraphStyle(
            "H1CJK", parent=base,
            fontName=font_name, fontSize=14, leading=18,
            keepWithNext=True,
            spaceBefore=10, spaceAfter=6, textColor=colors.HexColor("#0a3d8a"),
        ),
        "body": ParagraphStyle(
            "BodyCJK", parent=base,
            fontName=font_name, fontSize=11, leading=16, spaceAfter=4,
        ),
        "citation": ParagraphStyle(
            "CitationCJK", parent=base,
            fontName=font_name, fontSize=9, leading=12,
            textColor=colors.HexColor("#666666"), leftIndent=10,
        ),
    }


def _escape_xml(s: str) -> str:
    """reportlab Paragraph parses HTML-ish tags — escape to plain text."""
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _build_story(
    title: str,
    sections: List[Dict[str, Any]],
    styles: Dict[str, ParagraphStyle],
) -> List[Any]:
    story: List[Any] = []
    story.append(Paragraph(_escape_xml(title), styles["title"]))
    story.append(Spacer(1, 6))
    story.append(Paragraph(
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        styles["citation"],
    ))
    story.append(Spacer(1, 12))

    for idx, sec in enumerate(sections, start=1):
        heading = str(sec.get("heading", f"Section {idx}"))
        body = str(sec.get("body", ""))
        citations = sec.get("citations") or []

        story.append(Paragraph(f"{idx}. {_escape_xml(heading)}", styles["h1"]))

        # Render each non-empty paragraph in body separately for nicer flow
        for para in body.split("\n\n"):
            para = para.strip()
            if not para:
                continue
            # Convert single newlines to <br/> so manual line breaks survive
            html_safe = _escape_xml(para).replace("\n", "<br/>")
            story.append(Paragraph(html_safe, styles["body"]))

        if citations:
            story.append(Spacer(1, 4))
            for i, c in enumerate(citations, start=1):
                story.append(Paragraph(
                    f"[{i}] {_escape_xml(str(c))}",
                    styles["citation"],
                ))

        story.append(Spacer(1, 10))

    return story


def render(title: str, sections: list[dict], font_name: str, max_bytes: int) -> bytes:
    """Return bounded PDF bytes; the host alone chooses where to publish them."""
    validate_input(title, sections, font_name)
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("PDF size limit must be a positive integer")
    buffer = _LimitedBuffer(max_bytes)
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=2 * cm, rightMargin=2 * cm,
                            topMargin=2 * cm, bottomMargin=2 * cm, title=title)
    doc.build(_build_story(title, sections, _styles(font_name)))
    return buffer.getvalue()
