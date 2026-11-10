"""Knowledge search returns evidence without invoking Agent or writing chat state."""

from __future__ import annotations

from app.runtime.tools import register_tool


@register_tool(
    name="search_knowledge_base",
    description=(
        "Search the finance knowledge base (SEC filings + financial news) "
        "with a natural language query. Returns relevant source evidence and "
        "citations. Use this when you need factual information about a company's "
        "filings, earnings, risks, or recent news. Call multiple times with "
        "different queries to cover multiple angles."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Natural language search query, e.g. 'AAPL Q1 revenue guidance' "
                    "or 'NVIDIA risk factors related to China export controls'"
                ),
            },
        },
        "required": ["query"],
    },
)
def search_knowledge_base(query: str) -> dict:
    from app.runtime.retrieval.service import get_retrieval_service

    return get_retrieval_service().search(query)
