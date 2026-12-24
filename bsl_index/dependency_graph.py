"""Read-only, typed, configuration-aware, revision-aware, bounded dependency graph services (BSL-004).

Reuses the existing persistent SQLite relational graph (`edges`, `symbols`, `files`,
`metadata_objects`, `register_records`, `defined_type_members`, `doc_mechanisms`,
`mechanism_map`, `mechanism_registers`, `query_table_flows`, `gaps`) without creating
a separate graph database or duplicating edges.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import deque
from typing import Any, Optional

from bsl_index.discovery import MAX_QUERY_LEN, get_discovery_context
from bsl_index.source_retrieval import _build_symbol_ref, _looks_like_filesystem_path
from bsl_index.utils import normalize_display_path

CONTRACT_VERSION = "0.4.0"

# Resource governance defaults (Phase H)
DEFAULT_RELATION_LIMIT = 50
MAX_RELATION_LIMIT = 200

DEFAULT_TRAVERSAL_DEPTH = 2
MAX_TRAVERSAL_DEPTH = 5

DEFAULT_NODE_BUDGET = 100
MAX_NODE_BUDGET = 500

DEFAULT_EDGE_BUDGET = 200
MAX_EDGE_BUDGET = 1000

DEFAULT_EXPANSION_BUDGET = 200
MAX_NODE_EXPANSIONS = 500
MAX_RELATIONS_PER_EXPANSION = 200

DEFAULT_MAX_RESPONSE_BYTES = 262144  # 256 KiB
MAX_RESPONSE_BYTES = 262144
MIN_RESPONSE_BYTES = 256

DEFAULT_QUERY_TIMEOUT_MS = 5000
MAX_QUERY_TIMEOUT_MS = 30000

SUPPORTED_NODE_KINDS: tuple[str, ...] = (
    "metadata_object",
    "module",
    "symbol",
    "event_source",
    "virtual_contract",
    "unresolved_ref",
)

SUPPORTED_EDGE_RELATION_TYPES: tuple[str, ...] = (
    "direct_call",
    "factory_dispatch",
    "subscription",
    "contract_bind",
    "query_to_register",
    "post_write_hook",
    "callback",
    # BSL-004M structural XML relationships
    "type_reference",
    "contains_form",
    "contains_command",
    "subsystem_contains",
    "handler_reference",
)

SUPPORTED_SUPPLEMENTARY_RELATION_TYPES: tuple[str, ...] = (
    "register_record",
    "defined_type_member",
    "doc_mechanism",
    "mechanism_register",
    "query_table_flow",
)

SUPPORTED_RELATION_TYPES: tuple[str, ...] = (
    *SUPPORTED_EDGE_RELATION_TYPES,
    *SUPPORTED_SUPPLEMENTARY_RELATION_TYPES,
)

SUPPORTED_DIRECTIONS: tuple[str, ...] = ("FORWARD", "REVERSE", "BOTH")

_NORMALIZED_CLASS: dict[str, str] = {
    "direct_call": "STATIC_CALL",
    "factory_dispatch": "DYNAMIC_DISPATCH",
    "subscription": "EVENT_SUBSCRIPTION",
    "contract_bind": "VIRTUAL_CONTRACT",
    "query_to_register": "REGISTER_FLOW",
    "post_write_hook": "LIFECYCLE_HOOK",
    "callback": "VIRTUAL_CONTRACT",
    "register_record": "METADATA_LINK",
    "defined_type_member": "METADATA_LINK",
    "doc_mechanism": "MECHANISM_LINK",
    "mechanism_register": "MECHANISM_LINK",
    "query_table_flow": "REGISTER_FLOW",
    "type_reference": "STRUCTURAL_METADATA",
    "contains_form": "STRUCTURAL_METADATA",
    "contains_command": "STRUCTURAL_METADATA",
    "subsystem_contains": "STRUCTURAL_METADATA",
    "handler_reference": "STRUCTURAL_METADATA",
}

_KNOWN_META_TYPE_PREFIXES = (
    "CommonModule",
    "Document",
    "Catalog",
    "AccumulationRegister",
    "InformationRegister",
    "AccountingRegister",
    "CalculationRegister",
    "DefinedType",
    "EventSubscription",
    "DataProcessor",
    "Report",
    "Enum",
    "Constant",
    "ChartOfAccounts",
    "ChartOfCharacteristicTypes",
    "ChartOfCalculationTypes",
    "BusinessProcess",
    "Task",
    "ExchangePlan",
    "WebService",
    "HTTPService",
    "ScheduledJob",
    "CommonForm",
    "CommonCommand",
    "Subsystem",
    "Role",
    "CommandGroup",
    "CommonAttribute",
    "CommonPicture",
    "CommonTemplate",
    "DocumentJournal",
    "DocumentNumerator",
    "FilterCriterion",
    "FunctionalOption",
    "FunctionalOptionsParameter",
    "IntegrationService",
    "Language",
    "SessionParameter",
    "SettingsStorage",
    "StyleItem",
    "Style",
    "WSReference",
    "XDTOPackage",
)

_VIRTUAL_CONTRACT_PREFIXES = (
    "МодульМеханизма.",
    "МенеджерДокумента.",
)


class _QueryBudgetExceeded(Exception):
    """Raised internally when SQLite progress handler exceeds time budget."""


def _make_node(
    node_kind: str,
    node_local_ref: str,
    *,
    internal_id: Optional[dict[str, Any]] = None,
    resolution_status: str = "RESOLVED",
    display_name: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "node_kind": node_kind,
        "node_local_ref": node_local_ref,
        "node_key": f"{node_kind}::{node_local_ref}",
        "internal_id": internal_id,
        "resolution_status": resolution_status,
        "display_name": display_name or node_local_ref,
    }


def _clamp_int(val: int, default: int, minimum: int, maximum: int) -> tuple[int, bool]:
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return (default, True)
    if iv < minimum:
        return (minimum, True)
    if iv > maximum:
        return (maximum, True)
    return (iv, False)


def _validate_relation_filter(relation_types: Optional[list[str]]) -> tuple[bool, Optional[list[str]], Optional[str]]:
    if relation_types is None:
        return (True, None, None)
    if not isinstance(relation_types, list):
        return (False, None, "relation_types must be a list of native relation type strings.")
    cleaned: list[str] = []
    for raw in relation_types:
        if not isinstance(raw, str):
            return (False, None, "relation_types entries must be strings.")
        rt = raw.strip()
        if not rt or rt not in SUPPORTED_RELATION_TYPES:
            return (
                False,
                None,
                f"Unsupported relation type '{rt}'. Supported: {', '.join(SUPPORTED_RELATION_TYPES)}.",
            )
        if rt not in cleaned:
            cleaned.append(rt)
    return (True, cleaned if cleaned else None, None)


def _classify_target_endpoint(conn: sqlite3.Connection, raw_ref: str) -> dict[str, Any]:
    """Classify a textual edge endpoint without fabricating metadata objects or symbols."""
    ref = (raw_ref or "").strip()
    if not ref:
        return _make_node("unresolved_ref", "<empty>", resolution_status="UNRESOLVED", display_name="<empty>")

    if "#" in ref:
        return _make_node("event_source", ref, resolution_status="EVENT_SOURCE", display_name=ref)

    for vp in _VIRTUAL_CONTRACT_PREFIXES:
        if ref.startswith(vp):
            return _make_node("virtual_contract", ref, resolution_status="VIRTUAL_CONTRACT", display_name=ref)

    # Check exact metadata_objects match: Type.Name
    if "." in ref:
        parts = ref.split(".")
        if len(parts) == 2 and parts[0] in _KNOWN_META_TYPE_PREFIXES:
            row = conn.execute(
                "SELECT id, obj_type, name FROM metadata_objects WHERE obj_type = ? AND name = ? LIMIT 1",
                (parts[0], parts[1]),
            ).fetchone()
            if row is not None:
                local_ref = f"{row['obj_type']}.{row['name']}"
                return _make_node(
                    "metadata_object",
                    local_ref,
                    internal_id={"table": "metadata_objects", "id": int(row["id"])},
                    resolution_status="RESOLVED",
                )
            # Also check if CommonModule.<Name> exists as a module file
            frow = conn.execute(
                "SELECT id, owner_ref FROM files WHERE kind = 'bsl' AND owner_ref = ? LIMIT 1",
                (ref,),
            ).fetchone()
            if frow is not None:
                return _make_node(
                    "module",
                    frow["owner_ref"],
                    internal_id={"table": "files", "id": int(frow["id"])},
                    resolution_status="RESOLVED",
                )
            return _make_node("unresolved_ref", ref, resolution_status="UNRESOLVED")

        # Check exact module owner_ref match (e.g. Document.X.ObjectModule)
        frow = conn.execute(
            "SELECT id, owner_ref FROM files WHERE kind = 'bsl' AND owner_ref = ? LIMIT 1",
            (ref,),
        ).fetchone()
        if frow is not None:
            return _make_node(
                "module",
                frow["owner_ref"],
                internal_id={"table": "files", "id": int(frow["id"])},
                resolution_status="RESOLVED",
            )

        # Check symbol match: <owner_ref>.<symbol_name>
        owner_candidate, sym_name = ref.rsplit(".", 1)
        srow = conn.execute(
            """
            SELECT s.id, s.file_id, s.name, s.sym_kind, s.line_start, s.line_end, f.owner_ref
            FROM symbols s
            JOIN files f ON f.id = s.file_id
            WHERE f.owner_ref = ? AND lower(s.name) = lower(?)
            ORDER BY s.line_start, s.id
            LIMIT 1
            """,
            (owner_candidate, sym_name),
        ).fetchone()
        if srow is not None:
            mod_ref = srow["owner_ref"] or f"file:{srow['file_id']}"
            sym_ref = _build_symbol_ref(mod_ref, srow["sym_kind"], srow["name"], srow["line_start"], srow["line_end"])
            return _make_node(
                "symbol",
                f"{mod_ref}.{srow['name']}",
                internal_id={"table": "symbols", "id": int(srow["id"]), "symbol_local_ref": sym_ref},
                resolution_status="RESOLVED",
                display_name=f"{mod_ref}.{srow['name']}",
            )

    return _make_node("unresolved_ref", ref, resolution_status="UNRESOLVED")


def _resolve_node(
    conn: sqlite3.Connection,
    node_ref: str,
    node_kind: str,
) -> tuple[str, Optional[dict[str, Any]], list[dict[str, Any]], Optional[str]]:
    """Resolve (node_kind, node_ref) strictly without conflating different node kinds."""
    ref = (node_ref or "").strip()
    kind = (node_kind or "").strip()

    if not kind or kind not in SUPPORTED_NODE_KINDS:
        return (
            "UNSUPPORTED_NODE_KIND",
            None,
            [],
            f"Unsupported node_kind '{kind}'. Supported: {', '.join(SUPPORTED_NODE_KINDS)}.",
        )
    if not ref or len(ref) > MAX_QUERY_LEN * 2 or _looks_like_filesystem_path(ref):
        return ("INVALID_REQUEST", None, [], "Invalid node_ref.")

    if kind == "metadata_object":
        if "." not in ref:
            return ("INVALID_REQUEST", None, [], "metadata_object node_ref must have format '<ObjType>.<Name>'.")
        ot, nm = ref.split(".", 1)
        row = conn.execute(
            "SELECT id, obj_type, name FROM metadata_objects WHERE obj_type = ? AND name = ?",
            (ot, nm),
        ).fetchone()
        if row is None:
            return ("NODE_NOT_FOUND_IN_INDEX", None, [], None)
        local_ref = f"{row['obj_type']}.{row['name']}"
        return (
            "FOUND",
            _make_node("metadata_object", local_ref, internal_id={"table": "metadata_objects", "id": int(row["id"])}),
            [],
            None,
        )

    if kind == "module":
        if ref.startswith("file:") and ref[5:].isdigit():
            row = conn.execute(
                "SELECT id, owner_ref, path FROM files WHERE kind = 'bsl' AND id = ?",
                (int(ref[5:]),),
            ).fetchone()
            if row is None:
                return ("NODE_NOT_FOUND_IN_INDEX", None, [], None)
            local_ref = row["owner_ref"] or f"file:{row['id']}"
            return (
                "FOUND",
                _make_node("module", local_ref, internal_id={"table": "files", "id": int(row["id"]), "path": normalize_display_path(row["path"])}),
                [],
                None,
            )
        rows = conn.execute(
            "SELECT id, owner_ref, path FROM files WHERE kind = 'bsl' AND owner_ref = ? ORDER BY id LIMIT 5",
            (ref,),
        ).fetchall()
        if not rows:
            rows = conn.execute(
                "SELECT id, owner_ref, path FROM files WHERE kind = 'bsl' AND lower(owner_ref) = lower(?) ORDER BY id LIMIT 5",
                (ref,),
            ).fetchall()
        if not rows:
            return ("NODE_NOT_FOUND_IN_INDEX", None, [], None)
        if len(rows) > 1:
            cands = [
                _make_node("module", r["owner_ref"] or f"file:{r['id']}", internal_id={"table": "files", "id": int(r["id"])})
                for r in rows
            ]
            return ("AMBIGUOUS_NODE", None, cands, "Multiple modules matched node_ref.")
        r = rows[0]
        return (
            "FOUND",
            _make_node(
                "module",
                r["owner_ref"] or f"file:{r['id']}",
                internal_id={"table": "files", "id": int(r["id"]), "path": normalize_display_path(r["path"])},
            ),
            [],
            None,
        )

    if kind == "symbol":
        # Support canonical BSL-003 symbol_local_ref: <module>::<kind>::<name>@<start>-<end>
        if "::" in ref and "@" in ref:
            try:
                mod_part, rest = ref.split("::", 1)
                sym_kind_part, name_span = rest.split("::", 1)
                sym_name_part, span_part = name_span.rsplit("@", 1)
                ls_s, le_s = span_part.split("-", 1)
                ls, le = int(ls_s), int(le_s)
            except ValueError:
                return ("INVALID_REQUEST", None, [], "Malformed symbol_local_ref.")
            rows = conn.execute(
                """
                SELECT s.id, s.file_id, s.name, s.sym_kind, s.line_start, s.line_end, f.owner_ref, f.path
                FROM symbols s
                JOIN files f ON f.id = s.file_id
                WHERE f.owner_ref = ? AND lower(s.sym_kind) = lower(?) AND lower(s.name) = lower(?)
                  AND s.line_start = ? AND s.line_end = ?
                ORDER BY s.id
                LIMIT 5
                """,
                (mod_part, sym_kind_part, sym_name_part, ls, le),
            ).fetchall()
        elif "." in ref:
            owner_candidate, sym_name = ref.rsplit(".", 1)
            rows = conn.execute(
                """
                SELECT s.id, s.file_id, s.name, s.sym_kind, s.line_start, s.line_end, f.owner_ref, f.path
                FROM symbols s
                JOIN files f ON f.id = s.file_id
                WHERE f.owner_ref = ? AND lower(s.name) = lower(?)
                ORDER BY s.line_start, s.id
                LIMIT 5
                """,
                (owner_candidate, sym_name),
            ).fetchall()
            if not rows:
                rows = conn.execute(
                    """
                    SELECT s.id, s.file_id, s.name, s.sym_kind, s.line_start, s.line_end, f.owner_ref, f.path
                    FROM symbols s
                    JOIN files f ON f.id = s.file_id
                    WHERE lower(f.owner_ref) = lower(?) AND lower(s.name) = lower(?)
                    ORDER BY s.line_start, s.id
                    LIMIT 5
                    """,
                    (owner_candidate, sym_name),
                ).fetchall()
        else:
            return ("INVALID_REQUEST", None, [], "symbol node_ref must be '<module_ref>.<symbol_name>' or canonical symbol_local_ref.")

        if not rows:
            return ("NODE_NOT_FOUND_IN_INDEX", None, [], None)
        if len(rows) > 1:
            cands = [
                _make_node(
                    "symbol",
                    f"{r['owner_ref']}.{r['name']}",
                    internal_id={
                        "table": "symbols",
                        "id": int(r["id"]),
                        "symbol_local_ref": _build_symbol_ref(r["owner_ref"] or f"file:{r['file_id']}", r["sym_kind"], r["name"], r["line_start"], r["line_end"]),
                    },
                )
                for r in rows
            ]
            return ("AMBIGUOUS_NODE", None, cands, "Multiple symbols matched node_ref.")
        r = rows[0]
        mod_ref = r["owner_ref"] or f"file:{r['file_id']}"
        sym_ref = _build_symbol_ref(mod_ref, r["sym_kind"], r["name"], r["line_start"], r["line_end"])
        return (
            "FOUND",
            _make_node(
                "symbol",
                f"{mod_ref}.{r['name']}",
                internal_id={
                    "table": "symbols",
                    "id": int(r["id"]),
                    "file_id": int(r["file_id"]),
                    "path": normalize_display_path(r["path"]),
                    "symbol_local_ref": sym_ref,
                    "line_start": int(r["line_start"]) if r["line_start"] is not None else None,
                    "line_end": int(r["line_end"]) if r["line_end"] is not None else None,
                },
                display_name=f"{mod_ref}.{r['name']}",
            ),
            [],
            None,
        )

    if kind == "event_source":
        row = conn.execute(
            "SELECT id, src_ref FROM edges WHERE src_ref = ? AND kind = 'subscription' LIMIT 1",
            (ref,),
        ).fetchone()
        if row is None:
            return ("NODE_NOT_FOUND_IN_INDEX", None, [], None)
        return ("FOUND", _make_node("event_source", ref, resolution_status="EVENT_SOURCE"), [], None)

    if kind == "virtual_contract":
        row = conn.execute(
            "SELECT id FROM edges WHERE dst_ref = ? AND kind IN ('contract_bind', 'callback') LIMIT 1",
            (ref,),
        ).fetchone()
        if row is None:
            return ("NODE_NOT_FOUND_IN_INDEX", None, [], None)
        return ("FOUND", _make_node("virtual_contract", ref, resolution_status="VIRTUAL_CONTRACT"), [], None)

    # unresolved_ref
    return ("FOUND", _make_node("unresolved_ref", ref, resolution_status="UNRESOLVED"), [], None)


def _evidence_origin_for_edge(kind: str, rule_id: Optional[str]) -> tuple[str, str]:
    if kind == "direct_call":
        return ("BSL_STATIC", "OBSERVED_STATIC")
    if kind in ("subscription", "type_reference", "contains_form", "contains_command", "subsystem_contains", "handler_reference"):
        return ("METADATA_XML", "OBSERVED_METADATA_XML")
    if kind == "post_write_hook":
        return ("DETERMINISTIC_RULE", "DERIVED_DETERMINISTIC")
    if rule_id in ("query_key_produce", "movement_set_write", "movement_load_movement", "movement_table_read", "movement_mutate_clear", "movement_mutate_add"):
        return ("DETERMINISTIC_RULE", "DERIVED_DETERMINISTIC")
    return ("HEURISTIC_RULE", "HEURISTIC_INFERRED")


def _build_edge_relationship(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    lookup_direction: str,
    file_cache: dict[int, tuple[Optional[str], Optional[str]]],
    sym_cache: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    edge_id = int(row["id"])
    kind = row["kind"]
    rule_id = row["rule_id"]
    confidence = float(row["confidence"])
    file_id = int(row["file_id"]) if row["file_id"] is not None else None
    line_no = int(row["line_no"]) if row["line_no"] is not None else 0

    rel_path: Optional[str] = None
    mod_ref: Optional[str] = None
    if file_id is not None:
        if file_id not in file_cache:
            fr = conn.execute("SELECT path, owner_ref FROM files WHERE id = ?", (file_id,)).fetchone()
            file_cache[file_id] = (normalize_display_path(fr["path"]) if fr else None, fr["owner_ref"] if fr else None)
        rel_path, mod_ref = file_cache[file_id]

    src_sym_id = int(row["src_symbol_id"]) if row["src_symbol_id"] is not None else None
    src_sym_ref: Optional[str] = None
    if src_sym_id is not None:
        if src_sym_id not in sym_cache:
            sr = conn.execute(
                """
                SELECT s.id, s.file_id, s.name, s.sym_kind, s.line_start, s.line_end, f.owner_ref
                FROM symbols s JOIN files f ON f.id = s.file_id
                WHERE s.id = ?
                """,
                (src_sym_id,),
            ).fetchone()
            if sr is not None:
                owner = sr["owner_ref"] or f"file:{sr['file_id']}"
                sref = _build_symbol_ref(owner, sr["sym_kind"], sr["name"], sr["line_start"], sr["line_end"])
                sym_cache[src_sym_id] = {
                    "node": _make_node(
                        "symbol",
                        f"{owner}.{sr['name']}",
                        internal_id={"table": "symbols", "id": int(sr["id"]), "symbol_local_ref": sref},
                    ),
                    "symbol_local_ref": sref,
                }
            else:
                sym_cache[src_sym_id] = {
                    "node": _make_node("unresolved_ref", f"symbol:{src_sym_id}", resolution_status="UNRESOLVED"),
                    "symbol_local_ref": None,
                }
        src_node = sym_cache[src_sym_id]["node"]
        src_sym_ref = sym_cache[src_sym_id]["symbol_local_ref"]
    else:
        src_ref = row["src_ref"] or mod_ref or ""
        src_node = _classify_target_endpoint(conn, src_ref)

    dst_node = _classify_target_endpoint(conn, row["dst_ref"])
    evidence_origin, evidence_status = _evidence_origin_for_edge(kind, rule_id)

    if dst_node["resolution_status"] == "VIRTUAL_CONTRACT":
        res_status = "VIRTUAL_CONTRACT"
    elif dst_node["resolution_status"] == "UNRESOLVED" or src_node["resolution_status"] == "UNRESOLVED":
        res_status = "UNRESOLVED_TARGET" if dst_node["resolution_status"] == "UNRESOLVED" else "PARTIALLY_RESOLVED"
    elif confidence < 1.0:
        res_status = "PARTIALLY_RESOLVED"
    else:
        res_status = "RESOLVED"

    source_location: Optional[dict[str, Any]] = None
    if rel_path is not None or line_no > 0:
        hint: Optional[dict[str, Any]] = None
        if mod_ref and rel_path and rel_path.lower().endswith(".bsl"):
            hint = {
                "tool": "bsl_get_source",
                "module_ref": mod_ref,
                "mode": "MODULE_LINE_RANGE",
                "start_line": max(1, line_no - 3) if line_no > 0 else 1,
                "end_line": max(1, line_no + 3) if line_no > 0 else 10,
            }
        source_location = {
            "file_id": file_id,
            "indexed_relative_path": rel_path,
            "line_no": line_no if line_no > 0 else None,
            "module_local_ref": mod_ref,
            "symbol_local_ref": src_sym_ref,
            "source_retrieval_hint": hint,
        }

    limitations: list[str] = []
    if rel_path:
        limitations.append("Evidence reflects indexed revision; current file on disk is not re-verified.")
    if kind in ("factory_dispatch", "contract_bind", "callback"):
        limitations.append("Heuristic/rule-derived relationship; static reachability does not prove runtime execution.")
    if dst_node["resolution_status"] == "UNRESOLVED":
        limitations.append("Target endpoint is not resolved to an indexed metadata object, module, or symbol.")

    return {
        "relationship_ref": f"edge:{edge_id}",
        "source": src_node,
        "target": dst_node,
        "native_relation_type": kind,
        "normalized_class": _NORMALIZED_CLASS.get(kind, "OTHER"),
        "original_direction": "SOURCE_TO_TARGET",
        "lookup_direction": lookup_direction,
        "provenance": {
            "source_table": "edges",
            "rule_id": rule_id,
            "evidence_origin": evidence_origin,
            "confidence": confidence,
            "evidence_note": row["evidence_note"],
        },
        "source_location": source_location,
        "resolution_status": res_status,
        "evidence_status": evidence_status,
        "runtime_execution_proven": False,
        "limitations": limitations,
    }


def _collect_node_gaps(
    conn: sqlite3.Connection,
    node: dict[str, Any],
    limit: int = 20,
) -> tuple[list[dict[str, Any]], str]:
    """Attach gaps ONLY when directly attributable via indexed file_id / symbol name."""
    kind = node["node_kind"]
    iid = node.get("internal_id") or {}

    if kind == "symbol" and iid.get("file_id") is not None:
        sym_name = node["node_local_ref"].rsplit(".", 1)[-1]
        rows = conn.execute(
            """
            SELECT id, owner_ref, symbol_name, reason, file_id, line_no, raw_expr
            FROM gaps
            WHERE file_id = ? AND lower(symbol_name) = lower(?)
            ORDER BY line_no, id
            LIMIT ?
            """,
            (int(iid["file_id"]), sym_name, limit),
        ).fetchall()
        items = [
            {
                "gap_ref": f"gap:{r['id']}",
                "owner_ref": r["owner_ref"],
                "symbol_name": r["symbol_name"],
                "reason": r["reason"],
                "line_no": int(r["line_no"]) if r["line_no"] else None,
                "raw_expr": r["raw_expr"],
                "attribution": "DIRECT_FILE_AND_SYMBOL",
            }
            for r in rows
        ]
        return (items, "Directly matched by file_id and symbol_name in gaps table.")

    if kind == "module" and iid.get("id") is not None:
        rows = conn.execute(
            """
            SELECT id, owner_ref, symbol_name, reason, file_id, line_no, raw_expr
            FROM gaps
            WHERE file_id = ?
            ORDER BY line_no, id
            LIMIT ?
            """,
            (int(iid["id"]), limit),
        ).fetchall()
        items = [
            {
                "gap_ref": f"gap:{r['id']}",
                "owner_ref": r["owner_ref"],
                "symbol_name": r["symbol_name"],
                "reason": r["reason"],
                "line_no": int(r["line_no"]) if r["line_no"] else None,
                "raw_expr": r["raw_expr"],
                "attribution": "DIRECT_FILE",
            }
            for r in rows
        ]
        return (items, "Directly matched by file_id in gaps table.")

    return (
        [],
        "Gaps are not attributed to this node kind without an exact file/symbol link; unattributed gaps may still exist in the index.",
    )


def _fetch_forward_relations(
    conn: sqlite3.Connection,
    node: dict[str, Any],
    relation_types: Optional[list[str]],
    target_node_kind: Optional[str],
    fetch_limit: int,
    file_cache: dict[int, tuple[Optional[str], Optional[str]]],
    sym_cache: dict[int, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch bounded outgoing relationships for a resolved node."""
    results: list[dict[str, Any]] = []
    limitations: list[str] = []
    kind = node["node_kind"]
    ref = node["node_local_ref"]
    iid = node.get("internal_id") or {}

    edge_kinds = [r for r in relation_types if r in SUPPORTED_EDGE_RELATION_TYPES] if relation_types is not None else list(SUPPORTED_EDGE_RELATION_TYPES)
    want_edge_filter = relation_types is not None

    if edge_kinds:
        kind_clause = ""
        kind_params: list[Any] = []
        if want_edge_filter:
            ph = ",".join("?" for _ in edge_kinds)
            kind_clause = f" AND kind IN ({ph})"
            kind_params.extend(edge_kinds)

        rows: list[sqlite3.Row] = []
        if kind == "symbol" and iid.get("id") is not None:
            rows = conn.execute(
                f"""
                SELECT id, src_symbol_id, src_ref, dst_ref, kind, confidence, rule_id, file_id, line_no, evidence_note
                FROM edges
                WHERE src_symbol_id = ?{kind_clause}
                ORDER BY kind, line_no, id
                LIMIT ?
                """,
                (int(iid["id"]), *kind_params, fetch_limit),
            ).fetchall()
        elif kind == "module" and iid.get("id") is not None:
            rows = conn.execute(
                f"""
                SELECT id, src_symbol_id, src_ref, dst_ref, kind, confidence, rule_id, file_id, line_no, evidence_note
                FROM edges
                WHERE file_id = ?{kind_clause}
                ORDER BY kind, line_no, id
                LIMIT ?
                """,
                (int(iid["id"]), *kind_params, fetch_limit),
            ).fetchall()
        elif kind in ("metadata_object", "event_source", "virtual_contract", "unresolved_ref"):
            rows = conn.execute(
                f"""
                SELECT id, src_symbol_id, src_ref, dst_ref, kind, confidence, rule_id, file_id, line_no, evidence_note
                FROM edges
                WHERE src_ref = ?{kind_clause}
                ORDER BY kind, line_no, id
                LIMIT ?
                """,
                (ref, *kind_params, fetch_limit),
            ).fetchall()
            if kind == "metadata_object" and len(rows) < fetch_limit:
                # Also include Document/Object subscriptions keyed as '<ObjType>Object.<Name>#<Event>'
                ot, nm = ref.split(".", 1) if "." in ref else ("", ref)
                prefix = f"{ot}Object.{nm}#%"
                rem = fetch_limit - len(rows)
                sub_rows = conn.execute(
                    f"""
                    SELECT id, src_symbol_id, src_ref, dst_ref, kind, confidence, rule_id, file_id, line_no, evidence_note
                    FROM edges
                    WHERE src_ref LIKE ?{kind_clause}
                    ORDER BY kind, line_no, id
                    LIMIT ?
                    """,
                    (prefix, *kind_params, rem),
                ).fetchall()
                rows.extend(sub_rows)

        for r in rows:
            rel = _build_edge_relationship(conn, r, "FORWARD", file_cache, sym_cache)
            if target_node_kind and rel["target"]["node_kind"] != target_node_kind:
                continue
            results.append(rel)
            if len(results) >= fetch_limit:
                return (results, limitations)

    # Supplementary metadata/mechanism relationships
    supp_want = set(relation_types) if relation_types is not None else set(SUPPORTED_SUPPLEMENTARY_RELATION_TYPES)
    if kind == "metadata_object" and "." in ref and len(results) < fetch_limit:
        ot, nm = ref.split(".", 1)
        if ot == "Document" and "register_record" in supp_want:
            rr_rows = conn.execute(
                "SELECT doc_name, reg_type, reg_name FROM register_records WHERE lower(doc_name) = lower(?) ORDER BY reg_type, reg_name LIMIT ?",
                (nm, fetch_limit - len(results)),
            ).fetchall()
            for r in rr_rows:
                target_ref = f"{r['reg_type']}.{r['reg_name']}"
                tgt = _classify_target_endpoint(conn, target_ref)
                if target_node_kind and tgt["node_kind"] != target_node_kind:
                    continue
                results.append(
                    {
                        "relationship_ref": f"register_record:{r['doc_name']}:{target_ref}",
                        "source": node,
                        "target": tgt,
                        "native_relation_type": "register_record",
                        "normalized_class": "METADATA_LINK",
                        "original_direction": "SOURCE_TO_TARGET",
                        "lookup_direction": "FORWARD",
                        "provenance": {
                            "source_table": "register_records",
                            "rule_id": None,
                            "evidence_origin": "METADATA_XML",
                            "confidence": 1.0,
                            "evidence_note": f"XML RegisterRecords of Document.{r['doc_name']}",
                        },
                        "source_location": None,
                        "resolution_status": "RESOLVED" if tgt["resolution_status"] == "RESOLVED" else "UNRESOLVED_TARGET",
                        "evidence_status": "OBSERVED_METADATA_XML",
                        "runtime_execution_proven": False,
                        "limitations": ["Declared XML RegisterRecord does not prove direct static write in posting code."],
                    }
                )
        if ot == "DefinedType" and "defined_type_member" in supp_want and len(results) < fetch_limit:
            dt_rows = conn.execute(
                "SELECT defined_type, member_type, member_name, xml_path FROM defined_type_members WHERE lower(defined_type) = lower(?) ORDER BY member_type, member_name LIMIT ?",
                (nm, fetch_limit - len(results)),
            ).fetchall()
            for r in dt_rows:
                target_ref = f"{r['member_type']}.{r['member_name']}"
                tgt = _classify_target_endpoint(conn, target_ref)
                if target_node_kind and tgt["node_kind"] != target_node_kind:
                    continue
                results.append(
                    {
                        "relationship_ref": f"defined_type_member:{r['defined_type']}:{target_ref}",
                        "source": node,
                        "target": tgt,
                        "native_relation_type": "defined_type_member",
                        "normalized_class": "METADATA_LINK",
                        "original_direction": "SOURCE_TO_TARGET",
                        "lookup_direction": "FORWARD",
                        "provenance": {
                            "source_table": "defined_type_members",
                            "rule_id": None,
                            "evidence_origin": "METADATA_XML",
                            "confidence": 1.0,
                            "evidence_note": f"DefinedType member of {r['defined_type']}",
                        },
                        "source_location": {
                            "file_id": None,
                            "indexed_relative_path": normalize_display_path(r["xml_path"]) if r["xml_path"] else None,
                            "line_no": None,
                            "module_local_ref": None,
                            "symbol_local_ref": None,
                            "source_retrieval_hint": None,
                        },
                        "resolution_status": "RESOLVED" if tgt["resolution_status"] == "RESOLVED" else "UNRESOLVED_TARGET",
                        "evidence_status": "OBSERVED_METADATA_XML",
                        "runtime_execution_proven": False,
                        "limitations": [],
                    }
                )
        if ot == "Document" and "doc_mechanism" in supp_want and len(results) < fetch_limit:
            dm_rows = conn.execute(
                """
                SELECT dm.doc_name, dm.mechanism_key, dm.file_id, dm.line_no, mm.module_ref
                FROM doc_mechanisms dm
                LEFT JOIN mechanism_map mm ON mm.mechanism_key = dm.mechanism_key
                WHERE lower(dm.doc_name) = lower(?)
                ORDER BY dm.line_no, dm.mechanism_key
                LIMIT ?
                """,
                (nm, fetch_limit - len(results)),
            ).fetchall()
            for r in dm_rows:
                target_ref = r["module_ref"] or r["mechanism_key"]
                tgt = _classify_target_endpoint(conn, target_ref)
                if target_node_kind and tgt["node_kind"] != target_node_kind:
                    continue
                results.append(
                    {
                        "relationship_ref": f"doc_mechanism:{r['doc_name']}:{r['mechanism_key']}",
                        "source": node,
                        "target": tgt,
                        "native_relation_type": "doc_mechanism",
                        "normalized_class": "MECHANISM_LINK",
                        "original_direction": "SOURCE_TO_TARGET",
                        "lookup_direction": "FORWARD",
                        "provenance": {
                            "source_table": "doc_mechanisms",
                            "rule_id": "mechanism_map" if r["module_ref"] else None,
                            "evidence_origin": "DETERMINISTIC_RULE",
                            "confidence": 1.0 if r["module_ref"] else 0.5,
                            "evidence_note": f"Document mechanism key '{r['mechanism_key']}'",
                        },
                        "source_location": None,
                        "resolution_status": "RESOLVED" if r["module_ref"] else "UNRESOLVED_TARGET",
                        "evidence_status": "DERIVED_DETERMINISTIC",
                        "runtime_execution_proven": False,
                        "limitations": [],
                    }
                )

    if kind == "module" and "mechanism_register" in supp_want and len(results) < fetch_limit:
        mr_rows = conn.execute(
            "SELECT module_ref, reg_type, reg_name, role, file_id, line_no FROM mechanism_registers WHERE lower(module_ref) = lower(?) ORDER BY reg_type, reg_name, role LIMIT ?",
            (ref, fetch_limit - len(results)),
        ).fetchall()
        for r in mr_rows:
            target_ref = f"{r['reg_type']}.{r['reg_name']}"
            tgt = _classify_target_endpoint(conn, target_ref)
            if target_node_kind and tgt["node_kind"] != target_node_kind:
                continue
            results.append(
                {
                    "relationship_ref": f"mechanism_register:{r['module_ref']}:{target_ref}:{r['role']}",
                    "source": node,
                    "target": tgt,
                    "native_relation_type": "mechanism_register",
                    "normalized_class": "MECHANISM_LINK",
                    "original_direction": "SOURCE_TO_TARGET",
                    "lookup_direction": "FORWARD",
                    "provenance": {
                        "source_table": "mechanism_registers",
                        "rule_id": None,
                        "evidence_origin": "DETERMINISTIC_RULE",
                        "confidence": 0.9,
                        "evidence_note": f"role={r['role']}",
                    },
                    "source_location": None,
                    "resolution_status": "RESOLVED" if tgt["resolution_status"] == "RESOLVED" else "UNRESOLVED_TARGET",
                    "evidence_status": "DERIVED_DETERMINISTIC",
                    "runtime_execution_proven": False,
                    "limitations": [],
                }
            )

    if kind in ("module", "symbol") and "query_table_flow" in supp_want and len(results) < fetch_limit:
        if kind == "symbol" and iid.get("id") is not None:
            qrows = conn.execute(
                "SELECT id, owner_ref, symbol_id, table_key, reg_name, flow_role, file_id, line_no, evidence_note FROM query_table_flows WHERE symbol_id = ? ORDER BY line_no, id LIMIT ?",
                (int(iid["id"]), fetch_limit - len(results)),
            ).fetchall()
        else:
            qrows = conn.execute(
                "SELECT id, owner_ref, symbol_id, table_key, reg_name, flow_role, file_id, line_no, evidence_note FROM query_table_flows WHERE owner_ref = ? ORDER BY line_no, id LIMIT ?",
                (ref, fetch_limit - len(results)),
            ).fetchall()
        for r in qrows:
            tgt = _make_node("unresolved_ref", r["reg_name"], resolution_status="UNRESOLVED")
            if target_node_kind and tgt["node_kind"] != target_node_kind:
                continue
            results.append(
                {
                    "relationship_ref": f"query_table_flow:{r['id']}",
                    "source": node,
                    "target": tgt,
                    "native_relation_type": "query_table_flow",
                    "normalized_class": "REGISTER_FLOW",
                    "original_direction": "SOURCE_TO_TARGET",
                    "lookup_direction": "FORWARD",
                    "provenance": {
                        "source_table": "query_table_flows",
                        "rule_id": r["flow_role"],
                        "evidence_origin": "DETERMINISTIC_RULE",
                        "confidence": 0.75,
                        "evidence_note": r["evidence_note"] or f"table_key={r['table_key']}, flow_role={r['flow_role']}",
                    },
                    "source_location": None,
                    "resolution_status": "PARTIALLY_RESOLVED",
                    "evidence_status": "DERIVED_DETERMINISTIC",
                    "runtime_execution_proven": False,
                    "limitations": ["query_table_flows stores reg_name without reg_type; exact register type may be ambiguous."],
                }
            )

    return (results, limitations)


def _has_edges_dst_ref_index(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND tbl_name = 'edges' AND name = 'idx_edges_dst_ref'"
    ).fetchone()
    return row is not None


def _fetch_reverse_relations(
    conn: sqlite3.Connection,
    node: dict[str, Any],
    relation_types: Optional[list[str]],
    source_node_kind: Optional[str],
    fetch_limit: int,
    file_cache: dict[int, tuple[Optional[str], Optional[str]]],
    sym_cache: dict[int, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch bounded incoming relationships while strictly preserving original SOURCE_TO_TARGET direction."""
    results: list[dict[str, Any]] = []
    limitations: list[str] = []
    kind = node["node_kind"]
    ref = node["node_local_ref"]

    has_dst_idx = _has_edges_dst_ref_index(conn)
    if not has_dst_idx:
        limitations.append(
            "Database does not have index idx_edges_dst_ref on edges(dst_ref); reverse edge lookups may perform a table scan and hit query execution budget."
        )

    edge_kinds = [r for r in relation_types if r in SUPPORTED_EDGE_RELATION_TYPES] if relation_types is not None else list(SUPPORTED_EDGE_RELATION_TYPES)
    want_edge_filter = relation_types is not None

    if edge_kinds:
        kind_clause = ""
        kind_params: list[Any] = []
        if want_edge_filter:
            ph = ",".join("?" for _ in edge_kinds)
            kind_clause = f" AND kind IN ({ph})"
            kind_params.extend(edge_kinds)

        rows = conn.execute(
            f"""
            SELECT id, src_symbol_id, src_ref, dst_ref, kind, confidence, rule_id, file_id, line_no, evidence_note
            FROM edges
            WHERE dst_ref = ?{kind_clause}
            ORDER BY kind, line_no, id
            LIMIT ?
            """,
            (ref, *kind_params, fetch_limit),
        ).fetchall()

        for r in rows:
            rel = _build_edge_relationship(conn, r, "REVERSE", file_cache, sym_cache)
            if source_node_kind and rel["source"]["node_kind"] != source_node_kind:
                continue
            results.append(rel)
            if len(results) >= fetch_limit:
                return (results, limitations)

    # Supplementary reverse relationships (indexed!)
    supp_want = set(relation_types) if relation_types is not None else set(SUPPORTED_SUPPLEMENTARY_RELATION_TYPES)
    if kind == "metadata_object" and "." in ref and len(results) < fetch_limit:
        ot, nm = ref.split(".", 1)
        if ot in ("AccumulationRegister", "InformationRegister", "AccountingRegister", "CalculationRegister"):
            if "register_record" in supp_want and len(results) < fetch_limit:
                rr_rows = conn.execute(
                    "SELECT doc_name, reg_type, reg_name FROM register_records WHERE reg_name = ? AND reg_type = ? ORDER BY doc_name LIMIT ?",
                    (nm, ot, fetch_limit - len(results)),
                ).fetchall()
                for r in rr_rows:
                    src = _classify_target_endpoint(conn, f"Document.{r['doc_name']}")
                    if source_node_kind and src["node_kind"] != source_node_kind:
                        continue
                    results.append(
                        {
                            "relationship_ref": f"register_record:{r['doc_name']}:{r['reg_type']}.{r['reg_name']}",
                            "source": src,
                            "target": node,
                            "native_relation_type": "register_record",
                            "normalized_class": "METADATA_LINK",
                            "original_direction": "SOURCE_TO_TARGET",
                            "lookup_direction": "REVERSE",
                            "provenance": {
                                "source_table": "register_records",
                                "rule_id": None,
                                "evidence_origin": "METADATA_XML",
                                "confidence": 1.0,
                                "evidence_note": f"XML RegisterRecords of Document.{r['doc_name']}",
                            },
                            "source_location": None,
                            "resolution_status": "RESOLVED" if src["resolution_status"] == "RESOLVED" else "UNRESOLVED_TARGET",
                            "evidence_status": "OBSERVED_METADATA_XML",
                            "runtime_execution_proven": False,
                            "limitations": [],
                        }
                    )
            if "query_table_flow" in supp_want and len(results) < fetch_limit:
                qrows = conn.execute(
                    "SELECT id, owner_ref, symbol_id, table_key, reg_name, flow_role, file_id, line_no, evidence_note FROM query_table_flows WHERE reg_name = ? ORDER BY owner_ref, line_no, id LIMIT ?",
                    (nm, fetch_limit - len(results)),
                ).fetchall()
                for r in qrows:
                    src = _classify_target_endpoint(conn, r["owner_ref"])
                    if source_node_kind and src["node_kind"] != source_node_kind:
                        continue
                    results.append(
                        {
                            "relationship_ref": f"query_table_flow:{r['id']}",
                            "source": src,
                            "target": node,
                            "native_relation_type": "query_table_flow",
                            "normalized_class": "REGISTER_FLOW",
                            "original_direction": "SOURCE_TO_TARGET",
                            "lookup_direction": "REVERSE",
                            "provenance": {
                                "source_table": "query_table_flows",
                                "rule_id": r["flow_role"],
                                "evidence_origin": "DETERMINISTIC_RULE",
                                "confidence": 0.75,
                                "evidence_note": r["evidence_note"] or f"table_key={r['table_key']}, flow_role={r['flow_role']}",
                            },
                            "source_location": None,
                            "resolution_status": "PARTIALLY_RESOLVED",
                            "evidence_status": "DERIVED_DETERMINISTIC",
                            "runtime_execution_proven": False,
                            "limitations": ["Matched by reg_name only; verify reg_type."],
                        }
                    )

        if "defined_type_member" in supp_want and len(results) < fetch_limit:
            dt_rows = conn.execute(
                "SELECT defined_type, member_type, member_name, xml_path FROM defined_type_members WHERE member_type = ? AND member_name = ? ORDER BY defined_type LIMIT ?",
                (ot, nm, fetch_limit - len(results)),
            ).fetchall()
            for r in dt_rows:
                src = _classify_target_endpoint(conn, f"DefinedType.{r['defined_type']}")
                if source_node_kind and src["node_kind"] != source_node_kind:
                    continue
                results.append(
                    {
                        "relationship_ref": f"defined_type_member:{r['defined_type']}:{r['member_type']}.{r['member_name']}",
                        "source": src,
                        "target": node,
                        "native_relation_type": "defined_type_member",
                        "normalized_class": "METADATA_LINK",
                        "original_direction": "SOURCE_TO_TARGET",
                        "lookup_direction": "REVERSE",
                        "provenance": {
                            "source_table": "defined_type_members",
                            "rule_id": None,
                            "evidence_origin": "METADATA_XML",
                            "confidence": 1.0,
                            "evidence_note": f"DefinedType member of {r['defined_type']}",
                        },
                        "source_location": None,
                        "resolution_status": "RESOLVED" if src["resolution_status"] == "RESOLVED" else "UNRESOLVED_TARGET",
                        "evidence_status": "OBSERVED_METADATA_XML",
                        "runtime_execution_proven": False,
                        "limitations": [],
                    }
                )

    limitations.append("Reverse lookup cannot discover unresolved dynamic calls whose target endpoint was not established.")
    return (results, limitations)


def _enforce_byte_budget(
    payload: dict[str, Any],
    list_key: str,
    max_bytes: int,
    truncation_reasons: list[str],
    extra_trim_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Deterministically trim list items until UTF-8 JSON fits within max_bytes."""
    eff_max = max(MIN_RESPONSE_BYTES, int(max_bytes))

    def _encoded_len(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    if _encoded_len(payload) <= eff_max:
        return payload

    if "RESPONSE_SIZE_LIMIT" not in truncation_reasons:
        truncation_reasons.append("RESPONSE_SIZE_LIMIT")
    payload["truncated"] = True
    payload["has_more"] = True
    if "truncation_reasons" in payload:
        payload["truncation_reasons"] = list(truncation_reasons)

    items = payload.get(list_key)
    if isinstance(items, list):
        while items and _encoded_len(payload) > eff_max:
            items.pop()
            if "returned_count" in payload:
                payload["returned_count"] = len(items)
            if "statistics" in payload and isinstance(payload["statistics"], dict):
                payload["statistics"]["observed_edge_count"] = len(items)

    for ek in extra_trim_keys:
        extra_list = payload.get(ek)
        if isinstance(extra_list, list):
            while extra_list and _encoded_len(payload) > eff_max:
                extra_list.pop()

    # If still over budget, drop verbose non-identity fields safely
    if _encoded_len(payload) > eff_max:
        minimal: dict[str, Any] = {
            "contract_version": payload.get("contract_version", CONTRACT_VERSION),
            "status": payload.get("status", "FOUND"),
            "truncated": True,
            "has_more": True,
            "truncation_reasons": list(truncation_reasons),
            "context": payload.get("context"),
            "note": "Response exceeded max_bytes; minimal valid bounded envelope returned.",
        }
        return minimal

    return payload


def _install_progress_handler(conn: sqlite3.Connection, timeout_ms: int) -> None:
    deadline = time.monotonic() + (timeout_ms / 1000.0)

    def _handler() -> int:
        return 1 if time.monotonic() > deadline else 0

    conn.set_progress_handler(_handler, 10000)


def get_dependencies(
    conn: sqlite3.Connection,
    node_ref: str,
    node_kind: str,
    relation_types: Optional[list[str]] = None,
    target_node_kind: Optional[str] = None,
    limit: int = DEFAULT_RELATION_LIMIT,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    query_timeout_ms: int = DEFAULT_QUERY_TIMEOUT_MS,
) -> dict[str, Any]:
    """Forward dependency lookup (direct outgoing relationships) with explicit bounds and provenance."""
    try:
        ctx = get_discovery_context(conn)
    except sqlite3.Error as exc:
        return {"contract_version": CONTRACT_VERSION, "status": "INDEX_UNAVAILABLE", "error": str(exc)}

    ok, clean_rels, err = _validate_relation_filter(relation_types)
    if not ok:
        return {"contract_version": CONTRACT_VERSION, "status": "INVALID_REQUEST", "context": ctx, "error": err}

    if target_node_kind is not None and target_node_kind not in SUPPORTED_NODE_KINDS:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "INVALID_REQUEST",
            "context": ctx,
            "error": f"Unsupported target_node_kind '{target_node_kind}'.",
        }

    eff_limit, limit_clamped = _clamp_int(limit, DEFAULT_RELATION_LIMIT, 1, MAX_RELATION_LIMIT)
    eff_max_bytes, _ = _clamp_int(max_bytes, DEFAULT_MAX_RESPONSE_BYTES, MIN_RESPONSE_BYTES, MAX_RESPONSE_BYTES)
    eff_timeout, _ = _clamp_int(query_timeout_ms, DEFAULT_QUERY_TIMEOUT_MS, 100, MAX_QUERY_TIMEOUT_MS)

    res_status, node, candidates, res_err = _resolve_node(conn, node_ref, node_kind)
    if res_status != "FOUND" or node is None:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": res_status,
            "context": ctx,
            "node_kind": node_kind,
            "node_ref": node_ref,
            "candidates": candidates if candidates else None,
            "error": res_err,
            "relationships": [],
            "returned_count": 0,
            "has_more": False,
            "truncated": False,
            "truncation_reasons": [],
            "coverage_limitations": [
                "Absence in index does not prove absence of dependencies in the full configuration."
            ],
        }

    truncation_reasons: list[str] = []
    file_cache: dict[int, tuple[Optional[str], Optional[str]]] = {}
    sym_cache: dict[int, dict[str, Any]] = {}
    rels: list[dict[str, Any]] = []
    lims: list[str] = [
        "Absence in index does not prove absence of dependencies in the full configuration.",
        "Static reachability does not prove runtime execution.",
    ]
    gaps_list: list[dict[str, Any]] = []
    gaps_note = ""

    _install_progress_handler(conn, eff_timeout)
    try:
        rels, extra_lims = _fetch_forward_relations(
            conn, node, clean_rels, target_node_kind, eff_limit + 1, file_cache, sym_cache
        )
        lims.extend(extra_lims)
        gaps_list, gaps_note = _collect_node_gaps(conn, node, limit=20)
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc).lower():
            truncation_reasons.append("QUERY_EXECUTION_BUDGET")
            lims.append(f"Query interrupted after {eff_timeout} ms execution budget.")
        else:
            return {"contract_version": CONTRACT_VERSION, "status": "INDEX_UNAVAILABLE", "context": ctx, "error": str(exc)}
    finally:
        conn.set_progress_handler(None, 0)

    has_more = len(rels) > eff_limit
    if has_more:
        rels = rels[:eff_limit]
        truncation_reasons.append("RELATION_LIMIT")

    status = "FOUND" if rels else "NO_RELATIONSHIPS_FOUND_IN_INDEX"
    payload: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "status": status,
        "lookup_direction": "FORWARD",
        "context": ctx,
        "source_node": node,
        "applied_filters": {
            "relation_types": clean_rels,
            "target_node_kind": target_node_kind,
        },
        "requested_limit": limit,
        "applied_limit": eff_limit,
        "limit_clamped": limit_clamped,
        "returned_count": len(rels),
        "has_more": has_more,
        "truncated": bool(truncation_reasons),
        "truncation_reasons": truncation_reasons,
        "relationships": rels,
        "unresolved_references": gaps_list,
        "gaps_attribution_note": gaps_note,
        "coverage_limitations": list(dict.fromkeys([*lims, *ctx["scope_limitations"]])),
    }
    return _enforce_byte_budget(payload, "relationships", eff_max_bytes, truncation_reasons, ("unresolved_references",))


def get_dependents(
    conn: sqlite3.Connection,
    node_ref: str,
    node_kind: str,
    relation_types: Optional[list[str]] = None,
    source_node_kind: Optional[str] = None,
    limit: int = DEFAULT_RELATION_LIMIT,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    query_timeout_ms: int = DEFAULT_QUERY_TIMEOUT_MS,
) -> dict[str, Any]:
    """Reverse dependency lookup (direct incoming relationships) preserving original SOURCE_TO_TARGET direction."""
    try:
        ctx = get_discovery_context(conn)
    except sqlite3.Error as exc:
        return {"contract_version": CONTRACT_VERSION, "status": "INDEX_UNAVAILABLE", "error": str(exc)}

    ok, clean_rels, err = _validate_relation_filter(relation_types)
    if not ok:
        return {"contract_version": CONTRACT_VERSION, "status": "INVALID_REQUEST", "context": ctx, "error": err}

    if source_node_kind is not None and source_node_kind not in SUPPORTED_NODE_KINDS:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "INVALID_REQUEST",
            "context": ctx,
            "error": f"Unsupported source_node_kind '{source_node_kind}'.",
        }

    eff_limit, limit_clamped = _clamp_int(limit, DEFAULT_RELATION_LIMIT, 1, MAX_RELATION_LIMIT)
    eff_max_bytes, _ = _clamp_int(max_bytes, DEFAULT_MAX_RESPONSE_BYTES, MIN_RESPONSE_BYTES, MAX_RESPONSE_BYTES)
    eff_timeout, _ = _clamp_int(query_timeout_ms, DEFAULT_QUERY_TIMEOUT_MS, 100, MAX_QUERY_TIMEOUT_MS)

    res_status, node, candidates, res_err = _resolve_node(conn, node_ref, node_kind)
    if res_status != "FOUND" or node is None:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": res_status,
            "context": ctx,
            "node_kind": node_kind,
            "node_ref": node_ref,
            "candidates": candidates if candidates else None,
            "error": res_err,
            "relationships": [],
            "returned_count": 0,
            "has_more": False,
            "truncated": False,
            "truncation_reasons": [],
            "coverage_limitations": [
                "Absence in index does not prove absence of dependents in the full configuration."
            ],
        }

    truncation_reasons: list[str] = []
    file_cache: dict[int, tuple[Optional[str], Optional[str]]] = {}
    sym_cache: dict[int, dict[str, Any]] = {}
    rels: list[dict[str, Any]] = []
    lims: list[str] = [
        "Absence in index does not prove absence of dependents in the full configuration.",
        "Original relationship direction (source -> target) is preserved; reverse lookup never inverts edges.",
        "Static reachability does not prove runtime execution.",
    ]

    _install_progress_handler(conn, eff_timeout)
    try:
        rels, extra_lims = _fetch_reverse_relations(
            conn, node, clean_rels, source_node_kind, eff_limit + 1, file_cache, sym_cache
        )
        lims.extend(extra_lims)
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc).lower():
            truncation_reasons.append("QUERY_EXECUTION_BUDGET")
            lims.append(f"Query interrupted after {eff_timeout} ms execution budget.")
        else:
            return {"contract_version": CONTRACT_VERSION, "status": "INDEX_UNAVAILABLE", "context": ctx, "error": str(exc)}
    finally:
        conn.set_progress_handler(None, 0)

    has_more = len(rels) > eff_limit
    if has_more:
        rels = rels[:eff_limit]
        truncation_reasons.append("RELATION_LIMIT")

    status = "FOUND" if rels else "NO_RELATIONSHIPS_FOUND_IN_INDEX"
    payload: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "status": status,
        "lookup_direction": "REVERSE",
        "context": ctx,
        "target_node": node,
        "applied_filters": {
            "relation_types": clean_rels,
            "source_node_kind": source_node_kind,
        },
        "requested_limit": limit,
        "applied_limit": eff_limit,
        "limit_clamped": limit_clamped,
        "returned_count": len(rels),
        "has_more": has_more,
        "truncated": bool(truncation_reasons),
        "truncation_reasons": truncation_reasons,
        "relationships": rels,
        "unresolved_references": [],
        "gaps_attribution_note": "Reverse lookup does not attach unrelated gaps; unresolved dynamic calls with unknown target cannot be enumerated.",
        "coverage_limitations": list(dict.fromkeys([*lims, *ctx["scope_limitations"]])),
    }
    return _enforce_byte_budget(payload, "relationships", eff_max_bytes, truncation_reasons)


def traverse_dependencies(
    conn: sqlite3.Connection,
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
) -> dict[str, Any]:
    """Deterministic bounded breadth-first graph traversal with cycle protection and evidence paths."""
    try:
        ctx = get_discovery_context(conn)
    except sqlite3.Error as exc:
        return {"contract_version": CONTRACT_VERSION, "status": "INDEX_UNAVAILABLE", "error": str(exc)}

    dir_norm = (direction or "FORWARD").strip().upper()
    if dir_norm not in SUPPORTED_DIRECTIONS:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "INVALID_REQUEST",
            "context": ctx,
            "error": f"Unsupported direction '{direction}'. Supported: {', '.join(SUPPORTED_DIRECTIONS)}.",
        }

    ok, clean_rels, err = _validate_relation_filter(relation_types)
    if not ok:
        return {"contract_version": CONTRACT_VERSION, "status": "INVALID_REQUEST", "context": ctx, "error": err}

    eff_depth, _ = _clamp_int(max_depth, DEFAULT_TRAVERSAL_DEPTH, 0, MAX_TRAVERSAL_DEPTH)
    eff_node_budget, _ = _clamp_int(node_budget, DEFAULT_NODE_BUDGET, 1, MAX_NODE_BUDGET)
    eff_edge_budget, _ = _clamp_int(edge_budget, DEFAULT_EDGE_BUDGET, 0, MAX_EDGE_BUDGET)
    eff_exp_budget, _ = _clamp_int(expansion_budget, DEFAULT_EXPANSION_BUDGET, 0, MAX_NODE_EXPANSIONS)
    eff_rel_per_exp, _ = _clamp_int(relations_per_expansion, MAX_RELATIONS_PER_EXPANSION, 1, MAX_RELATIONS_PER_EXPANSION)
    eff_max_bytes, _ = _clamp_int(max_bytes, DEFAULT_MAX_RESPONSE_BYTES, MIN_RESPONSE_BYTES, MAX_RESPONSE_BYTES)
    eff_timeout, _ = _clamp_int(query_timeout_ms, DEFAULT_QUERY_TIMEOUT_MS, 100, MAX_QUERY_TIMEOUT_MS)

    res_status, root, candidates, res_err = _resolve_node(conn, node_ref, node_kind)
    if res_status != "FOUND" or root is None:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": res_status,
            "context": ctx,
            "node_kind": node_kind,
            "node_ref": node_ref,
            "candidates": candidates if candidates else None,
            "error": res_err,
            "visited_nodes": [],
            "observed_relationships": [],
            "representative_paths": [],
            "truncated": False,
            "has_more": False,
            "truncation_reasons": [],
            "coverage_limitations": [
                "Absence in index does not prove absence of dependencies in the full configuration."
            ],
        }

    root_key = root["node_key"]
    visited_nodes: dict[str, dict[str, Any]] = {root_key: {**root, "min_depth": 0}}
    rep_paths: dict[str, list[dict[str, str]]] = {root_key: []}
    observed_edges: list[dict[str, Any]] = []
    seen_edge_refs: set[str] = set()
    expanded_keys: set[str] = set()
    truncation_reasons: list[str] = []
    lims: list[str] = [
        "Static reachability does not prove runtime execution.",
        "No transitive business semantics are synthesized across hops.",
        "Representative paths use FIRST_DETERMINISTIC_BFS_PATH; all possible paths are NOT enumerated.",
    ]
    max_observed_depth = 0
    frontier_remaining = 0
    depth_limit_reached = False

    file_cache: dict[int, tuple[Optional[str], Optional[str]]] = {}
    sym_cache: dict[int, dict[str, Any]] = {}

    queue: deque[tuple[str, int]] = deque([(root_key, 0)])

    _install_progress_handler(conn, eff_timeout)
    try:
        while queue:
            cur_key, cur_depth = queue.popleft()
            if cur_key in expanded_keys:
                continue
            if cur_depth >= eff_depth:
                depth_limit_reached = True
                frontier_remaining += 1
                continue
            if len(expanded_keys) >= eff_exp_budget:
                if "EXPANSION_BUDGET" not in truncation_reasons:
                    truncation_reasons.append("EXPANSION_BUDGET")
                frontier_remaining += len(queue) + 1
                break

            cur_node = visited_nodes[cur_key]
            expanded_keys.add(cur_key)

            step_rels: list[dict[str, Any]] = []
            if dir_norm in ("FORWARD", "BOTH"):
                f_rels, f_lims = _fetch_forward_relations(
                    conn, cur_node, clean_rels, None, eff_rel_per_exp + 1, file_cache, sym_cache
                )
                lims.extend(f_lims)
                if len(f_rels) > eff_rel_per_exp:
                    f_rels = f_rels[:eff_rel_per_exp]
                    if "RELATION_LIMIT" not in truncation_reasons:
                        truncation_reasons.append("RELATION_LIMIT")
                step_rels.extend(f_rels)

            if dir_norm in ("REVERSE", "BOTH"):
                r_rels, r_lims = _fetch_reverse_relations(
                    conn, cur_node, clean_rels, None, eff_rel_per_exp + 1, file_cache, sym_cache
                )
                lims.extend(r_lims)
                if len(r_rels) > eff_rel_per_exp:
                    r_rels = r_rels[:eff_rel_per_exp]
                    if "RELATION_LIMIT" not in truncation_reasons:
                        truncation_reasons.append("RELATION_LIMIT")
                step_rels.extend(r_rels)

            # Deterministic ordering per expansion
            step_rels.sort(
                key=lambda e: (
                    e["lookup_direction"],
                    e["native_relation_type"],
                    (e.get("source_location") or {}).get("line_no") or 0,
                    e["relationship_ref"],
                )
            )

            for rel in step_rels:
                edge_ref = rel["relationship_ref"]
                if edge_ref in seen_edge_refs:
                    continue
                if len(observed_edges) >= eff_edge_budget:
                    if "EDGE_BUDGET" not in truncation_reasons:
                        truncation_reasons.append("EDGE_BUDGET")
                    frontier_remaining += 1
                    continue

                neighbor = rel["target"] if rel["lookup_direction"] == "FORWARD" else rel["source"]
                nkey = neighbor["node_key"]

                # Record the observed edge even if neighbor was already visited (preserves cycles & diamonds!)
                seen_edge_refs.add(edge_ref)
                observed_edges.append(rel)

                if nkey not in visited_nodes:
                    if len(visited_nodes) >= eff_node_budget:
                        if "NODE_BUDGET" not in truncation_reasons:
                            truncation_reasons.append("NODE_BUDGET")
                        frontier_remaining += 1
                        continue
                    next_depth = cur_depth + 1
                    visited_nodes[nkey] = {**neighbor, "min_depth": next_depth}
                    if next_depth > max_observed_depth:
                        max_observed_depth = next_depth
                    rep_paths[nkey] = [
                        *rep_paths[cur_key],
                        {
                            "relationship_ref": edge_ref,
                            "native_relation_type": rel["native_relation_type"],
                            "original_direction": rel["original_direction"],
                            "lookup_direction": rel["lookup_direction"],
                            "from_node_key": cur_key,
                            "to_node_key": nkey,
                        },
                    ]
                    if next_depth < eff_depth:
                        queue.append((nkey, next_depth))
                    else:
                        depth_limit_reached = True
                        frontier_remaining += 1
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc).lower():
            if "QUERY_EXECUTION_BUDGET" not in truncation_reasons:
                truncation_reasons.append("QUERY_EXECUTION_BUDGET")
            lims.append(f"Traversal interrupted after {eff_timeout} ms execution budget.")
        else:
            return {"contract_version": CONTRACT_VERSION, "status": "INDEX_UNAVAILABLE", "context": ctx, "error": str(exc)}
    finally:
        conn.set_progress_handler(None, 0)

    nodes_list = sorted(visited_nodes.values(), key=lambda n: (n["min_depth"], n["node_key"]))
    rep_paths_list = [
        {"target_node_key": n["node_key"], "min_depth": n["min_depth"], "steps": rep_paths[n["node_key"]]}
        for n in nodes_list
        if n["node_key"] != root_key
    ]
    unresolved_nodes = [n for n in nodes_list if n["resolution_status"] in ("UNRESOLVED", "VIRTUAL_CONTRACT")]

    truncated = bool(truncation_reasons)
    status = "FOUND" if observed_edges else "NO_RELATIONSHIPS_FOUND_IN_INDEX"

    payload: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "status": status,
        "context": ctx,
        "root_node": root,
        "traversal_direction": dir_norm,
        "applied_filters": {
            "relation_types": clean_rels,
        },
        "bounds": {
            "requested_depth": max_depth,
            "applied_depth": eff_depth,
            "applied_node_budget": eff_node_budget,
            "applied_edge_budget": eff_edge_budget,
            "applied_expansion_budget": eff_exp_budget,
            "applied_relations_per_expansion": eff_rel_per_exp,
            "applied_max_bytes": eff_max_bytes,
            "applied_query_timeout_ms": eff_timeout,
        },
        "statistics": {
            "observed_node_count": len(nodes_list),
            "observed_edge_count": len(observed_edges),
            "expanded_node_count": len(expanded_keys),
            "max_observed_depth": max_observed_depth,
            "depth_limit_reached": depth_limit_reached,
            "frontier_remaining": frontier_remaining,
        },
        "path_selection_policy": "FIRST_DETERMINISTIC_BFS_PATH",
        "all_paths_enumerated": False,
        "visited_nodes": nodes_list,
        "observed_relationships": observed_edges,
        "representative_paths": rep_paths_list,
        "unresolved_references": unresolved_nodes,
        "has_more": truncated,
        "truncated": truncated,
        "truncation_reasons": truncation_reasons,
        "coverage_limitations": list(dict.fromkeys([*lims, *ctx["scope_limitations"]])),
    }
    return _enforce_byte_budget(
        payload,
        "observed_relationships",
        eff_max_bytes,
        truncation_reasons,
        ("representative_paths", "unresolved_references"),
    )
