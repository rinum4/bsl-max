"""Executable verification tests for BSL-003 (CE-BSL-053 .. CE-BSL-080)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from bsl_index.indexer import run_index
from bsl_index.mcp_server import create_mcp_server
from bsl_index.schema import connect_db, init_schema
from bsl_index.source_retrieval import (
    MAX_RETURNED_SOURCE_BYTES,
    MAX_SOURCE_FILE_BYTES,
    get_source,
    get_symbol,
    list_modules,
    list_symbols,
)

LEGACY_AND_BSL002_TOOLS = {
    "bsl_trace_posting",
    "bsl_lifecycle",
    "bsl_gaps",
    "bsl_search_symbols",
    "bsl_index_stats",
    "bsl_get_index_manifest",
    "bsl_get_entity",
    "bsl_search_entities",
    "bsl_get_metadata",
}

BSL003_TOOLS = {
    "bsl_list_modules",
    "bsl_list_symbols",
    "bsl_get_symbol",
    "bsl_get_source",
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _create_mini_cfg(tmp_path: Path) -> tuple[Path, Path]:
    src = tmp_path / "src"
    src.mkdir()
    (src / "Configuration.xml").write_text(
        '<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">'
        '<Configuration uuid="cfg-uuid-bsl003">'
        "<Properties><Name>TestERP</Name><Version>3.0.0</Version></Properties>"
        "</Configuration></MetaDataObject>",
        encoding="utf-8",
    )
    # Document with ObjectModule and ManagerModule
    doc_ext = src / "Documents" / "ЗаказКлиента" / "Ext"
    doc_ext.mkdir(parents=True)
    (src / "Documents" / "ЗаказКлиента.xml").write_text(
        '<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">'
        '<Document><Properties><Name>ЗаказКлиента</Name><Posting>Allow</Posting></Properties>'
        "<ChildObjects/></Document></MetaDataObject>",
        encoding="utf-8",
    )
    obj_bsl = (
        "// ObjectModule header\r\n"
        "&НаСервере\r\n"
        "Процедура ОбработкаПроведения(Отказ, РежимПроведения) Экспорт\r\n"
        "    ОбщийМетод();\r\n"
        "КонецПроцедуры\r\n"
        "\r\n"
        "Функция ПолучитьСумму(Цена, Количество) Экспорт\r\n"
        "    Возврат Цена * Количество;\r\n"
        "КонецФункции"  # No trailing newline (CE-BSL-063)
    )
    (doc_ext / "ObjectModule.bsl").write_bytes(obj_bsl.encode("utf-8"))

    mgr_bsl = (
        "Процедура ОбработкаПроведения(Отказ)\n"
        "    // Same name in another module\n"
        "КонецПроцедуры\n"
    )
    (doc_ext / "ManagerModule.bsl").write_bytes(mgr_bsl.encode("utf-8"))

    # CommonModule with UTF-8 BOM (CE-BSL-061)
    cm_ext = src / "CommonModules" / "УчетСервер" / "Ext"
    cm_ext.mkdir(parents=True)
    cm_bsl = (
        "Процедура ПроверитьОстатки(Параметр) Экспорт\r\n"
        "    // BOM + CRLF\r\n"
        "КонецПроцедуры\r\n"
    )
    (cm_ext / "Module.bsl").write_bytes(b"\xef\xbb\xbf" + cm_bsl.encode("utf-8"))

    db = tmp_path / "fixture.sqlite"
    run_index(src, db, workers=1)
    return src, db


def test_ce_053_object_multiple_indexed_modules(tmp_path: Path) -> None:
    _, db = _create_mini_cfg(tmp_path)
    conn = connect_db(db, readonly=True)
    try:
        res = list_modules(conn, entity_ref="Document.ЗаказКлиента")
        assert res["status"] == "FOUND"
        assert res["count"] == 2
        types = {m["module_type"] for m in res["items"]}
        assert types == {"ObjectModule", "ManagerModule"}
        assert all(m["entity_local_ref"] == "Document.ЗаказКлиента" for m in res["items"])
        assert all(m["indexed_content_hash"] for m in res["items"])
        assert res["context"]["configuration_context"]["configuration_uuid"] == "cfg-uuid-bsl003"
    finally:
        conn.close()


def test_ce_054_same_symbol_name_different_modules(tmp_path: Path) -> None:
    _, db = _create_mini_cfg(tmp_path)
    conn = connect_db(db, readonly=True)
    try:
        s1 = get_symbol(conn, module_ref="Document.ЗаказКлиента.ObjectModule", symbol_name="ОбработкаПроведения")
        s2 = get_symbol(conn, module_ref="Document.ЗаказКлиента.ManagerModule", symbol_name="ОбработкаПроведения")
        assert s1["status"] == "FOUND"
        assert s2["status"] == "FOUND"
        assert s1["symbol"]["symbol_local_ref"] != s2["symbol"]["symbol_local_ref"]
        assert s1["symbol"]["module_local_ref"] != s2["symbol"]["module_local_ref"]
    finally:
        conn.close()


def test_ce_055_056_058_exact_symbol_found_not_found_cyrillic(tmp_path: Path) -> None:
    _, db = _create_mini_cfg(tmp_path)
    conn = connect_db(db, readonly=True)
    try:
        # CE-BSL-055 & CE-BSL-058 (Cyrillic case-insensitive exact lookup)
        found = get_symbol(conn, module_ref="Document.ЗаказКлиента.ObjectModule", symbol_name="получитьсумму")
        assert found["status"] == "FOUND"
        sym = found["symbol"]
        assert sym["symbol_name"] == "ПолучитьСумму"
        assert sym["symbol_kind"] == "function"
        assert sym["is_export"] is True
        assert sym["parameters"] == "Цена, Количество"
        assert sym["runtime_execution_proven"] is False

        # Lookup by exact symbol_ref
        by_ref = get_symbol(conn, symbol_ref=sym["symbol_local_ref"])
        assert by_ref["status"] == "FOUND"
        assert by_ref["symbol"]["symbol_local_ref"] == sym["symbol_local_ref"]

        # CE-BSL-056
        missing = get_symbol(conn, module_ref="Document.ЗаказКлиента.ObjectModule", symbol_name="НеСуществующая")
        assert missing["status"] == "NOT_FOUND_IN_INDEX"
        assert missing["symbol"] is None
    finally:
        conn.close()


def test_ce_057_ambiguous_exact_symbol_lookup(tmp_path: Path) -> None:
    db = tmp_path / "ambig.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    conn.execute(
        "INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at, owner_ref, module_name, module_kind) "
        "VALUES('CommonModules/M/Ext/Module.bsl', 'abc', 0, 'bsl', 10, 't', 'CommonModule.M', 'M', 'CommonModule')"
    )
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    conn.execute(
        "INSERT INTO symbols(file_id, name, sym_kind, is_export, line_start, line_end, params) VALUES(?, 'Дубликат', 'procedure', 1, 1, 3, '')",
        (fid,),
    )
    conn.execute(
        "INSERT INTO symbols(file_id, name, sym_kind, is_export, line_start, line_end, params) VALUES(?, 'Дубликат', 'procedure', 0, 5, 7, '')",
        (fid,),
    )
    conn.commit()

    res = get_symbol(conn, module_ref="CommonModule.M", symbol_name="Дубликат")
    conn.close()
    assert res["status"] == "AMBIGUOUS"
    assert res["symbol"] is None
    assert len(res["candidates"]) == 2


def test_ce_059_060_062_063_064_symbol_body_crlf_lf_no_trailing_newline(tmp_path: Path) -> None:
    src, db = _create_mini_cfg(tmp_path)
    conn = connect_db(db, readonly=True)
    try:
        # CE-BSL-059, 060, 062 (CRLF), 064 (VERIFIED_MATCH)
        res = get_source(
            conn,
            source_root=src,
            module_ref="Document.ЗаказКлиента.ObjectModule",
            symbol_name="ОбработкаПроведения",
            mode="SYMBOL_BODY",
        )
        assert res["status"] == "FOUND"
        assert res["source_integrity"]["status"] == "VERIFIED_MATCH"
        assert res["source_integrity"]["indexed_hash"] == res["source_integrity"]["observed_hash"]
        assert res["returned_range"]["line_start"] == 3  # Directive on line 2 excluded per documented contract
        assert res["returned_range"]["line_end"] == 5
        assert res["source_content"].startswith("Процедура ОбработкаПроведения")
        assert res["source_content"].endswith("КонецПроцедуры")

        # CE-BSL-063: last line without trailing newline
        res2 = get_source(
            conn,
            source_root=src,
            module_ref="Document.ЗаказКлиента.ObjectModule",
            symbol_name="ПолучитьСумму",
            mode="SYMBOL_BODY",
        )
        assert res2["status"] == "FOUND"
        assert res2["returned_range"]["line_start"] == 7
        assert res2["returned_range"]["line_end"] == 9
        assert res2["source_content"].endswith("КонецФункции")

        # LF file check
        res_lf = get_source(
            conn,
            source_root=src,
            module_ref="Document.ЗаказКлиента.ManagerModule",
            symbol_name="ОбработкаПроведения",
            mode="SYMBOL_BODY",
        )
        assert res_lf["status"] == "FOUND"
        assert res_lf["returned_range"]["line_start"] == 1
        assert res_lf["returned_range"]["line_end"] == 3
    finally:
        conn.close()


def test_ce_061_utf8_bom_decoding(tmp_path: Path) -> None:
    src, db = _create_mini_cfg(tmp_path)
    conn = connect_db(db, readonly=True)
    try:
        res = get_source(
            conn,
            source_root=src,
            module_ref="CommonModule.УчетСервер",
            symbol_name="ПроверитьОстатки",
        )
        assert res["status"] == "FOUND"
        assert res["source_integrity"]["status"] == "VERIFIED_MATCH"
        assert not res["source_content"].startswith("\ufeff")
        assert res["source_content"].startswith("Процедура ПроверитьОстатки")
    finally:
        conn.close()


def test_ce_065_modified_source_content_mismatch(tmp_path: Path) -> None:
    src, db = _create_mini_cfg(tmp_path)
    target = src / "Documents" / "ЗаказКлиента" / "Ext" / "ManagerModule.bsl"
    target.write_text("Процедура Измененная()\nКонецПроцедуры\n", encoding="utf-8")

    conn = connect_db(db, readonly=True)
    try:
        res = get_source(
            conn,
            source_root=src,
            module_ref="Document.ЗаказКлиента.ManagerModule",
            symbol_name="ОбработкаПроведения",
        )
        assert res["status"] == "CONTENT_MISMATCH"
        assert res["source_integrity"]["status"] == "CONTENT_MISMATCH"
        assert res["source_integrity"]["indexed_hash"] != res["source_integrity"]["observed_hash"]
        assert res["source_content"] is None
    finally:
        conn.close()


def test_ce_066_indexed_hash_unavailable(tmp_path: Path) -> None:
    src = tmp_path / "src"
    mod = src / "CommonModules" / "NoHash" / "Ext"
    mod.mkdir(parents=True)
    (mod / "Module.bsl").write_text("Процедура Тест()\nКонецПроцедуры\n", encoding="utf-8")

    db = tmp_path / "nohash.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    conn.execute(
        "INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at, owner_ref, module_name, module_kind) "
        "VALUES('CommonModules/NoHash/Ext/Module.bsl', '', 0, 'bsl', 10, 't', 'CommonModule.NoHash', 'NoHash', 'CommonModule')"
    )
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    conn.execute(
        "INSERT INTO symbols(file_id, name, sym_kind, is_export, line_start, line_end, params) VALUES(?, 'Тест', 'procedure', 0, 1, 2, '')",
        (fid,),
    )
    conn.commit()

    res = get_source(conn, source_root=src, module_ref="CommonModule.NoHash", symbol_name="Тест")
    conn.close()
    assert res["status"] == "INDEXED_HASH_UNAVAILABLE"
    assert res["source_integrity"]["status"] == "INDEXED_HASH_UNAVAILABLE"
    assert res["source_content"] is None


def test_ce_067_068_source_missing_and_root_not_configured(tmp_path: Path) -> None:
    src, db = _create_mini_cfg(tmp_path)
    conn = connect_db(db, readonly=True)
    try:
        # CE-BSL-068: source_root is None
        res_no_root = get_source(conn, source_root=None, module_ref="Document.ЗаказКлиента.ManagerModule", start_line=1, end_line=2)
        assert res_no_root["status"] == "SOURCE_NOT_AVAILABLE"
        assert res_no_root["source_content"] is None

        # CE-BSL-067: file deleted after indexing
        (src / "Documents" / "ЗаказКлиента" / "Ext" / "ManagerModule.bsl").unlink()
        res_missing = get_source(conn, source_root=src, module_ref="Document.ЗаказКлиента.ManagerModule", start_line=1, end_line=2)
        assert res_missing["status"] == "SOURCE_NOT_AVAILABLE"
        assert res_missing["source_content"] is None
    finally:
        conn.close()


def test_ce_069_path_traversal_denied(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    secret = tmp_path / "secret.bsl"
    secret.write_text("SECRET", encoding="utf-8")
    raw = secret.read_bytes()

    db = tmp_path / "trav.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    conn.execute(
        "INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at, owner_ref, module_name, module_kind) "
        "VALUES('../secret.bsl', ?, 0, 'bsl', ?, 't', 'CommonModule.Evil', 'Evil', 'CommonModule')",
        (_sha256_bytes(raw), len(raw)),
    )
    conn.commit()

    res = get_source(conn, source_root=src, module_ref="CommonModule.Evil", mode="MODULE_LINE_RANGE", start_line=1, end_line=1)
    conn.close()
    assert res["status"] == "SOURCE_ACCESS_DENIED"
    assert res["source_content"] is None


def test_ce_070_junction_or_symlink_escape_denied(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "Module.bsl"
    outside_file.write_text("Процедура Вне()\nКонецПроцедуры\n", encoding="utf-8")
    raw = outside_file.read_bytes()

    link_dir = src / "CommonModules" / "Escaped"
    link_dir.parent.mkdir(parents=True, exist_ok=True)

    created = False
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_dir), str(outside)],
            capture_output=True,
            text=True,
        )
        created = proc.returncode == 0
    else:
        try:
            os.symlink(outside, link_dir)
            created = True
        except OSError:
            created = False

    if not created:
        pytest.skip("Environment does not permit creating junction/symlink fixture.")

    db = tmp_path / "sym.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    conn.execute(
        "INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at, owner_ref, module_name, module_kind) "
        "VALUES('CommonModules/Escaped/Module.bsl', ?, 0, 'bsl', ?, 't', 'CommonModule.Escaped', 'Escaped', 'CommonModule')",
        (_sha256_bytes(raw), len(raw)),
    )
    conn.commit()

    res = get_source(conn, source_root=src, module_ref="CommonModule.Escaped", mode="MODULE_LINE_RANGE", start_line=1, end_line=2)
    conn.close()
    assert res["status"] == "SOURCE_ACCESS_DENIED"
    assert res["source_content"] is None


def test_ce_071_arbitrary_filesystem_path_rejected(tmp_path: Path) -> None:
    src, db = _create_mini_cfg(tmp_path)
    conn = connect_db(db, readonly=True)
    try:
        r1 = get_source(conn, source_root=src, module_ref="C:\\Windows\\win.ini")
        r2 = get_source(conn, source_root=src, module_ref="../../etc/passwd")
        r3 = list_modules(conn, module_name="C:\\secret")
        assert r1["status"] == "INVALID_REQUEST"
        assert r2["status"] == "INVALID_REQUEST"
        assert r3["status"] == "INVALID_REQUEST"
    finally:
        conn.close()


def test_ce_072_073_file_size_and_response_bounds(tmp_path: Path) -> None:
    src = tmp_path / "src"
    mod = src / "CommonModules" / "Big" / "Ext"
    mod.mkdir(parents=True)
    # File larger than response byte limit (not file limit) -> CE-BSL-073
    big_lines = [f"// Line {i:04d} " + ("x" * 100) for i in range(1, 800)]
    big_bytes = "\n".join(big_lines).encode("utf-8")
    (mod / "Module.bsl").write_bytes(big_bytes)

    db = tmp_path / "big.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    conn.execute(
        "INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at, owner_ref, module_name, module_kind) "
        "VALUES('CommonModules/Big/Ext/Module.bsl', ?, 0, 'bsl', ?, 't', 'CommonModule.Big', 'Big', 'CommonModule')",
        (_sha256_bytes(big_bytes), len(big_bytes)),
    )
    conn.commit()

    # CE-BSL-073: response truncation
    res_trunc = get_source(
        conn,
        source_root=src,
        module_ref="CommonModule.Big",
        mode="MODULE_SOURCE",
        max_lines=1000,
        max_bytes=MAX_RETURNED_SOURCE_BYTES,
    )
    assert res_trunc["status"] == "FOUND"
    assert res_trunc["truncated"] is True
    assert res_trunc["has_more"] is True
    assert res_trunc["returned_byte_count"] <= MAX_RETURNED_SOURCE_BYTES

    # CE-BSL-072: file exceeds max_file_bytes
    from bsl_index import source_retrieval as sr_mod

    with patch.object(sr_mod, "_read_and_verify_snapshot", wraps=sr_mod._read_and_verify_snapshot) as _:
        status, _, text, _ = sr_mod._read_and_verify_snapshot(
            source_root=src,
            indexed_rel_path="CommonModules/Big/Ext/Module.bsl",
            indexed_hash=_sha256_bytes(big_bytes),
            max_file_bytes=1024,
        )
        assert status == "SOURCE_TOO_LARGE"
        assert text is None
    assert MAX_SOURCE_FILE_BYTES == 16777216
    conn.close()


def test_ce_074_075_invalid_line_range_and_symbol_inventory_limit(tmp_path: Path) -> None:
    src, db = _create_mini_cfg(tmp_path)
    conn = connect_db(db, readonly=True)
    try:
        # CE-BSL-074
        r_zero = get_source(conn, source_root=src, module_ref="Document.ЗаказКлиента.ObjectModule", start_line=0, end_line=2)
        r_inv = get_source(conn, source_root=src, module_ref="Document.ЗаказКлиента.ObjectModule", start_line=5, end_line=2)
        r_oob = get_source(conn, source_root=src, module_ref="Document.ЗаказКлиента.ObjectModule", start_line=999, end_line=1000)
        assert r_zero["status"] == "INVALID_REQUEST"
        assert r_inv["status"] == "INVALID_REQUEST"
        assert r_oob["status"] == "INVALID_REQUEST"

        # CE-BSL-075
        inv = list_symbols(conn, module_ref="Document.ЗаказКлиента.ObjectModule", limit=1)
        assert inv["status"] == "FOUND"
        assert inv["count"] == 1
        assert inv["has_more"] is True
        assert inv["truncated"] is True
    finally:
        conn.close()


def test_ce_076_077_legacy_db_and_missing_symbol_boundaries(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    db = tmp_path / "legacy.sqlite"
    conn = connect_db(db)
    init_schema(conn)
    # No BSL-002 identity keys in meta_info
    conn.execute(
        "INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at, owner_ref, module_name, module_kind) "
        "VALUES('CommonModules/Leg/Ext/Module.bsl', 'deadbeef', 0, 'bsl', 10, 't', 'CommonModule.Leg', 'Leg', 'CommonModule')"
    )
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    conn.execute(
        "INSERT INTO symbols(file_id, name, sym_kind, is_export, line_start, line_end, params) VALUES(?, 'BadBounds', 'procedure', 0, 0, 0, '')",
        (fid,),
    )
    conn.commit()

    # CE-BSL-076
    mods = list_modules(conn, module_name="Leg")
    assert mods["context"]["legacy_index"] is True
    assert mods["context"]["identity_completeness"] == "PARTIAL_OR_UNKNOWN"

    # CE-BSL-077
    res = get_source(conn, source_root=src, module_ref="CommonModule.Leg", symbol_name="BadBounds")
    conn.close()
    assert res["status"] == "SOURCE_UNAVAILABLE"
    assert res["source_content"] is None


def test_ce_078_single_snapshot_read_consistency(tmp_path: Path) -> None:
    src, db = _create_mini_cfg(tmp_path)
    target = src / "Documents" / "ЗаказКлиента" / "Ext" / "ManagerModule.bsl"
    open_calls = 0
    orig_open = Path.open

    def counting_open(self: Path, *args, **kwargs):
        nonlocal open_calls
        if self.resolve() == target.resolve():
            open_calls += 1
        return orig_open(self, *args, **kwargs)

    conn = connect_db(db, readonly=True)
    try:
        with patch.object(Path, "open", counting_open):
            res = get_source(conn, source_root=src, module_ref="Document.ЗаказКлиента.ManagerModule", start_line=1, end_line=3)
        assert res["status"] == "FOUND"
        assert open_calls == 1
    finally:
        conn.close()


def test_ce_079_080_mcp_inventory_and_readonly_guarantees(tmp_path: Path) -> None:
    src, db = _create_mini_cfg(tmp_path)
    db_hash_before = _sha256_bytes(db.read_bytes())
    target = src / "Documents" / "ЗаказКлиента" / "Ext" / "ObjectModule.bsl"
    src_hash_before = _sha256_bytes(target.read_bytes())

    server = create_mcp_server(db, source_root=src)
    if hasattr(server, "list_tools"):
        tools = asyncio.run(server.list_tools())
        names = {t.name for t in tools}
    else:
        names = set(getattr(server, "_tool_manager")._tools.keys())

    # CE-BSL-079: all 9 existing + 4 BSL-003 tools remain present (BSL-004 adds 3 graph tools -> 16)
    assert (LEGACY_AND_BSL002_TOOLS | BSL003_TOOLS).issubset(names)
    assert len(names) >= 13

    # Ensure bsl_get_source schema does NOT expose source_root or file_path
    if hasattr(server, "list_tools"):
        src_tool = next(t for t in tools if t.name == "bsl_get_source")
        schema = getattr(src_tool, "input_schema", None) or getattr(src_tool, "inputSchema", {})
        props = set(schema.get("properties", {}).keys())
        assert "source_root" not in props
        assert "file_path" not in props

    # CE-BSL-080: read-only check after retrieval
    conn = connect_db(db, readonly=True)
    try:
        res = get_source(conn, source_root=src, module_ref="Document.ЗаказКлиента.ObjectModule", symbol_name="ОбработкаПроведения")
        assert res["status"] == "FOUND"
    finally:
        conn.close()

    assert _sha256_bytes(db.read_bytes()) == db_hash_before
    assert _sha256_bytes(target.read_bytes()) == src_hash_before
