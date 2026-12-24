"""CLI entry point for bsl-index."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Optional

from bsl_index.formatters import (
    format_gaps_md,
    format_json,
    format_lifecycle_md,
    format_trace_posting_md,
)
from bsl_index.indexer import run_index
from bsl_index.queries import doc_lifecycle, query_gaps, trace_posting
from bsl_index.schema import connect_db

SUBS_SCOPES = ("none", "direct", "defined_type", "base_object", "recordset", "all")


def _ensure_utf8_stdout() -> None:
    """Ensure Cyrillic output prints cleanly on Windows consoles (never call for MCP stdio)."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bsl-index",
        description="Incremental 1C (XML + BSL) configuration indexer into SQLite",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # index
    p_idx = sub.add_parser("index", help="Build or incrementally update SQLite index from 1C src/ export")
    p_idx.add_argument("--src", required=True, help="Path to 1C configuration export src/ directory")
    p_idx.add_argument("--db", required=True, help="Path to target SQLite database file")
    p_idx.add_argument("--rules", default=None, help="Optional YAML/JSON dispatch rules file")
    p_idx.add_argument(
        "--workers",
        type=int,
        default=max(1, min(8, (os.cpu_count() or 2))),
        help="Parallel worker count for BSL parsing",
    )
    p_idx.add_argument("--vacuum", action="store_true", help="Run SQLite VACUUM after indexing to compact DB")
    p_idx.add_argument("--format", choices=("md", "json"), default="md", help="Output format")

    # trace-posting
    p_tp = sub.add_parser("trace-posting", help="Trace document posting chain, mechanisms, query flows, XML diff, and hooks")
    p_tp.add_argument("--db", required=True, help="Path to SQLite index database")
    p_tp.add_argument("--doc", required=True, help="Document name (e.g. ЭтапПроизводства2_2)")
    p_tp.add_argument("--reg", default=None, help="Optional register name filter")
    p_tp.add_argument("--format", choices=("md", "json"), default="md", help="Output format")
    p_tp.add_argument(
        "--include-subs-scope",
        choices=SUBS_SCOPES,
        default="none",
        help="Include EventSubscriptions slice (default: none)",
    )
    p_tp.add_argument(
        "--xml-diff",
        dest="xml_diff",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include XML RegisterRecords vs static graph diff block (default: True)",
    )
    p_tp.add_argument(
        "--evidence-refs-only",
        action="store_true",
        help="Return ultra-compact file:line references without long lists",
    )
    p_tp.add_argument(
        "--verbose",
        "--full",
        dest="verbose",
        action="store_true",
        help="[DEPRECATED: prefer targeted flags] Show full uncompressed detail",
    )

    # lifecycle
    p_lc = sub.add_parser("lifecycle", help="Show document ObjectModule handlers, DefinedTypes, and EventSubscriptions")
    p_lc.add_argument("--db", required=True, help="Path to SQLite index database")
    p_lc.add_argument("--doc", required=True, help="Document name")
    p_lc.add_argument(
        "--group-subs-by",
        choices=("source_kind", "event"),
        default=None,
        help="Group subscriptions by source_kind or event",
    )
    p_lc.add_argument(
        "--include-subs-scope",
        choices=SUBS_SCOPES,
        default="all",
        help="Filter subscriptions slice (default: all)",
    )
    p_lc.add_argument(
        "--xml-diff",
        dest="xml_diff",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Include XML RegisterRecords vs static graph diff block (default: False)",
    )
    p_lc.add_argument(
        "--evidence-refs-only",
        action="store_true",
        help="Return ultra-compact file:line references without long lists",
    )
    p_lc.add_argument("--format", choices=("md", "json"), default="md", help="Output format")
    p_lc.add_argument(
        "--verbose",
        "--full",
        dest="verbose",
        action="store_true",
        help="[DEPRECATED: prefer targeted flags] Show full uncompressed detail",
    )

    # gaps
    p_gaps = sub.add_parser("gaps", help="List static analysis gaps and low-confidence edges")
    p_gaps.add_argument("--db", required=True, help="Path to SQLite index database")
    p_gaps.add_argument("--doc", default=None, help="Optional Document name filter")
    p_gaps.add_argument("--max-conf", type=float, default=0.8, help="Max edge confidence threshold (default 0.8)")
    p_gaps.add_argument(
        "--evidence-refs-only",
        action="store_true",
        help="Return ultra-compact file:line references without long expressions",
    )
    p_gaps.add_argument("--format", choices=("md", "json"), default="md", help="Output format")
    p_gaps.add_argument(
        "--verbose",
        "--full",
        dest="verbose",
        action="store_true",
        help="[DEPRECATED: prefer targeted flags] Show full uncompressed detail",
    )

    # mcp
    p_mcp = sub.add_parser("mcp", help="Run optional thin MCP server (stdio + HTTP fallback + healthcheck)")
    p_mcp.add_argument(
        "--db",
        default=os.environ.get("BSL_INDEX_DB"),
        help="Path to SQLite index database (or set BSL_INDEX_DB)",
    )
    p_mcp.add_argument(
        "--source-root",
        default=os.environ.get("BSL_SOURCE_ROOT"),
        help="Trusted authorized 1C source root directory (or set BSL_SOURCE_ROOT)",
    )
    p_mcp.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default=os.environ.get("BSL_INDEX_MCP_TRANSPORT", "stdio"),
        help="MCP transport (default: stdio; fallback: streamable-http)",
    )
    p_mcp.add_argument(
        "--host",
        default=os.environ.get("BSL_INDEX_MCP_HOST", "127.0.0.1"),
        help="Bind host for HTTP fallback transport (default: 127.0.0.1)",
    )
    p_mcp.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("BSL_INDEX_MCP_PORT", "8765")),
        help="Bind port for HTTP fallback transport (default: 8765)",
    )
    p_mcp.add_argument(
        "--stdio-mode",
        choices=("auto", "sdk", "direct"),
        default=os.environ.get("BSL_INDEX_MCP_STDIO_MODE", "auto"),
        help="Windows stdio mode: auto (fallback to direct on WinError 5), sdk, or direct",
    )
    p_mcp.add_argument(
        "--healthcheck",
        action="store_true",
        help="Check DB, MCP SDK, and stdio descriptors, print JSON report, and exit",
    )

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Never touch stdout text wrapping when running MCP stdio JSON-RPC framing!
    if args.command != "mcp" or args.healthcheck:
        _ensure_utf8_stdout()

    if args.command == "index":
        stats = run_index(
            src_path=args.src,
            db_path=args.db,
            rules_path=args.rules,
            workers=args.workers,
            vacuum=args.vacuum,
        )
        payload = {
            "xml_scanned": stats.xml_scanned,
            "xml_updated": stats.xml_updated,
            "xml_skipped": stats.xml_skipped,
            "bsl_scanned": stats.bsl_scanned,
            "bsl_updated": stats.bsl_updated,
            "bsl_skipped": stats.bsl_skipped,
            "files_deleted": stats.files_deleted,
            "symbols_total": stats.symbols_total,
            "calls_total": stats.calls_total,
            "edges_total": stats.edges_total,
            "gaps_total": stats.gaps_total,
            "elapsed_sec": stats.elapsed_sec,
        }
        if args.format == "json":
            print(format_json(payload))
        else:
            print(
                f"Indexed `{args.src}` -> `{args.db}` in {stats.elapsed_sec}s\n"
                f"- XML: scanned={stats.xml_scanned}, updated={stats.xml_updated}, skipped={stats.xml_skipped}\n"
                f"- BSL: scanned={stats.bsl_scanned}, updated={stats.bsl_updated}, skipped={stats.bsl_skipped}, deleted={stats.files_deleted}\n"
                f"- Graph: symbols={stats.symbols_total}, calls={stats.calls_total}, edges={stats.edges_total}, gaps={stats.gaps_total}"
            )
        return 0

    if args.command == "trace-posting":
        conn = connect_db(args.db, readonly=True)
        try:
            data = trace_posting(
                conn,
                doc_name=args.doc,
                reg_name=args.reg,
                include_subs_scope=args.include_subs_scope,
                include_xml_diff=args.xml_diff,
            )
        finally:
            conn.close()
        if args.format == "json":
            print(format_json(data))
        else:
            print(
                format_trace_posting_md(
                    data,
                    verbose=args.verbose,
                    xml_diff=args.xml_diff,
                    evidence_refs_only=args.evidence_refs_only,
                )
            )
        return 0

    if args.command == "lifecycle":
        conn = connect_db(args.db, readonly=True)
        try:
            data = doc_lifecycle(
                conn,
                doc_name=args.doc,
                group_subs_by=args.group_subs_by,
                include_subs_scope=args.include_subs_scope,
                include_xml_diff=args.xml_diff,
            )
        finally:
            conn.close()
        if args.format == "json":
            print(format_json(data))
        else:
            print(
                format_lifecycle_md(
                    data,
                    verbose=args.verbose,
                    xml_diff=args.xml_diff,
                    evidence_refs_only=args.evidence_refs_only,
                )
            )
        return 0

    if args.command == "gaps":
        conn = connect_db(args.db, readonly=True)
        try:
            data = query_gaps(conn, doc_name=args.doc, max_conf=args.max_conf)
        finally:
            conn.close()
        if args.format == "json":
            print(format_json(data))
        else:
            print(format_gaps_md(data, verbose=args.verbose, evidence_refs_only=args.evidence_refs_only))
        return 0

    if args.command == "mcp":
        if not args.db:
            parser.error("mcp requires --db (or BSL_INDEX_DB env var)")
        from bsl_index.mcp_server import mcp_healthcheck, run_mcp_server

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

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
