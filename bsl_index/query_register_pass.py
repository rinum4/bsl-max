"""Pass 4: Query-to-Register Data Flow Pass & RecordSetModule post_write_hook edges.

Supports both full recomputation and fast per-file incremental updates.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

from bsl_index.models import RulesConfig


def _build_register_lookup(conn: sqlite3.Connection) -> tuple[dict[str, tuple[str, str]], set[str]]:
    """Return ({reg_name_lower: (reg_type, canonical_reg_name)}, {canonical_reg_names_lower})."""
    reg_lookup: dict[str, tuple[str, str]] = {}
    for row in conn.execute(
        """
        SELECT obj_type, name FROM metadata_objects
        WHERE obj_type IN ('AccumulationRegister', 'InformationRegister', 'AccountingRegister', 'CalculationRegister')
        """
    ):
        reg_lookup[row["name"].lower()] = (row["obj_type"], row["name"])
    for row in conn.execute("SELECT DISTINCT reg_type, reg_name FROM register_records"):
        reg_lookup.setdefault(row["reg_name"].lower(), (row["reg_type"], row["reg_name"]))
    for row in conn.execute(
        """
        SELECT DISTINCT owner_ref, module_name FROM files
        WHERE kind = 'bsl'
          AND module_kind IN ('RecordSetModule', 'ManagerModule')
          AND (owner_ref LIKE 'AccumulationRegister.%' OR owner_ref LIKE 'InformationRegister.%'
               OR owner_ref LIKE 'AccountingRegister.%' OR owner_ref LIKE 'CalculationRegister.%')
        """
    ):
        reg_type = (row["owner_ref"] or "").split(".", 1)[0]
        if row["module_name"]:
            reg_lookup.setdefault(row["module_name"].lower(), (reg_type, row["module_name"]))
    return reg_lookup, set(reg_lookup.keys())


def _in_clause(ids: set[int]) -> tuple[str, tuple[int, ...]]:
    ordered = tuple(sorted(ids))
    return (",".join("?" for _ in ordered), ordered)


def run_query_register_pass(
    conn: sqlite3.Connection,
    rules: RulesConfig,
    target_file_ids: Optional[set[int]] = None,
) -> None:
    """Link query keys Таблица<Reg> -> Движения[<Reg>].Загрузить / Записывать -> RecordSetModule hooks.

    When target_file_ids is provided, only deletes & recomputes rows for those file_ids.
    """
    is_incremental = target_file_ids is not None

    if is_incremental:
        if not target_file_ids:
            return
        ph, params = _in_clause(target_file_ids)
        conn.execute(f"DELETE FROM query_table_flows WHERE file_id IN ({ph})", params)
        conn.execute(
            f"DELETE FROM edges WHERE file_id IN ({ph}) AND kind IN ('query_to_register', 'post_write_hook')",
            params,
        )
        conn.execute(f"DELETE FROM gaps WHERE file_id IN ({ph}) AND reason = 'missing_query_key'", params)
        where_file = f"AND c.file_id IN ({ph})"
        where_sym_file = f"AND s.file_id IN ({ph})"
    else:
        conn.execute("DELETE FROM query_table_flows")
        conn.execute("DELETE FROM edges WHERE kind IN ('query_to_register', 'post_write_hook')")
        conn.execute("DELETE FROM gaps WHERE reason = 'missing_query_key'")
        params = ()
        where_file = ""
        where_sym_file = ""

    table_prefix = rules.query_to_register.table_prefix
    table_prefix_low = table_prefix.lower()
    hooks_lower = {h.lower() for h in rules.query_to_register.post_write_hooks}

    reg_lookup, known_regs_low = _build_register_lookup(conn)

    flow_rows: list[tuple[Any, ...]] = []
    edges_batch: list[tuple[Any, ...]] = []
    gaps_batch: list[tuple[Any, ...]] = []

    produced_regs_global: set[str] = set()
    if is_incremental:
        # Seed with existing producers from unchanged files
        for r in conn.execute("SELECT DISTINCT reg_name FROM query_table_flows WHERE flow_role = 'produce_query'"):
            produced_regs_global.add(r["reg_name"].lower())

    loaded_regs_by_doc: list[tuple[str, str, str, int, int, str]] = []

    def resolve_reg(raw_reg: str) -> tuple[str, str]:
        hit = reg_lookup.get(raw_reg.lower())
        if hit:
            return hit
        return ("AccumulationRegister", raw_reg)

    # 1. Collect query_key producers, movement mutators, read-only checks, reflect_call, movement_table_read
    for row in conn.execute(
        f"""
        SELECT c.file_id, c.src_symbol_id, f.owner_ref, s.name AS sym_name,
               c.call_kind, c.callee_module, c.callee_method, c.target_arg,
               c.is_literal, c.raw_expr, c.line_no
        FROM calls c
        JOIN files f ON f.id = c.file_id
        LEFT JOIN symbols s ON s.id = c.src_symbol_id
        WHERE c.call_kind IN ('query_key', 'movement_access', 'movement_read_check', 'reflect_call', 'movement_table_read')
        {where_file}
        """,
        params,
    ):
        file_id = int(row["file_id"])
        sid = row["src_symbol_id"]
        owner_ref: str = row["owner_ref"] or ""
        sym_name: str = row["sym_name"] or "<module>"
        call_kind: str = row["call_kind"]
        callee_mod = row["callee_module"] or ""
        callee_meth = row["callee_method"] or ""
        target_arg = (row["target_arg"] or "").strip()
        is_literal = bool(row["is_literal"])
        raw_expr = (row["raw_expr"] or "")[:250]
        line_no = int(row["line_no"])
        src_ref = owner_ref if sid is None else None

        if call_kind == "query_key":
            if not is_literal or not target_arg:
                gaps_batch.append((owner_ref, sym_name, "missing_query_key", file_id, line_no, raw_expr))
                continue

            if target_arg.lower().startswith(table_prefix_low):
                reg_raw = target_arg[len(table_prefix) :]
                is_prefixed = True
            else:
                reg_raw = target_arg
                is_prefixed = False

            if not reg_raw:
                continue
            if not is_prefixed and reg_raw.lower() not in known_regs_low:
                continue
            if reg_raw.lower().startswith(("изменений", "данных")):
                continue

            reg_type, reg_canon = resolve_reg(reg_raw)
            table_key = f"{table_prefix}{reg_canon}"
            note = f"Query key '{table_key}' produces movements for {reg_type}.{reg_canon}"
            flow_rows.append((owner_ref, sid, table_key, reg_canon, "produce_query", file_id, line_no, note))
            produced_regs_global.add(reg_canon.lower())

            edges_batch.append(
                (
                    sid,
                    src_ref,
                    f"{reg_type}.{reg_canon}",
                    "query_to_register",
                    0.75,
                    "query_key_produce",
                    file_id,
                    line_no,
                    note,
                )
            )

        elif call_kind == "movement_read_check":
            # Read-only property/state checks (Количество(), Проверить(), Записывать without '=', Записывать = Ложь):
            # record strictly as diagnostic 'read_only_check', NEVER emit a mutator query_to_register edge!
            if is_literal and target_arg:
                _reg_type, reg_canon = resolve_reg(target_arg)
                table_key = f"{table_prefix}{reg_canon}"
                note = f"read_only_check: Движения.{reg_canon}.{callee_meth}"
                flow_rows.append((owner_ref, sid, table_key, reg_canon, "read_only_check", file_id, line_no, note))
            continue

        elif call_kind == "movement_access":
            meth_low = callee_meth.lower()
            if not is_literal or not target_arg:
                if owner_ref.lower() == "commonmodule.проведениедокументов" and sym_name.lower() == "отразитьдвижения":
                    continue
                edges_batch.append(
                    (
                        sid,
                        src_ref,
                        "dynamic_family:RegisterMovement",
                        "query_to_register",
                        0.35,
                        "dynamic_movement_index",
                        file_id,
                        line_no,
                        f"Unresolved movement register key: {target_arg}",
                    )
                )
                gaps_batch.append((owner_ref, sym_name, "unresolved_receiver", file_id, line_no, raw_expr))
                continue

            # Defensive check on existing indexed rows: if Записывать had no '=' or '= Ложь', downgrade to read_only_check
            if meth_low == "записывать":
                low_raw = raw_expr.lower()
                marker = f".{target_arg.lower()}.записывать"
                pos = low_raw.find(marker)
                if pos != -1:
                    after_z = low_raw[pos + len(marker) :].lstrip()
                    if not after_z.startswith("=") or after_z[1:].strip().startswith(("ложь", "false")):
                        _rt, reg_canon = resolve_reg(target_arg)
                        table_key = f"{table_prefix}{reg_canon}"
                        note = f"read_only_check: Движения.{reg_canon}.{callee_meth}"
                        flow_rows.append((owner_ref, sid, table_key, reg_canon, "read_only_check", file_id, line_no, note))
                        continue

            reg_type, reg_canon = resolve_reg(target_arg)
            table_key = f"{table_prefix}{reg_canon}"
            if meth_low == "загрузить":
                flow_role = "load_movement"
                conf = 1.0 if f"движения.{reg_canon}".lower() in raw_expr.lower() else 0.75
                note = f"Движения[{reg_canon}].Загрузить <- {table_key}"
                loaded_regs_by_doc.append((owner_ref, sym_name, reg_canon, file_id, line_no, raw_expr))
            elif meth_low in ("записывать", "записать"):
                flow_role = "set_write"
                conf = 1.0 if f"движения.{reg_canon}".lower() in raw_expr.lower() else 0.75
                note = f"Движения[{reg_canon}].{callee_meth}"
            elif meth_low == "добавить":
                flow_role = "mutate_add"
                conf = 1.0 if f"движения.{reg_canon}".lower() in raw_expr.lower() else 0.75
                note = f"Движения[{reg_canon}].Добавить"
            elif meth_low == "очистить":
                flow_role = "mutate_clear"
                conf = 1.0 if f"движения.{reg_canon}".lower() in raw_expr.lower() else 0.75
                note = f"Движения[{reg_canon}].Очистить"
            else:
                flow_role = "movement_ref"
                conf = 0.75
                note = f"Движения[{reg_canon}]"

            flow_rows.append((owner_ref, sid, table_key, reg_canon, flow_role, file_id, line_no, note))
            if flow_role in ("load_movement", "set_write", "mutate_add", "mutate_clear"):
                edges_batch.append(
                    (
                        sid,
                        src_ref,
                        f"{reg_type}.{reg_canon}",
                        "query_to_register",
                        conf,
                        f"movement_{flow_role}",
                        file_id,
                        line_no,
                        note,
                    )
                )

        elif call_kind == "reflect_call":
            if is_literal and target_arg:
                reg_type, reg_canon = resolve_reg(target_arg)
                table_key = f"{table_prefix}{reg_canon}"
                note = f'{callee_mod}.{callee_meth}(..., "{reg_canon}") binds {table_key} -> Движения[{reg_canon}]'
                flow_rows.append((owner_ref, sid, table_key, reg_canon, "reflect_call", file_id, line_no, note))
                edges_batch.append(
                    (
                        sid,
                        src_ref,
                        f"{reg_type}.{reg_canon}",
                        "query_to_register",
                        0.75,
                        "reflect_helper",
                        file_id,
                        line_no,
                        note,
                    )
                )
            else:
                gaps_batch.append((owner_ref, sym_name, "unresolved_receiver", file_id, line_no, raw_expr))

        elif call_kind == "movement_table_read":
            if is_literal and target_arg.lower().startswith(table_prefix_low):
                reg_raw = target_arg[len(table_prefix) :]
                if not reg_raw:
                    continue
                reg_type, reg_canon = resolve_reg(reg_raw)
                table_key = f"{table_prefix}{reg_canon}"
                note = f'Reads ТаблицыДляДвижений["{table_key}"] for {reg_type}.{reg_canon}'
                flow_rows.append((owner_ref, sid, table_key, reg_canon, "load_movement", file_id, line_no, note))
                loaded_regs_by_doc.append((owner_ref, sym_name, reg_canon, file_id, line_no, raw_expr))
                edges_batch.append(
                    (
                        sid,
                        src_ref,
                        f"{reg_type}.{reg_canon}",
                        "query_to_register",
                        0.75,
                        "movement_table_read",
                        file_id,
                        line_no,
                        note,
                    )
                )

    seen_missing_q: set[tuple[str, str]] = set()
    for owner_ref, sym_name, reg_canon, file_id, line_no, raw_expr in loaded_regs_by_doc:
        if reg_canon.lower() not in produced_regs_global:
            if (owner_ref, reg_canon.lower()) not in seen_missing_q:
                seen_missing_q.add((owner_ref, reg_canon.lower()))
                gaps_batch.append(
                    (
                        owner_ref,
                        sym_name,
                        "missing_query_key",
                        file_id,
                        line_no,
                        f"Expected query key '{table_prefix}{reg_canon}' not found for: {raw_expr[:160]}",
                    )
                )

    # 2. Link registers -> RecordSetModule.ПередЗаписью / ПриЗаписи (post_write_hook)
    for row in conn.execute(
        f"""
        SELECT f.owner_ref, s.name, s.file_id, s.line_start
        FROM symbols s
        JOIN files f ON f.id = s.file_id
        WHERE f.module_kind = 'RecordSetModule'
        {where_sym_file}
        """,
        params,
    ):
        hook_name = row["name"]
        if hook_name.lower() not in hooks_lower:
            continue
        owner_ref = row["owner_ref"] or ""
        parts = owner_ref.split(".")
        if len(parts) < 3:
            continue
        reg_ref = f"{parts[0]}.{parts[1]}"
        dst_ref = f"{owner_ref}.{hook_name}"
        edges_batch.append(
            (
                None,
                reg_ref,
                dst_ref,
                "post_write_hook",
                1.0,
                "recordset_post_write_hook",
                int(row["file_id"]),
                int(row["line_start"]),
                f"Write to {reg_ref} triggers RecordSetModule.{hook_name}",
            )
        )

    if flow_rows:
        conn.executemany(
            """
            INSERT INTO query_table_flows(
                owner_ref, symbol_id, table_key, reg_name, flow_role, file_id, line_no, evidence_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            flow_rows,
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
