"""Candidate-key discovery and ranking.

A *candidate key* is a set of columns whose values are non-null and unique
across the profiled rows. Uniqueness alone over-generates (every free-text
column in a 10-row table is "unique"), so candidates are ranked with a
documented, additive scorecard and the top one becomes the inferred primary
key. See README "How inference works" for the table of weights.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations

from . import names as N
from . import values as V
from .profile import ColumnProfile, TableProfile
from .sources import Source, sampled_scan

# Scorecard weights (single-column keys). Frozen before the held-out run.
W_UNIQUE_BASE = 0.40
W_OWN_NAME = 0.30  # id, <table>id, <table>_id, <table>_code ...
W_KEY_SUFFIX = 0.15  # ends in id/key/code/no but not the table's own name
P_OTHER_TABLE = 0.20  # named after another table's key -> probably an FK
W_INT = 0.10
W_UUID = 0.10
W_SEQUENCE = 0.10  # dense integer range (density >= 0.9)
W_FIRST = 0.10
W_SECOND = 0.05
P_LONG_TEXT = 0.20  # max length > 40: names/descriptions unique by accident
P_FLOAT = 0.25
P_TEMPORAL = 0.25
P_EMAIL = 0.05
P_APPROXIMATE = 0.25  # near-unique / few nulls: a broken key, reported as such

# Composite keys
W_COMPOSITE_BASE = 0.35
W_COMPOSITE_IDLIKE = 0.15  # times fraction of id-like member columns
W_JUNCTION = 0.25  # every member is named after some table's key
W_LEADING = 0.05
P_EXTRA_COLUMN = 0.05

MIN_PK_SCORE = 0.30  # below this no primary key is asserted
APPROX_MIN_UNIQUENESS = 0.80
APPROX_MAX_NULL_RATE = 0.20


@dataclass
class KeyCandidate:
    table: str
    columns: tuple[str, ...]
    score: float
    exact: bool = True  # False: near-unique or a few nulls (a broken key)
    declared: bool = False
    reasons: list[str] = field(default_factory=list)
    duplicate_values: int = 0
    null_rows: int = 0

    def to_dict(self) -> dict:
        return {
            "columns": list(self.columns),
            "score": round(self.score, 3),
            "exact": self.exact,
            "declared": self.declared,
            "reasons": self.reasons,
            "duplicate_values": self.duplicate_values,
            "null_rows": self.null_rows,
        }


def _keyable(col: ColumnProfile) -> bool:
    return col.inferred_type not in (V.BLOB, V.EMPTY, V.BOOL) and not col.boolean_like


def score_single(col: ColumnProfile, table: TableProfile, all_tables: list[str]) -> tuple[float, list[str]]:
    s = W_UNIQUE_BASE
    why = [f"unique and non-null over {table.rows_profiled} rows (+{W_UNIQUE_BASE:.2f})"]
    other = N.refers_to_other_table(col.name, table.name, all_tables)
    if N.is_own_key_name(col.name, table.name):
        s += W_OWN_NAME
        why.append(f"name '{col.name}' is this table's own key name (+{W_OWN_NAME:.2f})")
    elif other:
        s -= P_OTHER_TABLE
        why.append(f"named after table '{other}': looks like a foreign key (-{P_OTHER_TABLE:.2f})")
    elif N.has_key_suffix(col.name):
        s += W_KEY_SUFFIX
        why.append(f"key-like suffix (+{W_KEY_SUFFIX:.2f})")
    t = col.inferred_type
    if t == V.INT:
        s += W_INT
        why.append(f"integer (+{W_INT:.2f})")
        if col.int_density is not None and col.int_density >= 0.9 and col.distinct > 1:
            s += W_SEQUENCE
            why.append(f"dense integer sequence, density {col.int_density:.2f} (+{W_SEQUENCE:.2f})")
    elif t == V.UUID:
        s += W_UUID
        why.append(f"UUID values (+{W_UUID:.2f})")
    elif t == V.FLOAT:
        s -= P_FLOAT
        why.append(f"floating-point (-{P_FLOAT:.2f})")
    elif t in (V.DATE, V.DATETIME):
        s -= P_TEMPORAL
        why.append(f"date/time values (-{P_TEMPORAL:.2f})")
    elif t == V.EMAIL:
        s -= P_EMAIL
        why.append(f"e-mail addresses (-{P_EMAIL:.2f})")
    if t == V.TEXT and (col.length_max or 0) > 40:
        s -= P_LONG_TEXT
        why.append(f"long text, max length {col.length_max} (-{P_LONG_TEXT:.2f})")
    if col.position == 0:
        s += W_FIRST
        why.append(f"first column (+{W_FIRST:.2f})")
    elif col.position == 1:
        s += W_SECOND
        why.append(f"second column (+{W_SECOND:.2f})")
    return max(0.0, min(1.0, s)), why


def _idlike(name: str, table: str, all_tables: list[str]) -> bool:
    return (
        N.has_key_suffix(name)
        or N.is_own_key_name(name, table)
        or N.refers_to_other_table(name, table, all_tables) is not None
    )


def _named_for_a_table(name: str, table: str, all_tables: list[str]) -> bool:
    return N.is_own_key_name(name, table) or N.refers_to_other_table(name, table, all_tables) is not None


def _combo_is_unique(source: Source, table: str, cols: tuple[str, ...], max_rows: int | None) -> bool:
    seen: set[tuple] = set()
    for row in sampled_scan(source, table, cols, max_rows):
        if None in row or row in seen:
            return False
        seen.add(row)
    return True


def find_candidate_keys(
    source: Source,
    table: TableProfile,
    all_tables: list[str],
    max_rows: int | None = 1_000_000,
    composite_max_columns: int = 3,
    composite_pool: int = 8,
) -> list[KeyCandidate]:
    """Return candidate keys for one table, best first."""
    if table.rows_profiled == 0:
        return []
    out: list[KeyCandidate] = []
    for col in table.columns:
        if not _keyable(col):
            continue
        if col.is_unique and col.nulls == 0:
            s, why = score_single(col, table, all_tables)
            out.append(KeyCandidate(table.name, (col.name,), s, True, reasons=why))
        elif (
            N.is_own_key_name(col.name, table.name)
            and not col.distinct_capped
            and col.non_null > 0
            and col.uniqueness >= APPROX_MIN_UNIQUENESS
            and col.null_rate <= APPROX_MAX_NULL_RATE
            and col.distinct >= 2
        ):
            # A key column the data has broken: a few duplicates or NULLs.
            s, why = score_single(col, table, all_tables)
            s -= P_APPROXIMATE
            dups = sum(1 for v, c in col.counter.items() if v is not None and c > 1)
            why.append(
                f"NOT exact: {dups} duplicated value(s), {col.nulls} NULL(s) (-{P_APPROXIMATE:.2f})"
            )
            out.append(
                KeyCandidate(
                    table.name, (col.name,), max(0.0, s), False, reasons=why,
                    duplicate_values=dups, null_rows=col.nulls,
                )
            )
    # A unique column named after *another* table's key (film_id in film_category) is more
    # likely a reference that happens to be unique than this table's key, so it doesn't stop
    # the composite search; a composite key still has to earn the junction bonus to beat it.
    best_single = max(
        (k.score for k in out
         if k.exact and N.refers_to_other_table(k.columns[0], table.name, all_tables) is None),
        default=0.0,
    )
    if best_single < 0.5 and composite_max_columns >= 2 and table.rows_profiled > 1:
        out.extend(_composite_keys(source, table, all_tables, max_rows, composite_max_columns, composite_pool))
    out.sort(key=lambda k: (-k.score, len(k.columns), [table.column(c).position for c in k.columns]))
    return out


def _composite_keys(
    source: Source,
    table: TableProfile,
    all_tables: list[str],
    max_rows: int | None,
    max_cols: int,
    pool_size: int,
) -> list[KeyCandidate]:
    """Bounded search for minimal unique column combinations.

    Pool: non-null, keyable, non-float columns with short values, id-like
    names first. Pairs are tried before triples; a triple containing an
    already-unique pair is skipped (keys must be minimal), and a combination
    whose distinct-count product is below the row count is pruned without a
    scan.
    """
    n = table.rows_profiled
    weak_unique = {
        c.name for c in table.columns
        if c.is_unique and (score_single(c, table, all_tables)[0] < 0.5
                            or N.refers_to_other_table(c.name, table.name, all_tables) is not None)
    }
    pool = [
        c
        for c in table.columns
        if _keyable(c)
        and c.nulls == 0
        and c.blanks == 0
        and c.inferred_type not in (V.FLOAT,)
        and (c.length_max or 0) <= 50
        # A unique column normally makes any superset non-minimal, but a weak
        # one (e.g. TerritoryID in a junction table where each territory has
        # one employee) shouldn't hide the composite key.
        and (not c.is_unique or c.name in weak_unique)
    ]
    pool.sort(key=lambda c: (not _idlike(c.name, table.name, all_tables), -c.distinct, c.position))
    pool = pool[:pool_size]
    found: list[KeyCandidate] = []
    unique_sets: list[set[str]] = []
    for k in range(2, max_cols + 1):
        if k > 2 and found:
            break  # a unique pair exists; don't go wider
        for combo in combinations(pool, k):
            names = tuple(c.name for c in sorted(combo, key=lambda c: c.position))
            if any(u <= set(names) for u in unique_sets):
                continue
            # A combination containing an already-unique column is not minimal; allow it only
            # for junction tables, where every member is named after some table's key.
            if any(c.is_unique for c in combo) and not all(
                _named_for_a_table(c.name, table.name, all_tables) for c in combo
            ):
                continue
            prod = 1
            for c in combo:
                prod *= max(c.distinct, 1)
            if prod < n:
                continue
            if not _combo_is_unique(source, table.name, names, max_rows):
                continue
            unique_sets.append(set(names))
            s = W_COMPOSITE_BASE
            why = [f"columns jointly unique over {n} rows (+{W_COMPOSITE_BASE:.2f})"]
            frac = sum(_idlike(c, table.name, all_tables) for c in names) / len(names)
            if frac:
                s += W_COMPOSITE_IDLIKE * frac
                why.append(f"{frac:.0%} of columns have key-like names (+{W_COMPOSITE_IDLIKE * frac:.2f})")
            if all(_named_for_a_table(c, table.name, all_tables) for c in names):
                s += W_JUNCTION
                why.append(f"every column is named after a table's key: junction table (+{W_JUNCTION:.2f})")
            positions = sorted(table.column(c).position for c in names)
            if positions == list(range(len(names))):
                s += W_LEADING
                why.append(f"leading columns of the table (+{W_LEADING:.2f})")
            if len(names) > 2:
                s -= P_EXTRA_COLUMN * (len(names) - 2)
                why.append(f"{len(names)} columns (-{P_EXTRA_COLUMN * (len(names) - 2):.2f})")
            if any(table.column(c).inferred_type in (V.DATE, V.DATETIME) for c in names):
                s -= 0.10
                why.append("contains a date/time column (-0.10)")
            found.append(KeyCandidate(table.name, names, max(0.0, min(1.0, s)), True, reasons=why))
    return found


def choose_primary_key(cands: list[KeyCandidate]) -> KeyCandidate | None:
    if cands and cands[0].score >= MIN_PK_SCORE:
        return cands[0]
    return None
