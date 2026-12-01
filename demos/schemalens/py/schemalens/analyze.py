"""Run the whole pipeline: profile -> keys -> relationships -> quality."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

from . import __version__
from .keys import KeyCandidate, choose_primary_key, find_candidate_keys
from .profile import TableProfile, profile_table
from .quality import SEVERITY_ORDER, Finding, run_checks
from .relationships import ACCEPT, SUGGEST, Relationship, infer_relationships, measure_declared
from .sources import Source

JSON_SCHEMA_VERSION = "1.0"


@dataclass
class AnalysisOptions:
    max_rows: int | None = 1_000_000  # rows profiled per table (systematic sample beyond)
    distinct_cap: int = 200_000  # distinct values tracked per column
    containment: float = 0.9  # minimum share of child values found in parent
    accept: float = ACCEPT  # relationship confidence to assert
    suggest: float = SUGGEST  # relationship confidence to list as a suggestion
    ignore_declared: bool = False  # ignore declared PK/FK constraints
    composite_max_columns: int = 3
    composite_pool: int = 8


@dataclass
class Analysis:
    source_name: str
    source_kind: str
    options: AnalysisOptions
    tables: dict[str, TableProfile]
    candidates: dict[str, list[KeyCandidate]]
    primary_keys: dict[str, KeyCandidate | None]
    relationships: list[Relationship]
    suggestions: list[Relationship]
    findings: list[Finding]
    declared_used: bool = False
    timings: dict[str, float] = field(default_factory=dict)
    diagnostics: dict = field(default_factory=dict, repr=False)  # every scored FK candidate

    def summary(self) -> dict:
        sev = {k: 0 for k in SEVERITY_ORDER}
        for f in self.findings:
            sev[f.severity] += 1
        return {
            "tables": len(self.tables),
            "columns": sum(len(t.columns) for t in self.tables.values()),
            "rows": sum(t.rows for t in self.tables.values()),
            "primary_keys": sum(1 for k in self.primary_keys.values() if k),
            "relationships": len(self.relationships),
            "suggestions": len(self.suggestions),
            "findings": len(self.findings),
            "findings_by_severity": sev,
            "sampled_tables": [t.name for t in self.tables.values() if t.sampled],
        }

    def to_dict(self, include_profile: bool = True) -> dict:
        tables = []
        for name, tp in self.tables.items():
            d = tp.to_dict() if include_profile else {k: v for k, v in tp.to_dict().items() if k != "columns"}
            pk = self.primary_keys.get(name)
            d["primary_key"] = pk.to_dict() if pk else None
            d["candidate_keys"] = [k.to_dict() for k in self.candidates.get(name, [])]
            tables.append(d)
        return {
            "schema_version": JSON_SCHEMA_VERSION,
            "tool": {"name": "schemalens", "version": __version__},
            "source": {
                "name": self.source_name,
                "kind": self.source_kind,
                "declared_constraints_used": self.declared_used,
            },
            "options": asdict(self.options),
            "summary": self.summary(),
            "tables": tables,
            "relationships": [r.to_dict() for r in self.relationships],
            "suggestions": [r.to_dict() for r in self.suggestions],
            "findings": [f.to_dict() for f in self.findings],
            "timings_seconds": {k: round(v, 3) for k, v in self.timings.items()},
        }


def analyze(source: Source, options: AnalysisOptions | None = None) -> Analysis:
    opt = options or AnalysisOptions()
    timings: dict[str, float] = {}
    t0 = time.perf_counter()
    names = source.tables()
    tables = {t: profile_table(source, t, opt.max_rows, opt.distinct_cap) for t in names}
    timings["profile"] = time.perf_counter() - t0

    t1 = time.perf_counter()
    candidates = {
        t: find_candidate_keys(
            source, tp, names, opt.max_rows, opt.composite_max_columns, opt.composite_pool
        )
        for t, tp in tables.items()
    }
    declared_pks = {} if opt.ignore_declared else source.declared_primary_keys()
    declared_fks = [] if opt.ignore_declared else source.declared_foreign_keys()
    pks: dict[str, KeyCandidate | None] = {}
    for t in names:
        if t in declared_pks:
            cols = declared_pks[t]
            match = next((k for k in candidates[t] if k.columns == cols), None)
            pk = KeyCandidate(t, cols, 1.0, exact=match.exact if match else _is_exact(tables[t], cols),
                              declared=True, reasons=["declared PRIMARY KEY constraint"])
            pks[t] = pk
        else:
            pks[t] = choose_primary_key(candidates[t])
    timings["keys"] = time.perf_counter() - t1

    t2 = time.perf_counter()
    diagnostics: dict = {}
    rels, sugg = infer_relationships(
        tables, pks, candidates, opt.containment, opt.accept, opt.suggest, diagnostics
    )
    if declared_fks:
        declared_rels = []
        for fk in declared_fks:
            if fk.parent_table not in tables or len(fk.child_columns) != 1:
                declared_rels.append(Relationship(
                    fk.child_table, fk.child_columns, fk.parent_table, fk.parent_columns, 1.0,
                    origin="declared", evidence=["declared FOREIGN KEY constraint"]))
                continue
            try:
                child = tables[fk.child_table].column(fk.child_columns[0])
                parent = tables[fk.parent_table].column(fk.parent_columns[0])
            except KeyError:
                continue
            cont, row_cont, orphan_rows, sample = measure_declared(child, parent)
            declared_rels.append(Relationship(
                fk.child_table, fk.child_columns, fk.parent_table, fk.parent_columns, 1.0,
                origin="declared", containment=cont, row_containment=row_cont,
                child_distinct=len(child.canonical_counts()), parent_distinct=len(parent.canonical_counts()),
                orphan_rows=orphan_rows, orphan_values=sample, name_score=1.0,
                one_to_one=child.is_unique, child_nullable=child.nulls > 0,
                evidence=["declared FOREIGN KEY constraint",
                          f"{cont:.1%} of child values present in parent"]))
        covered = {(r.child_table, r.child_columns) for r in declared_rels}
        extra = [r for r in rels if (r.child_table, r.child_columns) not in covered]
        rels = declared_rels + extra
        sugg = [r for r in sugg if (r.child_table, r.child_columns) not in covered]
    timings["relationships"] = time.perf_counter() - t2

    t3 = time.perf_counter()
    findings = run_checks(tables, pks, rels)
    timings["quality"] = time.perf_counter() - t3
    timings["total"] = time.perf_counter() - t0
    return Analysis(
        source_name=source.name,
        source_kind=source.kind,
        options=opt,
        tables=tables,
        candidates=candidates,
        primary_keys=pks,
        relationships=rels,
        suggestions=sugg,
        findings=findings,
        declared_used=bool(declared_pks or declared_fks),
        timings=timings,
        diagnostics=diagnostics,
    )


def _is_exact(tp: TableProfile, cols: tuple[str, ...]) -> bool:
    if len(cols) == 1:
        try:
            c = tp.column(cols[0])
        except KeyError:
            return False
        return c.is_unique and c.nulls == 0
    return True  # composite declared keys are not re-verified here
