"""Optional thin MCP adapter over the SQLite index (Windows-hardened stdio + HTTP fallback + healthcheck)."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import io
import os
import sys
from contextlib import suppress
from pathlib import Path
from typing import Literal, Optional

from bsl_index.dependency_graph import (
    DEFAULT_EDGE_BUDGET,
    DEFAULT_EXPANSION_BUDGET,
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_NODE_BUDGET,
    DEFAULT_QUERY_TIMEOUT_MS,
    DEFAULT_RELATION_LIMIT,
    DEFAULT_TRAVERSAL_DEPTH,
    MAX_RELATIONS_PER_EXPANSION,
    get_dependencies,
    get_dependents,
    traverse_dependencies,
)
from bsl_index.discovery import (
    DEFAULT_LIMIT,
    get_entity,
    get_index_manifest,
    get_metadata,
    search_entities,
)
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
from bsl_index.source_retrieval import (
    DEFAULT_COLLECTION_LIMIT,
    DEFAULT_SOURCE_LINE_LIMIT,
    MAX_RETURNED_SOURCE_BYTES,
    get_source,
    get_symbol,
    list_modules,
    list_symbols,
)

SubsScope = Literal["none", "direct", "defined_type", "base_object", "recordset", "all"]
TransportMode = Literal["stdio", "streamable-http", "sse"]
StdioMode = Literal["auto", "sdk", "direct"]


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


def _prepare_windows_stdio() -> None:
    """Force binary mode on Windows stdin/stdout fds to prevent CRLF framing corruption."""
    if sys.platform != "win32":
        return
    try:
        import msvcrt

        for fd in (0, 1):
            with suppress(OSError, ValueError):
                msvcrt.setmode(fd, os.O_BINARY)
    except ImportError:
        pass


def mcp_healthcheck(db_path: str | Path) -> dict[str, object]:
    """Check DB accessibility, schema version, MCP SDK availability, and stdio fd readiness."""
    db_p = Path(db_path).resolve()
    report: dict[str, object] = {
        "ok": False,
        "db_path": db_p.as_posix(),
        "db_exists": db_p.is_file(),
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "fallback_transport": "streamable-http",
    }

    try:
        report["mcp_sdk_version"] = importlib.metadata.version("mcp")
        _load_mcp_server_class()
        report["mcp_sdk_ok"] = True
    except Exception as exc:
        report["mcp_sdk_ok"] = False
        report["mcp_sdk_error"] = str(exc)

    # Check stdin/stdout fd accessibility (without mutating them)
    stdio_ok = True
    stdio_err = None
    try:
        _ = sys.stdin.fileno()
        _ = sys.stdout.fileno()
    except Exception as exc:
        stdio_ok = False
        stdio_err = str(exc)
    report["stdio_fds_ok"] = stdio_ok
    if stdio_err:
        report["stdio_error"] = stdio_err

    if db_p.is_file():
        try:
            conn = connect_db(db_p, readonly=True)
            try:
                stats = get_index_stats(conn)
            finally:
                conn.close()
            report["schema_version"] = stats["meta"].get("schema_version")
            report["counts"] = stats["counts"]
            report["db_ok"] = True
        except Exception as exc:
            report["db_ok"] = False
            report["db_error"] = str(exc)
    else:
        report["db_ok"] = False
        report["db_error"] = "Database file does not exist"

    report["ok"] = bool(report.get("db_ok") and report.get("mcp_sdk_ok"))
    return report


def create_mcp_server(db_path: str | Path, source_root: Optional[str | Path] = None):
    """Create a configured MCP server bound to the given SQLite index and optional authorized source root."""
    ServerCls = _load_mcp_server_class()
    db_p = Path(db_path).resolve()
    src_root_p = Path(source_root) if source_root else None
    mcp = ServerCls("bsl-index")

    @mcp.tool()
    def bsl_trace_posting(
        doc: str,
        reg: Optional[str] = None,
        fmt: str = "md",
        include_subs_scope: SubsScope = "none",
        xml_diff: bool = True,
        evidence_refs_only: bool = False,
        verbose: bool = False,
    ) -> str:
        """Trace 1C document posting: ObjectModule -> mechanisms -> query keys -> register hooks + XML diff + gaps.

        Targeted parameters (preferred over deprecated verbose=True):
        - include_subs_scope: 'none' | 'direct' | 'defined_type' | 'base_object' | 'recordset' | 'all'
        - xml_diff: include RegisterRecords vs static graph reconciliation block (default True)
        - evidence_refs_only: ultra-compact file:line references without verbose lists
        - verbose: [DEPRECATED] full uncompressed dump
        """
        conn = connect_db(db_p, readonly=True)
        try:
            data = trace_posting(
                conn,
                doc_name=doc,
                reg_name=reg,
                include_subs_scope=include_subs_scope,
                include_xml_diff=xml_diff,
            )
        finally:
            conn.close()
        if fmt == "json":
            return format_json(data)
        return format_trace_posting_md(
            data,
            verbose=verbose,
            xml_diff=xml_diff,
            evidence_refs_only=evidence_refs_only,
        )

    @mcp.tool()
    def bsl_lifecycle(
        doc: str,
        group_subs_by: Optional[str] = "source_kind",
        include_subs_scope: SubsScope = "all",
        xml_diff: bool = False,
        evidence_refs_only: bool = False,
        fmt: str = "md",
        verbose: bool = False,
    ) -> str:
        """Inspect 1C document lifecycle handlers, DefinedTypes, EventSubscriptions, and static gaps.

        Targeted parameters (preferred over deprecated verbose=True):
        - include_subs_scope: 'none' | 'direct' | 'defined_type' | 'base_object' | 'recordset' | 'all'
        - xml_diff: include RegisterRecords vs static graph reconciliation block
        - evidence_refs_only: ultra-compact file:line references without verbose lists
        - verbose: [DEPRECATED] full uncompressed dump
        """
        conn = connect_db(db_p, readonly=True)
        try:
            data = doc_lifecycle(
                conn,
                doc_name=doc,
                group_subs_by=group_subs_by,
                include_subs_scope=include_subs_scope,
                include_xml_diff=xml_diff,
            )
        finally:
            conn.close()
        if fmt == "json":
            return format_json(data)
        return format_lifecycle_md(
            data,
            verbose=verbose,
            xml_diff=xml_diff,
            evidence_refs_only=evidence_refs_only,
        )

    @mcp.tool()
    def bsl_gaps(
        doc: Optional[str] = None,
        max_conf: float = 0.8,
        evidence_refs_only: bool = False,
        fmt: str = "md",
        verbose: bool = False,
    ) -> str:
        """List unresolved dynamic dispatch gaps and low-confidence edges for a document or globally.

        - evidence_refs_only: compact file:line refs without long raw expressions
        - verbose: [DEPRECATED] full uncompressed dump
        """
        conn = connect_db(db_p, readonly=True)
        try:
            data = query_gaps(conn, doc_name=doc, max_conf=max_conf)
        finally:
            conn.close()
        if fmt == "json":
            return format_json(data)
        return format_gaps_md(data, verbose=verbose, evidence_refs_only=evidence_refs_only)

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

    @mcp.tool()
    def bsl_get_index_manifest() -> str:
        """Return configuration identity, revisions, coverage, counts, and limitations manifest (read-only)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = get_index_manifest(conn)
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_get_entity(obj_type: str, name: str) -> str:
        """Exact read-only lookup of a metadata entity by (obj_type, name)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = get_entity(conn, obj_type=obj_type, name=name)
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_search_entities(query: str = "", obj_type: Optional[str] = None, limit: int = DEFAULT_LIMIT) -> str:
        """Bounded deterministic search over indexed metadata entities (read-only)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = search_entities(conn, query=query, obj_type=obj_type, limit=limit)
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_get_metadata(obj_type: str, name: str) -> str:
        """Return available extracted metadata for an entity (read-only)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = get_metadata(conn, obj_type=obj_type, name=name)
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_list_modules(
        entity_ref: Optional[str] = None,
        obj_type: Optional[str] = None,
        entity_name: Optional[str] = None,
        module_type: Optional[str] = None,
        module_name: Optional[str] = None,
        limit: int = DEFAULT_COLLECTION_LIMIT,
    ) -> str:
        """List indexed BSL modules with configuration and revision context (read-only, bounded)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = list_modules(
                conn,
                entity_ref=entity_ref,
                obj_type=obj_type,
                entity_name=entity_name,
                module_type=module_type,
                module_name=module_name,
                limit=limit,
            )
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_list_symbols(
        module_ref: str,
        symbol_kind: Optional[str] = None,
        is_export: Optional[bool] = None,
        name_query: Optional[str] = None,
        limit: int = DEFAULT_COLLECTION_LIMIT,
    ) -> str:
        """List indexed BSL symbols within a specific module (read-only, bounded, deterministic)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = list_symbols(
                conn,
                module_ref=module_ref,
                symbol_kind=symbol_kind,
                is_export=is_export,
                name_query=name_query,
                limit=limit,
            )
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_get_symbol(
        module_ref: Optional[str] = None,
        symbol_name: Optional[str] = None,
        symbol_kind: Optional[str] = None,
        symbol_ref: Optional[str] = None,
    ) -> str:
        """Exact lookup of an indexed BSL symbol by symbol_ref or (module_ref, symbol_name, symbol_kind)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = get_symbol(
                conn,
                module_ref=module_ref,
                symbol_name=symbol_name,
                symbol_kind=symbol_kind,
                symbol_ref=symbol_ref,
            )
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_get_source(
        module_ref: Optional[str] = None,
        symbol_ref: Optional[str] = None,
        symbol_name: Optional[str] = None,
        symbol_kind: Optional[str] = None,
        mode: Optional[str] = None,
        start_line: Optional[int] = None,
        end_line: Optional[int] = None,
        max_lines: int = DEFAULT_SOURCE_LINE_LIMIT,
        max_bytes: int = MAX_RETURNED_SOURCE_BYTES,
    ) -> str:
        """Retrieve integrity-verified, bounded BSL source from the server-configured authorized source root.

        Modes: 'SYMBOL_BODY', 'MODULE_LINE_RANGE' (default), or 'MODULE_SOURCE' (still bounded).
        Strict revision matching: returns CONTENT_MISMATCH if observed SHA-256 differs from indexed SHA-256.
        """
        conn = connect_db(db_p, readonly=True)
        try:
            data = get_source(
                conn,
                source_root=src_root_p,
                module_ref=module_ref,
                symbol_ref=symbol_ref,
                symbol_name=symbol_name,
                symbol_kind=symbol_kind,
                mode=mode,
                start_line=start_line,
                end_line=end_line,
                max_lines=max_lines,
                max_bytes=max_bytes,
            )
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_get_dependencies(
        node_ref: str,
        node_kind: str,
        relation_types: Optional[list[str]] = None,
        target_node_kind: Optional[str] = None,
        limit: int = DEFAULT_RELATION_LIMIT,
        max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        query_timeout_ms: int = DEFAULT_QUERY_TIMEOUT_MS,
    ) -> str:
        """Forward dependency lookup returning typed outgoing relationships, provenance, and bounds (read-only)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = get_dependencies(
                conn,
                node_ref=node_ref,
                node_kind=node_kind,
                relation_types=relation_types,
                target_node_kind=target_node_kind,
                limit=limit,
                max_bytes=max_bytes,
                query_timeout_ms=query_timeout_ms,
            )
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_get_dependents(
        node_ref: str,
        node_kind: str,
        relation_types: Optional[list[str]] = None,
        source_node_kind: Optional[str] = None,
        limit: int = DEFAULT_RELATION_LIMIT,
        max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        query_timeout_ms: int = DEFAULT_QUERY_TIMEOUT_MS,
    ) -> str:
        """Reverse dependency lookup returning typed incoming relationships with original direction preserved (read-only)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = get_dependents(
                conn,
                node_ref=node_ref,
                node_kind=node_kind,
                relation_types=relation_types,
                source_node_kind=source_node_kind,
                limit=limit,
                max_bytes=max_bytes,
                query_timeout_ms=query_timeout_ms,
            )
        finally:
            conn.close()
        return format_json(data)

    @mcp.tool()
    def bsl_traverse_dependencies(
        node_ref: str,
        node_kind: str,
        direction: str = "FORWARD",
        relation_types: Optional[list[str]] = None,
        max_depth: int = DEFAULT_TRAVERSAL_DEPTH,
        node_budget: int = DEFAULT_NODE_BUDGET,
        edge_budget: int = DEFAULT_EDGE_BUDGET,
        expansion_budget: int = DEFAULT_EXPANSION_BUDGET,
        relations_per_expansion: int = MAX_RELATIONS_PER_EXPANSION,
        max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        query_timeout_ms: int = DEFAULT_QUERY_TIMEOUT_MS,
    ) -> str:
        """Deterministic bounded BFS dependency traversal with cycle protection and representative evidence paths (read-only)."""
        conn = connect_db(db_p, readonly=True)
        try:
            data = traverse_dependencies(
                conn,
                node_ref=node_ref,
                node_kind=node_kind,
                direction=direction,
                relation_types=relation_types,
                max_depth=max_depth,
                node_budget=node_budget,
                edge_budget=edge_budget,
                expansion_budget=expansion_budget,
                relations_per_expansion=relations_per_expansion,
                max_bytes=max_bytes,
                query_timeout_ms=query_timeout_ms,
            )
        finally:
            conn.close()
        return format_json(data)

    return mcp


async def _run_direct_stdio_async(server) -> None:
    """Serve MCP directly over sys.stdin.buffer / sys.stdout.buffer without fd dup2/SetStdHandle.

    Avoids WinError 5 (Access Denied) on restricted Windows tokens/sandboxes where
    os.dup2 / SetStdHandle / ProactorEventLoop named pipes are blocked.
    """
    import anyio
    from mcp.server.stdio import stdio_server

    stdin_text = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace", newline="\n")
    stdout_text = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", write_through=True, newline="\n")
    async with stdio_server(
        stdin=anyio.wrap_file(stdin_text),
        stdout=anyio.wrap_file(stdout_text),
    ) as (read_stream, write_stream):
        low = getattr(server, "_lowlevel_server", None) or getattr(server, "_mcp_server", server)
        init_opts = low.create_initialization_options()
        await low.run(read_stream, write_stream, init_opts)


def run_mcp_server(
    db_path: str | Path,
    transport: TransportMode = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
    stdio_mode: StdioMode = "auto",
    source_root: Optional[str | Path] = None,
) -> None:
    """Run MCP server over stdio (with Windows WinError 5 hardening) or local HTTP fallback."""
    server = create_mcp_server(db_path, source_root=source_root)

    if transport == "stdio":
        _prepare_windows_stdio()
        if stdio_mode == "direct":
            if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            asyncio.run(_run_direct_stdio_async(server))
            return

        if stdio_mode == "sdk":
            server.run(transport="stdio")
            return

        # auto mode: try standard SDK stdio, fall back cleanly on Windows WinError 5 / PermissionError
        try:
            server.run(transport="stdio")
        except PermissionError:
            if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            asyncio.run(_run_direct_stdio_async(server))
        return

    if transport == "streamable-http":
        if hasattr(server, "run_streamable_http_async"):
            import anyio

            anyio.run(lambda: server.run_streamable_http_async(host=host, port=port, streamable_http_path="/mcp"))
        else:
            server.run(transport="streamable-http")
        return

    if transport == "sse":
        if hasattr(server, "run_sse_async"):
            import anyio

            anyio.run(lambda: server.run_sse_async(host=host, port=port))
        else:
            server.run(transport="sse")
        return

    raise ValueError(f"Unsupported MCP transport: {transport}")


def run_mcp_stdio(db_path: str | Path) -> None:
    """Backward-compatible wrapper for stdio MCP startup."""
    run_mcp_server(db_path, transport="stdio")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="bsl-index MCP server (stdio + HTTP fallback)")
    parser.add_argument(
        "--db",
        default=os.environ.get("BSL_INDEX_DB"),
        help="Path to SQLite index database (or set BSL_INDEX_DB)",
    )
    parser.add_argument(
        "--source-root",
        default=os.environ.get("BSL_SOURCE_ROOT"),
        help="Trusted authorized 1C source root directory (or set BSL_SOURCE_ROOT)",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default=os.environ.get("BSL_INDEX_MCP_TRANSPORT", "stdio"),
        help="MCP transport (default: stdio; fallback: streamable-http)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("BSL_INDEX_MCP_HOST", "127.0.0.1"),
        help="Bind host for HTTP fallback transport (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("BSL_INDEX_MCP_PORT", "8765")),
        help="Bind port for HTTP fallback transport (default: 8765)",
    )
    parser.add_argument(
        "--stdio-mode",
        choices=("auto", "sdk", "direct"),
        default=os.environ.get("BSL_INDEX_MCP_STDIO_MODE", "auto"),
        help="Windows stdio mode: auto (fallback to direct on WinError 5), sdk, or direct",
    )
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="Verify DB, MCP SDK, and stdio descriptors, print JSON report, and exit",
    )
    args = parser.parse_args(argv)
    if not args.db:
        parser.error("--db is required (or set BSL_INDEX_DB)")

    if args.healthcheck:
        report = mcp_healthcheck(args.db)
        print(format_json(report))
        return 0 if report.get("ok") else 1

    run_mcp_server(
        args.db,
        transport=args.transport,
        host=args.host,
        port=args.port,
        stdio_mode=args.stdio_mode,
        source_root=args.source_root,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
