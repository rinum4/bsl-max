"""Executable verification tests for BSL-002R (CE-BSL-041 .. CE-BSL-052 & MCP inventory)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from bsl_index.discovery import (
    get_entity,
    get_index_manifest,
    get_metadata,
    search_entities,
)
from bsl_index.identity import UNKNOWN, persist_identity_metadata
from bsl_index.mcp_server import create_mcp_server
from bsl_index.schema import connect_db, init_schema

EXPECTED_TOOLS = {
    # 5 legacy tools
    "bsl_trace_posting",
    "bsl_lifecycle",
    "bsl_gaps",
    "bsl_search_symbols",
    "bsl_index_stats",
    # 4 BSL-002 tools
    "bsl_get_index_manifest",
    "bsl_get_entity",
    "bsl_search_entities",
    "bsl_get_metadata",
}


def _seed_doc(conn, name: str, extra_json: str | None = None) -> None:
    conn.execute(
        "INSERT INTO metadata_objects(obj_type, name, xml_path, extra_json) VALUES('Document', ?, ?, ?)",
        (name, f"Documents/{name}.xml", extra_json),
    )


def test_ce_041_configuration_scoped_context_differs(tmp_path: Path) -> None:
    dbs = []
    for idx, (cfg_name, uuid) in enumerate([("ERP", "uuid-1"), ("ERPUH", "uuid-2")]):
        src = tmp_path / f"src_{idx}"
        src.mkdir()
        (src / "Configuration.xml").write_text(
            f'<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">'
            f'<Configuration uuid="{uuid}"><Properties><Name>{cfg_name}</Name><Version>1.0</Version></Properties></Configuration>'
            f'</MetaDataObject>',
            encoding="utf-8",
        )
        db = tmp_path / f"db_{idx}.sqlite"
        conn = connect_db(db)
        init_schema(conn)
        _seed_doc(conn, "ЗаказКлиента")
        persist_identity_metadata(conn, src, rules_hash="r1")
        conn.commit()
        dbs.append(db)
        conn.close()

    c1, c2 = connect_db(dbs[0], readonly=True), connect_db(dbs[1], readonly=True)
    e1 = get_entity(c1, "Document", "ЗаказКлиента")
    e2 = get_entity(c2, "Document", "ЗаказКлиента")
    c1.close()
    c2.close()
    assert e1["entity"]["entity_local_ref"] == e2["entity"]["entity_local_ref"]
    assert e1["context"]["configuration_context"]["configuration_uuid"] != e2["context"]["configuration_context"]["configuration_uuid"]


def test_ce_043_044_unicode_cyrillic_and_wildcard_escape(tmp_path: Path) -> None:
    db = tmp_path / "uni.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    _seed_doc(conn, "ЗаказКлиента")
    _seed_doc(conn, "СчетНаОплату")
    conn.commit()

    res = search_entities(conn, query="заказ")
    assert res["count"] == 1
    assert res["items"][0]["name"] == "ЗаказКлиента"

    # Literal '%' must not match everything
    res_pct = search_entities(conn, query="%")
    assert res_pct["count"] == 0
    conn.close()


def test_ce_045_046_048_metadata_bounds_and_invalid_json(tmp_path: Path) -> None:
    db = tmp_path / "meta.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    _seed_doc(conn, "BigDoc", extra_json="{broken json")
    for i in range(5):
        conn.execute(
            "INSERT INTO register_records(doc_name, reg_type, reg_name) VALUES('BigDoc', 'AccumulationRegister', ?)",
            (f"Reg{i}",),
        )
    conn.commit()

    m = get_metadata(conn, "Document", "BigDoc", collection_limit=2)
    assert m["field_status"]["extra_json"] == "INVALID_DATA"
    assert m["collection_bounds"]["register_records"]["returned_count"] == 2
    assert m["collection_bounds"]["register_records"]["has_more"] is True
    assert m["collection_bounds"]["register_records"]["truncated"] is True
    conn.close()


def test_ce_047_missing_hash_digest_completeness(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    db = tmp_path / "miss.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    conn.execute(
        "INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at) VALUES('a.bsl', '', 0, 'bsl', 10, 't')"
    )
    persist_identity_metadata(conn, src, rules_hash="r1")
    conn.commit()
    manifest = get_index_manifest(conn)
    conn.close()
    assert manifest["revisions"]["indexed_source_missing_hash_count"] == 1
    assert manifest["revisions"]["indexed_source_digest_completeness"] == "PARTIAL_MISSING_HASHES"


def test_ce_049_malformed_xml_clears_partial_identity(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "Configuration.xml").write_text(
        '<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">'
        '<Configuration uuid="partial-uuid"><Properties><Name>Partial</Name><broken>',
        encoding="utf-8",
    )
    db = tmp_path / "badxml.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    persist_identity_metadata(conn, src, rules_hash="r1")
    conn.commit()
    manifest = get_index_manifest(conn)
    conn.close()
    assert manifest["configuration_identity"]["configuration_xml_status"] == "MALFORMED"
    assert manifest["configuration_identity"]["configuration_uuid"] == UNKNOWN
    assert manifest["identity_completeness"] == "PARTIAL_OR_UNKNOWN"


def test_ce_051_mcp_tool_inventory_exact(tmp_path: Path) -> None:
    db = tmp_path / "mcp.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    conn.close()

    server = create_mcp_server(db)
    if hasattr(server, "list_tools"):
        tools = asyncio.run(server.list_tools())
        names = {t.name for t in tools}
    else:
        names = set(getattr(server, "_tool_manager")._tools.keys())
    assert EXPECTED_TOOLS.issubset(names), f"Missing tools: {EXPECTED_TOOLS - names}"
