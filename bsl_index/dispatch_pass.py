"""Pass 3: Declarative Dispatch Pass (factory rules, mechanism maps, contracts, subscriptions, gaps)."""

from __future__ import annotations

import fnmatch
import sqlite3
from typing import Any

from bsl_index.models import FactoryRule, RulesConfig
from bsl_index.utils import resolve_ru_module_target


def _matches_mechanism_source(
    owner_ref: str,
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


def run_dispatch_pass(conn: sqlite3.Connection, rules: RulesConfig) -> None:
    """Rebuild mechanism_map, doc_mechanisms, mechanism_registers, edges, and gaps."""
    conn.execute("DELETE FROM mechanism_map")
    conn.execute("DELETE FROM doc_mechanisms")
    conn.execute("DELETE FROM mechanism_registers")
    conn.execute("DELETE FROM edges")
    conn.execute("DELETE FROM gaps")

    # Build fast lookup maps
    known_common_modules: dict[str, str] = {}
    for row in conn.execute("SELECT name FROM metadata_objects WHERE obj_type = 'CommonModule'"):
        known_common_modules[row["name"].lower()] = row["name"]
    for row in conn.execute("SELECT DISTINCT module_name FROM symbols WHERE module_kind = 'CommonModule'"):
        known_common_modules.setdefault(row["module_name"].lower(), row["module_name"])

    # symbol lookup: (owner_ref.lower(), name.lower()) -> (sym_id, owner_ref, name, file_id, line_start)
    sym_lookup: dict[tuple[str, str], tuple[int, str, str, int, int]] = {}
    sym_by_id: dict[int, tuple[str, str, str, int, int]] = {}
    for row in conn.execute("SELECT id, owner_ref, module_name, name, file_id, line_start FROM symbols"):
        sid = int(row["id"])
        key = (row["owner_ref"].lower(), row["name"].lower())
        sym_lookup[key] = (sid, row["owner_ref"], row["name"], int(row["file_id"]), int(row["line_start"]))
        sym_by_id[sid] = (row["owner_ref"], row["module_name"], row["name"], int(row["file_id"]), int(row["line_start"]))

    file_path_to_id: dict[str, int] = {
        row["path"]: int(row["id"]) for row in conn.execute("SELECT id, path FROM files")
    }
    reg_type_map = _build_register_type_map(conn)

    # Contract virtual nodes lookup
    contract_virtuals = {c.virtual_node.lower(): c for c in rules.contracts}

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

    # ------------------------------------------------------------------
    # 1. Extract mechanism_map from mech_map_entry calls
    # ------------------------------------------------------------------
    mechanism_map: dict[str, str] = {}  # mechanism_key -> canonical module_ref
    mech_map_rows: list[tuple[Any, ...]] = []

    for row in conn.execute(
        """
        SELECT c.file_id, c.src_symbol_id, c.owner_ref, c.callee_module, c.target_arg, c.line_no
        FROM calls c
        WHERE c.call_kind = 'mech_map_entry'
        """
    ):
        sid = row["src_symbol_id"]
        if sid is not None and sid in sym_by_id:
            owner_ref, mod_name, sym_name, _, _ = sym_by_id[sid]
        else:
            owner_ref = row["owner_ref"]
            mod_name = owner_ref.split(".")[-1]
            sym_name = ""

        if not _matches_mechanism_source(owner_ref, mod_name, sym_name, rules):
            continue

        mech_key = row["callee_module"] or ""
        raw_target = row["target_arg"] or ""
        if not mech_key or not raw_target:
            continue

        canon_mod, _ = resolve_ru_module_target(raw_target)
        mechanism_map[mech_key] = canon_mod
        mech_map_rows.append((mech_key, canon_mod, raw_target, owner_ref, row["file_id"], row["line_no"]))

    if mech_map_rows:
        conn.executemany(
            """
            INSERT OR REPLACE INTO mechanism_map(
                mechanism_key, module_ref, raw_target, source_module, file_id, line_no
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            mech_map_rows,
        )

    # ------------------------------------------------------------------
    # 2. Extract doc_mechanisms (Document.<Doc>.ManagerModule.ЗарегистрироватьУчетныеМеханизмы)
    # ------------------------------------------------------------------
    doc_mechs: dict[str, list[tuple[str, int, int]]] = {}  # doc_name -> [(mech_key, file_id, line_no)]
    doc_mech_rows: list[tuple[Any, ...]] = []
    for row in conn.execute(
        """
        SELECT file_id, owner_ref, target_arg, line_no
        FROM calls
        WHERE call_kind = 'mech_register'
        """
    ):
        owner_ref: str = row["owner_ref"]
        parts = owner_ref.split(".")
        if len(parts) >= 2 and parts[0] == "Document":
            doc_name = parts[1]
            mech_key = row["target_arg"]
            if mech_key:
                doc_mechs.setdefault(doc_name, []).append((mech_key, int(row["file_id"]), int(row["line_no"])))
                doc_mech_rows.append((doc_name, mech_key, int(row["file_id"]), int(row["line_no"])))

    if doc_mech_rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO doc_mechanisms(doc_name, mechanism_key, file_id, line_no)
            VALUES (?, ?, ?, ?)
            """,
            doc_mech_rows,
        )

    # ------------------------------------------------------------------
    # 3. Extract mechanism_registers (subordinate/independent/control & reflect_call)
    # ------------------------------------------------------------------
    mech_reg_rows: list[tuple[Any, ...]] = []
    for row in conn.execute(
        """
        SELECT file_id, owner_ref, call_kind, callee_module, callee_method, target_arg, is_literal, line_no
        FROM calls
        WHERE call_kind IN ('subordinate_reg', 'reflect_call')
        """
    ):
        if row["call_kind"] == "subordinate_reg":
            reg_type = row["callee_module"] or "AccumulationRegister"
            role = row["callee_method"] or "subordinate"
            reg_name = row["target_arg"]
            if reg_name:
                mech_reg_rows.append((row["owner_ref"], reg_type, reg_name, role, row["file_id"], row["line_no"]))
        elif row["call_kind"] == "reflect_call" and row["is_literal"] and row["target_arg"]:
            reg_name = row["target_arg"]
            reg_type = reg_type_map.get(reg_name.lower(), "AccumulationRegister")
            mech_reg_rows.append((row["owner_ref"], reg_type, reg_name, "reflect", row["file_id"], row["line_no"]))

    if mech_reg_rows:
        conn.executemany(
            """
            INSERT OR IGNORE INTO mechanism_registers(
                module_ref, reg_type, reg_name, role, file_id, line_no
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            mech_reg_rows,
        )

    # ------------------------------------------------------------------
    # 4. Process calls -> direct_call, factory_dispatch, dynamic_eval, gaps
    # ------------------------------------------------------------------
    docs_calling_posting: set[str] = set(doc_mechs.keys())

    for row in conn.execute(
        """
        SELECT file_id, src_symbol_id, owner_ref, call_kind,
               callee_module, callee_method, target_arg, is_literal, raw_expr, line_no
        FROM calls
        WHERE call_kind IN ('direct_call', 'local_call', 'factory_call', 'factory_var_call', 'dynamic_index', 'dynamic_eval')
        """
    ):
        file_id = int(row["file_id"])
        sid = row["src_symbol_id"]
        owner_ref: str = row["owner_ref"]
        call_kind: str = row["call_kind"]
        callee_mod: str | None = row["callee_module"]
        callee_meth: str | None = row["callee_method"]
        target_arg: str | None = row["target_arg"]
        is_literal = bool(row["is_literal"])
        raw_expr: str = row["raw_expr"] or ""
        line_no = int(row["line_no"])

        sym_name = sym_by_id[sid][2] if (sid is not None and sid in sym_by_id) else "<module>"
        src_ref = f"{owner_ref}.{sym_name}" if sym_name != "<module>" else owner_ref

        if call_kind == "local_call":
            if callee_mod and callee_meth:
                add_edge(sid, src_ref, f"{callee_mod}.{callee_meth}", "direct_call", 1.0, None, file_id, line_no)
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
                # Collection not governed by factory_rules -> still flag unresolved dynamic collection index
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
                        f"Literal index {callee_mod}[\"{target_arg}\"]",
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
            # Track documents calling ПроведениеДокументов.*
            if owner_ref.startswith("Document.") and callee_mod.lower() == "проведениедокументов":
                parts = owner_ref.split(".")
                if len(parts) >= 2:
                    docs_calling_posting.add(parts[1])

            # Check virtual contract calls (e.g. МодульМеханизма.ОтразитьДвижения)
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

            # Resolve known CommonModule or 2-part Russian metadata collection (e.g. РегистрыСведений.X.Y)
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

    # ------------------------------------------------------------------
    # 5. Expand Declarative Contracts per Document
    # ------------------------------------------------------------------
    for doc_name in sorted(docs_calling_posting):
        obj_owner = f"Document.{doc_name}.ObjectModule"
        mgr_owner = f"Document.{doc_name}.ManagerModule"
        posting_sym = sym_lookup.get((obj_owner.lower(), "обработкапроведения"))
        posting_sid = posting_sym[0] if posting_sym else None
        posting_src_ref = f"{obj_owner}.ОбработкаПроведения"
        posting_file_id = posting_sym[3] if posting_sym else None
        posting_line = posting_sym[4] if posting_sym else 0

        for crule in rules.contracts:
            if crule.bind_to == "document_manager":
                target_sym = sym_lookup.get((mgr_owner.lower(), crule.target_method.lower()))
                if target_sym:
                    add_edge(
                        posting_sid,
                        posting_src_ref,
                        f"{mgr_owner}.{target_sym[2]}",
                        crule.kind,
                        crule.confidence,
                        crule.id,
                        posting_file_id if posting_file_id is not None else target_sym[3],
                        posting_line if posting_line else target_sym[4],
                        f"Contract {crule.virtual_node} -> {mgr_owner}.{target_sym[2]}",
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
                        # Record gap only once per missing mechanism per document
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

    # ------------------------------------------------------------------
    # 6. Create Subscription Edges & check missing_handler gaps
    # ------------------------------------------------------------------
    has_any_bsl = conn.execute("SELECT 1 FROM files WHERE kind = 'bsl' LIMIT 1").fetchone() is not None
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

        add_edge(
            None,
            src_ref,
            dst_ref,
            "subscription",
            1.0,
            f"subscription:{source_kind}",
            xml_file_id,
            line_no,
            note,
        )

        # Verify handler exists when BSL files are indexed
        if has_any_bsl:
            handler_exists = (f"commonmodule.{h_mod}".lower(), h_meth.lower()) in sym_lookup
            if not handler_exists and (sub_name, dst_ref) not in seen_missing_handlers:
                seen_missing_handlers.add((sub_name, dst_ref))
                add_gap(
                    f"EventSubscription.{sub_name}",
                    event_name,
                    "missing_handler",
                    xml_file_id,
                    line_no,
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
