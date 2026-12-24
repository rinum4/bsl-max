"""End-to-end synthetic fixture indexing tests for BSL-004M (CE-BSL-113..144)."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from bsl_index.dependency_graph import get_dependencies, get_dependents
from bsl_index.discovery import (
    get_entity,
    get_index_manifest,
    get_metadata,
    search_entities,
)
from bsl_index.indexer import run_index
from bsl_index.mcp_server import create_mcp_server
from bsl_index.schema import connect_db, init_schema
from bsl_index.source_retrieval import get_source, list_modules, list_symbols

XML_HDR = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses" '
    'xmlns:v8="http://v8.1c.ru/8.1/data/core" '
    'xmlns:xs="http://www.w3.org/2001/XMLSchema" '
    'xmlns:cfg="http://v8.1c.ru/8.1/data/enterprise/current-config">\n'
)
XML_FTR = "\n</MetaDataObject>\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _build_extended_fixture(tmp_path: Path) -> Path:
    """Create a realistic synthetic 1C configuration export covering P0/P1/P2 + edge cases."""
    src = tmp_path / "cfg_src"

    # Configuration.xml
    _write(
        src / "Configuration.xml",
        XML_HDR
        + '<Configuration uuid="aaaa0000-0000-0000-0000-000000000001"><Properties>'
        + "<Name>SynthERP</Name><Version>1.2.3.4</Version><CompatibilityMode>Version8_3_27</CompatibilityMode>"
        + "</Properties></Configuration>"
        + XML_FTR,
    )

    # Catalog with UUID, Synonym != Name, Attributes (primitive, resolved ref, composite, unresolved ref),
    # TabularSection, Form (with module), Command (with module)
    _write(
        src / "Catalogs" / "Номенклатура.xml",
        XML_HDR
        + '<Catalog uuid="11111111-1111-1111-1111-111111111111">'
        + "<Properties><Name>Номенклатура</Name>"
        + "<Synonym><v8:item><v8:lang>ru</v8:lang><v8:content>Товары и услуги</v8:content></v8:item></Synonym>"
        + "</Properties><ChildObjects>"
        + '<Attribute uuid="a1"><Properties><Name>Артикул</Name><Type><v8:Type>xs:string</v8:Type></Type></Properties></Attribute>'
        + '<Attribute uuid="a2"><Properties><Name>Вид</Name><Type><v8:Type>cfg:EnumRef.ТипыНоменклатуры</v8:Type><v8:Type>cfg:CatalogRef.НеизвестныйСправочник</v8:Type></Type></Properties></Attribute>'
        + '<TabularSection uuid="ts1"><Properties><Name>ДопРеквизиты</Name></Properties><ChildObjects>'
        + '<Attribute uuid="tsa1"><Properties><Name>Значение</Name><Type><v8:Type>cfg:EnumRef.ТипыНоменклатуры</v8:Type></Type></Properties></Attribute>'
        + "</ChildObjects></TabularSection>"
        + "<Form>ФормаЭлемента</Form>"
        + "<Command>Подбор</Command>"
        + "</ChildObjects></Catalog>"
        + XML_FTR,
    )
    _write(
        src / "Catalogs" / "Номенклатура" / "Ext" / "ObjectModule.bsl",
        "Процедура ПриЗаписи(Отказ)\n    // Catalog object module\nКонецПроцедуры\n",
    )
    _write(
        src / "Catalogs" / "Номенклатура" / "Ext" / "ManagerModule.bsl",
        "Функция ПолучитьКод() Экспорт\n    Возврат \"001\";\nКонецФункции\n",
    )
    _write(
        src / "Catalogs" / "Номенклатура" / "Forms" / "ФормаЭлемента" / "Ext" / "Form" / "Module.bsl",
        "&НаСервере\nПроцедура ПриСозданииНаСервере(Отказ, СтандартнаяОбработка)\n    // Form proc\nКонецПроцедуры\n",
    )
    _write(
        src / "Catalogs" / "Номенклатура" / "Commands" / "Подбор" / "Ext" / "CommandModule.bsl",
        "Процедура ОбработкаКоманды(ПараметрКоманды, ПараметрыВыполненияКоманды)\n    // Cmd proc\nКонецПроцедуры\n",
    )

    # Enum with multiple values (no UUID on second enum? Let's put UUID on Enum)
    _write(
        src / "Enums" / "ТипыНоменклатуры.xml",
        XML_HDR
        + '<Enum uuid="22222222-2222-2222-2222-222222222222">'
        + "<Properties><Name>ТипыНоменклатуры</Name></Properties><ChildObjects>"
        + '<EnumValue uuid="ev1"><Properties><Name>Товар</Name><Synonym><v8:item><v8:lang>ru</v8:lang><v8:content>Товар</v8:content></v8:item></Synonym></Properties></EnumValue>'
        + '<EnumValue uuid="ev2"><Properties><Name>Услуга</Name></Properties></EnumValue>'
        + '<EnumValue uuid="ev3"><Properties><Name>Работа</Name></Properties></EnumValue>'
        + "</ChildObjects></Enum>"
        + XML_FTR,
    )

    # Report with BSL module
    _write(
        src / "Reports" / "ОстаткиТоваров.xml",
        XML_HDR
        + '<Report uuid="33333333-3333-3333-3333-333333333333">'
        + "<Properties><Name>ОстаткиТоваров</Name></Properties></Report>"
        + XML_FTR,
    )
    _write(
        src / "Reports" / "ОстаткиТоваров" / "Ext" / "ObjectModule.bsl",
        "Процедура ПриКомпоновкеРезультата(ДокументРезультат, ДанныеРасшифровки, СтандартнаяОбработка)\n    // Report module\nКонецПроцедуры\n",
    )

    # DataProcessor with BSL module and NO UUID (CE-BSL-119)
    _write(
        src / "DataProcessors" / "ЗагрузкаДанных.xml",
        XML_HDR
        + "<DataProcessor><Properties><Name>ЗагрузкаДанных</Name></Properties></DataProcessor>"
        + XML_FTR,
    )
    _write(
        src / "DataProcessors" / "ЗагрузкаДанных" / "Ext" / "ObjectModule.bsl",
        "Процедура ВыполнитьЗагрузку() Экспорт\n    // DataProcessor module\nКонецПроцедуры\n",
    )

    # ChartOfCharacteristicTypes with type descriptor (CE-BSL-117)
    _write(
        src / "ChartsOfCharacteristicTypes" / "ВидыСубконто.xml",
        XML_HDR
        + '<ChartOfCharacteristicTypes uuid="44444444-4444-4444-4444-444444444444">'
        + "<Properties><Name>ВидыСубконто</Name>"
        + "<Type><v8:Type>xs:string</v8:Type><v8:Type>cfg:CatalogRef.Номенклатура</v8:Type></Type>"
        + "</Properties></ChartOfCharacteristicTypes>"
        + XML_FTR,
    )

    # Subsystem with Content references (CE-BSL-129)
    _write(
        src / "Subsystems" / "Продажи.xml",
        XML_HDR
        + '<Subsystem uuid="55555555-5555-5555-5555-555555555555">'
        + "<Properties><Name>Продажи</Name>"
        + "<Content><Item>Catalog.Номенклатура</Item><Item>Report.ОстаткиТоваров</Item></Content>"
        + "</Properties></Subsystem>"
        + XML_FTR,
    )

    # ScheduledJob with MethodName (P1)
    _write(
        src / "ScheduledJobs" / "ОбновлениеИндекса.xml",
        XML_HDR
        + '<ScheduledJob uuid="66666666-6666-6666-6666-666666666666">'
        + "<Properties><Name>ОбновлениеИндекса</Name>"
        + "<MethodName>CommonModule.ФоновыеЗадания.Обновить</MethodName>"
        + "</Properties></ScheduledJob>"
        + XML_FTR,
    )

    # P2 M0-only Role (CE-BSL-144)
    _write(
        src / "Roles" / "ПолныеПрава.xml",
        XML_HDR
        + '<Role uuid="77777777-7777-7777-7777-777777777777"><Properties><Name>ПолныеПрава</Name></Properties></Role>'
        + XML_FTR,
    )

    # Malformed XML (CE-BSL-130)
    _write(
        src / "Catalogs" / "БитыйСправочник.xml",
        "<MetaDataObject><Catalog><Properties><Name>БитыйСправочник",
    )

    # Existing Document + AccumulationRegister to preserve M4 mechanisms (CE-BSL-138)
    _write(
        src / "Documents" / "ТестДок.xml",
        XML_HDR
        + '<Document uuid="88888888-8888-8888-8888-888888888888"><Properties><Name>ТестДок</Name>'
        + "<Posting>Allow</Posting>"
        + "<RegisterRecords><Item>AccumulationRegister.Остатки</Item></RegisterRecords>"
        + "</Properties></Document>"
        + XML_FTR,
    )
    _write(
        src / "AccumulationRegisters" / "Остатки.xml",
        XML_HDR
        + '<AccumulationRegister uuid="99999999-9999-9999-9999-999999999999">'
        + "<Properties><Name>Остатки</Name><RegisterType>Balance</RegisterType></Properties>"
        + "</AccumulationRegister>"
        + XML_FTR,
    )

    return src


def test_end_to_end_fixture_indexing_and_extended_metadata(tmp_path: Path) -> None:
    """Covers CE-BSL-113..138, CE-BSL-140, CE-BSL-141, CE-BSL-143, CE-BSL-144."""
    src = _build_extended_fixture(tmp_path)
    db_path = tmp_path / "ext_index.sqlite"

    # CE-BSL-140: Full indexing run via existing entry point
    run_index(src, db_path)

    conn = connect_db(db_path, readonly=True)
    try:
        # CE-BSL-143: New fixture build has idx_edges_dst_ref
        idx_row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND tbl_name='edges' AND name='idx_edges_dst_ref'"
        ).fetchone()
        assert idx_row is not None

        # CE-BSL-113, 118, 120, 121, 122, 123: Catalog structure, UUID, synonym != name, composite types
        cat = get_metadata(conn, "Catalog", "Номенклатура")
        assert cat["status"] == "FOUND"
        assert cat["uuid"] == "11111111-1111-1111-1111-111111111111"
        assert cat["entity"]["name"] == "Номенклатура"
        assert cat["metadata"]["extra"]["synonym"] == "Товары и услуги"
        attrs = cat["metadata"]["attributes"]
        assert len(attrs) == 2
        vid_attr = next(a for a in attrs if a["name"] == "Вид")
        assert len(vid_attr["type_descriptors"]) == 2  # Composite type preserved (CE-BSL-123)
        ts_list = cat["metadata"]["tabular_sections"]
        assert len(ts_list) == 1
        assert ts_list[0]["owner_scoped_ref"] == "Catalog.Номенклатура.TabularSection.ДопРеквизиты"

        # CE-BSL-133: Bounded metadata collection truncation
        cat_lim = get_metadata(conn, "Catalog", "Номенклатура", collection_limit=1)
        assert cat_lim["collection_bounds"]["attributes"]["truncated"] is True
        assert cat_lim["collection_bounds"]["attributes"]["returned_count"] == 1

        # CE-BSL-114: Enum values
        enm = get_metadata(conn, "Enum", "ТипыНоменклатуры")
        assert enm["status"] == "FOUND"
        assert len(enm["metadata"]["enum_values"]) == 3

        # CE-BSL-115: Report module ownership
        rep_mods = list_modules(conn, obj_type="Report")
        assert rep_mods["status"] == "FOUND"
        assert rep_mods["items"][0]["module_local_ref"] == "Report.ОстаткиТоваров.ObjectModule"

        # CE-BSL-116 & CE-BSL-119 & CE-BSL-135: DataProcessor module + missing UUID + VERIFIED_MATCH source
        dp = get_metadata(conn, "DataProcessor", "ЗагрузкаДанных")
        assert dp["status"] == "FOUND"
        assert dp["uuid"] == "UNKNOWN"
        assert dp["field_status"]["uuid"] == "UNKNOWN"
        dp_src = get_source(
            conn,
            source_root=src,
            module_ref="DataProcessor.ЗагрузкаДанных.ObjectModule",
            mode="MODULE_LINE_RANGE",
            start_line=1,
            end_line=5,
        )
        assert dp_src["source_integrity"]["status"] == "VERIFIED_MATCH"

        # CE-BSL-117: ChartOfCharacteristicTypes type descriptor
        cct = get_metadata(conn, "ChartOfCharacteristicTypes", "ВидыСубконто")
        assert cct["status"] == "FOUND"
        assert len(cct["metadata"]["characteristic_type"]) == 2

        # CE-BSL-124 & CE-BSL-125: Resolved & unresolved attribute type references
        cat_deps = get_dependencies(conn, "Catalog.Номенклатура", "metadata_object", relation_types=["type_reference"])
        assert cat_deps["status"] == "FOUND"
        targets = {r["target"]["node_local_ref"]: r["target"]["resolution_status"] for r in cat_deps["relationships"]}
        assert targets["Enum.ТипыНоменклатуры"] == "RESOLVED"
        assert targets["Catalog.НеизвестныйСправочник"] == "UNRESOLVED"

        # CE-BSL-126 & CE-BSL-127: Form ownership + form module procedure symbol
        form_deps = get_dependencies(conn, "Catalog.Номенклатура", "metadata_object", relation_types=["contains_form"])
        assert form_deps["status"] == "FOUND"
        assert any(r["target"]["node_local_ref"] == "Catalog.Номенклатура.Form.ФормаЭлемента" for r in form_deps["relationships"])
        form_syms = list_symbols(conn, "Catalog.Номенклатура.Form.ФормаЭлемента")
        assert form_syms["status"] == "FOUND"
        assert form_syms["items"][0]["symbol_name"] == "ПриСозданииНаСервере"

        # CE-BSL-128: Command module binding
        cmd_mods = list_modules(conn, module_type="CommandModule")
        assert cmd_mods["status"] == "FOUND"
        assert cmd_mods["items"][0]["module_local_ref"] == "Catalog.Номенклатура.Command.Подбор"

        # CE-BSL-129, 136, 137: Subsystem contains object (forward & reverse preserving original direction)
        sub_fwd = get_dependencies(conn, "Subsystem.Продажи", "metadata_object", relation_types=["subsystem_contains"])
        assert sub_fwd["status"] == "FOUND"
        assert {r["target"]["node_local_ref"] for r in sub_fwd["relationships"]} == {"Catalog.Номенклатура", "Report.ОстаткиТоваров"}
        sub_rev = get_dependents(conn, "Catalog.Номенклатура", "metadata_object", relation_types=["subsystem_contains"])
        assert sub_rev["status"] == "FOUND"
        assert sub_rev["relationships"][0]["source"]["node_local_ref"] == "Subsystem.Продажи"
        assert sub_rev["relationships"][0]["original_direction"] == "SOURCE_TO_TARGET"
        assert sub_rev["relationships"][0]["lookup_direction"] == "REVERSE"

        # CE-BSL-130: Malformed XML produces explicit extraction_status
        bad = get_metadata(conn, "Catalog", "БитыйСправочник")
        assert bad["status"] == "FOUND"
        assert bad["field_status"]["extraction_status"] == "MALFORMED_XML"

        # CE-BSL-131 & CE-BSL-132: Missing object & unsupported metadata type
        assert get_entity(conn, "Catalog", "Несуществует")["status"] == "NOT_FOUND_IN_INDEX"
        assert get_entity(conn, "UnknownMetaType", "X")["status"] == "UNSUPPORTED_METADATA_TYPE"

        # CE-BSL-134: Entity search finds extended metadata type
        srch = search_entities(conn, query="Номенклатура", obj_type="Catalog")
        assert srch["count"] == 1
        assert srch["items"][0]["entity_ref"] == "Catalog.Номенклатура"

        # CE-BSL-138: Existing Document/Register mechanism preserved
        doc = get_metadata(conn, "Document", "ТестДок")
        assert doc["status"] == "FOUND"
        assert doc["metadata"]["register_records"] == ["AccumulationRegister.Остатки"]

        # CE-BSL-144: M0-only Role does not claim M1-M3 coverage
        manifest = get_index_manifest(conn)
        role_cov = manifest["coverage"]["implementation_coverage_model"]["Role"]
        assert role_cov["M0_INVENTORY"] == "SUPPORTED"
        assert role_cov["M1_STRUCTURE"] == "NOT_SUPPORTED"
        assert role_cov["M3_RELATIONSHIPS"] == "NOT_SUPPORTED"
    finally:
        conn.close()

    # CE-BSL-141: MCP inventory remains exactly 16 tools
    server = create_mcp_server(db_path, source_root=src)

    async def _tool_count() -> int:
        if hasattr(server, "list_tools"):
            return len(await server.list_tools())
        return len(server._tool_manager.list_tools())

    assert asyncio.run(_tool_count()) == 16


def test_legacy_db_coverage_not_overstated(tmp_path: Path) -> None:
    """Covers CE-BSL-139: legacy DB without new types does not claim they are present."""
    db_path = tmp_path / "legacy.sqlite"
    conn = connect_db(db_path, readonly=False)
    init_schema(conn)
    conn.execute("INSERT INTO metadata_objects(obj_type, name, xml_path) VALUES('Document', 'Doc1', 'Documents/Doc1.xml')")
    conn.commit()
    conn.close()

    conn = connect_db(db_path, readonly=True)
    try:
        manifest = get_index_manifest(conn)
        assert manifest["legacy_index"] is True
        assert manifest["coverage"]["present_metadata_types"] == ["Document"]
        assert "Catalog" in manifest["coverage"]["supported_metadata_types"]
        assert "Catalog" not in manifest["coverage"]["present_metadata_types"]
    finally:
        conn.close()
