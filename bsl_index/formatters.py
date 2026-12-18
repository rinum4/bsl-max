"""Compact Markdown (default), verbose Markdown (--verbose/--full), and deterministic JSON formatters."""

from __future__ import annotations

import json
import re
from typing import Any

_RE_MECH_KEY = re.compile(r"mechanism='([^']+)'")


def format_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _short_loc(loc: str) -> str:
    """Keep concise path tail for dense summaries while preserving file:line."""
    if not loc or "/" not in loc:
        return loc
    parts = loc.split("/")
    if len(parts) >= 4 and parts[-2] == "Ext":
        return f"{parts[1]}/{parts[-1]}"
    return "/".join(parts[-2:])


def _format_gaps_block(gaps: list[dict[str, Any]], limit: int, verbose: bool, doc: str | None = None) -> list[str]:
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
        loc = g["location"] if verbose else _short_loc(g["location"])
        expr = g["raw_expr"] if verbose else (g["raw_expr"][:80] + ("…" if len(g["raw_expr"]) > 80 else ""))
        lines.append(
            f"- `[{g['reason']}]` `{g['owner_ref']}.{g['symbol_name']}` (`{loc}`): `{expr}`"
        )
    if not verbose and len(gaps) > limit:
        hint = f"pass `--verbose` or run `gaps --doc {doc}`" if doc else "pass `--verbose`"
        lines.append(f"- _...+{len(gaps) - limit} more gaps ({hint})._")
    return lines


def format_trace_posting_md(data: dict[str, Any], verbose: bool = False) -> str:
    lines: list[str] = []
    doc = data["document"]
    reg_filter = data.get("register_filter")
    title = f"# Trace Posting: `Document.{doc}`"
    if reg_filter:
        title += f" (register: `{reg_filter}`)"
    lines.append(title)

    meta = data.get("metadata", {})
    regs = meta.get("register_records") or []
    lines.append(
        f"- **XML**: `{meta.get('xml_path') or 'n/a'}` | **Posting**: `{meta.get('posting') or 'n/a'}` "
        f"| **WriteMode**: `{meta.get('write_mode') or 'n/a'}` | **Registers**: {len(regs)} | **Mechanisms**: {data.get('mechanisms_count', 0)}"
    )

    if regs:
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
    elif verbose or reg_filter or len(chain) <= 30:
        # Full step-by-step output for single-register traces, small chains, or --verbose
        for step in chain:
            conf = step["confidence"]
            stage = step["stage"]
            kind = step["kind"]
            loc = step["location"]
            note = f" — {step['note']}" if (verbose and step.get("note")) else (
                f" — {step['note'][:90]}" if step.get("note") else ""
            )
            lines.append(
                f"- `[{stage}|{kind}|conf={conf:.2f}]` `{step['src']}` -> `{step['dst']}` (`{loc}`){note}"
            )
    else:
        # Compact grouped summary for multi-register full-document trace (fits ~8-13 KB!)
        entry_and_calls = [
            s for s in chain if s["stage"] in ("entry", "manager_callback", "posting_call", "factory_dispatch")
        ]
        mechs = [s for s in chain if s["stage"] == "mechanism_bind"]
        q_prod = [s for s in chain if s["stage"] == "query_produce"]
        m_load = [s for s in chain if s["stage"] == "movement_load"]
        hooks = [s for s in chain if s["stage"] == "post_write_hook"]

        lines.append("### Entry, Callbacks & Direct Calls")
        for s in entry_and_calls:
            lines.append(
                f"- `[{s['stage']}|conf={s['confidence']:.2f}]` `{s['dst']}` (`{_short_loc(s['location'])}`)"
            )

        if mechs:
            lines.append("")
            lines.append(f"### Bound Mechanisms ({len(mechs)})")
            for s in mechs:
                m_match = _RE_MECH_KEY.search(s.get("note", ""))
                m_key = m_match.group(1) if m_match else "?"
                lines.append(
                    f"- `[{s['kind']}|conf={s['confidence']:.2f}]` `{m_key}` -> `{s['dst']}` (`{_short_loc(s['location'])}`)"
                )

        # Group query_produce, movement_load, post_write_hook by register name (1 compact line per register)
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
            h_line = s["location"].rsplit(":", 1)[-1] if ":" in s["location"] else ""
            reg_summary.setdefault(rname, {"q": [], "m": [], "h": []})["h"].append(f"{h_name}:{h_line}")

        if reg_summary:
            lines.append("")
            lines.append(
                f"### Register Data Flow Summary ({len(reg_summary)} registers: "
                f"query={len(q_prod)}, load={len(m_load)}, hooks={len(hooks)})"
            )
            # Prioritize registers with richer static links first, then alphabetical
            ordered_regs = sorted(
                reg_summary.keys(),
                key=lambda r: (-(int(bool(reg_summary[r]["q"])) + int(bool(reg_summary[r]["m"])) + int(bool(reg_summary[r]["h"]))), r),
            )
            reg_limit = 15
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

    gap_lim = 10 if reg_filter else 5
    lines.extend(_format_gaps_block(data.get("gaps") or [], limit=gap_lim, verbose=verbose, doc=doc))
    return "\n".join(lines)


def format_lifecycle_md(data: dict[str, Any], verbose: bool = False) -> str:
    lines: list[str] = []
    doc = data["document"]
    meta = data.get("metadata", {})
    subs = data.get("subscriptions")

    sub_summary = f"{data.get('subscriptions_total', 0)}"
    if isinstance(subs, dict):
        counts_str = ", ".join(f"{k}={len(v)}" for k, v in subs.items())
        sub_summary += f" ({counts_str})"

    lines.append(f"# Lifecycle: `Document.{doc}`")
    lines.append(
        f"- **XML**: `{meta.get('xml_path') or 'n/a'}` | **Posting**: `{meta.get('posting') or 'n/a'}` "
        f"| **RegisterRecords**: {meta.get('register_records_count', 0)} | **Subscriptions**: {sub_summary}"
    )

    handlers = data.get("object_handlers") or []
    lines.append("")
    lines.append(f"## ObjectModule Handlers ({len(handlers)})")
    if not handlers:
        lines.append("_No standard ObjectModule lifecycle handlers found._")
    else:
        max_calls = 20 if verbose else 2
        for h in handlers:
            h_calls = h.get("calls", [])
            lines.append(f"- **{h['handler']}** (`{h['location']}`, ends L{h['line_end']}, {len(h_calls)} calls)")
            for c in h_calls[:max_calls]:
                lines.append(
                    f"  - `[{c['kind']}|conf={c['confidence']:.2f}]` -> `{c['dst']}` (`{_short_loc(c['location'])}`)"
                )
            if not verbose and len(h_calls) > max_calls:
                lines.append(f"  - _...+{len(h_calls) - max_calls} more calls (`--verbose`)._")

    dts = data.get("defined_types") or []
    lines.append("")
    lines.append(f"## DefinedTypes ({len(dts)})")
    if dts:
        if verbose or len(dts) <= 15:
            lines.append("- " + ", ".join(f"`{dt}`" for dt in dts))
        else:
            lines.append("- " + ", ".join(f"`{dt}`" for dt in dts[:15]) + f", … (+{len(dts) - 15}, `--verbose`)")
    else:
        lines.append("_None._")

    lines.append("")
    lines.append(f"## EventSubscriptions ({sub_summary})")
    sub_limit = 9999 if verbose else 5
    if isinstance(subs, dict):
        for grp, items in subs.items():
            lines.append(f"### {grp} ({len(items)})")
            if not items:
                lines.append("_None._")
            for s in items[:sub_limit]:
                via = f" via `{s['via_defined_type']}`" if s.get("via_defined_type") else ""
                loc = s["location"] if verbose else _short_loc(s["location"])
                lines.append(
                    f"- `[{s['event']}|{s['source_kind']}|conf={s['confidence']:.2f}]` `{s['name']}`{via} -> `{s['handler']}` (`{loc}`)"
                )
            if not verbose and len(items) > sub_limit:
                lines.append(f"- _...+{len(items) - sub_limit} more in `{grp}` (`--verbose`)._")
    elif isinstance(subs, list):
        if not subs:
            lines.append("_None._")
        for s in subs[: (9999 if verbose else 15)]:
            via = f" via `{s['via_defined_type']}`" if s.get("via_defined_type") else ""
            loc = s["location"] if verbose else _short_loc(s["location"])
            lines.append(
                f"- `[{s['event']}|{s['source_kind']}|conf={s['confidence']:.2f}]` `{s['name']}`{via} -> `{s['handler']}` (`{loc}`)"
            )
        if not verbose and len(subs) > 15:
            lines.append(f"- _...+{len(subs) - 15} more subscriptions (`--verbose`)._")

    lines.extend(_format_gaps_block(data.get("gaps") or [], limit=5, verbose=verbose, doc=doc))
    return "\n".join(lines)


def format_gaps_md(data: dict[str, Any], verbose: bool = False) -> str:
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
    gap_limit = 9999 if verbose else 15
    lines.append("")
    lines.append(f"## Unresolved Gaps ({len(gaps)})")
    if not gaps:
        lines.append("_None._")
    else:
        for g in gaps[:gap_limit]:
            expr = g["raw_expr"] if verbose else (g["raw_expr"][:100] + ("…" if len(g["raw_expr"]) > 100 else ""))
            lines.append(
                f"- `[{g['reason']}]` `{g['owner_ref']}.{g['symbol_name']}` (`{g['location']}`): `{expr}`"
            )
        if not verbose and len(gaps) > gap_limit:
            lines.append(f"- _...+{len(gaps) - gap_limit} more gaps (`--verbose`)._")

    low_edges = data.get("low_confidence_edges") or []
    edge_limit = 9999 if verbose else 15
    lines.append("")
    lines.append(f"## Edges with confidence <= {data['max_conf']} ({len(low_edges)})")
    if not low_edges:
        lines.append("_None._")
    else:
        for e in low_edges[:edge_limit]:
            note = f" — {e['note']}" if (verbose and e.get("note")) else ""
            lines.append(
                f"- `[{e['kind']}|conf={e['confidence']:.2f}|rule={e['rule_id']}]` `{e['src']}` -> `{e['dst']}` (`{e['location']}`){note}"
            )
        if not verbose and len(low_edges) > edge_limit:
            lines.append(f"- _...+{len(low_edges) - edge_limit} more edges (`--verbose`)._")

    return "\n".join(lines)
