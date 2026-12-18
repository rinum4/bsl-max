"""Optional thin stdio MCP adapter over the SQLite index."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Optional

from bsl_index.formatters import (
    format_gaps_md,
    format_json,
    format_lifecycle_md,
    format_trace_posting_md,
)
from bsl_index.queries import (
    doc_lifecycle,
    get_index_stats,
    query_gaps,
    search_symbols,
    trace_posting,
)
from bsl_index.schema import connect_db


def _load_mcp_server_class():
    """Support both mcp>=2.0 (MCPServer) and mcp 1.x (FastMCP)."""
    try:
        from mcp.server.mcpserver import MCPServer  # type: ignore[import-not-found]

        return MCPServer
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP  # type: ignore[import-not-found]

            return FastMCP
        except ImportError as exc:
            raise RuntimeError(
                "Optional dependency 'mcp' is not installed. Install with: pip install 'bsl-index[mcp]'"
            ) from exc


def create_mcp_server(db_path: str | Path):
    """Create a configured stdio MCP server bound to the given SQLite index."""
    ServerCls = _load_mcp_server_class()
    db_p = Path(db_path).resolve()
    mcp = ServerCls("bsl-index")

    @mcp.tool()
    def bsl_trace_posting(doc: str, reg: Optional[str] = None, fmt: str = "md", verbose: bool = False) -> str:
        """Trace end-to-end 1C document posting flow: ObjectModule -> mechanisms -> query keys -> register hooks + gaps."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = trace_posting(conn, doc_name=doc, reg_name=reg)
        finally:
            conn.close()
        return format_json(data) if fmt == "json" else format_trace_posting_md(data, verbose=verbose)

    @mcp.tool()
    def bsl_lifecycle(
        doc: str,
        group_subs_by: Optional[str] = "source_kind",
        fmt: str = "md",
        verbose: bool = False,
    ) -> str:
        """Inspect 1C document lifecycle handlers, DefinedTypes, EventSubscriptions, and static gaps."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = doc_lifecycle(conn, doc_name=doc, group_subs_by=group_subs_by)
        finally:
            conn.close()
        return format_json(data) if fmt == "json" else format_lifecycle_md(data, verbose=verbose)

    @mcp.tool()
    def bsl_gaps(
        doc: Optional[str] = None,
        max_conf: float = 0.8,
        fmt: str = "md",
        verbose: bool = False,
    ) -> str:
        """List unresolved dynamic dispatch gaps and low-confidence edges for a document or globally."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = query_gaps(conn, doc_name=doc, max_conf=max_conf)
        finally:
            conn.close()
        return format_json(data) if fmt == "json" else format_gaps_md(data, verbose=verbose)

    @mcp.tool()
    def bsl_search_symbols(query: str, limit: int = 30) -> str:
        """Search indexed BSL procedures/functions by module or symbol name substring."""
        conn = connect_db(db_p, readonly=True)
        try:
            items = search_symbols(conn, query=query, limit=limit)
        finally:
            conn.close()
        return format_json({"query": query, "count": len(items), "symbols": items})

    @mcp.tool()
    def bsl_index_stats() -> str:
        """Return compact summary statistics for the SQLite 1C index."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = get_index_stats(conn)
        finally:
            conn.close()
        return format_json(data)

    return mcp


def run_mcp_stdio(db_path: str | Path) -> None:
    server = create_mcp_server(db_path)
    server.run(transport="stdio")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="bsl-index stdio MCP server")
    parser.add_argument("--db", required=True, help="Path to SQLite index database")
    args = parser.parse_args(argv)
    run_mcp_stdio(args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
