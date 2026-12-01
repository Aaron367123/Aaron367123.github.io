"""Text-based output formats: Mermaid, Graphviz DOT, SQL DDL, Markdown, plain text."""

from __future__ import annotations

import json
import re
from html import escape

from . import values as V
from .analyze import Analysis
from .profile import ColumnProfile
from .relationships import Relationship

# --------------------------------------------------------------------------
# helpers


def _ident(name: str) -> str:
    """Mermaid-safe identifier."""
    s = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if not s or not (s[0].isalpha() or s[0] == "_"):
        s = "_" + s
    return s


def _fmt(v: object, width: int = 18) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        s = f"{v:.4g}"
    else:
        s = str(v)
    s = s.replace("\n", " ")
    return s if len(s) <= width else s[: width - 1] + "~"


def _fk_columns(a: Analysis) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for r in a.relationships:
        out.setdefault(r.child_table, set()).update(r.child_columns)
    return out


def _pk_columns(a: Analysis) -> dict[str, tuple[str, ...]]:
    return {t: (k.columns if k else ()) for t, k in a.primary_keys.items()}


def topo_order(a: Analysis) -> list[str]:
    """Tables ordered parents-first (Kahn's algorithm; cycles fall back to name order)."""
    names = list(a.tables)
    deps = {t: set() for t in names}
    for r in a.relationships:
        if r.parent_table != r.child_table and r.parent_table in deps and r.child_table in deps:
            deps[r.child_table].add(r.parent_table)
    out: list[str] = []
    ready = sorted(t for t in names if not deps[t])
    remaining = {t: set(d) for t, d in deps.items()}
    while ready:
        t = ready.pop(0)
        out.append(t)
        for u in sorted(remaining):
            if t in remaining[u]:
                remaining[u].discard(t)
                if not remaining[u] and u not in out and u not in ready:
                    ready.append(u)
        ready.sort()
        remaining.pop(t, None)
    out += sorted(t for t in names if t not in out)
    return out


# --------------------------------------------------------------------------
# Mermaid


def to_mermaid(a: Analysis, columns: str = "all") -> str:
    """Mermaid ``erDiagram``. ``columns``: 'all' or 'keys' (PK/FK columns only)."""
    pks = _pk_columns(a)
    fks = _fk_columns(a)
    lines = ["erDiagram"]
    for t, tp in a.tables.items():
        lines.append(f"    {_ident(t)} {{")
        for c in tp.columns:
            is_pk = c.name in pks.get(t, ())
            is_fk = c.name in fks.get(t, set())
            if columns == "keys" and not (is_pk or is_fk):
                continue
            tag = ", ".join(x for x, on in (("PK", is_pk), ("FK", is_fk)) if on)
            typ = c.inferred_type if c.inferred_type != V.EMPTY else "unknown"
            lines.append(f"        {typ} {_ident(c.name)}{(' ' + tag) if tag else ''}")
        if len(lines[-1].strip()) and lines[-1].endswith("{"):
            lines.append("        unknown _")
        lines.append("    }")
    for r in a.relationships:
        parent_side = "|o" if r.child_nullable else "||"
        child_side = "o|" if r.one_to_one else "o{"
        lbl = ",".join(r.child_columns).replace('"', "'")
        if r.origin == "inferred":
            lbl += f" ({r.confidence:.2f})"
        lines.append(
            f'    {_ident(r.parent_table)} {parent_side}--{child_side} {_ident(r.child_table)} : "{lbl}"'
        )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Graphviz DOT


def to_dot(a: Analysis) -> str:
    pks = _pk_columns(a)
    fks = _fk_columns(a)
    out = [
        "digraph schema {",
        "  graph [rankdir=LR, fontname=\"Helvetica\", bgcolor=\"white\"];",
        "  node [shape=plain, fontname=\"Helvetica\", fontsize=10];",
        "  edge [fontname=\"Helvetica\", fontsize=9, color=\"#0f766e\", arrowhead=crow, arrowtail=tee, dir=both];",
    ]

    def q(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    for t, tp in a.tables.items():
        rows = [
            f'<tr><td bgcolor="#0f766e" colspan="2"><font color="white"><b>{escape(t)}</b></font></td></tr>'
        ]
        for i, c in enumerate(tp.columns):
            tags = [x for x, on in (("PK", c.name in pks.get(t, ())), ("FK", c.name in fks.get(t, set()))) if on]
            name = escape(c.name)
            if tags:
                name = f"<b>{name}</b>"
            rows.append(
                f'<tr><td port="p{i}" align="left">{name}</td>'
                f'<td align="left"><font color="#555555">{escape(c.inferred_type)}'
                f'{(" " + "/".join(tags)) if tags else ""}</font></td></tr>'
            )
        label = '<table border="0" cellborder="1" cellspacing="0" cellpadding="4">' + "".join(rows) + "</table>"
        out.append(f"  {q(t)} [label=<{label}>];")
    for r in a.relationships:
        try:
            ci = [c.name for c in a.tables[r.child_table].columns].index(r.child_columns[0])
            pi = [c.name for c in a.tables[r.parent_table].columns].index(r.parent_columns[0])
        except (KeyError, ValueError):
            ci = pi = None
        child = q(r.child_table) + (f":p{ci}" if ci is not None else "")
        parent = q(r.parent_table) + (f":p{pi}" if pi is not None else "")
        attrs = [f"label={q(f'{r.confidence:.2f}' if r.origin == 'inferred' else 'declared')}"]
        if r.origin == "inferred" and r.confidence < 0.75:
            attrs.append("style=dashed")
        out.append(f"  {child} -> {parent} [{', '.join(attrs)}];")
    out.append("}")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------
# SQL DDL


def _sql_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def sql_type(c: ColumnProfile) -> str:
    t = c.inferred_type
    if t == V.INT:
        return "BIGINT" if (isinstance(c.max, int) and abs(c.max) > 2**31 - 1) or (
            isinstance(c.min, int) and abs(c.min) > 2**31 - 1) else "INTEGER"
    if t == V.FLOAT:
        return "DOUBLE PRECISION"
    if t == V.BOOL:
        return "BOOLEAN"
    if t == V.DATE:
        return "DATE"
    if t == V.DATETIME:
        return "TIMESTAMP"
    if t == V.UUID:
        return "CHAR(36)"
    if t == V.BLOB:
        return "BLOB"
    n = c.length_max or 1
    if n > 4000:
        return "TEXT"
    for size in (1, 2, 3, 5, 10, 20, 40, 60, 80, 120, 160, 255, 500, 1000, 2000, 4000):
        if n <= size:
            return f"VARCHAR({size})"
    return "TEXT"  # pragma: no cover


def to_ddl(a: Analysis) -> str:
    pks = _pk_columns(a)
    unique_targets: dict[str, set[str]] = {}
    for r in a.relationships:
        if tuple(r.parent_columns) != pks.get(r.parent_table, ()):
            unique_targets.setdefault(r.parent_table, set()).update(r.parent_columns)
    out = [
        f"-- Suggested DDL generated by schemalens from {a.source_name}",
        "-- Types are inferred from values; constraints marked 'inferred' were not declared in the source.",
        "-- Review before use: inferred constraints describe the data you have, not the business rules.",
        "",
    ]
    by_child: dict[str, list[Relationship]] = {}
    for r in a.relationships:
        by_child.setdefault(r.child_table, []).append(r)
    for t in topo_order(a):
        tp = a.tables[t]
        body = []
        for c in tp.columns:
            not_null = tp.rows_profiled > 0 and c.nulls == 0 and c.blanks == 0
            body.append(f"    {_sql_ident(c.name)} {sql_type(c)}{' NOT NULL' if not_null else ''}")
        pk = a.primary_keys.get(t)
        comments = []
        if pk:
            note = "declared" if pk.declared else f"inferred, score {pk.score:.2f}"
            if not pk.exact:
                note += "; WARNING: data currently violates this key"
            comments.append(f"-- primary key ({note})")
            body.append(f"    PRIMARY KEY ({', '.join(_sql_ident(c) for c in pk.columns)})")
        for col in sorted(unique_targets.get(t, ())):
            body.append(f"    UNIQUE ({_sql_ident(col)})")
        for r in by_child.get(t, []):
            note = "declared" if r.origin == "declared" else f"inferred, confidence {r.confidence:.2f}"
            if r.orphan_rows:
                note += f"; {r.orphan_rows} orphan row(s) must be fixed first"
            comments.append(f"-- {', '.join(r.child_columns)} -> {r.parent_table} ({note})")
            body.append(
                f"    FOREIGN KEY ({', '.join(_sql_ident(c) for c in r.child_columns)}) "
                f"REFERENCES {_sql_ident(r.parent_table)} ({', '.join(_sql_ident(c) for c in r.parent_columns)})"
            )
        out.append(f"-- {t}: {tp.rows} rows")
        out.extend(comments)
        out.append(f"CREATE TABLE {_sql_ident(t)} (")
        out.append(",\n".join(body))
        out.append(");")
        out.append("")
    return "\n".join(out)


# --------------------------------------------------------------------------
# JSON


def to_json(a: Analysis, include_profile: bool = True) -> str:
    return json.dumps(a.to_dict(include_profile), indent=2, ensure_ascii=False, default=str) + "\n"


# --------------------------------------------------------------------------
# Markdown


def _md(s: object) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def md_profile(a: Analysis) -> str:
    out = ["## Column profiles", ""]
    for t, tp in a.tables.items():
        sampled = f" (profiled {tp.rows_profiled:,}, sampled)" if tp.sampled else ""
        out += [f"### {t} ({tp.rows:,} rows{sampled})", ""]
        out.append("| Column | Type | Nulls | Distinct | Unique | Min | Max | Length | Top value | Pattern |")
        out.append("|---|---|---:|---:|---:|---|---|---|---|---|")
        for c in tp.columns:
            top = f"{_fmt(c.top_values[0][0], 20)} ({c.top_values[0][1]})" if c.top_values else ""
            length = f"{c.length_min}-{c.length_max}" if c.length_min is not None else ""
            pat = c.patterns[0][0] if c.patterns else ""
            typ = c.inferred_type + ("" if c.type_share >= 0.999 else f" ({c.type_share:.0%})")
            out.append(
                f"| {_md(c.name)} | {typ} | {c.null_rate:.1%} | {c.distinct:,} | {c.uniqueness:.0%} | "
                f"{_md(_fmt(c.min))} | {_md(_fmt(c.max))} | {length} | {_md(top)} | `{_md(pat)}` |"
            )
        out.append("")
    return "\n".join(out)


def md_keys(a: Analysis) -> str:
    out = ["## Primary keys", "", "| Table | Rows | Key | Score | Evidence |", "|---|---:|---|---:|---|"]
    for t, tp in a.tables.items():
        k = a.primary_keys.get(t)
        if k:
            flag = "" if k.exact else " (violated)"
            out.append(
                f"| {_md(t)} | {tp.rows:,} | {_md(', '.join(k.columns))}{flag} | {k.score:.2f} | "
                f"{_md('; '.join(k.reasons))} |"
            )
        else:
            out.append(f"| {_md(t)} | {tp.rows:,} | (none found) | | |")
    return "\n".join(out) + "\n"


def md_relationships(a: Analysis) -> str:
    out = [
        "## Relationships", "",
        "| Child | Parent | Confidence | Containment | Orphan rows | Evidence |",
        "|---|---|---:|---:|---:|---|",
    ]
    for r in a.relationships:
        conf = "declared" if r.origin == "declared" else f"{r.confidence:.2f}"
        out.append(
            f"| {_md(r.child_table)}.{_md(','.join(r.child_columns))} | {_md(r.parent_table)}."
            f"{_md(','.join(r.parent_columns))} | {conf} | {r.containment:.1%} | {r.orphan_rows} | "
            f"{_md('; '.join(r.evidence))} |"
        )
    if a.suggestions:
        out += ["", "### Low-confidence suggestions (not asserted)", "",
                "| Child | Parent | Confidence | Evidence |", "|---|---|---:|---|"]
        for r in a.suggestions:
            out.append(
                f"| {_md(r.child_table)}.{_md(r.child_columns[0])} | {_md(r.parent_table)}."
                f"{_md(r.parent_columns[0])} | {r.confidence:.2f} | {_md('; '.join(r.evidence))} |"
            )
    return "\n".join(out) + "\n"


def md_findings(a: Analysis) -> str:
    out = ["## Data-quality findings", ""]
    if not a.findings:
        return "\n".join(out + ["No findings.", ""])
    out += ["| Severity | Check | Where | Count | Detail | Samples |", "|---|---|---|---:|---|---|"]
    for f in a.findings:
        out.append(
            f"| {f.severity} | {f.kind} | {_md(f.table)}.{_md(','.join(f.columns))} | {f.count:,} | "
            f"{_md(f.message)} | {_md(', '.join(str(s) for s in f.samples[:3]))} |"
        )
    return "\n".join(out) + "\n"


def to_markdown(a: Analysis, sections: tuple[str, ...] = ("summary", "er", "keys", "rels", "findings", "profile")) -> str:
    s = a.summary()
    out = [f"# schemalens report: {a.source_name}", ""]
    if "summary" in sections:
        out += [
            f"{s['tables']} tables, {s['columns']} columns, {s['rows']:,} rows. "
            f"{s['primary_keys']} primary keys, {s['relationships']} relationships, "
            f"{s['findings']} data-quality findings "
            f"({', '.join(f'{v} {k}' for k, v in s['findings_by_severity'].items() if v)}).",
            "",
            "Declared constraints were " + ("used." if a.declared_used else "ignored or absent; everything below is inferred from the data."),
            "",
        ]
    if "er" in sections:
        out += ["## ER diagram", "", "```mermaid", to_mermaid(a).rstrip(), "```", ""]
    if "keys" in sections:
        out.append(md_keys(a))
    if "rels" in sections:
        out.append(md_relationships(a))
    if "findings" in sections:
        out.append(md_findings(a))
    if "profile" in sections:
        out.append(md_profile(a))
    return "\n".join(out)


# --------------------------------------------------------------------------
# Plain text for the terminal


def _table(rows: list[list[str]], header: list[str]) -> list[str]:
    widths = [max(len(str(x)) for x in col) for col in zip(header, *rows, strict=True)]
    fmt = "  ".join("{:<" + str(w) + "}" for w in widths)
    lines = [fmt.format(*header), fmt.format(*["-" * w for w in widths])]
    lines += [fmt.format(*[str(x) for x in r]) for r in rows]
    return [ln.rstrip() for ln in lines]


def text_profile(a: Analysis) -> str:
    out = []
    for t, tp in a.tables.items():
        k = a.primary_keys.get(t)
        sampled = f", profiled {tp.rows_profiled:,} (systematic sample)" if tp.sampled else ""
        out.append(f"{t}  ({tp.rows:,} rows{sampled}; key: {', '.join(k.columns) if k else 'none'})")
        rows = []
        for c in tp.columns:
            top = _fmt(c.top_values[0][0], 16) if c.top_values else ""
            typ = c.inferred_type + ("" if c.type_share >= 0.999 else f"~{c.type_share:.0%}")
            rows.append([
                c.name, typ, f"{c.null_rate:.0%}", f"{c.distinct:,}", f"{c.uniqueness:.0%}",
                _fmt(c.min, 14), _fmt(c.max, 14), top, c.patterns[0][0] if c.patterns else "",
            ])
        out += ["  " + ln for ln in _table(rows, ["column", "type", "null", "distinct", "uniq", "min", "max", "top", "pattern"])]
        out.append("")
    return "\n".join(out)


def text_infer(a: Analysis, verbose: bool = True) -> str:
    out = ["Primary keys"]
    rows = []
    for t in a.tables:
        k = a.primary_keys.get(t)
        if k:
            src = "declared" if k.declared else f"{k.score:.2f}"
            rows.append([t, ", ".join(k.columns) + ("" if k.exact else "  (VIOLATED)"), src])
        else:
            rows.append([t, "-", ""])
    out += ["  " + ln for ln in _table(rows, ["table", "key", "score"])]
    out += ["", f"Relationships ({len(a.relationships)})"]
    for r in a.relationships:
        conf = "declared" if r.origin == "declared" else f"{r.confidence:.2f}"
        orphan = f"  [{r.orphan_rows} orphan rows]" if r.orphan_rows else ""
        out.append(f"  {conf:>8}  {r.label()}{orphan}")
        if verbose and r.origin == "inferred":
            out += [f"            - {e}" for e in r.evidence]
    if a.suggestions:
        out += ["", "Suggestions (below the acceptance threshold, not asserted)"]
        for r in a.suggestions:
            out.append(f"  {r.confidence:>8.2f}  {r.label()}")
    return "\n".join(out) + "\n"


def text_findings(a: Analysis) -> str:
    if not a.findings:
        return "No data-quality findings.\n"
    out = [f"Data-quality findings ({len(a.findings)})"]
    for f in a.findings:
        out.append(f"  [{f.severity.upper():<6}] {f.kind:<25} {f.table}.{','.join(f.columns)}  ({f.count:,})")
        out.append(f"           {f.message}")
        if f.samples:
            out.append(f"           e.g. {', '.join(str(s) for s in f.samples[:3])}")
    return "\n".join(out) + "\n"
