"""Read-only, revision-aware, bounded module, symbol, and source retrieval services (BSL-003).

Reuses the existing SQLite `files` and `symbols` representations and BSL-002R
`get_discovery_context()` without duplicating full source code in SQLite or
introducing a new indexer.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from pathlib import Path
from typing import Any, Optional

from bsl_index.discovery import (
    MAX_QUERY_LEN,
    SUPPORTED_METADATA_TYPES,
    _escape_like,
    _unicode_casefold,
    get_discovery_context,
)
from bsl_index.utils import DIR_TO_META_TYPE, normalize_display_path

CONTRACT_VERSION = "0.3.0"

# Resource governance bounds (Phase H)
DEFAULT_COLLECTION_LIMIT = 50
MAX_COLLECTION_LIMIT = 200
DEFAULT_SOURCE_LINE_LIMIT = 200
MAX_SOURCE_LINE_LIMIT = 1000
MAX_RETURNED_SOURCE_BYTES = 65536
MAX_SOURCE_FILE_BYTES = 16777216  # 16 MiB
ALLOWED_SOURCE_EXTENSIONS: frozenset[str] = frozenset({".bsl"})

# Windows file attribute flag for reparse points (symlinks, junctions, mount points)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_KNOWN_META_TYPES = frozenset(DIR_TO_META_TYPE.values())

_SYMBOL_REF_RE = re.compile(
    r"^(?P<module_ref>.+?)::(?P<sym_kind>procedure|function)::(?P<sym_name>.+?)@(?P<line_start>\d+)-(?P<line_end>\d+)$",
    re.IGNORECASE,
)


def _clamp_collection_limit(limit: int) -> tuple[int, bool]:
    if limit < 1:
        return (DEFAULT_COLLECTION_LIMIT, True)
    if limit > MAX_COLLECTION_LIMIT:
        return (MAX_COLLECTION_LIMIT, True)
    return (int(limit), False)


def _looks_like_filesystem_path(value: str) -> bool:
    """Detect attempts to pass raw absolute paths or traversal sequences via reference args."""
    s = value.strip()
    if not s:
        return False
    if "\x00" in s:
        return True
    if s.startswith(("/", "\\")):
        return True
    if re.match(r"^[A-Za-z]:[/\\]?", s):
        return True
    norm = s.replace("\\", "/")
    parts = norm.split("/")
    if ".." in parts:
        return True
    return False


def _derive_entity_local_ref(owner_ref: Optional[str]) -> Optional[str]:
    if not owner_ref:
        return None
    parts = owner_ref.split(".")
    if len(parts) >= 2 and parts[0] in _KNOWN_META_TYPES:
        return f"{parts[0]}.{parts[1]}"
    return None


def _build_module_record(row: sqlite3.Row) -> dict[str, Any]:
    internal_id = int(row["id"])
    owner_ref = row["owner_ref"]
    module_local_ref = owner_ref if owner_ref else f"file:{internal_id}"
    sha = (row["sha256"] or "").strip().lower()
    return {
        "internal_file_id": internal_id,
        "module_local_ref": module_local_ref,
        "entity_local_ref": _derive_entity_local_ref(owner_ref),
        "module_name": row["module_name"],
        "module_type": row["module_kind"],
        "indexed_relative_path": normalize_display_path(row["path"]),
        "indexed_content_hash": sha if sha else None,
        "size_bytes": int(row["size_bytes"]) if row["size_bytes"] is not None else None,
    }


def _build_symbol_ref(module_local_ref: str, sym_kind: str, sym_name: str, line_start: Optional[int], line_end: Optional[int]) -> str:
    ls = int(line_start) if line_start is not None else 0
    le = int(line_end) if line_end is not None else 0
    return f"{module_local_ref}::{sym_kind}::{sym_name}@{ls}-{le}"


def _build_symbol_record(row: sqlite3.Row) -> dict[str, Any]:
    internal_file_id = int(row["file_id"])
    owner_ref = row["owner_ref"]
    module_local_ref = owner_ref if owner_ref else f"file:{internal_file_id}"
    line_start = int(row["line_start"]) if row["line_start"] is not None else None
    line_end = int(row["line_end"]) if row["line_end"] is not None else None
    sym_kind = row["sym_kind"]
    sym_name = row["name"]
    is_export_raw = row["is_export"]
    is_export = None if is_export_raw is None else bool(is_export_raw)
    sha = (row["sha256"] or "").strip().lower()

    boundaries_valid = (
        line_start is not None
        and line_end is not None
        and line_start >= 1
        and line_end >= line_start
    )

    return {
        "internal_symbol_id": int(row["id"]),
        "symbol_local_ref": _build_symbol_ref(module_local_ref, sym_kind, sym_name, line_start, line_end),
        "module_local_ref": module_local_ref,
        "entity_local_ref": _derive_entity_local_ref(owner_ref),
        "internal_file_id": internal_file_id,
        "indexed_relative_path": normalize_display_path(row["path"]),
        "indexed_content_hash": sha if sha else None,
        "symbol_name": sym_name,
        "symbol_kind": sym_kind,
        "is_export": is_export,
        "directive": row["directive"],
        "parameters": row["params"],
        "source_location": {
            "line_base": 1,
            "end_inclusive": True,
            "includes_declaration": True,
            "includes_ending": True,
            "includes_directive": False,
            "line_start": line_start,
            "line_end": line_end,
            "boundaries_valid": boundaries_valid,
        },
        "runtime_execution_proven": False,
    }


def _resolve_module_row(
    conn: sqlite3.Connection,
    module_ref: str,
) -> tuple[str, Optional[sqlite3.Row], list[dict[str, Any]]]:
    """Resolve a module_local_ref or indexed_relative_path to a single `files` row."""
    ref = (module_ref or "").strip()
    if not ref or len(ref) > MAX_QUERY_LEN:
        return ("INVALID_REQUEST", None, [])
    if _looks_like_filesystem_path(ref):
        return ("INVALID_REQUEST", None, [])

    if ref.startswith("file:"):
        raw_id = ref[5:]
        if not raw_id.isdigit():
            return ("INVALID_REQUEST", None, [])
        row = conn.execute(
            "SELECT id, path, sha256, size_bytes, owner_ref, module_name, module_kind FROM files WHERE kind = 'bsl' AND id = ?",
            (int(raw_id),),
        ).fetchone()
        if row is None:
            return ("NOT_FOUND_IN_INDEX", None, [])
        return ("FOUND", row, [])

    norm_ref = normalize_display_path(ref)
    rows = conn.execute(
        """
        SELECT id, path, sha256, size_bytes, owner_ref, module_name, module_kind
        FROM files
        WHERE kind = 'bsl' AND (owner_ref = ? OR path = ?)
        ORDER BY id
        LIMIT 5
        """,
        (ref, norm_ref),
    ).fetchall()

    if not rows:
        # Case-insensitive fallback check for Cyrillic/Latin module refs
        rows = conn.execute(
            """
            SELECT id, path, sha256, size_bytes, owner_ref, module_name, module_kind
            FROM files
            WHERE kind = 'bsl' AND (lower(owner_ref) = lower(?) OR lower(path) = lower(?))
            ORDER BY id
            LIMIT 5
            """,
            (ref, norm_ref),
        ).fetchall()

    if not rows:
        return ("NOT_FOUND_IN_INDEX", None, [])
    if len(rows) > 1:
        return ("AMBIGUOUS", None, [_build_module_record(r) for r in rows])
    return ("FOUND", rows[0], [])


def list_modules(
    conn: sqlite3.Connection,
    entity_ref: Optional[str] = None,
    obj_type: Optional[str] = None,
    entity_name: Optional[str] = None,
    module_type: Optional[str] = None,
    module_name: Optional[str] = None,
    limit: int = DEFAULT_COLLECTION_LIMIT,
) -> dict[str, Any]:
    """Bounded discovery of indexed BSL modules with configuration/revision context."""
    conn.create_function("casefold", 1, _unicode_casefold, deterministic=True)
    ctx = get_discovery_context(conn)

    for label, val in (
        ("entity_ref", entity_ref),
        ("obj_type", obj_type),
        ("entity_name", entity_name),
        ("module_type", module_type),
        ("module_name", module_name),
    ):
        if val is not None and len(val) > MAX_QUERY_LEN:
            return {
                "contract_version": CONTRACT_VERSION,
                "status": "INVALID_REQUEST",
                "context": ctx,
                "error": f"Parameter '{label}' exceeds max length {MAX_QUERY_LEN}.",
                "items": [],
            }
        if val is not None and _looks_like_filesystem_path(val):
            return {
                "contract_version": CONTRACT_VERSION,
                "status": "INVALID_REQUEST",
                "context": ctx,
                "error": f"Parameter '{label}' must not contain absolute paths or traversal segments.",
                "items": [],
            }

    if obj_type and obj_type.strip() not in _KNOWN_META_TYPES:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "UNSUPPORTED_ENTITY_TYPE",
            "context": ctx,
            "obj_type": obj_type.strip(),
            "supported_metadata_types": list(SUPPORTED_METADATA_TYPES),
            "items": [],
        }

    eff_limit, limit_clamped = _clamp_collection_limit(limit)
    fetch_limit = eff_limit + 1

    clauses: list[str] = ["kind = 'bsl'"]
    params: list[Any] = []

    if entity_ref and entity_ref.strip():
        er = entity_ref.strip()
        if "." in er:
            et = er.split(".", 1)[0]
            if et not in _KNOWN_META_TYPES:
                return {
                    "contract_version": CONTRACT_VERSION,
                    "status": "UNSUPPORTED_ENTITY_TYPE",
                    "context": ctx,
                    "entity_ref": er,
                    "supported_metadata_types": list(SUPPORTED_METADATA_TYPES),
                    "items": [],
                }
        clauses.append("(owner_ref = ? OR owner_ref LIKE ? ESCAPE '\\')")
        params.extend([er, f"{_escape_like(er)}.%"])

    if obj_type and obj_type.strip():
        ot = obj_type.strip()
        clauses.append("owner_ref LIKE ? ESCAPE '\\'")
        params.append(f"{_escape_like(ot)}.%")

    if entity_name and entity_name.strip():
        en = entity_name.strip()
        clauses.append("casefold(module_name) = ?")
        params.append(en.casefold())

    if module_type and module_type.strip():
        mt = module_type.strip()
        clauses.append("casefold(module_kind) = ?")
        params.append(mt.casefold())

    if module_name and module_name.strip():
        mn = module_name.strip()
        clauses.append("casefold(module_name) LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(mn.casefold())}%")

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT id, path, sha256, size_bytes, owner_ref, module_name, module_kind
        FROM files
        WHERE {where_sql}
        ORDER BY COALESCE(owner_ref, path), path, id
        LIMIT ?
        """,
        (*params, fetch_limit),
    ).fetchall()

    truncated = len(rows) > eff_limit
    items = [_build_module_record(r) for r in rows[:eff_limit]]
    status = "FOUND" if items else "NOT_FOUND_IN_INDEX"

    return {
        "contract_version": CONTRACT_VERSION,
        "status": status,
        "context": ctx,
        "count": len(items),
        "applied_limit": eff_limit,
        "limit_clamped": limit_clamped,
        "has_more": truncated,
        "truncated": truncated,
        "items": items,
        "limitations": [
            "Only indexed BSL files are returned; absence in index does not prove absence in full configuration.",
            *ctx["scope_limitations"],
        ],
    }


def list_symbols(
    conn: sqlite3.Connection,
    module_ref: str,
    symbol_kind: Optional[str] = None,
    is_export: Optional[bool] = None,
    name_query: Optional[str] = None,
    limit: int = DEFAULT_COLLECTION_LIMIT,
) -> dict[str, Any]:
    """Bounded deterministic inventory of indexed symbols within a specific module."""
    conn.create_function("casefold", 1, _unicode_casefold, deterministic=True)
    ctx = get_discovery_context(conn)

    if name_query is not None and len(name_query) > MAX_QUERY_LEN:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "INVALID_REQUEST",
            "context": ctx,
            "items": [],
        }

    if symbol_kind is not None:
        sk = symbol_kind.strip().lower()
        if sk not in ("procedure", "function"):
            return {
                "contract_version": CONTRACT_VERSION,
                "status": "INVALID_REQUEST",
                "context": ctx,
                "error": "symbol_kind must be 'procedure' or 'function'.",
                "items": [],
            }
    else:
        sk = None

    m_status, mod_row, candidates = _resolve_module_row(conn, module_ref)
    if m_status != "FOUND" or mod_row is None:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": m_status,
            "context": ctx,
            "module_ref": module_ref,
            "candidates": candidates if candidates else None,
            "items": [],
        }

    eff_limit, limit_clamped = _clamp_collection_limit(limit)
    fetch_limit = eff_limit + 1

    clauses: list[str] = ["s.file_id = ?"]
    params: list[Any] = [int(mod_row["id"])]

    if sk:
        clauses.append("lower(s.sym_kind) = ?")
        params.append(sk)
    if is_export is not None:
        clauses.append("s.is_export = ?")
        params.append(1 if is_export else 0)
    if name_query and name_query.strip():
        clauses.append("casefold(s.name) LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(name_query.strip().casefold())}%")

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT s.id, s.file_id, s.name, s.sym_kind, s.is_export, s.directive,
               s.line_start, s.line_end, s.params,
               f.owner_ref, f.path, f.sha256
        FROM symbols s
        JOIN files f ON f.id = s.file_id
        WHERE {where_sql}
        ORDER BY s.line_start, s.name, s.id
        LIMIT ?
        """,
        (*params, fetch_limit),
    ).fetchall()

    truncated = len(rows) > eff_limit
    items = [_build_symbol_record(r) for r in rows[:eff_limit]]
    mod_rec = _build_module_record(mod_row)

    return {
        "contract_version": CONTRACT_VERSION,
        "status": "FOUND" if items else "NOT_FOUND_IN_INDEX",
        "context": ctx,
        "module": mod_rec,
        "count": len(items),
        "applied_limit": eff_limit,
        "limit_clamped": limit_clamped,
        "has_more": truncated,
        "truncated": truncated,
        "items": items,
        "limitations": [
            "Symbol presence does not prove runtime execution.",
            "Parser truncates extracted parameter lists at 200 characters.",
        ],
    }


def get_symbol(
    conn: sqlite3.Connection,
    module_ref: Optional[str] = None,
    symbol_name: Optional[str] = None,
    symbol_kind: Optional[str] = None,
    symbol_ref: Optional[str] = None,
) -> dict[str, Any]:
    """Exact lookup of a BSL symbol by symbol_ref or (module_ref, symbol_name, optional symbol_kind)."""
    conn.create_function("casefold", 1, _unicode_casefold, deterministic=True)
    ctx = get_discovery_context(conn)

    if symbol_ref is not None:
        sr = symbol_ref.strip()
        if not sr or len(sr) > MAX_QUERY_LEN * 2 or _looks_like_filesystem_path(sr):
            return {
                "contract_version": CONTRACT_VERSION,
                "status": "INVALID_REQUEST",
                "context": ctx,
                "symbol": None,
            }
        m = _SYMBOL_REF_RE.match(sr)
        if not m:
            return {
                "contract_version": CONTRACT_VERSION,
                "status": "INVALID_REQUEST",
                "context": ctx,
                "error": "Invalid symbol_ref format.",
                "symbol": None,
            }
        module_ref = m.group("module_ref")
        symbol_kind = m.group("sym_kind").lower()
        symbol_name = m.group("sym_name")
        target_ls: Optional[int] = int(m.group("line_start"))
        target_le: Optional[int] = int(m.group("line_end"))
    else:
        target_ls = None
        target_le = None

    if not module_ref or not symbol_name:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "INVALID_REQUEST",
            "context": ctx,
            "error": "Provide either symbol_ref or both module_ref and symbol_name.",
            "symbol": None,
        }

    if len(symbol_name) > MAX_QUERY_LEN or _looks_like_filesystem_path(symbol_name):
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "INVALID_REQUEST",
            "context": ctx,
            "symbol": None,
        }

    sk: Optional[str] = None
    if symbol_kind is not None:
        sk = symbol_kind.strip().lower()
        if sk not in ("procedure", "function"):
            return {
                "contract_version": CONTRACT_VERSION,
                "status": "INVALID_REQUEST",
                "context": ctx,
                "error": "symbol_kind must be 'procedure' or 'function'.",
                "symbol": None,
            }

    m_status, mod_row, mod_candidates = _resolve_module_row(conn, module_ref)
    if m_status != "FOUND" or mod_row is None:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": m_status,
            "context": ctx,
            "candidates": mod_candidates if mod_candidates else None,
            "symbol": None,
        }

    clauses = ["s.file_id = ?", "casefold(s.name) = ?"]
    params: list[Any] = [int(mod_row["id"]), symbol_name.strip().casefold()]
    if sk:
        clauses.append("lower(s.sym_kind) = ?")
        params.append(sk)
    if target_ls is not None and target_le is not None:
        clauses.append("s.line_start = ? AND s.line_end = ?")
        params.extend([target_ls, target_le])

    rows = conn.execute(
        f"""
        SELECT s.id, s.file_id, s.name, s.sym_kind, s.is_export, s.directive,
               s.line_start, s.line_end, s.params,
               f.owner_ref, f.path, f.sha256
        FROM symbols s
        JOIN files f ON f.id = s.file_id
        WHERE {' AND '.join(clauses)}
        ORDER BY s.line_start, s.id
        LIMIT 20
        """,
        tuple(params),
    ).fetchall()

    if not rows:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "NOT_FOUND_IN_INDEX",
            "context": ctx,
            "module": _build_module_record(mod_row),
            "symbol": None,
        }

    if len(rows) > 1:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "AMBIGUOUS",
            "context": ctx,
            "module": _build_module_record(mod_row),
            "symbol": None,
            "candidates": [_build_symbol_record(r) for r in rows],
            "note": "Multiple symbols matched within this module; specify symbol_ref or symbol_kind.",
        }

    sym_rec = _build_symbol_record(rows[0])
    limitations: list[str] = [
        "Symbol presence does not prove runtime execution.",
    ]
    if sym_rec["parameters"] is not None and len(sym_rec["parameters"]) >= 200:
        limitations.append("Parameter list may be truncated at parser limit (200 chars).")
    if not sym_rec["source_location"]["boundaries_valid"]:
        limitations.append("Symbol source line boundaries are missing or invalid.")
    if not sym_rec["indexed_content_hash"]:
        limitations.append("Indexed content hash is unavailable; source integrity cannot be verified.")

    return {
        "contract_version": CONTRACT_VERSION,
        "status": "FOUND",
        "context": ctx,
        "module": _build_module_record(mod_row),
        "symbol": sym_rec,
        "limitations": limitations,
    }


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symbolic link or Windows junction/reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    if file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return False


def _validate_relative_bsl_path(rel_path: str) -> tuple[bool, str, str]:
    """Validate an indexed relative path before joining with authorized source_root.

    Returns (ok, normalized_rel_path, reason).
    """
    if not rel_path or not isinstance(rel_path, str):
        return (False, "", "Empty indexed path.")
    if "\x00" in rel_path:
        return (False, "", "NUL byte in indexed path.")
    if rel_path.startswith(("/", "\\")):
        return (False, "", "Absolute path is not allowed.")
    if re.match(r"^[A-Za-z]:[/\\]?", rel_path):
        return (False, "", "Drive-qualified path is not allowed.")

    parts = rel_path.replace("\\", "/").split("/")
    cleaned_parts: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            return (False, "", "Path traversal segment '..' is not allowed.")
        cleaned_parts.append(part)

    if not cleaned_parts:
        return (False, "", "Indexed path resolves to empty relative path.")

    ext = Path(cleaned_parts[-1]).suffix.lower()
    if ext not in ALLOWED_SOURCE_EXTENSIONS:
        return (False, "", f"Unsupported source file extension: {ext or '<none>'}.")

    return (True, "/".join(cleaned_parts), "")


def _read_and_verify_snapshot(
    source_root: Optional[Path],
    indexed_rel_path: str,
    indexed_hash: Optional[str],
    max_file_bytes: int = MAX_SOURCE_FILE_BYTES,
) -> tuple[str, Optional[str], Optional[str], Optional[str]]:
    """Authorized resolver + single-snapshot bounded read + SHA-256 verification.

    Returns (integrity_status, observed_hash, decoded_text, detail_message).
    """
    if source_root is None:
        return ("SOURCE_NOT_AVAILABLE", None, None, "Authorized source root is not configured.")

    try:
        root_real = source_root.resolve(strict=True)
    except OSError:
        return ("SOURCE_NOT_AVAILABLE", None, None, "Authorized source root directory does not exist.")
    if not root_real.is_dir():
        return ("SOURCE_NOT_AVAILABLE", None, None, "Authorized source root is not a directory.")

    ok, clean_rel, reason = _validate_relative_bsl_path(indexed_rel_path)
    if not ok:
        return ("SOURCE_ACCESS_DENIED", None, None, reason)

    # Walk each component checking for symlinks / Windows junctions / reparse points
    current = root_real
    for segment in clean_rel.split("/"):
        current = current / segment
        if _is_reparse_or_symlink(current):
            return ("SOURCE_ACCESS_DENIED", None, None, "Symbolic links and reparse points are not permitted.")

    try:
        candidate_real = current.resolve(strict=False)
    except OSError as exc:
        return ("SOURCE_ACCESS_DENIED", None, None, f"Unable to resolve path: {exc}")

    try:
        candidate_real.relative_to(root_real)
    except ValueError:
        return ("SOURCE_ACCESS_DENIED", None, None, "Resolved path escapes authorized source root.")

    if not candidate_real.exists():
        return ("SOURCE_NOT_AVAILABLE", None, None, "Source file not found under authorized source root.")
    if not candidate_real.is_file():
        return ("SOURCE_ACCESS_DENIED", None, None, "Target path is not a regular file.")

    # Single-snapshot bounded read
    try:
        st = candidate_real.stat()
        if st.st_size > max_file_bytes:
            return (
                "SOURCE_TOO_LARGE",
                None,
                None,
                f"Source file exceeds maximum allowed verification size ({max_file_bytes} bytes).",
            )
        with candidate_real.open("rb") as fh:
            raw_bytes = fh.read(max_file_bytes + 1)
    except PermissionError:
        return ("SOURCE_ACCESS_DENIED", None, None, "Permission denied while reading source file.")
    except OSError as exc:
        return ("SOURCE_READ_ERROR", None, None, f"Failed to read source file: {exc}")

    if len(raw_bytes) > max_file_bytes:
        return (
            "SOURCE_TOO_LARGE",
            None,
            None,
            f"Source file grew beyond maximum allowed verification size ({max_file_bytes} bytes).",
        )

    observed_hash = hashlib.sha256(raw_bytes).hexdigest()

    if not indexed_hash or not indexed_hash.strip():
        return (
            "INDEXED_HASH_UNAVAILABLE",
            observed_hash,
            None,
            "Indexed content hash is absent; strict revision verification cannot be performed.",
        )

    if observed_hash != indexed_hash.strip().lower():
        return (
            "CONTENT_MISMATCH",
            observed_hash,
            None,
            "Observed source hash does not match indexed hash; stale source content is withheld.",
        )

    try:
        decoded_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return (
            "UNSUPPORTED_ENCODING",
            observed_hash,
            None,
            f"Source file could not be decoded as UTF-8/UTF-8-BOM: {exc}",
        )

    return ("VERIFIED_MATCH", observed_hash, decoded_text, None)


def _split_lines_preserving_empty(text: str) -> list[str]:
    """Split text into lines consistent with `str.splitlines()` 1-based numbering."""
    if not text:
        return []
    return text.splitlines()


def _extract_bounded_lines(
    lines: list[str],
    start_line: int,
    end_line: int,
    max_lines: int = MAX_SOURCE_LINE_LIMIT,
    max_bytes: int = MAX_RETURNED_SOURCE_BYTES,
) -> tuple[str, dict[str, Any], bool, bool]:
    """Extract 1-based inclusive [start_line, end_line] bounded by line and byte budgets."""
    total_lines = len(lines)
    if total_lines == 0:
        return (
            "",
            {"line_base": 1, "end_inclusive": True, "line_start": None, "line_end": None, "total_file_lines": 0},
            False,
            False,
        )

    clamped_end = min(end_line, total_lines)
    slice_lines = lines[start_line - 1 : clamped_end]

    truncated_by_lines = False
    if len(slice_lines) > max_lines:
        slice_lines = slice_lines[:max_lines]
        truncated_by_lines = True

    out_lines: list[str] = []
    byte_acc = 0
    truncated_by_bytes = False
    for line in slice_lines:
        sep_cost = 1 if out_lines else 0
        line_bytes = len(line.encode("utf-8")) + sep_cost
        if byte_acc + line_bytes > max_bytes:
            if not out_lines:
                # Single line exceeds budget -> explicit truncation of that line
                raw_b = line.encode("utf-8")[:max_bytes]
                out_lines.append(raw_b.decode("utf-8", errors="ignore"))
            truncated_by_bytes = True
            break
        out_lines.append(line)
        byte_acc += line_bytes

    actual_end = start_line + len(out_lines) - 1 if out_lines else start_line - 1
    truncated = truncated_by_lines or truncated_by_bytes
    has_more = truncated or (actual_end < clamped_end)
    content = "\n".join(out_lines)
    returned_range = {
        "line_base": 1,
        "end_inclusive": True,
        "line_start": start_line if out_lines else None,
        "line_end": actual_end if out_lines else None,
        "total_file_lines": total_lines,
    }
    return (content, returned_range, truncated, has_more)


def get_source(
    conn: sqlite3.Connection,
    source_root: Optional[Path],
    module_ref: Optional[str] = None,
    symbol_ref: Optional[str] = None,
    symbol_name: Optional[str] = None,
    symbol_kind: Optional[str] = None,
    mode: Optional[str] = None,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    max_lines: int = DEFAULT_SOURCE_LINE_LIMIT,
    max_bytes: int = MAX_RETURNED_SOURCE_BYTES,
) -> dict[str, Any]:
    """Revision-aware, integrity-verified, bounded BSL source retrieval."""
    ctx = get_discovery_context(conn)

    # Reject raw filesystem paths / traversal in reference args
    for val in (module_ref, symbol_ref, symbol_name):
        if val is not None and _looks_like_filesystem_path(val):
            return {
                "contract_version": CONTRACT_VERSION,
                "status": "INVALID_REQUEST",
                "configuration_context": ctx["configuration_context"],
                "revision_context": ctx["revision_context"],
                "source_integrity": {"status": "NOT_ASSESSED", "indexed_hash": None, "observed_hash": None},
                "source_content": None,
                "limitations": ["Absolute filesystem paths and traversal segments are rejected."],
            }

    eff_mode = (mode or "").strip().upper()
    if not eff_mode:
        if symbol_ref or symbol_name:
            eff_mode = "SYMBOL_BODY"
        else:
            eff_mode = "MODULE_LINE_RANGE"

    if eff_mode not in ("SYMBOL_BODY", "MODULE_LINE_RANGE", "MODULE_SOURCE"):
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "INVALID_REQUEST",
            "configuration_context": ctx["configuration_context"],
            "revision_context": ctx["revision_context"],
            "source_integrity": {"status": "NOT_ASSESSED", "indexed_hash": None, "observed_hash": None},
            "source_content": None,
            "limitations": ["mode must be 'SYMBOL_BODY', 'MODULE_LINE_RANGE', or 'MODULE_SOURCE'."],
        }

    eff_max_lines = min(max(1, int(max_lines)), MAX_SOURCE_LINE_LIMIT)
    eff_max_bytes = min(max(1, int(max_bytes)), MAX_RETURNED_SOURCE_BYTES)

    mod_rec: Optional[dict[str, Any]] = None
    sym_rec: Optional[dict[str, Any]] = None
    req_start: Optional[int] = None
    req_end: Optional[int] = None

    if eff_mode == "SYMBOL_BODY":
        sym_res = get_symbol(
            conn,
            module_ref=module_ref,
            symbol_name=symbol_name,
            symbol_kind=symbol_kind,
            symbol_ref=symbol_ref,
        )
        if sym_res["status"] != "FOUND" or not sym_res.get("symbol"):
            return {
                "contract_version": CONTRACT_VERSION,
                "status": sym_res["status"],
                "configuration_context": ctx["configuration_context"],
                "revision_context": ctx["revision_context"],
                "module_ref": sym_res.get("module"),
                "symbol_ref": None,
                "candidates": sym_res.get("candidates"),
                "source_integrity": {"status": "NOT_ASSESSED", "indexed_hash": None, "observed_hash": None},
                "requested_range": {"mode": eff_mode},
                "returned_range": None,
                "source_content": None,
                "returned_line_count": 0,
                "returned_byte_count": 0,
                "truncated": False,
                "has_more": False,
                "limitations": sym_res.get("limitations", []),
            }
        mod_rec = sym_res["module"]
        sym_rec = sym_res["symbol"]
        loc = sym_rec["source_location"]
        if not loc["boundaries_valid"]:
            return {
                "contract_version": CONTRACT_VERSION,
                "status": "SOURCE_UNAVAILABLE",
                "configuration_context": ctx["configuration_context"],
                "revision_context": ctx["revision_context"],
                "module_ref": mod_rec,
                "symbol_ref": sym_rec["symbol_local_ref"],
                "source_integrity": {
                    "status": "NOT_ASSESSED",
                    "indexed_hash": mod_rec["indexed_content_hash"],
                    "observed_hash": None,
                },
                "requested_range": {"mode": eff_mode, "line_start": loc["line_start"], "line_end": loc["line_end"]},
                "returned_range": None,
                "source_content": None,
                "returned_line_count": 0,
                "returned_byte_count": 0,
                "truncated": False,
                "has_more": False,
                "limitations": ["Symbol source boundaries are missing or invalid; body cannot be extracted safely."],
            }
        req_start = int(loc["line_start"])
        req_end = int(loc["line_end"])
    else:
        if not module_ref:
            return {
                "contract_version": CONTRACT_VERSION,
                "status": "INVALID_REQUEST",
                "configuration_context": ctx["configuration_context"],
                "revision_context": ctx["revision_context"],
                "source_integrity": {"status": "NOT_ASSESSED", "indexed_hash": None, "observed_hash": None},
                "source_content": None,
                "limitations": ["module_ref is required for MODULE_LINE_RANGE and MODULE_SOURCE."],
            }
        m_status, mod_row, mod_candidates = _resolve_module_row(conn, module_ref)
        if m_status != "FOUND" or mod_row is None:
            return {
                "contract_version": CONTRACT_VERSION,
                "status": m_status,
                "configuration_context": ctx["configuration_context"],
                "revision_context": ctx["revision_context"],
                "module_ref": None,
                "symbol_ref": None,
                "candidates": mod_candidates if mod_candidates else None,
                "source_integrity": {"status": "NOT_ASSESSED", "indexed_hash": None, "observed_hash": None},
                "source_content": None,
                "returned_line_count": 0,
                "returned_byte_count": 0,
                "truncated": False,
                "has_more": False,
                "limitations": [],
            }
        mod_rec = _build_module_record(mod_row)

        if eff_mode == "MODULE_LINE_RANGE":
            req_start = 1 if start_line is None else int(start_line)
            if req_start < 1:
                return {
                    "contract_version": CONTRACT_VERSION,
                    "status": "INVALID_REQUEST",
                    "configuration_context": ctx["configuration_context"],
                    "revision_context": ctx["revision_context"],
                    "module_ref": mod_rec,
                    "symbol_ref": None,
                    "source_integrity": {"status": "NOT_ASSESSED", "indexed_hash": mod_rec["indexed_content_hash"], "observed_hash": None},
                    "requested_range": {"mode": eff_mode, "line_start": start_line, "line_end": end_line},
                    "returned_range": None,
                    "source_content": None,
                    "returned_line_count": 0,
                    "returned_byte_count": 0,
                    "truncated": False,
                    "has_more": False,
                    "limitations": ["start_line must be >= 1 (1-based indexing)."],
                }
            if end_line is not None:
                req_end = int(end_line)
                if req_end < req_start:
                    return {
                        "contract_version": CONTRACT_VERSION,
                        "status": "INVALID_REQUEST",
                        "configuration_context": ctx["configuration_context"],
                        "revision_context": ctx["revision_context"],
                        "module_ref": mod_rec,
                        "symbol_ref": None,
                        "source_integrity": {"status": "NOT_ASSESSED", "indexed_hash": mod_rec["indexed_content_hash"], "observed_hash": None},
                        "requested_range": {"mode": eff_mode, "line_start": start_line, "line_end": end_line},
                        "returned_range": None,
                        "source_content": None,
                        "returned_line_count": 0,
                        "returned_byte_count": 0,
                        "truncated": False,
                        "has_more": False,
                        "limitations": ["end_line must be >= start_line (inclusive range)."],
                    }
            else:
                req_end = req_start + eff_max_lines - 1
        else:
            # Explicit MODULE_SOURCE request (still bounded)
            req_start = 1
            req_end = None

    # Authorized resolve + single-snapshot read + integrity verification
    integrity_status, observed_hash, decoded_text, detail_msg = _read_and_verify_snapshot(
        source_root=source_root,
        indexed_rel_path=mod_rec["indexed_relative_path"],
        indexed_hash=mod_rec["indexed_content_hash"],
    )

    integrity_block = {
        "status": integrity_status,
        "indexed_hash": mod_rec["indexed_content_hash"],
        "observed_hash": observed_hash,
    }
    if detail_msg:
        integrity_block["detail"] = detail_msg

    if integrity_status != "VERIFIED_MATCH" or decoded_text is None:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": integrity_status,
            "configuration_context": ctx["configuration_context"],
            "revision_context": ctx["revision_context"],
            "module_ref": mod_rec,
            "symbol_ref": sym_rec["symbol_local_ref"] if sym_rec else None,
            "source_integrity": integrity_block,
            "requested_range": {
                "mode": eff_mode,
                "line_base": 1,
                "end_inclusive": True,
                "line_start": req_start,
                "line_end": req_end,
            },
            "returned_range": None,
            "source_content": None,
            "returned_line_count": 0,
            "returned_byte_count": 0,
            "truncated": False,
            "has_more": False,
            "limitations": [detail_msg] if detail_msg else [],
        }

    lines = _split_lines_preserving_empty(decoded_text)
    total_lines = len(lines)

    if total_lines == 0:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "FOUND",
            "configuration_context": ctx["configuration_context"],
            "revision_context": ctx["revision_context"],
            "module_ref": mod_rec,
            "symbol_ref": sym_rec["symbol_local_ref"] if sym_rec else None,
            "source_integrity": integrity_block,
            "requested_range": {
                "mode": eff_mode,
                "line_base": 1,
                "end_inclusive": True,
                "line_start": req_start,
                "line_end": req_end,
            },
            "returned_range": {
                "line_base": 1,
                "end_inclusive": True,
                "line_start": None,
                "line_end": None,
                "total_file_lines": 0,
            },
            "source_content": "",
            "returned_line_count": 0,
            "returned_byte_count": 0,
            "truncated": False,
            "has_more": False,
            "limitations": ["Source file is empty."],
        }

    if req_start is None:
        req_start = 1
    if req_start > total_lines:
        return {
            "contract_version": CONTRACT_VERSION,
            "status": "INVALID_REQUEST",
            "configuration_context": ctx["configuration_context"],
            "revision_context": ctx["revision_context"],
            "module_ref": mod_rec,
            "symbol_ref": sym_rec["symbol_local_ref"] if sym_rec else None,
            "source_integrity": integrity_block,
            "requested_range": {
                "mode": eff_mode,
                "line_base": 1,
                "end_inclusive": True,
                "line_start": req_start,
                "line_end": req_end,
            },
            "returned_range": {"total_file_lines": total_lines},
            "source_content": None,
            "returned_line_count": 0,
            "returned_byte_count": 0,
            "truncated": False,
            "has_more": False,
            "limitations": [f"Requested start_line ({req_start}) exceeds file line count ({total_lines})."],
        }

    eff_req_end = total_lines if req_end is None else req_end
    content, returned_range, truncated, has_more = _extract_bounded_lines(
        lines=lines,
        start_line=req_start,
        end_line=eff_req_end,
        max_lines=eff_max_lines,
        max_bytes=eff_max_bytes,
    )
    returned_line_count = len(content.splitlines()) if content else 0
    returned_byte_count = len(content.encode("utf-8"))

    limitations: list[str] = list(ctx["scope_limitations"])
    if truncated:
        limitations.append(
            f"Source output truncated by resource bounds (max_lines={eff_max_lines}, max_bytes={eff_max_bytes})."
        )
    if eff_mode == "SYMBOL_BODY" and sym_rec and sym_rec["source_location"]["line_end"] > total_lines:
        limitations.append("Indexed symbol line_end exceeds actual file line count; clamped to EOF.")

    return {
        "contract_version": CONTRACT_VERSION,
        "status": "FOUND",
        "configuration_context": ctx["configuration_context"],
        "revision_context": ctx["revision_context"],
        "module_ref": mod_rec,
        "symbol_ref": sym_rec["symbol_local_ref"] if sym_rec else None,
        "source_integrity": integrity_block,
        "requested_range": {
            "mode": eff_mode,
            "line_base": 1,
            "end_inclusive": True,
            "line_start": req_start,
            "line_end": eff_req_end,
        },
        "returned_range": returned_range,
        "source_content": content,
        "returned_line_count": returned_line_count,
        "returned_byte_count": returned_byte_count,
        "truncated": truncated,
        "has_more": has_more,
        "limitations": limitations,
    }
