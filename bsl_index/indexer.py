"""Top-level incremental indexer orchestrating Passes 1-4."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Optional

from bsl_index.bsl_pass import run_bsl_pass
from bsl_index.dispatch_pass import run_dispatch_pass, run_dispatch_pass_incremental
from bsl_index.identity import persist_identity_metadata
from bsl_index.metadata_pass import run_metadata_pass
from bsl_index.models import IndexStats, RulesConfig
from bsl_index.query_register_pass import run_query_register_pass
from bsl_index.rules import load_rules
from bsl_index.schema import connect_db, init_schema
from bsl_index.utils import utc_now_iso


def _rules_fingerprint(rules: RulesConfig) -> str:
    payload = json.dumps(rules.model_dump(), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def run_index(
    src_path: str | Path,
    db_path: str | Path,
    rules_path: Optional[str | Path] = None,
    workers: int = 1,
    vacuum: bool = False,
    source_revision: Optional[str] = None,
) -> IndexStats:
    """Run incremental 4-pass 1C configuration indexing into SQLite."""
    t0 = time.perf_counter()
    src_root = Path(src_path).resolve()
    if not src_root.is_dir():
        raise FileNotFoundError(f"Source directory not found: {src_root}")

    rules = load_rules(rules_path)
    rules_hash = _rules_fingerprint(rules)

    conn = connect_db(db_path, readonly=False)
    try:
        schema_reset = init_schema(conn)
        stats = IndexStats()

        prev_rules_row = conn.execute("SELECT value FROM meta_info WHERE key = 'rules_hash'").fetchone()
        rules_changed = prev_rules_row is None or prev_rules_row["value"] != rules_hash

        # Pass 1: Metadata XML (streaming)
        xml_changed = run_metadata_pass(conn, src_root, stats)

        # Pass 2: BSL Skeleton & Call Pass (incremental + parallel)
        bsl_res = run_bsl_pass(conn, src_root, rules, stats, workers=workers)

        # Passes 3 & 4: Full recompute ONLY when XML, rules, schema, or mechanism-map modules changed;
        # otherwise fast per-file incremental recomputation!
        needs_full = schema_reset or xml_changed or rules_changed or bsl_res.needs_full_dispatch
        any_derived_change = False

        if needs_full:
            run_dispatch_pass(conn, rules)
            run_query_register_pass(conn, rules, target_file_ids=None)
            any_derived_change = True
        elif bsl_res.changed_file_ids or bsl_res.deleted_file_ids:
            run_dispatch_pass_incremental(
                conn,
                rules,
                changed_file_ids=bsl_res.changed_file_ids,
                affected_owner_refs=bsl_res.affected_owner_refs,
            )
            if bsl_res.changed_file_ids:
                run_query_register_pass(conn, rules, target_file_ids=bsl_res.changed_file_ids)
            any_derived_change = True

        if any_derived_change:
            conn.execute(
                "INSERT OR REPLACE INTO meta_info(key, value) VALUES('rules_hash', ?)",
                (rules_hash,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta_info(key, value) VALUES('src_root', ?)",
                (str(src_root),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta_info(key, value) VALUES('last_indexed_at', ?)",
                (utc_now_iso(),),
            )
            persist_identity_metadata(conn, src_root, rules_hash=rules_hash, source_revision=source_revision)
            conn.commit()

        if vacuum:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("VACUUM;")

        stats.symbols_total = int(conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
        stats.calls_total = int(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0])
        stats.edges_total = int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
        stats.gaps_total = int(conn.execute("SELECT COUNT(*) FROM gaps").fetchone()[0])
        stats.elapsed_sec = round(time.perf_counter() - t0, 3)
        return stats
    finally:
        conn.close()
