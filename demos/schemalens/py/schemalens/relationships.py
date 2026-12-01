"""Foreign-key discovery via inclusion dependencies.

Column A (child) is a candidate reference to key column B (parent) when the
distinct values of A are (mostly) contained in the values of B. Containment
alone produces many false positives: a ``Quantity`` column full of 1..5 is
"contained" in every integer primary key. Each candidate is therefore scored
with a weighted scorecard combining containment, type agreement and naming
evidence, minus penalties for known traps, and every score is returned with
the evidence that produced it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import names as N
from . import values as V
from .keys import KeyCandidate
from .profile import ColumnProfile, TableProfile

# Scorecard (frozen before the held-out evaluation).
W_NAME = 0.50
W_CONTAINMENT = 0.35
W_TYPE = 0.15
P_TINY_2 = 0.30  # child has <= 2 distinct values
P_TINY_5 = 0.20  # child has <= 5 distinct values
P_CHILD_IS_PK = 0.35  # child column is its own table's single-column key
P_SELF_REF = 0.30  # child and parent are the same table
P_AMBIGUOUS_EACH = 0.08  # per extra parent that also contains the values
P_AMBIGUOUS_MAX = 0.32

ACCEPT = 0.55  # at or above: asserted relationship
SUGGEST = 0.40  # between SUGGEST and ACCEPT: listed as a suggestion only

CHILD_TYPES = (V.INT, V.TEXT, V.UUID, V.EMAIL)
MAX_CHILD_LENGTH = 64


@dataclass
class Relationship:
    child_table: str
    child_columns: tuple[str, ...]
    parent_table: str
    parent_columns: tuple[str, ...]
    confidence: float
    origin: str = "inferred"  # or "declared"
    containment: float = 1.0  # share of child's distinct values found in parent
    row_containment: float = 1.0  # share of child's non-null rows found in parent
    child_distinct: int = 0
    parent_distinct: int = 0
    orphan_rows: int = 0
    orphan_values: list = field(default_factory=list)
    name_score: float = 0.0
    one_to_one: bool = False
    child_nullable: bool = False
    evidence: list[str] = field(default_factory=list)

    @property
    def key(self) -> tuple:
        return (self.child_table, self.child_columns, self.parent_table, self.parent_columns)

    def label(self) -> str:
        return (
            f"{self.child_table}.{','.join(self.child_columns)} -> "
            f"{self.parent_table}.{','.join(self.parent_columns)}"
        )

    def to_dict(self) -> dict:
        return {
            "child_table": self.child_table,
            "child_columns": list(self.child_columns),
            "parent_table": self.parent_table,
            "parent_columns": list(self.parent_columns),
            "confidence": round(self.confidence, 3),
            "origin": self.origin,
            "containment": round(self.containment, 4),
            "row_containment": round(self.row_containment, 4),
            "child_distinct": self.child_distinct,
            "parent_distinct": self.parent_distinct,
            "orphan_rows": self.orphan_rows,
            "orphan_values": [str(v) for v in self.orphan_values],
            "name_score": round(self.name_score, 3),
            "cardinality": "one-to-one" if self.one_to_one else "many-to-one",
            "child_nullable": self.child_nullable,
            "evidence": self.evidence,
        }


@dataclass
class _Target:
    table: str
    column: ColumnProfile
    values: set
    is_pk: bool


def _targets(
    tables: dict[str, TableProfile],
    pks: dict[str, KeyCandidate | None],
    candidates: dict[str, list[KeyCandidate]],
) -> list[_Target]:
    """Referenceable columns: each table's chosen single-column key, plus any
    other strong single-column candidate key."""
    out: list[_Target] = []
    all_names = list(tables)
    for tname, tp in tables.items():
        chosen = pks.get(tname)
        cols: list[tuple[str, bool]] = []
        if chosen is not None and len(chosen.columns) == 1:
            cols.append((chosen.columns[0], True))
        for k in candidates.get(tname, []):
            if len(k.columns) == 1 and k.exact and k.score >= 0.5 and (k.columns[0], True) not in cols:
                # A unique column named after another table's key (film_category.film_id,
                # store.manager_staff_id) is itself a reference, not something others point at.
                if N.refers_to_other_table(k.columns[0], tname, all_names) is not None:
                    continue
                cols.append((k.columns[0], False))
        for cname, is_pk in cols:
            col = tp.column(cname)
            out.append(_Target(tname, col, set(col.canonical_counts()), is_pk))
    return out


def _child_ok(col: ColumnProfile, table: str, all_tables: list[str]) -> bool:
    # A column holding one or two values looks boolean, but if it is named exactly after
    # another table's key (film.language_id, every film in English) it is still a reference.
    boolean_ok = not col.boolean_like or (
        col.inferred_type == V.INT and N.refers_to_other_table(col.name, table, all_tables) is not None
    )
    return (
        col.inferred_type in CHILD_TYPES
        and boolean_ok
        and col.present > 0
        and (col.length_max or 0) <= MAX_CHILD_LENGTH
        and not col.distinct_capped
    )


def _compatible(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if {a, b} <= {V.INT, V.TEXT}:
        return 0.5
    return 0.0


def infer_relationships(
    tables: dict[str, TableProfile],
    pks: dict[str, KeyCandidate | None],
    candidates: dict[str, list[KeyCandidate]],
    containment_threshold: float = 0.9,
    accept: float = ACCEPT,
    suggest: float = SUGGEST,
    diagnostics: dict | None = None,
) -> tuple[list[Relationship], list[Relationship]]:
    """Return (accepted, suggestions). At most one parent per child column.

    If ``diagnostics`` is a dict it is filled with every scored candidate,
    keyed by (child_table, child_column); the evaluation uses this to explain
    misses.
    """
    targets = _targets(tables, pks, candidates)
    if diagnostics is not None:
        diagnostics["targets"] = {(t.table, t.column.name) for t in targets}
    accepted: list[Relationship] = []
    suggestions: list[Relationship] = []
    for tname, tp in tables.items():
        own_pk = pks.get(tname)
        own_single_pk = own_pk.columns[0] if own_pk is not None and len(own_pk.columns) == 1 else None
        for col in tp.columns:
            if not _child_ok(col, tname, list(tables)):
                continue
            counts = col.canonical_counts()
            child_vals = set(counts)
            d = len(child_vals)
            total_rows = sum(counts.values())
            scored: list[Relationship] = []
            passing = 0
            for tg in targets:
                if tg.table == tname and tg.column.name == col.name:
                    continue
                if tg.table == tname and col.name == own_single_pk:
                    continue  # a table's own key never references another of its own columns
                type_ok = _compatible(col.inferred_type, tg.column.inferred_type)
                if type_ok == 0.0:
                    continue
                c_counts, c_vals, p_vals = counts, child_vals, tg.values
                if type_ok < 1.0:  # int vs text: compare as strings
                    c_counts = {}
                    for v, n in counts.items():
                        c_counts[str(v)] = c_counts.get(str(v), 0) + n
                    c_vals, p_vals = set(c_counts), {str(v) for v in tg.values}
                inter = c_vals & p_vals
                if not inter:
                    continue
                cont = len(inter) / len(c_vals)
                row_cont = sum(c_counts[v] for v in inter) / total_rows
                if not (cont >= containment_threshold or (row_cont >= 0.9 and cont >= 0.5)):
                    continue
                passing += 1
                scored.append(
                    _score(col, tp, tg, cont, row_cont, type_ok, d, own_single_pk, c_counts, c_vals, p_vals)
                )
            if not scored:
                continue
            # Ambiguity: values contained in many keys are weak evidence for
            # any one of them, unless the name points at one specifically.
            for r in scored:
                if r.name_score < 0.5 and passing > 1:
                    pen = min(P_AMBIGUOUS_MAX, P_AMBIGUOUS_EACH * (passing - 1))
                    r.confidence -= pen
                    r.evidence.append(f"{passing - 1} other key column(s) also contain these values (-{pen:.2f})")
                r.confidence = max(0.0, min(1.0, r.confidence))
            scored.sort(key=lambda r: (-r.confidence, -r.name_score, -r.parent_distinct, r.parent_table))
            if diagnostics is not None:
                diagnostics[(tname, col.name)] = list(scored)
            best = scored[0]
            if best.confidence >= accept:
                if len(scored) > 1:
                    runner = scored[1]
                    best.evidence.append(
                        f"best of {len(scored)} candidate parents (next: {runner.parent_table}."
                        f"{runner.parent_columns[0]} at {runner.confidence:.2f})"
                    )
                accepted.append(best)
            elif best.confidence >= suggest:
                suggestions.append(best)
    accepted = _drop_reverse_duplicates(accepted)
    accepted.sort(key=lambda r: (r.child_table, r.child_columns, r.parent_table))
    suggestions.sort(key=lambda r: -r.confidence)
    return accepted, suggestions


def _score(
    col: ColumnProfile,
    tp: TableProfile,
    tg: _Target,
    cont: float,
    row_cont: float,
    type_ok: float,
    d: int,
    own_single_pk: str | None,
    counts: dict,
    child_vals: set,
    parent_vals: set,
) -> Relationship:
    name, name_why = N.name_evidence(col.name, tg.table, tg.column.name)
    self_ref = tg.table == tp.name
    ev: list[str] = []
    contain_part = (cont + row_cont) / 2
    s = W_NAME * name + W_CONTAINMENT * contain_part + W_TYPE * type_ok
    ev.append(
        f"{cont:.1%} of {d} distinct values (and {row_cont:.1%} of rows) found in "
        f"{tg.table}.{tg.column.name} (+{W_CONTAINMENT * contain_part:.2f})"
    )
    ev.append(f"name: {name_why} (+{W_NAME * name:.2f})")
    ev.append(
        f"types: {col.inferred_type} -> {tg.column.inferred_type} (+{W_TYPE * type_ok:.2f})"
    )
    if d <= 5 and name < 0.9:
        pen = P_TINY_2 if d <= 2 else P_TINY_5
        if name >= 0.5:
            pen /= 2
        s -= pen
        ev.append(f"only {d} distinct value(s): weak evidence (-{pen:.2f})")
    if own_single_pk == col.name and not (name >= 0.9 and not self_ref):
        s -= P_CHILD_IS_PK
        ev.append(f"'{col.name}' is {tp.name}'s own key (-{P_CHILD_IS_PK:.2f})")
    if self_ref and name < 0.7:
        s -= P_SELF_REF
        ev.append(f"self-reference without naming evidence (-{P_SELF_REF:.2f})")
    orphans = child_vals - parent_vals
    orphan_rows = sum(counts[v] for v in orphans)
    sample = sorted(orphans, key=lambda v: (-counts[v], str(v)))[:5]
    return Relationship(
        child_table=tp.name,
        child_columns=(col.name,),
        parent_table=tg.table,
        parent_columns=(tg.column.name,),
        confidence=s,
        containment=cont,
        row_containment=row_cont,
        child_distinct=d,
        parent_distinct=len(tg.values),
        orphan_rows=orphan_rows,
        orphan_values=sample,
        name_score=name,
        one_to_one=col.is_unique,
        child_nullable=col.nulls > 0 or col.blanks > 0,
        evidence=ev,
    )


def _drop_reverse_duplicates(rels: list[Relationship]) -> list[Relationship]:
    """If A.x -> B.y and B.y -> A.x were both accepted (identical key sets,
    a one-to-one pair), keep only the better-named direction."""
    by_key = {(r.child_table, r.child_columns, r.parent_table, r.parent_columns): r for r in rels}
    drop: set[tuple] = set()
    for k, r in by_key.items():
        rev = (r.parent_table, r.parent_columns, r.child_table, r.child_columns)
        if rev in by_key and rev not in drop and k not in drop:
            other = by_key[rev]
            loser = r if (r.confidence, r.parent_distinct) < (other.confidence, other.parent_distinct) else other
            drop.add(loser.key)
    return [r for r in rels if r.key not in drop]


def measure_declared(
    fk_child: ColumnProfile, fk_parent: ColumnProfile
) -> tuple[float, float, int, list]:
    """Containment statistics for a declared single-column FK (for orphan reporting)."""
    counts = fk_child.canonical_counts()
    parent = set(fk_parent.canonical_counts())
    child = set(counts)
    if not child:
        return 1.0, 1.0, 0, []
    inter = child & parent
    total = sum(counts.values())
    orphans = child - parent
    orphan_rows = sum(counts[v] for v in orphans)
    sample = sorted(orphans, key=lambda v: (-counts[v], str(v)))[:5]
    return len(inter) / len(child), (total - orphan_rows) / total, orphan_rows, sample
