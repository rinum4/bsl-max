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
    """Thin stdio MCP server initializes cleanly and passes healthcheck + real stdio handshake."""
    import subprocess
    import sys

    from bsl_index.mcp_server import create_mcp_server, mcp_healthcheck

    server = create_mcp_server(indexed_db)
    assert server is not None

    hc = mcp_healthcheck(indexed_db)
    assert hc["ok"] is True
    assert hc["db_ok"] is True
    assert hc["mcp_sdk_ok"] is True

    # Real subprocess stdio JSON-RPC initialize + tools/list + tools/call smoke test
    for mode in ("auto", "direct"):
        proc = subprocess.Popen(
            [sys.executable, "-m", "bsl_index", "mcp", "--db", str(indexed_db), "--stdio-mode", mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None
        reqs = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "0.1"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "bsl_trace_posting",
                    "arguments": {
                        "doc": "ЭтапПроизводства2_2",
                        "reg": "МатериалыИРаботыВПроизводстве",
                        "xml_diff": True,
                        "evidence_refs_only": True,
                    },
                },
            },
        ]
        def _send(msg: dict) -> None:
            proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
            proc.stdin.flush()

        def _recv() -> dict:
            line = proc.stdout.readline()
            assert line, f"EOF on stdout (mode={mode})"
            return json.loads(line.decode("utf-8"))

        _send(reqs[0])
        resp1 = _recv()
        assert resp1["id"] == 1 and "result" in resp1

        _send(reqs[1])
        _send(reqs[2])
        resp2 = _recv()
        assert resp2["id"] == 2
        tool_names = {t["name"] for t in resp2["result"]["tools"]}
        assert {"bsl_trace_posting", "bsl_lifecycle", "bsl_gaps"} <= tool_names

        _send(reqs[3])
        resp3 = _recv()
        assert resp3["id"] == 3
        call_text = resp3["result"]["content"][0]["text"]
        assert "МатериалыИРаботыВПроизводстве" in call_text
        assert ".." not in call_text

        proc.stdin.close()
        _out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, f"mode={mode} stderr={err.decode('utf-8', errors='replace')}"


def test_xml_diff_and_path_normalization(tmp_path: Path):
    """XML RegisterRecords vs graph diff detects missing/extra registers and normalizes '..' paths."""
    from bsl_index.utils import normalize_display_path

    assert normalize_display_path(r"Documents\Telebot1CTZ\..\ЭтапПроизводства2_2\Ext\ObjectModule.bsl") == (
        "Documents/ЭтапПроизводства2_2/Ext/ObjectModule.bsl"
    )

    src_copy = tmp_path / "src"
    shutil.copytree(FIXTURES_ERP_MINI, src_copy)
    # Add a read-only check on МатериалыИРаботыВПроизводстве inside ПартионныйУчетСервер
    part_bsl = src_copy / "CommonModules" / "ПартионныйУчетСервер" / "Ext" / "Module.bsl"
    part_bsl.write_text(
        part_bsl.read_text(encoding="utf-8")
        + "\nПроцедура ПроверкаСостояния(Движения)\n"
        + "    Если Движения.МатериалыИРаботыВПроизводстве.Количество() = 0 И Движения.МатериалыИРаботыВПроизводстве.Записывать Тогда\n"
        + "        Возврат;\n"
        + "    КонецЕсли;\n"
        + "КонецПроцедуры\n",
        encoding="utf-8",
    )
    # Add a query key for an extra register NOT in XML RegisterRecords
    mgr_bsl = src_copy / "Documents" / "ЭтапПроизводства2_2" / "Ext" / "ManagerModule.bsl"
    mgr_bsl.write_text(
        mgr_bsl.read_text(encoding="utf-8")
        + "\nПроцедура ТекстЗапросаРеестр(ТекстыЗапроса)\n"
        + '    ТекстыЗапроса.Добавить("ВЫБРАТЬ 1", "ТаблицаРеестрДокументов");\n'
        + "КонецПроцедуры\n",
        encoding="utf-8",
    )

    db_path = tmp_path / "diff.sqlite"
    run_index(src_copy, db_path, workers=1)

    conn = connect_db(db_path, readonly=True)
    try:
        # 1. Read-only check in ПартионныйУчетСервер MUST NOT create a movement_load edge for МатериалыИРаботыВПроизводстве
        tp_mat = trace_posting(conn, doc_name="ЭтапПроизводства2_2", reg_name="МатериалыИРаботыВПроизводстве")
        assert not any(
            c["stage"] == "movement_load" and "ПартионныйУчетСервер" in c["src"] for c in tp_mat["chain"]
        )
        assert not any(
            c["stage"] == "mechanism_bind" and "ПартионныйУчетСервер" in c["dst"] for c in tp_mat["chain"]
        )
        assert any(
            rc["kind"] == "read_only_check" and "ПартионныйУчетСервер" in rc["src"]
            for rc in tp_mat["diagnostics"]["read_only_checks"]
        )

        # 2. XML diff detects ЗаданияКРасчетуСебестоимости (in XML, no direct edge) and РеестрДокументов (outside XML)
        tp_all = trace_posting(conn, doc_name="ЭтапПроизводства2_2", include_xml_diff=True)
        xd = tp_all["xml_diff"]
        assert xd is not None
        assert xd["xml_total"] == 3
        no_dir_regs = {
            item["register"]
            for bucket in xd["in_xml_no_direct"].values()
            for item in bucket
        }
        assert "InformationRegister.ЗаданияКРасчетуСебестоимости" in no_dir_regs
        outside_regs = {item["register"] for item in xd["in_graph_outside_xml"]}
        assert any("РеестрДокументов" in r for r in outside_regs)
    finally:
        conn.close()

