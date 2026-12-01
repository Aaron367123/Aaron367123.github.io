"""Command-line interface: ``schemalens profile|infer|quality|report|export-csv``."""

from __future__ import annotations

import argparse
import contextlib
import sys
from pathlib import Path

from . import __version__, render
from .analyze import AnalysisOptions, analyze
from .quality import SEVERITY_ORDER
from .report import to_html
from .sources import export_csv, open_source

FORMATS = {
    "profile": ("text", "json", "md"),
    "infer": ("text", "json", "md", "mermaid", "dot", "ddl"),
    "quality": ("text", "json", "md"),
    "report": ("html", "json", "md", "mermaid", "dot", "ddl"),
}


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("source", help="SQLite file, a CSV file, or a folder of CSV files")
    p.add_argument("--ignore-declared", action="store_true",
                   help="ignore PRIMARY KEY / FOREIGN KEY constraints declared in the source")
    p.add_argument("--max-rows", type=int, default=1_000_000,
                   help="rows profiled per table; larger tables get a deterministic systematic sample (default 1,000,000)")
    p.add_argument("--containment", type=float, default=0.9,
                   help="minimum share of a column's distinct values that must exist in a key for it to be a FK candidate (default 0.9)")
    p.add_argument("--min-confidence", type=float, default=None,
                   help="relationship confidence needed to assert a FK (default 0.55)")
    p.add_argument("-o", "--out", help="write output to this file instead of stdout")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="schemalens",
        description="Reverse-engineer the schema of an unknown SQLite database or folder of CSVs.",
    )
    ap.add_argument("--version", action="version", version=f"schemalens {__version__}")
    sub = ap.add_subparsers(dest="command", required=True)
    helps = {
        "profile": "per-column profile: inferred types, nulls, distinct counts, ranges, patterns",
        "infer": "candidate keys and foreign-key relationships with confidence and evidence",
        "quality": "data-quality findings (orphans, duplicate keys, mixed types, formats, whitespace...)",
        "report": "all-in-one report (HTML by default) with ER diagram",
    }
    for name, h in helps.items():
        p = sub.add_parser(name, help=h, description=h)
        _common(p)
        p.add_argument("--format", "-f", choices=FORMATS[name], default=FORMATS[name][0])
        if name == "quality":
            p.add_argument("--fail-on", choices=("high", "medium", "low"),
                           help="exit with status 1 if any finding is at least this severe (for CI pipelines)")
        if name in ("infer", "report"):
            p.add_argument("--er-columns", choices=("all", "keys"), default="all",
                           help="columns shown in Mermaid diagrams")
    p = sub.add_parser("export-csv", help="dump every table of a source to <outdir>/<table>.csv")
    p.add_argument("source")
    p.add_argument("outdir")
    return ap


def _emit(text: str, out: str | None) -> None:
    if out:
        Path(out).write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {out}", file=sys.stderr)
    else:
        sys.stdout.write(text)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with contextlib.suppress(ValueError, OSError):
                stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        source = open_source(args.source)
    except (FileNotFoundError, ValueError) as e:
        print(f"schemalens: error: {e}", file=sys.stderr)
        return 2
    if args.command == "export-csv":
        paths = export_csv(source, args.outdir)
        print(f"wrote {len(paths)} CSV file(s) to {args.outdir}", file=sys.stderr)
        return 0
    opts = AnalysisOptions(max_rows=args.max_rows, containment=args.containment,
                           ignore_declared=args.ignore_declared)
    if args.min_confidence is not None:
        opts.accept = args.min_confidence
        opts.suggest = min(opts.suggest, args.min_confidence)
    with source:
        a = analyze(source, opts)
    fmt = args.format
    cmd = args.command
    er_cols = getattr(args, "er_columns", "all")
    if fmt == "json":
        text = render.to_json(a, include_profile=cmd in ("profile", "report"))
    elif fmt == "mermaid":
        text = render.to_mermaid(a, er_cols)
    elif fmt == "dot":
        text = render.to_dot(a)
    elif fmt == "ddl":
        text = render.to_ddl(a)
    elif fmt == "html":
        text = to_html(a)
    elif fmt == "md":
        sections = {
            "profile": ("summary", "profile"),
            "infer": ("summary", "er", "keys", "rels"),
            "quality": ("summary", "findings"),
            "report": ("summary", "er", "keys", "rels", "findings", "profile"),
        }[cmd]
        text = render.to_markdown(a, sections)
    else:
        text = {"profile": render.text_profile, "infer": render.text_infer, "quality": render.text_findings}[cmd](a)
    out = args.out
    if cmd == "report" and fmt == "html" and not out:
        out = "report.html"
    _emit(text, out)
    if cmd == "quality" and args.fail_on:
        limit = SEVERITY_ORDER[args.fail_on]
        if any(SEVERITY_ORDER[f.severity] <= limit for f in a.findings):
            return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
