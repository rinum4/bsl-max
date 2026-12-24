"""Pass 3: Declarative Dispatch Pass (supports full and per-file incremental recomputation)."""

from __future__ import annotations

import fnmatch
import sqlite3
from typing import Any, Optional

from bsl_index.models import FactoryRule, RulesConfig
from bsl_index.utils import resolve_ru_module_target


def _matches_mechanism_source(
    module_name: str,
    symbol_name: str,
    rules: RulesConfig,
) -> bool:
    mod_low = module_name.lower()
    sym_low = symbol_name.lower()
    for mmap in rules.mechanism_maps:
        for src in mmap.sources:
            mod_ok = True
            fn_ok = True
            if src.module:
                mod_ok = mod_low == src.module.lower()
            elif src.module_glob:
                mod_ok = fnmatch.fnmatch(mod_low, src.module_glob.lower())
            if src.function:
                fn_ok = sym_low == src.function.lower()
            elif src.function_glob:
                fn_ok = fnmatch.fnmatch(sym_low, src.function_glob.lower())
            if mod_ok and fn_ok:
                return True
    return False


def _find_factory_rule(
    rules: RulesConfig,
    call_kind: str,
    callee_module: str | None,
    callee_method: str | None,
) -> FactoryRule | None:
    if call_kind == "dynamic_index":
        coll_low = (callee_module or "").lower()
        for fr in rules.factory_rules:
            if fr.collection and fr.collection.lower() == coll_low:
                return fr
        return None

    full = f"{callee_module}.{callee_method}" if callee_module and callee_method else (callee_method or "")
    full_low = full.lower()
    meth_low = (callee_method or "").lower()
    for fr in rules.factory_rules:
        if fr.collection:
            continue
        pat_low = fr.pattern.lower()
        if full_low == pat_low or full_low.endswith("." + pat_low) or meth_low == pat_low:
            return fr
    return None


def _build_register_type_map(conn: sqlite3.Connection) -> dict[str, str]:
    reg_map: dict[str, str] = {}
    for row in conn.execute(
        """
        SELECT obj_type, name FROM metadata_objects
        WHERE obj_type IN ('AccumulationRegister', 'InformationRegister', 'AccountingRegister', 'CalculationRegister')
        """
    ):
        reg_map[row["name"].lower()] = row["obj_type"]
    for row in conn.execute("SELECT DISTINCT reg_type, reg_name FROM register_records"):
        reg_map.setdefault(row["reg_name"].lower(), row["reg_type"])
    return reg_map


def _load_known_common_modules(conn: sqlite3.Connection) -> dict[str, str]:
    mods: dict[str, str] = {}
    for row in conn.execute("SELECT name FROM metadata_objects WHERE obj_type = 'CommonModule'"):
        mods[row["name"].lower()] = row["name"]
    for row in conn.execute(
        "SELECT DISTINCT module_name FROM files WHERE kind = 'bsl' AND module_kind = 'CommonModule' AND module_name IS NOT NULL"
    ):
        mods.setdefault(row["module_name"].lower(), row["module_name"])
    return mods


def _in_clause(ids: set[int]) -> tuple[str, tuple[int, ...]]:
    ordered = tuple(sorted(ids))
    return (",".join("?" for _ in ordered), ordered)


def _bind_contracts_for_docs(
    conn: sqlite3.Connection,
    rules: RulesConfig,
    docs_to_bind: set[str],
    mechanism_map: dict[str, str],
    add_edge: Any,
    add_gap: Any,
) -> None:
    """Bind declarative posting contracts for the given set of document names."""
    if not docs_to_bind:
        return

    # Fetch doc_mechanisms for target docs
    doc_mechs: dict[str, list[tuple[str, int, int]]] = {}
    doc_list = sorted(docs_to_bind)
    ph = ",".join("?" for _ in doc_list)
    for row in conn.execute(
        f"SELECT doc_name, mechanism_key, file_id, line_no FROM doc_mechanisms WHERE doc_name IN ({ph})",
        tuple(doc_list),
    ):
        doc_mechs.setdefault(row["doc_name"], []).append(
            (row["mechanism_key"], int(row["file_id"]), int(row["line_no"]))
        )

    # Fetch relevant ObjectModule/ManagerModule symbols for these documents only
    wanted_owners: list[str] = []
    for d in doc_list:
        wanted_owners.append(f"Document.{d}.ObjectModule")
        wanted_owners.append(f"Document.{d}.ManagerModule")

    sym_lookup: dict[tuple[str, str], tuple[int, str, int, int]] = {}
    # Batch IN clause in chunks of 400 to stay well below SQLite variable limits
    for idx in range(0, len(wanted_owners), 400):
        chunk = wanted_owners[idx : idx + 400]
        cph = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"""
            SELECT s.id, f.owner_ref, s.name, s.file_id, s.line_start
            FROM symbols s
            JOIN files f ON f.id = s.file_id
            WHERE f.owner_ref IN ({cph})
            """,
            tuple(chunk),
        ):
            sym_lookup[(row["owner_ref"].lower(), row["name"].lower())] = (
                int(row["id"]),
                row["name"],
                int(row["file_id"]),
                int(row["line_start"]),
            )

    for doc_name in doc_list:
        obj_owner = f"Document.{doc_name}.ObjectModule"
        mgr_owner = f"Document.{doc_name}.ManagerModule"
        posting_sym = sym_lookup.get((obj_owner.lower(), "обработкапроведения"))
        posting_sid = posting_sym[0] if posting_sym else None
        posting_src_ref = None if posting_sid is not None else f"{obj_owner}.ОбработкаПроведения"
        posting_file_id = posting_sym[2] if posting_sym else None
        posting_line = posting_sym[3] if posting_sym else 0

        for crule in rules.contracts:
            if crule.bind_to == "document_manager":
                target_sym = sym_lookup.get((mgr_owner.lower(), crule.target_method.lower()))
                if target_sym:
                    add_edge(
                        posting_sid,
                        posting_src_ref,
                        f"{mgr_owner}.{target_sym[1]}",
                        crule.kind,
                        crule.confidence,
                        crule.id,
                        posting_file_id if posting_file_id is not None else target_sym[2],
                        posting_line if posting_line else target_sym[3],
                        f"Contract {crule.virtual_node} -> {mgr_owner}.{target_sym[1]}",
                    )
            elif crule.bind_to == "mechanism_module":
                for mech_key, m_file_id, m_line in doc_mechs.get(doc_name, []):
                    mod_ref = mechanism_map.get(mech_key)
                    if mod_ref:
                        dst = f"{mod_ref}.{crule.target_method}"
                        add_edge(
                            posting_sid,
                            posting_src_ref,
                            dst,
                            crule.kind,
                            crule.confidence,
                            crule.id,
                            m_file_id,
                            m_line,
                            f"Mechanism '{mech_key}' -> {dst} via {crule.virtual_node}",
                        )
                    else:
                        if crule == rules.contracts[0]:
                            add_edge(
                                posting_sid,
                                posting_src_ref,
                                f"MechanismMap.<missing:{mech_key}>",
                                "factory_dispatch",
                                0.35,
                                crule.id,
                                m_file_id,
                                m_line,
                                f"Unresolved mechanism key '{mech_key}'",
                            )
                            add_gap(
                                mgr_owner,
                                "ЗарегистрироватьУчетныеМеханизмы",
                                "unresolved_receiver",
                                m_file_id,
                                m_line,
                                f'МеханизмыДокумента.Добавить("{mech_key}") // key missing from mechanism_map',
                            )


def _process_calls_scope(
    conn: sqlite3.Connection,
    rules: RulesConfig,
    known_common_modules: dict[str, str],
    mechanism_map: dict[str, str],
    reg_type_map: dict[str, str],
    target_file_ids: Optional[set[int]],
    add_edge: Any,
    add_gap: Any,
) -> set[str]:
    """Process calls (either globally or scoped to target_file_ids).

    Populates doc_mechanisms, mechanism_registers, edges, gaps.
    Returns set of document names participating in ПроведениеДокументов within this scope.
    """
    contract_virtuals = {c.virtual_node.lower(): c for c in rules.contracts}

    # Build file_id -> (owner_ref, module_name) and symbol_id -> name for scope
    if target_file_ids is None:
        file_meta = {
            int(r["id"]): (r["owner_ref"] or "", r["module_name"] or "")
            for r in conn.execute("SELECT id, owner_ref, module_name FROM files WHERE kind = 'bsl'")
        }
        sym_name_by_id = {int(r["id"]): r["name"] for r in conn.execute("SELECT id, name FROM symbols")}
        where_file = ""
        params: tuple[Any, ...] = ()
    else:
        ph, params = _in_clause(target_file_ids)
        file_meta = {
            int(r["id"]): (r["owner_ref"] or "", r["module_name"] or "")
            for r in conn.execute(f"SELECT id, owner_ref, module_name FROM files WHERE id IN ({ph})", params)
        }
        sym_name_by_id = {
            int(r["id"]): r["name"]
            for r in conn.execute(f"SELECT id, name FROM symbols WHERE file_id IN ({ph})", params)
        }
        where_file = f"AND file_id IN ({ph})"

    # 1. doc_mechanisms
    docs_calling_posting: set[str] = set()
    doc_mech_rows: list[tuple[Any, ...]] = []
    for row in conn.execute(
        f"SELECT file_id, target_arg, line_no FROM calls WHERE call_kind = 'mech_register' {where_file}",
        params,
    ):
        fid = int(row["file_id"])
        owner_ref = file_meta.get(fid, ("", ""))[0]
        parts = owner_ref.split(".")
        if len(parts) >= 2 and parts[0] == "Document" and row["target_arg"]:
            doc_name = parts[1]
            docs_calling_posting.add(doc_name)
            doc_mech_rows.append((doc_name, row["target_arg"], fid, int(row["line_no"])))

    if doc_mech_rows:
        conn.executemany(
            "INSERT OR IGNORE INTO doc_mechanisms(doc_name, mechanism_key, file_id, line_no) VALUES (?, ?, ?, ?)",
            doc_mech_rows,
        )

    # 2. mechanism_registers
    mech_reg_rows: list[tuple[Any, ...]] = []
    for row in conn.execute(
        f"""
        SELECT file_id, call_kind, callee_module, callee_method, target_arg, is_literal, line_no
        FROM calls
        WHERE call_kind IN ('subordinate_reg', 'reflect_call') {where_file}
        """,
        params,
    ):
        fid = int(row["file_id"])
        owner_ref = file_meta.get(fid, ("", ""))[0]
        if row["call_kind"] == "subordinate_reg":
            reg_type = row["callee_module"] or "AccumulationRegister"
            role = row["callee_method"] or "subordinate"
            reg_name = row["target_arg"]
            if reg_name:
                mech_reg_rows.append((owner_ref, reg_type, reg_name, role, fid, int(row["line_no"])))
        elif row["call_kind"] == "reflect_call" and row["is_literal"] and row["target_arg"]:
            reg_name = row["target_arg"]
            reg_type = reg_type_map.get(reg_name.lower(), "AccumulationRegister")
            mech_reg_rows.append((owner_ref, reg_type, reg_name, "reflect", fid, int(row["line_no"])))

    if mech_reg_rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO mechanism_registers(
                module_ref, reg_type, reg_name, role, file_id, line_no
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            mech_reg_rows,
        )

    # 3. Process direct_call, local_call, factory_call, factory_var_call, dynamic_index, dynamic_eval
    sql_calls = (
        f"""
        SELECT file_id, src_symbol_id, call_kind,
               callee_module, callee_method, target_arg, is_literal, raw_expr, line_no
        FROM calls
        WHERE call_kind IN ('direct_call', 'local_call', 'factory_call', 'factory_var_call', 'dynamic_index', 'dynamic_eval')
        {where_file}
        """
    )

    for row in conn.execute(sql_calls, params):
        file_id = int(row["file_id"])
        sid = row["src_symbol_id"]
        owner_ref = file_meta.get(file_id, ("", ""))[0]
        call_kind: str = row["call_kind"]
        callee_mod: str | None = row["callee_module"]
        callee_meth: str | None = row["callee_method"]
        target_arg: str | None = row["target_arg"]
        is_literal = bool(row["is_literal"])
        raw_expr: str = row["raw_expr"] or ""
        line_no = int(row["line_no"])

        sym_name = sym_name_by_id.get(sid, "<module>") if sid is not None else "<module>"
        # Normalized edges: store src_ref ONLY when src_symbol_id IS NULL (saves ~240 MB + 330 MB index!)
        src_ref = owner_ref if sid is None else None

        if call_kind == "local_call":
            if callee_meth:
                target_owner = callee_mod or owner_ref
                add_edge(sid, src_ref, f"{target_owner}.{callee_meth}", "direct_call", 1.0, None, file_id, line_no)
            continue

        if call_kind == "factory_var_call":
            if callee_mod and callee_meth:
                add_edge(
                    sid,
                    src_ref,
                    f"{callee_mod}.{callee_meth}",
                    "factory_dispatch",
                    0.75,
                    "local_factory_var",
                    file_id,
                    line_no,
                    f"Resolved via local factory variable '{target_arg}'",
                )
            continue

        if call_kind == "dynamic_eval":
            add_edge(
                sid,
                src_ref,
                f"dynamic:eval({callee_meth})",
                "factory_dispatch",
                0.35,
                "dynamic_eval",
                file_id,
                line_no,
                raw_expr[:160],
            )
            add_gap(owner_ref, sym_name, "dynamic_eval", file_id, line_no, raw_expr)
            continue

        if call_kind == "factory_call":
            rule = _find_factory_rule(rules, "factory_call", callee_mod, callee_meth)
            rule_id = rule.id if rule else "factory_generic"
            conf_lit = rule.confidence_literal if rule else 0.75
            conf_map = rule.confidence_map if rule else 0.75
            conf_unres = rule.confidence_unresolved if rule else 0.35
            gap_reason = rule.gap_reason if rule else "unresolved_receiver"
            prefix_map = rule.supported_prefixes if rule else None

            if is_literal and target_arg:
                canon_mod, _ = resolve_ru_module_target(target_arg, prefix_map=prefix_map)
                add_edge(
                    sid,
                    src_ref,
                    canon_mod,
                    "factory_dispatch",
                    conf_lit,
                    rule_id,
                    file_id,
                    line_no,
                    f"Factory literal '{target_arg}' -> {canon_mod}",
                )
            elif (
                rule is not None
                and rule.resolve_mode == "common_module_or_mechanism_map"
                and target_arg
                and "механизмыконфигурации" in target_arg.lower()
            ):
                add_edge(
                    sid,
                    src_ref,
                    "MechanismMap:*",
                    "factory_dispatch",
                    conf_map,
                    rule_id,
                    file_id,
                    line_no,
                    f"Dispatched via mechanism_map ({len(mechanism_map)} entries); bound per document via contracts",
                )
            else:
                add_edge(
                    sid,
                    src_ref,
                    f"dynamic_family:{rule_id}",
                    "factory_dispatch",
                    conf_unres,
                    rule_id,
                    file_id,
                    line_no,
                    f"Unresolved factory argument: {target_arg or raw_expr[:100]}",
                )
                add_gap(owner_ref, sym_name, gap_reason, file_id, line_no, raw_expr)
            continue

        if call_kind == "dynamic_index":
            rule = _find_factory_rule(rules, "dynamic_index", callee_mod, callee_meth)
            if rule is None:
                target_type = callee_mod or "Collection"
                if is_literal and target_arg:
                    canon_mod, _ = resolve_ru_module_target(f"{target_type}.{target_arg}")
                    dst = f"{canon_mod}.{callee_meth}" if callee_meth else canon_mod
                    add_edge(sid, src_ref, dst, "factory_dispatch", 0.75, "collection_index_literal", file_id, line_no)
                else:
                    dst = f"dynamic_family:{target_type}" + (f".{callee_meth}" if callee_meth else "")
                    add_edge(
                        sid,
                        src_ref,
                        dst,
                        "factory_dispatch",
                        0.35,
                        "collection_index_dynamic",
                        file_id,
                        line_no,
                        f"Unresolved dynamic index: {callee_mod}[{target_arg}]",
                    )
                    add_gap(owner_ref, sym_name, "unresolved_receiver", file_id, line_no, raw_expr)
            else:
                if is_literal and target_arg:
                    base = f"{rule.target_type}.{target_arg}.{rule.target_module}"
                    dst = f"{base}.{callee_meth}" if callee_meth else base
                    add_edge(
                        sid,
                        src_ref,
                        dst,
                        "factory_dispatch",
                        rule.confidence_literal,
                        rule.id,
                        file_id,
                        line_no,
                        f'Literal index {callee_mod}["{target_arg}"]',
                    )
                else:
                    dst = f"dynamic_family:{rule.target_type}" + (f".{callee_meth}" if callee_meth else "")
                    add_edge(
                        sid,
                        src_ref,
                        dst,
                        "factory_dispatch",
                        rule.confidence_unresolved,
                        rule.id,
                        file_id,
                        line_no,
                        f"Unresolved dynamic index {callee_mod}[{target_arg}]",
                    )
                    add_gap(owner_ref, sym_name, rule.gap_reason, file_id, line_no, raw_expr)
            continue

        if call_kind == "direct_call" and callee_mod and callee_meth:
            if owner_ref.startswith("Document.") and callee_mod.lower() == "проведениедокументов":
                parts = owner_ref.split(".")
                if len(parts) >= 2:
                    docs_calling_posting.add(parts[1])

            vkey = f"{callee_mod}.{callee_meth}".lower()
            if vkey in contract_virtuals:
                crule = contract_virtuals[vkey]
                add_edge(
                    sid,
                    src_ref,
                    crule.virtual_node,
                    crule.kind,
                    crule.confidence,
                    crule.id,
                    file_id,
                    line_no,
                    f"Virtual contract dispatch: {crule.virtual_node}",
                )
                continue

            if "." in callee_mod:
                canon_mod, tag = resolve_ru_module_target(callee_mod)
                if tag != "unknown":
                    add_edge(
                        sid,
                        src_ref,
                        f"{canon_mod}.{callee_meth}",
                        "direct_call",
                        1.0,
                        None,
                        file_id,
                        line_no,
                    )
            else:
                cm_canon = known_common_modules.get(callee_mod.lower())
                if cm_canon is not None:
                    add_edge(
                        sid,
                        src_ref,
                        f"CommonModule.{cm_canon}.{callee_meth}",
                        "direct_call",
                        1.0,
                        None,
                        file_id,
                        line_no,
                    )

    return docs_calling_posting


def run_dispatch_pass(conn: sqlite3.Connection, rules: RulesConfig) -> None:
    """Full rebuild of mechanism_map, doc_mechanisms, mechanism_registers, dispatch edges, and gaps."""
    conn.execute("DELETE FROM mechanism_map")
    conn.execute("DELETE FROM doc_mechanisms")
    conn.execute("DELETE FROM mechanism_registers")
    conn.execute(
        "DELETE FROM edges WHERE kind NOT IN ('type_reference', 'contains_form', 'contains_command', 'subsystem_contains', 'handler_reference')"
    )
    conn.execute("DELETE FROM gaps")

    known_common_modules = _load_known_common_modules(conn)
    reg_type_map = _build_register_type_map(conn)

    edges_batch: list[tuple[Any, ...]] = []
    gaps_batch: list[tuple[Any, ...]] = []

    def add_edge(
        src_symbol_id: int | None,
        src_ref: str | None,
        dst_ref: str,
        kind: str,
        confidence: float,
        rule_id: str | None,
        file_id: int | None,
        line_no: int,
        evidence_note: str | None = None,
    ) -> None:
        edges_batch.append(
            (src_symbol_id, src_ref, dst_ref, kind, confidence, rule_id, file_id, line_no, evidence_note)
        )

    def add_gap(
        owner_ref: str,
        symbol_name: str,
        reason: str,
        file_id: int | None,
        line_no: int,
        raw_expr: str,
    ) -> None:
        gaps_batch.append((owner_ref, symbol_name, reason, file_id, line_no, raw_expr[:250]))

    # 1. Extract mechanism_map
    mechanism_map: dict[str, str] = {}
    mech_map_rows: list[tuple[Any, ...]] = []

    for row in conn.execute(
        """
        SELECT c.file_id, f.owner_ref, f.module_name, s.name AS sym_name,
               c.callee_module, c.target_arg, c.line_no
        FROM calls c
        JOIN files f ON f.id = c.file_id
        LEFT JOIN symbols s ON s.id = c.src_symbol_id
        WHERE c.call_kind = 'mech_map_entry'
        """
    ):
        owner_ref = row["owner_ref"] or ""
        mod_name = row["module_name"] or owner_ref.split(".")[-1]
        sym_name = row["sym_name"] or ""

        if not _matches_mechanism_source(mod_name, sym_name, rules):
            continue

        mech_key = row["callee_module"] or ""
        raw_target = row["target_arg"] or ""
        if not mech_key or not raw_target:
            continue

        canon_mod, _ = resolve_ru_module_target(raw_target)
        mechanism_map[mech_key] = canon_mod
        mech_map_rows.append((mech_key, canon_mod, raw_target, owner_ref, int(row["file_id"]), int(row["line_no"])))

    if mech_map_rows:
        conn.executemany(
            """
            INSERT OR REPLACE INTO mechanism_map(
                mechanism_key, module_ref, raw_target, source_module, file_id, line_no
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            mech_map_rows,
        )

    # 2-4. Process all calls
    docs_calling_posting = _process_calls_scope(
        conn, rules, known_common_modules, mechanism_map, reg_type_map, None, add_edge, add_gap
    )

    # 5. Bind declarative contracts per document
    _bind_contracts_for_docs(conn, rules, docs_calling_posting, mechanism_map, add_edge, add_gap)

    # 6. Subscription edges & missing_handler gaps
    file_path_to_id: dict[str, int] = {
        row["path"]: int(row["id"]) for row in conn.execute("SELECT id, path FROM files WHERE kind LIKE 'xml:%'")
    }
    has_any_bsl = conn.execute("SELECT 1 FROM files WHERE kind = 'bsl' LIMIT 1").fetchone() is not None
    cm_symbols: set[tuple[str, str]] = set()
    if has_any_bsl:
        for row in conn.execute(
            """
            SELECT f.module_name, s.name
            FROM symbols s
            JOIN files f ON f.id = s.file_id
            WHERE f.module_kind = 'CommonModule'
            """
        ):
            cm_symbols.add(((row["module_name"] or "").lower(), row["name"].lower()))

    seen_missing_handlers: set[tuple[str, str]] = set()
    for sub in conn.execute(
        """
        SELECT name, event_name, source_kind, source_type, via_defined_type,
               handler_module, handler_method, xml_path, line_no
        FROM subscriptions
        """
    ):
        sub_name = sub["name"]
        event_name = sub["event_name"]
        source_kind = sub["source_kind"]
        source_type = sub["source_type"]
        via_dt = sub["via_defined_type"]
        h_mod = sub["handler_module"]
        h_meth = sub["handler_method"]
        xml_path = sub["xml_path"]
        line_no = int(sub["line_no"])
        xml_file_id = file_path_to_id.get(xml_path)

        src_ref = f"{source_type}#{event_name}"
        dst_ref = f"CommonModule.{h_mod}.{h_meth}" if (h_mod and h_meth) else f"CommonModule.{h_mod}"
        note = f"Subscription {sub_name} ({source_kind}" + (f" via {via_dt}" if via_dt else "") + ")"

        add_edge(None, src_ref, dst_ref, "subscription", 1.0, f"subscription:{source_kind}", xml_file_id, line_no, note)

        if has_any_bsl:
            handler_exists = (h_mod.lower(), h_meth.lower()) in cm_symbols
            if not handler_exists and (sub_name, dst_ref) not in seen_missing_handlers:
                seen_missing_handlers.add((sub_name, dst_ref))
                add_gap(f"EventSubscription.{sub_name}", event_name, "missing_handler", xml_file_id, line_no, dst_ref)

    if edges_batch:
        conn.executemany(
            """
            INSERT INTO edges(
                src_symbol_id, src_ref, dst_ref, kind, confidence,
                rule_id, file_id, line_no, evidence_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            edges_batch,
        )

    if gaps_batch:
        conn.executemany(
            """
            INSERT INTO gaps(
                owner_ref, symbol_name, reason, file_id, line_no, raw_expr
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            gaps_batch,
        )

    conn.commit()


def run_dispatch_pass_incremental(
    conn: sqlite3.Connection,
    rules: RulesConfig,
    changed_file_ids: set[int],
    affected_owner_refs: set[str],
) -> None:
    """Incrementally recompute dispatch edges, gaps, and contracts ONLY for affected file_ids."""
    if not changed_file_ids and not affected_owner_refs:
        return

    known_common_modules = _load_known_common_modules(conn)
    reg_type_map = _build_register_type_map(conn)
    mechanism_map: dict[str, str] = {
        r["mechanism_key"]: r["module_ref"]
        for r in conn.execute("SELECT mechanism_key, module_ref FROM mechanism_map")
    }

    edges_batch: list[tuple[Any, ...]] = []
    gaps_batch: list[tuple[Any, ...]] = []

    def add_edge(
        src_symbol_id: int | None,
        src_ref: str | None,
        dst_ref: str,
        kind: str,
        confidence: float,
        rule_id: str | None,
        file_id: int | None,
        line_no: int,
        evidence_note: str | None = None,
    ) -> None:
        edges_batch.append(
            (src_symbol_id, src_ref, dst_ref, kind, confidence, rule_id, file_id, line_no, evidence_note)
        )

    def add_gap(
        owner_ref: str,
        symbol_name: str,
        reason: str,
        file_id: int | None,
        line_no: int,
        raw_expr: str,
    ) -> None:
        gaps_batch.append((owner_ref, symbol_name, reason, file_id, line_no, raw_expr[:250]))

    # Identify affected documents (if any Document.<Doc>.ObjectModule / ManagerModule changed/deleted)
    affected_docs: set[str] = set()
    affected_common_mods: set[str] = set()
    for oref in affected_owner_refs:
        parts = oref.split(".")
        if len(parts) >= 3 and parts[0] == "Document" and parts[2] in ("ObjectModule", "ManagerModule"):
            affected_docs.add(parts[1])
        elif len(parts) >= 2 and parts[0] == "CommonModule":
            affected_common_mods.add(parts[1])

    # Delete stale derived rows for changed_file_ids
    if changed_file_ids:
        ph, params = _in_clause(changed_file_ids)
        conn.execute(f"DELETE FROM doc_mechanisms WHERE file_id IN ({ph})", params)
        conn.execute(f"DELETE FROM mechanism_registers WHERE file_id IN ({ph})", params)
        conn.execute(
            f"DELETE FROM edges WHERE file_id IN ({ph}) AND kind NOT IN ('subscription', 'query_to_register', 'post_write_hook', 'type_reference', 'contains_form', 'contains_command', 'subsystem_contains', 'handler_reference')",
            params,
        )
        conn.execute(f"DELETE FROM gaps WHERE file_id IN ({ph}) AND reason != 'missing_query_key'", params)

        docs_from_calls = _process_calls_scope(
            conn, rules, known_common_modules, mechanism_map, reg_type_map, changed_file_ids, add_edge, add_gap
        )
        affected_docs.update(docs_from_calls)

    # Re-bind contracts ONLY for affected documents
    if affected_docs:
        doc_owners: list[str] = []
        for d in sorted(affected_docs):
            doc_owners.append(f"Document.{d}.ObjectModule")
            doc_owners.append(f"Document.{d}.ManagerModule")
        oph = ",".join("?" for _ in doc_owners)
        doc_file_ids = {
            int(r["id"])
            for r in conn.execute(f"SELECT id FROM files WHERE owner_ref IN ({oph})", tuple(doc_owners))
        }
        if doc_file_ids:
            df_ph, df_params = _in_clause(doc_file_ids)
            conn.execute(
                f"DELETE FROM edges WHERE file_id IN ({df_ph}) AND kind IN ('contract_bind', 'callback')",
                df_params,
            )
        # Keep only docs that actually have doc_mechanisms or call ПроведениеДокументов
        active_docs: set[str] = set()
        for d in affected_docs:
            has_dm = conn.execute("SELECT 1 FROM doc_mechanisms WHERE doc_name = ? LIMIT 1", (d,)).fetchone()
            if has_dm:
                active_docs.add(d)
                continue
            has_post_call = conn.execute(
                """
                SELECT 1 FROM calls c
                JOIN files f ON f.id = c.file_id
                WHERE f.owner_ref IN (?, ?)
                  AND c.call_kind = 'direct_call'
                  AND lower(c.callee_module) = 'проведениедокументов'
                LIMIT 1
                """,
                (f"Document.{d}.ObjectModule", f"Document.{d}.ManagerModule"),
            ).fetchone()
            if has_post_call:
                active_docs.add(d)

        _bind_contracts_for_docs(conn, rules, active_docs, mechanism_map, add_edge, add_gap)

    # Re-check missing_handler gaps ONLY for subscriptions pointing at affected CommonModules
    if affected_common_mods:
        cm_list = sorted(affected_common_mods)
        cm_ph = ",".join("?" for _ in cm_list)
        sub_rows = conn.execute(
            f"""
            SELECT DISTINCT name, event_name, handler_module, handler_method, xml_path, line_no
            FROM subscriptions
            WHERE handler_module IN ({cm_ph})
            """,
            tuple(cm_list),
        ).fetchall()
        if sub_rows:
            sub_owner_refs = [f"EventSubscription.{r['name']}" for r in sub_rows]
            sph = ",".join("?" for _ in sub_owner_refs)
            conn.execute(
                f"DELETE FROM gaps WHERE reason = 'missing_handler' AND owner_ref IN ({sph})",
                tuple(sub_owner_refs),
            )
            cm_syms = {
                ((r["module_name"] or "").lower(), r["name"].lower())
                for r in conn.execute(
                    f"""
                    SELECT f.module_name, s.name
                    FROM symbols s
                    JOIN files f ON f.id = s.file_id
                    WHERE f.module_kind = 'CommonModule' AND f.module_name IN ({cm_ph})
                    """,
                    tuple(cm_list),
                )
            }
            for r in sub_rows:
                h_mod = r["handler_module"]
                h_meth = r["handler_method"]
                if (h_mod.lower(), h_meth.lower()) not in cm_syms:
                    xml_fid_row = conn.execute("SELECT id FROM files WHERE path = ?", (r["xml_path"],)).fetchone()
                    xml_fid = int(xml_fid_row["id"]) if xml_fid_row else None
                    dst_ref = f"CommonModule.{h_mod}.{h_meth}" if (h_mod and h_meth) else f"CommonModule.{h_mod}"
                    add_gap(
                        f"EventSubscription.{r['name']}",
                        r["event_name"],
                        "missing_handler",
                        xml_fid,
                        int(r["line_no"]),
                        dst_ref,
                    )

    if edges_batch:
        conn.executemany(
            """
            INSERT INTO edges(
                src_symbol_id, src_ref, dst_ref, kind, confidence,
                rule_id, file_id, line_no, evidence_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            edges_batch,
        )

    if gaps_batch:
        conn.executemany(
            """
            INSERT INTO gaps(
                owner_ref, symbol_name, reason, file_id, line_no, raw_expr
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            gaps_batch,
        )

    conn.commit()
