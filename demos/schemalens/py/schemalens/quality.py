"""Data-quality checks.

Each check returns :class:`Finding` objects with a severity, a count of
affected rows (or values, where stated) and a few sample values, i.e. what a
migration analyst needs to raise the issue with the client.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from . import values as V
from .keys import KeyCandidate
from .profile import TableProfile, _missing_kind
from .relationships import Relationship

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}

KINDS = (
    "orphaned_rows",
    "duplicate_key",
    "null_in_key",
    "mixed_types",
    "inconsistent_date_format",
    "whitespace",
    "case_variants",
    "empty_vs_null",
)

CATEGORICAL_MAX_DISTINCT = 1000
CATEGORICAL_MAX_UNIQUENESS = 0.5


@dataclass
class Finding:
    kind: str
    severity: str
    table: str
    columns: tuple[str, ...]
    count: int
    message: str
    samples: list = field(default_factory=list)

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.table}.{','.join(self.columns)}"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "severity": self.severity,
            "table": self.table,
            "columns": list(self.columns),
            "count": self.count,
            "message": self.message,
            "samples": [str(s) for s in self.samples],
        }


def _sample(values, n: int = 5) -> list:
    return [v for v in list(values)[:n]]


def check_orphans(rels: list[Relationship], tables: dict[str, TableProfile]) -> list[Finding]:
    out = []
    for r in rels:
        if r.orphan_rows <= 0:
            continue
        child_rows = tables[r.child_table].column(r.child_columns[0]).present or 1
        share = r.orphan_rows / child_rows
        out.append(
            Finding(
                "orphaned_rows",
                "high" if share > 0.01 else "medium",
                r.child_table,
                r.child_columns,
                r.orphan_rows,
                f"{r.orphan_rows} row(s) ({share:.1%}) in {r.child_table}.{r.child_columns[0]} reference "
                f"{len(r.orphan_values) if len(r.orphan_values) < 5 else '5+'} value(s) missing from "
                f"{r.parent_table}.{r.parent_columns[0]}",
                list(r.orphan_values),
            )
        )
    return out


def check_keys(tables: dict[str, TableProfile], pks: dict[str, KeyCandidate | None]) -> list[Finding]:
    out = []
    for tname, pk in pks.items():
        if pk is None:
            continue
        tp = tables[tname]
        if len(pk.columns) == 1:
            col = tp.column(pk.columns[0])
            dups = [(v, c) for v, c in col.counter.most_common() if v is not None and c > 1]
            if dups:
                extra = sum(c - 1 for _, c in dups)
                out.append(
                    Finding(
                        "duplicate_key", "high", tname, pk.columns, extra,
                        f"{len(dups)} key value(s) of {tname}.{col.name} appear more than once "
                        f"({extra} surplus row(s))",
                        [f"{v} (x{c})" for v, c in dups[:5]],
                    )
                )
            nulls = col.nulls + col.blanks
            if nulls:
                out.append(
                    Finding(
                        "null_in_key", "high", tname, pk.columns, nulls,
                        f"{nulls} row(s) have a NULL/empty key in {tname}.{col.name}",
                    )
                )
        else:
            nulls = sum(tp.column(c).nulls for c in pk.columns)
            if nulls:
                out.append(
                    Finding(
                        "null_in_key", "high", tname, pk.columns, nulls,
                        f"{nulls} NULL value(s) in composite key ({', '.join(pk.columns)}) of {tname}",
                    )
                )
    return out


def check_columns(
    tables: dict[str, TableProfile], key_columns: set[tuple[str, str]]
) -> list[Finding]:
    out: list[Finding] = []
    for tname, tp in tables.items():
        for col in tp.columns:
            ctr = col.counter
            present = col.present
            loc = f"{tname}.{col.name}"
            # -- mixed types -------------------------------------------------
            tc = dict(col.type_counts)
            if present and len(tc) > 1:
                merged = dict(tc)
                if V.INT in merged and V.FLOAT in merged:
                    merged[V.FLOAT] += merged.pop(V.INT)
                if V.DATE in merged and V.DATETIME in merged:
                    merged[V.DATETIME] += merged.pop(V.DATE)
                non_text = {t: c for t, c in merged.items() if t != V.TEXT}
                if non_text:
                    dom, dn = max(non_text.items(), key=lambda kv: kv[1])
                    share = dn / present
                    if 0.8 <= share < 1.0 and len(merged) > 1:
                        ok = {dom} | ({V.INT} if dom == V.FLOAT else set()) | (
                            {V.DATE} if dom == V.DATETIME else set()
                        )
                        bad = [
                            v for v, _c in ctr.most_common()
                            if v is not None and _missing_kind(v) is None and V.classify(v) not in ok
                        ]
                        n_bad = present - dn
                        out.append(
                            Finding(
                                "mixed_types", "medium", tname, (col.name,), n_bad,
                                f"{loc} is {share:.1%} {dom} but {n_bad} value(s) are not",
                                _sample(bad),
                            )
                        )
            # -- inconsistent date formats -----------------------------------
            if col.date_formats and present:
                fam: dict[str, int] = defaultdict(int)
                for f, c in col.date_formats.items():
                    fam[V.SLASH_FAMILY.get(f, f)] += c
                date_rows = sum(fam.values())
                if len(fam) > 1 and date_rows / present >= 0.8:
                    dom = max(fam.items(), key=lambda kv: kv[1])[0]
                    minority = date_rows - fam[dom]
                    samples = [
                        v for v, _c in ctr.most_common()
                        if isinstance(v, str) and (f := V.date_format(v.strip())) is not None
                        and V.SLASH_FAMILY.get(f, f) != dom
                    ]
                    others = ", ".join(f"{k} x{v}" for k, v in sorted(fam.items()) if k != dom)
                    out.append(
                        Finding(
                            "inconsistent_date_format", "medium", tname, (col.name,), minority,
                            f"{loc} mostly uses {dom} but also {others}",
                            _sample(samples),
                        )
                    )
            # -- whitespace --------------------------------------------------
            if col.whitespace_padded:
                samples = [
                    repr(v) for v, _c in ctr.most_common()
                    if isinstance(v, str) and v != v.strip() and v.strip()
                ]
                is_key = (tname, col.name) in key_columns
                out.append(
                    Finding(
                        "whitespace", "medium" if is_key else "low", tname, (col.name,),
                        col.whitespace_padded,
                        f"{col.whitespace_padded} row(s) in {loc} have leading/trailing whitespace"
                        + (" (key column: joins will silently fail)" if is_key else ""),
                        _sample(samples),
                    )
                )
            # -- case-only variants in categorical columns -------------------
            if (
                col.inferred_type == V.TEXT
                and 0 < col.distinct <= CATEGORICAL_MAX_DISTINCT
                and col.uniqueness <= CATEGORICAL_MAX_UNIQUENESS
            ):
                groups: dict[str, list[tuple[str, int]]] = defaultdict(list)
                for v, c in ctr.items():
                    if isinstance(v, str) and _missing_kind(v) is None:
                        groups[v.casefold()].append((v, c))
                variants = [g for g in groups.values() if len(g) > 1]
                if variants:
                    rows = sum(sum(c for _, c in g) - max(c for _, c in g) for g in variants)
                    samples = [
                        " / ".join(v for v, _ in sorted(g, key=lambda x: -x[1])) for g in variants
                    ]
                    out.append(
                        Finding(
                            "case_variants", "low", tname, (col.name,), rows,
                            f"{len(variants)} value(s) in {loc} differ only by letter case "
                            f"({rows} row(s) use a minority spelling)",
                            _sample(samples),
                        )
                    )
            # -- empty string vs NULL ----------------------------------------
            kinds = int(col.nulls > 0) + int(col.blanks > 0) + int(col.null_tokens > 0)
            if kinds >= 2 or col.null_tokens > 0:
                toks = [
                    repr(v) for v, _c in ctr.most_common()
                    if isinstance(v, str) and _missing_kind(v) is not None
                ]
                parts = []
                if col.nulls:
                    parts.append(f"{col.nulls} NULL")
                if col.blanks:
                    parts.append(f"{col.blanks} empty string")
                if col.null_tokens:
                    parts.append(f"{col.null_tokens} placeholder text ('NULL', 'N/A'...)")
                out.append(
                    Finding(
                        "empty_vs_null", "low", tname, (col.name,), col.blanks + col.null_tokens,
                        f"{loc} encodes missing values {len(parts)} ways: " + ", ".join(parts),
                        _sample(toks),
                    )
                )
    return out


def run_checks(
    tables: dict[str, TableProfile],
    pks: dict[str, KeyCandidate | None],
    rels: list[Relationship],
) -> list[Finding]:
    key_cols = {(t, c) for t, k in pks.items() if k for c in k.columns}
    key_cols |= {(r.child_table, c) for r in rels for c in r.child_columns}
    findings = check_orphans(rels, tables) + check_keys(tables, pks) + check_columns(tables, key_cols)
    findings.sort(key=lambda f: (SEVERITY_ORDER[f.severity], f.kind, f.table, f.columns))
    return findings
