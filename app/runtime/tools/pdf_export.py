"""Registered PDF tool; rendering executes in Docker before host publication."""
from app.runtime.tools import register_tool
from app.config import settings
from app.runtime.sandbox.tools import generate_pdf as _sandbox_generate_pdf


@register_tool(
    name="generate_pdf",
    description=(
        "Generate a PDF report from a structured title + sections payload. "
        "Use this when the user asks for a downloadable PDF, report, or document. "
        "Each section has a heading (required), body (required, plain text or "
        "simple paragraphs separated by blank lines), and optional citations "
        "(list of source labels). Returns the saved file path."
    ),
    parameters={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Main title shown on the first page.",
            },
            "sections": {
                "type": "array",
                "minItems": 1,
                "description": "Ordered list of report sections.",
                "items": {
                    "type": "object",
                    "properties": {
                        "heading": {"type": "string"},
                        "body": {"type": "string"},
                        "citations": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Source labels, e.g. 'AAPL 10-K 2024 Item 1A'",
                        },
                    },
                    "required": ["heading", "body"],
                },
            },
            "filename": {
                "type": "string",
                "description": "Optional custom file stem (no .pdf suffix). "
                               "If omitted, a slug is derived from the title.",
            },
        },
        "required": ["title", "sections"],
    },
)
def generate_pdf(title, sections, filename=None, *, config=settings) -> dict:
    return _sandbox_generate_pdf(title, sections, filename, config=config)
