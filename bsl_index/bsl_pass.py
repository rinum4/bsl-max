"""Pass 2: Incremental parallel BSL Skeleton & Call Pass."""

from __future__ import annotations

import fnmatch
import os
import sqlite3
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from bsl_index.bsl_parser import parse_bsl_text
from bsl_index.models import BslPassResult, IndexStats, ParsedBslFile, RulesConfig
from bsl_index.utils import sha256_file, utc_now_iso

_WORKER_RULES: Optional[RulesConfig] = None
_WORKER_COMMON_MODULES: Optional[frozenset[str]] = None


def _init_worker(rules_dict: dict[str, Any], common_modules: list[str]) -> None:
    global _WORKER_RULES, _WORKER_COMMON_MODULES
    _WORKER_RULES = RulesConfig.model_validate(rules_dict)
    _WORKER_COMMON_MODULES = frozenset(common_modules)


def _worker_hash_and_parse(
    task: tuple[str, str, str | None],
) -> tuple[str, str, float, int, ParsedBslFile | None]:
    """Worker function: compute sha256 and parse only if hash changed."""
    abs_path_str, rel_path, prev_sha = task
    path = Path(abs_path_str)
    st = path.stat()
    file_hash = sha256_file(path)
    if prev_sha is not None and file_hash == prev_sha:
        return (rel_path, file_hash, st.st_mtime, st.st_size, None)

    text = path.read_text(encoding="utf-8-sig", errors="replace")
    parsed = parse_bsl_text(
        text,
        rel_path,
        rules=_WORKER_RULES,
        known_common_modules=_WORKER_COMMON_MODULES,
    )
    return (rel_path, file_hash, st.st_mtime, st.st_size, parsed)


def _discover_bsl_files(src_root: Path) -> list[tuple[str, str, float, int]]:
    """Fast recursive os.scandir discovery of all .bsl files (zero extra stat syscalls on Windows)."""
    found: list[tuple[str, str, float, int]] = []
    root_str = str(src_root)
    stack: list[tuple[str, str]] = [(root_str, "")]

    while stack:
        abs_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(abs_dir) as it:
                for entry in it:
                    name = entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                            stack.append((entry.path, sub_rel))
                        elif name.endswith(".bsl") or name.endswith(".BSL"):
                            st = entry.stat(follow_symlinks=False)
                            rel = f"{rel_prefix}/{name}" if rel_prefix else name
                            found.append((entry.path, rel, st.st_mtime, st.st_size))
                    except OSError:
                        continue
        except OSError:
            continue

    return found


def _collect_known_common_modules(conn: sqlite3.Connection, src_root: Path) -> set[str]:
    """Collect lowercased CommonModule names from metadata_objects and CommonModules/ directory."""
    mods: set[str] = set()
    for row in conn.execute("SELECT name FROM metadata_objects WHERE obj_type = 'CommonModule'"):
        mods.add(row["name"].lower())
    cm_dir = src_root / "CommonModules"
    if cm_dir.is_dir():
        try:
            with os.scandir(cm_dir) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        mods.add(entry.name.lower())
        except OSError:
            pass
    return mods


def _is_mechanism_map_module(module_name: str, rules: RulesConfig) -> bool:
    """Return True if a module matches any mechanism_maps source rule."""
    mod_low = module_name.lower()
    for mmap in rules.mechanism_maps:
        for src in mmap.sources:
            if src.module and mod_low == src.module.lower():
                return True
            if src.module_glob and fnmatch.fnmatch(mod_low, src.module_glob.lower()):
                return True
    return False


def run_bsl_pass(
    conn: sqlite3.Connection,
    src_root: Path,
    rules: RulesConfig,
    stats: IndexStats,
    workers: int = 1,
) -> BslPassResult:
    """Run incremental BSL Skeleton & Call Pass.

    Returns BslPassResult with exact changed/deleted file_ids so Passes 3-4 can run incrementally.
    """
    result = BslPassResult()

    existing_bsl: dict[str, tuple[int, str, float, int, str | None, str | None, str | None]] = {}
    for row in conn.execute(
        "SELECT id, path, sha256, mtime, size_bytes, owner_ref, module_name, module_kind FROM files WHERE kind = 'bsl'"
    ):
        existing_bsl[row["path"]] = (
            int(row["id"]),
            row["sha256"],
            float(row["mtime"]),
            int(row["size_bytes"]),
            row["owner_ref"],
            row["module_name"],
            row["module_kind"],
        )

    discovered = _discover_bsl_files(src_root)
    seen_paths: set[str] = set()
    candidates: list[tuple[str, str, str | None]] = []

    for full_path_str, rel_path, mtime, size_bytes in discovered:
        stats.bsl_scanned += 1
        seen_paths.add(rel_path)
        prev = existing_bsl.get(rel_path)
        if prev is not None and prev[2] == mtime and prev[3] == size_bytes:
            stats.bsl_skipped += 1
            continue
        candidates.append((full_path_str, rel_path, prev[1] if prev is not None else None))

    now_iso = utc_now_iso()
    pending_commits = 0

    def _persist_result(
        rel_path: str,
        file_hash: str,
        mtime: float,
        size_bytes: int,
        parsed: ParsedBslFile | None,
    ) -> None:
        nonlocal pending_commits
        if parsed is None:
            prev = existing_bsl[rel_path]
            conn.execute(
                "UPDATE files SET mtime = ?, size_bytes = ?, updated_at = ? WHERE id = ?",
                (mtime, size_bytes, now_iso, prev[0]),
            )
            stats.bsl_skipped += 1
            return

        is_new_file = rel_path not in existing_bsl
        result.any_changed = True
        stats.bsl_updated += 1

        if parsed.module_kind == "CommonModule":
            if is_new_file or _is_mechanism_map_module(parsed.module_name, rules):
                result.needs_full_dispatch = True

        conn.execute(
            """
            INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at, owner_ref, module_name, module_kind)
            VALUES (?, ?, ?, 'bsl', ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                sha256 = excluded.sha256,
                mtime = excluded.mtime,
                size_bytes = excluded.size_bytes,
                updated_at = excluded.updated_at,
                owner_ref = excluded.owner_ref,
                module_name = excluded.module_name,
                module_kind = excluded.module_kind
            """,
            (
                rel_path,
                file_hash,
                mtime,
                size_bytes,
                now_iso,
                parsed.owner_ref,
                parsed.module_name,
                parsed.module_kind,
            ),
        )
        file_id = int(conn.execute("SELECT id FROM files WHERE path = ?", (rel_path,)).fetchone()["id"])
        result.changed_file_ids.add(file_id)
        result.affected_owner_refs.add(parsed.owner_ref)

        conn.execute("DELETE FROM calls WHERE file_id = ?", (file_id,))
        conn.execute("DELETE FROM symbols WHERE file_id = ?", (file_id,))

        sym_ids: list[int] = []
        for sym in parsed.symbols:
            cur = conn.execute(
                """
                INSERT INTO symbols(
                    file_id, name, sym_kind, is_export, directive, line_start, line_end, params
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_id,
                    sym.name,
                    sym.sym_kind,
                    int(sym.is_export),
                    sym.directive,
                    sym.line_start,
                    sym.line_end,
                    sym.params,
                ),
            )
            sym_ids.append(int(cur.lastrowid))

        if parsed.calls:
            call_rows = [
                (
                    file_id,
                    sym_ids[c.symbol_index] if 0 <= c.symbol_index < len(sym_ids) else None,
                    c.call_kind,
                    c.callee_module,
                    c.callee_method,
                    c.target_arg,
                    int(c.is_literal),
                    c.raw_expr,
                    c.line_no,
                )
                for c in parsed.calls
            ]
            conn.executemany(
                """
                INSERT INTO calls(
                    file_id, src_symbol_id, call_kind,
                    callee_module, callee_method, target_arg, is_literal, raw_expr, line_no
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                call_rows,
            )

        pending_commits += 1
        if pending_commits >= 1000:
            conn.commit()
            pending_commits = 0

    if candidates:
        rules_dict = rules.model_dump()
        common_mods = sorted(_collect_known_common_modules(conn, src_root))
        effective_workers = max(1, workers)
        if effective_workers == 1 or len(candidates) < 20:
            _init_worker(rules_dict, common_mods)
            for task in candidates:
                res = _worker_hash_and_parse(task)
                _persist_result(*res)
        else:
            try:
                with ProcessPoolExecutor(
                    max_workers=effective_workers,
                    initializer=_init_worker,
                    initargs=(rules_dict, common_mods),
                ) as pool:
                    for res in pool.map(_worker_hash_and_parse, candidates, chunksize=64):
                        _persist_result(*res)
            except (PermissionError, OSError):
                _init_worker(rules_dict, common_mods)
                with ThreadPoolExecutor(max_workers=effective_workers) as pool:
                    for res in pool.map(_worker_hash_and_parse, candidates):
                        _persist_result(*res)

    deleted_paths = set(existing_bsl.keys()) - seen_paths
    if deleted_paths:
        result.any_changed = True
        for del_path in deleted_paths:
            stats.files_deleted += 1
            prev = existing_bsl[del_path]
            file_id = prev[0]
            result.deleted_file_ids.add(file_id)
            if prev[4]:
                result.affected_owner_refs.add(prev[4])
            if prev[6] == "CommonModule":
                result.needs_full_dispatch = True
            conn.execute("DELETE FROM files WHERE id = ?", (file_id,))

    conn.commit()
    return result
