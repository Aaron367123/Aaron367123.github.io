"""Data sources.

A :class:`Source` is the only thing the analysis needs to know about where
data lives: table names, column names, a row count and an ordered row scan.
Declared constraints are optional extras that a source *may* expose (SQLite
does, CSV can't). Adding another engine (Postgres, Excel, Parquet...) means
implementing these few methods; nothing else in the package changes.
"""

from __future__ import annotations

import csv
import io
import os
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ForeignKeyRef:
    """A (possibly composite) foreign key: child columns -> parent columns."""

    child_table: str
    child_columns: tuple[str, ...]
    parent_table: str
    parent_columns: tuple[str, ...]


class Source(ABC):
    """Abstract tabular source. Implementations must be deterministic: two
    scans of the same table yield rows in the same order."""

    kind: str = "abstract"
    name: str = ""

    @abstractmethod
    def tables(self) -> list[str]: ...

    @abstractmethod
    def columns(self, table: str) -> list[str]: ...

    @abstractmethod
    def row_count(self, table: str) -> int: ...

    @abstractmethod
    def scan(self, table: str, columns: Iterable[str] | None = None) -> Iterator[tuple]:
        """Yield every row of ``table`` as a tuple (in ``columns`` order)."""

    # -- optional metadata -------------------------------------------------
    def declared_types(self, table: str) -> dict[str, str]:
        return {}

    def declared_primary_keys(self) -> dict[str, tuple[str, ...]]:
        return {}

    def declared_foreign_keys(self) -> list[ForeignKeyRef]:
        return []

    def close(self) -> None:  # noqa: B027 - optional hook, default does nothing
        return None

    def __enter__(self) -> Source:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def sampled_scan(
    source: Source, table: str, columns: Iterable[str] | None, max_rows: int | None
) -> Iterator[tuple]:
    """Scan ``table``, keeping at most ``max_rows`` rows by deterministic
    systematic sampling (evenly spaced rows, no randomness), so repeated runs
    and different machines see exactly the same sample."""
    n = source.row_count(table)
    it = source.scan(table, columns)
    if not max_rows or n <= max_rows:
        yield from it
        return
    prev = -1
    for i, row in enumerate(it):
        bucket = (i * max_rows) // n
        if bucket != prev:
            prev = bucket
            yield row


def _qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class SQLiteSource(Source):
    """A SQLite database file, opened read-only."""

    kind = "sqlite"

    def __init__(self, path: str | os.PathLike[str]):
        import sqlite3  # imported lazily: Pyodide loads it as a separate package

        self.path = Path(path)
        self.name = self.path.name
        if not self.path.exists():
            raise FileNotFoundError(path)
        uri = f"file:{self.path.resolve().as_posix()}?mode=ro"
        try:
            self._con = sqlite3.connect(uri, uri=True)
            self._con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        except sqlite3.Error:  # e.g. an in-memory FS that rejects URIs
            self._con = sqlite3.connect(str(self.path))
        # Bytes that aren't valid UTF-8 shouldn't crash profiling.
        self._con.text_factory = lambda b: b.decode("utf-8", "replace")
        self._columns: dict[str, list[str]] = {}
        self._counts: dict[str, int] = {}
        self._rowid: dict[str, bool] = {}

    def tables(self) -> list[str]:
        rows = self._con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name"
        ).fetchall()
        return [r[0] for r in rows]

    def _table_info(self, table: str) -> list[tuple]:
        return self._con.execute(f"PRAGMA table_info({_qi(table)})").fetchall()

    def columns(self, table: str) -> list[str]:
        if table not in self._columns:
            self._columns[table] = [r[1] for r in self._table_info(table)]
        return self._columns[table]

    def declared_types(self, table: str) -> dict[str, str]:
        return {r[1]: (r[2] or "") for r in self._table_info(table)}

    def row_count(self, table: str) -> int:
        if table not in self._counts:
            self._counts[table] = self._con.execute(f"SELECT COUNT(*) FROM {_qi(table)}").fetchone()[0]
        return self._counts[table]

    def _has_rowid(self, table: str) -> bool:
        if table not in self._rowid:
            try:
                self._con.execute(f"SELECT rowid FROM {_qi(table)} LIMIT 1")
                self._rowid[table] = True
            except Exception:
                self._rowid[table] = False
        return self._rowid[table]

    def scan(self, table: str, columns: Iterable[str] | None = None) -> Iterator[tuple]:
        cols = list(columns) if columns is not None else self.columns(table)
        sel = ", ".join(_qi(c) for c in cols) if cols else "1"
        order = " ORDER BY rowid" if self._has_rowid(table) else ""
        cur = self._con.execute(f"SELECT {sel} FROM {_qi(table)}{order}")
        while True:
            chunk = cur.fetchmany(5000)
            if not chunk:
                return
            yield from chunk

    def declared_primary_keys(self) -> dict[str, tuple[str, ...]]:
        out: dict[str, tuple[str, ...]] = {}
        for t in self.tables():
            info = [r for r in self._table_info(t) if r[5]]
            if info:
                out[t] = tuple(r[1] for r in sorted(info, key=lambda r: r[5]))
        return out

    def declared_foreign_keys(self) -> list[ForeignKeyRef]:
        pks = self.declared_primary_keys()
        out: list[ForeignKeyRef] = []
        for t in self.tables():
            rows = self._con.execute(f"PRAGMA foreign_key_list({_qi(t)})").fetchall()
            groups: dict[int, list[tuple]] = {}
            for r in rows:
                groups.setdefault(r[0], []).append(r)
            for _id, grp in sorted(groups.items()):
                grp.sort(key=lambda r: r[1])
                parent = grp[0][2]
                child_cols = tuple(r[3] for r in grp)
                parent_cols = tuple(r[4] for r in grp)
                if any(c is None for c in parent_cols):  # "REFERENCES parent" -> its PK
                    parent_cols = pks.get(parent, parent_cols)
                out.append(ForeignKeyRef(t, child_cols, parent, tuple(parent_cols)))
        return out

    def close(self) -> None:
        self._con.close()


class CSVSource(Source):
    """A folder of CSV files, one table per file (table name = file stem).

    CSV has no types and no NULL, so an empty field is read as NULL (the
    convention of nearly every export tool). Delimiter is sniffed per file.
    """

    kind = "csv"
    EXTENSIONS = (".csv", ".tsv")

    def __init__(self, files: dict[str, Callable[[], io.TextIOBase]], name: str = "csv"):
        self.name = name
        self._open = dict(sorted(files.items()))
        self._header: dict[str, list[str]] = {}
        self._dialect: dict[str, type[csv.Dialect] | csv.Dialect] = {}
        self._counts: dict[str, int] = {}

    # -- constructors ------------------------------------------------------
    @classmethod
    def from_folder(cls, folder: str | os.PathLike[str]) -> CSVSource:
        folder = Path(folder)
        files: dict[str, Callable[[], io.TextIOBase]] = {}
        for p in sorted(folder.iterdir()):
            if p.is_file() and p.suffix.lower() in cls.EXTENSIONS:
                files[p.stem] = _file_opener(p)
        if not files:
            raise ValueError(f"no .csv/.tsv files found in {folder}")
        return cls(files, name=folder.name)

    @classmethod
    def from_texts(cls, texts: dict[str, str], name: str = "csv") -> CSVSource:
        """Build from in-memory text, e.g. files dropped into the browser demo."""
        return cls({k: (lambda s=s: io.StringIO(s)) for k, s in texts.items()}, name=name)

    # -- internals ---------------------------------------------------------
    def _reader(self, table: str) -> Iterator[list[str]]:
        f = self._open[table]()
        try:
            if table not in self._dialect:
                head = f.read(65536)
                f.seek(0)
                try:
                    self._dialect[table] = csv.Sniffer().sniff(head, delimiters=",;\t|")
                except csv.Error:
                    self._dialect[table] = csv.excel
            yield from csv.reader(f, self._dialect[table])
        finally:
            f.close()

    def tables(self) -> list[str]:
        return list(self._open)

    def columns(self, table: str) -> list[str]:
        if table not in self._header:
            header = next(iter(self._reader(table)), [])
            seen: dict[str, int] = {}
            cols = []
            for i, h in enumerate(header):
                h = h.strip() or f"column_{i + 1}"
                if h in seen:
                    seen[h] += 1
                    h = f"{h}_{seen[h]}"
                else:
                    seen[h] = 1
                cols.append(h)
            self._header[table] = cols
        return self._header[table]

    def row_count(self, table: str) -> int:
        if table not in self._counts:
            n = -1
            for row in self._reader(table):
                if row or n < 0:
                    n += 1
            self._counts[table] = max(n, 0)
        return self._counts[table]

    def scan(self, table: str, columns: Iterable[str] | None = None) -> Iterator[tuple]:
        all_cols = self.columns(table)
        idx = [all_cols.index(c) for c in columns] if columns is not None else list(range(len(all_cols)))
        it = self._reader(table)
        next(it, None)  # header
        for row in it:
            if not row:
                continue
            yield tuple((row[i] if i < len(row) and row[i] != "" else None) for i in idx)


def _file_opener(p: Path) -> Callable[[], io.TextIOBase]:
    """Return a callable that opens ``p`` for streaming. The encoding is
    decided once (UTF-8 with optional BOM, falling back to Latin-1)."""
    encoding: list[str] = []

    def opener() -> io.TextIOBase:
        if not encoding:
            try:
                with open(p, encoding="utf-8-sig") as fh:
                    while fh.read(1 << 20):
                        pass
                encoding.append("utf-8-sig")
            except UnicodeDecodeError:
                encoding.append("latin-1")
        return open(p, encoding=encoding[0], newline="")  # noqa: SIM115

    return opener


SQLITE_MAGIC = b"SQLite format 3\x00"


def open_source(path: str | os.PathLike[str]) -> Source:
    """Open a SQLite file, a single CSV file, or a folder of CSVs."""
    p = Path(path)
    if p.is_dir():
        return CSVSource.from_folder(p)
    if not p.exists():
        raise FileNotFoundError(f"no such file or folder: {p}")
    with open(p, "rb") as fh:
        magic = fh.read(16)
    if magic == SQLITE_MAGIC:
        return SQLiteSource(p)
    if p.suffix.lower() in CSVSource.EXTENSIONS:
        return CSVSource({p.stem: _file_opener(p)}, name=p.name)
    raise ValueError(f"{p}: not a SQLite database, CSV file or folder of CSVs")


def export_csv(source: Source, folder: str | os.PathLike[str]) -> list[Path]:
    """Write every table of ``source`` to ``folder/<table>.csv``.

    NULL becomes an empty field, BLOBs become hex, everything else ``str()``.
    This deliberately throws away all type information: it's how the
    evaluation simulates a client sending a pile of CSV exports.
    """
    out_dir = Path(folder)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for t in source.tables():
        path = out_dir / f"{t}.csv"
        with open(path, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(source.columns(t))
            for row in source.scan(t):
                w.writerow(
                    "" if v is None else (bytes(v).hex() if isinstance(v, (bytes, memoryview)) else v)
                    for v in row
                )
        written.append(path)
    return written
