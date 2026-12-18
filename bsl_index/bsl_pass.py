"""Pass 2: Incremental parallel BSL Skeleton & Call Pass."""

from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from bsl_index.bsl_parser import parse_bsl_text
from bsl_index.models import IndexStats, ParsedBslFile, RulesConfig
from bsl_index.utils import normalize_rel_path, sha256_file, utc_now_iso

_WORKER_RULES: Optional[RulesConfig] = None


def _init_worker(rules_dict: dict[str, Any]) -> None:
    global _WORKER_RULES
    _WORKER_RULES = RulesConfig.model_validate(rules_dict)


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
    parsed = parse_bsl_text(text, rel_path, rules=_WORKER_RULES)
    return (rel_path, file_hash, st.st_mtime, st.st_size, parsed)


def _discover_bsl_files(src_root: Path) -> list[tuple[Path, str, float, int]]:
    """Fast os.walk discovery of all .bsl files under src_root."""
    found: list[tuple[Path, str, float, int]] = []
    root_str = str(src_root)
    for dirpath, _dirnames, filenames in os.walk(root_str):
        for fname in filenames:
            if fname.endswith(".bsl") or fname.endswith(".BSL"):
                full = Path(dirpath) / fname
                try:
                    st = full.stat()
                except OSError:
                    continue
                rel = normalize_rel_path(full, src_root)
                found.append((full, rel, st.st_mtime, st.st_size))
    return found


def run_bsl_pass(
    conn: sqlite3.Connection,
    src_root: Path,
    rules: RulesConfig,
    stats: IndexStats,
    workers: int = 1,
) -> bool:
    """Run incremental BSL Skeleton & Call Pass. Returns True if any BSL file changed."""
    existing_bsl: dict[str, tuple[int, str, float, int]] = {}
    for row in conn.execute("SELECT id, path, sha256, mtime, size_bytes FROM files WHERE kind = 'bsl'"):
        existing_bsl[row["path"]] = (row["id"], row["sha256"], row["mtime"], row["size_bytes"])

    discovered = _discover_bsl_files(src_root)
    seen_paths: set[str] = set()
    candidates: list[tuple[str, str, str | None]] = []

    for full_path, rel_path, mtime, size_bytes in discovered:
        stats.bsl_scanned += 1
        seen_paths.add(rel_path)
        prev = existing_bsl.get(rel_path)
        if prev is not None and prev[2] == mtime and prev[3] == size_bytes:
            stats.bsl_skipped += 1
            continue
        candidates.append((str(full_path), rel_path, prev[1] if prev is not None else None))

    any_changed = False
    now_iso = utc_now_iso()
    pending_commits = 0

    def _persist_result(
        rel_path: str,
        file_hash: str,
        mtime: float,
        size_bytes: int,
        parsed: ParsedBslFile | None,
    ) -> None:
        nonlocal any_changed, pending_commits
        if parsed is None:
            prev = existing_bsl[rel_path]
            conn.execute(
                "UPDATE files SET mtime = ?, size_bytes = ?, updated_at = ? WHERE id = ?",
                (mtime, size_bytes, now_iso, prev[0]),
            )
            stats.bsl_skipped += 1
            return

        any_changed = True
        stats.bsl_updated += 1

        conn.execute(
            """
            INSERT INTO files(path, sha256, mtime, kind, size_bytes, updated_at)
            VALUES (?, ?, ?, 'bsl', ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                sha256 = excluded.sha256,
                mtime = excluded.mtime,
                size_bytes = excluded.size_bytes,
                updated_at = excluded.updated_at
            """,
            (rel_path, file_hash, mtime, size_bytes, now_iso),
        )
        file_id = conn.execute("SELECT id FROM files WHERE path = ?", (rel_path,)).fetchone()["id"]

        conn.execute("DELETE FROM calls WHERE file_id = ?", (file_id,))
        conn.execute("DELETE FROM symbols WHERE file_id = ?", (file_id,))

        sym_ids: list[int] = []
        for sym in parsed.symbols:
            cur = conn.execute(
                """
                INSERT INTO symbols(
                    file_id, owner_ref, module_name, module_kind, name,
                    sym_kind, is_export, directive, line_start, line_end, params
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_id,
                    parsed.owner_ref,
                    parsed.module_name,
                    parsed.module_kind,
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
                    parsed.owner_ref,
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
                    file_id, src_symbol_id, owner_ref, call_kind,
                    callee_module, callee_method, target_arg, is_literal, raw_expr, line_no
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                call_rows,
            )

        pending_commits += 1
        if pending_commits >= 1000:
            conn.commit()
            pending_commits = 0

    if candidates:
        rules_dict = rules.model_dump()
        effective_workers = max(1, workers)
        if effective_workers == 1 or len(candidates) < 20:
            _init_worker(rules_dict)
            for task in candidates:
                res = _worker_hash_and_parse(task)
                _persist_result(*res)
        else:
            try:
                with ProcessPoolExecutor(
                    max_workers=effective_workers,
                    initializer=_init_worker,
                    initargs=(rules_dict,),
                ) as pool:
                    for res in pool.map(_worker_hash_and_parse, candidates, chunksize=64):
                        _persist_result(*res)
            except (PermissionError, OSError):
                _init_worker(rules_dict)
                with ThreadPoolExecutor(max_workers=effective_workers) as pool:
                    for res in pool.map(_worker_hash_and_parse, candidates):
                        _persist_result(*res)

    deleted_paths = set(existing_bsl.keys()) - seen_paths
    if deleted_paths:
        any_changed = True
        for del_path in deleted_paths:
            stats.files_deleted += 1
            file_id = existing_bsl[del_path][0]
            conn.execute("DELETE FROM files WHERE id = ?", (file_id,))

    conn.commit()
    return any_changed
