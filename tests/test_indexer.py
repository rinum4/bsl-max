"""End-to-end tests covering all 4 mandatory ERP fixture cases, incremental updates, CLI, and MCP."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from bsl_index.cli import main as cli_main
from bsl_index.indexer import run_index
from bsl_index.queries import doc_lifecycle, query_gaps, trace_posting
from bsl_index.schema import connect_db

FIXTURES_ERP_MINI = Path(__file__).resolve().parent / "fixtures" / "erp_mini"


@pytest.fixture()
def indexed_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "index.sqlite"
    stats = run_index(FIXTURES_ERP_MINI, db_path, workers=1)
    assert stats.xml_updated > 0
    assert stats.bsl_updated > 0
    return db_path


def test_case1_factory_and_mechanism_sebestoimost(indexed_db: Path):
    """Case 1: ОбщегоНазначения.ОбщийМодуль("ПартионныйУчетСервер") + СебестоимостьТоваров link."""
    conn = connect_db(indexed_db, readonly=True)
    try:
        # Mechanism map includes both main and localization module entries
        mmaps = {
            r["mechanism_key"]: r["module_ref"]
            for r in conn.execute("SELECT mechanism_key, module_ref FROM mechanism_map")
        }
        assert mmaps["СебестоимостьИПартионныйУчет"] == "CommonModule.ПартионныйУчетСервер"
        assert mmaps["УчетРабот"] == "AccumulationRegister.МатериалыИРаботыВПроизводстве.ManagerModule"
        assert mmaps["РегламентированныйУчет"] == "CommonModule.РеглУчетПроведениеСервер"

        # Factory dispatch literal edge for ОбщегоНазначения.ОбщийМодуль("ПартионныйУчетСервер")
        factory_edges = conn.execute(
            """
            SELECT src_ref, dst_ref, kind, confidence, rule_id
            FROM edges
            WHERE kind = 'factory_dispatch' AND dst_ref = 'CommonModule.ПартионныйУчетСервер'
            """
        ).fetchall()
        assert len(factory_edges) >= 1
        assert factory_edges[0]["confidence"] == pytest.approx(0.75)
        assert factory_edges[0]["rule_id"] == "bsp_common_module"

        # СерверныйМодульМенеджера("РегистрыНакопления.СебестоимостьТоваров")
        mgr_factory = conn.execute(
            """
            SELECT dst_ref, confidence, rule_id
            FROM edges
            WHERE kind = 'factory_dispatch'
              AND dst_ref = 'AccumulationRegister.СебестоимостьТоваров.ManagerModule'
            """
        ).fetchall()
        assert len(mgr_factory) >= 1
        assert mgr_factory[0]["rule_id"] == "bsp_server_manager_module"

        # End-to-end trace-posting filtered by СебестоимостьТоваров
        trace = trace_posting(conn, doc_name="ЭтапПроизводства2_2", reg_name="СебестоимостьТоваров")
        chain = trace["chain"]
        assert any(
            c["stage"] == "mechanism_bind" and "CommonModule.ПартионныйУчетСервер" in c["dst"] for c in chain
        )
        assert any(
            c["stage"] == "query_produce" and c["dst"] == "ТаблицаСебестоимостьТоваров" for c in chain
        )
        assert any(
            c["stage"] == "movement_load" and c["dst"] == "Движения.СебестоимостьТоваров" for c in chain
        )
        assert any(
            c["stage"] == "post_write_hook"
            and c["dst"] == "AccumulationRegister.СебестоимостьТоваров.RecordSetModule.ПередЗаписью"
            for c in chain
        )
    finally:
        conn.close()


def test_case2_subscription_via_defined_type(indexed_db: Path):
    """Case 2: EventSubscription -> DefinedType -> DocumentObject.ЭтапПроизводства2_2 (source_kind='defined_type')."""
    conn = connect_db(indexed_db, readonly=True)
    try:
        # Direct SQL verification on subscriptions table
        sub = conn.execute(
            """
            SELECT name, event_name, source_kind, source_type, via_defined_type, handler_module, handler_method
            FROM subscriptions
            WHERE name = 'КонтрольПроизводстваПередЗаписью'
            """
        ).fetchone()
        assert sub is not None
        assert sub["source_kind"] == "defined_type"
        assert sub["source_type"] == "DocumentObject.ЭтапПроизводства2_2"
        assert sub["via_defined_type"] == "ДокументыПроизводства"
        assert sub["handler_module"] == "КонтрольПроизводства"
        assert sub["handler_method"] == "ПередЗаписьюДокумента"

        # Lifecycle query grouped by source_kind
        lc = doc_lifecycle(conn, doc_name="ЭтапПроизводства2_2", group_subs_by="source_kind")
        subs = lc["subscriptions"]
        assert isinstance(subs, dict)
        assert len(subs["defined_type"]) == 1
        assert subs["defined_type"][0]["name"] == "КонтрольПроизводстваПередЗаписью"
        assert subs["defined_type"][0]["via_defined_type"] == "ДокументыПроизводства"
        assert len(subs["direct"]) == 1
        assert subs["direct"][0]["name"] == "ЭтапПрямаяПодпискаПриЗаписи"
        assert len(subs["base_object"]) == 1
        assert subs["base_object"][0]["name"] == "ОбщаяПодпискаВсехДокументов"
        assert subs["base_object"][0]["source_kind"] == "base_object"
    finally:
        conn.close()


def test_case3_query_to_movement_to_recordset_hook(indexed_db: Path):
    """Case 3: ТаблицаМатериалыИРаботыВПроизводстве -> Движения.МатериалыИРаботыВПроизводстве.Загрузить -> RecordSetModule.ПередЗаписью."""
    conn = connect_db(indexed_db, readonly=True)
    try:
        trace = trace_posting(conn, doc_name="ЭтапПроизводства2_2", reg_name="МатериалыИРаботыВПроизводстве")
        chain = trace["chain"]

        # 1. Query producer adds "Таблица" + ИмяРегистра
        assert any(
            c["stage"] == "query_produce"
            and c["dst"] == "ТаблицаМатериалыИРаботыВПроизводстве"
            and "ТекстЗапросаТаблицаМатериалыИРаботыВПроизводстве" in c["src"]
            for c in chain
        )

        # 2. Movement load & write activation
        assert any(
            c["stage"] == "movement_load"
            and c["dst"] == "Движения.МатериалыИРаботыВПроизводстве"
            and c["rule_id"] == "load_movement"
            for c in chain
        )
        assert any(
            c["stage"] == "movement_load"
            and c["dst"] == "Движения.МатериалыИРаботыВПроизводстве"
            and c["rule_id"] == "set_write"
            for c in chain
        )

        # 3. Post-write hook on RecordSetModule.ПередЗаписью and ПриЗаписи
        hooks = [c for c in chain if c["stage"] == "post_write_hook"]
        hook_dsts = {h["dst"] for h in hooks}
        assert "AccumulationRegister.МатериалыИРаботыВПроизводстве.RecordSetModule.ПередЗаписью" in hook_dsts
        assert "AccumulationRegister.МатериалыИРаботыВПроизводстве.RecordSetModule.ПриЗаписи" in hook_dsts
        assert all(h["kind"] == "post_write_hook" and h["confidence"] == 1.0 for h in hooks)
    finally:
        conn.close()


def test_case4_unresolved_dynamic_call_recorded_in_gaps(indexed_db: Path):
    """Case 4: Документы[ИмяДокумента] without literal goes to gaps + low-confidence edge, never empty tree."""
    conn = connect_db(indexed_db, readonly=True)
    try:
        g = query_gaps(conn, doc_name="ЭтапПроизводства2_2", max_conf=0.8)
        assert g["gaps_count"] >= 2  # Документы[ИмяДокумента] + Вычислить(...)

        # Explicit gap for Документы[ИмяДокумента]
        unresolved_doc = [
            item
            for item in g["gaps"]
            if item["reason"] == "unresolved_receiver" and "Документы[ИмяДокумента]" in item["raw_expr"]
        ]
        assert len(unresolved_doc) == 1
        assert unresolved_doc[0]["symbol_name"] == "ОбработкаПроведения"

        # Low-confidence (< 0.5) edge must exist
        low_edges = [
            e
            for e in g["low_confidence_edges"]
            if e["confidence"] < 0.5 and "dynamic_family:Document" in e["dst"]
        ]
        assert len(low_edges) >= 1
        assert low_edges[0]["confidence"] == pytest.approx(0.35)

        # trace-posting must surface gaps and never hide them
        tp = trace_posting(conn, doc_name="ЭтапПроизводства2_2")
        assert len(tp["gaps"]) >= 1
        assert any("Документы[ИмяДокумента]" in item["raw_expr"] for item in tp["gaps"])
    finally:
        conn.close()


def test_incremental_update_skips_unchanged_and_tracks_edits(tmp_path: Path):
    """Incremental update skips unchanged files via mtime+sha256 and re-indexes only modified files."""
    src_copy = tmp_path / "src"
    shutil.copytree(FIXTURES_ERP_MINI, src_copy)
    db_path = tmp_path / "inc.sqlite"

    s1 = run_index(src_copy, db_path, workers=1)
    assert s1.xml_updated > 0
    assert s1.bsl_updated > 0

    # Second run without changes -> 0 updated!
    s2 = run_index(src_copy, db_path, workers=1)
    assert s2.xml_updated == 0
    assert s2.bsl_updated == 0
    assert s2.xml_skipped == s1.xml_scanned
    assert s2.bsl_skipped == s1.bsl_scanned

    # Modify a single normal BSL file (Register ManagerModule) -> incremental dispatch (no full recompute)
    target_reg_bsl = (
        src_copy / "AccumulationRegisters" / "МатериалыИРаботыВПроизводстве" / "Ext" / "ManagerModule.bsl"
    )
    target_reg_bsl.write_text(
        target_reg_bsl.read_text(encoding="utf-8") + "\nПроцедура НоваяПроцедураРегистра() Экспорт\nКонецПроцедуры\n",
        encoding="utf-8",
    )
    s3 = run_index(src_copy, db_path, workers=1)
    assert s3.xml_updated == 0
    assert s3.bsl_updated == 1
    assert s3.edges_total == s1.edges_total
    assert s3.gaps_total == s1.gaps_total

    conn = connect_db(db_path, readonly=True)
    try:
        hit = conn.execute("SELECT name FROM symbols WHERE name = 'НоваяПроцедураРегистра'").fetchone()
        assert hit is not None
        # Verify incremental query_register & dispatch preserved all posting links
        trace = trace_posting(conn, doc_name="ЭтапПроизводства2_2", reg_name="МатериалыИРаботыВПроизводстве")
        assert any(c["stage"] == "movement_load" for c in trace["chain"])
        assert any(c["stage"] == "post_write_hook" for c in trace["chain"])
    finally:
        conn.close()


def test_cli_commands_and_compact_output(indexed_db: Path, capsys: pytest.CaptureFixture[str]):
    """CLI commands return compact md and valid json outputs."""
    rc = cli_main(["trace-posting", "--db", str(indexed_db), "--doc", "ЭтапПроизводства2_2", "--format", "md"])
    assert rc == 0
    out_md = capsys.readouterr().out
    assert "# Trace Posting: `Document.ЭтапПроизводства2_2`" in out_md
    assert "ПартионныйУчетСервер" in out_md
    assert "## Gaps" in out_md
    assert len(out_md) < 15000  # compact output

    # --verbose / --full mode works cleanly
    rc = cli_main(
        ["trace-posting", "--db", str(indexed_db), "--doc", "ЭтапПроизводства2_2", "--format", "md", "--verbose"]
    )
    assert rc == 0
    out_verbose = capsys.readouterr().out
    assert "# Trace Posting: `Document.ЭтапПроизводства2_2`" in out_verbose

    # Negative control: nonexistent register -> 0 registers, 0 mechanisms, WARNING
    rc = cli_main(
        [
            "trace-posting",
            "--db",
            str(indexed_db),
            "--doc",
            "ЭтапПроизводства2_2",
            "--reg",
            "МатериалыИРаботыКРаспределению",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    neg = json.loads(capsys.readouterr().out)
    assert len(neg["metadata"]["register_records"]) == 0
    assert neg["mechanisms_count"] == 0
    assert any("МатериалыИРаботыКРаспределению" in w for w in neg["warnings"])

    rc = cli_main(
        [
            "lifecycle",
            "--db",
            str(indexed_db),
            "--doc",
            "ЭтапПроизводства2_2",
            "--group-subs-by",
            "source_kind",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    lc_json = json.loads(capsys.readouterr().out)
    assert lc_json["subscriptions"]["defined_type"][0]["source_kind"] == "defined_type"
    assert lc_json["subscriptions"]["base_object"][0]["source_kind"] == "base_object"

    rc = cli_main(["gaps", "--db", str(indexed_db), "--doc", "ЭтапПроизводства2_2", "--max-conf", "0.5", "--format", "json"])
    assert rc == 0
    gaps_json = json.loads(capsys.readouterr().out)
    assert gaps_json["gaps_count"] >= 1


def test_optional_mcp_server_initialization(indexed_db: Path):
    """Thin stdio MCP server initializes cleanly when mcp package is installed."""
    from bsl_index.mcp_server import create_mcp_server

    server = create_mcp_server(indexed_db)
    assert server is not None
