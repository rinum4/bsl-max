"""SQLite schema definition and connection helpers."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1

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
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_kind ON files(kind);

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

CREATE INDEX IF NOT EXISTS idx_metadata_objects_type_name ON metadata_objects(obj_type, name);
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
    raw_kind TEXT NOT NULL,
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
    source_kind TEXT NOT NULL,
    source_type TEXT NOT NULL,
    via_defined_type TEXT,
    handler_module TEXT NOT NULL,
    handler_method TEXT NOT NULL,
    xml_path TEXT NOT NULL,
    line_no INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_subscriptions_source ON subscriptions(source_type, source_kind);
CREATE INDEX IF NOT EXISTS idx_subscriptions_event ON subscriptions(event_name);
CREATE INDEX IF NOT EXISTS idx_subscriptions_xml ON subscriptions(xml_path);

CREATE TABLE IF NOT EXISTS register_records (
    doc_name TEXT NOT NULL,
    reg_type TEXT NOT NULL,
    reg_name TEXT NOT NULL,
    PRIMARY KEY (doc_name, reg_type, reg_name)
);

CREATE INDEX IF NOT EXISTS idx_register_records_doc ON register_records(doc_name);
CREATE INDEX IF NOT EXISTS idx_register_records_reg ON register_records(reg_name);

CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    owner_ref TEXT NOT NULL,
    module_name TEXT NOT NULL,
    module_kind TEXT NOT NULL,
    name TEXT NOT NULL,
    sym_kind TEXT NOT NULL,
    is_export INTEGER NOT NULL DEFAULT 0,
    directive TEXT,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    params TEXT
);

CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id);
CREATE INDEX IF NOT EXISTS idx_symbols_owner_name ON symbols(owner_ref, name);
CREATE INDEX IF NOT EXISTS idx_symbols_module_name ON symbols(module_name, name);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);

CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    src_symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    owner_ref TEXT NOT NULL,
    call_kind TEXT NOT NULL,
    callee_module TEXT,
    callee_method TEXT,
    target_arg TEXT,
    is_literal INTEGER NOT NULL DEFAULT 0,
    raw_expr TEXT NOT NULL DEFAULT '',
    line_no INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_calls_file ON calls(file_id);
CREATE INDEX IF NOT EXISTS idx_calls_src ON calls(src_symbol_id);
CREATE INDEX IF NOT EXISTS idx_calls_kind ON calls(call_kind);
CREATE INDEX IF NOT EXISTS idx_calls_owner ON calls(owner_ref);
CREATE INDEX IF NOT EXISTS idx_calls_callee ON calls(callee_module, callee_method);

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

CREATE INDEX IF NOT EXISTS idx_doc_mechanisms_doc ON doc_mechanisms(doc_name);

CREATE TABLE IF NOT EXISTS mechanism_registers (
    module_ref TEXT NOT NULL,
    reg_type TEXT NOT NULL,
    reg_name TEXT NOT NULL,
    role TEXT NOT NULL,
    file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (module_ref, reg_type, reg_name, role)
);

CREATE INDEX IF NOT EXISTS idx_mech_regs_mod ON mechanism_registers(module_ref);
CREATE INDEX IF NOT EXISTS idx_mech_regs_reg ON mechanism_registers(reg_name);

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
CREATE INDEX IF NOT EXISTS idx_qtf_role ON query_table_flows(flow_role);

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

CREATE INDEX IF NOT EXISTS idx_edges_src_sym ON edges(src_symbol_id);
CREATE INDEX IF NOT EXISTS idx_edges_src_ref ON edges(src_ref);
CREATE INDEX IF NOT EXISTS idx_edges_dst_ref ON edges(dst_ref);
CREATE INDEX IF NOT EXISTS idx_edges_kind ON edges(kind);
CREATE INDEX IF NOT EXISTS idx_edges_conf ON edges(confidence);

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


def init_schema(conn: sqlite3.Connection) -> None:
    """Ensure all tables and indexes exist."""
    conn.executescript(SCHEMA_DDL)
    conn.execute(
        "INSERT OR REPLACE INTO meta_info(key, value) VALUES('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
