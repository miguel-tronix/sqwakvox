"""MCP Server: chunked retrieval for large SWE documents.

Lets the agent search a parsed document's sections (BM25 over a local SQLite
FTS5 index — see :mod:`sqwakvox.domains.swe.retrieval`) instead of having the
whole book stuffed into its context.

Launch with:
    python -m sqwakvox.mcp_retrieval_server
"""

from __future__ import annotations

import json
import logging

from fastmcp import FastMCP

from sqwakvox.domains.swe import retrieval
from sqwakvox.mcp_http import run_mcp_cli, trace_mcp_tool

logger = logging.getLogger(__name__)

mcp = FastMCP("sqwakvox-retrieval")


def _trace_tool(tool_name: str, fn: object) -> str:
    """Record tool usage in telemetry, then run *fn*."""
    return trace_mcp_tool(
        tool_name,
        fn,  # type: ignore[arg-type]
        span_name="sqwakvox.mcp.retrieval",
        log_label="Retrieval",
        tool_logger=logger,
    )


def _clamp_int(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))


_QUERY_MAX_CHARS = 8_000
_K_MIN, _K_MAX = 1, 50


@mcp.tool(
    name="search_document",
    description=(
        "Search the sections of a loaded SWE document. Args: document_id (the "
        "file name shown in the document context, e.g. 'Refactoring.epub'), "
        "query (free text), k (max results, default 5, clamped 1-50). Returns "
        "matching chunks of the document. Use this for large documents whose "
        "full content is not in the context."
    ),
    annotations={"readOnlyHint": True},
)
def search_document(document_id: str, query: str, k: int = 5) -> str:
    """Return top-k matching chunks of *document_id* for *query*."""

    def _run() -> str:
        safe_query = query[:_QUERY_MAX_CHARS]
        safe_k = _clamp_int(k, _K_MIN, _K_MAX)
        results = retrieval.search_document(document_id, safe_query, k=safe_k)
        return json.dumps(results, indent=2)

    return _trace_tool("search_document", _run)


@mcp.tool(
    name="index_info",
    description=(
        "Report how many chunks of a document are indexed (0 = not indexed / "
        "not found). Args: document_id."
    ),
    annotations={"readOnlyHint": True},
)
def index_info(document_id: str) -> str:
    """Return the chunk count for *document_id*."""

    def _run() -> str:
        count = retrieval.count_chunks(document_id)
        return json.dumps({"document_id": document_id, "chunks": count})

    return _trace_tool("index_info", _run)


@mcp.tool(
    name="list_indexed_documents",
    description="List every indexed document with its chunk count.",
    annotations={"readOnlyHint": True},
)
def list_indexed_documents() -> str:
    """Return the list of indexed documents."""

    def _run() -> str:
        docs = [
            {"document_id": doc_id, "chunks": count} for doc_id, count in retrieval.list_documents()
        ]
        return json.dumps(docs, indent=2)

    return _trace_tool("list_indexed_documents", _run)


# --------------------------------------------------------------------------- #
# Entry-point
# --------------------------------------------------------------------------- #


def main() -> None:
    """Run the retrieval MCP server (default: stdio; HTTP needs opt-in)."""
    run_mcp_cli(mcp, server_name="retrieval", description="Sqwakvox retrieval MCP server")


if __name__ == "__main__":
    main()
