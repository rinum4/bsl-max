"""Pass 1: Streaming XML Metadata Pass with incremental sha256 + mtime tracking."""

from __future__ import annotations

import json
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from bsl_index.models import IndexStats
from bsl_index.utils import (
    normalize_rel_path,
    sha256_file,
    strip_xml_prefix,
    utc_now_iso,
)

# Directories scanned in Metadata Pass -> (obj_type, file_kind)
METADATA_DIRS: list[tuple[str, str, str]] = [
    ("Documents", "Document", "xml:Document"),
    ("AccumulationRegisters", "AccumulationRegister", "xml:AccumulationRegister"),
    ("InformationRegisters", "InformationRegister", "xml:InformationRegister"),
    ("AccountingRegisters", "AccountingRegister", "xml:AccountingRegister"),
    ("CalculationRegisters", "CalculationRegister", "xml:CalculationRegister"),
    ("DefinedTypes", "DefinedType", "xml:DefinedType"),
    ("EventSubscriptions", "EventSubscription", "xml:EventSubscription"),
    ("CommonModules", "CommonModule", "xml:CommonModule"),
]


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def parse_document_xml(xml_path: Path, src_root: Path) -> dict[str, Any]:
    """Stream-parse Documents/<Doc>.xml using ET.iterparse."""
    name = xml_path.stem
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
            if depth == 3 and stack[1] == "Document" and tag == "Properties":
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
            "attributes": attributes,
            "tabular_sections": tabular_sections,
        },
    }


def parse_register_xml(xml_path: Path, obj_type: str) -> dict[str, Any]:
    """Stream-parse AccumulationRegister / InformationRegister / etc. XML."""
    name = xml_path.stem
    write_mode: str | None = None
    register_type: str | None = None
    periodicity: str | None = None

    stack: list[str] = []
    in_props = False

    for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = _local_tag(elem.tag)
        if event == "start":
            stack.append(tag)
            if len(stack) == 3 and tag == "Properties":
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
    extra: dict[str, Any] = {}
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
    flags: dict[str, bool] = {}

    stack: list[str] = []
    in_props = False
    for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = _local_tag(elem.tag)
        if event == "start":
            stack.append(tag)
            if len(stack) == 3 and tag == "Properties":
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
    members: list[tuple[str, str]] = []

    stack: list[str] = []
    in_props = False
    in_type = False

    for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = _local_tag(elem.tag)
        if event == "start":
            stack.append(tag)
            depth = len(stack)
            if depth == 3 and tag == "Properties":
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
    event_name = ""
    handler_raw = ""
    sources: list[tuple[str, str]] = []  # (raw_kind, raw_source)

    stack: list[str] = []
    in_props = False
    in_source = False

    for event, elem in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = _local_tag(elem.tag)
        if event == "start":
            stack.append(tag)
            depth = len(stack)
            if depth == 3 and tag == "Properties":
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
        "event_name": event_name,
        "handler_module": handler_module,
        "handler_method": handler_method,
        "sources": sources,
        "line_no": line_no,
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
                # Keep unresolved DefinedType reference rather than dropping silently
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
    """Run incremental Metadata Pass over top-level metadata XML files.

    Returns True if any metadata XML changed (added, updated, or deleted).
    """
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

            # File is new or changed -> parse and upsert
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
                    INSERT OR REPLACE INTO metadata_objects(obj_type, name, xml_path)
                    VALUES (?, ?, ?)
                    """,
                    ("DefinedType", parsed["name"], rel_path),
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
                    INSERT OR REPLACE INTO metadata_objects(obj_type, name, xml_path)
                    VALUES (?, ?, ?)
                    """,
                    ("EventSubscription", parsed["name"], rel_path),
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

    # Handle deleted XML files
    deleted_paths = set(existing_xml.keys()) - seen_paths
    if deleted_paths:
        any_changed = True
        for del_path in deleted_paths:
            stats.files_deleted += 1
            file_id = existing_xml[del_path][0]
            # Clean up register_records for deleted documents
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
