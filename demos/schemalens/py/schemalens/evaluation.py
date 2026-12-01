"""Scoring inferred keys/relationships against declared ground truth, and
quality findings against a manifest of injected problems.

Used by ``scripts/evaluate.py`` and by the test suite.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .analyze import Analysis, AnalysisOptions, analyze
from .relationships import CHILD_TYPES
from .sources import ForeignKeyRef, Source

PKey = tuple[str, frozenset]  # (table, columns)
FKey = tuple[str, tuple[str, ...], str, tuple[str, ...]]


@dataclass
class PRF:
    tp: int = 0
    fp: int = 0
    fn: int = 0

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if (self.tp + self.fp) else 1.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if (self.tp + self.fn) else 1.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if (p + r) else 0.0

    def to_dict(self) -> dict:
        return {
            "tp": self.tp, "fp": self.fp, "fn": self.fn,
            "precision": round(self.precision, 4), "recall": round(self.recall, 4), "f1": round(self.f1, 4),
        }


@dataclass
class EvalResult:
    dataset: str
    variant: str  # "sqlite" or "csv"
    pk: PRF
    fk: PRF
    pk_errors: list[dict] = field(default_factory=list)
    fk_errors: list[dict] = field(default_factory=list)
    seconds: float = 0.0

    def to_dict(self) -> dict:
        return {
            "dataset": self.dataset,
            "variant": self.variant,
            "pk": self.pk.to_dict(),
            "fk": self.fk.to_dict(),
            "pk_errors": self.pk_errors,
            "fk_errors": self.fk_errors,
            "seconds": round(self.seconds, 2),
        }


def ground_truth(source: Source) -> tuple[dict[str, tuple[str, ...]], list[ForeignKeyRef]]:
    return source.declared_primary_keys(), source.declared_foreign_keys()


def _fk_key(child_table: str, child_cols, parent_table: str, parent_cols) -> FKey:
    # SQL identifiers are case-insensitive; declared FKs sometimes differ in case.
    low = str.lower
    return (low(child_table), tuple(map(low, child_cols)), low(parent_table), tuple(map(low, parent_cols)))


def score_keys(a: Analysis, truth_pks: dict[str, tuple[str, ...]]) -> tuple[PRF, list[dict]]:
    prf = PRF()
    errors: list[dict] = []
    for t in a.tables:
        truth = truth_pks.get(t)
        pred = a.primary_keys.get(t)
        pred_cols = pred.columns if pred else None
        if truth and pred_cols and {c.lower() for c in truth} == {c.lower() for c in pred_cols}:
            prf.tp += 1
            continue
        if pred_cols:
            prf.fp += 1
        if truth:
            prf.fn += 1
        if not truth and not pred_cols:
            continue
        tp = a.tables[t]
        if tp.rows == 0:
            reason = "table is empty: nothing to infer from"
        elif pred_cols is None:
            reason = "no candidate key scored high enough"
        elif truth is None:
            reason = "table has no declared primary key"
        else:
            cand = next((k for k in a.candidates.get(t, []) if set(k.columns) == set(truth)), None)
            if cand is None and len(truth) > 1 and pred.exact and len(pred_cols) == 1 and pred.score >= 0.5:
                reason = (f"composite key not searched: single column {pred_cols[0]} is unique in the data "
                          f"and scored {pred.score:.2f} (>= 0.5)")
            elif cand is None:
                reason = "declared key is not unique/non-null in the data, or was not searched"
            else:
                reason = f"declared key ranked lower ({cand.score:.2f} vs {pred.score:.2f})"
        errors.append({
            "table": t,
            "declared": list(truth) if truth else None,
            "inferred": list(pred_cols) if pred_cols else None,
            "type": "wrong" if (truth and pred_cols) else ("missed" if truth else "extra"),
            "reason": reason,
        })
    return prf, errors


def _explain_fn(a: Analysis, fk: ForeignKeyRef, predicted: dict) -> str:
    ct, pt = fk.child_table, fk.parent_table
    if len(fk.child_columns) != 1:
        return "composite foreign key: only single-column FKs are inferred"
    cc, pc = fk.child_columns[0], fk.parent_columns[0]
    if ct not in a.tables or pt not in a.tables:
        return "table missing from source"
    # resolve case-insensitive identifiers to the names the source reports
    cc = next((c.name for c in a.tables[ct].columns if c.name.lower() == cc.lower()), cc)
    pc = next((c.name for c in a.tables[pt].columns if c.name.lower() == pc.lower()), pc)
    if a.tables[ct].rows == 0:
        return "child table is empty"
    if a.tables[pt].rows == 0:
        return "parent table is empty"
    got = predicted.get((ct.lower(), (cc.lower(),)))
    if got is not None:
        return f"column attributed to {got.parent_table}.{got.parent_columns[0]} instead (confidence {got.confidence:.2f})"
    try:
        col = a.tables[ct].column(cc)
    except KeyError:
        return f"declared child column {cc} not found in {ct}"
    if col.present == 0:
        return "child column has no values"
    if col.boolean_like:
        vals = sorted(col.canonical_counts())
        return (f"child column holds only {vals}: treated as boolean-like and not considered as a "
                "foreign key")
    if col.inferred_type not in CHILD_TYPES:
        return f"child column type '{col.inferred_type}' is not considered as a foreign key"
    if (pt, pc) not in a.diagnostics.get("targets", set()):
        pk = a.primary_keys.get(pt)
        return (f"{pt}.{pc} was not inferred as a key of {pt} "
                f"(inferred key: {', '.join(pk.columns) if pk else 'none'})")
    scored = a.diagnostics.get((ct, cc), [])
    hit = next((r for r in scored if r.parent_table == pt and r.parent_columns == (pc,)), None)
    if hit is None:
        return "child values are not sufficiently contained in the parent key (containment below threshold)"
    sugg = any(s.child_table == ct and s.child_columns == (cc,) for s in a.suggestions)
    rev = next((r for r in a.relationships if r.child_table == pt and r.child_columns == (pc,)
                and r.parent_table == ct and r.parent_columns == (cc,)), None)
    if rev is not None and scored and scored[0] is hit:
        return (f"dropped in favour of the reverse direction {rev.label()}: the two columns hold identical "
                f"key sets (one-to-one), and the tie ({hit.confidence:.2f} each) was broken the wrong way")
    if scored and scored[0] is not hit:
        return (f"lost to {scored[0].parent_table}.{scored[0].parent_columns[0]} "
                f"({scored[0].confidence:.2f} vs {hit.confidence:.2f})")
    return (f"scored {hit.confidence:.2f}, below the acceptance threshold"
            + (" (listed as a suggestion)" if sugg else "") + ": " + "; ".join(hit.evidence))


def score_relationships(a: Analysis, truth_fks: list[ForeignKeyRef]) -> tuple[PRF, list[dict]]:
    truth = {_fk_key(f.child_table, f.child_columns, f.parent_table, f.parent_columns): f for f in truth_fks}
    pred = {_fk_key(r.child_table, r.child_columns, r.parent_table, r.parent_columns): r
            for r in a.relationships if r.origin == "inferred"}
    by_child = {(k[0], k[1]): r for k, r in pred.items()}
    prf = PRF()
    errors: list[dict] = []
    for k, r in sorted(pred.items()):
        if k in truth:
            prf.tp += 1
        else:
            prf.fp += 1
            errors.append({
                "type": "false_positive",
                "relationship": r.label(),
                "confidence": round(r.confidence, 3),
                "reason": "; ".join(r.evidence),
            })
    for k, f in sorted(truth.items()):
        if k not in pred:
            prf.fn += 1
            errors.append({
                "type": "false_negative",
                "relationship": f"{f.child_table}.{','.join(f.child_columns)} -> "
                                f"{f.parent_table}.{','.join(f.parent_columns)}",
                "reason": _explain_fn(a, f, by_child),
            })
    return prf, errors


def evaluate_source(
    truth_source: Source, test_source: Source, dataset: str, variant: str,
    options: AnalysisOptions | None = None,
) -> EvalResult:
    """Ground truth comes from ``truth_source`` (declared constraints);
    inference runs on ``test_source`` with declared constraints ignored."""
    pks, fks = ground_truth(truth_source)
    opt = options or AnalysisOptions()
    opt.ignore_declared = True
    a = analyze(test_source, opt)
    pk_prf, pk_err = score_keys(a, pks)
    fk_prf, fk_err = score_relationships(a, fks)
    return EvalResult(dataset, variant, pk_prf, fk_prf, pk_err, fk_err, a.timings.get("total", 0.0))


# ---------------------------------------------------------------------------
# messy-data detection

KIND_TO_FINDING = {
    "orphans": "orphaned_rows",
    "duplicate_key": "duplicate_key",
    "null_key": "null_in_key",
    "whitespace": "whitespace",
    "case_variants": "case_variants",
    "date_format": "inconsistent_date_format",
    "empty_vs_null": "empty_vs_null",
    "mixed_types": "mixed_types",
}


def match_injections(manifest: list[dict], findings: list[dict], baseline_ids: set[str]) -> dict:
    """Match injected problems to findings by (check, table, column).

    Returns per-kind detection counts, the missed injections, and findings
    that match no injection split into *pre-existing* (also reported on the
    clean copy: real problems in the original data) and *false alarms*.
    """
    by_loc: dict[tuple, list[dict]] = {}
    for f in findings:
        for c in f["columns"]:
            by_loc.setdefault((f["kind"], f["table"], c), []).append(f)
    used: set[str] = set()
    per_kind: dict[str, dict] = {}
    missed = []
    for inj in manifest:
        kind = KIND_TO_FINDING[inj["kind"]]
        hits = by_loc.get((kind, inj["table"], inj["column"]), [])
        d = per_kind.setdefault(inj["kind"], {"injected": 0, "detected": 0})
        d["injected"] += 1
        if hits:
            d["detected"] += 1
            used.update(h["id"] for h in hits)
        else:
            missed.append(inj)
    unmatched = [f for f in findings if f["id"] not in used]
    pre = [f for f in unmatched if f["id"] in baseline_ids]
    false_alarms = [f for f in unmatched if f["id"] not in baseline_ids]
    injected = sum(d["injected"] for d in per_kind.values())
    detected = sum(d["detected"] for d in per_kind.values())
    return {
        "injected": injected,
        "detected": detected,
        "recall": round(detected / injected, 4) if injected else 1.0,
        "per_kind": per_kind,
        "missed": missed,
        "pre_existing": [f["id"] for f in pre],
        "false_alarms": [{"id": f["id"], "message": f["message"]} for f in false_alarms],
    }
