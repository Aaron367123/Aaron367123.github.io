"""Self-contained HTML report (inline CSS; Mermaid from a pinned CDN build)."""

from __future__ import annotations

import json
from html import escape

from . import __version__
from .analyze import Analysis
from .render import _fmt, to_mermaid

MERMAID_URL = "https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.min.js"

CSS = """
:root{--bg:#0b1322;--surface:#111b2e;--surface2:#16223a;--border:#22314d;--text:#a9b6cb;--head:#e6edf7;
--muted:#71809a;--accent:#5eead4;--accent-ink:#0b1322;--high:#f87171;--medium:#fbbf24;--low:#60a5fa;--info:#94a3b8;
--mono:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;--sans:Inter,system-ui,-apple-system,"Segoe UI",sans-serif}
:root[data-theme=light]{--bg:#f6f8fb;--surface:#ffffff;--surface2:#eef2f7;--border:#d8dee8;--text:#334155;--head:#0f172a;
--muted:#64748b;--accent:#0f766e;--accent-ink:#ffffff;--high:#b91c1c;--medium:#b45309;--low:#1d4ed8;--info:#475569}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 var(--sans)}
main{max-width:1180px;margin:0 auto;padding:32px 20px 80px}
h1,h2,h3{color:var(--head);line-height:1.25;margin:0 0 12px}h1{font-size:28px}h2{font-size:20px;margin-top:40px}
h3{font-size:16px}a{color:var(--accent)}code,.mono{font-family:var(--mono);font-size:.88em}
.eyebrow{font:600 12px var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--accent);margin-bottom:8px}
.sub{color:var(--muted);margin:0 0 24px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:20px 0}
.tile{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:14px 16px}
.tile b{display:block;font:600 24px var(--sans);color:var(--head)}.tile span{font-size:13px;color:var(--muted)}
.card{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:18px;overflow:auto}
.er{min-height:120px;text-align:center}.er svg{max-width:100%;height:auto}
table{width:100%;border-collapse:collapse;font-size:13.5px}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--border);vertical-align:top}
th{color:var(--head);font-weight:600;background:var(--surface2);position:sticky;top:0}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.bar{display:inline-block;width:70px;height:6px;border-radius:3px;background:var(--surface2);vertical-align:middle;margin-right:6px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--accent)}
.chip{display:inline-block;font:600 11px var(--mono);text-transform:uppercase;padding:2px 7px;border-radius:999px;border:1px solid currentColor}
.sev-high{color:var(--high)}.sev-medium{color:var(--medium)}.sev-low{color:var(--low)}.sev-info{color:var(--info)}
.tag{font:600 10.5px var(--mono);padding:1px 5px;border-radius:4px;background:var(--surface2);color:var(--accent);margin-left:4px}
details{margin:6px 0}summary{cursor:pointer;color:var(--head)}ul.ev{margin:6px 0 0 0;padding-left:18px;color:var(--muted);font-size:12.5px}
.muted{color:var(--muted)}footer{margin-top:48px;color:var(--muted);font-size:12.5px}
pre{background:var(--surface2);padding:12px;border-radius:8px;overflow:auto;font:12px/1.5 var(--mono)}
@media (max-width:640px){main{padding:20px 16px 60px}th,td{padding:6px}}
"""


def _sev(s: str) -> str:
    return f'<span class="chip sev-{escape(s)}">{escape(s)}</span>'


def _bar(x: float) -> str:
    return (f'<span style="white-space:nowrap"><span class="bar"><i style="width:{max(0.0, min(1.0, x)) * 100:.0f}%">'
            f"</i></span>{x:.2f}</span>")


def to_html(a: Analysis, title: str | None = None) -> str:
    s = a.summary()
    title = title or f"schemalens: {a.source_name}"
    mermaid_src = to_mermaid(a)
    parts: list[str] = []
    w = parts.append
    w("<!doctype html><html lang=en data-theme=dark><head><meta charset=utf-8>")
    w('<meta name=viewport content="width=device-width,initial-scale=1">')
    w(f"<title>{escape(title)}</title>")
    w('<link rel=preconnect href="https://fonts.googleapis.com"><link rel=preconnect href="https://fonts.gstatic.com" crossorigin>')
    w('<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel=stylesheet>')
    w(f"<style>{CSS}</style>")
    w("<script>(function(){var t=new URLSearchParams(location.search).get('theme');"
      "if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;})();</script>")
    w("</head><body><main>")
    w('<div class="eyebrow">schemalens report</div>')
    w(f"<h1>{escape(a.source_name)}</h1>")
    how = "using declared constraints where present" if a.declared_used else "inferred from the data alone (declared constraints ignored or absent)"
    w(f'<p class="sub">{escape(a.source_kind.upper())} source, {how}.</p>')
    w('<div class="tiles">')
    for label, val in (
        ("tables", s["tables"]), ("columns", s["columns"]), ("rows", f"{s['rows']:,}"),
        ("primary keys", s["primary_keys"]), ("relationships", s["relationships"]),
        ("findings", s["findings"]),
    ):
        w(f'<div class="tile"><b>{val}</b><span>{label}</span></div>')
    w("</div>")
    if s["sampled_tables"]:
        w(f'<p class="muted">Sampled tables (systematic sample of {a.options.max_rows:,} rows): '
          f'{escape(", ".join(s["sampled_tables"]))}</p>')

    # ER diagram
    w("<h2>Entity-relationship diagram</h2>")
    w(f'<div class="card er"><pre class="mermaid">{escape(mermaid_src)}</pre></div>')
    w(f"<details><summary>Mermaid source</summary><pre>{escape(mermaid_src)}</pre></details>")

    # Keys
    w("<h2>Primary keys</h2><div class=card><table><thead><tr><th>Table</th><th class=num>Rows</th>"
      "<th>Key</th><th>Score</th><th>Why</th></tr></thead><tbody>")
    for t, tp in a.tables.items():
        k = a.primary_keys.get(t)
        if k:
            flag = "" if k.exact else ' <span class="chip sev-high">violated</span>'
            score = "declared" if k.declared else _bar(k.score)
            others = [c for c in a.candidates.get(t, []) if c.columns != k.columns][:3]
            alt = ""
            if others:
                alt = '<div class="muted">other candidates: ' + ", ".join(
                    f"{escape('+'.join(o.columns))} ({o.score:.2f})" for o in others) + "</div>"
            w(f"<tr><td>{escape(t)}</td><td class=num>{tp.rows:,}</td><td class=mono>{escape(', '.join(k.columns))}{flag}</td>"
              f"<td>{score}</td><td><details><summary>evidence</summary><ul class=ev>"
              + "".join(f"<li>{escape(r)}</li>" for r in k.reasons) + f"</ul></details>{alt}</td></tr>")
        else:
            w(f"<tr><td>{escape(t)}</td><td class=num>{tp.rows:,}</td><td class=muted>none found</td><td></td>"
              f"<td class=muted>{'empty table' if tp.rows == 0 else 'no unique, non-null column set'}</td></tr>")
    w("</tbody></table></div>")

    # Relationships
    w("<h2>Relationships</h2><div class=card><table><thead><tr><th>Child</th><th>Parent</th>"
      "<th>Confidence</th><th class=num>Containment</th><th class=num>Orphans</th><th>Evidence</th></tr></thead><tbody>")
    for r in a.relationships:
        conf = "declared" if r.origin == "declared" else _bar(r.confidence)
        w(f"<tr><td class=mono>{escape(r.child_table)}.{escape(','.join(r.child_columns))}</td>"
          f"<td class=mono>{escape(r.parent_table)}.{escape(','.join(r.parent_columns))}</td>"
          f"<td>{conf}</td><td class=num>{r.containment:.1%}</td><td class=num>{r.orphan_rows:,}</td>"
          f"<td><details><summary>{len(r.evidence)} signals</summary><ul class=ev>"
          + "".join(f"<li>{escape(e)}</li>" for e in r.evidence) + "</ul></details></td></tr>")
    w("</tbody></table>")
    if a.suggestions:
        w('<h3 style="margin-top:18px">Suggestions below the acceptance threshold</h3><table><tbody>')
        for r in a.suggestions:
            w(f"<tr><td class=mono>{escape(r.label())}</td><td>{_bar(r.confidence)}</td>"
              f"<td><details><summary>why not asserted</summary><ul class=ev>"
              + "".join(f"<li>{escape(e)}</li>" for e in r.evidence) + "</ul></details></td></tr>")
        w("</tbody></table>")
    w("</div>")

    # Findings
    w("<h2>Data-quality findings</h2><div class=card>")
    if a.findings:
        w("<table><thead><tr><th>Severity</th><th>Check</th><th>Where</th><th class=num>Count</th><th>Detail</th></tr></thead><tbody>")
        for f in a.findings:
            samples = ""
            if f.samples:
                samples = '<div class="muted mono">e.g. ' + escape(", ".join(str(x) for x in f.samples[:4])) + "</div>"
            w(f"<tr><td>{_sev(f.severity)}</td><td class=mono>{escape(f.kind)}</td>"
              f"<td class=mono>{escape(f.table)}.{escape(','.join(f.columns))}</td><td class=num>{f.count:,}</td>"
              f"<td>{escape(f.message)}{samples}</td></tr>")
        w("</tbody></table>")
    else:
        w("<p>No findings.</p>")
    w("</div>")

    # Profiles
    w("<h2>Column profiles</h2>")
    for t, tp in a.tables.items():
        w(f"<details class=card style='margin-bottom:10px'><summary><b>{escape(t)}</b> "
          f"<span class=muted>{tp.rows:,} rows, {len(tp.columns)} columns</span></summary>")
        w("<table style='margin-top:10px'><thead><tr><th>Column</th><th>Type</th><th class=num>Null</th>"
          "<th class=num>Distinct</th><th class=num>Unique</th><th>Min</th><th>Max</th><th>Top values</th><th>Pattern</th></tr></thead><tbody>")
        pk = a.primary_keys.get(t)
        fkc = {c for r in a.relationships if r.child_table == t for c in r.child_columns}
        for c in tp.columns:
            tags = ""
            if pk and c.name in pk.columns:
                tags += '<span class=tag>PK</span>'
            if c.name in fkc:
                tags += '<span class=tag>FK</span>'
            typ = escape(c.inferred_type) + ("" if c.type_share >= 0.999 else f" <span class=muted>{c.type_share:.0%}</span>")
            top = ", ".join(f"{escape(_fmt(v, 18))} ({n})" for v, n in c.top_values[:3])
            pat = escape(c.patterns[0][0]) if c.patterns else ""
            w(f"<tr><td class=mono>{escape(c.name)}{tags}</td><td>{typ}</td><td class=num>{c.null_rate:.1%}</td>"
              f"<td class=num>{c.distinct:,}</td><td class=num>{c.uniqueness:.0%}</td>"
              f"<td class=mono>{escape(_fmt(c.min))}</td><td class=mono>{escape(_fmt(c.max))}</td>"
              f"<td>{top}</td><td class=mono>{pat}</td></tr>")
        w("</tbody></table></details>")

    w(f"<footer>Generated by schemalens {escape(__version__)} in {a.timings.get('total', 0):.2f}s. "
      "Inferred keys and relationships are evidence-weighted guesses; confirm with the data owner before migrating.</footer>")
    w("</main>")
    w(f'<script src="{MERMAID_URL}"></script>')
    w("<script>(function(){var dark=document.documentElement.dataset.theme!=='light';"
      "var v=dark?{primaryColor:'#16223a',primaryTextColor:'#e6edf7',primaryBorderColor:'#5eead4',lineColor:'#5eead4',"
      "attributeBackgroundColorOdd:'#111b2e',attributeBackgroundColorEven:'#0b1322',edgeLabelBackground:'#111b2e',tertiaryColor:'#111b2e',fontFamily:'Inter, sans-serif'}"
      ":{primaryColor:'#e6f4f1',primaryTextColor:'#0f172a',primaryBorderColor:'#0f766e',lineColor:'#0f766e',"
      "attributeBackgroundColorOdd:'#ffffff',attributeBackgroundColorEven:'#f6f8fb',edgeLabelBackground:'#ffffff',tertiaryColor:'#ffffff',fontFamily:'Inter, sans-serif'};"
      "if(window.mermaid){mermaid.initialize({startOnLoad:true,theme:'base',themeVariables:v,er:{useMaxWidth:true}});}"
      "})();</script>")
    w(f"<script type=application/json id=schemalens-data>{_safe_json(a)}</script>")
    w("</body></html>")
    return "".join(parts)


def _safe_json(a: Analysis) -> str:
    return json.dumps(a.to_dict(include_profile=False), default=str).replace("</", "<\\/")
