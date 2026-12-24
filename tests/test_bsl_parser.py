"""Unit tests for the single-pass BSL parser."""

from bsl_index.bsl_parser import parse_bsl_text


def test_parse_symbols_directives_and_multiline_query_ignored():
    code = """
// Комментарий с ФейкМодуль.Метод()
&НаСервереБезКонтекста
Функция ПолучитьДанные(Парам1,
    Парам2 = Неопределено) Экспорт
    ТекстЗапроса = "ВЫБРАТЬ
    |   ЗНАЧЕНИЕ(Перечисление.Статусы.Начат) КАК Статус
    // Комментарий внутри многострочного запроса
    |ИЗ
    |   Документ.ЭтапПроизводства2_2 КАК Таб";
    ДополнительныеСвойства.Вставить("КлючТеста", Истина);
    Возврат ВспомогательнаяФункция(Парам1);
КонецФункции

Функция ВспомогательнаяФункция(Х)
    Возврат Х;
КонецФункции
"""
    parsed = parse_bsl_text(code, "Documents/ЭтапПроизводства2_2/Ext/ManagerModule.bsl")
    assert parsed.owner_ref == "Document.ЭтапПроизводства2_2.ManagerModule"
    assert len(parsed.symbols) == 2

    s0 = parsed.symbols[0]
    assert s0.name == "ПолучитьДанные"
    assert s0.sym_kind == "function"
    assert s0.is_export is True
    assert s0.directive == "НаСервереБезКонтекста"
    assert s0.line_start == 4
    assert s0.line_end == 13

    # Query body calls like ЗНАЧЕНИЕ(...) must NOT be emitted as BSL calls
    assert not any(c.callee_method == "ЗНАЧЕНИЕ" for c in parsed.calls)
    # Local intra-module call must be resolved
    assert any(c.call_kind == "local_call" and c.callee_method == "ВспомогательнаяФункция" for c in parsed.calls)
    # ДополнительныеСвойства access must be captured
    assert any(c.call_kind == "prop_access" and c.target_arg == "КлючТеста" for c in parsed.calls)


def test_parse_local_string_concat_and_factory_var():
    code = """
Процедура Тест()
    ИмяРегистра = "МатериалыИРаботыВПроизводстве";
    ТекстыЗапроса.Добавить(ТекстЗапроса, "Таблица" + ИмяРегистра);
    Модуль = ОбщегоНазначения.ОбщийМодуль("ПартионныйУчетСервер");
    Модуль.ОтразитьДвижения(Таблицы, Движения, Отказ);
    Неизвестный = Документы[ДинамическоеИмя].СоздатьДокумент();
КонецПроцедуры
"""
    parsed = parse_bsl_text(code, "Documents/ТестДок/Ext/ManagerModule.bsl")

    q_calls = [c for c in parsed.calls if c.call_kind == "query_key"]
    assert len(q_calls) == 1
    assert q_calls[0].is_literal is True
    assert q_calls[0].target_arg == "ТаблицаМатериалыИРаботыВПроизводстве"

    f_calls = [c for c in parsed.calls if c.call_kind == "factory_call"]
    assert len(f_calls) == 1
    assert f_calls[0].is_literal is True
    assert f_calls[0].target_arg == "ПартионныйУчетСервер"

    fv_calls = [c for c in parsed.calls if c.call_kind == "factory_var_call"]
    assert len(fv_calls) == 1
    assert fv_calls[0].callee_module == "CommonModule.ПартионныйУчетСервер"
    assert fv_calls[0].callee_method == "ОтразитьДвижения"

    dyn = [c for c in parsed.calls if c.call_kind == "dynamic_index"]
    assert len(dyn) == 1
    assert dyn[0].is_literal is False
    assert dyn[0].callee_module == "Документы"
    assert dyn[0].target_arg == "ДинамическоеИмя"


def test_parse_movement_mutators_vs_read_only_checks():
    code = """
Процедура ОтразитьДвижения(ТаблицыДляДвижений, Движения, Отказ) Экспорт
    Движения.ПартииПроизводственныхЗатрат.Записывать = Истина;
    Движения.ПартииПроизводственныхЗатрат.Загрузить(ТаблицыДляДвижений["ТаблицаПартииПроизводственныхЗатрат"]);
    Если Движения.Найти("МатериалыИРаботыВПроизводстве") <> Неопределено
        И Движения.МатериалыИРаботыВПроизводстве.Количество() = 0
        И Движения.МатериалыИРаботыВПроизводстве.Записывать Тогда
        Движения.ПартииПроизводственныхЗатрат.Записывать = Ложь;
    КонецЕсли;
    Движения.СебестоимостьТоваров.Очистить();
    Движения.СебестоимостьТоваров.Добавить();
    Движения.СебестоимостьТоваров.Проверить();
КонецПроцедуры
"""
    parsed = parse_bsl_text(code, "CommonModules/ПартионныйУчетСервер/Ext/Module.bsl")
    mutators = [c for c in parsed.calls if c.call_kind == "movement_access"]
    ro_checks = [c for c in parsed.calls if c.call_kind == "movement_read_check"]

    # Mutators: Записывать = Истина, Загрузить, Очистить, Добавить
    mut_pairs = {(c.target_arg, c.callee_method) for c in mutators}
    assert ("ПартииПроизводственныхЗатрат", "Записывать") in mut_pairs
    assert ("ПартииПроизводственныхЗатрат", "Загрузить") in mut_pairs
    assert ("СебестоимостьТоваров", "Очистить") in mut_pairs
    assert ("СебестоимостьТоваров", "Добавить") in mut_pairs

    # Read-only checks MUST NOT appear in movement_access mutators
    assert not any(c.target_arg == "МатериалыИРаботыВПроизводстве" for c in mutators)
    ro_pairs = {(c.target_arg, c.callee_method) for c in ro_checks}
    assert ("МатериалыИРаботыВПроизводстве", "Количество") in ro_pairs
    assert ("МатериалыИРаботыВПроизводстве", "Записывать") in ro_pairs
    assert ("ПартииПроизводственныхЗатрат", "Записывать") in ro_pairs  # Записывать = Ложь
    assert ("СебестоимостьТоваров", "Проверить") in ro_pairs

