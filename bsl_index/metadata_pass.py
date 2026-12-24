"""Pass 1: Streaming XML Metadata Pass with incremental sha256 + mtime tracking (BSL-004M extended)."""

from __future__ import annotations

import json
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from bsl_index.identity import UNKNOWN
from bsl_index.models import IndexStats
from bsl_index.utils import (
    normalize_rel_path,
    sha256_file,
    strip_xml_prefix,
    utc_now_iso,
)

MAX_EXTRA_COLLECTION_ITEMS = 500

# All 43 top-level 1C configuration metadata directories -> (dir_name, obj_type, file_kind)
METADATA_DIRS: list[tuple[str, str, str]] = [
    ("Documents", "Document", "xml:Document"),
    ("AccumulationRegisters", "AccumulationRegister", "xml:AccumulationRegister"),
    ("InformationRegisters", "InformationRegister", "xml:InformationRegister"),
    ("AccountingRegisters", "AccountingRegister", "xml:AccountingRegister"),
    ("CalculationRegisters", "CalculationRegister", "xml:CalculationRegister"),
    ("DefinedTypes", "DefinedType", "xml:DefinedType"),
    ("EventSubscriptions", "EventSubscription", "xml:EventSubscription"),
    ("CommonModules", "CommonModule", "xml:CommonModule"),
    # P0 structural coverage
    ("Catalogs", "Catalog", "xml:Catalog"),
    ("Enums", "Enum", "xml:Enum"),
    ("Reports", "Report", "xml:Report"),
    ("DataProcessors", "DataProcessor", "xml:DataProcessor"),
    ("ChartsOfCharacteristicTypes", "ChartOfCharacteristicTypes", "xml:ChartOfCharacteristicTypes"),
    # P1 structural/inventory coverage
    ("Subsystems", "Subsystem", "xml:Subsystem"),
    ("ChartsOfAccounts", "ChartOfAccounts", "xml:ChartOfAccounts"),
    ("ChartsOfCalculationTypes", "ChartOfCalculationTypes", "xml:ChartOfCalculationTypes"),
    ("BusinessProcesses", "BusinessProcess", "xml:BusinessProcess"),
    ("Tasks", "Task", "xml:Task"),
    ("ScheduledJobs", "ScheduledJob", "xml:ScheduledJob"),
    ("CommonForms", "CommonForm", "xml:CommonForm"),
    ("CommonCommands", "CommonCommand", "xml:CommonCommand"),
    # P2 broad M0 inventory coverage
    ("Constants", "Constant", "xml:Constant"),
    ("ExchangePlans", "ExchangePlan", "xml:ExchangePlan"),
    ("Roles", "Role", "xml:Role"),
    ("HTTPServices", "HTTPService", "xml:HTTPService"),
    ("WebServices", "WebService", "xml:WebService"),
    ("CommandGroups", "CommandGroup", "xml:CommandGroup"),
    ("CommonAttributes", "CommonAttribute", "xml:CommonAttribute"),
    ("CommonPictures", "CommonPicture", "xml:CommonPicture"),
    ("CommonTemplates", "CommonTemplate", "xml:CommonTemplate"),
    ("DocumentJournals", "DocumentJournal", "xml:DocumentJournal"),
    ("DocumentNumerators", "DocumentNumerator", "xml:DocumentNumerator"),
    ("FilterCriteria", "FilterCriterion", "xml:FilterCriterion"),
    ("FunctionalOptions", "FunctionalOption", "xml:FunctionalOption"),
    ("FunctionalOptionsParameters", "FunctionalOptionsParameter", "xml:FunctionalOptionsParameter"),
    ("IntegrationServices", "IntegrationService", "xml:IntegrationService"),
    ("Languages", "Language", "xml:Language"),
    ("SessionParameters", "SessionParameter", "xml:SessionParameter"),
    ("SettingsStorages", "SettingsStorage", "xml:SettingsStorage"),
    ("StyleItems", "StyleItem", "xml:StyleItem"),
    ("Styles", "Style", "xml:Style"),
    ("WSReferences", "WSReference", "xml:WSReference"),
    ("XDTOPackages", "XDTOPackage", "xml:XDTOPackage"),
]

_P0_P1_STRUCTURAL_TYPES = frozenset({
    "Catalog",
    "Enum",
    "Report",
    "DataProcessor",
    "ChartOfCharacteristicTypes",
    "Subsystem",
    "ChartOfAccounts",
    "ChartOfCalculationTypes",
    "BusinessProcess",
    "Task",
    "ScheduledJob",
    "CommonForm",
    "CommonCommand",
    "ExchangePlan",
})

_EXISTING_SPECIALIZED_TYPES = frozenset({
    "Document",
    "AccumulationRegister",
    "InformationRegister",
    "AccountingRegister",
    "CalculationRegister",
    "DefinedType",
    "EventSubscription",
    "CommonModule",
})

_PRIMITIVE_TYPE_PREFIXES = ("xs:", "v8:")
_PRIMITIVE_LOCAL_NAMES = frozenset({"string", "decimal", "boolean", "dateTime", "date", "time", "UUID", "ValueStorage", "TypeDescription"})

_METADATA_REF_PREFIX_MAP: dict[str, str] = {
    "CatalogRef": "Catalog",
    "DocumentRef": "Document",
    "EnumRef": "Enum",
    "ChartOfCharacteristicTypesRef": "ChartOfCharacteristicTypes",
    "ChartOfAccountsRef": "ChartOfAccounts",
    "ChartOfCalculationTypesRef": "ChartOfCalculationTypes",
    "BusinessProcessRef": "BusinessProcess",
    "TaskRef": "Task",
    "ExchangePlanRef": "ExchangePlan",
    "DefinedType": "DefinedType",
}


def build_coverage_model() -> dict[str, dict[str, str]]:
    """Explicit M0-M4 implementation coverage model per supported metadata type."""
    model: dict[str, dict[str, str]] = {}
    for _, obj_type, _ in METADATA_DIRS:
        if obj_type == "Document":
            model[obj_type] = {
                "M0_INVENTORY": "SUPPORTED",
                "M1_STRUCTURE": "PARTIALLY_SUPPORTED",
                "M2_SOURCE_BINDING": "SUPPORTED",
                "M3_RELATIONSHIPS": "SUPPORTED",
                "M4_FUNCTIONAL_SEMANTICS": "SUPPORTED",
            }
        elif obj_type in ("AccumulationRegister", "InformationRegister", "AccountingRegister", "CalculationRegister"):
            model[obj_type] = {
                "M0_INVENTORY": "SUPPORTED",
                "M1_STRUCTURE": "PARTIALLY_SUPPORTED",
                "M2_SOURCE_BINDING": "SUPPORTED",
                "M3_RELATIONSHIPS": "SUPPORTED",
                "M4_FUNCTIONAL_SEMANTICS": "PARTIALLY_SUPPORTED",
            }
        elif obj_type in ("CommonModule", "DefinedType", "EventSubscription"):
            model[obj_type] = {
                "M0_INVENTORY": "SUPPORTED",
                "M1_STRUCTURE": "SUPPORTED" if obj_type != "CommonModule" else "PARTIALLY_SUPPORTED",
                "M2_SOURCE_BINDING": "SUPPORTED" if obj_type == "CommonModule" else "NOT_APPLICABLE",
                "M3_RELATIONSHIPS": "SUPPORTED",
                "M4_FUNCTIONAL_SEMANTICS": "PARTIALLY_SUPPORTED",
            }
        elif obj_type in ("Catalog", "Enum", "Report", "DataProcessor", "ChartOfCharacteristicTypes"):
            model[obj_type] = {
                "M0_INVENTORY": "SUPPORTED",
                "M1_STRUCTURE": "SUPPORTED",
                "M2_SOURCE_BINDING": "SUPPORTED" if obj_type != "Enum" else "NOT_APPLICABLE",
                "M3_RELATIONSHIPS": "SUPPORTED" if obj_type != "Enum" else "PARTIALLY_SUPPORTED",
                "M4_FUNCTIONAL_SEMANTICS": "NOT_SUPPORTED",
            }
        elif obj_type in ("Subsystem", "ScheduledJob", "CommonForm", "CommonCommand"):
            model[obj_type] = {
                "M0_INVENTORY": "SUPPORTED",
                "M1_STRUCTURE": "PARTIALLY_SUPPORTED",
                "M2_SOURCE_BINDING": "SUPPORTED" if obj_type in ("CommonForm", "CommonCommand") else "NOT_APPLICABLE",
                "M3_RELATIONSHIPS": "SUPPORTED" if obj_type in ("Subsystem", "ScheduledJob") else "PARTIALLY_SUPPORTED",
                "M4_FUNCTIONAL_SEMANTICS": "NOT_SUPPORTED",
            }
        elif obj_type in ("ChartOfAccounts", "ChartOfCalculationTypes", "BusinessProcess", "Task", "ExchangePlan"):
            model[obj_type] = {
                "M0_INVENTORY": "SUPPORTED",
                "M1_STRUCTURE": "PARTIALLY_SUPPORTED",
                "M2_SOURCE_BINDING": "SUPPORTED",
                "M3_RELATIONSHIPS": "PARTIALLY_SUPPORTED",
                "M4_FUNCTIONAL_SEMANTICS": "NOT_SUPPORTED",
            }
        else:
            model[obj_type] = {
                "M0_INVENTORY": "SUPPORTED",
                "M1_STRUCTURE": "NOT_SUPPORTED",
                "M2_SOURCE_BINDING": "NOT_ASSESSED",
                "M3_RELATIONSHIPS": "NOT_SUPPORTED",
                "M4_FUNCTIONAL_SEMANTICS": "NOT_SUPPORTED",
            }
    return model


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _classify_type_descriptor(raw_text: str) -> dict[str, Any]:
    """Preserve raw 1C XML type text and classify without fabricating resolved targets."""
    raw = (raw_text or "").strip()
    stripped = strip_xml_prefix(raw)
    if raw.startswith(_PRIMITIVE_TYPE_PREFIXES) or stripped in _PRIMITIVE_LOCAL_NAMES:
        return {"raw": raw, "category": "PRIMITIVE", "target_ref": None}
    if stripped.startswith("DefinedType."):
        return {"raw": raw, "category": "DEFINED_TYPE", "target_ref": stripped}
    if "." in stripped:
        prefix, name = stripped.split(".", 1)
        target_type = _METADATA_REF_PREFIX_MAP.get(prefix)
        if target_type:
            return {"raw": raw, "category": "METADATA_REF", "target_ref": f"{target_type}.{name}"}
        return {"raw": raw, "category": "UNRESOLVED_REF", "target_ref": stripped}
    return {"raw": raw, "category": "UNRESOLVED_REF", "target_ref": stripped if stripped else None}


def _extract_root_uuid(elem: ET.Element) -> str:
    val = elem.attrib.get("uuid") or elem.attrib.get("UUID")
    return val.strip() if val and val.strip() else UNKNOWN


def parse_document_xml(xml_path: Path, src_root: Path) -> dict[str, Any]:
    """Stream-parse Documents/<Doc>.xml using ET.iterparse."""
    name = xml_path.stem
    uuid = UNKNOWN
    posting: str | None = None
    write_mode: str | None = None
    register_records: list[tuple[str, str]] = []
    attributes: list[str] = []
    tabular_sections: list[str] = []

    stack: list[str] = []
    in_doc_props = False
    in_reg_records = False
    current_child_kind: str | None = None  # 'Attribute' | 'TabularSection'
    in_child_props = False

    for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = _local_tag(elem.tag)
        if event == "start":
            stack.append(tag)
            depth = len(stack)
            if depth == 2 and tag == "Document":
                uuid = _extract_root_uuid(elem)
            elif depth == 3 and stack[1] == "Document" and tag == "Properties":
                in_doc_props = True
            elif in_doc_props and depth == 4 and tag == "RegisterRecords":
                in_reg_records = True
            elif depth == 4 and stack[2] == "ChildObjects" and tag in ("Attribute", "TabularSection"):
                current_child_kind = tag
            elif current_child_kind and depth == 5 and tag == "Properties":
                in_child_props = True
        else:
            depth = len(stack)
            if in_doc_props:
                if depth == 4:
                    text = (elem.text or "").strip()
                    if tag == "Name" and text:
                        name = text
                    elif tag == "Posting" and text:
                        posting = text
                    elif tag == "RegisterRecordsWritingOnPost" and text:
                        write_mode = text
                    elif tag == "RegisterRecords":
                        in_reg_records = False
                elif in_reg_records and depth == 5 and tag == "Item":
                    ref = (elem.text or "").strip()
                    if "." in ref:
                        reg_type, reg_name = ref.split(".", 1)
                        register_records.append((reg_type, reg_name))
                elif depth == 3 and tag == "Properties":
                    in_doc_props = False
            elif in_child_props and depth == 6 and tag == "Name":
                text = (elem.text or "").strip()
                if text:
                    if current_child_kind == "Attribute":
                        attributes.append(text)
                    elif current_child_kind == "TabularSection":
                        tabular_sections.append(text)
            elif current_child_kind and depth == 5 and tag == "Properties":
                in_child_props = False
            elif depth == 4 and tag == current_child_kind:
                current_child_kind = None

            if depth >= 4:
                elem.clear()
            stack.pop()

    ext_dir = xml_path.parent / name / "Ext"
    return {
        "obj_type": "Document",
        "name": name,
        "posting": posting,
        "write_mode": write_mode,
        "has_manager_module": int((ext_dir / "ManagerModule.bsl").is_file()),
        "has_object_module": int((ext_dir / "ObjectModule.bsl").is_file()),
        "has_recordset_module": 0,
        "register_records": register_records,
        "extra": {
            "uuid": uuid,
            "attributes": attributes,
            "tabular_sections": tabular_sections,
        },
    }


def parse_register_xml(xml_path: Path, obj_type: str) -> dict[str, Any]:
    """Stream-parse AccumulationRegister / InformationRegister / etc. XML."""
    name = xml_path.stem
    uuid = UNKNOWN
    write_mode: str | None = None
    register_type: str | None = None
    periodicity: str | None = None

    stack: list[str] = []
    in_props = False

    for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = _local_tag(elem.tag)
        if event == "start":
            stack.append(tag)
            if len(stack) == 2 and tag == obj_type:
                uuid = _extract_root_uuid(elem)
            elif len(stack) == 3 and tag == "Properties":
                in_props = True
        else:
            depth = len(stack)
            if in_props:
                if depth == 4:
                    text = (elem.text or "").strip()
                    if tag == "Name" and text:
                        name = text
                    elif tag == "WriteMode" and text:
                        write_mode = text
                    elif tag == "RegisterType" and text:
                        register_type = text
                    elif tag == "InformationRegisterPeriodicity" and text:
                        periodicity = text
                elif depth == 3 and tag == "Properties":
                    in_props = False
            if depth >= 4:
                elem.clear()
            stack.pop()

    ext_dir = xml_path.parent / name / "Ext"
    extra: dict[str, Any] = {"uuid": uuid}
    if register_type:
        extra["register_type"] = register_type
    if periodicity:
        extra["periodicity"] = periodicity

    return {
        "obj_type": obj_type,
        "name": name,
        "posting": None,
        "write_mode": write_mode,
        "has_manager_module": int((ext_dir / "ManagerModule.bsl").is_file()),
        "has_object_module": 0,
        "has_recordset_module": int((ext_dir / "RecordSetModule.bsl").is_file()),
        "extra": extra,
    }


def parse_common_module_xml(xml_path: Path) -> dict[str, Any]:
    """Stream-parse CommonModules/<Mod>.xml."""
    name = xml_path.stem
    uuid = UNKNOWN
    flags: dict[str, Any] = {}

    stack: list[str] = []
    in_props = False
    for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = _local_tag(elem.tag)
        if event == "start":
            stack.append(tag)
            if len(stack) == 2 and tag == "CommonModule":
                uuid = _extract_root_uuid(elem)
            elif len(stack) == 3 and tag == "Properties":
                in_props = True
        else:
            depth = len(stack)
            if in_props:
                if depth == 4:
                    text = (elem.text or "").strip()
                    if tag == "Name" and text:
                        name = text
                    elif tag in (
                        "Global",
                        "Server",
                        "ClientManagedApplication",
                        "ServerCall",
                        "Privileged",
                        "ExternalConnection",
                    ):
                        flags[tag] = text.lower() == "true"
                elif depth == 3 and tag == "Properties":
                    in_props = False
            if depth >= 4:
                elem.clear()
            stack.pop()

    flags["uuid"] = uuid
    ext_dir = xml_path.parent / name / "Ext"
    return {
        "obj_type": "CommonModule",
        "name": name,
        "posting": None,
        "write_mode": None,
        "has_manager_module": int((ext_dir / "Module.bsl").is_file()),
        "has_object_module": 0,
        "has_recordset_module": 0,
        "extra": flags,
    }


def parse_defined_type_xml(xml_path: Path) -> dict[str, Any]:
    """Stream-parse DefinedTypes/<DT>.xml -> reverse index members."""
    name = xml_path.stem
    uuid = UNKNOWN
    members: list[tuple[str, str]] = []

    stack: list[str] = []
    in_props = False
    in_type = False

    for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = _local_tag(elem.tag)
        if event == "start":
            stack.append(tag)
            depth = len(stack)
            if depth == 2 and tag == "DefinedType":
                uuid = _extract_root_uuid(elem)
            elif depth == 3 and tag == "Properties":
                in_props = True
            elif in_props and depth == 4 and tag == "Type":
                in_type = True
        else:
            depth = len(stack)
            if in_props:
                if depth == 4 and tag == "Name":
                    text = (elem.text or "").strip()
                    if text:
                        name = text
                elif in_type and depth == 5 and tag in ("Type", "TypeSet"):
                    raw = strip_xml_prefix(elem.text or "")
                    if raw:
                        if "." in raw:
                            m_type, m_name = raw.split(".", 1)
                            members.append((m_type, m_name))
                        else:
                            members.append((raw, "*"))
                elif depth == 4 and tag == "Type":
                    in_type = False
                elif depth == 3 and tag == "Properties":
                    in_props = False
            if depth >= 4:
                elem.clear()
            stack.pop()

    return {
        "obj_type": "DefinedType",
        "name": name,
        "uuid": uuid,
        "members": members,
    }


def _find_xml_tag_line(xml_path: Path, tag_substr: str = "<Handler>") -> int:
    try:
        with xml_path.open("r", encoding="utf-8-sig", errors="replace") as f:
            for idx, line in enumerate(f, 1):
                if tag_substr in line:
                    return idx
    except OSError:
        return 0
    return 1


def parse_event_subscription_xml(xml_path: Path) -> dict[str, Any]:
    """Stream-parse EventSubscriptions/<Sub>.xml -> Event, Source(s), Handler."""
    name = xml_path.stem
    uuid = UNKNOWN
    event_name = ""
    handler_raw = ""
    sources: list[tuple[str, str]] = []

    stack: list[str] = []
    in_props = False
    in_source = False

    for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = _local_tag(elem.tag)
        if event == "start":
            stack.append(tag)
            depth = len(stack)
            if depth == 2 and tag == "EventSubscription":
                uuid = _extract_root_uuid(elem)
            elif depth == 3 and tag == "Properties":
                in_props = True
            elif in_props and depth == 4 and tag == "Source":
                in_source = True
        else:
            depth = len(stack)
            if in_props:
                if depth == 4:
                    text = (elem.text or "").strip()
                    if tag == "Name" and text:
                        name = text
                    elif tag == "Event" and text:
                        event_name = text
                    elif tag == "Handler" and text:
                        handler_raw = text
                    elif tag == "Source":
                        in_source = False
                elif in_source and depth == 5 and tag in ("Type", "TypeSet"):
                    raw = strip_xml_prefix(elem.text or "")
                    if not raw:
                        pass
                    elif raw.startswith("DefinedType."):
                        sources.append(("defined_type", raw.split(".", 1)[1]))
                    elif "." in raw:
                        sources.append(("direct", raw))
                    else:
                        sources.append(("base_object", raw))
                elif depth == 3 and tag == "Properties":
                    in_props = False
            if depth >= 4:
                elem.clear()
            stack.pop()

    handler_module = ""
    handler_method = ""
    if handler_raw:
        parts = handler_raw.split(".")
        if len(parts) >= 3 and parts[0] == "CommonModule":
            handler_module = parts[1]
            handler_method = parts[2]
        elif len(parts) == 2:
            handler_module, handler_method = parts
        else:
            handler_module = handler_raw

    line_no = _find_xml_tag_line(xml_path, "<Handler>")
    return {
        "obj_type": "EventSubscription",
        "name": name,
        "uuid": uuid,
        "event_name": event_name,
        "handler_module": handler_module,
        "handler_method": handler_method,
        "sources": sources,
        "line_no": line_no,
    }


def parse_generic_metadata_xml(xml_path: Path, obj_type: str) -> dict[str, Any]:
    """Shared streaming XML extractor for M0 inventory (all types) and M1/M2/M3 structure (P0/P1 types).

    Returns explicit extraction_status='MALFORMED_XML' on ParseError instead of fabricating empty structure.
    """
    name = xml_path.stem
    uuid = UNKNOWN
    synonym: str | None = None
    method_name: str | None = None
    characteristic_types: list[dict[str, Any]] = []
    subsystem_content: list[str] = []
    attributes: list[dict[str, Any]] = []
    tabular_sections: list[dict[str, Any]] = []
    enum_values: list[dict[str, Any]] = []
    forms: list[str] = []
    commands: list[str] = []
    deep_parse = obj_type in _P0_P1_STRUCTURAL_TYPES

    try:
        stack: list[str] = []
        in_props = False
        in_synonym_item = False
        in_root_type = False
        in_content = False
        current_child_kind: str | None = None
        current_child_props = False
        current_attr_name: str | None = None
        current_attr_types: list[dict[str, Any]] = []
        current_attr_in_type = False
        current_ts_name: str | None = None
        current_ts_attrs: list[dict[str, Any]] = []
        in_ts_attr = False
        in_ts_attr_props = False
        in_ts_attr_type = False
        ts_attr_name: str | None = None
        ts_attr_types: list[dict[str, Any]] = []
        current_ev_name: str | None = None
        current_ev_synonym: str | None = None
        in_ev_syn_item = False

        for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
            tag = _local_tag(elem.tag)
            if event == "start":
                stack.append(tag)
                depth = len(stack)
                if depth == 2 and tag == obj_type:
                    uuid = _extract_root_uuid(elem)
                elif depth == 3 and tag == "Properties":
                    in_props = True
                elif in_props and depth == 4 and tag == "Type":
                    in_root_type = True
                elif in_props and depth == 4 and tag == "Content":
                    in_content = True
                elif in_props and depth == 5 and tag == "item" and stack[3] == "Synonym":
                    in_synonym_item = True
                elif deep_parse and depth == 4 and stack[2] == "ChildObjects":
                    if tag in ("Attribute", "TabularSection", "EnumValue", "Form", "Command"):
                        current_child_kind = tag
                        current_attr_name = None
                        current_attr_types = []
                        current_ts_name = None
                        current_ts_attrs = []
                        current_ev_name = None
                        current_ev_synonym = None
                elif current_child_kind and depth == 5 and tag == "Properties":
                    current_child_props = True
                elif current_child_kind == "Attribute" and current_child_props and depth == 6 and tag == "Type":
                    current_attr_in_type = True
                elif current_child_kind == "EnumValue" and current_child_props and depth == 7 and tag == "item" and stack[5] == "Synonym":
                    in_ev_syn_item = True
                elif current_child_kind == "TabularSection" and depth == 6 and stack[4] == "ChildObjects" and tag == "Attribute":
                    in_ts_attr = True
                    ts_attr_name = None
                    ts_attr_types = []
                elif in_ts_attr and depth == 7 and tag == "Properties":
                    in_ts_attr_props = True
                elif in_ts_attr_props and depth == 8 and tag == "Type":
                    in_ts_attr_type = True
            else:
                depth = len(stack)
                if in_props:
                    if depth == 4:
                        text = (elem.text or "").strip()
                        if tag == "Name" and text:
                            name = text
                        elif tag == "MethodName" and text:
                            method_name = text
                        elif tag == "Type":
                            in_root_type = False
                        elif tag == "Content":
                            in_content = False
                    elif in_root_type and depth == 5 and tag in ("Type", "TypeSet") and deep_parse:
                        text = (elem.text or "").strip()
                        if text and len(characteristic_types) < MAX_EXTRA_COLLECTION_ITEMS:
                            characteristic_types.append(_classify_type_descriptor(text))
                    elif in_content and depth == 5 and tag == "Item" and deep_parse:
                        text = (elem.text or "").strip()
                        if text and len(subsystem_content) < MAX_EXTRA_COLLECTION_ITEMS:
                            subsystem_content.append(text)
                    elif in_synonym_item and depth == 6 and tag == "content":
                        text = (elem.text or "").strip()
                        if text and synonym is None:
                            synonym = text
                    elif depth == 5 and tag == "item":
                        in_synonym_item = False
                    elif depth == 3 and tag == "Properties":
                        in_props = False
                elif current_child_kind:
                    if current_child_kind == "Attribute":
                        if current_child_props and depth == 6 and tag == "Name":
                            text = (elem.text or "").strip()
                            if text:
                                current_attr_name = text
                        elif current_attr_in_type and depth == 7 and tag in ("Type", "TypeSet"):
                            text = (elem.text or "").strip()
                            if text:
                                current_attr_types.append(_classify_type_descriptor(text))
                        elif depth == 6 and tag == "Type":
                            current_attr_in_type = False
                        elif depth == 5 and tag == "Properties":
                            current_child_props = False
                        elif depth == 4 and tag == "Attribute":
                            if current_attr_name and len(attributes) < MAX_EXTRA_COLLECTION_ITEMS:
                                attributes.append({
                                    "name": current_attr_name,
                                    "owner_scoped_ref": f"{obj_type}.{name}.Attribute.{current_attr_name}",
                                    "type_descriptors": current_attr_types,
                                })
                            current_child_kind = None
                    elif current_child_kind == "TabularSection":
                        if current_child_props and depth == 6 and tag == "Name":
                            text = (elem.text or "").strip()
                            if text:
                                current_ts_name = text
                        elif in_ts_attr_props and depth == 8 and tag == "Name":
                            text = (elem.text or "").strip()
                            if text:
                                ts_attr_name = text
                        elif in_ts_attr_type and depth == 9 and tag in ("Type", "TypeSet"):
                            text = (elem.text or "").strip()
                            if text:
                                ts_attr_types.append(_classify_type_descriptor(text))
                        elif depth == 8 and tag == "Type":
                            in_ts_attr_type = False
                        elif depth == 7 and tag == "Properties":
                            in_ts_attr_props = False
                        elif depth == 6 and tag == "Attribute" and in_ts_attr:
                            if ts_attr_name and len(current_ts_attrs) < MAX_EXTRA_COLLECTION_ITEMS:
                                current_ts_attrs.append({
                                    "name": ts_attr_name,
                                    "owner_scoped_ref": f"{obj_type}.{name}.TabularSection.{current_ts_name or '?'}.Attribute.{ts_attr_name}",
                                    "type_descriptors": ts_attr_types,
                                })
                            in_ts_attr = False
                        elif depth == 5 and tag == "Properties":
                            current_child_props = False
                        elif depth == 4 and tag == "TabularSection":
                            if current_ts_name and len(tabular_sections) < MAX_EXTRA_COLLECTION_ITEMS:
                                tabular_sections.append({
                                    "name": current_ts_name,
                                    "owner_scoped_ref": f"{obj_type}.{name}.TabularSection.{current_ts_name}",
                                    "attributes": current_ts_attrs,
                                })
                            current_child_kind = None
                    elif current_child_kind == "EnumValue":
                        if current_child_props and depth == 6 and tag == "Name":
                            text = (elem.text or "").strip()
                            if text:
                                current_ev_name = text
                        elif in_ev_syn_item and depth == 8 and tag == "content":
                            text = (elem.text or "").strip()
                            if text and current_ev_synonym is None:
                                current_ev_synonym = text
                        elif depth == 7 and tag == "item":
                            in_ev_syn_item = False
                        elif depth == 5 and tag == "Properties":
                            current_child_props = False
                        elif depth == 4 and tag == "EnumValue":
                            if current_ev_name and len(enum_values) < MAX_EXTRA_COLLECTION_ITEMS:
                                enum_values.append({
                                    "name": current_ev_name,
                                    "owner_scoped_ref": f"{obj_type}.{name}.EnumValue.{current_ev_name}",
                                    "synonym": current_ev_synonym,
                                })
                            current_child_kind = None
                    elif current_child_kind == "Form":
                        if depth == 4 and tag == "Form":
                            text = (elem.text or "").strip()
                            if text and len(forms) < MAX_EXTRA_COLLECTION_ITEMS:
                                forms.append(text)
                            current_child_kind = None
                    elif current_child_kind == "Command":
                        if depth == 4 and tag == "Command":
                            text = (elem.text or "").strip()
                            if text and len(commands) < MAX_EXTRA_COLLECTION_ITEMS:
                                commands.append(text)
                            current_child_kind = None
                if depth >= 4:
                    elem.clear()
                stack.pop()
    except ET.ParseError as exc:
        return {
            "obj_type": obj_type,
            "name": name,
            "has_manager_module": 0,
            "has_object_module": 0,
            "has_recordset_module": 0,
            "extra": {
                "uuid": UNKNOWN,
                "extraction_status": "MALFORMED_XML",
                "extraction_error": str(exc),
            },
            "structural_edges": [],
        }

    obj_dir = xml_path.parent / name
    ext_dir = obj_dir / "Ext"
    has_obj_mod = int((ext_dir / "ObjectModule.bsl").is_file())
    has_mgr_mod = int((ext_dir / "ManagerModule.bsl").is_file())
    has_rs_mod = int((ext_dir / "RecordSetModule.bsl").is_file())
    if obj_type == "CommonForm" and (ext_dir / "Form" / "Module.bsl").is_file():
        has_mgr_mod = 1
    if obj_type == "CommonCommand" and (ext_dir / "CommandModule.bsl").is_file():
        has_mgr_mod = 1

    extra: dict[str, Any] = {
        "uuid": uuid,
        "extraction_status": "OK",
    }
    if synonym:
        extra["synonym"] = synonym
    if method_name:
        extra["method_name"] = method_name
    if characteristic_types:
        extra["characteristic_type"] = characteristic_types
    if subsystem_content:
        extra["content"] = subsystem_content
    if attributes:
        extra["attributes"] = attributes
    if tabular_sections:
        extra["tabular_sections"] = tabular_sections
    if enum_values:
        extra["enum_values"] = enum_values

    form_items: list[dict[str, Any]] = []
    for fm in forms:
        form_mod = obj_dir / "Forms" / fm / "Ext" / "Form" / "Module.bsl"
        form_items.append({
            "name": fm,
            "owner_scoped_ref": f"{obj_type}.{name}.Form.{fm}",
            "has_module": form_mod.is_file(),
        })
    if form_items:
        extra["forms"] = form_items

    cmd_items: list[dict[str, Any]] = []
    for cm in commands:
        cmd_mod = obj_dir / "Commands" / cm / "Ext" / "CommandModule.bsl"
        cmd_items.append({
            "name": cm,
            "owner_scoped_ref": f"{obj_type}.{name}.Command.{cm}",
            "has_module": cmd_mod.is_file(),
        })
    if cmd_items:
        extra["commands"] = cmd_items

    # Structural M3 edges (source -> target, preserving original direction and provenance)
    src_ref = f"{obj_type}.{name}"
    structural_edges: list[tuple[str, str, str, float, str, str]] = []
    for attr in attributes:
        for td in attr["type_descriptors"]:
            if td["category"] in ("METADATA_REF", "DEFINED_TYPE", "UNRESOLVED_REF") and td["target_ref"]:
                conf = 1.0 if td["category"] in ("METADATA_REF", "DEFINED_TYPE") else 0.5
                structural_edges.append((src_ref, td["target_ref"], "type_reference", conf, "xml_type_ref", f"Attribute {attr['name']}: {td['raw']}"))
    for ts in tabular_sections:
        for attr in ts["attributes"]:
            for td in attr["type_descriptors"]:
                if td["category"] in ("METADATA_REF", "DEFINED_TYPE", "UNRESOLVED_REF") and td["target_ref"]:
                    conf = 1.0 if td["category"] in ("METADATA_REF", "DEFINED_TYPE") else 0.5
                    structural_edges.append((src_ref, td["target_ref"], "type_reference", conf, "xml_type_ref", f"TabularSection {ts['name']}.{attr['name']}: {td['raw']}"))
    for td in characteristic_types:
        if td["category"] in ("METADATA_REF", "DEFINED_TYPE", "UNRESOLVED_REF") and td["target_ref"]:
            conf = 1.0 if td["category"] in ("METADATA_REF", "DEFINED_TYPE") else 0.5
            structural_edges.append((src_ref, td["target_ref"], "type_reference", conf, "xml_type_ref", f"CharacteristicType: {td['raw']}"))
    for fm in form_items:
        structural_edges.append((src_ref, fm["owner_scoped_ref"], "contains_form", 1.0, "xml_contains_form", f"Form {fm['name']}"))
    for cm in cmd_items:
        structural_edges.append((src_ref, cm["owner_scoped_ref"], "contains_command", 1.0, "xml_contains_command", f"Command {cm['name']}"))
    for ref in subsystem_content:
        structural_edges.append((src_ref, ref, "subsystem_contains", 1.0, "xml_subsystem_content", f"Subsystem content {ref}"))
    if method_name:
        structural_edges.append((src_ref, method_name, "handler_reference", 1.0, "xml_scheduled_job_handler", f"ScheduledJob MethodName={method_name}"))

    return {
        "obj_type": obj_type,
        "name": name,
        "has_manager_module": has_mgr_mod,
        "has_object_module": has_obj_mod,
        "has_recordset_module": has_rs_mod,
        "extra": extra,
        "structural_edges": structural_edges,
    }


def _expand_defined_type(
    dt_name: str,
    dt_map: dict[str, list[tuple[str, str]]],
    visited: set[str] | None = None,
) -> list[tuple[str, str]]:
    """Transitively expand a DefinedType into concrete (member_type, member_name) pairs."""
    if visited is None:
        visited = set()
    if dt_name in visited:
        return []
    visited.add(dt_name)
    out: list[tuple[str, str]] = []
    for m_type, m_name in dt_map.get(dt_name, []):
        if m_type == "DefinedType":
            out.extend(_expand_defined_type(m_name, dt_map, visited))
        else:
            out.append((m_type, m_name))
    return out


def rebuild_subscriptions_table(conn: sqlite3.Connection) -> None:
    """Resolve subscription_sources + defined_type_members -> subscriptions table."""
    dt_map: dict[str, list[tuple[str, str]]] = {}
    for row in conn.execute("SELECT defined_type, member_type, member_name FROM defined_type_members"):
        dt_map.setdefault(row["defined_type"], []).append((row["member_type"], row["member_name"]))

    conn.execute("DELETE FROM subscriptions")
    rows_to_insert: list[tuple[Any, ...]] = []

    for src in conn.execute(
        """
        SELECT name, event_name, raw_source, raw_kind, handler_module, handler_method, xml_path, line_no
        FROM subscription_sources
        """
    ):
        raw_kind = src["raw_kind"]
        raw_source = src["raw_source"]
        if raw_kind == "defined_type":
            members = _expand_defined_type(raw_source, dt_map)
            if members:
                seen_members: set[tuple[str, str]] = set()
                for m_type, m_name in members:
                    if (m_type, m_name) in seen_members:
                        continue
                    seen_members.add((m_type, m_name))
                    concrete = m_type if m_name == "*" else f"{m_type}.{m_name}"
                    rows_to_insert.append(
                        (
                            src["name"],
                            src["event_name"],
                            "defined_type",
                            concrete,
                            raw_source,
                            src["handler_module"],
                            src["handler_method"],
                            src["xml_path"],
                            src["line_no"],
                        )
                    )
            else:
                rows_to_insert.append(
                    (
                        src["name"],
                        src["event_name"],
                        "defined_type",
                        f"DefinedType.{raw_source}",
                        raw_source,
                        src["handler_module"],
                        src["handler_method"],
                        src["xml_path"],
                        src["line_no"],
                    )
                )
        else:
            rows_to_insert.append(
                (
                    src["name"],
                    src["event_name"],
                    raw_kind,
                    raw_source,
                    None,
                    src["handler_module"],
                    src["handler_method"],
                    src["xml_path"],
                    src["line_no"],
                )
            )

    conn.executemany(
        """
        INSERT INTO subscriptions(
            name, event_name, source_kind, source_type, via_defined_type,
            handler_module, handler_method, xml_path, line_no
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows_to_insert,
    )


def run_metadata_pass(
    conn: sqlite3.Connection,
    src_root: Path,
    stats: IndexStats,
) -> bool:
    """Run incremental Metadata Pass over top-level metadata XML files."""
    existing_xml: dict[str, tuple[int, str, float, int]] = {}
    for row in conn.execute("SELECT id, path, sha256, mtime, size_bytes FROM files WHERE kind LIKE 'xml:%'"):
        existing_xml[row["path"]] = (row["id"], row["sha256"], row["mtime"], row["size_bytes"])

    seen_paths: set[str] = set()
    any_changed = False
    subs_or_dt_changed = False
    now_iso = utc_now_iso()

    for dir_name, obj_type, file_kind in METADATA_DIRS:
        meta_dir = src_root / dir_name
        if not meta_dir.is_dir():
            continue

        for entry in meta_dir.iterdir():
            if not entry.is_file() or entry.suffix.lower() != ".xml":
                continue

            stats.xml_scanned += 1
            rel_path = normalize_rel_path(entry, src_root)
            seen_paths.add(rel_path)

            st = entry.stat()
            mtime = st.st_mtime
            size_bytes = st.st_size

            prev = existing_xml.get(rel_path)
            if prev is not None and prev[2] == mtime and prev[3] == size_bytes:
                stats.xml_skipped += 1
                continue

            file_hash = sha256_file(entry)
            if prev is not None and prev[1] == file_hash:
                conn.execute(
                    "UPDATE files SET mtime = ?, size_bytes = ?, updated_at = ? WHERE id = ?",
                    (mtime, size_bytes, now_iso, prev[0]),
                )
                stats.xml_skipped += 1
                continue

            any_changed = True
            stats.xml_updated += 1

            conn.execute(
                """
                INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    sha256 = excluded.sha256,
                    mtime = excluded.mtime,
                    kind = excluded.kind,
                    size_bytes = excluded.size_bytes,
                    updated_at = excluded.updated_at
                """,
                (rel_path, file_hash, mtime, file_kind, size_bytes, now_iso),
            )
            xml_fid_row = conn.execute("SELECT id FROM files WHERE path = ?", (rel_path,)).fetchone()
            xml_file_id = int(xml_fid_row["id"]) if xml_fid_row else None

            if obj_type == "Document":
                parsed = parse_document_xml(entry, src_root)
                conn.execute("DELETE FROM metadata_objects WHERE xml_path = ?", (rel_path,))
                conn.execute("DELETE FROM register_records WHERE doc_name = ?", (parsed["name"],))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO metadata_objects(
                        obj_type, name, xml_path, posting, write_mode,
                        has_manager_module, has_object_module, has_recordset_module, extra_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["obj_type"],
                        parsed["name"],
                        rel_path,
                        parsed["posting"],
                        parsed["write_mode"],
                        parsed["has_manager_module"],
                        parsed["has_object_module"],
                        parsed["has_recordset_module"],
                        json.dumps(parsed["extra"], ensure_ascii=False),
                    ),
                )
                if parsed["register_records"]:
                    conn.executemany(
                        "INSERT OR IGNORE INTO register_records(doc_name, reg_type, reg_name) VALUES (?, ?, ?)",
                        [(parsed["name"], rt, rn) for rt, rn in parsed["register_records"]],
                    )

            elif obj_type in (
                "AccumulationRegister",
                "InformationRegister",
                "AccountingRegister",
                "CalculationRegister",
            ):
                parsed = parse_register_xml(entry, obj_type)
                conn.execute("DELETE FROM metadata_objects WHERE xml_path = ?", (rel_path,))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO metadata_objects(
                        obj_type, name, xml_path, posting, write_mode,
                        has_manager_module, has_object_module, has_recordset_module, extra_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["obj_type"],
                        parsed["name"],
                        rel_path,
                        parsed["posting"],
                        parsed["write_mode"],
                        parsed["has_manager_module"],
                        parsed["has_object_module"],
                        parsed["has_recordset_module"],
                        json.dumps(parsed["extra"], ensure_ascii=False),
                    ),
                )

            elif obj_type == "CommonModule":
                parsed = parse_common_module_xml(entry)
                conn.execute("DELETE FROM metadata_objects WHERE xml_path = ?", (rel_path,))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO metadata_objects(
                        obj_type, name, xml_path, posting, write_mode,
                        has_manager_module, has_object_module, has_recordset_module, extra_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["obj_type"],
                        parsed["name"],
                        rel_path,
                        None,
                        None,
                        parsed["has_manager_module"],
                        0,
                        0,
                        json.dumps(parsed["extra"], ensure_ascii=False),
                    ),
                )

            elif obj_type == "DefinedType":
                subs_or_dt_changed = True
                parsed = parse_defined_type_xml(entry)
                conn.execute("DELETE FROM metadata_objects WHERE xml_path = ?", (rel_path,))
                conn.execute("DELETE FROM defined_type_members WHERE xml_path = ?", (rel_path,))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO metadata_objects(obj_type, name, xml_path, extra_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    ("DefinedType", parsed["name"], rel_path, json.dumps({"uuid": parsed["uuid"]}, ensure_ascii=False)),
                )
                if parsed["members"]:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO defined_type_members(defined_type, member_type, member_name, xml_path)
                        VALUES (?, ?, ?, ?)
                        """,
                        [(parsed["name"], mt, mn, rel_path) for mt, mn in parsed["members"]],
                    )

            elif obj_type == "EventSubscription":
                subs_or_dt_changed = True
                parsed = parse_event_subscription_xml(entry)
                conn.execute("DELETE FROM metadata_objects WHERE xml_path = ?", (rel_path,))
                conn.execute("DELETE FROM subscription_sources WHERE xml_path = ?", (rel_path,))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO metadata_objects(obj_type, name, xml_path, extra_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    ("EventSubscription", parsed["name"], rel_path, json.dumps({"uuid": parsed["uuid"]}, ensure_ascii=False)),
                )
                if parsed["sources"]:
                    conn.executemany(
                        """
                        INSERT INTO subscription_sources(
                            name, event_name, raw_source, raw_kind,
                            handler_module, handler_method, xml_path, line_no
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                parsed["name"],
                                parsed["event_name"],
                                raw_src,
                                raw_kind,
                                parsed["handler_module"],
                                parsed["handler_method"],
                                rel_path,
                                parsed["line_no"],
                            )
                            for raw_kind, raw_src in parsed["sources"]
                        ],
                    )

            else:
                # Shared generic M0/M1/M2/M3 extraction for all extended metadata types
                parsed = parse_generic_metadata_xml(entry, obj_type)
                conn.execute("DELETE FROM metadata_objects WHERE xml_path = ?", (rel_path,))
                if xml_file_id is not None:
                    conn.execute(
                        "DELETE FROM edges WHERE file_id = ? AND kind IN ('type_reference', 'contains_form', 'contains_command', 'subsystem_contains', 'handler_reference')",
                        (xml_file_id,),
                    )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO metadata_objects(
                        obj_type, name, xml_path, posting, write_mode,
                        has_manager_module, has_object_module, has_recordset_module, extra_json
                    ) VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?)
                    """,
                    (
                        parsed["obj_type"],
                        parsed["name"],
                        rel_path,
                        parsed["has_manager_module"],
                        parsed["has_object_module"],
                        parsed["has_recordset_module"],
                        json.dumps(parsed["extra"], ensure_ascii=False),
                    ),
                )
                if parsed["structural_edges"] and xml_file_id is not None:
                    conn.executemany(
                        """
                        INSERT INTO edges(
                            src_symbol_id, src_ref, dst_ref, kind, confidence,
                            rule_id, file_id, line_no, evidence_note
                        ) VALUES (NULL, ?, ?, ?, ?, ?, ?, 0, ?)
                        """,
                        [
                            (s_ref, d_ref, e_kind, conf, rule_id, xml_file_id, note)
                            for s_ref, d_ref, e_kind, conf, rule_id, note in parsed["structural_edges"]
                        ],
                    )

    # Handle deleted XML files
    deleted_paths = set(existing_xml.keys()) - seen_paths
    if deleted_paths:
        any_changed = True
        for del_path in deleted_paths:
            stats.files_deleted += 1
            file_id = existing_xml[del_path][0]
            row = conn.execute(
                "SELECT obj_type, name FROM metadata_objects WHERE xml_path = ?",
                (del_path,),
            ).fetchone()
            if row:
                if row["obj_type"] == "Document":
                    conn.execute("DELETE FROM register_records WHERE doc_name = ?", (row["name"],))
                elif row["obj_type"] in ("DefinedType", "EventSubscription"):
                    subs_or_dt_changed = True
            conn.execute("DELETE FROM metadata_objects WHERE xml_path = ?", (del_path,))
            conn.execute("DELETE FROM defined_type_members WHERE xml_path = ?", (del_path,))
            conn.execute("DELETE FROM subscription_sources WHERE xml_path = ?", (del_path,))
            conn.execute("DELETE FROM files WHERE id = ?", (file_id,))

    if subs_or_dt_changed:
        rebuild_subscriptions_table(conn)

    conn.commit()
    return any_changed
