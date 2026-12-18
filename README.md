# bsl-index

Инкрементальный индексатор выгрузки конфигурации 1С:Предприятие (`src/` XML + BSL) в SQLite с CLI и опциональным тонким MCP-адаптером (`stdio`).

Инструмент предназначен для закрытия типовых разрывов статического графа вызовов в конфигурациях БСП / 1С:ERP:
- фабричные вызовы (`ОбщегоНазначения.ОбщийМодуль(...)`, `СерверныйМодульМенеджера(...)`, `Документы[expr]`);
- диспетчеризация учётных механизмов проведения (`УчетныеМеханизмыКонфигурации()` + модули `*Локализация` + контракты `ПараметрыДляПроведенияДокумента` / `ОтразитьДвижения` / `ДанныеДокументаДляПроведения`);
- подписки на события через определяемые типы (`EventSubscription -> DefinedType -> DocumentObject.<Doc>`) и базовые типы (`cfg:DocumentObject`);
- поток данных «запрос → движения → хуки набора записей» (`Таблица<ИмяРегистра>` → `Движения[<ИмяРегистра>].Загрузить(...)` / `Записывать = Истина` → `RecordSetModule.ПередЗаписью` / `ПриЗаписи`);
- явная фиксация всех статически неразрешённых мест в таблице `gaps` и рёбрах с `confidence < 0.5` (**запрет на домыслы**: неразрешённая динамика никогда не скрывается за пустым деревом).

---

## Стек и установка

- **Python**: 3.11+
- **Базовые зависимости**: `sqlite3` (stdlib), `PyYAML`, `pydantic`
- **Опционально**: `mcp` (для stdio MCP-сервера), `pytest` (для тестов)

```powershell
# Создание виртуального окружения и установка
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,mcp]"
```

---

## Архитектура (4 прохода)

1. **Metadata Pass (`bsl_index/metadata_pass.py`)**
   Потоковое чтение XML (`xml.etree.ElementTree.iterparse` с очисткой узлов):
   - `Documents/<Doc>.xml` → `Posting`, `RegisterRecordsWritingOnPost`, `RegisterRecords`, реквизиты и ТЧ;
   - `AccumulationRegisters/<Reg>.xml`, `InformationRegisters/<Reg>.xml` (плюс `AccountingRegisters`, `CalculationRegisters`) → `WriteMode`, наличие `ManagerModule.bsl` и `RecordSetModule.bsl`;
   - `DefinedTypes/<DT>.xml` → обратный индекс `defined_type_members`;
   - `EventSubscriptions/<Sub>.xml` → `subscriptions` с классификацией `source_kind` (`direct` | `defined_type` | `base_type`) и транзитивным раскрытием `DefinedType`;
   - `CommonModules/<Mod>.xml` → справочник общих модулей.
2. **Skeleton & Call Pass (`bsl_index/bsl_pass.py`, `bsl_index/bsl_parser.py`)**
   Инкрементальная параллельная (`--workers N`) обработка только изменившихся `.bsl` файлов (быстрая проверка `mtime + size_bytes`, затем `sha256`):
   - извлечение процедур/функций (`symbols`: имя, `Экспорт`, директива компиляции, `line_start`, `line_end`) **без хранения тел модулей в БД**;
   - пропуск комментариев и содержимого многострочных запросов `|...`;
   - извлечение прямых/локальных вызовов, фабрик, обращений к `ДополнительныеСвойства` / `ДопПараметры` / `Движения[...]`, ключей запросов `ТекстыЗапроса.Добавить(...)` и регистраций механизмов.
3. **Declarative Dispatch Pass (`bsl_index/dispatch_pass.py`)**
   Применение правил из `rules.yaml`: построение `mechanism_map`, привязка `doc_mechanisms`, разрешение `factory_rules`, раскрытие `contracts` по документам, создание рёбер `subscription` и запись всех неразрешённых выражений в `gaps`.
4. **Query-to-Register Pass (`bsl_index/query_register_pass.py`)**
   Связывание ключей `Таблица<ИмяРегистра>` с `Движения[<ИмяРегистра>].Загрузить(...)`, `Записывать = Истина`, `ПроведениеДокументов.ОтразитьДвижения(...)` и хуками `RecordSetModule.ПередЗаписью` / `ПриЗаписи` (`kind='post_write_hook'`).

---

## Модель достоверности и разрывов

Таблица `edges(id, src_symbol_id, src_ref, dst_ref, kind, confidence, rule_id, file_id, line_no, evidence_note)`:

- **Типы рёбер (`kind`)**:
  `direct_call` | `factory_dispatch` | `contract_bind` | `callback` | `subscription` | `query_to_register` | `post_write_hook`
- **Уровни достоверности (`confidence`)**:
  - `1.00` — прямой вызов в коде, XML-метаданные, подписка, `RecordSetModule` хук;
  - `0.75` — строковый литерал / локальная константа в фабрике, карта механизмов, декларативный контракт, связка по ключу `Таблица<Reg>`;
  - `0.35` — эвристика или неразрешённый динамический приёмник (`dynamic_family:*`, `dynamic:eval`).

Таблица `gaps(id, owner_ref, symbol_name, reason, file_id, line_no, raw_expr)`:

- `unresolved_receiver` — динамический ключ в `Документы[expr]`, `РегистрыСведений[expr]`, `Движения[expr]`, `ОбщийМодуль(expr)` или неизвестный ключ механизма;
- `dynamic_eval` — вызов `Вычислить(...)` / `Выполнить(...)`;
- `missing_query_key` — динамический ключ таблицы запроса или отсутствие продюсера `Таблица<Reg>` для явной загрузки движений;
- `missing_handler` — обработчик подписки на событие не найден среди проиндексированных символов.

---

## Описание `rules.yaml`

По умолчанию используется пресет [`rules.yaml`](rules.yaml) под БСП / 1С:ERP (поддерживаются форматы YAML и JSON через `--rules <path>`):

- **`factory_rules`**:
  - `bsp_common_module`: `ОбщегоНазначения.ОбщийМодуль(...)` — резолв строкового литерала (`confidence=0.75`), ссылки на таблицу механизмов или запись в `gaps` (`confidence=0.35`);
  - `bsp_server_manager_module`: `СерверныйМодульМенеджера("РегистрыНакопления.<Name>" | "Документы.<Name>" | ...)` → `<MetaType>.<Name>.ManagerModule`;
  - `platform_documents_index` / `platform_accum_registers_index` / `platform_info_registers_index`: `Документы[<expr>]`, `РегистрыНакопления[<expr>]`, `РегистрыСведений[<expr>]` — точное ребро при литерале/локальной константе, иначе `dynamic_family:<Type>` (`confidence=0.35`) + запись в `gaps`.
- **`mechanism_maps`**:
  - источники таблицы механизмов (`ПроведениеДокументов.УчетныеМеханизмыКонфигурации` и `*Локализация.*УчетныеМеханизмыКонфигурации*`) → `mechanism_key -> module_ref`;
  - метод регистрации в менеджере документа (`ЗарегистрироватьУчетныеМеханизмы`).
- **`contracts`**:
  - раскрытие виртуальных узлов `МодульМеханизма.ПараметрыДляПроведенияДокумента`, `МодульМеханизма.ОтразитьДвижения`, `МенеджерДокумента.ДанныеДокументаДляПроведения`, `МенеджерДокумента.ЗарегистрироватьУчетныеМеханизмы` в конкретные модули каждого документа.
- **`query_to_register`**:
  - префикс ключа (`Таблица`), методы добавления запросов (`ТекстыЗапроса.Добавить`, `ДобавитьТекстЗапросаФормированияДвижений`, `ДополнитьЗапросОтраженияДокумента`, `ДобавитьТекстЗапроса`), хелперы отражения (`ПроведениеДокументов.ОтразитьДвижения`) и хуки набора записей (`ПередЗаписью`, `ПриЗаписи`).

---

## Примеры запуска на выгрузке 1С:ERP

### 1. Полная и инкрементальная индексация

```powershell
.\.venv\Scripts\bsl-index.exe index `
  --src D:\projects\bsl\src `
  --db D:\projects\bsl-max\erp_index.sqlite `
  --rules D:\projects\bsl-max\rules.yaml `
  --workers 8
```

Результаты прогона на полной выгрузке 1С:ERP (`D:\projects\bsl\src`):
- **Первичная индексация**: `7 704` XML-объектов метаданных + `25 040` `.bsl` модулей → `651 273` символов, `3 346 484` вызовов, `1 743 932` рёбер, `5 701` разрывов (`gaps`).
- **Инкрементальный повторный запуск (без изменений)**: **14.7 сек** (`updated=0`, `skipped=32 744`).

### 2. Трассировка проведения документа по регистру

```powershell
.\.venv\Scripts\bsl-index.exe trace-posting `
  --db D:\projects\bsl-max\erp_index.sqlite `
  --doc ЭтапПроизводства2_2 `
  --reg МатериалыИРаботыВПроизводстве `
  --format md
```

Компактный фрагмент вывода:
```markdown
# Trace Posting: `Document.ЭтапПроизводства2_2` (register: `МатериалыИРаботыВПроизводстве`)
- **XML**: `Documents/ЭтапПроизводства2_2.xml` | **Posting**: `Allow` | **WriteMode**: `WriteSelected` | **Registers**: 1 | **Mechanisms**: 2
- `[entry|entry|conf=1.00]` `Document.ЭтапПроизводства2_2.ObjectModule.ОбработкаПроведения` (`Documents/ЭтапПроизводства2_2/Ext/ObjectModule.bsl:1138`)
- `[posting_call|direct_call|conf=1.00]` -> `CommonModule.ПроведениеДокументов.ОбработкаПроведенияДокумента` (`ObjectModule.bsl:1151`)
- `[mechanism_bind|contract_bind|conf=0.75]` -> `AccumulationRegister.МатериалыИРаботыВПроизводстве.ManagerModule.ОтразитьДвижения` (`ManagerModule.bsl:58`)
- `[query_produce|query_to_register|conf=0.75]` `ТекстЗапросаТаблицаМатериалыИРаботыВПроизводстве` -> `ТаблицаМатериалыИРаботыВПроизводстве` (`ManagerModule.bsl:16977`)
- `[movement_load|query_to_register|conf=0.75]` `AccumulationRegister.МатериалыИРаботыВПроизводстве.ManagerModule.ОтразитьДвижения` -> `Движения.МатериалыИРаботыВПроизводстве` (`ManagerModule.bsl:81`)
- `[post_write_hook|post_write_hook|conf=1.00]` `AccumulationRegister.МатериалыИРаботыВПроизводстве` -> `...RecordSetModule.ПередЗаписью` (`RecordSetModule.bsl:5`)
- `[post_write_hook|post_write_hook|conf=1.00]` `AccumulationRegister.МатериалыИРаботыВПроизводстве` -> `...RecordSetModule.ПриЗаписи` (`RecordSetModule.bsl:55`)
```

### 3. Жизненный цикл документа и подписки по `source_kind`

```powershell
.\.venv\Scripts\bsl-index.exe lifecycle `
  --db D:\projects\bsl-max\erp_index.sqlite `
  --doc ЭтапПроизводства2_2 `
  --group-subs-by source_kind `
  --format md
```

### 4. Отчёт по разрывам и рёбрам низкой достоверности

```powershell
.\.venv\Scripts\bsl-index.exe gaps `
  --db D:\projects\bsl-max\erp_index.sqlite `
  --doc ЭтапПроизводства2_2 `
  --max-conf 0.8 `
  --format json
```

---

## Опциональный stdio MCP-адаптер

Запуск тонкого MCP-сервера поверх готовой SQLite БД:

```powershell
.\.venv\Scripts\bsl-index.exe mcp --db D:\projects\bsl-max\erp_index.sqlite
```

Доступные MCP-инструменты:
- `bsl_trace_posting(doc, reg=None, fmt="md")`
- `bsl_lifecycle(doc, group_subs_by="source_kind", fmt="md")`
- `bsl_gaps(doc=None, max_conf=0.8, fmt="md")`
- `bsl_search_symbols(query, limit=30)`
- `bsl_index_stats()`

Пример конфигурации MCP-клиента:
```json
{
  "mcpServers": {
    "bsl-index": {
      "command": "D:\\projects\\bsl-max\\.venv\\Scripts\\bsl-index.exe",
      "args": ["mcp", "--db", "D:\\projects\\bsl-max\\erp_index.sqlite"]
    }
  }
}
```

---

## Ограничения статического анализа

Индексатор принципиально не выполняет код 1С и не подменяет платформу; следующие явления не могут быть полностью вычислены статически и отражаются через `confidence < 1.0` и `gaps`:

1. **Полиморфизм и динамическая типизация**: вызовы методов на параметрах процедур с неизвестным типом (`Объект.Записать()`, `МенеджерОбъекта[Имя]`), передача модулей через структуры/соответствия между несколькими процедурами, динамическое вычисление имён через `Вычислить()` / `Выполнить()`.
2. **RLS (ограничения доступа на уровне записей)**: шаблоны ограничений доступа, роли и условия `ПриЗаполненииОграниченияДоступа` влияют на состав данных в запросах и права записи в рантайме, но не меняют статический граф вызовов.
3. **Расширения конфигурации (CFE)**: аннотации `&Перед`, `&После`, `&Вместо`, `&ИзменениеИКонтроль` из внешних расширений не входят в базовую выгрузку `src/` и требуют отдельного анализа поверх объединённого дерева расширений.
4. **Рантайм-условия, функциональные опции и отложенное проведение**: ветвления по функциональным опциям (`ПолучитьФункциональнуюОпцию`), параметрам учётной политики, статусам документа, `ОбменДанными.Загрузка` и отложенному формированию движений (`ЗаданияКРасчетуСебестоимости` / регламентные задания) статически не вычисляются — в графе видны все потенциально достижимые ветки.

---

## Запуск тестов

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
