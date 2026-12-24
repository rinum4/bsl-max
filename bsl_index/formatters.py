"""Compact Markdown (default), targeted slices (include_subs_scope / xml_diff / evidence_refs_only),
legacy --verbose, and deterministic JSON formatters."""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from bsl_index.utils import normalize_display_path

_RE_MECH_KEY = re.compile(r"mechanism='([^']+)'")


def format_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _clean_loc(loc: str) -> str:
    if not loc:
        return "<unknown>"
    if ":" in loc:
        path_part, line_part = loc.rsplit(":", 1)
        if line_part.isdigit():
            return f"{normalize_display_path(path_part)}:{line_part}"
    return normalize_display_path(loc)


def _short_loc(loc: str) -> str:
    """Keep concise normalized path tail for dense summaries while preserving file:line."""
    clean = _clean_loc(loc)
    if not clean or "/" not in clean:
        return clean
    parts = clean.split("/")
    if len(parts) >= 4 and parts[-2] == "Ext":
        return f"{parts[1]}/{parts[-1]}"
    return "/".join(parts[-2:])


def _format_xml_diff_block(xml_diff: Optional[dict[str, Any]], verbose: bool = False) -> list[str]:
    if not xml_diff:
        return []
    lines: list[str] = []
    no_dir = xml_diff["in_xml_no_direct"]
    deferred = no_dir["deferred_or_regl"]
    mech_only = no_dir["mechanism_only"]
    unexplained = no_dir["unexplained"]
    outside = xml_diff["in_graph_outside_xml"]

    lines.append("")
    lines.append(
        f"## XML RegisterRecords vs Graph Diff "
        f"(XML={xml_diff['xml_total']}, matched={xml_diff['matched_direct_count']}, "
        f"no_direct={xml_diff['in_xml_no_direct_count']}, outside_xml={xml_diff['in_graph_outside_xml_count']})"
    )

    if xml_diff["in_xml_no_direct_count"] == 0 and not outside:
        lines.append("_Exact match between XML RegisterRecords and static graph._")
        return lines

    if deferred:
        names = [x["register"] for x in deferred]
        shown = names if verbose or len(names) <= 12 else names[:12]
        tail = f", … (+{len(names) - len(shown)})" if len(names) > len(shown) else ""
        lines.append(
            f"- **In XML, no direct edge — deferred/regl ({len(deferred)})**: "
            + ", ".join(f"`{n}`" for n in shown)
            + tail
        )
    if mech_only:
        names = [x["register"] for x in mech_only]
        shown = names if verbose or len(names) <= 12 else names[:12]
        tail = f", … (+{len(names) - len(shown)})" if len(names) > len(shown) else ""
        lines.append(
            f"- **In XML, no direct edge — mechanism-declared only ({len(mech_only)})**: "
            + ", ".join(f"`{n}`" for n in shown)
            + tail
        )
    if unexplained:
        names = [x["register"] for x in unexplained]
        shown = names if verbose or len(names) <= 12 else names[:12]
        tail = f", … (+{len(names) - len(shown)})" if len(names) > len(shown) else ""
        lines.append(
            f"- **In XML, no direct edge — unexplained ({len(unexplained)})**: "
            + ", ".join(f"`{n}`" for n in shown)
            + tail
        )
    if outside:
        names = [x["register"] for x in outside]
        shown = names if verbose or len(names) <= 12 else names[:12]
        tail = f", … (+{len(names) - len(shown)})" if len(names) > len(shown) else ""
        lines.append(
            f"- **In graph, outside XML RegisterRecords ({len(outside)})**: "
            + ", ".join(f"`{n}`" for n in shown)
            + tail
        )
    return lines


def _format_gaps_block(
    gaps: list[dict[str, Any]],
    limit: int,
    verbose: bool,
    evidence_refs_only: bool = False,
    doc: str | None = None,
) -> list[str]:
    lines: list[str] = []
    rc: dict[str, int] = {}
    for g in gaps:
        rc[g["reason"]] = rc.get(g["reason"], 0) + 1
    rc_str = ", ".join(f"`{k}`: {v}" for k, v in sorted(rc.items())) or "none"

    lines.append("")
    lines.append(f"## Gaps ({len(gaps)}: {rc_str})")
    if not gaps:
        lines.append("_None detected._")
        return lines

    shown = gaps if verbose else gaps[:limit]
    for g in shown:
        loc = _clean_loc(g["location"]) if (verbose or evidence_refs_only) else _short_loc(g["location"])
        if evidence_refs_only:
            lines.append(f"- `[{g['reason']}]` `{g['owner_ref']}.{g['symbol_name']}` @ `{loc}`")
        else:
            expr = g["raw_expr"] if verbose else (g["raw_expr"][:80] + ("…" if len(g["raw_expr"]) > 80 else ""))
            lines.append(f"- `[{g['reason']}]` `{g['owner_ref']}.{g['symbol_name']}` (`{loc}`): `{expr}`")
    if not verbose and len(gaps) > limit:
        hint = f"run `gaps --doc {doc}` or pass `--verbose`" if doc else "pass `--verbose`"
        lines.append(f"- _...+{len(gaps) - limit} more gaps ({hint})._")
    return lines


def format_trace_posting_md(
    data: dict[str, Any],
    verbose: bool = False,
    xml_diff: bool = True,
    evidence_refs_only: bool = False,
) -> str:
    lines: list[str] = []
    doc = data["document"]
    reg_filter = data.get("register_filter")
    title = f"# Trace Posting: `Document.{doc}`"
    if reg_filter:
        title += f" (register: `{reg_filter}`)"
    lines.append(title)

    meta = data.get("metadata", {})
    regs = meta.get("register_records") or []
    diag = data.get("diagnostics") or {}
    ro_checks = diag.get("read_only_checks") or []

    lines.append(
        f"- **XML**: `{meta.get('xml_path') or 'n/a'}` | **Posting**: `{meta.get('posting') or 'n/a'}` "
        f"| **WriteMode**: `{meta.get('write_mode') or 'n/a'}` | **Registers**: {len(regs)} "
        f"| **Mechanisms**: {data.get('mechanisms_count', 0)} | **ReadOnlyChecks**: {len(ro_checks)}"
    )

    if regs and not evidence_refs_only:
        if verbose or len(regs) <= 10:
            lines.append(f"- **RegisterRecords**: {', '.join(f'`{r}`' for r in regs)}")
        else:
            lines.append(
                f"- **RegisterRecords (first 10/{len(regs)})**: {', '.join(f'`{r}`' for r in regs[:10])}, …"
            )

    for w in data.get("warnings") or []:
        lines.append(f"> [!WARNING] {w}")

    chain = data.get("chain") or []
    lines.append("")
    lines.append(f"## Call & Data Flow Chain ({len(chain)} steps)")

    if not chain:
        lines.append("_No static chain resolved (see gaps/warnings below)._")
    elif evidence_refs_only:
        seen_ref: set[tuple[str, str, str]] = set()
        ref_lines: list[str] = []
        for step in chain:
            loc = _clean_loc(step["location"])
            k = (step["stage"], step["dst"], loc)
            if k in seen_ref:
                continue
            seen_ref.add(k)
            ref_lines.append(f"- `[{step['stage']}|conf={step['confidence']:.2f}]` `{step['dst']}` @ `{loc}`")
        ref_limit = 9999 if (reg_filter or verbose) else 30
        lines.extend(ref_lines[:ref_limit])
        if len(ref_lines) > ref_limit:
            lines.append(f"- _…+{len(ref_lines) - ref_limit} more refs (use `--reg <Register>` or `--verbose`)._")
    elif verbose or reg_filter or len(chain) <= 30:
        for step in chain:
            conf = step["confidence"]
            stage = step["stage"]
            kind = step["kind"]
            loc = _clean_loc(step["location"])
            note = (
                f" — {step['note']}"
                if (verbose and step.get("note"))
                else (f" — {step['note'][:90]}" if step.get("note") else "")
            )
            lines.append(
                f"- `[{stage}|{kind}|conf={conf:.2f}]` `{step['src']}` -> `{step['dst']}` (`{loc}`){note}"
            )
    else:
        entry_and_calls = [
            s for s in chain if s["stage"] in ("entry", "manager_callback", "posting_call", "factory_dispatch")
        ]
        mechs = [s for s in chain if s["stage"] == "mechanism_bind"]
        q_prod = [s for s in chain if s["stage"] == "query_produce"]
        m_load = [s for s in chain if s["stage"] == "movement_load"]
        hooks = [s for s in chain if s["stage"] == "post_write_hook"]

        lines.append("### Entry, Callbacks & Direct Calls")
        for s in entry_and_calls:
            lines.append(f"- `[{s['stage']}|conf={s['confidence']:.2f}]` `{s['dst']}` (`{_short_loc(s['location'])}`)")

        if mechs:
            lines.append("")
            lines.append(f"### Bound Mechanisms ({len(mechs)})")
            for s in mechs:
                m_match = _RE_MECH_KEY.search(s.get("note", ""))
                m_key = m_match.group(1) if m_match else "?"
                lines.append(
                    f"- `[{s['kind']}|conf={s['confidence']:.2f}]` `{m_key}` -> `{s['dst']}` (`{_short_loc(s['location'])}`)"
                )

        reg_summary: dict[str, dict[str, list[str]]] = {}
        for s in q_prod:
            rname = s["dst"][7:] if s["dst"].startswith("Таблица") else s["dst"]
            reg_summary.setdefault(rname, {"q": [], "m": [], "h": []})["q"].append(_short_loc(s["location"]))
        for s in m_load:
            rname = s["dst"].split(".", 1)[1] if "." in s["dst"] else s["dst"]
            reg_summary.setdefault(rname, {"q": [], "m": [], "h": []})["m"].append(_short_loc(s["location"]))
        for s in hooks:
            rname = s["src"].split(".", 1)[1] if "." in s["src"] else s["src"]
            h_name = s["dst"].rsplit(".", 1)[-1]
            h_line = _clean_loc(s["location"]).rsplit(":", 1)[-1] if ":" in s["location"] else ""
            reg_summary.setdefault(rname, {"q": [], "m": [], "h": []})["h"].append(f"{h_name}:{h_line}")

        if reg_summary:
            lines.append("")
            lines.append(
                f"### Register Data Flow Summary ({len(reg_summary)} registers: "
                f"query={len(q_prod)}, load={len(m_load)}, hooks={len(hooks)})"
            )
            ordered_regs = sorted(
                reg_summary.keys(),
                key=lambda r: (
                    -(int(bool(reg_summary[r]["q"])) + int(bool(reg_summary[r]["m"])) + int(bool(reg_summary[r]["h"]))),
                    r,
                ),
            )
            reg_limit = 12
            for rname in ordered_regs[:reg_limit]:
                info = reg_summary[rname]
                parts: list[str] = []
                if info["q"]:
                    q_locs = ", ".join(info["q"][:2]) + (f" (+{len(info['q'])-2})" if len(info["q"]) > 2 else "")
                    parts.append(f"query({q_locs})")
                if info["m"]:
                    m_locs = ", ".join(info["m"][:2]) + (f" (+{len(info['m'])-2})" if len(info["m"]) > 2 else "")
                    parts.append(f"load({m_locs})")
                if info["h"]:
                    parts.append(f"hooks({', '.join(info['h'])})")
                lines.append(f"- `{rname}`: " + " -> ".join(parts))
            if len(ordered_regs) > reg_limit:
                lines.append(
                    f"- _...+{len(ordered_regs) - reg_limit} more registers (use `--reg <Register>` or `--verbose`)._"
                )

    if xml_diff and data.get("xml_diff"):
        lines.extend(_format_xml_diff_block(data["xml_diff"], verbose=verbose))

    # Optional targeted subscriptions block when include_subs_scope != 'none'
    subs_data = data.get("subscriptions")
    if subs_data and subs_data.get("scope") != "none":
        items = subs_data.get("items") or []
        lines.append("")
        lines.append(f"## Subscriptions (scope=`{subs_data['scope']}`, count={len(items)})")
        if not items:
            lines.append("_None._")
        else:
            for s in items:
                via = f" via `{s['via_defined_type']}`" if s.get("via_defined_type") else ""
                loc = _clean_loc(s["location"]) if (verbose or evidence_refs_only) else _short_loc(s["location"])
                if evidence_refs_only:
                    lines.append(f"- `[{s['event']}|{s['source_kind']}]` `{s['handler']}` @ `{loc}`")
                else:
                    lines.append(
                        f"- `[{s['event']}|{s['source_kind']}|conf=1.00]` `{s['name']}`{via} -> `{s['handler']}` (`{loc}`)"
                    )

    if ro_checks and (reg_filter or verbose):
        lines.append("")
        lines.append(f"## Diagnostics: Read-Only Movement Checks ({len(ro_checks)}, non-mutating)")
        for rc in ro_checks[: (999 if verbose else 8)]:
            loc = _clean_loc(rc["location"])
            lines.append(f"- `[read_only_check]` `{rc['src']}` -> `{rc['register']}` (`{loc}`) — {rc['note']}")

    gap_lim = 10 if (reg_filter or evidence_refs_only) else 5
    lines.extend(
        _format_gaps_block(
            data.get("gaps") or [],
            limit=gap_lim,
            verbose=verbose,
            evidence_refs_only=evidence_refs_only,
            doc=doc,
        )
    )
    return "\n".join(lines)


def format_lifecycle_md(
    data: dict[str, Any],
    verbose: bool = False,
    xml_diff: bool = False,
    evidence_refs_only: bool = False,
) -> str:
    lines: list[str] = []
    doc = data["document"]
    meta = data.get("metadata", {})
    subs = data.get("subscriptions")
    scope = data.get("include_subs_scope", "all")
    sub_counts = data.get("subscriptions_counts") or {}

    if sub_counts:
        counts_str = ", ".join(
            f"{k}={sub_counts[k]}" for k in ("direct", "defined_type", "base_object", "recordset") if k in sub_counts
        )
        sub_summary = f"{data.get('subscriptions_total', 0)} ({counts_str})"
    else:
        sub_summary = f"{data.get('subscriptions_total', 0)}"

    lines.append(f"# Lifecycle: `Document.{doc}`")
    lines.append(
        f"- **XML**: `{meta.get('xml_path') or 'n/a'}` | **Posting**: `{meta.get('posting') or 'n/a'}` "
        f"| **RegisterRecords**: {meta.get('register_records_count', 0)} | **Subscriptions**: {sub_summary} (scope=`{scope}`)"
    )

    handlers = data.get("object_handlers") or []
    lines.append("")
    lines.append(f"## ObjectModule Handlers ({len(handlers)})")
    if not handlers:
        lines.append("_No standard ObjectModule lifecycle handlers found._")
    elif evidence_refs_only:
        for h in handlers:
            lines.append(f"- **{h['handler']}** @ `{_clean_loc(h['location'])}` (L{h['line_end']}, {len(h.get('calls', []))} calls)")
    else:
        max_calls = 20 if verbose else 2
        for h in handlers:
            h_calls = h.get("calls", [])
            lines.append(f"- **{h['handler']}** (`{_clean_loc(h['location'])}`, ends L{h['line_end']}, {len(h_calls)} calls)")
            for c in h_calls[:max_calls]:
                lines.append(
                    f"  - `[{c['kind']}|conf={c['confidence']:.2f}]` -> `{c['dst']}` (`{_short_loc(c['location'])}`)"
                )
            if not verbose and len(h_calls) > max_calls:
                lines.append(f"  - _...+{len(h_calls) - max_calls} more calls (`--verbose`)._")

    dts = data.get("defined_types") or []
    if not evidence_refs_only:
        lines.append("")
        lines.append(f"## DefinedTypes ({len(dts)})")
        if dts:
            if verbose or len(dts) <= 15:
                lines.append("- " + ", ".join(f"`{dt}`" for dt in dts))
            else:
                lines.append("- " + ", ".join(f"`{dt}`" for dt in dts[:15]) + f", … (+{len(dts) - 15}, `--verbose`)")
        else:
            lines.append("_None._")

    if scope != "none":
        lines.append("")
        lines.append(f"## EventSubscriptions (scope=`{scope}`, {sub_summary})")
        # When user picked a single targeted scope, show ALL entries in that scope (no truncation)!
        targeted_single = scope in ("direct", "defined_type", "base_object", "recordset")
        sub_limit = 9999 if (verbose or targeted_single) else 5

        def _fmt_sub(s: dict[str, Any]) -> str:
            loc = _clean_loc(s["location"]) if (verbose or evidence_refs_only) else _short_loc(s["location"])
            if evidence_refs_only:
                return f"- `[{s['event']}|{s['source_kind']}]` `{s['handler']}` @ `{loc}`"
            via = f" via `{s['via_defined_type']}`" if s.get("via_defined_type") else ""
            src_note = f" on `{s['source_type']}`" if s["source_kind"] == "recordset" else ""
            return (
                f"- `[{s['event']}|{s['source_kind']}|conf={s['confidence']:.2f}]` "
                f"`{s['name']}`{src_note}{via} -> `{s['handler']}` (`{loc}`)"
            )

        if isinstance(subs, dict):
            for grp, items in subs.items():
                lines.append(f"### {grp} ({len(items)})")
                if not items:
                    lines.append("_None._")
                for s in items[:sub_limit]:
                    lines.append(_fmt_sub(s))
                if not (verbose or targeted_single) and len(items) > sub_limit:
                    lines.append(
                        f"- _...+{len(items) - sub_limit} more in `{grp}` (use `--include-subs-scope {grp}` or `--verbose`)._"
                    )
        elif isinstance(subs, list):
            if not subs:
                lines.append("_None._")
            list_lim = 9999 if (verbose or targeted_single) else 15
            for s in subs[:list_lim]:
                lines.append(_fmt_sub(s))
            if not (verbose or targeted_single) and len(subs) > list_lim:
                lines.append(f"- _...+{len(subs) - list_lim} more subscriptions (`--verbose`)._")

    if xml_diff and data.get("xml_diff"):
        lines.extend(_format_xml_diff_block(data["xml_diff"], verbose=verbose))

    lines.extend(
        _format_gaps_block(
            data.get("gaps") or [],
            limit=5,
            verbose=verbose,
            evidence_refs_only=evidence_refs_only,
            doc=doc,
        )
    )
    return "\n".join(lines)


def format_gaps_md(
    data: dict[str, Any],
    verbose: bool = False,
    evidence_refs_only: bool = False,
) -> str:
    lines: list[str] = []
    doc = data.get("document")
    scope = f"`Document.{doc}`" if doc else "ALL"
    lines.append(f"# Static Analysis Gaps: {scope} (max_conf <= {data['max_conf']})")

    rc = data.get("reason_counts") or {}
    summary = ", ".join(f"`{k}`: {v}" for k, v in sorted(rc.items())) or "none"
    lines.append(
        f"- **Gaps**: {data['gaps_count']} ({summary}) | **Low-confidence edges**: {data['low_confidence_edges_count']}"
    )

    gaps = data.get("gaps") or []
    gap_limit = 9999 if (verbose or evidence_refs_only) else 15
    lines.append("")
    lines.append(f"## Unresolved Gaps ({len(gaps)})")
    if not gaps:
        lines.append("_None._")
    else:
        for g in gaps[:gap_limit]:
            loc = _clean_loc(g["location"])
            if evidence_refs_only:
                lines.append(f"- `[{g['reason']}]` `{g['owner_ref']}.{g['symbol_name']}` @ `{loc}`")
            else:
                expr = g["raw_expr"] if verbose else (g["raw_expr"][:100] + ("…" if len(g["raw_expr"]) > 100 else ""))
                lines.append(f"- `[{g['reason']}]` `{g['owner_ref']}.{g['symbol_name']}` (`{loc}`): `{expr}`")
        if not (verbose or evidence_refs_only) and len(gaps) > gap_limit:
            lines.append(f"- _...+{len(gaps) - gap_limit} more gaps (`--verbose`)._")

    low_edges = data.get("low_confidence_edges") or []
    edge_limit = 9999 if verbose else (25 if evidence_refs_only else 15)
    lines.append("")
    lines.append(f"## Edges with confidence <= {data['max_conf']} ({len(low_edges)})")
    if not low_edges:
        lines.append("_None._")
    else:
        for e in low_edges[:edge_limit]:
            loc = _clean_loc(e["location"])
            if evidence_refs_only:
                lines.append(f"- `[{e['kind']}|conf={e['confidence']:.2f}]` `{e['dst']}` @ `{loc}`")
            else:
                note = f" — {e['note']}" if (verbose and e.get("note")) else ""
                lines.append(
                    f"- `[{e['kind']}|conf={e['confidence']:.2f}|rule={e['rule_id']}]` `{e['src']}` -> `{e['dst']}` (`{loc}`){note}"
                )
        if not verbose and len(low_edges) > edge_limit:
            lines.append(f"- _...+{len(low_edges) - edge_limit} more edges (`--verbose`)._")

    return "\n".join(lines)
