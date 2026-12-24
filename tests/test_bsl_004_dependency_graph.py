"""Comprehensive deterministic offline tests for BSL-004 (CE-BSL-081..112)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from bsl_index.dependency_graph import (
    DEFAULT_RELATION_LIMIT,
    SUPPORTED_RELATION_TYPES,
    get_dependencies,
    get_dependents,
    traverse_dependencies,
)
from bsl_index.mcp_server import create_mcp_server
from bsl_index.schema import SCHEMA_VERSION, connect_db, init_schema
from bsl_index.source_retrieval import get_source

LEGACY_13_TOOLS = {
    "bsl_trace_posting",
    "bsl_lifecycle",
    "bsl_gaps",
    "bsl_search_symbols",
    "bsl_index_stats",
    "bsl_get_index_manifest",
    "bsl_get_entity",
    "bsl_search_entities",
    "bsl_get_metadata",
    "bsl_list_modules",
    "bsl_list_symbols",
    "bsl_get_symbol",
    "bsl_get_source",
}

NEW_3_TOOLS = {
    "bsl_get_dependencies",
    "bsl_get_dependents",
    "bsl_traverse_dependencies",
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _create_graph_fixture(tmp_path: Path, legacy: bool = False) -> tuple[Path, Path]:
    """Create a compact deterministic SQLite graph fixture covering all CE-BSL-081..112."""
    src_root = tmp_path / "src"
    mod_dir = src_root / "CommonModules" / "ModA" / "Ext"
    mod_dir.mkdir(parents=True)
    mod_a_file = mod_dir / "Module.bsl"
    mod_a_content = (
        "Процедура FuncA() Экспорт\n"
        "    ModB.FuncB();\n"
        "    ModC.FuncC();\n"
        "    ModB.FuncB();\n"
        "КонецПроцедуры\n"
    )
    mod_a_file.write_text(mod_a_content, encoding="utf-8")
    mod_a_sha = _sha256_bytes(mod_a_file.read_bytes())

    db_path = tmp_path / "fixture.sqlite"
    conn = connect_db(db_path, readonly=False)
    init_schema(conn)

    if not legacy:
        conn.executemany(
            "INSERT OR REPLACE INTO meta_info(key, value) VALUES(?, ?)",
            [
                ("schema_version", str(SCHEMA_VERSION)),
                ("configuration_xml_status", "PARSED"),
                ("configuration_name", "TestConfig"),
                ("configuration_uuid", "11111111-2222-3333-4444-555555555555"),
                ("configuration_version", "1.0.0.1"),
                ("index_build_fingerprint", "abc123fingerprint"),
                ("indexed_source_content_digest", "def456digest"),
                ("source_revision", "rev-001"),
            ],
        )

    # Files (modules)
    files = [
        ("CommonModules/ModA/Ext/Module.bsl", mod_a_sha, "bsl", len(mod_a_content.encode("utf-8")), "2026-01-01T00:00:00Z", "CommonModule.ModA", "ModA", "CommonModule"),
        ("CommonModules/ModB/Ext/Module.bsl", "b" * 64, "bsl", 100, "2026-01-01T00:00:00Z", "CommonModule.ModB", "ModB", "CommonModule"),
        ("CommonModules/ModC/Ext/Module.bsl", "c" * 64, "bsl", 100, "2026-01-01T00:00:00Z", "CommonModule.ModC", "ModC", "CommonModule"),
        ("CommonModules/ModD/Ext/Module.bsl", "d" * 64, "bsl", 100, "2026-01-01T00:00:00Z", "CommonModule.ModD", "ModD", "CommonModule"),
        ("CommonModules/Isolated/Ext/Module.bsl", "e" * 64, "bsl", 50, "2026-01-01T00:00:00Z", "CommonModule.Isolated", "Isolated", "CommonModule"),
        ("CommonModules/HighDeg/Ext/Module.bsl", "f" * 64, "bsl", 500, "2026-01-01T00:00:00Z", "CommonModule.HighDeg", "HighDeg", "CommonModule"),
    ]
    conn.executemany(
        "INSERT INTO files(path, sha256, kind, size_bytes, updated_at, owner_ref, module_name, module_kind) VALUES(?,?,?,?,?,?,?,?)",
        files,
    )
    fid = {r["owner_ref"]: int(r["id"]) for r in conn.execute("SELECT id, owner_ref FROM files")}

    # Metadata objects (same name CommonModule.ModA as module node_kind!)
    metas = [
        ("CommonModule", "ModA", "CommonModules/ModA.xml"),
        ("CommonModule", "ModB", "CommonModules/ModB.xml"),
        ("CommonModule", "ModC", "CommonModules/ModC.xml"),
        ("CommonModule", "ModD", "CommonModules/ModD.xml"),
        ("CommonModule", "Isolated", "CommonModules/Isolated.xml"),
        ("Document", "Doc1", "Documents/Doc1.xml"),
        ("AccumulationRegister", "Reg1", "AccumulationRegisters/Reg1.xml"),
    ]
    conn.executemany(
        "INSERT INTO metadata_objects(obj_type, name, xml_path) VALUES(?,?,?)",
        metas,
    )

    # Symbols
    syms = [
        (fid["CommonModule.ModA"], "FuncA", "procedure", 1, None, 1, 5, ""),
        (fid["CommonModule.ModB"], "FuncB", "procedure", 1, None, 1, 5, ""),
        (fid["CommonModule.ModC"], "FuncC", "procedure", 1, None, 1, 5, ""),
        (fid["CommonModule.ModD"], "FuncD", "procedure", 1, None, 1, 5, ""),
        (fid["CommonModule.Isolated"], "Alone", "procedure", 1, None, 1, 3, ""),
        (fid["CommonModule.HighDeg"], "Hub", "procedure", 1, None, 1, 30, ""),
    ]
    conn.executemany(
        "INSERT INTO symbols(file_id, name, sym_kind, is_export, directive, line_start, line_end, params) VALUES(?,?,?,?,?,?,?,?)",
        syms,
    )
    sid = {r["name"]: int(r["id"]) for r in conn.execute("SELECT id, name FROM symbols")}

    # Edges:
    # Diamond: FuncA -> FuncB -> FuncD, FuncA -> FuncC -> FuncD
    # Cycle:   FuncB -> FuncC -> FuncB? Wait, let's build explicit cycle FuncA -> FuncB -> FuncC -> FuncA
    # Multiple call sites: FuncA -> FuncB at line 2 AND line 4
    # Multiple relation types: FuncA -> FuncB direct_call AND factory_dispatch
    # Transitive business rule check: FuncA --direct_call--> FuncB, FuncB --query_to_register--> AccumulationRegister.Reg1
    # Unresolved dynamic target: FuncA -> UnknownModule.DynamicMethod
    edges = [
        (sid["FuncA"], None, "CommonModule.ModB.FuncB", "direct_call", 1.0, None, fid["CommonModule.ModA"], 2, None),
        (sid["FuncA"], None, "CommonModule.ModB.FuncB", "direct_call", 1.0, None, fid["CommonModule.ModA"], 4, None),
        (sid["FuncA"], None, "CommonModule.ModB.FuncB", "factory_dispatch", 0.75, "local_factory_var", fid["CommonModule.ModA"], 3, "Factory call"),
        (sid["FuncA"], None, "CommonModule.ModC.FuncC", "direct_call", 1.0, None, fid["CommonModule.ModA"], 3, None),
        (sid["FuncA"], None, "UnknownModule.DynamicMethod", "factory_dispatch", 0.5, "bsp_common_module", fid["CommonModule.ModA"], 5, "Unresolved"),
        (sid["FuncB"], None, "CommonModule.ModC.FuncC", "direct_call", 1.0, None, fid["CommonModule.ModB"], 2, None),
        (sid["FuncB"], None, "CommonModule.ModD.FuncD", "direct_call", 1.0, None, fid["CommonModule.ModB"], 3, None),
        (sid["FuncB"], None, "AccumulationRegister.Reg1", "query_to_register", 0.75, "query_key_produce", fid["CommonModule.ModB"], 4, "Query key"),
        (sid["FuncC"], None, "CommonModule.ModA.FuncA", "direct_call", 1.0, None, fid["CommonModule.ModC"], 2, None),
        (sid["FuncC"], None, "CommonModule.ModD.FuncD", "direct_call", 1.0, None, fid["CommonModule.ModC"], 3, None),
    ]
    # High degree node edges (25 outgoing)
    for i in range(25):
        edges.append(
            (sid["Hub"], None, f"External.Target_{i:02d}", "direct_call", 1.0, None, fid["CommonModule.HighDeg"], i + 1, None)
        )

    conn.executemany(
        "INSERT INTO edges(src_symbol_id, src_ref, dst_ref, kind, confidence, rule_id, file_id, line_no, evidence_note) VALUES(?,?,?,?,?,?,?,?,?)",
        edges,
    )

    # Supplementary register_records
    conn.execute("INSERT INTO register_records(doc_name, reg_type, reg_name) VALUES('Doc1', 'AccumulationRegister', 'Reg1')")

    # Gaps: one attributable to ModA.FuncA, one unattributed to another module/symbol
    conn.executemany(
        "INSERT INTO gaps(owner_ref, symbol_name, reason, file_id, line_no, raw_expr) VALUES(?,?,?,?,?,?)",
        [
            ("CommonModule.ModA", "FuncA", "dynamic_eval", fid["CommonModule.ModA"], 5, "Выполнить(Стр)"),
            ("CommonModule.Other", "OtherFunc", "unresolved_receiver", fid["CommonModule.ModD"], 2, "Неизв.Метод()"),
        ],
    )

    conn.commit()
    conn.close()
    return db_path, src_root


def test_forward_reverse_and_direction_preservation(tmp_path: Path):
    """Covers CE-BSL-081, CE-BSL-082, CE-BSL-083, CE-BSL-084, CE-BSL-085."""
    db_path, _ = _create_graph_fixture(tmp_path)
    conn = connect_db(db_path, readonly=True)
    try:
        # CE-BSL-081: Multiple outgoing relationships
        fwd = get_dependencies(conn, "CommonModule.ModA.FuncA", "symbol")
        assert fwd["status"] == "FOUND"
        assert fwd["returned_count"] == 5

        # CE-BSL-084: Different relation types between same endpoints are NOT merged
        ab_rels = [r for r in fwd["relationships"] if r["target"]["node_local_ref"] == "CommonModule.ModB.FuncB"]
        rel_types = {r["native_relation_type"] for r in ab_rels}
        assert rel_types == {"direct_call", "factory_dispatch"}

        # CE-BSL-085: Multiple call sites for same endpoints keep separate provenance/line_no
        ab_direct = [r for r in ab_rels if r["native_relation_type"] == "direct_call"]
        assert len(ab_direct) == 2
        assert {r["source_location"]["line_no"] for r in ab_direct} == {2, 4}

        # CE-BSL-082 & CE-BSL-083: Reverse lookup preserves original SOURCE_TO_TARGET direction
        rev = get_dependents(conn, "CommonModule.ModD.FuncD", "symbol")
        assert rev["status"] == "FOUND"
        assert rev["lookup_direction"] == "REVERSE"
        sources = {r["source"]["node_local_ref"] for r in rev["relationships"]}
        assert sources == {"CommonModule.ModB.FuncB", "CommonModule.ModC.FuncC"}
        for r in rev["relationships"]:
            assert r["original_direction"] == "SOURCE_TO_TARGET"
            assert r["target"]["node_local_ref"] == "CommonModule.ModD.FuncD"
            assert r["lookup_direction"] == "REVERSE"
    finally:
        conn.close()


def test_identity_not_found_empty_and_filtering(tmp_path: Path):
    """Covers CE-BSL-086, CE-BSL-087, CE-BSL-088, CE-BSL-089, CE-BSL-090."""
    db_path, _ = _create_graph_fixture(tmp_path)
    conn = connect_db(db_path, readonly=True)
    try:
        # CE-BSL-086: Same textual name under different node kinds have distinct node_keys
        mod_node = get_dependencies(conn, "CommonModule.ModA", "module")
        meta_node = get_dependencies(conn, "CommonModule.ModA", "metadata_object")
        assert mod_node["source_node"]["node_key"] == "module::CommonModule.ModA"
        assert meta_node["source_node"]["node_key"] == "metadata_object::CommonModule.ModA"
        assert mod_node["source_node"]["node_key"] != meta_node["source_node"]["node_key"]

        # CE-BSL-087: Non-existent node
        missing = get_dependencies(conn, "CommonModule.DoesNotExist", "module")
        assert missing["status"] == "NODE_NOT_FOUND_IN_INDEX"

        # CE-BSL-088: Existing node with no relationships
        empty = get_dependencies(conn, "CommonModule.Isolated.Alone", "symbol")
        assert empty["status"] == "NO_RELATIONSHIPS_FOUND_IN_INDEX"
        assert empty["returned_count"] == 0
        assert any("does not prove absence" in s.lower() for s in empty["coverage_limitations"])

        # CE-BSL-089: Relation type filter
        filt = get_dependencies(conn, "CommonModule.ModA.FuncA", "symbol", relation_types=["factory_dispatch"])
        assert filt["status"] == "FOUND"
        assert all(r["native_relation_type"] == "factory_dispatch" for r in filt["relationships"])

        # CE-BSL-090: Result count exceeds limit -> has_more/truncated + RELATION_LIMIT
        lim = get_dependencies(conn, "CommonModule.HighDeg.Hub", "symbol", limit=5)
        assert lim["returned_count"] == 5
        assert lim["has_more"] is True
        assert lim["truncated"] is True
        assert "RELATION_LIMIT" in lim["truncation_reasons"]
    finally:
        conn.close()


def test_traversal_cycle_diamond_depth_and_no_synthetic_edges(tmp_path: Path):
    """Covers CE-BSL-091, CE-BSL-092, CE-BSL-093, CE-BSL-094, CE-BSL-107, CE-BSL-108, CE-BSL-112."""
    db_path, _ = _create_graph_fixture(tmp_path)
    conn = connect_db(db_path, readonly=True)
    try:
        # CE-BSL-091 & CE-BSL-092 & CE-BSL-094 & CE-BSL-112: Cycle terminates, diamond deduplicates nodes while keeping edges
        trav = traverse_dependencies(conn, "CommonModule.ModA.FuncA", "symbol", direction="FORWARD", max_depth=3)
        assert trav["status"] == "FOUND"
        node_keys = [n["node_key"] for n in trav["visited_nodes"]]
        assert len(node_keys) == len(set(node_keys))  # No duplicate nodes
        assert "symbol::CommonModule.ModD.FuncD" in node_keys

        # Diamond edges B->D and C->D both preserved
        d_edges = [
            (r["source"]["node_local_ref"], r["target"]["node_local_ref"])
            for r in trav["observed_relationships"]
            if r["target"]["node_local_ref"] == "CommonModule.ModD.FuncD"
        ]
        assert ("CommonModule.ModB.FuncB", "CommonModule.ModD.FuncD") in d_edges
        assert ("CommonModule.ModC.FuncC", "CommonModule.ModD.FuncD") in d_edges

        # Cycle edge C->A observed without infinite loop
        cycle_edges = [
            r for r in trav["observed_relationships"]
            if r["source"]["node_local_ref"] == "CommonModule.ModC.FuncC"
            and r["target"]["node_local_ref"] == "CommonModule.ModA.FuncA"
        ]
        assert len(cycle_edges) == 1

        # CE-BSL-108: No synthetic A --query_to_register--> Reg1 edge
        fake_edges = [
            r for r in trav["observed_relationships"]
            if r["source"]["node_local_ref"] == "CommonModule.ModA.FuncA"
            and r["native_relation_type"] == "query_to_register"
        ]
        assert fake_edges == []

        # CE-BSL-112: Representative paths disclaimer
        assert trav["all_paths_enumerated"] is False
        assert trav["path_selection_policy"] == "FIRST_DETERMINISTIC_BFS_PATH"

        # CE-BSL-093: Depth = 1 stops expansion at depth 1
        d1 = traverse_dependencies(conn, "CommonModule.ModA.FuncA", "symbol", direction="FORWARD", max_depth=1)
        assert d1["statistics"]["max_observed_depth"] == 1
        assert "symbol::CommonModule.ModD.FuncD" not in {n["node_key"] for n in d1["visited_nodes"]}

        # CE-BSL-107: Reverse traversal preserves original SOURCE_TO_TARGET directions
        rev_t = traverse_dependencies(conn, "CommonModule.ModD.FuncD", "symbol", direction="REVERSE", max_depth=2)
        assert rev_t["status"] == "FOUND"
        assert rev_t["traversal_direction"] == "REVERSE"
        for r in rev_t["observed_relationships"]:
            assert r["original_direction"] == "SOURCE_TO_TARGET"
            assert r["lookup_direction"] == "REVERSE"
    finally:
        conn.close()


def test_resource_budgets_and_byte_limit(tmp_path: Path):
    """Covers CE-BSL-095, CE-BSL-096, CE-BSL-097, CE-BSL-098, CE-BSL-106."""
    db_path, _ = _create_graph_fixture(tmp_path)
    conn = connect_db(db_path, readonly=True)
    try:
        # CE-BSL-095: Node budget exhausted
        nb = traverse_dependencies(conn, "CommonModule.ModA.FuncA", "symbol", max_depth=3, node_budget=2)
        assert nb["truncated"] is True
        assert "NODE_BUDGET" in nb["truncation_reasons"]
        assert nb["statistics"]["observed_node_count"] <= 2

        # CE-BSL-096: Edge budget exhausted
        eb = traverse_dependencies(conn, "CommonModule.ModA.FuncA", "symbol", max_depth=3, edge_budget=2)
        assert eb["truncated"] is True
        assert "EDGE_BUDGET" in eb["truncation_reasons"]
        assert eb["statistics"]["observed_edge_count"] <= 2

        # CE-BSL-097: Expansion budget exhausted
        exp = traverse_dependencies(conn, "CommonModule.ModA.FuncA", "symbol", max_depth=3, expansion_budget=1)
        assert exp["truncated"] is True
        assert "EXPANSION_BUDGET" in exp["truncation_reasons"]
        assert exp["statistics"]["expanded_node_count"] == 1

        # CE-BSL-098: High-degree node obeys per-expansion limit
        hd = traverse_dependencies(conn, "CommonModule.HighDeg.Hub", "symbol", max_depth=1, relations_per_expansion=5)
        assert hd["truncated"] is True
        assert "RELATION_LIMIT" in hd["truncation_reasons"]
        assert hd["statistics"]["observed_edge_count"] == 5

        # CE-BSL-106: Byte budget returns valid bounded JSON
        bb = get_dependencies(conn, "CommonModule.HighDeg.Hub", "symbol", limit=25, max_bytes=1024)
        encoded = json.dumps(bb, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert len(encoded) <= 1024
        parsed = json.loads(encoded.decode("utf-8"))
        assert parsed["truncated"] is True
        assert "RESPONSE_SIZE_LIMIT" in parsed["truncation_reasons"]
    finally:
        conn.close()


def test_unresolved_gaps_source_evidence_and_modified_file(tmp_path: Path):
    """Covers CE-BSL-099, CE-BSL-100, CE-BSL-101, CE-BSL-102."""
    db_path, src_root = _create_graph_fixture(tmp_path)
    conn = connect_db(db_path, readonly=True)
    try:
        fwd = get_dependencies(conn, "CommonModule.ModA.FuncA", "symbol")
        # CE-BSL-099: Unresolved dynamic call is NOT fabricated as metadata_object/symbol
        dyn = [r for r in fwd["relationships"] if r["target"]["node_local_ref"] == "UnknownModule.DynamicMethod"]
        assert len(dyn) == 1
        assert dyn[0]["target"]["node_kind"] == "unresolved_ref"
        assert dyn[0]["target"]["resolution_status"] == "UNRESOLVED"

        # CE-BSL-100: Only gap directly matching file_id+symbol_name is attached
        assert len(fwd["unresolved_references"]) == 1
        assert fwd["unresolved_references"][0]["symbol_name"] == "FuncA"

        # CE-BSL-101: Relationship carries source retrieval hint usable with bsl_get_source
        rel_with_loc = [r for r in fwd["relationships"] if r["source_location"] and r["source_location"]["source_retrieval_hint"]][0]
        hint = rel_with_loc["source_location"]["source_retrieval_hint"]
        assert hint["tool"] == "bsl_get_source"
        src_res = get_source(
            conn,
            source_root=src_root,
            module_ref=hint["module_ref"],
            mode=hint["mode"],
            start_line=hint["start_line"],
            end_line=hint["end_line"],
        )
        assert src_res["source_integrity"]["status"] == "VERIFIED_MATCH"

        # CE-BSL-102: Modify source file on disk -> graph evidence remains indexed revision, source retrieval detects mismatch
        mod_a_file = src_root / "CommonModules" / "ModA" / "Ext" / "Module.bsl"
        mod_a_file.write_text("// Modified after indexing\n", encoding="utf-8")
        fwd_after = get_dependencies(conn, "CommonModule.ModA.FuncA", "symbol")
        assert fwd_after["status"] == "FOUND"
        assert any("indexed revision" in s.lower() for s in fwd_after["relationships"][0]["limitations"])
        src_after = get_source(
            conn,
            source_root=src_root,
            module_ref=hint["module_ref"],
            mode=hint["mode"],
            start_line=hint["start_line"],
            end_line=hint["end_line"],
        )
        assert src_after["source_integrity"]["status"] == "CONTENT_MISMATCH"
    finally:
        conn.close()


def test_legacy_injection_determinism_readonly_index_plan_and_mcp(tmp_path: Path):
    """Covers CE-BSL-103, CE-BSL-104, CE-BSL-105, CE-BSL-109, CE-BSL-110, CE-BSL-111."""
    # CE-BSL-103: Legacy DB without configuration identity
    leg_db, _ = _create_graph_fixture(tmp_path / "legacy", legacy=True)
    leg_conn = connect_db(leg_db, readonly=True)
    try:
        leg_res = get_dependencies(leg_conn, "CommonModule.ModA.FuncA", "symbol")
        assert leg_res["context"]["legacy_index"] is True
        assert leg_res["context"]["identity_completeness"] == "PARTIAL_OR_UNKNOWN"
    finally:
        leg_conn.close()

    # Standard DB checks
    db_path, _ = _create_graph_fixture(tmp_path / "std")
    before_sha = _sha256_bytes(db_path.read_bytes())
    conn = connect_db(db_path, readonly=True)
    try:
        # CE-BSL-104: SQL injection-like filter rejected safely
        inj = get_dependencies(conn, "CommonModule.ModA.FuncA", "symbol", relation_types=["direct_call' OR 1=1 --"])
        assert inj["status"] == "INVALID_REQUEST"

        # CE-BSL-105: Deterministic repeated ordering
        r1 = get_dependencies(conn, "CommonModule.ModA.FuncA", "symbol")
        r2 = get_dependencies(conn, "CommonModule.ModA.FuncA", "symbol")
        assert [x["relationship_ref"] for x in r1["relationships"]] == [x["relationship_ref"] for x in r2["relationships"]]

        # CE-BSL-111: Fixture schema includes idx_edges_dst_ref and reverse lookup uses it
        plan_rows = conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM edges WHERE dst_ref = ?",
            ("CommonModule.ModD.FuncD",),
        ).fetchall()
        plan_text = " ".join(str(r["detail"]) for r in plan_rows)
        assert "idx_edges_dst_ref" in plan_text
    finally:
        conn.close()

    # CE-BSL-110: Read-only DB unchanged
    after_sha = _sha256_bytes(db_path.read_bytes())
    assert before_sha == after_sha

    # CE-BSL-109: All 13 legacy MCP tools + 3 new tools = 16 tools
    server = create_mcp_server(db_path)

    async def _names() -> set[str]:
        if hasattr(server, "list_tools"):
            return {t.name for t in await server.list_tools()}
        return {t.name for t in server._tool_manager.list_tools()}

    names = asyncio.run(_names())
    assert LEGACY_13_TOOLS.issubset(names)
    assert NEW_3_TOOLS.issubset(names)
    assert len(names) == 16
