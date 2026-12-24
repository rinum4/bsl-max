"""Configuration identity extraction and deterministic revision fingerprinting (BSL-002)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional

from bsl_index import __version__ as APP_VERSION
from bsl_index.schema import SCHEMA_VERSION
from bsl_index.utils import normalize_display_path

DIGEST_ALGORITHM = "sha256"
DIGEST_VERSION = "v1"
UNKNOWN = "UNKNOWN"


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[1] if "}" in tag else tag


def parse_configuration_xml(src_root: Path) -> dict[str, Any]:
    """Namespace-aware extraction of Configuration.xml identity fields.

    Never substitutes directory basename or indexing timestamp for missing fields.
    """
    cfg_path = src_root / "Configuration.xml"
    result: dict[str, Any] = {
        "configuration_xml_status": "MISSING",
        "configuration_name": UNKNOWN,
        "configuration_uuid": UNKNOWN,
        "configuration_version": UNKNOWN,
        "configuration_compatibility_mode": UNKNOWN,
        "configuration_identity_limitations": [],
    }
    if not cfg_path.is_file():
        result["configuration_identity_limitations"].append("Configuration.xml not found in src_root")
        return result

    try:
        stack: list[str] = []
        in_cfg = False
        in_props = False
        for event, elem in ET.iterparse(str(cfg_path), events=("start", "end")):
            tag = _local_tag(elem.tag)
            if event == "start":
                stack.append(tag)
                if tag == "Configuration" and len(stack) == 2:
                    in_cfg = True
                    uuid_attr = elem.attrib.get("uuid") or elem.attrib.get("UUID")
                    if uuid_attr and uuid_attr.strip():
                        result["configuration_uuid"] = uuid_attr.strip()
                elif in_cfg and tag == "Properties" and len(stack) == 3:
                    in_props = True
            else:
                if in_props and len(stack) == 4:
                    text = (elem.text or "").strip()
                    if text:
                        if tag == "Name":
                            result["configuration_name"] = text
                        elif tag == "Version":
                            result["configuration_version"] = text
                        elif tag == "CompatibilityMode":
                            result["configuration_compatibility_mode"] = text
                elif in_props and tag == "Properties" and len(stack) == 3:
                    in_props = False
                elif in_cfg and tag == "Configuration" and len(stack) == 2:
                    in_cfg = False
                if len(stack) >= 4:
                    elem.clear()
                stack.pop()
        result["configuration_xml_status"] = "PARSED"
    except ET.ParseError as exc:
        result["configuration_xml_status"] = "MALFORMED"
        result["configuration_name"] = UNKNOWN
        result["configuration_uuid"] = UNKNOWN
        result["configuration_version"] = UNKNOWN
        result["configuration_compatibility_mode"] = UNKNOWN
        result["configuration_identity_limitations"].append(f"Malformed Configuration.xml: {exc}")
        return result
    except OSError as exc:
        result["configuration_xml_status"] = "UNREADABLE"
        result["configuration_name"] = UNKNOWN
        result["configuration_uuid"] = UNKNOWN
        result["configuration_version"] = UNKNOWN
        result["configuration_compatibility_mode"] = UNKNOWN
        result["configuration_identity_limitations"].append(f"Unreadable Configuration.xml: {exc}")
        return result

    if not in_cfg and result["configuration_name"] == UNKNOWN and result["configuration_uuid"] == UNKNOWN:
        result["configuration_xml_status"] = "UNEXPECTED_STRUCTURE"
        result["configuration_identity_limitations"].append("Configuration element not found in well-formed XML")

    for field_name in ("configuration_name", "configuration_uuid", "configuration_version"):
        if result[field_name] == UNKNOWN:
            result["configuration_identity_limitations"].append(f"{field_name} not present in Configuration.xml")

    return result


def compute_indexed_source_content_digest(conn: sqlite3.Connection) -> dict[str, Any]:
    """Compute a deterministic SHA-256 over canonically sorted indexed files(path, sha256)."""
    rows = conn.execute("SELECT path, sha256 FROM files").fetchall()
    entries: list[list[str]] = []
    missing_hash_count = 0
    for r in rows:
        norm_path = normalize_display_path(r["path"])
        sha = (r["sha256"] or "").strip().lower()
        if not sha:
            missing_hash_count += 1
            sha = ""
        entries.append([norm_path, sha])
    entries.sort(key=lambda pair: pair[0])

    payload = json.dumps(
        {
            "digest_version": DIGEST_VERSION,
            "scope": "indexed_files",
            "entries": entries,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    return {
        "indexed_source_content_digest": digest,
        "digest_algorithm": DIGEST_ALGORITHM,
        "digest_version": DIGEST_VERSION,
        "digest_scope": "indexed_files",
        "included_file_count": len(entries),
        "missing_hash_count": missing_hash_count,
    }


def compute_index_build_fingerprint(
    source_content_digest: str,
    rules_hash: str,
    schema_version: int = SCHEMA_VERSION,
    app_version: str = APP_VERSION,
) -> str:
    """Deterministic build fingerprint excluding indexing timestamp."""
    payload = json.dumps(
        {
            "digest_version": DIGEST_VERSION,
            "indexed_source_content_digest": source_content_digest,
            "rules_hash": rules_hash,
            "schema_version": int(schema_version),
            "app_version": app_version,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def persist_identity_metadata(
    conn: sqlite3.Connection,
    src_root: Path,
    rules_hash: str,
    source_revision: Optional[str] = None,
) -> dict[str, str]:
    """Write additive configuration identity and deterministic revision keys to meta_info."""
    cfg = parse_configuration_xml(src_root)
    src_digest = compute_indexed_source_content_digest(conn)
    build_fp = compute_index_build_fingerprint(
        source_content_digest=src_digest["indexed_source_content_digest"],
        rules_hash=rules_hash,
        schema_version=SCHEMA_VERSION,
        app_version=APP_VERSION,
    )

    kv: dict[str, str] = {
        "app_version": APP_VERSION,
        "configuration_xml_status": cfg["configuration_xml_status"],
        "configuration_name": cfg["configuration_name"],
        "configuration_uuid": cfg["configuration_uuid"],
        "configuration_version": cfg["configuration_version"],
        "configuration_compatibility_mode": cfg["configuration_compatibility_mode"],
        "configuration_identity_limitations": json.dumps(
            cfg["configuration_identity_limitations"], ensure_ascii=False
        ),
        "source_revision": source_revision if source_revision else UNKNOWN,
        "indexed_source_content_digest": src_digest["indexed_source_content_digest"],
        "indexed_source_digest_algorithm": src_digest["digest_algorithm"],
        "indexed_source_digest_version": DIGEST_VERSION,
        "indexed_source_digest_scope": src_digest["digest_scope"],
        "indexed_source_file_count": str(src_digest["included_file_count"]),
        "indexed_source_missing_hash_count": str(src_digest["missing_hash_count"]),
        "indexed_source_digest_completeness": "COMPLETE" if src_digest["missing_hash_count"] == 0 else "PARTIAL_MISSING_HASHES",
        "index_build_fingerprint": build_fp,
    }
    for k, v in kv.items():
        conn.execute("INSERT OR REPLACE INTO meta_info(key, value) VALUES(?, ?)", (k, v))
    return kv
