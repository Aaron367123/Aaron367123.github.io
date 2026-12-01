"""Identifier normalisation and name-similarity evidence.

Naming is *evidence*, never proof: every score here feeds a weighted
scorecard alongside what the data itself says.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

KEY_SUFFIXES = ("id", "key", "code", "no", "num", "number", "uuid", "guid", "pk")

# Columns that name a person's *role* rather than the table they point at,
# e.g. Customer.SupportRepId -> Employee.EmployeeId. Only used when the parent
# table looks like a table of people.
ROLE_WORDS = (
    "rep", "salesrep", "salesperson", "manager", "supervisor", "reportsto", "boss",
    "lead", "owner", "assignee", "assignedto", "agent", "createdby", "updatedby",
    "modifiedby", "approvedby", "author", "clerk", "handler", "mentor", "approver",
)
PERSON_TABLES = (
    "employee", "staff", "user", "person", "people", "member", "worker",
    "personnel", "agent", "account",
)

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def norm(name: str) -> str:
    """Lower-case and drop everything but letters and digits:
    ``Customer_ID`` -> ``customerid``."""
    return re.sub(r"[^0-9a-z]", "", name.lower())


def tokens(name: str) -> list[str]:
    """Split an identifier into lower-case words: ``ShipVia`` -> [ship, via]."""
    parts = re.split(r"[^0-9A-Za-z]+", name)
    out: list[str] = []
    for p in parts:
        out.extend(x.lower() for x in _CAMEL.split(p) if x)
    return out


def singular(word: str) -> str:
    """Tiny English singulariser, good enough for table names."""
    w = word
    if len(w) <= 3:
        return w
    if w.endswith("ies"):
        return w[:-3] + "y"
    if w.endswith(("sses", "shes", "ches", "xes", "uses")):
        return w[:-2]
    if w.endswith("people"):
        return w[:-6] + "person"
    if w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def table_stems(table: str) -> set[str]:
    """Normalised forms a column might use to refer to ``table``:
    ``Order Details`` -> {orderdetails, orderdetail}."""
    n = norm(table)
    stems = {n, singular(n)}
    # tbl_customer / t_customer style prefixes
    low = table.lower()
    for pre in ("tbl_", "tbl", "tb_", "t_"):
        if low.startswith(pre) and len(low) - len(pre) >= 3:
            rest = norm(table[len(pre):])
            stems |= {rest, singular(rest)}
            break
    return {s for s in stems if s}


def strip_key_suffix(col_norm: str) -> str:
    for suf in sorted(KEY_SUFFIXES, key=len, reverse=True):
        if col_norm.endswith(suf) and len(col_norm) > len(suf):
            return col_norm[: -len(suf)]
    return col_norm


def has_key_suffix(name: str) -> bool:
    n = norm(name)
    t = tokens(name)
    if n == "id":
        return True
    return bool(t) and (t[-1] in KEY_SUFFIXES or n.endswith("id"))


def is_own_key_name(column: str, table: str) -> bool:
    """``id``, ``CustomerId`` in Customer(s), ``customer_code`` in customers..."""
    c = norm(column)
    if c in ("id", "pk", "key", "uuid", "guid", "rowid"):
        return True
    return any(c == s + suf for s in table_stems(table) for suf in KEY_SUFFIXES)


def refers_to_other_table(column: str, table: str, all_tables: list[str]) -> str | None:
    """If ``column`` is named after a *different* table's key (``ArtistId`` in
    Album), return that table's name."""
    c = norm(column)
    for t in all_tables:
        if t == table:
            continue
        for s in table_stems(t):
            if len(s) >= 2 and any(c == s + suf for suf in KEY_SUFFIXES):
                return t
    return None


def name_evidence(child_col: str, parent_table: str, parent_col: str) -> tuple[float, str]:
    """Score (0..1) how strongly the *names* suggest child_col -> parent.

    Ordered from strongest to weakest; the first rule that fires wins.
    """
    c = norm(child_col)
    pc = norm(parent_col)
    stems = table_stems(parent_table)
    generic_pk = pc in ("id", "pk", "key", "code", "uuid", "guid")
    core = strip_key_suffix(c)

    if not generic_pk and c == pc:
        return 1.0, f"same name as parent key '{parent_col}'"
    for s in stems:
        if c in (s + "id", s + "key", s + "code", s + "no", s + "uuid"):
            return 1.0, f"'{child_col}' = <{parent_table}> + key suffix"
    if not generic_pk and len(pc) >= 4 and c.endswith(pc):
        return 0.85, f"'{child_col}' ends with parent key '{parent_col}' (role prefix)"
    for s in stems:
        if len(s) >= 3 and c.endswith(s + "id"):
            return 0.85, f"'{child_col}' ends with '{s}id'"
    for s in stems:
        if c == s:
            return 0.8, f"'{child_col}' is the parent table name"
    for s in stems:
        # "<prefix><table>" plus nothing or a key word: rental_duration describes a rental, it
        # doesn't point at one, so a trailing ordinary word disqualifies the match.
        if len(s) >= 4 and s in core and core[core.index(s) + len(s):] in ("", "ref", "fk"):
            return 0.75, f"'{child_col}' contains the parent table name '{s}'"
    if any(s.startswith(p) or s == p for s in stems for p in PERSON_TABLES):
        for w in sorted(ROLE_WORDS, key=len, reverse=True):
            if core == w or core.endswith(w) or core.startswith(w):
                return 0.7, f"role name '{child_col}' (~'{w}') pointing at a people table"
    toks = [t for t in tokens(child_col) if t not in KEY_SUFFIXES]
    for t in toks:
        # an abbreviation (ship -> shippers); the full table name followed by another word was
        # handled (and rejected) by the rule above
        if len(t) >= 4 and any(s.startswith(t) and s != t for s in stems):
            return 0.55, f"'{child_col}' word '{t}' is a prefix of '{parent_table}'"
    best = max((SequenceMatcher(None, core, s).ratio() for s in stems), default=0.0)
    if best >= 0.8 and len(core) >= 4:
        return 0.5, f"'{child_col}' is spelled similarly to '{parent_table}' ({best:.2f})"
    return 0.0, "no naming evidence"
