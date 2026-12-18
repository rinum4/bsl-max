"""Compact Markdown and JSON formatters for CLI and MCP outputs."""

from __future__ import annotations

import json
from typing import Any


def format_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def format_trace_posting_md(data: dict[str, Any]) -> str:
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

    if regs and len(regs) <= 15:
        lines.append(f"- **RegisterRecords**: {', '.join(f'`{r}`' for r in regs)}")
    elif regs:
        lines.append(f"- **RegisterRecords (first 15/{len(regs)})**: {', '.join(f'`{r}`' for r in regs[:15])}, ...")

    warnings = data.get("warnings") or []
    for w in warnings:
        lines.append(f"> [!WARNING] {w}")

    chain = data.get("chain") or []
    lines.append("")
    lines.append(f"## Call & Data Flow Chain ({len(chain)} steps)")
    if not chain:
        lines.append("_No static chain resolved (see gaps/warnings below)._")
    else:
        for step in chain:
            conf = step["confidence"]
            stage = step["stage"]
            kind = step["kind"]
            loc = step["location"]
            note = f" — {step['note']}" if step.get("note") else ""
            lines.append(
                f"- `[{stage}|{kind}|conf={conf:.2f}]` `{step['src']}` -> `{step['dst']}` (`{loc}`){note}"
            )

    gaps = data.get("gaps") or []
    lines.append("")
    lines.append(f"## Gaps ({len(gaps)})")
    if not gaps:
        lines.append("_None detected._")
    else:
        for g in gaps[:50]:
            lines.append(
                f"- `[{g['reason']}]` `{g['owner_ref']}.{g['symbol_name']}` (`{g['location']}`): `{g['raw_expr']}`"
            )
        if len(gaps) > 50:
            lines.append(f"- _...and {len(gaps) - 50} more gaps (run `gaps --doc {doc}` for details)._")

    return "\n".join(lines)


def format_lifecycle_md(data: dict[str, Any]) -> str:
    lines: list[str] = []
    doc = data["document"]
    meta = data.get("metadata", {})
    lines.append(f"# Lifecycle: `Document.{doc}`")
    lines.append(
        f"- **XML**: `{meta.get('xml_path') or 'n/a'}` | **Posting**: `{meta.get('posting') or 'n/a'}` "
        f"| **RegisterRecords**: {meta.get('register_records_count', 0)} | **Subscriptions**: {data.get('subscriptions_total', 0)}"
    )

    handlers = data.get("object_handlers") or []
    lines.append("")
    lines.append(f"## ObjectModule Handlers ({len(handlers)})")
    if not handlers:
        lines.append("_No standard ObjectModule lifecycle handlers found._")
    else:
        for h in handlers:
            lines.append(f"- **{h['handler']}** (`{h['location']}`, ends L{h['line_end']})")
            for c in h.get("calls", [])[:8]:
                lines.append(
                    f"  - `[{c['kind']}|conf={c['confidence']:.2f}]` -> `{c['dst']}` (`{c['location']}`)"
                )

    dts = data.get("defined_types") or []
    lines.append("")
    lines.append(f"## DefinedTypes ({len(dts)})")
    if dts:
        lines.append("- " + ", ".join(f"`{dt}`" for dt in dts[:30]) + (f", ... (+{len(dts)-30})" if len(dts) > 30 else ""))
    else:
        lines.append("_None._")

    subs = data.get("subscriptions")
    group_by = data.get("group_subs_by")
    lines.append("")
    lines.append(f"## EventSubscriptions ({data.get('subscriptions_total', 0)})")
    if isinstance(subs, dict):
        for grp, items in subs.items():
            lines.append(f"### {grp} ({len(items)})")
            if not items:
                lines.append("_None._")
            for s in items:
                via = f" via `{s['via_defined_type']}`" if s.get("via_defined_type") else ""
                lines.append(
                    f"- `[{s['event']}|{s['source_kind']}|conf={s['confidence']:.2f}]` `{s['name']}`{via} -> `{s['handler']}` (`{s['location']}`)"
                )
    elif isinstance(subs, list):
        if not subs:
            lines.append("_None._")
        for s in subs:
            via = f" via `{s['via_defined_type']}`" if s.get("via_defined_type") else ""
            lines.append(
                f"- `[{s['event']}|{s['source_kind']}|conf={s['confidence']:.2f}]` `{s['name']}`{via} -> `{s['handler']}` (`{s['location']}`)"
            )

    gaps = data.get("gaps") or []
    lines.append("")
    lines.append(f"## Gaps ({len(gaps)})")
    if not gaps:
        lines.append("_None detected._")
    else:
        for g in gaps[:30]:
            lines.append(
                f"- `[{g['reason']}]` `{g['owner_ref']}.{g['symbol_name']}` (`{g['location']}`): `{g['raw_expr']}`"
            )

    return "\n".join(lines)


def format_gaps_md(data: dict[str, Any]) -> str:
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
    lines.append("")
    lines.append(f"## Unresolved Gaps ({len(gaps)})")
    if not gaps:
        lines.append("_None._")
    else:
        for g in gaps:
            lines.append(
                f"- `[{g['reason']}]` `{g['owner_ref']}.{g['symbol_name']}` (`{g['location']}`): `{g['raw_expr']}`"
            )

    low_edges = data.get("low_confidence_edges") or []
    lines.append("")
    lines.append(f"## Edges with confidence <= {data['max_conf']} ({len(low_edges)})")
    if not low_edges:
        lines.append("_None._")
    else:
        for e in low_edges:
            note = f" — {e['note']}" if e.get("note") else ""
            lines.append(
                f"- `[{e['kind']}|conf={e['confidence']:.2f}|rule={e['rule_id']}]` `{e['src']}` -> `{e['dst']}` (`{e['location']}`){note}"
            )

    return "\n".join(lines)
