"""Read-only discovery services for index manifest, exact entity lookup, bounded Unicode search, and metadata (BSL-002/002R)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from bsl_index import __version__ as APP_VERSION
from bsl_index.identity import UNKNOWN
from bsl_index.metadata_pass import METADATA_DIRS, build_coverage_model
from bsl_index.utils import normalize_display_path

CONTRACT_VERSION = "0.2.1"
SUPPORTED_METADATA_TYPES: tuple[str, ...] = tuple(obj_type for _, obj_type, _ in METADATA_DIRS)
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_QUERY_LEN = 256
MAX_EXTRA_JSON_BYTES = 65536


def _clamp_limit(limit: int) -> tuple[int, bool]:
    if limit < 1:
        return (DEFAULT_LIMIT, True)
    if limit > MAX_LIMIT:
        return (MAX_LIMIT, True)
    return (limit, False)


def _entity_ref(obj_type: str, name: str) -> str:
    """Local entity reference within a single index (NOT a global cross-config identity)."""
    return f"{obj_type}.{name}"


def _unicode_casefold(val: str | None) -> str | None:
    return val.casefold() if isinstance(val, str) else val


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def get_discovery_context(conn: sqlite3.Connection) -> dict[str, Any]:
    """Lightweight meta_info query returning configuration- and revision-scoped context."""
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta_info")}
    is_legacy = "index_build_fingerprint" not in meta
    xml_status = meta.get("configuration_xml_status", UNKNOWN if is_legacy else "MISSING")
    cfg_name = meta.get("configuration_name", UNKNOWN)
    cfg_uuid = meta.get("configuration_uuid", UNKNOWN)
    cfg_ver = meta.get("configuration_version", UNKNOWN)
    identity_complete = (
        xml_status == "PARSED"
        and all(v != UNKNOWN for v in (cfg_name, cfg_uuid, cfg_ver))
    )
    limitations: list[str] = []
    if is_legacy:
        limitations.append("Legacy index: BSL-002 identity and fingerprint keys are absent.")
    if xml_status in ("MALFORMED", "UNREADABLE", "UNEXPECTED_STRUCTURE"):
        limitations.append(f"Configuration.xml status is {xml_status}; identity is not verified.")

    return {
        "legacy_index": is_legacy,
        "configuration_context": {
            "configuration_name": cfg_name,
            "configuration_uuid": cfg_uuid,
            "configuration_version": cfg_ver,
            "configuration_xml_status": xml_status,
        },
        "revision_context": {
            "source_revision": meta.get("source_revision", UNKNOWN),
            "indexed_source_content_digest": meta.get("indexed_source_content_digest", UNKNOWN),
            "index_build_fingerprint": meta.get("index_build_fingerprint", UNKNOWN),
        },
        "identity_completeness": "COMPLETE" if identity_complete else "PARTIAL_OR_UNKNOWN",
        "scope_limitations": limitations,
    }


def get_index_manifest(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return a read-only manifest describing configuration identity, revisions, counts, and coverage."""
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta_info")}
    is_legacy = "index_build_fingerprint" not in meta

    counts_by_type = {
        r["obj_type"]: int(r["c"])
        for r in conn.execute("SELECT obj_type, COUNT(*) AS c FROM metadata_objects GROUP BY obj_type ORDER BY obj_type")
    }
    tables = [
        "files",
        "metadata_objects",
        "defined_type_members",
        "subscriptions",
        "register_records",
        "symbols",
        "calls",
        "edges",
        "gaps",
    ]
    counts = {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in tables}

    limitations: list[str] = []
    if is_legacy:
        limitations.append("Legacy index: BSL-002 identity and fingerprint keys are absent.")
    raw_lims = meta.get("configuration_identity_limitations")
    if raw_lims:
        try:
            limitations.extend(json.loads(raw_lims))
        except json.JSONDecodeError:
            limitations.append(str(raw_lims))
    limitations.append(f"Metadata indexing covers {len(SUPPORTED_METADATA_TYPES)} object types only.")
    limitations.append("Configuration.xml is outside the indexed_files digest scope unless explicitly indexed.")

    xml_status = meta.get("configuration_xml_status", UNKNOWN if is_legacy else "MISSING")
    cfg_identity = {
        "system_identity": meta.get("system_identity", UNKNOWN),
        "configuration_name": meta.get("configuration_name", UNKNOWN),
        "configuration_uuid": meta.get("configuration_uuid", UNKNOWN),
        "configuration_version": meta.get("configuration_version", UNKNOWN),
        "configuration_edition": meta.get("configuration_edition", UNKNOWN),
        "configuration_compatibility_mode": meta.get("configuration_compatibility_mode", UNKNOWN),
        "configuration_xml_status": xml_status,
        "customization_identity": meta.get("customization_identity", UNKNOWN),
        "extension_identity": meta.get("extension_identity", UNKNOWN),
    }
    identity_complete = (
        xml_status == "PARSED"
        and all(cfg_identity[k] != UNKNOWN for k in ("configuration_name", "configuration_uuid", "configuration_version"))
    )

    missing_hashes = meta.get("indexed_source_missing_hash_count")
    return {
        "contract_version": CONTRACT_VERSION,
        "application_version": meta.get("app_version", APP_VERSION),
        "schema_version": meta.get("schema_version", UNKNOWN),
        "legacy_index": is_legacy,
        "configuration_identity": cfg_identity,
        "identity_completeness": "COMPLETE" if identity_complete else "PARTIAL_OR_UNKNOWN",
        "revisions": {
            "source_revision": meta.get("source_revision", UNKNOWN),
            "indexed_source_content_digest": meta.get("indexed_source_content_digest", UNKNOWN),
            "indexed_source_digest_algorithm": meta.get("indexed_source_digest_algorithm", UNKNOWN),
            "indexed_source_digest_version": meta.get("indexed_source_digest_version", UNKNOWN),
            "indexed_source_digest_scope": meta.get("indexed_source_digest_scope", "indexed_files"),
            "indexed_source_file_count": int(meta["indexed_source_file_count"]) if meta.get("indexed_source_file_count") else None,
            "indexed_source_missing_hash_count": int(missing_hashes) if missing_hashes is not None else None,
            "indexed_source_digest_completeness": meta.get("indexed_source_digest_completeness", UNKNOWN),
            "index_build_fingerprint": meta.get("index_build_fingerprint", UNKNOWN),
            "rules_hash": meta.get("rules_hash", UNKNOWN),
            "indexing_timestamp": meta.get("last_indexed_at", UNKNOWN),
        },
        "coverage": {
            "supported_metadata_types": list(SUPPORTED_METADATA_TYPES),
            "present_metadata_types": sorted(counts_by_type.keys()),
            "counts_by_metadata_type": counts_by_type,
            "implementation_coverage_model": build_coverage_model(),
            "coverage_note": "supported_metadata_types and implementation_coverage_model reflect app capabilities, NOT guaranteed presence in this index.",
        },
        "counts": counts,
        "known_limitations": limitations,
    }


def get_entity(conn: sqlite3.Connection, obj_type: str, name: str) -> dict[str, Any]:
    """Exact lookup by (obj_type, name) in metadata_objects with configuration-scoped context."""
    ctx = get_discovery_context(conn)
    ot = (obj_type or "").strip()
    nm = (name or "").strip()
    if not ot or not nm or len(ot) > MAX_QUERY_LEN or len(nm) > MAX_QUERY_LEN:
        return {"contract_version": CONTRACT_VERSION, "status": "INVALID_REQUEST", "context": ctx, "entity": None}

    if ot not in SUPPORTED_METADATA_TYPES:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "UNSUPPORTED_METADATA_TYPE",
            "obj_type": ot,
            "name": nm,
            "supported_metadata_types": list(SUPPORTED_METADATA_TYPES),
            "context": ctx,
            "entity": None,
        }

    row = conn.execute(
        """
        SELECT id, obj_type, name, xml_path, posting, write_mode,
               has_manager_module, has_object_module, has_recordset_module
        FROM metadata_objects
        WHERE obj_type = ? AND name = ?
        """,
        (ot, nm),
    ).fetchone()
    if row is None:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "NOT_FOUND_IN_INDEX",
            "obj_type": ot,
            "name": nm,
            "note": "Absence in index does not prove absence in the full configuration.",
            "context": ctx,
            "entity": None,
        }

    local_ref = _entity_ref(row["obj_type"], row["name"])
    return {
        "contract_version": CONTRACT_VERSION,
        "status": "FOUND",
        "context": ctx,
        "entity": {
            "entity_ref": local_ref,
            "entity_local_ref": local_ref,
            "obj_type": row["obj_type"],
            "name": row["name"],
            "xml_path": normalize_display_path(row["xml_path"]),
            "posting": row["posting"],
            "write_mode": row["write_mode"],
            "has_manager_module": None if row["has_manager_module"] is None else bool(row["has_manager_module"]),
            "has_object_module": None if row["has_object_module"] is None else bool(row["has_object_module"]),
            "has_recordset_module": None if row["has_recordset_module"] is None else bool(row["has_recordset_module"]),
        },
    }


def search_entities(
    conn: sqlite3.Connection,
    query: str = "",
    obj_type: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Bounded deterministic Unicode-aware literal substring search over metadata_objects."""
    conn.create_function("casefold", 1, _unicode_casefold, deterministic=True)
    ctx = get_discovery_context(conn)
    q = (query or "").strip()
    if len(q) > MAX_QUERY_LEN:
        return {"contract_version": CONTRACT_VERSION, "status": "INVALID_REQUEST", "context": ctx, "items": []}

    ot = obj_type.strip() if obj_type else None
    if ot and ot not in SUPPORTED_METADATA_TYPES:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "UNSUPPORTED_METADATA_TYPE",
            "supported_metadata_types": list(SUPPORTED_METADATA_TYPES),
            "context": ctx,
            "items": [],
        }

    eff_limit, limit_clamped = _clamp_limit(limit)
    fetch_limit = eff_limit + 1

    clauses: list[str] = []
    params: list[Any] = []
    if ot:
        clauses.append("obj_type = ?")
        params.append(ot)
    if q:
        clauses.append("casefold(name) LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(q.casefold())}%")

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT obj_type, name, xml_path
        FROM metadata_objects
        {where_sql}
        ORDER BY obj_type, name
        LIMIT ?
        """,
        (*params, fetch_limit),
    ).fetchall()

    truncated = len(rows) > eff_limit
    items = [
        {
            "entity_ref": _entity_ref(r["obj_type"], r["name"]),
            "entity_local_ref": _entity_ref(r["obj_type"], r["name"]),
            "obj_type": r["obj_type"],
            "name": r["name"],
            "xml_path": normalize_display_path(r["xml_path"]),
        }
        for r in rows[:eff_limit]
    ]
    return {
        "contract_version": CONTRACT_VERSION,
        "status": "OK",
        "context": ctx,
        "query": q,
        "obj_type": ot,
        "count": len(items),
        "applied_limit": eff_limit,
        "limit_clamped": limit_clamped,
        "has_more": truncated,
        "truncated": truncated,
        "items": items,
    }


def _bounded_collection(rows: list[Any], limit: int) -> dict[str, Any]:
    truncated = len(rows) > limit
    sliced = rows[:limit]
    return {
        "returned_count": len(sliced),
        "applied_limit": limit,
        "has_more": truncated,
        "truncated": truncated,
        "items": sliced,
    }


def get_metadata(
    conn: sqlite3.Connection,
    obj_type: str,
    name: str,
    collection_limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Return available extracted metadata with explicit field_status and collection bounds."""
    base = get_entity(conn, obj_type, name)
    if base["status"] != "FOUND":
        return base

    eff_limit, _ = _clamp_limit(collection_limit)
    fetch_limit = eff_limit + 1
    entity = base["entity"]
    ot = entity["obj_type"]
    nm = entity["name"]

    row = conn.execute(
        "SELECT extra_json FROM metadata_objects WHERE obj_type = ? AND name = ?",
        (ot, nm),
    ).fetchone()
    extra: dict[str, Any] = {}
    extra_status = "NOT_EXTRACTED"
    if row and row["extra_json"] is not None:
        raw_extra = row["extra_json"]
        if len(raw_extra.encode("utf-8")) > MAX_EXTRA_JSON_BYTES:
            extra_status = "TRUNCATED"
        else:
            try:
                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    extra = parsed
                    extra_status = "AVAILABLE"
                else:
                    extra_status = "INVALID_DATA"
            except json.JSONDecodeError:
                extra_status = "INVALID_DATA"

    details: dict[str, Any] = {"extra": extra}
    collection_bounds: dict[str, Any] = {}
    if ot == "Document":
        reg_rows = conn.execute(
            "SELECT reg_type, reg_name FROM register_records WHERE lower(doc_name) = lower(?) ORDER BY reg_type, reg_name LIMIT ?",
            (nm, fetch_limit),
        ).fetchall()
        b = _bounded_collection([f"{r['reg_type']}.{r['reg_name']}" for r in reg_rows], eff_limit)
        details["register_records"] = b["items"]
        collection_bounds["register_records"] = {k: b[k] for k in ("returned_count", "applied_limit", "has_more", "truncated")}
    elif ot == "DefinedType":
        m_rows = conn.execute(
            "SELECT member_type, member_name FROM defined_type_members WHERE lower(defined_type) = lower(?) ORDER BY member_type, member_name LIMIT ?",
            (nm, fetch_limit),
        ).fetchall()
        b = _bounded_collection([f"{r['member_type']}.{r['member_name']}" for r in m_rows], eff_limit)
        details["members"] = b["items"]
        collection_bounds["members"] = {k: b[k] for k in ("returned_count", "applied_limit", "has_more", "truncated")}
    elif ot == "EventSubscription":
        s_rows = conn.execute(
            "SELECT event_name, source_kind, source_type, handler_module, handler_method FROM subscriptions WHERE lower(name) = lower(?) ORDER BY source_type, event_name LIMIT ?",
            (nm, fetch_limit),
        ).fetchall()
        b = _bounded_collection([dict(r) for r in s_rows], eff_limit)
        details["subscriptions"] = b["items"]
        collection_bounds["subscriptions"] = {k: b[k] for k in ("returned_count", "applied_limit", "has_more", "truncated")}

    # BSL-004M: Apply deterministic bounds to extracted extra_json collections
    for coll_key in ("attributes", "tabular_sections", "enum_values", "forms", "commands", "content", "characteristic_type"):
        raw_coll = extra.get(coll_key)
        if isinstance(raw_coll, list):
            truncated_coll = len(raw_coll) > eff_limit
            sliced_coll = raw_coll[:eff_limit]
            details[coll_key] = sliced_coll
            extra[coll_key] = sliced_coll
            collection_bounds[coll_key] = {
                "returned_count": len(sliced_coll),
                "applied_limit": eff_limit,
                "has_more": truncated_coll,
                "truncated": truncated_coll,
            }

    uuid_val = extra.get("uuid") if isinstance(extra.get("uuid"), str) and extra.get("uuid") else UNKNOWN
    extraction_status = extra.get("extraction_status", "AVAILABLE" if extra_status == "AVAILABLE" else extra_status)

    return {
        "contract_version": CONTRACT_VERSION,
        "status": "FOUND",
        "context": base["context"],
        "entity": entity,
        "metadata": details,
        "collection_bounds": collection_bounds,
        "field_status": {
            "extra_json": extra_status,
            "extraction_status": extraction_status,
            "uuid": "AVAILABLE" if uuid_val != UNKNOWN else "UNKNOWN",
            "synonym": "AVAILABLE" if "synonym" in extra else "NOT_EXTRACTED",
            "attributes": "AVAILABLE" if "attributes" in extra else "NOT_EXTRACTED",
            "tabular_sections": "AVAILABLE" if "tabular_sections" in extra else "NOT_EXTRACTED",
            "enum_values": "AVAILABLE" if "enum_values" in extra else "NOT_EXTRACTED",
            "forms": "AVAILABLE" if "forms" in extra else "NOT_EXTRACTED",
            "commands": "AVAILABLE" if "commands" in extra else "NOT_EXTRACTED",
            "content": "AVAILABLE" if "content" in extra else "NOT_EXTRACTED",
            "register_records": "AVAILABLE" if ot == "Document" else "NOT_APPLICABLE",
        },
        "uuid": uuid_val,
    }
