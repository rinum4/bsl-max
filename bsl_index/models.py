"""Pydantic models for declarative rules and lightweight dataclasses for parsing results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

from pydantic import BaseModel, Field


class FactoryRule(BaseModel):
    id: str
    pattern: str
    arg_index: int = 0
    resolve_mode: str = "index_collection"
    collection: Optional[str] = None
    target_type: Optional[str] = None
    target_module: str = "ManagerModule"
    supported_prefixes: dict[str, str] = Field(default_factory=dict)
    confidence_literal: float = 0.75
    confidence_map: float = 0.75
    confidence_unresolved: float = 0.35
    gap_reason: str = "unresolved_receiver"


class MechanismMapSource(BaseModel):
    module: Optional[str] = None
    function: Optional[str] = None
    module_glob: Optional[str] = None
    function_glob: Optional[str] = None


class MechanismMapRule(BaseModel):
    id: str
    sources: list[MechanismMapSource] = Field(default_factory=list)
    insert_methods: list[str] = Field(default_factory=lambda: ["Вставить"])
    doc_registration_method: str = "ЗарегистрироватьУчетныеМеханизмы"
    doc_add_methods: list[str] = Field(default_factory=lambda: ["Добавить"])


class ContractRule(BaseModel):
    id: str
    virtual_node: str
    bind_to: Literal["mechanism_module", "document_manager"]
    target_method: str
    kind: Literal["contract_bind", "callback"] = "contract_bind"
    confidence: float = 0.75


class ReflectHelperRule(BaseModel):
    module: str
    method: str
    reg_arg_index: int = 2


class QueryToRegisterRules(BaseModel):
    table_prefix: str = "Таблица"
    add_query_methods: list[str] = Field(
        default_factory=lambda: [
            "ТекстыЗапроса.Добавить",
            "ДобавитьТекстЗапросаФормированияДвижений",
            "ДополнитьЗапросОтраженияДокумента",
            "ДобавитьТекстЗапроса",
        ]
    )
    reflect_helpers: list[ReflectHelperRule] = Field(
        default_factory=lambda: [
            ReflectHelperRule(module="ПроведениеДокументов", method="ОтразитьДвижения", reg_arg_index=2)
        ]
    )
    post_write_hooks: list[str] = Field(default_factory=lambda: ["ПередЗаписью", "ПриЗаписи"])


class RulesConfig(BaseModel):
    version: int = 1
    factory_rules: list[FactoryRule] = Field(default_factory=list)
    mechanism_maps: list[MechanismMapRule] = Field(default_factory=list)
    contracts: list[ContractRule] = Field(default_factory=list)
    query_to_register: QueryToRegisterRules = Field(default_factory=QueryToRegisterRules)


@dataclass(slots=True)
class ParsedSymbol:
    name: str
    sym_kind: str  # 'procedure' | 'function'
    is_export: bool
    directive: Optional[str]
    line_start: int
    line_end: int
    params: str


@dataclass(slots=True)
class ParsedCall:
    symbol_index: int  # index into ParsedBslFile.symbols, or -1 for module body
    call_kind: str
    callee_module: Optional[str]
    callee_method: Optional[str]
    target_arg: Optional[str]
    is_literal: bool
    raw_expr: Optional[str]
    line_no: int


@dataclass(slots=True)
class BslPassResult:
    any_changed: bool = False
    changed_file_ids: set[int] = field(default_factory=set)
    deleted_file_ids: set[int] = field(default_factory=set)
    affected_owner_refs: set[str] = field(default_factory=set)
    needs_full_dispatch: bool = False


@dataclass(slots=True)
class ParsedBslFile:
    rel_path: str
    owner_ref: str
    module_name: str
    module_kind: str
    symbols: list[ParsedSymbol] = field(default_factory=list)
    calls: list[ParsedCall] = field(default_factory=list)


@dataclass(slots=True)
class IndexStats:
    xml_scanned: int = 0
    xml_updated: int = 0
    xml_skipped: int = 0
    bsl_scanned: int = 0
    bsl_updated: int = 0
    bsl_skipped: int = 0
    files_deleted: int = 0
    symbols_total: int = 0
    calls_total: int = 0
    edges_total: int = 0
    gaps_total: int = 0
    elapsed_sec: float = 0.0
