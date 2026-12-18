"""Compact SQLite graph queries for trace-posting, lifecycle, gaps, and symbol lookup."""

from __future__ import annotations

import sqlite3
from typing import Any, Optional


def _file_loc(path: Optional[str], line_no: Optional[int]) -> str:
    if not path:
        return "<unknown>"
    if line_no and line_no > 0:
        return f"{path}:{line_no}"
    return path


def _fetch_file_map(conn: sqlite3.Connection) -> dict[int, str]:
    return {int(r["id"]): r["path"] for r in conn.execute("SELECT id, path FROM files")}


def _doc_mechanism_modules(conn: sqlite3.Connection, doc_name: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT dm.mechanism_key, dm.file_id, dm.line_no,
               mm.module_ref, mm.raw_target, mm.source_module, mm.file_id AS map_file_id, mm.line_no AS map_line_no
        FROM doc_mechanisms dm
        LEFT JOIN mechanism_map mm ON mm.mechanism_key = dm.mechanism_key
        WHERE lower(dm.doc_name) = lower(?)
        ORDER BY dm.line_no, dm.mechanism_key
        """,
        (doc_name,),
    ).fetchall()
    return [dict(r) for r in rows]


def trace_posting(
    conn: sqlite3.Connection,
    doc_name: str,
    reg_name: Optional[str] = None,
) -> dict[str, Any]:
    """Trace end-to-end posting flow for a 1C document (optionally filtered to a single register)."""
    file_map = _fetch_file_map(conn)

    doc_row = conn.execute(
        "SELECT * FROM metadata_objects WHERE obj_type = 'Document' AND lower(name) = lower(?)",
        (doc_name,),
    ).fetchone()
    canon_doc = doc_row["name"] if doc_row else doc_name

    # Register records declared in XML
    if reg_name:
        reg_rows = conn.execute(
            "SELECT reg_type, reg_name FROM register_records WHERE lower(doc_name) = lower(?) AND lower(reg_name) = lower(?)",
            (canon_doc, reg_name),
        ).fetchall()
    else:
        reg_rows = conn.execute(
            "SELECT reg_type, reg_name FROM register_records WHERE lower(doc_name) = lower(?) ORDER BY reg_type, reg_name",
            (canon_doc,),
        ).fetchall()
    declared_regs = [f"{r['reg_type']}.{r['reg_name']}" for r in reg_rows]

    obj_owner = f"Document.{canon_doc}.ObjectModule"
    mgr_owner = f"Document.{canon_doc}.ManagerModule"

    # Entry symbol: ОбработкаПроведения
    posting_sym = conn.execute(
        """
        SELECT s.id, s.name, s.file_id, s.line_start, s.line_end
        FROM symbols s
        JOIN files f ON f.id = s.file_id
        WHERE lower(f.owner_ref) = lower(?) AND lower(s.name) = lower('ОбработкаПроведения')
        """,
        (obj_owner,),
    ).fetchone()

    chain: list[dict[str, Any]] = []
    if posting_sym:
        chain.append(
            {
                "stage": "entry",
                "src": f"{obj_owner}.ОбработкаПроведения",
                "dst": f"{obj_owner}.ОбработкаПроведения",
                "kind": "entry",
                "confidence": 1.0,
                "location": _file_loc(file_map.get(int(posting_sym["file_id"])), int(posting_sym["line_start"])),
                "note": f"lines {posting_sym['line_start']}-{posting_sym['line_end']}",
            }
        )

    # Direct & factory calls + manager callbacks from ОбработкаПроведения
    if posting_sym:
        out_edges = conn.execute(
            """
            SELECT e.src_ref, e.dst_ref, e.kind, e.confidence, e.rule_id, e.file_id, e.line_no, e.evidence_note
            FROM edges e
            WHERE e.src_symbol_id = ?
              AND e.kind IN ('direct_call', 'factory_dispatch', 'callback')
            ORDER BY e.line_no, e.id
            """,
            (int(posting_sym["id"]),),
        ).fetchall()
        seen_e: set[tuple[str, str, int]] = set()
        for e in out_edges:
            key = (e["dst_ref"], e["kind"], int(e["line_no"]))
            if key in seen_e:
                continue
            seen_e.add(key)
            chain.append(
                {
                    "stage": "posting_call" if e["kind"] != "callback" else "manager_callback",
                    "src": e["src_ref"] or f"{obj_owner}.ОбработкаПроведения",
                    "dst": e["dst_ref"],
                    "kind": e["kind"],
                    "confidence": float(e["confidence"]),
                    "rule_id": e["rule_id"],
                    "location": _file_loc(file_map.get(e["file_id"]), e["line_no"]),
                    "note": e["evidence_note"] or "",
                }
            )

    # Also capture factory_dispatch edges anywhere inside ObjectModule / ManagerModule of this doc
    doc_mod_file_ids = [
        int(r["id"])
        for r in conn.execute(
            "SELECT id FROM files WHERE lower(owner_ref) IN (lower(?), lower(?))",
            (obj_owner, mgr_owner),
        ).fetchall()
    ]
    if doc_mod_file_ids:
        ph = ",".join("?" for _ in doc_mod_file_ids)
        doc_factory_edges = conn.execute(
            f"""
            SELECT COALESCE(e.src_ref, sf.owner_ref || '.' || s.name, ef.owner_ref) AS resolved_src,
                   e.dst_ref, e.kind, e.confidence, e.rule_id, e.file_id, e.line_no, e.evidence_note
            FROM edges e
            LEFT JOIN symbols s ON s.id = e.src_symbol_id
            LEFT JOIN files sf ON sf.id = s.file_id
            LEFT JOIN files ef ON ef.id = e.file_id
            WHERE e.file_id IN ({ph})
              AND e.kind = 'factory_dispatch'
            ORDER BY e.line_no, e.id
            """,
            tuple(doc_mod_file_ids),
        ).fetchall()
        seen_f = {(c["src"], c["dst"], c["location"]) for c in chain}
        for e in doc_factory_edges:
            loc = _file_loc(file_map.get(e["file_id"]), e["line_no"])
            src_name = e["resolved_src"] or obj_owner
            if (src_name, e["dst_ref"], loc) in seen_f:
                continue
            seen_f.add((src_name, e["dst_ref"], loc))
            chain.append(
                {
                    "stage": "factory_dispatch",
                    "src": src_name,
                    "dst": e["dst_ref"],
                    "kind": e["kind"],
                    "confidence": float(e["confidence"]),
                    "rule_id": e["rule_id"],
                    "location": loc,
                    "note": e["evidence_note"] or "",
                }
            )

    # Bound mechanisms
    mechs = _doc_mechanism_modules(conn, canon_doc)
    mech_regs_map: dict[str, list[dict[str, Any]]] = {}
    for m in mechs:
        mod_ref = m.get("module_ref")
        if not mod_ref:
            continue
        rrows = conn.execute(
            "SELECT reg_type, reg_name, role, file_id, line_no FROM mechanism_registers WHERE lower(module_ref) = lower(?)",
            (mod_ref,),
        ).fetchall()
        mech_regs_map[mod_ref] = [dict(r) for r in rrows]

    # Filter mechanisms when --reg is specified
    reg_low = reg_name.lower() if reg_name else None
    selected_mechs: list[dict[str, Any]] = []
    relevant_mech_modules: set[str] = set()
    for m in mechs:
        mod_ref = m.get("module_ref")
        if not mod_ref:
            if not reg_low:
                selected_mechs.append(m)
            continue
        regs_for_m = mech_regs_map.get(mod_ref, [])
        touches_reg = True
        if reg_low:
            touches_reg = (
                any(r["reg_name"].lower() == reg_low for r in regs_for_m)
                or f".{reg_low}." in mod_ref.lower()
                or conn.execute(
                    "SELECT 1 FROM query_table_flows WHERE lower(owner_ref) = lower(?) AND lower(reg_name) = lower(?) LIMIT 1",
                    (mod_ref, reg_low),
                ).fetchone()
                is not None
            )
        if touches_reg:
            selected_mechs.append(m)
            relevant_mech_modules.add(mod_ref)

    for m in selected_mechs:
        mod_ref = m.get("module_ref")
        loc = _file_loc(file_map.get(m["file_id"]), m["line_no"])
        if mod_ref:
            regs_for_m = mech_regs_map.get(mod_ref, [])
            if reg_low:
                regs_for_m = [r for r in regs_for_m if r["reg_name"].lower() == reg_low]
            reg_names = sorted({f"{r['reg_type']}.{r['reg_name']}" for r in regs_for_m})
            chain.append(
                {
                    "stage": "mechanism_bind",
                    "src": f"{mgr_owner}.ЗарегистрироватьУчетныеМеханизмы",
                    "dst": f"{mod_ref}.ОтразитьДвижения",
                    "kind": "contract_bind",
                    "confidence": 0.75,
                    "rule_id": "erp_posting_reflect",
                    "location": loc,
                    "note": (
                        f"mechanism='{m['mechanism_key']}' -> {mod_ref}"
                        + (f" (registers: {', '.join(reg_names[:6])})" if reg_names else "")
                    ),
                }
            )
        else:
            chain.append(
                {
                    "stage": "mechanism_bind",
                    "src": f"{mgr_owner}.ЗарегистрироватьУчетныеМеханизмы",
                    "dst": f"MechanismMap.<missing:{m['mechanism_key']}>",
                    "kind": "factory_dispatch",
                    "confidence": 0.35,
                    "rule_id": "erp_accounting_mechanisms",
                    "location": loc,
                    "note": f"Unresolved mechanism key '{m['mechanism_key']}'",
                }
            )

    # Query-to-register flows
    target_regs_low: set[str] = set()
    if reg_low:
        target_regs_low.add(reg_low)
    else:
        for r in reg_rows:
            target_regs_low.add(r["reg_name"].lower())

    q_prod_rows = conn.execute(
        """
        SELECT q.owner_ref, s.name AS sym_name, q.table_key, q.reg_name, q.flow_role, q.file_id, q.line_no, q.evidence_note
        FROM query_table_flows q
        LEFT JOIN symbols s ON s.id = q.symbol_id
        WHERE (lower(q.owner_ref) = lower(?) OR lower(q.owner_ref) = lower(?))
          AND q.flow_role = 'produce_query'
        ORDER BY q.reg_name, q.line_no
        """,
        (mgr_owner, obj_owner),
    ).fetchall()

    for q in q_prod_rows:
        if reg_low and q["reg_name"].lower() != reg_low:
            continue
        target_regs_low.add(q["reg_name"].lower())
        sym_part = f".{q['sym_name']}" if q["sym_name"] else ""
        chain.append(
            {
                "stage": "query_produce",
                "src": f"{q['owner_ref']}{sym_part}",
                "dst": q["table_key"],
                "kind": "query_to_register",
                "confidence": 0.75,
                "rule_id": "query_key_produce",
                "location": _file_loc(file_map.get(q["file_id"]), q["line_no"]),
                "note": q["evidence_note"] or "",
            }
        )

    loader_owners = {obj_owner.lower(), mgr_owner.lower()} | {m.lower() for m in relevant_mech_modules}
    if loader_owners:
        placeholders = ",".join("?" for _ in loader_owners)
        q_load_rows = conn.execute(
            f"""
            SELECT q.owner_ref, s.name AS sym_name, q.table_key, q.reg_name, q.flow_role, q.file_id, q.line_no, q.evidence_note
            FROM query_table_flows q
            LEFT JOIN symbols s ON s.id = q.symbol_id
            WHERE lower(q.owner_ref) IN ({placeholders})
              AND q.flow_role IN ('load_movement', 'set_write', 'reflect_call')
            ORDER BY q.reg_name, q.line_no
            """,
            tuple(sorted(loader_owners)),
        ).fetchall()
        for q in q_load_rows:
            if reg_low and q["reg_name"].lower() != reg_low:
                continue
            if not reg_low and target_regs_low and q["reg_name"].lower() not in target_regs_low:
                if q["owner_ref"].lower() not in (obj_owner.lower(), mgr_owner.lower()):
                    continue
            target_regs_low.add(q["reg_name"].lower())
            sym_part = f".{q['sym_name']}" if q["sym_name"] else ""
            chain.append(
                {
                    "stage": "movement_load",
                    "src": f"{q['owner_ref']}{sym_part}",
                    "dst": f"Движения.{q['reg_name']}",
                    "kind": "query_to_register",
                    "confidence": 1.0 if q["flow_role"] in ("load_movement", "set_write") else 0.75,
                    "rule_id": q["flow_role"],
                    "location": _file_loc(file_map.get(q["file_id"]), q["line_no"]),
                    "note": q["evidence_note"] or "",
                }
            )

    if target_regs_low:
        hook_rows = conn.execute(
            """
            SELECT src_ref, dst_ref, confidence, rule_id, file_id, line_no, evidence_note
            FROM edges
            WHERE kind = 'post_write_hook'
            ORDER BY src_ref, line_no
            """
        ).fetchall()
        for h in hook_rows:
            src_reg = h["src_ref"] or ""
            r_short = src_reg.split(".", 1)[1].lower() if "." in src_reg else src_reg.lower()
            if r_short not in target_regs_low:
                continue
            chain.append(
                {
                    "stage": "post_write_hook",
                    "src": src_reg,
                    "dst": h["dst_ref"],
                    "kind": "post_write_hook",
                    "confidence": float(h["confidence"]),
                    "rule_id": h["rule_id"],
                    "location": _file_loc(file_map.get(h["file_id"]), h["line_no"]),
                    "note": h["evidence_note"] or "",
                }
            )

    gap_result = query_gaps(conn, doc_name=canon_doc, max_conf=0.5)
    gaps_list = gap_result["gaps"]

    warnings: list[str] = []
    if reg_name:
        has_q_or_m = any(c["stage"] in ("query_produce", "movement_load", "mechanism_bind") for c in chain)
        if not has_q_or_m:
            warnings.append(
                f"No static query/mechanism link resolved for register '{reg_name}' in Document.{canon_doc}; "
                "check dynamic dispatch, deferred posting, or gaps."
            )
    if not chain and not gaps_list:
        warnings.append(
            f"Document '{canon_doc}' has no indexed posting symbols or edges; verify document name and XML/BSL presence."
        )

    return {
        "document": canon_doc,
        "register_filter": reg_name,
        "metadata": {
            "exists": doc_row is not None,
            "xml_path": doc_row["xml_path"] if doc_row else None,
            "posting": doc_row["posting"] if doc_row else None,
            "write_mode": doc_row["write_mode"] if doc_row else None,
            "register_records": declared_regs,
        },
        "mechanisms_count": len(selected_mechs),
        "chain": chain,
        "gaps": gaps_list,
        "low_confidence_edges": gap_result["low_confidence_edges"],
        "warnings": warnings,
    }


def doc_lifecycle(
    conn: sqlite3.Connection,
    doc_name: str,
    group_subs_by: Optional[str] = None,
) -> dict[str, Any]:
    """Return full document lifecycle: ObjectModule handlers, DefinedTypes, EventSubscriptions, and gaps."""
    file_map = _fetch_file_map(conn)

    doc_row = conn.execute(
        "SELECT * FROM metadata_objects WHERE obj_type = 'Document' AND lower(name) = lower(?)",
        (doc_name,),
    ).fetchone()
    canon_doc = doc_row["name"] if doc_row else doc_name

    obj_owner = f"Document.{canon_doc}.ObjectModule"
    lifecycle_handler_names = {
        "передзаписью",
        "призаписи",
        "обработкапроведения",
        "обработкаудаленияпроведения",
        "обработкапроверкизаполнения",
        "обработказаполнения",
        "передудалением",
        "прикопировании",
        "приустановкеновогономера",
    }

    handler_rows = conn.execute(
        """
        SELECT s.id, s.name, s.file_id, s.line_start, s.line_end, s.is_export
        FROM symbols s
        JOIN files f ON f.id = s.file_id
        WHERE lower(f.owner_ref) = lower(?)
        ORDER BY s.line_start
        """,
        (obj_owner,),
    ).fetchall()

    object_handlers: list[dict[str, Any]] = []
    for h in handler_rows:
        if h["name"].lower() not in lifecycle_handler_names:
            continue
        calls = conn.execute(
            """
            SELECT dst_ref, kind, confidence, file_id, line_no
            FROM edges
            WHERE src_symbol_id = ?
            ORDER BY line_no, id
            LIMIT 20
            """,
            (int(h["id"]),),
        ).fetchall()
        object_handlers.append(
            {
                "handler": h["name"],
                "location": _file_loc(file_map.get(int(h["file_id"])), int(h["line_start"])),
                "line_end": int(h["line_end"]),
                "calls": [
                    {
                        "dst": c["dst_ref"],
                        "kind": c["kind"],
                        "confidence": float(c["confidence"]),
                        "location": _file_loc(file_map.get(c["file_id"]), c["line_no"]),
                    }
                    for c in calls
                ],
            }
        )

    dt_rows = conn.execute(
        """
        SELECT DISTINCT defined_type, member_type
        FROM defined_type_members
        WHERE lower(member_name) = lower(?)
          AND member_type IN ('DocumentObject', 'DocumentRef')
        ORDER BY defined_type, member_type
        """,
        (canon_doc,),
    ).fetchall()
    defined_types = [f"{r['defined_type']} ({r['member_type']})" for r in dt_rows]

    doc_obj_type = f"DocumentObject.{canon_doc}"
    sub_rows = conn.execute(
        """
        SELECT name, event_name, source_kind, source_type, via_defined_type,
               handler_module, handler_method, xml_path, line_no
        FROM subscriptions
        WHERE lower(source_type) = lower(?)
           OR (source_kind = 'base_object' AND lower(source_type) IN ('documentobject', 'documentref'))
        ORDER BY event_name, source_kind, name
        """,
        (doc_obj_type,),
    ).fetchall()

    subs_list: list[dict[str, Any]] = []
    for s in sub_rows:
        subs_list.append(
            {
                "name": s["name"],
                "event": s["event_name"],
                "source_kind": s["source_kind"],
                "source_type": s["source_type"],
                "via_defined_type": s["via_defined_type"],
                "handler": f"CommonModule.{s['handler_module']}.{s['handler_method']}",
                "confidence": 1.0,
                "location": _file_loc(s["xml_path"], int(s["line_no"])),
            }
        )

    grouped_subs: Optional[dict[str, list[dict[str, Any]]]] = None
    if group_subs_by == "source_kind":
        grouped_subs = {"direct": [], "defined_type": [], "base_object": []}
        for item in subs_list:
            grouped_subs.setdefault(item["source_kind"], []).append(item)
    elif group_subs_by == "event":
        grouped_subs = {}
        for item in subs_list:
            grouped_subs.setdefault(item["event"], []).append(item)

    reg_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM register_records WHERE lower(doc_name) = lower(?)",
            (canon_doc,),
        ).fetchone()[0]
    )

    gaps_data = query_gaps(conn, doc_name=canon_doc, max_conf=0.5)

    return {
        "document": canon_doc,
        "metadata": {
            "exists": doc_row is not None,
            "xml_path": doc_row["xml_path"] if doc_row else None,
            "posting": doc_row["posting"] if doc_row else None,
            "write_mode": doc_row["write_mode"] if doc_row else None,
            "register_records_count": reg_count,
        },
        "object_handlers": object_handlers,
        "defined_types": defined_types,
        "subscriptions_total": len(subs_list),
        "group_subs_by": group_subs_by,
        "subscriptions": grouped_subs if grouped_subs is not None else subs_list,
        "gaps": gaps_data["gaps"],
    }


def query_gaps(
    conn: sqlite3.Connection,
    doc_name: Optional[str] = None,
    max_conf: float = 0.8,
    limit: int = 200,
) -> dict[str, Any]:
    """Return static analysis gaps and edges with confidence <= max_conf."""
    file_map = _fetch_file_map(conn)

    if doc_name:
        doc_row = conn.execute(
            "SELECT name FROM metadata_objects WHERE obj_type = 'Document' AND lower(name) = lower(?)",
            (doc_name,),
        ).fetchone()
        canon_doc = doc_row["name"] if doc_row else doc_name

        doc_prefix = f"document.{canon_doc.lower()}."
        sub_names = [
            f"EventSubscription.{r['name']}"
            for r in conn.execute(
                """
                SELECT DISTINCT name FROM subscriptions
                WHERE lower(source_type) = lower(?)
                   OR (source_kind = 'base_object' AND lower(source_type) = 'documentobject')
                """,
                (f"DocumentObject.{canon_doc}",),
            ).fetchall()
        ]
        mech_mods = [
            m["module_ref"] for m in _doc_mechanism_modules(conn, canon_doc) if m.get("module_ref")
        ]

        gap_rows = conn.execute(
            """
            SELECT owner_ref, symbol_name, reason, file_id, line_no, raw_expr
            FROM gaps
            WHERE lower(owner_ref) LIKE ?
            ORDER BY owner_ref, line_no, id
            LIMIT ?
            """,
            (doc_prefix + "%", limit),
        ).fetchall()

        extra_owners = sorted({o.lower() for o in (sub_names + mech_mods)})
        extra_gap_rows: list[sqlite3.Row] = []
        if extra_owners and len(gap_rows) < limit:
            ph = ",".join("?" for _ in extra_owners)
            extra_gap_rows = conn.execute(
                f"""
                SELECT owner_ref, symbol_name, reason, file_id, line_no, raw_expr
                FROM gaps
                WHERE lower(owner_ref) IN ({ph})
                ORDER BY owner_ref, line_no, id
                LIMIT ?
                """,
                (*extra_owners, limit - len(gap_rows)),
            ).fetchall()

        all_gap_rows = list(gap_rows) + list(extra_gap_rows)

        # Find all file_ids belonging to Document.<canon_doc>.*
        doc_file_ids = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM files WHERE lower(owner_ref) LIKE ?",
                (doc_prefix + "%",),
            ).fetchall()
        ]
        if doc_file_ids:
            df_ph = ",".join("?" for _ in doc_file_ids)
            edge_rows = conn.execute(
                f"""
                SELECT COALESCE(e.src_ref, sf.owner_ref || '.' || s.name, ef.owner_ref) AS resolved_src,
                       e.dst_ref, e.kind, e.confidence, e.rule_id, e.file_id, e.line_no, e.evidence_note
                FROM edges e
                LEFT JOIN symbols s ON s.id = e.src_symbol_id
                LEFT JOIN files sf ON sf.id = s.file_id
                LEFT JOIN files ef ON ef.id = e.file_id
                WHERE (e.file_id IN ({df_ph}) OR (e.src_ref IS NOT NULL AND lower(e.src_ref) LIKE ?))
                  AND e.confidence <= ?
                ORDER BY e.confidence ASC, e.line_no ASC, e.id ASC
                LIMIT ?
                """,
                (*doc_file_ids, doc_prefix + "%", max_conf, limit),
            ).fetchall()
        else:
            edge_rows = []
    else:
        canon_doc = None
        all_gap_rows = conn.execute(
            """
            SELECT owner_ref, symbol_name, reason, file_id, line_no, raw_expr
            FROM gaps
            ORDER BY reason, owner_ref, line_no, id
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        edge_rows = conn.execute(
            """
            SELECT COALESCE(e.src_ref, sf.owner_ref || '.' || s.name, ef.owner_ref) AS resolved_src,
                   e.dst_ref, e.kind, e.confidence, e.rule_id, e.file_id, e.line_no, e.evidence_note
            FROM edges e
            LEFT JOIN symbols s ON s.id = e.src_symbol_id
            LEFT JOIN files sf ON sf.id = s.file_id
            LEFT JOIN files ef ON ef.id = e.file_id
            WHERE e.confidence <= ?
            ORDER BY e.confidence ASC, e.id ASC
            LIMIT ?
            """,
            (max_conf, limit),
        ).fetchall()

    gaps = [
        {
            "owner_ref": r["owner_ref"],
            "symbol_name": r["symbol_name"],
            "reason": r["reason"],
            "location": _file_loc(file_map.get(r["file_id"]), r["line_no"]),
            "raw_expr": r["raw_expr"],
        }
        for r in all_gap_rows
    ]

    low_conf_edges = [
        {
            "src": r["resolved_src"] or "",
            "dst": r["dst_ref"],
            "kind": r["kind"],
            "confidence": float(r["confidence"]),
            "rule_id": r["rule_id"],
            "location": _file_loc(file_map.get(r["file_id"]), r["line_no"]),
            "note": r["evidence_note"] or "",
        }
        for r in edge_rows
    ]

    reason_counts: dict[str, int] = {}
    for g in gaps:
        reason_counts[g["reason"]] = reason_counts.get(g["reason"], 0) + 1

    return {
        "document": canon_doc,
        "max_conf": max_conf,
        "gaps_count": len(gaps),
        "reason_counts": reason_counts,
        "gaps": gaps,
        "low_confidence_edges_count": len(low_conf_edges),
        "low_confidence_edges": low_conf_edges,
    }


def search_symbols(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Search indexed BSL symbols by substring in module/owner or procedure name."""
    like = f"%{query.lower()}%"
    rows = conn.execute(
        """
        SELECT f.owner_ref, f.path, s.name, s.sym_kind, s.is_export, s.directive,
               s.line_start, s.line_end, s.params
        FROM symbols s
        JOIN files f ON f.id = s.file_id
        WHERE lower(s.name) LIKE ? OR lower(f.owner_ref) LIKE ?
        ORDER BY s.is_export DESC, f.owner_ref, s.line_start
        LIMIT ?
        """,
        (like, like, limit),
    ).fetchall()
    return [
        {
            "ref": f"{r['owner_ref']}.{r['name']}",
            "sym_kind": r["sym_kind"],
            "is_export": bool(r["is_export"]),
            "directive": r["directive"],
            "location": _file_loc(r["path"], int(r["line_start"])),
            "line_end": int(r["line_end"]),
            "params": r["params"],
        }
        for r in rows
    ]


def get_index_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return compact summary counts of the SQLite index."""
    tables = [
        "files",
        "metadata_objects",
        "defined_type_members",
        "subscriptions",
        "register_records",
        "symbols",
        "calls",
        "mechanism_map",
        "doc_mechanisms",
        "edges",
        "gaps",
    ]
    counts = {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in tables}
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta_info")}
    return {"counts": counts, "meta": meta}
