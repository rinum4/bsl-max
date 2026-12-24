"""Shared path, hashing, and 1C metadata reference utilities."""

from __future__ import annotations

import hashlib
import posixpath
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Mapping from 1C configuration export directory names to canonical metadata types.
DIR_TO_META_TYPE: dict[str, str] = {
    "Documents": "Document",
    "Catalogs": "Catalog",
    "AccumulationRegisters": "AccumulationRegister",
    "InformationRegisters": "InformationRegister",
    "AccountingRegisters": "AccountingRegister",
    "CalculationRegisters": "CalculationRegister",
    "CommonModules": "CommonModule",
    "DefinedTypes": "DefinedType",
    "EventSubscriptions": "EventSubscription",
    "Constants": "Constant",
    "DataProcessors": "DataProcessor",
    "Reports": "Report",
    "ExchangePlans": "ExchangePlan",
    "BusinessProcesses": "BusinessProcess",
    "Tasks": "Task",
    "ChartsOfAccounts": "ChartOfAccounts",
    "ChartsOfCalculationTypes": "ChartOfCalculationTypes",
    "ChartsOfCharacteristicTypes": "ChartOfCharacteristicTypes",
    "Enums": "Enum",
    "HTTPServices": "HTTPService",
    "WebServices": "WebService",
    "ScheduledJobs": "ScheduledJob",
    "CommonForms": "CommonForm",
    "CommonCommands": "CommonCommand",
    "Subsystems": "Subsystem",
    "CommandGroups": "CommandGroup",
    "CommonAttributes": "CommonAttribute",
    "CommonPictures": "CommonPicture",
    "CommonTemplates": "CommonTemplate",
    "DocumentJournals": "DocumentJournal",
    "DocumentNumerators": "DocumentNumerator",
    "FilterCriteria": "FilterCriterion",
    "FunctionalOptions": "FunctionalOption",
    "FunctionalOptionsParameters": "FunctionalOptionsParameter",
    "IntegrationServices": "IntegrationService",
    "Languages": "Language",
    "Roles": "Role",
    "SessionParameters": "SessionParameter",
    "SettingsStorages": "SettingsStorage",
    "StyleItems": "StyleItem",
    "Styles": "Style",
    "WSReferences": "WSReference",
    "XDTOPackages": "XDTOPackage",
}

# Russian 1C collection names -> canonical English metadata type.
RU_COLLECTION_TO_META_TYPE: dict[str, str] = {
    "документы": "Document",
    "документ": "Document",
    "справочники": "Catalog",
    "справочник": "Catalog",
    "регистрынакопления": "AccumulationRegister",
    "регистрнакопления": "AccumulationRegister",
    "регистрысведений": "InformationRegister",
    "регистрсведений": "InformationRegister",
    "регистрыбухгалтерии": "AccountingRegister",
    "регистрбухгалтерии": "AccountingRegister",
    "регистрырасчета": "CalculationRegister",
    "регистррасчета": "CalculationRegister",
    "константы": "Constant",
    "константа": "Constant",
    "обработки": "DataProcessor",
    "обработка": "DataProcessor",
    "отчеты": "Report",
    "отчет": "Report",
    "планыобмена": "ExchangePlan",
    "планобмена": "ExchangePlan",
    "бизнеспроцессы": "BusinessProcess",
    "бизнеспроцесс": "BusinessProcess",
    "задачи": "Task",
    "задача": "Task",
    "планысчетов": "ChartOfAccounts",
    "планывидовхарактеристик": "ChartOfCharacteristicTypes",
    "планывидоврасчета": "ChartOfCalculationTypes",
    "общиемодули": "CommonModule",
}

REGISTER_META_TYPES = frozenset(
    {
        "AccumulationRegister",
        "InformationRegister",
        "AccountingRegister",
        "CalculationRegister",
    }
)

# XML EventSubscription Event names -> 1C BSL handler names in Russian.
EVENT_XML_TO_BSL: dict[str, str] = {
    "BeforeWrite": "ПередЗаписью",
    "OnWrite": "ПриЗаписи",
    "BeforeDelete": "ПередУдалением",
    "Posting": "ОбработкаПроведения",
    "UndoPosting": "ОбработкаУдаленияПроведения",
    "FillCheckProcessing": "ОбработкаПроверкиЗаполнения",
    "Filling": "ОбработкаЗаполнения",
    "OnCopy": "ПриКопировании",
    "OnSetNewNumber": "ПриУстановкеНовогоНомера",
    "OnSetNewCode": "ПриУстановкеНовогоКода",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_display_path(path_str: str) -> str:
    """Normalize a relative or absolute path to clean POSIX form without '..' or '.' segments."""
    if not path_str:
        return ""
    s = path_str.replace("\\", "/")
    norm = posixpath.normpath(s)
    if norm == ".":
        return ""
    # Strip any leading './'
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def normalize_rel_path(path: Path, root: Path) -> str:
    """Return a clean POSIX-style relative path with forward slashes and no '..' segments."""
    try:
        rel = path.resolve().relative_to(root.resolve())
        return normalize_display_path(rel.as_posix())
    except ValueError:
        return normalize_display_path(path.resolve().as_posix())


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def infer_bsl_owner(rel_path: str) -> tuple[str, str, str]:
    """Infer (owner_ref, module_name, module_kind) from a relative .bsl path.

    Examples:
        CommonModules/ПартионныйУчетСервер/Ext/Module.bsl
            -> ('CommonModule.ПартионныйУчетСервер', 'ПартионныйУчетСервер', 'CommonModule')
        Documents/ЭтапПроизводства2_2/Ext/ObjectModule.bsl
            -> ('Document.ЭтапПроизводства2_2.ObjectModule', 'ЭтапПроизводства2_2', 'ObjectModule')
        Documents/ЭтапПроизводства2_2/Ext/ManagerModule.bsl
            -> ('Document.ЭтапПроизводства2_2.ManagerModule', 'ЭтапПроизводства2_2', 'ManagerModule')
        AccumulationRegisters/СебестоимостьТоваров/Ext/RecordSetModule.bsl
            -> ('AccumulationRegister.СебестоимостьТоваров.RecordSetModule', 'СебестоимостьТоваров', 'RecordSetModule')
        Documents/Foo/Forms/ФормаДокумента/Ext/Form/Module.bsl
            -> ('Document.Foo.Form.ФормаДокумента', 'Foo', 'FormModule')
    """
    parts = rel_path.replace("\\", "/").split("/")
    if not parts:
        return ("Unknown", "Unknown", "Unknown")

    top_dir = parts[0]
    meta_type = DIR_TO_META_TYPE.get(top_dir)
    if not meta_type:
        stem = Path(rel_path).stem
        if top_dir == "Ext":
            return (f"Configuration.{stem}", "Configuration", stem)
        return (rel_path, stem, "OtherModule")

    if len(parts) < 2:
        return (meta_type, meta_type, "OtherModule")

    obj_name = parts[1]
    file_stem = Path(parts[-1]).stem

    if meta_type == "CommonModule":
        return (f"CommonModule.{obj_name}", obj_name, "CommonModule")

    if meta_type == "CommonForm":
        return (f"CommonForm.{obj_name}", obj_name, "FormModule")

    if meta_type == "CommonCommand":
        return (f"CommonCommand.{obj_name}", obj_name, "CommandModule")

    # Form module: <MetaDir>/<Obj>/Forms/<FormName>/Ext/Form/Module.bsl
    if len(parts) >= 4 and parts[2] == "Forms":
        form_name = parts[3]
        return (f"{meta_type}.{obj_name}.Form.{form_name}", obj_name, "FormModule")

    # Command module: <MetaDir>/<Obj>/Commands/<CmdName>/Ext/CommandModule.bsl
    if len(parts) >= 4 and parts[2] == "Commands":
        cmd_name = parts[3]
        return (f"{meta_type}.{obj_name}.Command.{cmd_name}", obj_name, "CommandModule")

    # Ext/ObjectModule.bsl, Ext/ManagerModule.bsl, Ext/RecordSetModule.bsl, Ext/Module.bsl
    if file_stem in ("ObjectModule", "ManagerModule", "RecordSetModule", "ValueManagerModule"):
        return (f"{meta_type}.{obj_name}.{file_stem}", obj_name, file_stem)

    return (f"{meta_type}.{obj_name}.{file_stem}", obj_name, file_stem)


def resolve_ru_module_target(
    raw_target: str,
    prefix_map: Optional[dict[str, str]] = None,
) -> tuple[str, str]:
    """Convert a 1C module/manager string like 'РегистрыНакопления.Foo' or 'ПартионныйУчетСервер'
    into (canonical_module_ref, kind_tag).

    Returns:
        ('AccumulationRegister.Foo.ManagerModule', 'manager_module')
        or ('CommonModule.ПартионныйУчетСервер', 'common_module')
    """
    cleaned = raw_target.strip()
    if "." in cleaned:
        prefix, obj_name = cleaned.split(".", 1)
        if prefix_map and prefix in prefix_map:
            en_type = prefix_map[prefix]
            return (f"{en_type}.{obj_name}.ManagerModule", "manager_module")
        en_type = RU_COLLECTION_TO_META_TYPE.get(prefix.lower())
        if en_type:
            if en_type == "CommonModule":
                return (f"CommonModule.{obj_name}", "common_module")
            return (f"{en_type}.{obj_name}.ManagerModule", "manager_module")
        # Already English like AccumulationRegister.Foo
        if prefix in DIR_TO_META_TYPE.values():
            if prefix == "CommonModule":
                return (f"CommonModule.{obj_name}", "common_module")
            return (f"{prefix}.{obj_name}.ManagerModule", "manager_module")
        return (cleaned, "unknown")
    return (f"CommonModule.{cleaned}", "common_module")


def strip_xml_prefix(type_str: str) -> str:
    """Strip namespace prefix like 'cfg:' from 1C XML type references."""
    s = type_str.strip()
    if ":" in s:
        _, s = s.split(":", 1)
    return s
