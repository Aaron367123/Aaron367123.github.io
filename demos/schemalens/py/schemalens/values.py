"""Value-level type inference, canonicalisation and format detection.

Everything here works on the *values* of a column, never on declared types,
so a CSV (where every value is a string) and a typed SQLite column produce
the same answer.
"""

from __future__ import annotations

import re
from datetime import datetime

# Inferred semantic types, from most to least specific within each family.
INT = "int"
FLOAT = "float"
BOOL = "bool"
DATE = "date"
DATETIME = "datetime"
UUID = "uuid"
EMAIL = "email"
TEXT = "text"
BLOB = "blob"
EMPTY = "empty"  # column with no non-null values

ALL_TYPES = (INT, FLOAT, BOOL, DATE, DATETIME, UUID, EMAIL, TEXT, BLOB)

_INT_RE = re.compile(r"^[+-]?(?:0|[1-9]\d*)$")
_ZERO_PADDED_RE = re.compile(r"^0\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+(?:\.\d*)?[eE][+-]?\d+)$")
_BOOL_WORDS = {"true", "false", "yes", "no", "t", "f", "y", "n"}
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_EMAIL_RE = re.compile(r"^[\w.%+'-]+@[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,}$")

# Date / datetime formats we recognise. Each entry: (label, regex, strptime
# formats to validate with, is_datetime). The regex is a cheap pre-filter; the
# strptime check rejects impossible dates such as 2021-13-45.
_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
DATE_FORMATS: list[tuple[str, re.Pattern[str], tuple[str, ...], bool]] = [
    ("YYYY-MM-DD", re.compile(r"^\d{4}-\d{2}-\d{2}$"), ("%Y-%m-%d",), False),
    (
        "YYYY-MM-DD hh:mm[:ss]",
        re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$"),
        (),
        True,
    ),
    ("YYYY/MM/DD", re.compile(r"^\d{4}/\d{2}/\d{2}$"), ("%Y/%m/%d",), False),
    ("MM/DD/YYYY", re.compile(r"^\d{1,2}/\d{1,2}/\d{4}$"), ("%m/%d/%Y",), False),
    ("DD/MM/YYYY", re.compile(r"^\d{1,2}/\d{1,2}/\d{4}$"), ("%d/%m/%Y",), False),
    ("DD.MM.YYYY", re.compile(r"^\d{1,2}\.\d{1,2}\.\d{4}$"), ("%d.%m.%Y",), False),
    ("DD-Mon-YYYY", re.compile(rf"^\d{{1,2}}-(?:{_MONTHS})[a-z]*-\d{{4}}$", re.I), ("%d-%b-%Y", "%d-%B-%Y"), False),
    ("Mon DD, YYYY", re.compile(rf"^(?:{_MONTHS})[a-z]* \d{{1,2}}, \d{{4}}$", re.I), ("%b %d, %Y", "%B %d, %Y"), False),
    (
        "MM/DD/YYYY hh:mm",
        re.compile(r"^\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}(?::\d{2})?(?: ?[AaPp][Mm])?$"),
        (),
        True,
    ),
]

# A date-like column whose values are all "N/N/YYYY" cannot tell US from
# European order apart from the values >12. We group the two slash formats
# into one "family" for consistency checks so an all-US column isn't flagged.
SLASH_FAMILY = {"MM/DD/YYYY": "N/N/YYYY", "DD/MM/YYYY": "N/N/YYYY"}


def _valid_iso_datetime(s: str) -> bool:
    # Validate the date and hh:mm[:ss] part only; the regex already vetted the
    # rest. (datetime.fromisoformat differs between Python 3.10 and 3.11+.)
    head = s[:19].replace("T", " ")
    fmt = "%Y-%m-%d %H:%M:%S" if len(head) == 19 and head[16] == ":" else "%Y-%m-%d %H:%M"
    try:
        datetime.strptime(head[: 19 if fmt.endswith("%S") else 16], fmt)
        return True
    except ValueError:
        return False


def _valid_us_datetime(s: str) -> bool:
    for fmt in ("%m/%d/%Y %H:%M", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %I:%M%p"):
        try:
            datetime.strptime(s.upper(), fmt)
            return True
        except ValueError:
            continue
    return False


def date_format(s: str) -> str | None:
    """Return the label of the date/datetime format ``s`` is written in, or None.

    For an ambiguous slash date such as 03/04/2021 the US reading is reported;
    04/25/2021 is US, 25/04/2021 is DD/MM/YYYY.
    """
    if len(s) < 8 or len(s) > 35 or not s[0].isalnum():
        return None
    for label, rx, fmts, is_dt in DATE_FORMATS:
        if not rx.match(s):
            continue
        if is_dt:
            ok = _valid_iso_datetime(s) if label.startswith("YYYY") else _valid_us_datetime(s)
            if ok:
                return label
            continue
        for fmt in fmts:
            try:
                datetime.strptime(s, fmt)
                return label
            except ValueError:
                continue
    return None


def is_datetime_format(label: str) -> bool:
    return any(lbl == label and dt for lbl, _rx, _f, dt in DATE_FORMATS)


def classify(value: object) -> str | None:
    """Classify one raw value. Returns None for SQL NULL.

    Strings are classified by content. Zero-padded digit strings such as
    ``"01581"`` are TEXT (codes), not INT, because converting them loses data.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return BOOL
    if isinstance(value, int):
        return INT
    if isinstance(value, float):
        return FLOAT
    if isinstance(value, (bytes, bytearray, memoryview)):
        return BLOB
    s = str(value).strip()
    if s == "":
        return TEXT
    if _INT_RE.match(s):
        return INT
    if _ZERO_PADDED_RE.match(s):
        return TEXT
    if _FLOAT_RE.match(s):
        return FLOAT
    if s.lower() in _BOOL_WORDS:
        return BOOL
    if _UUID_RE.match(s):
        return UUID
    if "@" in s and _EMAIL_RE.match(s):
        return EMAIL
    if s[0].isdigit() or s[:3].lower() in _MONTHS:
        fmt = date_format(s)
        if fmt is not None:
            return DATETIME if is_datetime_format(fmt) else DATE
    return TEXT


def resolve_type(type_counts: dict[str, int]) -> tuple[str, float]:
    """Pick a column type from per-type row counts.

    Returns (type, share) where share is the fraction of non-null rows that
    conform to the chosen type. Rules, in order:

    * a single observed type wins outright;
    * INT+FLOAT widens to FLOAT, DATE+DATETIME widens to DATETIME;
    * BOOL+INT where the ints are only 0/1 is handled by the caller;
    * otherwise the dominant type wins if it covers >= 90% of rows (the rest
      are reported as a mixed-type finding), else the column is TEXT.
    """
    counts = {t: c for t, c in type_counts.items() if c > 0}
    total = sum(counts.values())
    if total == 0:
        return EMPTY, 1.0
    if len(counts) == 1:
        return next(iter(counts)), 1.0
    keys = set(counts)
    if keys <= {INT, FLOAT}:
        return FLOAT, 1.0
    if keys <= {DATE, DATETIME}:
        return DATETIME, 1.0
    merged = dict(counts)
    if INT in merged and FLOAT in merged:
        merged[FLOAT] += merged.pop(INT)
    if DATE in merged and DATETIME in merged:
        merged[DATETIME] += merged.pop(DATE)
    dom, dom_n = max(merged.items(), key=lambda kv: (kv[1], kv[0] != TEXT))
    share = dom_n / total
    if share >= 0.9:
        return dom, share
    return TEXT, counts.get(TEXT, 0) / total


def canonical(value: object, col_type: str) -> object:
    """Canonical form used to compare values across columns and sources.

    The point is that SQLite ``5`` (int), ``5.0`` (float) and CSV ``"5"`` all
    compare equal when the column is integer-typed, while ``"01581"`` stays a
    string. Returns None for NULL.
    """
    if value is None:
        return None
    if col_type in (INT, FLOAT, BOOL):
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value) if value.is_integer() else value
        s = str(value).strip()
        if _INT_RE.match(s):
            return int(s)
        if _FLOAT_RE.match(s):
            f = float(s)
            return int(f) if f.is_integer() else f
        return s
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def to_number(value: object) -> float | None:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except ValueError:
        return None


_SHAPE_SUBS = [
    (re.compile(r"[A-Z]"), "A"),
    (re.compile(r"[a-z]"), "a"),
    (re.compile(r"[0-9]"), "9"),
]


def shape(value: object, max_len: int = 24) -> str:
    """A compact "shape" of a value: letters -> A/a, digits -> 9, runs compressed.

    ``"T2N 1N4"`` -> ``"A9A 9A9"``; ``"2009-01-01"`` -> ``"9{4}-9{2}-9{2}"``.
    Used for the per-column pattern summary.
    """
    s = str(value)
    if len(s) > 64:
        return "<long text>"
    for rx, rep in _SHAPE_SUBS:
        s = rx.sub(rep, s)
    out: list[str] = []
    i = 0
    while i < len(s):
        j = i
        while j < len(s) and s[j] == s[i]:
            j += 1
        run = j - i
        ch = s[i]
        if ch in "Aa9" and run > 2:
            out.append(f"{ch}{{{run}}}")
        else:
            out.append(ch * run)
        i = j
    res = "".join(out)
    if len(res) > max_len:
        res = res[: max_len - 1] + "~"
    return res
