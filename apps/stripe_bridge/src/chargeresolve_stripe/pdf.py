"""Evidence documents as PDFs, for Stripe's file fields: a title, sections of text, and each
cited source as what it is ("Tracking event 4: 2026-11-12, delivered, Portland, OR"), with
the link to its document when it has one. Plain layout, one of Stripe's accepted types."""

from collections.abc import Sequence
from dataclasses import dataclass, field

from fpdf import FPDF

# The PDF's built-in fonts cover Latin-1 only: typographic punctuation is replaced.
# Left and right single quotes, double quotes, and the en and em dashes, by code point.
PLAIN = {0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x2013: "-", 0x2014: "-"}


@dataclass
class Section:
    heading: str
    text: str = ""
    sources: Sequence[tuple[str, str | None]] = field(default_factory=list)  # label, link


def render(title: str, subtitle: str, sections: Sequence[Section]) -> bytes:
    pdf = FPDF(format="Letter")
    pdf.set_margins(20, 20, 20)
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.multi_cell(0, 8, _plain(title), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    pdf.multi_cell(0, 5, _plain(subtitle), new_x="LMARGIN", new_y="NEXT")
    for section in sections:
        pdf.ln(4)
        pdf.set_font("Helvetica", "B", 11)
        pdf.multi_cell(0, 6, _plain(section.heading), new_x="LMARGIN", new_y="NEXT")
        if section.text:
            pdf.set_font("Helvetica", "", 10)
            pdf.multi_cell(0, 5, _plain(section.text), new_x="LMARGIN", new_y="NEXT")
        if section.sources:
            pdf.set_font("Helvetica", "I", 9)
            pdf.multi_cell(0, 5, "Records:", new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 9)
            for label, link in section.sources:
                line = f"- {label}" + (f" ({link})" if link else "")
                pdf.multi_cell(0, 5, _plain(line), new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def _plain(text: str) -> str:
    text = text.translate(PLAIN).replace("…", "...")
    return text.encode("latin-1", "replace").decode("latin-1")
