// schemalens browser demo: runs the real Python package under Pyodide.
// All paths are relative so the page works from any subfolder over plain HTTP.

const PYODIDE_VERSION = "0.26.4";
const PYODIDE_BASE = `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`;
const MERMAID_URL = "https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.esm.min.mjs";
const MAX_UPLOAD_BYTES = 60 * 1024 * 1024;

const PY_GLUE = `
import json
from schemalens.analyze import AnalysisOptions, analyze
from schemalens.render import to_mermaid
from schemalens.sources import CSVSource, SQLiteSource

def _out(a):
    d = a.to_dict(include_profile=True)
    d["mermaid_all"] = to_mermaid(a, "all")
    d["mermaid_keys"] = to_mermaid(a, "keys")
    return json.dumps(d, default=str)

def run_csv(files, name):
    src = CSVSource.from_texts(dict(files), name=name)
    return _out(analyze(src, AnalysisOptions()))

def run_sqlite(path, name, ignore_declared):
    src = SQLiteSource(path)
    src.name = name
    try:
        return _out(analyze(src, AnalysisOptions(ignore_declared=bool(ignore_declared))))
    finally:
        src.close()
`;

const $ = (sel) => document.querySelector(sel);
const statusBox = $("#status");
const statusText = $("#status-text");
let pyodide = null;
let booting = null;
let sqliteLoaded = false;
let current = null;
let erMode = "keys";
let mermaidMod = null;
let renderSeq = 0;

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function setStatus(text, kind = "busy") {
  statusBox.classList.remove("hidden", "done", "error");
  if (kind === "done") statusBox.classList.add("done");
  if (kind === "error") statusBox.classList.add("error");
  statusText.textContent = text;
}

function setBusy(on) {
  document.querySelectorAll("[data-sample]").forEach((b) => (b.disabled = on));
}

function loadScript(src) {
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = src;
    s.onload = resolve;
    s.onerror = () => reject(new Error(`could not load ${src}`));
    document.head.appendChild(s);
  });
}

async function boot() {
  if (pyodide) return pyodide;
  if (booting) return booting;
  booting = (async () => {
    const t0 = performance.now();
    setStatus(`Downloading Python (Pyodide ${PYODIDE_VERSION}, about 10 MB the first time)…`);
    await loadScript(PYODIDE_BASE + "pyodide.js");
    const py = await globalThis.loadPyodide({ indexURL: PYODIDE_BASE });
    setStatus("Loading the schemalens package…");
    const manifest = await (await fetch("py/manifest.json")).json();
    py.FS.mkdirTree("/home/pyodide/pkg/schemalens");
    await Promise.all(
      manifest.files.map(async (f) => {
        const res = await fetch(`py/schemalens/${f}`);
        if (!res.ok) throw new Error(`missing py/schemalens/${f}`);
        py.FS.writeFile(`/home/pyodide/pkg/schemalens/${f}`, await res.text());
      }),
    );
    py.runPython("import sys; sys.path.insert(0, '/home/pyodide/pkg')");
    py.runPython(PY_GLUE);
    const secs = ((performance.now() - t0) / 1000).toFixed(1);
    setStatus(`Python ready in ${secs}s. Pick a sample or drop your files.`, "done");
    pyodide = py;
    return py;
  })();
  try {
    return await booting;
  } catch (e) {
    booting = null;
    throw e;
  }
}

const nextFrame = () => new Promise((r) => setTimeout(r, 30));

async function analyzeCsv(files, name) {
  const py = await boot();
  setStatus(`Analysing ${Object.keys(files).length} table(s)…`);
  await nextFrame();
  const t0 = performance.now();
  const pyFiles = py.toPy(files);
  try {
    const out = py.globals.get("run_csv")(pyFiles, name);
    return { data: JSON.parse(out), ms: performance.now() - t0 };
  } finally {
    pyFiles.destroy();
  }
}

async function analyzeSqlite(bytes, name) {
  const py = await boot();
  if (!sqliteLoaded) {
    setStatus("Loading SQLite support…");
    await py.loadPackage("sqlite3");
    sqliteLoaded = true;
  }
  setStatus(`Analysing ${name}…`);
  await nextFrame();
  const path = "/tmp/upload.sqlite";
  py.FS.writeFile(path, new Uint8Array(bytes));
  const t0 = performance.now();
  try {
    const out = py.globals.get("run_sqlite")(path, name, $("#ignore-declared").checked);
    return { data: JSON.parse(out), ms: performance.now() - t0 };
  } finally {
    try { py.FS.unlink(path); } catch { /* already gone */ }
  }
}

async function runSample(name) {
  setBusy(true);
  try {
    await boot();
    setStatus(`Fetching the ${name} sample…`);
    const manifest = await (await fetch("samples/manifest.json")).json();
    const files = {};
    await Promise.all(
      (manifest[name] || []).map(async (f) => {
        files[f.replace(/\.(csv|tsv)$/i, "")] = await (await fetch(`samples/${name}/${f}`)).text();
      }),
    );
    const label = name === "clinic" ? "Messy clinic export (synthetic)" : "Chinook music store (CSV, types stripped)";
    const { data, ms } = await analyzeCsv(files, label);
    show(data, ms);
  } catch (e) {
    console.error(e);
    setStatus(`Something went wrong: ${e.message}`, "error");
  } finally {
    setBusy(false);
  }
}

async function runFiles(fileList) {
  const files = [...fileList];
  if (!files.length) return;
  const total = files.reduce((n, f) => n + f.size, 0);
  if (total > MAX_UPLOAD_BYTES) {
    setStatus(`That is ${(total / 1e6).toFixed(0)} MB; the browser demo is limited to ${MAX_UPLOAD_BYTES / 1e6} MB. Use the command-line tool for big data.`, "error");
    return;
  }
  setBusy(true);
  try {
    const db = files.find((f) => /\.(sqlite3?|db)$/i.test(f.name));
    let result;
    if (db) {
      result = await analyzeSqlite(await db.arrayBuffer(), db.name);
    } else {
      const csvs = files.filter((f) => /\.(csv|tsv)$/i.test(f.name));
      if (!csvs.length) throw new Error("drop .csv/.tsv files or a .sqlite/.db file");
      const texts = {};
      for (const f of csvs) texts[f.name.replace(/\.(csv|tsv)$/i, "")] = await f.text();
      result = await analyzeCsv(texts, csvs.length === 1 ? csvs[0].name : `${csvs.length} CSV files`);
    }
    show(result.data, result.ms);
  } catch (e) {
    console.error(e);
    setStatus(`Could not analyse those files: ${e.message}`, "error");
  } finally {
    setBusy(false);
  }
}

// ---------------------------------------------------------------- rendering

function bar(x) {
  const pct = Math.max(0, Math.min(1, x)) * 100;
  return `<span class="conf"><span class="bar"><i style="width:${pct.toFixed(0)}%"></i></span>${x.toFixed(2)}</span>`;
}

function show(d, ms) {
  current = d;
  const s = d.summary;
  $("#results").hidden = false;
  $("#result-title").textContent = d.source.name;
  $("#result-meta").textContent = `analysed in ${(ms / 1000).toFixed(2)}s in your browser`;
  const tiles = [
    ["tables", s.tables], ["columns", s.columns], ["rows", s.rows.toLocaleString()],
    ["primary keys", s.primary_keys], ["relationships", s.relationships], ["findings", s.findings],
  ];
  $("#tiles").innerHTML = tiles.map(([k, v]) => `<div class="tile"><b>${esc(v)}</b><span>${esc(k)}</span></div>`).join("");

  // relationships
  $("#rel-count").textContent = `(${d.relationships.length})`;
  $("#rels").innerHTML = d.relationships.length
    ? d.relationships.map(relHtml).join("")
    : `<p class="hint">No relationships asserted.</p>`;
  $("#suggestions").innerHTML = d.suggestions.length
    ? `<h3 style="margin-top:14px">Suggestions <span class="muted">(below the 0.55 threshold, not asserted)</span></h3>` +
      d.suggestions.map(relHtml).join("")
    : "";

  // findings
  $("#finding-count").textContent = `(${d.findings.length})`;
  $("#findings").innerHTML = d.findings.length
    ? d.findings.map((f) => `
      <div class="finding">
        <span class="chip sev-${esc(f.severity)}">${esc(f.severity)}</span>
        <span class="where">${esc(f.kind)} &middot; ${esc(f.table)}.${esc(f.columns.join(","))}</span>
        <span class="count">${Number(f.count).toLocaleString()}</span>
        <span class="msg">${esc(f.message)}</span>
        ${f.samples.length ? `<span class="eg">e.g. ${esc(f.samples.slice(0, 4).join(", "))}</span>` : ""}
      </div>`).join("")
    : `<p class="hint">No findings.</p>`;

  // keys
  const rows = d.tables.map((t) => {
    const k = t.primary_key;
    const alt = (t.candidate_keys || []).filter((c) => !k || c.columns.join() !== k.columns.join()).slice(0, 2)
      .map((c) => `${esc(c.columns.join("+"))} (${c.score.toFixed(2)})`).join(", ");
    return `<tr><td class="mono">${esc(t.name)}</td><td class="num">${t.rows.toLocaleString()}</td>
      <td class="mono">${k ? esc(k.columns.join(", ")) + (k.exact ? "" : '<span class="violated">VIOLATED</span>') : '<span class="muted">none</span>'}</td>
      <td>${k ? (k.declared ? "declared" : bar(k.score)) : ""}</td>
      <td class="muted">${alt}</td></tr>`;
  });
  $("#keys").innerHTML = `<thead><tr><th>Table</th><th class="num">Rows</th><th>Key</th><th>Score</th><th>Other candidates</th></tr></thead><tbody>${rows.join("")}</tbody>`;

  // profiles
  const fk = new Set(d.relationships.flatMap((r) => r.child_columns.map((c) => `${r.child_table}.${c}`)));
  $("#profiles").innerHTML = d.tables.map((t) => {
    const pk = new Set(t.primary_key ? t.primary_key.columns : []);
    const body = t.columns.map((c) => `<tr>
        <td class="mono">${esc(c.name)}${pk.has(c.name) ? '<span class="tag">PK</span>' : ""}${fk.has(`${t.name}.${c.name}`) ? '<span class="tag">FK</span>' : ""}</td>
        <td>${esc(c.inferred_type)}${c.type_share < 0.999 ? ` <span class="muted">${(c.type_share * 100).toFixed(0)}%</span>` : ""}</td>
        <td class="num">${(c.null_rate * 100).toFixed(1)}%</td>
        <td class="num">${c.distinct.toLocaleString()}</td>
        <td class="num">${(c.uniqueness * 100).toFixed(0)}%</td>
        <td class="mono">${esc(c.min ?? "")}</td><td class="mono">${esc(c.max ?? "")}</td>
        <td>${c.top_values.slice(0, 3).map(([v, n]) => `${esc(String(v).slice(0, 18))} <span class="muted">(${n})</span>`).join(", ")}</td>
        <td class="mono">${esc(c.patterns.length ? c.patterns[0][0] : "")}</td></tr>`).join("");
    return `<details class="tbl"><summary><b>${esc(t.name)}</b> <span class="muted">${t.rows.toLocaleString()} rows, ${t.columns.length} columns${t.sampled ? ", sampled" : ""}</span></summary>
      <div class="scroll"><table><thead><tr><th>Column</th><th>Type</th><th class="num">Null</th><th class="num">Distinct</th><th class="num">Unique</th><th>Min</th><th>Max</th><th>Top values</th><th>Pattern</th></tr></thead><tbody>${body}</tbody></table></div></details>`;
  }).join("");

  renderEr();
  setStatus(`Done: ${s.relationships} relationships, ${s.findings} findings. Everything ran locally in this tab.`, "done");
}

function relHtml(r) {
  const orphans = r.orphan_rows ? ` &middot; <span class="sev-high">${r.orphan_rows} orphan rows</span>` : "";
  return `<details class="rel"><summary>
      <span class="path">${esc(r.child_table)}.${esc(r.child_columns.join(","))}<span class="arrow">&rarr;</span>${esc(r.parent_table)}.${esc(r.parent_columns.join(","))}</span>
      ${r.origin === "declared" ? '<span class="conf">declared</span>' : bar(r.confidence)}
      <span class="sub">${(r.containment * 100).toFixed(1)}% of ${r.child_distinct} values found in parent &middot; ${esc(r.cardinality)}${orphans}</span>
    </summary><ul class="ev">${r.evidence.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></details>`;
}

function mermaidTheme() {
  const light = document.documentElement.dataset.theme === "light";
  return light
    ? { primaryColor: "#e6f4f1", primaryTextColor: "#0f172a", primaryBorderColor: "#0f766e", lineColor: "#0f766e",
        attributeBackgroundColorOdd: "#ffffff", attributeBackgroundColorEven: "#f6f8fb", edgeLabelBackground: "#ffffff",
        tertiaryColor: "#ffffff", fontFamily: "Inter, sans-serif" }
    : { primaryColor: "#16223a", primaryTextColor: "#e6edf7", primaryBorderColor: "#5eead4", lineColor: "#5eead4",
        attributeBackgroundColorOdd: "#111b2e", attributeBackgroundColorEven: "#0b1322", edgeLabelBackground: "#111b2e",
        tertiaryColor: "#111b2e", fontFamily: "Inter, sans-serif" };
}

async function renderEr() {
  if (!current) return;
  const box = $("#er");
  const seq = ++renderSeq;
  try {
    if (!mermaidMod) mermaidMod = (await import(MERMAID_URL)).default;
    mermaidMod.initialize({ startOnLoad: false, theme: "base", themeVariables: mermaidTheme(), securityLevel: "strict",
      er: { useMaxWidth: erMode === "keys" } });
    const src = erMode === "keys" ? current.mermaid_keys : current.mermaid_all;
    const { svg } = await mermaidMod.render(`er-${seq}`, src);
    if (seq !== renderSeq) return;
    box.innerHTML = svg;
    box.classList.toggle("full", erMode === "all");
    document.body.dataset.erReady = "1";
  } catch (e) {
    console.error(e);
    box.innerHTML = `<pre class="mono" style="text-align:left;white-space:pre-wrap">${esc(current.mermaid_keys)}</pre>`;
  }
}

// ---------------------------------------------------------------- wiring

document.querySelectorAll("[data-sample]").forEach((b) => b.addEventListener("click", () => runSample(b.dataset.sample)));
document.querySelectorAll("[data-er]").forEach((b) =>
  b.addEventListener("click", () => {
    erMode = b.dataset.er;
    document.querySelectorAll("[data-er]").forEach((x) => x.classList.toggle("on", x === b));
    renderEr();
  }),
);
$("#theme-toggle").addEventListener("click", () => {
  const root = document.documentElement;
  root.dataset.theme = root.dataset.theme === "light" ? "dark" : "light";
  renderEr();
});
const drop = $("#drop");
$("#file-input").addEventListener("change", (e) => runFiles(e.target.files));
["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", (e) => runFiles(e.dataTransfer.files));

const params = new URLSearchParams(location.search);
const auto = params.get("autorun");
if (auto) {
  runSample(auto === "chinook" ? "chinook" : "clinic");
} else {
  boot().catch((e) => setStatus(`Could not start Python: ${e.message}. Check your connection and reload.`, "error"));
}
