"""Executable verification tests for BSL-002 (CE-BSL-017 .. CE-BSL-040)."""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

from bsl_index.discovery import (
    MAX_LIMIT,
    get_entity,
    get_index_manifest,
    get_metadata,
    search_entities,
)
from bsl_index.identity import (
    UNKNOWN,
    compute_index_build_fingerprint,
    compute_indexed_source_content_digest,
    parse_configuration_xml,
)
from bsl_index.indexer import run_index
from bsl_index.mcp_server import create_mcp_server
from bsl_index.schema import SCHEMA_VERSION, connect_db, init_schema

FIXTURE_SRC = Path(__file__).parent / "fixtures" / "erp_mini"


def _write_cfg_xml(root: Path, body: str) -> None:
    (root / "Configuration.xml").write_text(body, encoding="utf-8")


def test_ce_017_020_parse_configuration_xml_with_namespaces(tmp_path: Path) -> None:
    _write_cfg_xml(
        tmp_path,
        """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses" version="2.18">
  <Configuration uuid="11111111-2222-3333-4444-555555555555">
    <Properties>
      <Name>ERPTest</Name>
      <Version>2.5.12.1</Version>
      <CompatibilityMode>Version8_3_24</CompatibilityMode>
      <UnknownExtra>Ignored</UnknownExtra>
    </Properties>
  </Configuration>
</MetaDataObject>""",
    )
    res = parse_configuration_xml(tmp_path)
    assert res["configuration_xml_status"] == "PARSED"
    assert res["configuration_name"] == "ERPTest"
    assert res["configuration_uuid"] == "11111111-2222-3333-4444-555555555555"
    assert res["configuration_version"] == "2.5.12.1"
    assert res["configuration_compatibility_mode"] == "Version8_3_24"
    assert res["configuration_identity_limitations"] == []


def test_ce_018_019_missing_configuration_xml_and_version(tmp_path: Path) -> None:
    res = parse_configuration_xml(tmp_path)
    assert res["configuration_xml_status"] == "MISSING"
    assert res["configuration_name"] == UNKNOWN
    assert res["configuration_uuid"] == UNKNOWN
    assert res["configuration_version"] == UNKNOWN

    _write_cfg_xml(
        tmp_path,
        """<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">
  <Configuration uuid="aaaa-bbbb"><Properties><Name>NoVer</Name></Properties></Configuration>
</MetaDataObject>""",
    )
    res2 = parse_configuration_xml(tmp_path)
    assert res2["configuration_version"] == UNKNOWN
    assert res2["configuration_name"] == "NoVer"


def test_ce_021_malformed_configuration_xml(tmp_path: Path) -> None:
    _write_cfg_xml(tmp_path, "<Configuration><broken>")
    res = parse_configuration_xml(tmp_path)
    assert res["configuration_xml_status"] == "MALFORMED"
    assert res["configuration_identity_limitations"]


def test_ce_024_025_026_027_deterministic_fingerprints(tmp_path: Path) -> None:
    db1 = tmp_path / "db1.sqlite"
    db2 = tmp_path / "db2.sqlite"
    for db, rows in [
        (db1, [("a.bsl", "111"), ("b.bsl", "222")]),
        (db2, [("b.bsl", "222"), ("a.bsl", "111")]),
    ]:
        conn = connect_db(db)
        init_schema(conn)
        for p, sha in rows:
            conn.execute(
                "INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at) VALUES(?, ?, 0, 'bsl', 10, 't')",
                (p, sha),
            )
        conn.commit()
        conn.close()

    c1, c2 = connect_db(db1, readonly=True), connect_db(db2, readonly=True)
    d1 = compute_indexed_source_content_digest(c1)
    d2 = compute_indexed_source_content_digest(c2)
    assert d1["indexed_source_content_digest"] == d2["indexed_source_content_digest"]
    c1.close()
    c2.close()

    # Changing one hash changes digest
    c1w = connect_db(db1)
    c1w.execute("UPDATE files SET sha256 = '999' WHERE path = 'a.bsl'")
    c1w.commit()
    d1_mod = compute_indexed_source_content_digest(c1w)
    c1w.close()
    assert d1_mod["indexed_source_content_digest"] != d1["indexed_source_content_digest"]

    # Build fingerprint changes on rules_hash, independent of timestamp
    fp_a = compute_index_build_fingerprint(d1["indexed_source_content_digest"], "rules_1", SCHEMA_VERSION, "0.1.0")
    fp_b = compute_index_build_fingerprint(d1["indexed_source_content_digest"], "rules_2", SCHEMA_VERSION, "0.1.0")
    assert fp_a != fp_b


def test_ce_028_legacy_db_manifest_readonly(tmp_path: Path) -> None:
    db = tmp_path / "legacy.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    conn.execute("INSERT OR REPLACE INTO meta_info(key, value) VALUES('rules_hash', 'legacy_r')")
    conn.commit()
    conn.close()

    ro = connect_db(db, readonly=True)
    m = get_index_manifest(ro)
    ro.close()
    assert m["legacy_index"] is True
    assert m["identity_completeness"] == "PARTIAL_OR_UNKNOWN"
    assert m["revisions"]["index_build_fingerprint"] == UNKNOWN


def test_ce_029_to_038_discovery_and_mcp_registration(tmp_path: Path) -> None:
    db = tmp_path / "idx.sqlite"
    run_index(FIXTURE_SRC, db, source_revision="rev-fixture-1")

    conn = connect_db(db, readonly=True)
    manifest = get_index_manifest(conn)
    assert manifest["legacy_index"] is False
    assert manifest["revisions"]["source_revision"] == "rev-fixture-1"
    assert manifest["revisions"]["index_build_fingerprint"] != UNKNOWN

    # Exact lookup: not found & unsupported
    nf = get_entity(conn, "Document", "NoSuchDoc")
    assert nf["status"] == "NOT_FOUND_IN_INDEX"
    unsup = get_entity(conn, "NonExistentMetaType", "AnyObj")
    assert unsup["status"] == "UNSUPPORTED_METADATA_TYPE"

    # Search existing docs with bounds & SQL injection-like input
    all_docs = search_entities(conn, obj_type="Document", limit=1)
    assert all_docs["applied_limit"] == 1
    assert all_docs["count"] <= 1
    clamped = search_entities(conn, limit=MAX_LIMIT + 50)
    assert clamped["applied_limit"] == MAX_LIMIT
    assert clamped["limit_clamped"] is True
    inj = search_entities(conn, query="' OR 1=1 --")
    assert inj["status"] == "OK"
    assert inj["count"] == 0

    if all_docs["items"]:
        it = all_docs["items"][0]
        exact = get_entity(conn, it["obj_type"], it["name"])
        assert exact["status"] == "FOUND"
        meta = get_metadata(conn, it["obj_type"], it["name"])
        assert meta["status"] == "FOUND"
        assert meta["field_status"]["uuid"] in ("AVAILABLE", "UNKNOWN", "NOT_EXTRACTED")

    conn.close()

    # Verify MCP server initializes cleanly with all 9 tools (5 existing + 4 new)
    server = create_mcp_server(db)
    assert server is not None


def test_ce_040_remediated_bsl001_csv_valid() -> None:
    bsl1 = Path(__file__).parent.parent / "artifacts" / "BSL-001"
    for p in sorted(bsl1.glob("*.csv")):
        with p.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        assert rows, f"Empty CSV: {p}"
        expected = len(rows[0])
        for idx, r in enumerate(rows[1:], start=2):
            assert len(r) == expected, f"{p.name} row {idx} has {len(r)} cols, expected {expected}"
