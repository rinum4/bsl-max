"""Fast single-pass BSL skeleton, call, factory, and query-flow extractor.

Avoids storing module bodies in SQLite and skips multiline query/comment noise
while preserving exact line numbers and intra-procedural string/module tracking.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from bsl_index.models import ParsedBslFile, ParsedCall, ParsedSymbol, RulesConfig
from bsl_index.utils import (
    DIR_TO_META_TYPE,
    RU_COLLECTION_TO_META_TYPE,
    infer_bsl_owner,
    resolve_ru_module_target,
)

# Identifiers in 1C BSL (Cyrillic + Latin + digits + underscore)
_ID = r"[А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*"

RE_DIRECTIVE = re.compile(
    r"^\s*&(НаСервереБезКонтекста|НаКлиентеНаСервереБезКонтекста|НаКлиентеНаСервере|"
    r"НаСервере|НаКлиенте|AtServerNoContext|AtClientAtServerNoContext|AtClientAtServer|"
    r"AtServer|AtClient|Перед|После|Вместо|ИзменениеИКонтроль)\b",
    re.IGNORECASE,
)

RE_PROC_START = re.compile(
    rf"^\s*(Процедура|Функция|Procedure|Function)\s+({_ID})\s*\(",
    re.IGNORECASE,
)

RE_PROC_END = re.compile(
    r"^\s*(КонецПроцедуры|КонецФункции|EndProcedure|EndFunction)\b",
    re.IGNORECASE,
)

RE_EXPORT_TAIL = re.compile(r"\)\s*(Экспорт|Export)\b", re.IGNORECASE)

# Simple local assignment: VarName = <expr>
RE_ASSIGN = re.compile(rf"^\s*({_ID})\s*=\s*(.+)$")

# Dotted call: Obj.Method( or Collection.Obj.Method(
RE_DOTTED_CALL = re.compile(rf"\b({_ID}(?:\.{_ID}){{1,2}})\s*\(")

# Bare call: Method(
RE_BARE_CALL = re.compile(rf"(?<![.\w])({_ID})\s*\(")

# Collection bracket indexing: Документы[expr](.Method)?
RE_BRACKET_INDEX = re.compile(
    r"\b(Документы|РегистрыНакопления|РегистрыСведений|РегистрыБухгалтерии|РегистрыРасчета|"
    r"Справочники|Обработки|Отчеты|Движения|ТаблицыДляДвижений)\s*\[([^\]]+)\](?:\.([А-Яа-яЁёA-Za-z_][А-Яа-яЁёA-Za-z0-9_]*))?",
    re.IGNORECASE,
)

# Direct movement dot access: mutators vs read-only state/property checks
RE_MOVEMENT_DOT = re.compile(
    rf"\bДвижения\.({_ID})\.(Загрузить|Добавить|Записать|Очистить|Записывать|Количество|Проверить|Прочитать)\b",
    re.IGNORECASE,
)

_MOVEMENT_READ_ONLY_METHODS = frozenset({"количество", "проверить", "прочитать"})
_MOVEMENT_MUTATOR_METHODS = frozenset({"загрузить", "добавить", "записать", "очистить"})

# Property bag access: ДополнительныеСвойства / ДопПараметры
RE_PROP_BAG = re.compile(
    rf"\b(ДополнительныеСвойства|ДопПараметры)\.(Вставить|Свойство|{_ID})\s*(?:\(([^)]*)\))?",
    re.IGNORECASE,
)

# Metadata register reference in mechanism params: Метаданные.РегистрыНакопления.X
RE_META_REG_REF = re.compile(
    rf"\bМетаданные\.(РегистрыНакопления|РегистрыСведений|РегистрыБухгалтерии|РегистрыРасчета)\.({_ID})\b",
    re.IGNORECASE,
)

# Dynamic eval/execute
RE_DYNAMIC_EVAL = re.compile(r"(?<![.\w])(Вычислить|Выполнить|Eval|Execute)\s*\(", re.IGNORECASE)

# String literal tokenizer for simple string concatenation evaluation
RE_STR_LIT = re.compile(r'^"((?:""|[^"])*)"$')

# Statement boundary keywords that terminate a header / block line even without ';'
RE_BLOCK_END_KW = re.compile(
    r"\b(Тогда|Цикл|Иначе|Попытка|Исключение|КонецЕсли|КонецЦикла|КонецПопытки|"
    r"Then|Do|Else|Try|Except|EndIf|EndDo|EndTry)\s*$",
    re.IGNORECASE,
)

# Common local variable/collection method names to skip as noisy module calls when receiver is unknown
_NOISY_RECEIVERS = frozenset(
    {
        "новый",
        "массив",
        "структура",
        "соответствие",
        "таблицазначений",
        "списокзначений",
        "запрос",
        "результат",
        "результатзапроса",
        "выборка",
        "строка",
        "строкатаблицы",
        "текстзапроса",
        "массивтекстовзапроса",
        "текстызапроса",
        "параметры",
        "свойства",
        "отбор",
        "колонки",
        "элементы",
        "форма",
        "объект",
        "этотобъект",
        "метаданные",
        "перечисления",
        "предопределенноезначение",
        "типзнч",
    }
)

_BSL_KEYWORDS = frozenset(
    {
        "если",
        "иначеесли",
        "иначе",
        "тогда",
        "конецесли",
        "для",
        "каждого",
        "из",
        "по",
        "цикл",
        "конеццикла",
        "пока",
        "возврат",
        "прервать",
        "продолжить",
        "перейти",
        "попытка",
        "исключение",
        "конецпопытки",
        "вызватьисключение",
        "новый",
        "выполнить",
        "вычислить",
        "не",
        "и",
        "или",
        "истина",
        "ложь",
        "неопределено",
        "null",
        "if",
        "elsif",
        "else",
        "then",
        "endif",
        "for",
        "each",
        "in",
        "to",
        "do",
        "enddo",
        "while",
        "return",
        "break",
        "continue",
        "try",
        "except",
        "endtry",
        "raise",
        "new",
        "not",
        "and",
        "or",
        "true",
        "false",
        "undefined",
        "тип",
        "типзнч",
        "значениезаполнено",
        "стрнайти",
        "стрзаменить",
        "стрсоединить",
        "стрразделить",
        "сокрлп",
        "врег",
        "нрег",
        "пустаястрока",
        "нстр",
    }
)

_META_REG_DIR_TO_EN = {
    "регистрынакопления": "AccumulationRegister",
    "регистрысведений": "InformationRegister",
    "регистрыбухгалтерии": "AccountingRegister",
    "регистрырасчета": "CalculationRegister",
}


def _extract_balanced_args(text: str, open_paren_idx: int) -> str:
    """Extract content inside balanced parentheses starting at open_paren_idx."""
    depth = 0
    in_str = False
    i = open_paren_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    i += 2
                    continue
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return text[open_paren_idx + 1 : i]
        i += 1
    return text[open_paren_idx + 1 :]


def _split_top_level_args(args_str: str) -> list[str]:
    """Split comma-separated BSL arguments respecting quotes and nested parens/brackets."""
    parts: list[str] = []
    buf: list[str] = []
    depth_p = 0
    depth_b = 0
    in_str = False
    i = 0
    n = len(args_str)
    while i < n:
        ch = args_str[i]
        if in_str:
            buf.append(ch)
            if ch == '"':
                if i + 1 < n and args_str[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_str = False
        else:
            if ch == '"':
                in_str = True
                buf.append(ch)
            elif ch == "(":
                depth_p += 1
                buf.append(ch)
            elif ch == ")":
                depth_p = max(0, depth_p - 1)
                buf.append(ch)
            elif ch == "[":
                depth_b += 1
                buf.append(ch)
            elif ch == "]":
                depth_b = max(0, depth_b - 1)
                buf.append(ch)
            elif ch == "," and depth_p == 0 and depth_b == 0:
                parts.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail or parts:
        parts.append(tail)
    return parts


def _eval_string_expr(expr: str, local_strings: dict[str, str]) -> Optional[str]:
    """Evaluate a pure string literal or '+' concatenation of literals and local string vars.

    Returns None if any part is not statically resolvable (never guesses).
    """
    expr = expr.strip()
    if not expr:
        return None

    # Split on '+' outside quotes
    tokens: list[str] = []
    buf: list[str] = []
    in_str = False
    depth = 0
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_str:
            buf.append(ch)
            if ch == '"':
                if i + 1 < n and expr[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_str = False
        else:
            if ch == '"':
                in_str = True
                buf.append(ch)
            elif ch in "([":
                depth += 1
                buf.append(ch)
            elif ch in ")]":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "+" and depth == 0:
                tokens.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        i += 1
    tokens.append("".join(buf).strip())

    result_parts: list[str] = []
    for tok in tokens:
        if not tok:
            return None
        m = RE_STR_LIT.match(tok)
        if m:
            result_parts.append(m.group(1).replace('""', '"'))
            continue
        # Strip outer parens if simple
        if tok.startswith("(") and tok.endswith(")"):
            inner = _eval_string_expr(tok[1:-1], local_strings)
            if inner is None:
                return None
            result_parts.append(inner)
            continue
        low = tok.lower()
        if low in local_strings:
            result_parts.append(local_strings[low])
            continue
        return None
    return "".join(result_parts)


def _strip_line_comments_and_multiline_strings(lines: list[str]) -> list[tuple[int, str]]:
    """Return list of (line_no, code_without_comments) skipping multiline string interiors."""
    out: list[tuple[int, str]] = []
    in_ml_string = False

    for line_no, raw_line in enumerate(lines, 1):
        stripped = raw_line.strip()
        if not stripped:
            continue

        if in_ml_string:
            if stripped.startswith("//"):
                continue
            if stripped.startswith("|"):
                # Scan for closing quote
                i = raw_line.find("|") + 1
                n = len(raw_line)
                closed_at = -1
                while i < n:
                    if raw_line[i] == '"':
                        if i + 1 < n and raw_line[i + 1] == '"':
                            i += 2
                            continue
                        closed_at = i
                        break
                    i += 1
                if closed_at != -1:
                    in_ml_string = False
                    tail = raw_line[closed_at + 1 :]
                    cleaned_tail, opened = _clean_code_segment(tail)
                    if opened:
                        in_ml_string = True
                    if cleaned_tail:
                        out.append((line_no, '"<ml>"' + cleaned_tail))
                continue
            else:
                # Defensive recovery if a string was unclosed
                in_ml_string = False

        if stripped.startswith("//"):
            continue

        cleaned, opened = _clean_code_segment(raw_line)
        if opened:
            in_ml_string = True
        if cleaned:
            out.append((line_no, cleaned))

    return out


def _clean_code_segment(segment: str) -> tuple[str, bool]:
    """Strip trailing // comments outside strings; detect unclosed string at EOL."""
    in_str = False
    i = 0
    n = len(segment)
    str_start = -1
    while i < n:
        ch = segment[i]
        if in_str:
            if ch == '"':
                if i + 1 < n and segment[i + 1] == '"':
                    i += 2
                    continue
                in_str = False
        else:
            if ch == '"':
                in_str = True
                str_start = i
            elif ch == "/" and i + 1 < n and segment[i + 1] == "/":
                return (segment[:i].strip(), False)
        i += 1

    if in_str:
        # Multiline string opened on this line; replace open tail with placeholder literal
        prefix = segment[:str_start] + '"<ml>"'
        return (prefix.strip(), True)

    return (segment.strip(), False)


def _split_statements_in_line(code: str) -> list[tuple[str, bool]]:
    """Split a code line on ';' outside string literals. Returns [(part, had_semicolon)]."""
    parts: list[tuple[str, bool]] = []
    buf: list[str] = []
    in_str = False
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        if in_str:
            buf.append(ch)
            if ch == '"':
                if i + 1 < n and code[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_str = False
        else:
            if ch == '"':
                in_str = True
                buf.append(ch)
            elif ch == ";":
                parts.append(("".join(buf).strip(), True))
                buf = []
            else:
                buf.append(ch)
        i += 1
    rem = "".join(buf).strip()
    if rem:
        parts.append((rem, False))
    return parts


def parse_bsl_text(
    text: str,
    rel_path: str,
    rules: Optional[RulesConfig] = None,
    known_common_modules: Optional[frozenset[str]] = None,
) -> ParsedBslFile:
    """Parse BSL source text into skeleton symbols and structured call/access records."""
    owner_ref, module_name, module_kind = infer_bsl_owner(rel_path)
    result = ParsedBslFile(
        rel_path=rel_path,
        owner_ref=owner_ref,
        module_name=module_name,
        module_kind=module_kind,
    )

    lines = text.splitlines()
    clean_lines = _strip_line_comments_and_multiline_strings(lines)

    # First pass over clean_lines: build symbols and collect logical statements per symbol
    pending_directive: Optional[str] = None
    current_sym_idx: int = -1
    collecting_header: bool = False
    header_buf: list[str] = []
    header_start_line: int = 0
    header_kind: str = ""
    header_name: str = ""
    header_directive: Optional[str] = None

    # Logical statements per symbol: (sym_idx, line_no, stmt_text)
    statements: list[tuple[int, int, str]] = []
    stmt_buf: list[str] = []
    stmt_line: int = 0
    stmt_sym_idx: int = -1

    def flush_stmt() -> None:
        nonlocal stmt_buf, stmt_line, stmt_sym_idx
        if stmt_buf:
            joined = " ".join(stmt_buf).strip()
            if joined:
                statements.append((stmt_sym_idx, stmt_line, joined))
            stmt_buf = []
            stmt_line = 0

    for line_no, code in clean_lines:
        if code.startswith("#"):
            # Preprocessor directives (#Область, #Если, #КонецЕсли, etc.)
            flush_stmt()
            continue

        if collecting_header:
            header_buf.append(code)
            joined_hdr = " ".join(header_buf)
            if ")" in code:
                collecting_header = False
                open_idx = joined_hdr.find("(")
                params = _extract_balanced_args(joined_hdr, open_idx).strip()[:200]
                is_export = bool(RE_EXPORT_TAIL.search(joined_hdr))
                result.symbols.append(
                    ParsedSymbol(
                        name=header_name,
                        sym_kind=header_kind,
                        is_export=is_export,
                        directive=header_directive,
                        line_start=header_start_line,
                        line_end=header_start_line,
                        params=params,
                    )
                )
                current_sym_idx = len(result.symbols) - 1
            continue

        m_dir = RE_DIRECTIVE.match(code)
        if m_dir:
            flush_stmt()
            pending_directive = m_dir.group(1)
            continue

        m_start = RE_PROC_START.match(code)
        if m_start:
            flush_stmt()
            kw = m_start.group(1).lower()
            header_kind = "function" if kw in ("функция", "function") else "procedure"
            header_name = m_start.group(2)
            header_start_line = line_no
            header_directive = pending_directive
            pending_directive = None
            if ")" in code:
                open_idx = code.find("(")
                params = _extract_balanced_args(code, open_idx).strip()[:200]
                is_export = bool(RE_EXPORT_TAIL.search(code))
                result.symbols.append(
                    ParsedSymbol(
                        name=header_name,
                        sym_kind=header_kind,
                        is_export=is_export,
                        directive=header_directive,
                        line_start=line_no,
                        line_end=line_no,
                        params=params,
                    )
                )
                current_sym_idx = len(result.symbols) - 1
            else:
                collecting_header = True
                header_buf = [code]
            continue

        if RE_PROC_END.match(code):
            flush_stmt()
            if current_sym_idx >= 0:
                result.symbols[current_sym_idx].line_end = line_no
                current_sym_idx = -1
            pending_directive = None
            continue

        pending_directive = None

        # Accumulate logical statements
        for seg, has_semi in _split_statements_in_line(code):
            if not stmt_buf:
                stmt_line = line_no
                stmt_sym_idx = current_sym_idx
            stmt_buf.append(seg)
            if has_semi or RE_BLOCK_END_KW.search(seg) or sum(len(s) for s in stmt_buf) > 4000:
                flush_stmt()

    flush_stmt()
    if current_sym_idx >= 0 and result.symbols[current_sym_idx].line_end == result.symbols[current_sym_idx].line_start:
        result.symbols[current_sym_idx].line_end = len(lines)

    # Symbol lookup table for resolving bare intra-module calls
    sym_name_map: dict[str, str] = {s.name.lower(): s.name for s in result.symbols}

    # Build quick sets from rules
    factory_patterns_lower: list[tuple[str, str]] = []
    collection_rules_lower: dict[str, str] = {}
    add_query_methods_lower: set[str] = {
        "текстызапроса.добавить",
        "добавитьтекстзапросаформированиядвижений",
        "дополнитьзапросотражениядокумента",
        "добавитьтекстзапроса",
    }
    reflect_helpers: dict[tuple[str, str], int] = {
        ("проведениедокументов", "отразитьдвижения"): 2,
    }
    table_prefix = "Таблица"

    contract_virtuals_lower: set[str] = set()
    if rules is not None:
        for fr in rules.factory_rules:
            if fr.collection:
                collection_rules_lower[fr.collection.lower()] = fr.id
            else:
                factory_patterns_lower.append((fr.pattern.lower(), fr.id))
        table_prefix = rules.query_to_register.table_prefix
        add_query_methods_lower = {m.lower() for m in rules.query_to_register.add_query_methods}
        reflect_helpers = {
            (rh.module.lower(), rh.method.lower()): rh.reg_arg_index
            for rh in rules.query_to_register.reflect_helpers
        }
        contract_virtuals_lower = {c.virtual_node.lower() for c in rules.contracts}
    else:
        factory_patterns_lower = [
            ("общегоназначения.общиймодуль", "bsp_common_module"),
            ("серверныймодульменеджера", "bsp_server_manager_module"),
        ]
        collection_rules_lower = {
            "документы": "platform_documents_index",
            "регистрынакопления": "platform_accum_registers_index",
            "регистрысведений": "platform_info_registers_index",
        }
        contract_virtuals_lower = {
            "модульмеханизма.параметрыдляпроведениядокумента",
            "модульмеханизма.отразитьдвижения",
            "менеджердокумента.данныедокументадляпроведения",
            "менеджердокумента.зарегистрироватьучетныемеханизмы",
        }

    en_meta_types_lower = {v.lower() for v in DIR_TO_META_TYPE.values()}

    # Second pass: analyze logical statements with intra-procedural local variable tracking
    last_sym_idx = -999
    local_strings: dict[str, str] = {}
    # var_lower -> canonical module ref (e.g. 'CommonModule.ПартионныйУчетСервер')
    local_module_vars: dict[str, str] = {}

    for sym_idx, line_no, stmt in statements:
        if sym_idx != last_sym_idx:
            local_strings.clear()
            local_module_vars.clear()
            last_sym_idx = sym_idx

        sym_name = result.symbols[sym_idx].name if sym_idx >= 0 else ""
        sym_name_low = sym_name.lower()
        raw_snippet = stmt[:220]

        # Track simple assignments (local strings and factory-bound module variables)
        lhs_var_low: Optional[str] = None
        m_assign = RE_ASSIGN.match(stmt)
        if m_assign:
            lhs_var = m_assign.group(1)
            lhs_var_low = lhs_var.lower()
            rhs = m_assign.group(2).strip()
            eval_str = _eval_string_expr(rhs, local_strings)
            if eval_str is not None and eval_str != "<ml>":
                local_strings[lhs_var_low] = eval_str
                local_module_vars.pop(lhs_var_low, None)
            else:
                local_strings.pop(lhs_var_low, None)
                local_module_vars.pop(lhs_var_low, None)

        # 1. Dynamic Eval / Execute
        for m_ev in RE_DYNAMIC_EVAL.finditer(stmt):
            result.calls.append(
                ParsedCall(
                    symbol_index=sym_idx,
                    call_kind="dynamic_eval",
                    callee_module=None,
                    callee_method=m_ev.group(1),
                    target_arg=_extract_balanced_args(stmt, m_ev.end() - 1).strip()[:120],
                    is_literal=False,
                    raw_expr=raw_snippet,
                    line_no=line_no,
                )
            )

        # 2. Movement dot accesses: separate mutators from read-only checks (Количество(), Записывать without '=')
        for m_mv in RE_MOVEMENT_DOT.finditer(stmt):
            reg_name = m_mv.group(1)
            action = m_mv.group(2)
            action_low = action.lower()
            call_kind_mv = "movement_access"

            if action_low in _MOVEMENT_READ_ONLY_METHODS:
                call_kind_mv = "movement_read_check"
            elif action_low == "записывать":
                after = stmt[m_mv.end() :].lstrip()
                if after.startswith("="):
                    rhs_val = after[1:].strip().lower()
                    if rhs_val.startswith("ложь") or rhs_val.startswith("false"):
                        call_kind_mv = "movement_read_check"
                else:
                    # Reading boolean property Движения.<Reg>.Записывать inside Если/ИначеЕсли condition
                    call_kind_mv = "movement_read_check"

            result.calls.append(
                ParsedCall(
                    symbol_index=sym_idx,
                    call_kind=call_kind_mv,
                    callee_module="Движения",
                    callee_method=action,
                    target_arg=reg_name,
                    is_literal=True,
                    raw_expr=raw_snippet,
                    line_no=line_no,
                )
            )

        # 3. Bracket indexing: Документы[expr], РегистрыНакопления[expr], Движения[expr], ТаблицыДляДвижений[expr]
        for m_br in RE_BRACKET_INDEX.finditer(stmt):
            coll = m_br.group(1)
            coll_low = coll.lower()
            idx_expr = m_br.group(2).strip()
            chained_member = m_br.group(3)
            resolved_idx = _eval_string_expr(idx_expr, local_strings)

            if coll_low == "движения":
                cm_low = (chained_member or "").lower()
                br_kind = "movement_access"
                if cm_low in _MOVEMENT_READ_ONLY_METHODS:
                    br_kind = "movement_read_check"
                elif cm_low == "записывать":
                    after = stmt[m_br.end() :].lstrip()
                    if after.startswith("="):
                        rhs_val = after[1:].strip().lower()
                        if rhs_val.startswith("ложь") or rhs_val.startswith("false"):
                            br_kind = "movement_read_check"
                    else:
                        br_kind = "movement_read_check"

                result.calls.append(
                    ParsedCall(
                        symbol_index=sym_idx,
                        call_kind=br_kind,
                        callee_module="Движения",
                        callee_method=chained_member or "Index",
                        target_arg=resolved_idx if resolved_idx is not None else idx_expr,
                        is_literal=resolved_idx is not None,
                        raw_expr=raw_snippet,
                        line_no=line_no,
                    )
                )
            elif coll_low == "таблицыдлядвижений":
                if resolved_idx:
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="movement_table_read",
                            callee_module="ТаблицыДляДвижений",
                            callee_method="Index",
                            target_arg=resolved_idx,
                            is_literal=True,
                            raw_expr=raw_snippet,
                            line_no=line_no,
                        )
                    )
            else:
                result.calls.append(
                    ParsedCall(
                        symbol_index=sym_idx,
                        call_kind="dynamic_index",
                        callee_module=coll,
                        callee_method=chained_member,
                        target_arg=resolved_idx if resolved_idx is not None else idx_expr,
                        is_literal=resolved_idx is not None,
                        raw_expr=raw_snippet,
                        line_no=line_no,
                    )
                )
                if lhs_var_low and resolved_idx is not None and not chained_member:
                    canon, _ = resolve_ru_module_target(f"{coll}.{resolved_idx}")
                    local_module_vars[lhs_var_low] = canon

        # 4. Property bags: ДополнительныеСвойства / ДопПараметры
        for m_pb in RE_PROP_BAG.finditer(stmt):
            bag = m_pb.group(1)
            prop_or_method = m_pb.group(2)
            arg_str = (m_pb.group(3) or "").strip()
            key_arg: Optional[str] = None
            is_lit = False
            if arg_str:
                first_arg = _split_top_level_args(arg_str)[0] if arg_str else ""
                ev = _eval_string_expr(first_arg, local_strings)
                if ev is not None:
                    key_arg = ev
                    is_lit = True
                else:
                    key_arg = first_arg[:80]
            else:
                key_arg = prop_or_method
                is_lit = True
            result.calls.append(
                ParsedCall(
                    symbol_index=sym_idx,
                    call_kind="prop_access",
                    callee_module=bag,
                    callee_method=prop_or_method,
                    target_arg=key_arg,
                    is_literal=is_lit,
                    raw_expr=None,
                    line_no=line_no,
                )
            )

        # 5. Mechanism subordinate/independent register declarations (ПараметрыДляПроведенияДокумента)
        if "регистр" in stmt.lower() and "метаданные." in stmt.lower():
            role = None
            stmt_low = stmt.lower()
            if "подчиненныерегистры" in stmt_low:
                role = "subordinate"
            elif "независимыерегистры" in stmt_low:
                role = "independent"
            elif "контрольныерегистры" in stmt_low:
                role = "control"
            if role:
                for m_mr in RE_META_REG_REF.finditer(stmt):
                    en_reg_type = _META_REG_DIR_TO_EN.get(m_mr.group(1).lower(), m_mr.group(1))
                    reg_name = m_mr.group(2)
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="subordinate_reg",
                            callee_module=en_reg_type,
                            callee_method=role,
                            target_arg=reg_name,
                            is_literal=True,
                            raw_expr=None,
                            line_no=line_no,
                        )
                    )

        # 6. Dotted calls: Module.Method(...) or Collection.Object.Method(...)
        seen_call_spans: set[tuple[int, int]] = set()
        for m_dc in RE_DOTTED_CALL.finditer(stmt):
            full_target = m_dc.group(1)
            seen_call_spans.add((m_dc.start(), m_dc.end()))
            parts = full_target.split(".")
            open_paren_idx = m_dc.end() - 1
            args_str = _extract_balanced_args(stmt, open_paren_idx)
            args = _split_top_level_args(args_str) if args_str.strip() else []

            full_low = full_target.lower()
            method_name = parts[-1]
            method_low = method_name.lower()
            receiver = ".".join(parts[:-1])
            receiver_low = receiver.lower()

            # 6a. Factory rules match (e.g. ОбщегоНазначения.ОбщийМодуль / *.СерверныйМодульМенеджера)
            matched_factory = False
            for pat_low, _rule_id in factory_patterns_lower:
                if full_low == pat_low or full_low.endswith("." + pat_low) or method_low == pat_low:
                    matched_factory = True
                    arg0 = args[0] if args else ""
                    ev0 = _eval_string_expr(arg0, local_strings)
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="factory_call",
                            callee_module=receiver,
                            callee_method=method_name,
                            target_arg=ev0 if ev0 is not None else arg0[:120],
                            is_literal=ev0 is not None,
                            raw_expr=raw_snippet,
                            line_no=line_no,
                        )
                    )
                    if lhs_var_low and ev0 is not None:
                        canon, _ = resolve_ru_module_target(ev0)
                        local_module_vars[lhs_var_low] = canon
                    break
            if matched_factory:
                continue

            # 6b. Mechanism map insert: МеханизмыКонфигурации.Вставить("Key", "ModuleTarget")
            if (
                method_low == "вставить"
                and len(args) >= 2
                and (
                    "механизм" in sym_name_low
                    or "механизмыконфигурации" in receiver_low
                )
            ):
                k = _eval_string_expr(args[0], local_strings)
                v = _eval_string_expr(args[1], local_strings)
                if k and v:
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="mech_map_entry",
                            callee_module=k,
                            callee_method="Вставить",
                            target_arg=v,
                            is_literal=True,
                            raw_expr=None,
                            line_no=line_no,
                        )
                    )
                    continue

            # 6c. Document mechanism registration: МеханизмыДокумента.Добавить("Key")
            if (
                sym_name_low == "зарегистрироватьучетныемеханизмы"
                and method_low == "добавить"
                and args
            ):
                k = _eval_string_expr(args[0], local_strings)
                if k:
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="mech_register",
                            callee_module=receiver,
                            callee_method=method_name,
                            target_arg=k,
                            is_literal=True,
                            raw_expr=None,
                            line_no=line_no,
                        )
                    )
                    continue

            # 6d. Query-to-register key registration:
            #     ТекстыЗапроса.Добавить(ТекстЗапроса, "Таблица" + ИмяРегистра)
            #     ТекстыЗапроса.Добавить(ТекстЗапроса, ИмяРегистра)
            #     ДобавитьТекстЗапросаФормированияДвижений(..., "ТаблицаX")
            if full_low in add_query_methods_lower or method_low in add_query_methods_lower:
                key_val: Optional[str] = None
                raw_key_expr = ""
                # Prefer 2nd arg for ТекстыЗапроса.Добавить(Текст, Представление), else search args for Таблица/reg key
                if method_low == "добавить" and len(args) >= 2:
                    raw_key_expr = args[1]
                    key_val = _eval_string_expr(args[1], local_strings)
                else:
                    for a in args:
                        ev = _eval_string_expr(a, local_strings)
                        if ev and ev != "<ml>":
                            key_val = ev
                            raw_key_expr = a
                            if ev.startswith(table_prefix):
                                break
                if key_val and key_val != "<ml>":
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="query_key",
                            callee_module=receiver,
                            callee_method=method_name,
                            target_arg=key_val,
                            is_literal=True,
                            raw_expr=raw_snippet,
                            line_no=line_no,
                        )
                    )
                elif raw_key_expr:
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="query_key",
                            callee_module=receiver,
                            callee_method=method_name,
                            target_arg=raw_key_expr[:120],
                            is_literal=False,
                            raw_expr=raw_snippet,
                            line_no=line_no,
                        )
                    )
                continue

            # 6e. Reflect helper call: ПроведениеДокументов.ОтразитьДвижения(ТаблицыДляДвижений, Движения, "ИмяРегистра")
            rh_idx = reflect_helpers.get((receiver_low, method_low))
            if rh_idx is not None and len(args) > rh_idx:
                reg_arg_raw = args[rh_idx]
                ev_reg = _eval_string_expr(reg_arg_raw, local_strings)
                result.calls.append(
                    ParsedCall(
                        symbol_index=sym_idx,
                        call_kind="reflect_call",
                        callee_module=receiver,
                        callee_method=method_name,
                        target_arg=ev_reg if ev_reg is not None else reg_arg_raw[:120],
                        is_literal=ev_reg is not None,
                        raw_expr=raw_snippet,
                        line_no=line_no,
                    )
                )
                # Also record as direct_call so call graph connects through ПроведениеДокументов.ОтразитьДвижения
                result.calls.append(
                    ParsedCall(
                        symbol_index=sym_idx,
                        call_kind="direct_call",
                        callee_module=receiver,
                        callee_method=method_name,
                        target_arg=ev_reg,
                        is_literal=ev_reg is not None,
                        raw_expr=None,
                        line_no=line_no,
                    )
                )
                continue

            # 6f. Call on locally tracked factory module variable (e.g., Модуль.ОтразитьДвижения(...))
            if receiver_low in local_module_vars:
                resolved_mod = local_module_vars[receiver_low]
                result.calls.append(
                    ParsedCall(
                        symbol_index=sym_idx,
                        call_kind="factory_var_call",
                        callee_module=resolved_mod,
                        callee_method=method_name,
                        target_arg=receiver,
                        is_literal=True,
                        raw_expr=raw_snippet,
                        line_no=line_no,
                    )
                )
                continue

            # 6g. General direct call: filter out unresolved local-variable calls when CommonModule set is known
            if receiver_low in _NOISY_RECEIVERS:
                continue

            if known_common_modules is not None:
                if full_low not in contract_virtuals_lower:
                    if "." in receiver_low:
                        prefix_low = receiver_low.split(".", 1)[0]
                        if (
                            prefix_low not in RU_COLLECTION_TO_META_TYPE
                            and prefix_low not in en_meta_types_lower
                        ):
                            continue
                    elif receiver_low not in known_common_modules:
                        continue

            result.calls.append(
                ParsedCall(
                    symbol_index=sym_idx,
                    call_kind="direct_call",
                    callee_module=receiver,
                    callee_method=method_name,
                    target_arg=None,
                    is_literal=False,
                    raw_expr=None,
                    line_no=line_no,
                )
            )

        # 7. Bare intra-module calls & standalone factory/query helpers (e.g. СерверныйМодульМенеджера(...))
        for m_bc in RE_BARE_CALL.finditer(stmt):
            fn_name = m_bc.group(1)
            fn_low = fn_name.lower()
            if fn_low in _BSL_KEYWORDS:
                continue
            # Avoid duplicating matches that were the prefix of a dotted call
            if any(s <= m_bc.start() < e for s, e in seen_call_spans):
                continue

            open_paren_idx = m_bc.end() - 1
            args_str = _extract_balanced_args(stmt, open_paren_idx)
            args = _split_top_level_args(args_str) if args_str.strip() else []

            # Check bare factory call (e.g. СерверныйМодульМенеджера("..."))
            matched_bare_factory = False
            for pat_low, _rule_id in factory_patterns_lower:
                if fn_low == pat_low:
                    matched_bare_factory = True
                    arg0 = args[0] if args else ""
                    ev0 = _eval_string_expr(arg0, local_strings)
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="factory_call",
                            callee_module=None,
                            callee_method=fn_name,
                            target_arg=ev0 if ev0 is not None else arg0[:120],
                            is_literal=ev0 is not None,
                            raw_expr=raw_snippet,
                            line_no=line_no,
                        )
                    )
                    if lhs_var_low and ev0 is not None:
                        canon, _ = resolve_ru_module_target(ev0)
                        local_module_vars[lhs_var_low] = canon
                    break
            if matched_bare_factory:
                continue

            # Check bare query helper (e.g. ДобавитьТекстЗапросаФормированияДвижений(...))
            if fn_low in add_query_methods_lower:
                key_val = None
                raw_key_expr = ""
                for a in args:
                    ev = _eval_string_expr(a, local_strings)
                    if ev and ev != "<ml>":
                        key_val = ev
                        raw_key_expr = a
                        if ev.startswith(table_prefix):
                            break
                if key_val:
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="query_key",
                            callee_module=None,
                            callee_method=fn_name,
                            target_arg=key_val,
                            is_literal=True,
                            raw_expr=raw_snippet,
                            line_no=line_no,
                        )
                    )
                elif raw_key_expr:
                    result.calls.append(
                        ParsedCall(
                            symbol_index=sym_idx,
                            call_kind="query_key",
                            callee_module=None,
                            callee_method=fn_name,
                            target_arg=raw_key_expr[:120],
                            is_literal=False,
                            raw_expr=raw_snippet,
                            line_no=line_no,
                        )
                    )
                # Continue to also link as local_call if defined in same file!

            # Link intra-module calls to symbols in the same file (callee_module=None; derived from file_id)
            if fn_low in sym_name_map and fn_low != sym_name_low:
                result.calls.append(
                    ParsedCall(
                        symbol_index=sym_idx,
                        call_kind="local_call",
                        callee_module=None,
                        callee_method=sym_name_map[fn_low],
                        target_arg=None,
                        is_literal=True,
                        raw_expr=None,
                        line_no=line_no,
                    )
                )

    return result


def parse_bsl_file(
    file_path: Path,
    src_root: Path,
    rules: Optional[RulesConfig] = None,
) -> ParsedBslFile:
    """Read and parse a single .bsl file from disk."""
    rel_path = file_path.relative_to(src_root).as_posix()
    text = file_path.read_text(encoding="utf-8-sig", errors="replace")
    return parse_bsl_text(text, rel_path, rules=rules)
