"""SQLite schema definition and connection helpers."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA_DDL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    mtime REAL NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    owner_ref TEXT,
    module_name TEXT,
    module_kind TEXT
);

CREATE INDEX IF NOT EXISTS idx_files_kind ON files(kind);
CREATE INDEX IF NOT EXISTS idx_files_owner_ref ON files(owner_ref) WHERE owner_ref IS NOT NULL;

CREATE TABLE IF NOT EXISTS metadata_objects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    obj_type TEXT NOT NULL,
    name TEXT NOT NULL,
    xml_path TEXT NOT NULL,
    posting TEXT,
    write_mode TEXT,
    has_manager_module INTEGER NOT NULL DEFAULT 0,
    has_object_module INTEGER NOT NULL DEFAULT 0,
    has_recordset_module INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT,
    UNIQUE(obj_type, name)
);

CREATE INDEX IF NOT EXISTS idx_metadata_objects_xml_path ON metadata_objects(xml_path);

CREATE TABLE IF NOT EXISTS defined_type_members (
    defined_type TEXT NOT NULL,
    member_type TEXT NOT NULL,
    member_name TEXT NOT NULL,
    xml_path TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (defined_type, member_type, member_name)
);

CREATE INDEX IF NOT EXISTS idx_dtm_member ON defined_type_members(member_type, member_name);
CREATE INDEX IF NOT EXISTS idx_dtm_xml_path ON defined_type_members(xml_path);

CREATE TABLE IF NOT EXISTS subscription_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    event_name TEXT NOT NULL,
    raw_source TEXT NOT NULL,
    raw_kind TEXT NOT NULL, -- 'direct' | 'defined_type' | 'base_object'
    handler_module TEXT NOT NULL,
    handler_method TEXT NOT NULL,
    xml_path TEXT NOT NULL,
    line_no INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sub_sources_xml ON subscription_sources(xml_path);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    event_name TEXT NOT NULL,
    source_kind TEXT NOT NULL, -- 'direct' | 'defined_type' | 'base_object'
    source_type TEXT NOT NULL,
    via_defined_type TEXT,
    handler_module TEXT NOT NULL,
    handler_method TEXT NOT NULL,
    xml_path TEXT NOT NULL,
    line_no INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_subscriptions_source ON subscriptions(source_type, source_kind);
CREATE INDEX IF NOT EXISTS idx_subscriptions_handler ON subscriptions(handler_module);

CREATE TABLE IF NOT EXISTS register_records (
    doc_name TEXT NOT NULL,
    reg_type TEXT NOT NULL,
    reg_name TEXT NOT NULL,
    PRIMARY KEY (doc_name, reg_type, reg_name)
);

CREATE INDEX IF NOT EXISTS idx_register_records_reg ON register_records(reg_name);

-- Normalized symbols: owner_ref / module_name / module_kind live on files(id)
CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    sym_kind TEXT NOT NULL,
    is_export INTEGER NOT NULL DEFAULT 0,
    directive TEXT,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    params TEXT
);

CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id);

-- Normalized calls: owner_ref lives on files(id); raw_expr is NULL for ordinary direct/local calls
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    src_symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    call_kind TEXT NOT NULL,
    callee_module TEXT,
    callee_method TEXT,
    target_arg TEXT,
    is_literal INTEGER NOT NULL DEFAULT 0,
    raw_expr TEXT,
    line_no INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_calls_file ON calls(file_id);
CREATE INDEX IF NOT EXISTS idx_calls_special_kind ON calls(call_kind)
    WHERE call_kind NOT IN ('direct_call', 'local_call');

CREATE TABLE IF NOT EXISTS mechanism_map (
    mechanism_key TEXT PRIMARY KEY,
    module_ref TEXT NOT NULL,
    raw_target TEXT NOT NULL,
    source_module TEXT NOT NULL,
    file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS doc_mechanisms (
    doc_name TEXT NOT NULL,
    mechanism_key TEXT NOT NULL,
    file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (doc_name, mechanism_key)
);

CREATE INDEX IF NOT EXISTS idx_doc_mechanisms_file ON doc_mechanisms(file_id);

CREATE TABLE IF NOT EXISTS mechanism_registers (
    module_ref TEXT NOT NULL,
    reg_type TEXT NOT NULL,
    reg_name TEXT NOT NULL,
    role TEXT NOT NULL,
    file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (module_ref, reg_type, reg_name, role)
);

CREATE INDEX IF NOT EXISTS idx_mech_regs_file ON mechanism_registers(file_id);

CREATE TABLE IF NOT EXISTS query_table_flows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_ref TEXT NOT NULL,
    symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    table_key TEXT NOT NULL,
    reg_name TEXT NOT NULL,
    flow_role TEXT NOT NULL,
    file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL DEFAULT 0,
    evidence_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_qtf_owner ON query_table_flows(owner_ref);
CREATE INDEX IF NOT EXISTS idx_qtf_reg ON query_table_flows(reg_name);
CREATE INDEX IF NOT EXISTS idx_qtf_file ON query_table_flows(file_id);

-- Normalized edges: src_ref is NULL whenever src_symbol_id IS NOT NULL (derived via symbols -> files)
CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    src_ref TEXT,
    dst_ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    confidence REAL NOT NULL,
    rule_id TEXT,
    file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL DEFAULT 0,
    evidence_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_edges_src_sym ON edges(src_symbol_id) WHERE src_symbol_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_edges_file ON edges(file_id) WHERE file_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_edges_src_ref ON edges(src_ref) WHERE src_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_edges_dst_ref ON edges(dst_ref);
CREATE INDEX IF NOT EXISTS idx_edges_special_kind ON edges(kind) WHERE kind != 'direct_call';
CREATE INDEX IF NOT EXISTS idx_edges_low_conf ON edges(confidence) WHERE confidence < 1.0;

CREATE TABLE IF NOT EXISTS gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_ref TEXT NOT NULL,
    symbol_name TEXT NOT NULL,
    reason TEXT NOT NULL,
    file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL DEFAULT 0,
    raw_expr TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gaps_owner ON gaps(owner_ref);
CREATE INDEX IF NOT EXISTS idx_gaps_reason ON gaps(reason);
CREATE INDEX IF NOT EXISTS idx_gaps_file ON gaps(file_id);
"""


def _unicode_lower(val: str | None) -> str | None:
    return val.lower() if isinstance(val, str) else val


def connect_db(db_path: str | Path, readonly: bool = False) -> sqlite3.Connection:
    """Open a SQLite connection configured for fast indexing or safe querying."""
    db_p = Path(db_path)
    if readonly:
        uri = f"file:{db_p.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
    else:
        db_p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_p))
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -64000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.create_function("lower", 1, _unicode_lower, deterministic=True)
    conn.row_factory = sqlite3.Row
    return conn


def init_schema(conn: sqlite3.Connection) -> bool:
    """Ensure all tables and indexes exist at SCHEMA_VERSION.

    Returns True if an incompatible old schema was reset and requires a full re-index.
    """
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta_info'"
    ).fetchone()
    reset_needed = False
    if has_meta:
        row = conn.execute("SELECT value FROM meta_info WHERE key = 'schema_version'").fetchone()
        if row is not None and int(row["value"]) != SCHEMA_VERSION:
            reset_needed = True
            conn.execute("PRAGMA foreign_keys = OFF;")
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            for tbl in tables:
                conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            conn.commit()
            conn.execute("PRAGMA foreign_keys = ON;")

    conn.executescript(SCHEMA_DDL)
    conn.execute(
        "INSERT OR REPLACE INTO meta_info(key, value) VALUES('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    return reset_needed
