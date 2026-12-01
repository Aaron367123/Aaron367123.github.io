"""Column and table profiling.

One streaming pass per table builds a value->count Counter per column (capped
at ``distinct_cap`` distinct values). Every statistic is then derived from the
Counters, so each distinct value is classified once no matter how often it
repeats. Tables larger than ``max_rows`` are sampled deterministically (see
:func:`schemalens.sources.sampled_scan`).
"""

from __future__ import annotations

import zlib
from collections import Counter
from dataclasses import dataclass, field

from . import values as V
from .sources import Source, sampled_scan

NULL_TOKENS = {"null", "n/a", "#n/a", "none", "nil", "(null)", "<null>", "nan"}


class BlobDigest:
    """Stand-in for a BLOB value: equal blobs compare equal, but we don't keep
    megabytes of image data in memory while profiling."""

    __slots__ = ("size", "crc")

    def __init__(self, data: bytes):
        self.size = len(data)
        self.crc = zlib.crc32(data)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, BlobDigest) and (self.size, self.crc) == (other.size, other.crc)

    def __hash__(self) -> int:
        return hash((self.size, self.crc))

    def __repr__(self) -> str:
        return f"<blob {self.size} bytes>"


def _missing_kind(v: object) -> str | None:
    """'blank' for empty/whitespace strings, 'token' for 'NULL'/'N/A'-style
    placeholders, None for a real value."""
    if isinstance(v, str):
        s = v.strip()
        if s == "":
            return "blank"
        if s.lower() in NULL_TOKENS:
            return "token"
    return None


@dataclass
class ColumnProfile:
    table: str
    name: str
    position: int
    declared_type: str = ""
    rows: int = 0
    nulls: int = 0
    blanks: int = 0  # empty or whitespace-only strings
    null_tokens: int = 0  # 'NULL', 'N/A', ... written as text
    distinct: int = 0
    distinct_capped: bool = False
    inferred_type: str = V.EMPTY
    type_share: float = 1.0
    type_counts: dict[str, int] = field(default_factory=dict)
    min: object = None
    max: object = None
    mean: float | None = None
    stdev: float | None = None
    length_min: int | None = None
    length_max: int | None = None
    top_values: list[tuple[object, int]] = field(default_factory=list)
    patterns: list[tuple[str, float]] = field(default_factory=list)
    date_formats: dict[str, int] = field(default_factory=dict)
    whitespace_padded: int = 0
    boolean_like: bool = False
    int_density: float | None = None  # distinct / (max - min + 1) for ints
    counter: Counter = field(default_factory=Counter, repr=False)
    _canon: dict | None = field(default=None, repr=False)

    # -- derived -----------------------------------------------------------
    @property
    def non_null(self) -> int:
        return self.rows - self.nulls

    @property
    def present(self) -> int:
        """Rows with a real value (not NULL, blank or a null token)."""
        return self.rows - self.nulls - self.blanks - self.null_tokens

    @property
    def null_rate(self) -> float:
        return (self.nulls / self.rows) if self.rows else 0.0

    @property
    def uniqueness(self) -> float:
        nn = self.non_null
        return (self.distinct / nn) if nn else 0.0

    @property
    def is_unique(self) -> bool:
        return self.non_null > 0 and not self.distinct_capped and self.distinct == self.non_null

    def canonical_counts(self) -> dict:
        """canonical value -> row count, ignoring NULL/blank/null tokens."""
        if self._canon is None:
            out: dict = {}
            t = self.inferred_type
            for v, c in self.counter.items():
                if v is None or _missing_kind(v) is not None:
                    continue
                k = V.canonical(v, t)
                out[k] = out.get(k, 0) + c
            self._canon = out
        return self._canon

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "position": self.position,
            "declared_type": self.declared_type or None,
            "inferred_type": self.inferred_type,
            "type_share": round(self.type_share, 4),
            "type_counts": dict(sorted(self.type_counts.items())),
            "rows": self.rows,
            "nulls": self.nulls,
            "null_rate": round(self.null_rate, 4),
            "blanks": self.blanks,
            "null_tokens": self.null_tokens,
            "distinct": self.distinct,
            "distinct_capped": self.distinct_capped,
            "uniqueness": round(self.uniqueness, 4),
            "min": _jsonable(self.min),
            "max": _jsonable(self.max),
            "mean": None if self.mean is None else round(self.mean, 4),
            "stdev": None if self.stdev is None else round(self.stdev, 4),
            "length_min": self.length_min,
            "length_max": self.length_max,
            "top_values": [[_jsonable(v), c] for v, c in self.top_values],
            "patterns": [[p, round(s, 4)] for p, s in self.patterns],
            "date_formats": dict(sorted(self.date_formats.items())),
            "whitespace_padded": self.whitespace_padded,
            "boolean_like": self.boolean_like,
        }


@dataclass
class TableProfile:
    name: str
    rows: int
    rows_profiled: int
    columns: list[ColumnProfile]

    @property
    def sampled(self) -> bool:
        return self.rows_profiled < self.rows

    def column(self, name: str) -> ColumnProfile:
        for c in self.columns:
            if c.name == name:
                return c
        raise KeyError(name)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "rows": self.rows,
            "rows_profiled": self.rows_profiled,
            "sampled": self.sampled,
            "columns": [c.to_dict() for c in self.columns],
        }


def _jsonable(v: object) -> object:
    if v is None or isinstance(v, (int, float, str, bool)):
        return v
    return str(v)


def profile_table(
    source: Source, table: str, max_rows: int | None = 1_000_000, distinct_cap: int = 200_000
) -> TableProfile:
    cols = source.columns(table)
    declared = source.declared_types(table)
    n_total = source.row_count(table)
    counters: list[Counter] = [Counter() for _ in cols]
    capped = [False] * len(cols)
    n = 0
    for row in sampled_scan(source, table, cols, max_rows):
        n += 1
        for i, v in enumerate(row):
            if isinstance(v, (bytes, bytearray, memoryview)):
                v = BlobDigest(bytes(v))
            ctr = counters[i]
            if v in ctr:
                ctr[v] += 1
            elif v is None or len(ctr) < distinct_cap:
                ctr[v] = 1
            else:
                capped[i] = True
    profiles = [
        _profile_column(table, name, i, declared.get(name, ""), n, counters[i], capped[i])
        for i, name in enumerate(cols)
    ]
    return TableProfile(table, n_total, n, profiles)


def _profile_column(
    table: str, name: str, pos: int, declared: str, rows: int, ctr: Counter, capped: bool
) -> ColumnProfile:
    cp = ColumnProfile(table=table, name=name, position=pos, declared_type=declared, rows=rows)
    cp.counter = ctr
    cp.distinct_capped = capped
    type_counts: Counter = Counter()
    fmt_counts: Counter = Counter()
    shape_counts: Counter = Counter()
    lengths: list[int] = []
    per_type_values: dict[str, list] = {}
    cp.nulls = ctr.get(None, 0)
    distinct = 0
    for v, c in ctr.items():
        if v is None:
            continue
        distinct += 1
        miss = _missing_kind(v)
        if miss == "blank":
            cp.blanks += c
            continue
        if miss == "token":
            cp.null_tokens += c
            continue
        if isinstance(v, BlobDigest):
            t = V.BLOB
        else:
            t = V.classify(v)
        type_counts[t] += c
        per_type_values.setdefault(t, []).append(v)
        if isinstance(v, str):
            if v != v.strip():
                cp.whitespace_padded += c
            if t in (V.DATE, V.DATETIME):
                f = V.date_format(v.strip())
                if f:
                    fmt_counts[f] += c
        if t != V.BLOB:
            s = str(v)
            lengths.append(len(s))
            shape_counts[V.shape(s)] += c
    cp.distinct = distinct
    cp.type_counts = dict(type_counts)
    t, share = V.resolve_type(type_counts)
    cp.inferred_type, cp.type_share = t, share
    if lengths:
        cp.length_min, cp.length_max = min(lengths), max(lengths)
    present = sum(type_counts.values())
    if present:
        cp.patterns = [(p, k / present) for p, k in shape_counts.most_common(3)]
    cp.date_formats = dict(fmt_counts)
    cp.top_values = [
        (v, c) for v, c in ctr.most_common(6) if v is not None and _missing_kind(v) is None
    ][:5]

    # min / max / mean on values conforming to the inferred type
    if t in (V.INT, V.FLOAT):
        nums = [
            (V.to_number(v), c)
            for typ in (V.INT, V.FLOAT)
            for v in per_type_values.get(typ, [])
        ]
        nums = [(x, c) for x, c in nums if x is not None]
        if nums:
            lo = min(x for x, _ in nums)
            hi = max(x for x, _ in nums)
            cp.min = int(lo) if t == V.INT else lo
            cp.max = int(hi) if t == V.INT else hi
            total = sum(c for _, c in nums)
            mean = sum(x * c for x, c in nums) / total
            cp.mean = mean
            if total > 1:
                # weighted population stdev from distinct values and counts
                var = sum(c * (x - mean) ** 2 for x, c in nums) / total
                cp.stdev = var**0.5
            if t == V.INT:
                distinct_ints = {int(x) for x, _ in nums}
                span = int(hi) - int(lo) + 1
                cp.int_density = len(distinct_ints) / span if span > 0 else None
                cp.boolean_like = distinct_ints <= {0, 1}
    elif t == V.BOOL:
        cp.boolean_like = True
    elif t not in (V.BLOB, V.EMPTY):
        vals = [str(v) for typ in (t,) for v in per_type_values.get(typ, [])]
        if t == V.DATETIME:
            vals += [str(v) for v in per_type_values.get(V.DATE, [])]
        if vals:
            cp.min, cp.max = min(vals), max(vals)
    return cp


def profile_source(
    source: Source, max_rows: int | None = 1_000_000, distinct_cap: int = 200_000
) -> list[TableProfile]:
    return [profile_table(source, t, max_rows, distinct_cap) for t in source.tables()]
