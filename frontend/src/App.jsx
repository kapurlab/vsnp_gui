import React, { useEffect, useMemo, useRef, useState } from "react";
// igv.js (1.4 MB) is fetched the first time the inline IGV panel opens, not
// with the page: see main.jsx. `igvLib` holds the module once it has arrived,
// which is the only time there can be a browser to remove.
let igvLib = null;
function loadIgv() {
  return igvLib ? Promise.resolve(igvLib) : import("igv").then((m) => { igvLib = m.default; return igvLib; });
}
import { APP_VERSION } from "./version";
import ThemeToggle from "./ThemeToggle";
import CitationFooter from "./Citations";
import CopyLogButton from "./CopyLogButton";
import Elapsed from "./Elapsed.jsx";
import { askOnPage, PageAskHost } from "./pageAsk.jsx";
import { ResizableTable, Grip, useColumnWidths } from "./ResizableTable";
import { PaneSplitters } from "./SplitPane";
import { selectStep2Run, comparisonSamples, unclaimedSamples, listTokens, resolveList,
         exclusionReasons, blockReason, blocklistSummary, groupFilterMatch,
         resolveBlocklist } from "./step2Selection.js";
import VirtualRows from "./VirtualRows.jsx";
import RefEntryList from "./RefEntryList.jsx";
import TargetNamePicker, { useTargetNames } from "./TargetNames.jsx";
import KrakenDbPicker, { useKrakenDatabases } from "./KrakenDatabases.jsx";
import KrakenRunStack from "./KrakenRunStack.jsx";
import KronaCharts from "./KronaCharts.jsx";
import FmdvScopePicker from "./FmdvScopePicker.jsx";
import FmdvVp1Panel from "./FmdvVp1Panel.jsx";
import FmdvVp1Results from "./FmdvVp1Results.jsx";
import FmdvRefFiles from "./FmdvRefFiles.jsx";
import OntRunImport from "./OntRunImport.jsx";
import SeqImport from "./SeqImport.jsx";
import { InputTabs, InputHelp, useInputTab } from "./InputsTabs.jsx";

const API_BASE = import.meta.env.VITE_API_URL || ".";

// Kraken target names live with Kraken ID Parse (shipped list + names users
// save in ~/.config/kraken_id_parse_gui/target_names.yaml); this GUI reads and
// writes the same list through its /api/kraken/taxa routes. TargetNames.jsx is
// shared with that tool, byte-identical.
const KRAKEN_TARGET_ENDPOINTS = {
  list: `${API_BASE}/api/kraken/taxa`,
  add: `${API_BASE}/api/kraken/taxa`,
  remove: `${API_BASE}/api/kraken/taxa/remove`,
  reportTaxa: (project) => `${API_BASE}/api/projects/${encodeURIComponent(project)}/kraken/report-taxa?min_percent=0.01`,
};

// The Kraken2 databases, likewise: the site's shared list, the ones this user
// added in either GUI, and the ones bdtools installed. KrakenDatabases.jsx is
// shared with that tool, byte-identical.
const KRAKEN_DB_ENDPOINTS = {
  list: `${API_BASE}/api/kraken/dbs`,
  add: `${API_BASE}/api/kraken/dbs/add`,
  remove: `${API_BASE}/api/kraken/dbs/remove`,
};

// The Run Kraken window for one sample before anything has been filled in. One
// sample has at most one run at a time (the server refuses a second), so the
// sample is the key. `stopping` is when Stop was confirmed, 0 otherwise.
const NO_KRAKEN_RUN = {
  project: "", sample: "", mode: "full", taxon: "", db: "", blastDb: "",
  running: false, jobId: null, status: "idle", log: [], startedAt: 0, stopping: 0,
};
const krakenRunKey = (project, sample) => `${project}::${sample}`;
function withoutKey(map, key) {
  const { [key]: _gone, ...rest } = map;
  return rest;
}

// Step 1 Results rows are rendered in chunks: mounting one <tr> per sample
// (with its Files buttons) for an 8000-sample project locks the browser for
// many seconds, while the filters/exclusions still act on the full set.
const QC_RENDER_CHUNK = 400;

// Kept in step with _FASTQ_SUFFIXES in backend/app/main.py — the suffixes the
// server-side file picker offers and link-local accepts.
const FASTQ_EXTS = [".fastq.gz", ".fq.gz"];

function parseAccessions(text) {
  return text
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function formatBytes(n) {
  if (n === null || n === undefined || Number.isNaN(n)) return "";
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let v = Number(n);
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return `${v >= 10 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

// Free / total for a filesystem, with a low-space warning. Rendered wherever a
// directory is chosen so a project root is never picked blind — a Step 1 batch
// of a few thousand samples runs to several TB of intermediates.
function DiskSpace({ disk, style }) {
  if (!disk || !disk.total) return null;
  const pctFree = disk.free / disk.total;
  const low = pctFree < 0.1;
  return (
    <span
      className="muted"
      style={{ fontSize: "12px", color: low ? "var(--danger, #c00)" : undefined, ...(style || {}) }}
      title={`${formatBytes(disk.free)} free of ${formatBytes(disk.total)} (${Math.round(pctFree * 100)}% free)`}
    >
      {formatBytes(disk.free)} free of {formatBytes(disk.total)}
      {low ? " — low space" : ""}
    </span>
  );
}

/**
 * A button that acknowledges the click immediately.
 *
 * Long server actions (staging a few thousand FASTQs, collecting 2000+ VCFs)
 * used to leave the plain <button> looking inert for tens of seconds, so users
 * could not tell a click had registered and clicked again. BusyButton disables
 * itself and swaps in `busyLabel` on the first click, and stays that way until
 * the async onClick settles — including on error, which it surfaces rather than
 * swallowing.
 */
function BusyButton({ onClick, busyLabel, children, disabled, onError, ...rest }) {
  const [busy, setBusy] = useState(false);
  const mounted = useRef(true);
  useEffect(() => () => { mounted.current = false; }, []);
  return (
    <button
      {...rest}
      disabled={disabled || busy}
      aria-busy={busy ? "true" : undefined}
      onClick={async (e) => {
        if (busy) return;
        setBusy(true);
        try {
          await onClick(e);
        } catch (err) {
          if (onError) onError(err);
          else askOnPage({ notice: true, message: err?.message || String(err) });
        } finally {
          if (mounted.current) setBusy(false);
        }
      }}
    >
      {busy ? (<>{busyLabel || "Working…"} <Elapsed /></>) : children}
    </button>
  );
}

/**
 * Starts that have been clicked and not yet answered by the server, by project.
 *
 * Starting a Step 1 batch or a Grab is a request that reads every sample folder
 * before it answers: 4 to 6 seconds on shared storage. The job's own status can
 * only say "running" after that, so for those seconds the button looked
 * untouched and people clicked it again and again. `at(project)` is the time of
 * the click (0 when nothing is waiting), which the button shows from the click.
 *
 * Kept by project: switching to another project while one is starting must
 * neither show that start in the other project nor swallow a click there.
 * `begin` answers false when that project's start is already on its way, read
 * from a ref so a second click in the same tick is caught too.
 */
function useStartClicks() {
  const ref = useRef({});
  const [clicks, setClicks] = useState({});
  return {
    at: (project) => clicks[project] || 0,
    begin: (project) => {
      if (ref.current[project]) return false;
      ref.current = { ...ref.current, [project]: Date.now() };
      setClicks(ref.current);
      return true;
    },
    end: (project) => {
      const next = { ...ref.current };
      delete next[project];
      ref.current = next;
      setClicks(next);
    },
  };
}

// Middle-elide long filesystem paths for optgroup labels / location rows.
function shortenPath(p) {
  if (!p) return p;
  return p.length > 52 ? `${p.slice(0, 20)}…${p.slice(-30)}` : p;
}

// vsnp3 is handed the reference FOLDER (-t <folder>), so a Step 1 stats
// Reference cell can read "/refs/vsnp3/reference_options/Mycobacterium_AF2122
// Forced". The folder's last component is the reference name; a FASTA path or
// a plain name is left as it is (the backend's _stats_reference_name).
function referenceFolderName(value) {
  const v = String(value || "").trim();
  if (!/[\\/]/.test(v) || /\.(fasta|fa|fna|fas)$/i.test(v)) return v;
  const parts = v.replace(/[\\/]+$/, "").split(/[\\/]/);
  return parts[parts.length - 1] || v;
}

// The Reference cell as shown in the Step 1 Results table: the name plus
// vsnp3's " Forced" / " by Best Reference", not the whole folder path.
function referenceCellLabel(value) {
  const v = String(value || "");
  const m = v.match(/^(.*?)( Forced| by Best Reference)?$/);
  return referenceFolderName(m[1]) + (m[2] || "");
}

// One <option> per unique reference name. The backend has already collapsed
// same-name duplicates to the single copy vsnp3 actually resolves (first
// registered location wins), so this list never shows one name twice. When
// more than one location contributes, group by location so it's obvious
// where each entry comes from.
/* The FMDV library's lineage references (r.fmdv, 79 of them) are kept apart
   from the references a site chose: always in a group of their own, after the
   rest, so a dropdown opens on the same names it always did. `projectLineages`
   (the Reference Editor in an FMDV project) names the lineages this project's
   samples were placed on; they lead the list, because those are the ones a
   user has come to edit, and nobody should have to find one name in 79. */
function ReferenceOptions({ references, projectLineages }) {
  const all = references || [];
  const refs = all.filter((r) => !r.fmdv);
  const lineages = all.filter((r) => r.fmdv);
  const mine = (projectLineages || [])
    .map((l) => ({ ...l, ref: lineages.find((r) => r.name === l.name) }))
    .filter((l) => l.ref);
  const mineNames = new Set(mine.map((l) => l.name));
  const others = lineages.filter((r) => !mineNames.has(r.name));
  const roots = [];
  const byRoot = new Map();
  refs.forEach((r) => {
    const root = r.root || "";
    if (!byRoot.has(root)) {
      byRoot.set(root, []);
      roots.push(root);
    }
    byRoot.get(root).push(r);
  });
  const opt = (r) => <option key={r.path || r.name} value={r.name}>{r.name}</option>;
  return (
    <>
      {mine.length ? (
        <optgroup label="FMDV lineages this project's samples are on">
          {mine.map((l) => (
            <option key={`mine-${l.name}`} value={l.name}>
              {l.name} ({l.samples} sample{l.samples === 1 ? "" : "s"})
            </option>
          ))}
        </optgroup>
      ) : null}
      {roots.length <= 1 && !lineages.length
        ? refs.map(opt)
        : roots.map((root) => (
          <optgroup key={root || "(unknown)"} label={shortenPath(root) || "(unknown location)"}>
            {byRoot.get(root).map(opt)}
          </optgroup>
        ))}
      {others.length ? (
        <optgroup label={mine.length ? "Other FMDV lineage references" : "FMDV lineage references"}>
          {others.map(opt)}
        </optgroup>
      ) : null}
    </>
  );
}

/* Module scope, NOT redefined inside App on every render. A component declared
   in the render body is a NEW type each time, so React unmounts and remounts
   the whole header row on every keystroke in the Step 1 filter box — which
   threw away keyboard focus on a resize grip after a single nudge. Taking the
   sort state as props keeps the type stable and the DOM in place. */
function QcSortTh({ sortKey, children, sort, onSort, title }) {
  return (
    <th className={`qc-sortable ${sort.key === sortKey ? "qc-sorted" : ""}`}>
      <button type="button" className="qc-sort-btn" onClick={() => onSort(sortKey)}
              title={title ? `${title} Click to sort.` : "Sort by this column"}>
        {/* Wrapped so a narrowed column truncates the label with an ellipsis:
            a bare text node inside a flex row cannot be given one. */}
        <span className="rt-th-label">{children}</span>
        <span className="qc-sort-arrow" aria-hidden="true">
          {sort.key === sortKey ? (sort.dir === "asc" ? "▲" : "▼") : "↕"}
        </span>
      </button>
      <Grip label={typeof children === "string" ? children : sortKey} />
    </th>
  );
}


// What the results pane shows when the selected comparison has nothing to draw.
//
// It used to say "No Step 2 outputs found yet." for every such case, which on
// the one that matters was not merely unhelpful but false: the comparison this
// pane had landed on held 8,017 staged VCFs and had never been started, so its
// outputs were not pending — nothing had ever been asked to produce them. Two
// hundred and ninety-four finished comparisons sat in the same folder, and the
// pane gave no hint that they existed or that this one could be run.
//
// Everything here comes from `reason`, which the backend derives from the folder
// itself, so it is as accurate for a run made at the command line as for one the
// GUI launched.
function Step2EmptyPane({ reason, failed, runId, runTitle, jumpTitle, busy, onResume, onJumpTo }) {
  const when = runTitle || (runId && runId !== "legacy" ? runId.replace(/_/g, " ") : "");
  const jump = reason && reason.newest_with_results;
  const jumpButton = jump ? (
    <button className="small" onClick={() => onJumpTo(jump)}
            title={`Open ${jumpTitle || jump}, the most recent comparison that has results.`}>
      Show the newest comparison with results
    </button>
  ) : null;

  // No reason block: an older backend, or the flat legacy layout. Keep the
  // original wording rather than inventing a diagnosis we do not have.
  if (!reason) {
    return <div className="note">No Step 2 outputs found yet.</div>;
  }

  if (reason.state === "running" || reason.live) {
    return (
      <div className="note">
        <strong>This comparison is running now.</strong>{" "}
        {reason.staged_vcfs > 0
          ? `${reason.staged_vcfs.toLocaleString()} VCFs are staged and waiting to be read. `
          : ""}
        Groups appear here as vsnp3 finishes them — use Refresh, or watch the
        pipeline log. {jumpButton}
      </div>
    );
  }

  if (reason.state === "staged" || reason.state === "interrupted") {
    const n = (reason.staged_vcfs || 0).toLocaleString();
    return (
      <div className="note warning">
        <div>
          <strong>
            {failed
              ? "This comparison has no results."
              : reason.state === "staged"
              ? "This comparison was prepared but never ran."
              : "This comparison was interrupted before it produced results."}
          </strong>{" "}
          {when ? `Started ${when}. ` : ""}
          {failed
            ? `Its ${n} VCFs are still in the folder, so it can be run again from here once the cause is fixed.`
            : `It holds ${n} VCFs staged and ready, and no results. Step 2 copies the `
              + "VCFs it will compare into the comparison folder first and then runs "
              + "vsnp3 over those copies; here the copying finished and the run did not "
              + "happen, so there is nothing to show and nothing has been lost."}
        </div>
        <div style={{ display: "flex", gap: "8px", marginTop: "8px", flexWrap: "wrap" }}>
          {reason.can_resume ? (
            <button
              className="small"
              disabled={busy}
              title={`Run vsnp3 over the ${n} VCFs already staged in this folder. Nothing is re-copied.`}
              onClick={() => onResume(runId)}
            >
              {busy ? (<>Starting… <Elapsed /></>) : "Run this comparison"}
            </button>
          ) : null}
          {jumpButton}
        </div>
      </div>
    );
  }

  if (reason.state === "unreadable") {
    return (
      <div className="note warning">
        <strong>This comparison folder could not be read.</strong> Its permissions
        may not allow it, or the storage may be unavailable. {jumpButton}
      </div>
    );
  }

  // "empty": the folder exists and holds neither staged VCFs nor results.
  return (
    <div className="note">
      <strong>This comparison is empty.</strong>{" "}
      {when ? `Created ${when}, ` : ""}it holds no staged VCFs and no results, so
      there is nothing to run and nothing to show. {jumpButton}
    </div>
  );
}

// The Step 2 sample list's requests, as the list names them while it waits.
const STEP2_LOAD_LABELS = {
  samples: "the samples in vcf_database",
  remove: "the remove list",
  step1: "the Step 1 exclusions",
  ticked: "this list's ticks",
  panelAcc: "the reference databases' samples",
  panels: "the reference databases",
  names: "the metadata names",
};

// ["a"] -> "a", ["a", "b"] -> "a and b", ["a", "b", "c"] -> "a, b and c".
function joinWords(words) {
  if (words.length < 2) return words.join("");
  return `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

// Why the remove list holds a sample back, short enough to sit after its name.
// "blocked (reference)" was the whole of it before, and could not be checked
// against anything — see blockReason in step2Selection.js. The row comes
// first because a narrow pane truncates the end.
function removeListLabel(reason) {
  if (!reason) return "on the reference's remove_from_analysis list";
  return reason.own
    ? `row ${reason.row} of remove_from_analysis`
    : `other copy: row ${reason.row} of remove_from_analysis`;
}

// --- A sample, in full ---------------------------------------------------------
//
// A row in the Step 2 lists is one line so a 20,000-sample list can be scanned,
// and a line cuts off whatever does not fit — the end of a long group list, a
// long metadata name. The tooltip that used to carry the rest could be read
// but not selected or copied, and hid the rows beneath it. A click on the row
// opens it instead: everything, as text, each value copyable, each group a
// chip that lists only that group's samples.

const CopyIcon = () => (
  <svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6"
    strokeLinecap="round" strokeLinejoin="round">
    <rect x="5.5" y="5.5" width="8" height="8" rx="1.5" />
    <path d="M10.5 5.5V4A1.5 1.5 0 0 0 9 2.5H4A1.5 1.5 0 0 0 2.5 4v5A1.5 1.5 0 0 0 4 10.5h1.5" />
  </svg>
);

// Four corners out / in: the sample list over most of the window, and back.
const ExpandIcon = () => (
  <svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6"
    strokeLinecap="round" strokeLinejoin="round">
    <path d="M2.5 6V2.5H6M10 2.5h3.5V6M13.5 10v3.5H10M6 13.5H2.5V10" />
  </svg>
);

const CollapseIcon = () => (
  <svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6"
    strokeLinecap="round" strokeLinejoin="round">
    <path d="M6 2.5V6H2.5M13.5 6H10V2.5M10 13.5V10h3.5M2.5 10H6v3.5" />
  </svg>
);

// The Reference Editor's lists (RefEntryList): fixed, so a list's filter is
// not redone on every render of the page.
const DF_ENTRY_COLUMNS = [
  { field: "text", label: "Position or range", mono: true, editable: true,
    placeholder: "sequence:position or sequence:start-end" },
];
const RM_ENTRY_COLUMNS = [
  { field: "name", label: "File name (what vsnp3 matches)", mono: true, editable: true,
    placeholder: "VCF file name, no extension" },
  { field: "label", label: "Name in trees and tables (metadata)" },
];
const META_ENTRY_COLUMNS = [
  { field: "original", label: "Original name (VCF stem)", mono: true, editable: true,
    placeholder: "VCF file name, no extension" },
  { field: "display_name", label: "Display label", editable: true, placeholder: "Display label" },
];

// Expand on a pane's header: that pane over most of the window, and back.
// The Step 2 sample list did this first (s2-expand); the Projects, Inputs,
// Step 1, Step 1 Results and Step 2 Results panes do it the same way.
function PaneExpandButton({ expanded, onToggle, what }) {
  return (
    <button
      type="button"
      className="ghost action pane-expand"
      aria-pressed={expanded}
      onClick={onToggle}
      title={expanded
        ? "Put this pane back in its place on the page (Esc)"
        : `Show ${what} over most of the window; Esc puts it back`}
    >
      {expanded ? <CollapseIcon /> : <ExpandIcon />}
      {expanded ? "Collapse" : "Expand"}
    </button>
  );
}

// Why a Step 2 run is queued: the run holding the slot, named, with how long
// it has run and a Stop for it. "Will start when a run slot is free" alone
// left a run waiting 2 h 45 m behind a run in another project that nothing on
// this page showed.
function Step2QueueNote({ slots, jobId, onStop, stopping }) {
  const holders = slots.holders || [];
  const queued = slots.queued || [];
  const me = queued.find((q) => q.job_id === jobId);
  const ahead = queued.filter((q) => q.job_id !== jobId
    && (!me || (q.queued_at || "") < (me.queued_at || "")));
  const cap = slots.max_concurrent || 1;
  return (
    <div className="note s2-queue">
      {holders.length ? (
        <>
          <div>
            <strong>Waiting for a run slot.</strong> Step 2 runs {cap === 1 ? "one at a time" : `${cap} at a time`} on
            this server{cap === 1 ? "" : ` (VSNP3_STEP2_MAX_CONCURRENT=${cap})`}; the slot is held by:
          </div>
          <ul className="s2-queue-holders">
            {holders.map((h) => (
              <li key={h.job_id}>
                Step 2 in project <strong>{h.project || "another project"}</strong>
                {h.run_id ? <> — comparison <code>{h.run_id}</code></> : null}
                {h.status === "running"
                  ? <>, running <Elapsed since={h.started_at} /></>
                  : <>, {h.status} — finishing up</>}
                {h.alive === false ? (
                  <span className="s2-queue-dead"> — its process is gone; the slot frees as soon as its record is written</span>
                ) : null}
                {h.status === "running" && onStop ? (
                  <button
                    type="button"
                    className="ghost-btn danger"
                    disabled={stopping === h.job_id}
                    onClick={() => onStop(h)}
                    title="Terminate that run and every process it spawned; this one then starts"
                  >
                    {stopping === h.job_id ? <>Stopping… <Elapsed /></> : "Stop that run"}
                  </button>
                ) : null}
              </li>
            ))}
          </ul>
          {ahead.length ? (
            <div className="muted">{ahead.length} other queued run{ahead.length === 1 ? "" : "s"} ahead of this one.</div>
          ) : null}
        </>
      ) : (
        <div>
          <strong>Waiting for a run slot, but no run holds one.</strong> This run should start within
          seconds. If it stays queued, the server's queue is stuck: Cancel this run, restart vsnp_gui
          from the dashboard, then pick this comparison in the Step 2 Results list (it is marked
          “staged, never ran”) and run it from there — its VCFs are already in place.
        </div>
      )}
    </div>
  );
}

const CheckIcon = () => (
  <svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2"
    strokeLinecap="round" strokeLinejoin="round">
    <path d="M3 8.5l3.2 3L13 4.5" />
  </svg>
);

// Copy through the Clipboard API, else through a selected text box (which a
// page may still do in answer to a click where the API is refused), else hand
// the text over in a dialog to copy by hand.
async function copyToClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch { /* fall through */ }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.cssText = "position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  document.body.removeChild(area);
  if (!ok) askOnPage({ title: "Copy", message: "The browser would not copy it — select and copy it here:", copyText: text });
  return ok;
}

// Copy, and say so for a moment, so a click is not taken on trust.
function useCopied() {
  const [done, setDone] = useState(false);
  useEffect(() => {
    if (!done) return undefined;
    const t = setTimeout(() => setDone(false), 1400);
    return () => clearTimeout(t);
  }, [done]);
  const copy = async (text) => {
    if (await copyToClipboard(text)) setDone(true);
  };
  return [done, copy];
}

// True when a selection was just dragged inside `el`: the click that ends the
// drag must not also act, or selecting a group's name would filter by it.
function selectionWithin(el) {
  const sel = window.getSelection ? window.getSelection() : null;
  return !!(sel && !sel.isCollapsed && sel.rangeCount && el && el.contains(sel.anchorNode));
}

function CopyValue({ text, what, caption = "Copy" }) {
  const [done, copy] = useCopied();
  return (
    <button type="button" className={`sd-copy${done ? " is-done" : ""}`}
      onClick={() => copy(text)} title={`Copy ${what}`}>
      {done ? <CheckIcon /> : <CopyIcon />}
      {done ? "Copied" : caption}
    </button>
  );
}

// The names of the three lists, shared by the "Stored in" block and the tag on
// each location row, so a row's tag always names a list the block shows.
const REF_LIST_LABELS = {
  site: "site list",
  personal: "personal list",
  install: "vSNP's own list",
};

// One stored-in path: selectable, wraps instead of widening the pane, the full
// path on hover, and a Copy button.
function StoredPath({ path, what, suffix }) {
  return (
    <div style={{display:"flex", gap:"0.3em", alignItems:"flex-start", minWidth:0}}>
      <span className="sd-mono" title={path}
        style={{flex:1, minWidth:0, overflowWrap:"anywhere", wordBreak:"break-all", userSelect:"text",
          fontFamily:"ui-monospace, SFMono-Regular, Menlo, monospace", fontSize:"0.95em"}}>
        {path}{suffix || ""}
      </span>
      <CopyValue text={path} what={what} />
    </div>
  );
}

// Where the Reference Locations come from (the backend's `stored_in`): the
// site list and its state for this account, this user's config.json and its
// key, and vSNP's own list while it is still shown (until the site list is set
// up). Always visible, so nobody has to guess where a location was saved.
function StoredInBlock({ storedIn }) {
  if (!storedIn) return null;
  const site = storedIn.site || {};
  const personal = storedIn.personal || {};
  const install = storedIn.install;
  const label = (key) => REF_LIST_LABELS[key].charAt(0).toUpperCase() + REF_LIST_LABELS[key].slice(1);
  return (
    <div style={{border:"1px solid var(--border)", borderRadius:"4px", padding:"0.35em 0.5em",
      marginBottom:"0.5em", background:"var(--panel-2)"}}>
      <div style={{fontWeight:600, marginBottom:"0.2em"}}>Stored in</div>
      <div style={{marginBottom:"0.25em"}}>
        <div>{label("site")} <span className="muted">— {site.file ? site.state : "none at this site"}</span></div>
        {site.file ? <StoredPath path={site.file} what="the site list's path" /> : null}
      </div>
      <div style={{marginBottom: install ? "0.25em" : 0}}>
        <div>{label("personal")} <span className="muted">— yours only</span></div>
        {personal.file ? (
          <StoredPath path={personal.file} what="your config file's path"
            suffix={personal.key ? `, key "${personal.key}"` : ""} />
        ) : null}
      </div>
      {install ? (
        <div>
          <div>{label("install")} <span className="muted">— read-only, shown until the site list is set up{install.exists ? "" : " (not found)"}</span></div>
          <StoredPath path={install.file} what="vSNP's own list's path" />
        </div>
      ) : null}
    </div>
  );
}

// Commands an admin pastes as they are: one block, one Copy button.
function FixCommands({ lines, what }) {
  const text = (lines || []).join("\n");
  return (
    <div style={{display:"flex", gap:"0.3em", alignItems:"flex-start", margin:"0.3em 0"}}>
      <pre style={{flex:1, minWidth:0, margin:0, padding:"0.4em 0.5em", overflowX:"auto",
        whiteSpace:"pre", fontSize:"0.9em", background:"var(--panel-2)",
        border:"1px solid var(--border)", borderRadius:"4px"}}>{text}</pre>
      <CopyValue text={text} what={what} />
    </div>
  );
}

// What is wrong with a reference list's or folder's permissions and what an
// admin runs to fix it (refs.site_list_fix / refs.location_fix), visible in
// the panel rather than in a tooltip. Paths, account, owner, group and mode
// are filled in by the backend; on NFSv4 the nfs4_setfacl form comes too.
function RefFixBox({ fix, personal }) {
  if (!fix) return null;
  const nfs4 = (fix.nfs4_commands || []).length > 0;
  return (
    <div className="note warning" style={{margin:"0.3em 0 0.5em", minWidth:0, overflowWrap:"anywhere"}}>
      <strong>{fix.problem}</strong>
      <div style={{marginTop:"0.3em"}}>
        {fix.owner && fix.owner !== "root" && fix.owner !== "unknown"
          ? <>Ask {fix.owner} (the owner) or an admin to run:</>
          : <>Ask an admin to run:</>}
      </div>
      <FixCommands lines={fix.commands} what="the commands" />
      {nfs4 ? (
        <>
          <div>This is an NFSv4 file system, where chmod can rewrite the ACL. To grant access with an ACL instead:</div>
          <FixCommands lines={fix.nfs4_commands} what="the NFSv4 ACL commands" />
        </>
      ) : null}
      {(fix.notes || []).map((n) => <div key={n} className="muted">{n}</div>)}
      {(fix.recheck || []).length ? (
        <div style={{marginTop:"0.2em"}}>
          To check afterwards: <code style={{overflowWrap:"anywhere", wordBreak:"break-all"}}>{fix.recheck.join("; ")}</code>, then reopen Reference Locations.
        </div>
      ) : null}
      {personal ? <div style={{marginTop:"0.2em"}}>Until then, locations you add go to your personal list.</div> : null}
    </div>
  );
}

// `active` when the list is already filtered to this group: then the chip is
// shown selected, and a click clears the filter again.
function GroupChip({ name, active, onFilter }) {
  const [done, copy] = useCopied();
  return (
    <span className={`group-chip${active ? " is-active" : ""}`}>
      <button type="button" className="group-chip-name" aria-pressed={active}
        title={active ? `Showing only the samples in ${name} — click to show every sample again` : `List only the samples in ${name}`}
        onClick={(e) => { if (!selectionWithin(e.currentTarget)) onFilter(name); }}>
        {name}
      </button>
      <button type="button" className={`group-chip-copy${done ? " is-done" : ""}`}
        onClick={() => copy(name)} title={`Copy ${name}`} aria-label={`Copy ${name}`}>
        {done ? <CheckIcon /> : <CopyIcon />}
      </button>
    </span>
  );
}

// `groups` is null when groups are not shown, [] when the sample has none.
function SampleDetail({ sample, file, meta, groups, groupsNote, run, origin, source, activeGroup, onGroup }) {
  return (
    <div className="sample-detail">
      <dl>
        <dt>Sample</dt>
        <dd><span className="sd-mono">{sample}</span><CopyValue text={sample} what="the sample name" /></dd>
        {meta ? (
          <>
            <dt>Metadata</dt>
            <dd><span className="sd-mono">{meta}</span><CopyValue text={meta} what="the metadata name" /></dd>
          </>
        ) : null}
        {groups ? (
          <>
            <dt>{groups.length ? `Groups (${groups.length})` : "Groups"}</dt>
            <dd>
              {groups.length
                ? groups.map((g) => (
                  <GroupChip key={g} name={g} onFilter={onGroup}
                    active={!!activeGroup && g.toLowerCase() === activeGroup.toLowerCase()} />
                ))
                : <span className="sd-muted">{groupsNote}</span>}
              {groups.length > 1
                ? <CopyValue text={groups.join("\n")} what="every group, one per line" caption="Copy all" />
                : null}
              {groups.length ? <span className="sd-hint">Click a group to list only its samples; click it again to list them all.</span> : null}
            </dd>
          </>
        ) : null}
        <dt>In this run</dt>
        <dd>{run}</dd>
        <dt>Origin</dt>
        <dd>{origin}</dd>
        <dt>File</dt>
        <dd><span className="sd-mono">{file}</span><CopyValue text={file} what="the file name" /></dd>
        {source ? (
          <>
            <dt>Recorded source</dt>
            <dd><span className="sd-mono">{source}</span><CopyValue text={source} what="the path" /></dd>
          </>
        ) : null}
      </dl>
    </div>
  );
}

// Why a sample is in or out of this run, in words, for SampleDetail.
function runStatus({ leftOut, mode, blockWhy, refName, refDir, qcExcluded, keptByPanel, buildExcluded }) {
  if (leftOut) {
    return mode === "list"
      ? "Left out: not on the pasted list."
      : "Left out: the source it came from is unticked above.";
  }
  if (blockWhy) {
    return (
      <span>
        Excluded by the remove_from_analysis list: row {blockWhy.row} of{" "}
        <span className="sd-mono">{blockWhy.source.path}</span>
        {blockWhy.own
          ? ". Every Step 2 run against this reference leaves it out; delete the row to include it."
          : `, in a second folder named ${refName || "for this reference"} that vsnp3 itself never reads`
            + `${refDir ? ` (it reads ${refDir})` : ""}. This app still leaves it out; delete the row or that workbook to include it.`}
        {blockWhy.also.map((a) => (
          <span key={`${a.source.path}:${a.row}`}> Also row {a.row} of <span className="sd-mono">{a.source.path}</span>.</span>
        ))}
      </span>
    );
  }
  if (qcExcluded) return "Excluded in Step 1 Results; change it there to include it.";
  if (buildExcluded) return "Excluded: ticked in this list.";
  if (keptByPanel) return "Included: an enabled reference database keeps it despite its Step 1 exclusion.";
  return "Included.";
}

// The VCFs no source can claim, listed where the warning about them is. They
// used to be findable only by scrolling the full sample list for an "imported"
// badge, which on a 23,671-sample set also marked thousands that a tick box
// does claim. The box is the build list's own Exclude box (tier C), so a tick
// here and a tick there are the same tick.
function Step2UnclaimedList({ samples, tiers, where, sources, refName, refDir, meta, dbFolderName,
                              groupsByFile, groupsNote, activeGroup, onToggle, onSetMany, onCopy, onGroup,
                              ready = true }) {
  const names = [...new Set(samples.map((s) => s.sample))];
  // Rows opened to show everything (SampleDetail), as in the sample list.
  const [openRows, setOpenRows] = useState(() => new Set());
  const toggleRow = (key) => setOpenRows((prev) => {
    const next = new Set(prev);
    if (next.has(key)) next.delete(key); else next.add(key);
    return next;
  });
  const stateOf = (name) => {
    if (tiers.blocklist[name]) return "blocklist";
    if (tiers.step1Excluded[name] && !tiers.panelAccessions[name]) return "step1";
    if (tiers.buildExcluded[name]) return "build";
    return "compared";
  };
  const compared = names.filter((n) => stateOf(n) === "compared");
  const ticked = names.filter((n) => stateOf(n) === "build");
  const heldBack = names.length - compared.length;
  return (
    <details style={{marginTop:"6px"}}>
      <summary style={{cursor:"pointer", fontWeight:600}}>
        {names.length === 1 ? "Show it" : `Show the ${names.length}`}
        {heldBack > 0 && compared.length > 0 ? ` (${heldBack} already excluded)` : ""}
      </summary>
      <div style={{display:"flex", flexWrap:"wrap", gap:"6px", margin:"6px 0"}}>
        {compared.length > 0 ? (
          <button type="button" className="ghost action" disabled={!ready} onClick={() => onSetMany(compared, true)}
            title="Tick Exclude for every one of these that this run would compare">
            {compared.length === 1 ? "Exclude it" : `Exclude all ${compared.length}`}
          </button>
        ) : null}
        {ticked.length > 0 ? (
          <button type="button" className="ghost action" disabled={!ready} onClick={() => onSetMany(ticked, false)}
            title="Untick Exclude for every one of these you excluded">
            {ticked.length === 1 ? "Put it back" : `Put back all ${ticked.length}`}
          </button>
        ) : null}
        <button type="button" className="ghost action" onClick={() => onCopy(names.join("\n"))}
          title="Copy these sample names, one per line">
          Copy names
        </button>
      </div>
      <div style={{fontFamily:"sans-serif", color:"var(--muted)", marginBottom:"2px"}}>
        Tick a sample to leave it out of this run.
      </div>
      {/* A window at a time (VirtualRows): on a project of imported VCFs every
          one of them can be here, and a closed <details> still holds its rows. */}
      <VirtualRows
        className="s2-unclaimed-rows"
        style={{maxHeight:"220px", overflowY:"auto", border:"1px solid var(--border)", borderRadius:"4px",
                background:"var(--panel)", fontFamily:"monospace", fontSize:"0.95em", color:"var(--text)"}}
        items={samples}
        itemKey={(s) => s.filename}
        isOpen={(s) => openRows.has(s.filename)}
        renderItem={(s) => {
          const state = stateOf(s.sample);
          const reason = state === "blocklist" ? blockReason(s.sample, where, sources) : null;
          const out = state !== "compared";
          const label = meta[s.sample];
          // The manifest remembers where a linked import points; a copied
          // one reads as the database itself, which says nothing.
          const src = String(s.source_path || "");
          const inDb = src.endsWith(`/${dbFolderName}/${s.filename}`);
          const open = openRows.has(s.filename);
          const rowGroups = groupsByFile ? groupsByFile[s.filename] : null;
          return (
            <>
            <div className={`sample-row${open ? " is-open" : ""}`}
              onClick={(e) => {
                if (e.target.closest("input, button, a")) return;
                if (selectionWithin(e.currentTarget)) return;
                toggleRow(s.filename);
              }}
              style={{display:"flex", alignItems:"center", gap:"8px", padding:"2px 8px",
                      borderBottom:"1px solid var(--border)", opacity: out ? 0.6 : 1}}>
              <input
                type="checkbox"
                checked={out}
                disabled={state === "blocklist" || state === "step1" || !ready}
                onChange={(e) => onToggle(s.sample, e.target.checked)}
                onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); toggleRow(s.filename); } }}
                style={{flexShrink:0}}
              />
              <span style={{flex:"1 1 auto", minWidth:0, overflow:"hidden", textOverflow:"ellipsis", whiteSpace:"nowrap"}}>
                <span style={{textDecoration: out ? "line-through" : "none"}}>{s.sample}</span>
                {label && label !== s.sample ? (
                  <span style={{color:"var(--muted)", fontFamily:"sans-serif", fontStyle:"italic"}}> — {label}</span>
                ) : null}
              </span>
              <span style={{flex:"0 1 auto", minWidth:0, maxWidth:"55%", overflow:"hidden", textOverflow:"ellipsis",
                            whiteSpace:"nowrap", fontFamily:"sans-serif", fontStyle:"italic", color:"var(--muted)"}}>
                {state === "compared" ? "included"
                  : state === "build" ? "excluded"
                  : state === "step1" ? "excluded in Step 1"
                  : removeListLabel(reason)}
              </span>
            </div>
            {open ? (
              <SampleDetail
                sample={s.sample}
                file={s.filename}
                meta={label && label !== s.sample ? label : ""}
                groups={groupsByFile ? (rowGroups || []) : null}
                groupsNote={rowGroups ? groupsNote : "Not read yet."}
                run={runStatus({
                  leftOut: false, blockWhy: reason, refName, refDir,
                  qcExcluded: state === "step1", buildExcluded: state === "build",
                })}
                origin={`No folder named ${s.sample} under this project's step1/, and no reference database set up for this reference holds it: the VCF was copied or imported into ${dbFolderName}.`}
                source={src && !inDb ? src : ""}
                activeGroup={activeGroup}
                onGroup={onGroup}
              />
            ) : null}
            </>
          );
        }}
      />
    </details>
  );
}

export default function App() {
  const [config, setConfig] = useState(null);
  const [projects, setProjects] = useState([]);
  const [references, setReferences] = useState([]);
  const [selectedProject, setSelectedProject] = useState("");
  // FMDV mode (project.json "mode": "fmdv"): the reference is chosen per
  // sample inside Step 1, bounded by a scope the picker sets. fmdvInfo comes
  // from GET /api/projects/{p}/fmdv; the lineage hierarchy from
  // GET /api/fmdv/lineages (loaded once). See docs/FMDV_MODE.md.
  const [fmdvInfo, setFmdvInfo] = useState(null);
  const [fmdvLineages, setFmdvLineages] = useState(null);
  const [fmdvScope, setFmdvScope] = useState("FMDV");
  const fmdvOn = fmdvInfo?.mode === "fmdv";
  // Step 1 results kept per reference choice (app/step1_sets.py). Changing
  // the scope from Auto to a serotype or one genome means every sample has to
  // be aligned again, and the answers are about a different reference: both
  // sets are kept, and this is the list of them, newest first, the live one
  // first of all. Empty in an ordinary vSNP project, where there is one
  // reference and nothing to pick between.
  const [step1Sets, setStep1Sets] = useState({ live: "", live_scope: "", sets: [] });
  const [step1SetBusy, setStep1SetBusy] = useState(false);
  const [step1SetMsg, setStep1SetMsg] = useState("");
  // The Inputs panel shows one source at a time (InputsTabs.jsx).
  const [inputTab, setInputTab] = useInputTab(fmdvOn);
  const [newProjectName, setNewProjectName] = useState("");
  const [settings, setSettings] = useState({
    vsnp3_path: "",
    projects_root: "",
    bcftools_path: "",
    step1_max_parallel: 3,
    sra_allow_insecure_https: false,
    saved_vsnp3_paths: []
  });
  // Version of the deployed checkout as reported by the backend (git
  // describe — the same string the Diagnostic Tools Dashboard shows).
  const [serverVersion, setServerVersion] = useState("");
  // Startup phases, so the banners can be honest: before the config arrives
  // the app is STARTING (say so), not "Setup required"; the projects scan
  // finishes later still (minutes on a cold HPC filesystem).
  const [configLoaded, setConfigLoaded] = useState(false);
  const [projectsLoaded, setProjectsLoaded] = useState(false);
  // Live state of the project scan: the root being scanned (or true) while it
  // runs, and the reason it stopped if it failed. Without these the pane was
  // indistinguishable from a working one that simply hadn't updated.
  const [projectsScanning, setProjectsScanning] = useState(false);
  const [projectsError, setProjectsError] = useState("");
  // Server-side path browser. mode "folder" picks the projects root; mode
  // "files" multi-selects FASTQs already on the server (see openFileBrowser);
  // mode "pick" hands the chosen directory back to whoever opened it, which is
  // how the MinKNOW tab offers a folder picker for a path the backend reads.
  const [folderBrowser, setFolderBrowser] = useState({
    open: false, mode: "folder", path: "", parent: null, entries: [], files: [],
    disk: null, selected: [], loading: false, error: "", title: "", pick: null
  });
  // Free/total for the current Projects root, shown next to the field.
  const [projectsRootDisk, setProjectsRootDisk] = useState(null);
  const [sraText, setSraText] = useState("");
  const [sraFolder, setSraFolder] = useState("");
  const [localPath, setLocalPath] = useState("");
  const [reference, setReference] = useState("");
  const [debugMode, setDebugMode] = useState(false);
  const [assembleUnmap, setAssembleUnmap] = useState(false);
  const [nanoporeMode, setNanoporeMode] = useState(false);
  const [forceRerun, setForceRerun] = useState(false);   // re-align samples already Complete
  // Trim oversized FASTQs before aligning them. A pair of 1 GB+ reads gives far
  // more depth than a diagnostic alignment needs and just makes Step 1 slow, so
  // the staged reads can be capped as the run starts. A Run option, alongside
  // Debug / Assemble unmapped / Nanopore / Force re-run — off by default, and an
  // untrimmed run aligns exactly what Grab staged.
  const [trimFastq, setTrimFastq] = useState(false);
  const [trimMb, setTrimMb] = useState("200");
  // Grab is a background job now (it can run for a long time when trimming),
  // so its id/status are tracked like the Step 1 and Step 2 batches.
  const [grabJobId, setGrabJobId] = useState("");
  const [grabJobStatus, setGrabJobStatus] = useState("");
  // A trimming Run is two jobs: the trim, then the batch it hands off to. This
  // holds the trim's id while it runs, so the status poll can tell the hand-off
  // ("the server now reports a different job") from an ordinary batch.
  const [step1TrimJobId, setStep1TrimJobId] = useState("");
  const [jobId, setJobId] = useState("");
  const [jobStatus, setJobStatus] = useState("idle");
  const [logs, setLogs] = useState([]);
  // Live Logs retention + append batching (see the SSE onmessage handler).
  const LOG_KEEP = 2000;
  // True once older lines have been trimmed from the view, so the Copy button
  // and the panel can say so instead of passing a silent tail off as the
  // whole log (the complete log stays on disk with the job).
  const [logsTrimmed, setLogsTrimmed] = useState(false);
  // Whether the backend has the batched posthoc/status_all endpoint:
  // null = not probed yet, true/false = remembered answer for this session.
  const posthocBatchSupportRef = useRef(null);
  // Supersede sequence for loadStep2Outputs (same pattern as qcLoadSeq).
  const step2OutSeqRef = useRef(0);
  const step2CountSeqRef = useRef(0);   // the same, for loadStep2VcfCount
  // "<project>\n<run id>" of the newest loadStep2Outputs started, or of a
  // selection whose load is already owned by another call (a project switch's
  // run reset). The [step2SelectedRun] effect skips that selection.
  const step2OutStartedRef = useRef("");
  // Live mirrors of the current selection, for async callbacks whose render
  // closures go stale across awaits (same pattern as qcRowsRef). A completion
  // callback captured at job start compares against THESE, not its closure,
  // so a response landing after a project or run switch can neither load nor
  // write the wrong project's data.
  const selectedProjectRef = useRef(null);
  const step2SelectedRunRef = useRef(null);
  const projExpandedRef = useRef({});
  const [uploadStatus, setUploadStatus] = useState("");
  const [inputs, setInputs] = useState({ files: [], total_bytes: 0, count: 0 });
  const [inputsLoading, setInputsLoading] = useState(false);
  // Project list expands inline to show its samples (Kraken-GUI-style layout).
  const [projExpanded, setProjExpanded] = useState({});   // project -> bool
  const [projData, setProjData] = useState({});           // project -> {loading, samples:[grouped], krakenDirs:[]}
  const [sampleKrakenOpen, setSampleKrakenOpen] = useState({});   // "proj::sample" -> bool (row expanded)
  const [sampleKrakenFiles, setSampleKrakenFiles] = useState({}); // "proj::sample" -> {loading,present,files}
  const [sampleStep1Files, setSampleStep1Files] = useState({});   // "proj::sample" -> {loading,files} (vSNP Step 1/2 outputs)
  const [copiedPath, setCopiedPath] = useState("");               // last path copied (for transient "Copied" hint)
  const [folderPickerMode, setFolderPickerMode] = useState("dropdown"); // "dropdown" | "custom"
  const [qcRows, setQcRows] = useState([]);
  // project name -> [kraken output dir names]. Lets the Step 1 results table
  // tell which samples already have a Kraken run (and so a Krona graph to open)
  // without a per-row request. Populated by loadProjectKrakenDirs().
  const [krakenDirsByProject, setKrakenDirsByProject] = useState({});
  // Counts Kraken runs that ended, so an open Files panel reads its Krona
  // charts again: a run with another database adds a button (KronaCharts).
  const [krakenChartsTick, setKrakenChartsTick] = useState(0);
  const [qcLoading, setQcLoading] = useState(false);
  const [qcError, setQcError] = useState("");
  const [qcScan, setQcScan] = useState(null);                     // {done,total} while the server-side stats scan runs
  const [qcRenderCap, setQcRenderCap] = useState(QC_RENDER_CHUNK); // how many Results rows are mounted (chunked rendering)
  const [qcSort, setQcSort] = useState({ key: null, dir: "asc" });  // Step 1 Results column sort
  const qcLoadSeq = useRef(0);                                    // drops stale qc_summary polls on project switch
  const [showFlaggedOnly, setShowFlaggedOnly] = useState(false);
  const [qcFilter, setQcFilter] = useState("");                   // as-you-type sample filter for Step 1 Results
  const [qcDateStart, setQcDateStart] = useState("");             // YYYY-MM-DD; filter Step 1 Results by run date (inclusive)
  const [qcDateEnd, setQcDateEnd] = useState("");                 // YYYY-MM-DD; empty end = open-ended
  const [projSampleFilter, setProjSampleFilter] = useState("");   // as-you-type sample filter for the Projects list
  const [excluded, setExcluded] = useState({});
  const [step1Status, setStep1Status] = useState([]);
  const [step1StatusFor, setStep1StatusFor] = useState("");   // the project step1Status was loaded for
  // Batch-level status from /step1/status (returned alongside per-sample
  // statuses). "running" disables the Run button so clicks can't spawn a
  // second concurrent batch. Empty string when no batch has ever been
  // run for this project.
  const [step1JobStatus, setStep1JobStatus] = useState("");
  // ISO start time the server reports for that batch, so the Run button's
  // elapsed counter reads the run's true age rather than the age of this page
  // — a Step 1 batch outlives a browser reload by hours.
  const [step1JobStartedAt, setStep1JobStartedAt] = useState("");
  const [step1StatusError, setStep1StatusError] = useState("");
  // From the click on Run (or Grab) until the server has started it.
  const step1Start = useStartClicks();
  const grabStart = useStartClicks();
  const step1StartAt = step1Start.at(selectedProject);
  const step1Busy = step1JobStatus === "running" || step1StartAt > 0;
  const grabBusy = grabJobStatus === "running" || grabStart.at(selectedProject) > 0;
  // True while a stop request is in flight, to disable the Stop button and
  // show feedback (the batch can take a few seconds to tear down).
  const [step1Stopping, setStep1Stopping] = useState(false);
  const [step1LogSample, setStep1LogSample] = useState("");
  const [step1LogText, setStep1LogText] = useState("");
  const [step1LogLoading, setStep1LogLoading] = useState(false);
  const [step1FilesCache, setStep1FilesCache] = useState({});
  // Quarantine: samples removed from Step 1, held recoverably (restore or delete).
  const [quarantine, setQuarantine] = useState([]);
  const [step1SampleFilter, setStep1SampleFilter] = useState("");
  const [openStep1FilesRow, setOpenStep1FilesRow] = useState("");
  const [folderModal, setFolderModal] = useState({ open: false, project: "", sample: "", files: [], sampleDir: "", loading: false, error: "", krakenPresent: false, krakenFiles: [], krakenDir: "" });
  // Run Kraken ID Parse on a single sample, launched from Step 1. mode is
  // "full" (classify + parse reads + identify) or "kraken_only" (Kraken2 +
  // Krona graph only). Polls the live pipeline log via /api/jobs/{id}/logtext (see job_logtext in backend/app/main.py).
  //
  // One entry per sample, keyed by krakenRunKey: the form being filled in, and
  // every run still going whether or not its window is open (KrakenRunStack
  // shows those). krakenOpenKey says which one the window shows, and
  // krakenModal / setKrakenModal read and change that one.
  const [krakenRuns, setKrakenRuns] = useState({});
  const [krakenOpenKey, setKrakenOpenKey] = useState("");
  const krakenModal = krakenRuns[krakenOpenKey] || NO_KRAKEN_RUN;
  const patchKrakenRun = (key, change) => setKrakenRuns((runs) => (runs[key]
    ? { ...runs, [key]: typeof change === "function" ? change(runs[key]) : { ...runs[key], ...change } }
    : runs));
  const setKrakenModal = (change) => patchKrakenRun(krakenOpenKey, change);
  // The Kraken2 databases on offer (see KrakenDatabases.jsx), read when the
  // modal opens, and the one this run will use.
  const krakenDbs = useKrakenDatabases(KRAKEN_DB_ENDPOINTS);
  const krakenDbChosen = krakenModal.db || krakenDbs.current;
  // {current, databases} from /api/kraken/blast-dbs — the BLAST databases the
  // Kraken ID Parse tool has saved. Only a full identification run uses one.
  const [krakenBlastDbInfo, setKrakenBlastDbInfo] = useState({ current: "", databases: [] });
  // Kraken target names (shared with Kraken ID Parse; see TargetNames.jsx).
  const krakenTargets = useTargetNames(KRAKEN_TARGET_ENDPOINTS);
  const [igvPanel, setIgvPanel] = useState({ open: false, project: "", referenceFastaPath: "", referenceFaiPath: "", tracks: [], status: "", height: 45, fullscreen: false });
  const [igvPopoutOpen, setIgvPopoutOpen] = useState(false);
  const igvBrowserRef = useRef(null);
  const igvContainerRef = useRef(null);
  const igvPopoutRef = useRef(null);
  const uploadInputRef = useRef(null);
  // The last Run the server accepted from this page. A new object each time, so
  // a status answer asked for before it (which still says "not running" and
  // would turn the Run button back on) can be told apart and dropped. It also
  // keeps that run's count going from the click: the server's start time is
  // seconds later, and the number would step backwards when it arrived.
  const step1AcceptedRef = useRef({ jobId: "", clickedAt: "" });
  const excludeSaveTimerRef = useRef(null);
  // Exclusion auto-save status, shown as a small chip in the Step 1 Results
  // actions (replaces the old Force-save button). phase: idle|saving|saved|error.
  const [exclSaveState, setExclSaveState] = useState({ phase: "idle", detail: "" });
  const exclSavedFadeRef = useRef(null);
  const step2BuildExcludeTimerRef = useRef(null);
  const uploadXhrRef = useRef(null);
  const qcRowsRef = useRef([]);
  const excludedRef = useRef({});
  const step1JobStatusRef = useRef("");
  // The log poll of each Kraken run still going, by krakenRunKey, and what to do
  // when one ends. Polls outlive the render that started them, so both the open
  // window and the ending are read through refs rather than captured.
  const krakenPollsRef = useRef({});
  const krakenOpenKeyRef = useRef("");
  const krakenEndedRef = useRef(() => {});
  krakenOpenKeyRef.current = krakenOpenKey;
  const krakenLogRef = useRef(null);
  const [step1ResultsTab, setStep1ResultsTab] = useState("results");
  const [posthocFolders, setPosthocFolders] = useState([]);
  const [posthocRows, setPosthocRows] = useState([]);
  const [posthocLoading, setPosthocLoading] = useState(false);
  const [posthocError, setPosthocError] = useState("");
  const [posthocSampleInput, setPosthocSampleInput] = useState("");
  const [posthocSampleList, setPosthocSampleList] = useState("");
  const [posthocResolveMsg, setPosthocResolveMsg] = useState("");
  const [step1Edits, setStep1Edits] = useState({});
  const [step1EditedCount, setStep1EditedCount] = useState(0);
  const [editVcfOpen, setEditVcfOpen] = useState(false);
  const [editVcfSample, setEditVcfSample] = useState("");
  const [editVcfProject, setEditVcfProject] = useState("");
  const [editVcfLocus, setEditVcfLocus] = useState("");
  const [editVcfAlt, setEditVcfAlt] = useState("");
  const [editVcfNote, setEditVcfNote] = useState("");
  const [editVcfReason, setEditVcfReason] = useState("");
  const [editVcfCurrent, setEditVcfCurrent] = useState(null);
  // Raise QUAL/MQ/AC to values Step 2 accepts, for a call confirmed in IGV.
  // Default on: an edit Step 2 then filters out is exactly the complaint.
  const [editVcfPassFilters, setEditVcfPassFilters] = useState(true);
  const [step2SetupMsg, setStep2SetupMsg] = useState("");
  const [refLock, setRefLock] = useState({ references: [] });
  const [projectReference, setProjectReference] = useState("");
  const [newProjectReference, setNewProjectReference] = useState("");
  const [step2Runs, setStep2Runs] = useState([]);
  const [step2SelectedRun, setStep2SelectedRun] = useState(null);
  const [step2Outputs, setStep2Outputs] = useState([]);
  const [step2Failure, setStep2Failure] = useState(""); // why the comparison on screen failed
  const [step2OutputsFor, setStep2OutputsFor] = useState(""); // the project step2Outputs/Groups were loaded for
  const [step2Groups, setStep2Groups] = useState([]);
  const [step2OutputsError, setStep2OutputsError] = useState("");
  // Why the Comparison list is missing. It used to fail silently, so a 500 from
  // one damaged run folder — or a listing that ran past the OOD proxy's read
  // timeout — left no dropdown and nothing on screen to explain its absence.
  const [step2RunsError, setStep2RunsError] = useState("");
  // What the selected comparison holds when it has nothing to render, so the
  // pane can say WHY instead of "No Step 2 outputs found yet."
  const [step2EmptyReason, setStep2EmptyReason] = useState(null);
  const [step2EditedCount, setStep2EditedCount] = useState(0);
  const [posthocTools, setPosthocTools] = useState([]);
  const [posthocStatus, setPosthocStatus] = useState({});
  const [posthocRunError, setPosthocRunError] = useState("");
  const [posthocScopeByGroup, setPosthocScopeByGroup] = useState({});
  // Step 2 setup has two tabs:
  //   "build" — the whole comparison set in one flow: this project's samples
  //             (vcf_database) plus any reference databases you tick.
  //   "list"  — paste a list of sample names and compare just those (optionally
  //             on top of the reference databases ticked on the Build tab).
  const [step2Mode, setStep2Mode] = useState("build");
  // In FMDV mode Step 2 leads with VP1 (typing and tree); the whole-genome
  // comparison is the second tab. Leaving FMDV mode drops back to Build.
  useEffect(() => {
    setStep2Mode((m) => (fmdvOn ? (m === "build" ? "vp1" : m) : (m === "vp1" ? "build" : m)));
  }, [fmdvOn]);
  // Build tab, box 1: include this project's own Step 1 samples. On by default —
  // this is what nearly every comparison is built on. Unticking it compares the
  // ticked reference databases alone.
  const [step2UseVcfDb, setStep2UseVcfDb] = useState(true);
  // List tab: the pasted sample names, and whether the ticked reference
  // databases ride along with them.
  const [step2ListText, setStep2ListText] = useState("");
  const [step2ListIncludeDbs, setStep2ListIncludeDbs] = useState(false);
  // {panelPath: [sample, ...]} for every reference DB matching this project's
  // reference, ticked or not (GET step2/panels). Needed to leave an unticked
  // panel's samples out of the comparison — vcf_database keeps VCFs a previous
  // build copied in, so "unticked" has to be enforced at run time.
  const [step2PanelSamples, setStep2PanelSamples] = useState({});
  // Step 2 run options
  const [s2NoFilters, setS2NoFilters] = useState(false);
  const [s2QualThreshold, setS2QualThreshold] = useState(150);
  const [s2NThreshold, setS2NThreshold] = useState(50);
  const [s2MqThreshold, setS2MqThreshold] = useState(56);
  // "All VCF table (-a)": off by default, but auto-checked when the build is
  // small (<=100 VCFs). s2AllVcfTouched tracks a manual toggle so the auto rule
  // stops overriding the user's explicit choice.
  const [s2AllVcf, setS2AllVcf] = useState(false);
  const s2AllVcfTouched = useRef(false);
  const [s2FindNewFilters, setS2FindNewFilters] = useState(false);
  const [s2HashGroups, setS2HashGroups] = useState(false);
  const [s2ShowGroups, setS2ShowGroups] = useState(false);
  const [s2HtmlTree, setS2HtmlTree] = useState(false);
  const [s2LabelStyle, setS2LabelStyle] = useState("short");
  const [s2Dp, setS2Dp] = useState(false);
  const [s2DensityThreshold, setS2DensityThreshold] = useState("");
  const [s2DensityWindow, setS2DensityWindow] = useState("");
  const [s2Bootstrap, setS2Bootstrap] = useState("");
  const [step2BuiltAt, setStep2BuiltAt] = useState("");
  const [step2VcfCount, setStep2VcfCount] = useState(0);
  // Comparison breakdown of the Step 2 set (total = comparison + excluded).
  const [step2ComparisonCount, setStep2ComparisonCount] = useState(0);
  const [step2ExcludedCount, setStep2ExcludedCount] = useState(0);
  // Comparison-set composition by source database ([{name, count}], where
  // "vcf_database" is this project's own samples). Counts sum to the comparison
  // total. Refreshed from /step2/vcf_count on every Build and Refresh.
  const [step2Composition, setStep2Composition] = useState([]);
  // Overlap in the comparison set, kept as the two distinct facts it is:
  // samples carried by more than one reference database (what explains the
  // bucket arithmetic above), and samples a database shares with this project's
  // own Step 1 run (which says nothing about the databases).
  const [step2DupDbs, setStep2DupDbs] = useState(0);
  const [step2DupProject, setStep2DupProject] = useState(0);
  const [step1AutoRefreshPending, setStep1AutoRefreshPending] = useState(false);
  const [step2AutoRefreshPending, setStep2AutoRefreshPending] = useState(false);
  const [importSourcesText, setImportSourcesText] = useState("");
  const [importReference, setImportReference] = useState("");
  const [importAction, setImportAction] = useState("copy");
  const [importConflict, setImportConflict] = useState("skip");
  const [importStatus, setImportStatus] = useState("");
  const [importAllowMismatch, setImportAllowMismatch] = useState(false);
  const [importMismatchReport, setImportMismatchReport] = useState("");
  // Name clashes from the last Build where the two files call different
  // variants: {samples: [...], report: "<path>"}. Build never overwrites, so
  // one of the two is silently not being compared — the user has to know which.
  const [importCollisions, setImportCollisions] = useState(null);
  const [importPrefixDupes, setImportPrefixDupes] = useState(true);
  const [importDedupe, setImportDedupe] = useState(true);
  const [importFuzzyMatch, setImportFuzzyMatch] = useState(true);
  const [importPreset, setImportPreset] = useState("");
  const [importProjectLock, setImportProjectLock] = useState("");
  const [vcfSourceSamples, setVcfSourceSamples] = useState([]);
  // Reference audit of the comparison set (not of Step 1 — see the backend's
  // _step2_reference_audit for why those are different questions). null until
  // the first load lands; { error } when the check itself could not run.
  const [step2RefAudit, setStep2RefAudit] = useState(null);
  const [step2RefAuditBusy, setStep2RefAuditBusy] = useState(false);
  const [step2RefFixBusy, setStep2RefFixBusy] = useState("");
  const [vcfSourceFilter, setVcfSourceFilter] = useState("");
  // The sample list's filter box, so its clear button can hand focus back.
  const vcfSourceFilterRef = useRef(null);
  // The vcf_database sample list is always on the page (it used to sit behind
  // a "Browse N samples" toggle); kept as a name so the code reads as before.
  const vcfSourceOpen = true;
  // Rows of the Step 2 sample list opened to show everything (SampleDetail).
  const [step2OpenRows, setStep2OpenRows] = useState(() => new Set());
  // The sample list itself, so a group chosen elsewhere can bring it into view.
  const step2ListRef = useRef(null);
  // The browse list shows what THIS RUN will compare, not everything the
  // folder holds: samples whose source is unticked are hidden by default and
  // revealed struck through by this toggle (the files themselves stay put).
  const [vcfSourceShowLeftOut, setVcfSourceShowLeftOut] = useState(false);
  // Show only the samples one reason holds back ("remove" | "step1" |
  // "ticked"), picked from the counts above the list, or only the ones the
  // run compares ("compared"); "" shows them all.
  const [vcfSourceOnly, setVcfSourceOnly] = useState("");
  // The samples the run compared when "compared" was picked. The list shows
  // these rather than the live set, so a sample ticked out while reading them
  // stays on screen, struck through, to be put back.
  const [step2ComparedShown, setStep2ComparedShown] = useState(null);
  // The sample list drawn over most of the window instead of in its 320 px
  // box, for reading a big set. Esc, or Collapse, puts it back.
  const [step2ListExpanded, setStep2ListExpanded] = useState(false);
  // One pane drawn over most of the window instead of in its grid cell:
  // "projects", "inputs", "step1", "step1-results" or "step2-results". Esc,
  // Collapse or a click outside puts it back.
  const [expandedPane, setExpandedPane] = useState("");
  // What the sample list is still waiting for, and what could not be read:
  // {project, since, pending: {key: n}, failed: {key: reason}, done: {key:
  // true}}. `since`
  // is when the oldest of the pending requests started, so the counter runs
  // from the click and does not restart as each request lands.
  const [step2ListLoad, setStep2ListLoad] = useState(null);
  // The last Refresh of the sample list: {project, since} while the folder is
  // being read, then {project, at, added, gone} with the file names that came
  // and went since the list was last read.
  const [step2Reread, setStep2Reread] = useState(null);
  // Step 2 build-list exclusions (separate from Step 1 QC exclusions): a map
  // of {sampleName: true} for samples checked "Exclude" in the Build VCF set
  // list, plus a sample->display-label map for showing reference metadata.
  const [step2BuildExcluded, setStep2BuildExcluded] = useState({});
  // Tier B: samples excluded via the Step 1 Results checkboxes. Surfaced in the
  // build list pre-checked + locked (change them in Step 1 Results).
  const [step2QcExcluded, setStep2QcExcluded] = useState({});
  // Tier A: the reference-level permanent blocklist (<ref>_remove_from_analysis
  // .xlsx). Always excluded, shown locked + distinctly — cannot be re-included
  // from Step 2 (edit the reference file to change it).
  const [step2Blocklist, setStep2Blocklist] = useState({});
  // Remove-list entries written as metadata display names: vsnp3 matches
  // file names, so these remove nothing. Shown as a warning, never as blocked.
  const [step2BlocklistIneffective, setStep2BlocklistIneffective] = useState([]);
  // Where each blocked name comes from: the workbooks tier A read (each saying
  // whether it is in the reference's own folder) and {name: [[source, row]]}.
  // Without these a sample blocked by a second copy of the reference's list —
  // one the Reference Editor never shows — read as blocked for no reason.
  const [step2BlocklistSources, setStep2BlocklistSources] = useState([]);
  const [step2BlocklistWhere, setStep2BlocklistWhere] = useState({});
  const [step2BlocklistRefDir, setStep2BlocklistRefDir] = useState("");
  // Reference locations and workbooks this account may not open: a remove
  // list in one is not applied, and the sample list says so.
  const [step2BlocklistClosed, setStep2BlocklistClosed] = useState([]);
  // {stored sample name: [every other name it goes by]}, for this project's
  // samples. Lets every "Filter samples…" box match the spelling a SNP table
  // or a tree uses.
  const [projectNameAliases, setProjectNameAliases] = useState({});
  // {stored sample name: the name vsnp3 prints for it}, from the reference
  // metadata through the same index (see /name-aliases) — the label beside
  // each sample in the Step 2 lists.
  const [projectNameDisplay, setProjectNameDisplay] = useState({});
  // Where those names came from: {project, file, rows}. The list says it, so
  // "no metadata file" and "a file that names none of these" are told apart.
  const [projectNameSource, setProjectNameSource] = useState(null);
  // Defining-SNP groups per VCF in vcf_database (/step2/sample-groups), shown
  // in the Step 2 sample list and matched by its filter. Off until asked for:
  // the first look reads every VCF. The choice is remembered per browser.
  const [sampleGroupsOn, setSampleGroupsOn] = useState(() => {
    try { return window.localStorage.getItem("vsnp_gui.step2.showGroups") === "1"; } catch { return false; }
  });
  const [sampleGroups, setSampleGroups] = useState(null);
  // {project, since}: when the wait for that project's groups began (epoch
  // ms), from the tick or the change that asks again until they land. The
  // status's counter runs from it, so it starts on the click, runs on across
  // every request of a long first read, and survives the list being closed.
  const [sampleGroupsWait, setSampleGroupsWait] = useState(null);
  const sampleGroupsGenRef = useRef(0);
  // Accessions available from an enabled reference panel — these override a
  // Step 1 exclusion (an external panel VCF isn't a Step 1 sample), so the build
  // list shows them kept rather than "excluded in Step 1".
  const [step2PanelAccessions, setStep2PanelAccessions] = useState({});
  // Step 2 Results group search: {groupName: [sample names]} parsed from the
  // run summary HTML, and the live (case-insensitive) search text.
  const [step2Groupings, setStep2Groupings] = useState({});
  const [step2GroupSearch, setStep2GroupSearch] = useState("");
  const [vcfDbFolders, setVcfDbFolders] = useState([]);
  const [manualVcfFolderPath, setManualVcfFolderPath] = useState("");
  const [preflight, setPreflight] = useState(null);
  const [preflightError, setPreflightError] = useState("");
  const [pathValidation, setPathValidation] = useState({});
  // Why the last Settings save was refused (the backend names the folder and
  // the reason), shown beside Save until the next save attempt.
  const [settingsSaveError, setSettingsSaveError] = useState("");
  const [showSetup, setShowSetup] = useState(true);
  const [showRowProjects, setShowRowProjects] = useState(true);
  const [showRowStep1, setShowRowStep1] = useState(true);
  const [showRowStep2, setShowRowStep2] = useState(true);
  const [showRowLogs, setShowRowLogs] = useState(true);
  const [showRowRefEditor, setShowRowRefEditor] = useState(true);
  // Item 2: Reference path management
  const [refPaths, setRefPaths] = useState([]);
  // Per-location stats (provides/shadowed/exists) from the backend, so the
  // Reference Locations rows can say what removing a location would change.
  const [refLocations, setRefLocations] = useState([]);
  const [showRefPaths, setShowRefPaths] = useState(false);
  const [refPathInput, setRefPathInput] = useState("");
  // The locations come from the site list (shared, beside the site's reference
  // data) and this user's personal list. Add goes to the site list when this
  // account can write it, else to the personal list: refAddTo says which up
  // front, with the backend's reason, and refActionNote reports what the last
  // Add/Remove did ("added to your personal list because ...").
  const [refAddTo, setRefAddTo] = useState("site");
  const [refSiteReason, setRefSiteReason] = useState("");
  const [refActionNote, setRefActionNote] = useState("");
  // Lists that could not be read (the site list, vSNP's own list), reported by
  // the backend without failing the request.
  const [refListNotes, setRefListNotes] = useState([]);
  // What an admin runs when the site list's permissions are not right (null
  // when they are), shown as a box with the commands.
  const [refSiteFix, setRefSiteFix] = useState(null);
  // Where the lists live (paths + the site list's state), for "Stored in".
  const [refStoredIn, setRefStoredIn] = useState(null);
  // Set when this session moved the user's home-folder locations off the site
  // list onto their personal list (other users cannot open them).
  const [refMovedNote, setRefMovedNote] = useState("");
  // Set when the request itself failed (the backend's reason), so the panel
  // says so instead of "No reference locations configured."
  const [refPathsLoadError, setRefPathsLoadError] = useState("");
  // Item 3: Genome download
  const [showGenomeDownload, setShowGenomeDownload] = useState(false);
  const [genomeAccession, setGenomeAccession] = useState("");
  const [genomeDisplayName, setGenomeDisplayName] = useState("");
  const [genomeOutputDir, setGenomeOutputDir] = useState("");
  const [genomeDownloadStatus, setGenomeDownloadStatus] = useState("");
  const [genomeJobId, setGenomeJobId] = useState("");
  const [step1JobId, setStep1JobId] = useState("");
  const [step2JobId, setStep2JobId] = useState("");
  // Set synchronously the instant Run is clicked so the button gives immediate
  // feedback (before the POST resolves); cleared on completion/error.
  const [step2Running, setStep2Running] = useState(false);
  // True from the moment Stop is clicked until the poll loop sees the job reach
  // a terminal ("cancelled") state — i.e. the "shutting down" phase. Drives the
  // "Shutting down…" button label; the whole tree is confirmed down when this
  // clears and the "all shut down" message is posted.
  const [step2Stopping, setStep2Stopping] = useState(false);
  // Live job status while active: "queued" (waiting for a global concurrency
  // slot) or "running". Drives the Queued…/Running… button label.
  const [step2JobStatus, setStep2JobStatus] = useState("");
  // Same idea for Step 2: the job's own started_at (queued_at while it waits
  // for a slot), so the counter survives a reload mid-build.
  const [step2JobStartedAt, setStep2JobStartedAt] = useState("");
  // The dated folder the running comparison writes into, as the server named
  // it (step2/run's answer, or step2/active after a reload). Shown with a Copy
  // button beside Run, so the exact location can be passed on mid-run. Empty
  // until the server has named it: during staging it is not known here.
  const [step2RunDir, setStep2RunDir] = useState("");
  // False only for a run orphaned by a backend restart (alive server-side but
  // not stoppable via the API) — hides the Stop button in that case.
  const [step2Controllable, setStep2Controllable] = useState(true);
  // While the run is queued: the slot report from /api/step2/slots — who
  // holds the Step 2 run slot, in which project, since when.
  const [step2Slots, setStep2Slots] = useState(null);
  // The holder a Stop was sent to, until it leaves the holders list.
  const [slotStopping, setSlotStopping] = useState("");
  // Item 5: SRA download feedback
  const [sraJobId, setSraJobId] = useState("");
  const [sraStatus, setSraStatus] = useState("");
  // When Download was clicked. The counter beside "Downloading…" used to count
  // from its own mount, so opening another Inputs tab and coming back set a
  // ten-minute wait back to 0s.
  const [sraStartedAt, setSraStartedAt] = useState(0);
  // Where the project's latest download stands, per accession, from
  // /api/projects/{p}/sra/progress: total, finished buckets, the ones running
  // (bytes on disk and when they last grew), how many wait for a worker, and
  // which route this machine downloads by ("ncbi" or "ena").
  const [sraProgress, setSraProgress] = useState(null);
  // Bumped to make the progress poller look again (a 409 means a download
  // this page did not start is running: go and find it).
  const [sraPollKick, setSraPollKick] = useState(0);
  // In flight: the same condition the status line and the Stop button use.
  // Declared here, after sraStatus: a const read above its own declaration is
  // a temporal-dead-zone ReferenceError at render, which the bundler does not
  // catch.
  const sraDownloading = sraStatus.includes("Downloading");
  // True while an SRA download job is in flight (the same condition the status
  // line and the Stop button use).
  // Persistent outcome of the last SRA download (from sra_download_report.tsv).
  // Buckets survive a reload, so skipped-because-already-in-Step-1 accessions —
  // which never land in download/ and so leave no other on-screen trace — stay
  // visible when working through hundreds of samples.
  const [sraReport, setSraReport] = useState({ downloaded: [], already_in_step1: [], failed: [] });
  // Item 6: Reference Editor
  const [refEditorRef, setRefEditorRef] = useState("");
  // "<project>\0<reference>" the editor last followed. The editor opens on the
  // selected project's reference; a manual pick holds until the project, or
  // the project's reference, changes.
  const refEditorFollowedRef = useRef("");
  const [refEditorFiles, setRefEditorFiles] = useState([]);
  // "Find a sample": which of this reference's spreadsheets mention a name.
  const [refEditorWritable, setRefEditorWritable] = useState(true);
  // The remove list as written, with the entries vsnp3 cannot match.
  const [rmEntries, setRmEntries] = useState(null);

  async function loadRemoveEntries(refName) {
    if (!refName) { setRmEntries(null); return; }
    try {
      const res = await fetch(`${API_BASE}/api/references/${encodeURIComponent(refName)}/remove-from-analysis/entries`);
      setRmEntries(res.ok ? await res.json() : null);
    } catch { setRmEntries(null); }
  }

  async function normalizeRemoveNames() {
    if (!refEditorRef || !rmEntries || !rmEntries.ineffective.length) return;
    const rationale = await askOnPage({
      title: "Rewrite as file names",
      message: `Rewrite ${rmEntries.ineffective.length} remove_from_analysis entr${rmEntries.ineffective.length === 1 ? "y" : "ies"} from metadata names to the VCF file names vsnp3 matches?`,
      rationale: true, okLabel: "Rewrite",
    });
    if (!rationale || !rationale.trim()) { setRmStatus("Cancelled — nothing was changed."); return; }
    setRmStatus("Rewriting…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/remove-from-analysis/normalize`,
      { rationale: rationale.trim() }
    );
    if (!res) { setRmStatus(`Cancelled — ${CANCEL_NOTE}`); return; }
    if (res.ok) {
      const data = await res.json();
      setRmStatus(`Rewrote ${(data.changed || []).length}: ${(data.changed || []).map(([a, b]) => `${a} → ${b}`).join(", ")}`);
      await loadRemoveEntries(refEditorRef);
      await loadRefEditorFiles(refEditorRef);
      await loadStep2Blocklist();
    } else {
      const err = await res.json().catch(() => ({}));
      setRmStatus(`Error: ${err.detail || res.status}`);
    }
  }
  const [refFindQuery, setRefFindQuery] = useState("");
  const [refFindResult, setRefFindResult] = useState(null);
  const [refFindBusy, setRefFindBusy] = useState(false);
  const [refEditorPath, setRefEditorPath] = useState("");
  const [metaRows, setMetaRows] = useState([]);
  const [metaFilename, setMetaFilename] = useState(null);
  const [metaExists, setMetaExists] = useState(false);
  const [metaLoading, setMetaLoading] = useState(false);
  const [metaSingleOrig, setMetaSingleOrig] = useState("");
  const [metaSingleDisplay, setMetaSingleDisplay] = useState("");
  const [metaBulkText, setMetaBulkText] = useState("");
  const [metaBulkOpen, setMetaBulkOpen] = useState(false);
  const [metaStatus, setMetaStatus] = useState("");
  // Reference editor: add a defining-SNP group / add a remove-from-analysis sample
  const [dfGroupName, setDfGroupName] = useState("");
  const [dfPositions, setDfPositions] = useState("");
  const [dfStatus, setDfStatus] = useState("");
  const [rmSampleText, setRmSampleText] = useState("");
  const [rmStatus, setRmStatus] = useState("");
  // Reference editor: filter positions under one group of the define_filter
  // (rows 3+ of that group's column; column A = every group).
  const [dfGroups, setDfGroups] = useState(null);
  const [dfFilterGroup, setDfFilterGroup] = useState("");
  const [dfFilterPositions, setDfFilterPositions] = useState("");
  const [dfFilterStatus, setDfFilterStatus] = useState("");
  const [dfFilterRationale, setDfFilterRationale] = useState("");
  // The chosen group's filter positions, each with its Excel row, to edit and
  // remove in the browser: {ref, group, since, data, error}.
  const [dfEntries, setDfEntries] = useState(null);
  const dfEntriesGen = useRef(0);
  const dfEntriesLatest = useRef(Promise.resolve());
  // One position looked for in every group's list at once: what was typed,
  // what came back ({position, hits, defines, …}), which hits are ticked for
  // removal, and the rationale that removal needs.
  const [dfFindText, setDfFindText] = useState("");
  const [dfFind, setDfFind] = useState(null);
  const [dfFindBusy, setDfFindBusy] = useState(false);
  const [dfFindPicked, setDfFindPicked] = useState({});
  const [dfFindRationale, setDfFindRationale] = useState("");
  const [dfFindStatus, setDfFindStatus] = useState("");
  // What removing a group did: its own line, because the group's list (and
  // the button) go as soon as the group does.
  const [dfGroupStatus, setDfGroupStatus] = useState("");
  const dfFindGen = useRef(0);
  // Which Reference Editor card is over most of the window ("define",
  // "remove", "meta"), like the panes' Expand.
  const [refCardExpanded, setRefCardExpanded] = useState("");
  // What the last edit or removal in each list did, shown under that list
  // (the add forms keep their own status lines).
  const [metaListStatus, setMetaListStatus] = useState("");
  const [rmListStatus, setRmListStatus] = useState("");
  const [dfListStatus, setDfListStatus] = useState("");
  useEffect(() => { setMetaListStatus(""); setRmListStatus(""); setDfListStatus(""); }, [refEditorRef]);
  useEffect(() => { setDfListStatus(""); }, [dfFilterGroup]);
  // Another reference's answer is not this one's.
  useEffect(() => {
    setDfFind(null); setDfFindStatus(""); setDfFindPicked({}); setDfGroupStatus("");
  }, [refEditorRef]);
  // The lists' rows, rebuilt only when what was read changes: a list clears
  // its ticks when its rows change, and the page re-renders on every poll.
  const metaItems = useMemo(() => metaRows.map((r) => ({
    key: `${r.row}:${r.original}`, row: r.row,
    values: { original: r.original, display_name: r.display_name },
  })), [metaRows]);
  const rmItems = useMemo(() => ((rmEntries && rmEntries.entries) || []).map((e) => ({
    key: `${e.row}:${e.name}`, row: e.row,
    values: { name: e.name, label: e.label || "" },
    flag: e.effective ? "" : `a metadata name: removes nothing (the file is ${e.stored})`,
    flagTone: "warn",
  })), [rmEntries]);
  const dfItems = useMemo(() => ((dfEntries && dfEntries.data && dfEntries.data.entries) || []).map((e) => ({
    key: `${e.row}:${e.text}`, row: e.row, values: { text: e.text },
    flag: e.valid ? "" : "not a position vsnp3 can read", flagTone: "warn",
  })), [dfEntries]);
  // Cumulative VCF database (step2/vcf_database)
  const [vcfsFolderCount, setVcfsFolderCount] = useState(0);
  const [vcfsFolderPath, setVcfsFolderPath] = useState("");
  const [vcfsFolderName, setVcfsFolderName] = useState("");
  const [vcfsFolderSamples, setVcfsFolderSamples] = useState([]);
  const [vcfsCollectResult, setVcfsCollectResult] = useState(null);
  const [vcfsCollectError, setVcfsCollectError] = useState("");
  const [step1SetupMsg, setStep1SetupMsg] = useState("");
  const [linkLocalMsg, setLinkLocalMsg] = useState("");
  const [vcfsForceSet, setVcfsForceSet] = useState(new Set());
  // Off by default: this is the project's OWN vcf_database, which already holds
  // the same Step 1 samples that "Include current project Step 1 ZC VCFs" adds.
  // Including both double-counted the set (the "Large import (1981)" surprise).

  const canPickPath = typeof window !== "undefined" && window.vsnp?.selectPath;

  // Mirror qcRows / excluded into refs so the debounced auto-save reads
  // current state at fire time, not the stale closure capture from when the
  // timer was scheduled.
  useEffect(() => { qcRowsRef.current = qcRows; }, [qcRows]);
  useEffect(() => { selectedProjectRef.current = selectedProject; }, [selectedProject]);
  useEffect(() => { step2SelectedRunRef.current = step2SelectedRun; }, [step2SelectedRun]);
  // Which projects are expanded, read from refreshProjects without making it
  // depend on this render's value (it is called from job callbacks captured
  // long before).
  useEffect(() => { projExpandedRef.current = projExpanded; }, [projExpanded]);
  // Keep the Kraken run modal's log scrolled to the latest line.
  useEffect(() => {
    const el = krakenLogRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [krakenModal.log, krakenOpenKey]);
  useEffect(() => { excludedRef.current = excluded; }, [excluded]);

  const settingsReady = Boolean(
    settings.vsnp3_path && settings.projects_root
  );

  const sampleKey = (row) => row?._sample || row?.sample || (row?._file ? row._file.split("/").pop() : "");
  const excludeKey = (row) => row?._file || sampleKey(row);
  // Whether a Results row has an alignment for IGV to show. vsnp3 records the
  // reference it aligned to. A vSNP v1 row records none under that name, but
  // v1 wrote its stats workbook only after the BAM, so every v1 row has one.
  const hasAlignment = (row) => Boolean(row?.Reference) || row?._stats_format === "vSNP v1";

  // A sample whose Step 1 run stopped with an error writes no stats workbook,
  // so the scan made no row for it and it left Results altogether — the table
  // where a sample's Kraken buttons are, and Kraken is what such a sample
  // usually needs next: what is in it? Its row comes from the Samples list's
  // own status (nothing more read from disk), says it has no results and why,
  // and offers Kraken. Rows only for the project that status was loaded for.
  const step1ErrorRows = useMemo(() => {
    if (!selectedProject || step1StatusFor !== selectedProject) return [];
    const have = new Set(qcRows.map((r) => sampleKey(r)));
    return step1Status
      .filter((s) => s && s.status === "error" && s.sample && !have.has(s.sample))
      .map((s) => {
        const why = s.reason || "Failed during Step 1 — open View log in Samples for the error.";
        return {
          sample: s.sample,
          _step1_error: why,
          _run_date: s.run_date || "",
          _qc_verdict: { level: "error", reasons: [why] },
        };
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [qcRows, step1Status, step1StatusFor, selectedProject]);
  const allQcRows = useMemo(
    () => (step1ErrorRows.length ? [...qcRows, ...step1ErrorRows] : qcRows),
    [qcRows, step1ErrorRows]
  );
  // Run date as YYYY-MM-DD. _run_date is the backend's authoritative run
  // timestamp (run_metadata.json started_at, falling back to the stats date /
  // filename / mtime). Both ISO (2026-05-16T..) and filename (2026-05-16_09..)
  // forms start with the date, so slicing 10 chars normalizes either one.
  const qcRunDate = (row) => String(row?._run_date || "").slice(0, 10);

  // Read-type chip: paired-end, single-end, or long-read (ONT). Backend derives
  // it per sample (R2 present -> paired; single fastq classified by read length).
  const readTypeBadge = (rt) => {
    const map = {
      paired: { label: "Paired", bg: "#e3f0e6", fg: "#256029" },
      single: { label: "Single", bg: "#e6eef7", fg: "#1f4e79" },
      ont: { label: "ONT", bg: "#f3e8f7", fg: "#6b2d7a" },
      // An imported sequence (FMDV mode): no reads at all, typed from the
      // sequence it was given.
      sequence: { label: "Sequence", bg: "#fdf2e9", fg: "#8a4b08" },
      // Reads simulated from an imported genome and run through Step 1: the
      // numbers are vsnp3's, the reads are not a sample's.
      simulated: { label: "Simulated", bg: "#fdf2e9", fg: "#8a4b08" },
    };
    const s = map[rt];
    if (!s) return <span className="muted">-</span>;
    return (
      <span style={{ background: s.bg, color: s.fg, borderRadius: "0.5em", padding: "0.1em 0.5em", fontSize: "0.8em", fontWeight: 600, whiteSpace: "nowrap" }}>
        {s.label}
      </span>
    );
  };

  // Apply the Step 1 Results filters (flagged-only + name + run-date range) in
  // one place so the table body and the "exclude all" header act on the exact
  // same set of rows. Cheap to recompute; called per render.
  function computeVisibleQcRows() {
    const q = qcFilter.trim().toLowerCase();
    const ds = qcDateStart;
    const de = qcDateEnd;
    return allQcRows
      .filter((r) => !showFlaggedOnly || isFlagged(r))
      .filter((r) => !q || nameMatches(r._sample || r.sample || "", q))
      .filter((r) => {
        if (!ds && !de) return true;
        const rd = qcRunDate(r);
        if (!rd) return false;
        if (ds && rd < ds) return false;
        if (de && rd > de) return false;
        return true;
      });
  }

  // The filtered Results rows, memoized on their actual inputs. "Computed once
  // per render" was still too often: EVERY render paid three filter passes
  // over 8,000+ rows, and a Step 1 batch re-renders once per streamed log
  // line — thousands of times per run — which is what made typing lag while
  // jobs were running. The filters read only qcRows plus these four controls
  // (isFlagged/qcRunDate derive from fields already on each row), so the
  // dependency list is exact and the recompute now happens only when one of
  // them actually changes.
  const _visibleQcRows = useMemo(
    computeVisibleQcRows,
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [allQcRows, showFlaggedOnly, qcFilter, qcDateStart, qcDateEnd, projectNameAliases]
  );

  /* Step 1 Results column sorting. null key = the order the scanner returned,
     which is the sensible default; a header click takes over, and a third
     click gives that default back. */
  const QC_LEVEL_RANK = { error: -1, fail: 0, review: 1, pass: 2, na: 3 };
  function qcSortValue(row, key) {
    switch (key) {
      case "qc": return QC_LEVEL_RANK[qcLevel(row)] ?? 9;
      case "sample": return row._sample || row.sample || "";
      case "read_type": return row.read_type || "";
      case "run_date": return row._run_date || "";
      case "mapping": return qcMappingRate(row);
      case "read_length": return qcReadLengthMean(row);
      default: return row[key];
    }
  }
  function qcCompare(a, b) {
    const blankA = a === null || a === undefined || a === "" || a === "-";
    const blankB = b === null || b === undefined || b === "" || b === "-";
    // Blanks sink in both directions — a screen of dashes is never the answer.
    if (blankA && blankB) return 0;
    if (blankA) return 1;
    if (blankB) return -1;
    if (typeof a === "number" && typeof b === "number") return a - b;
    const na = Number(String(a).replace(/[,%\s]/g, "").replace(/[Xx×]$/, ""));
    const nb = Number(String(b).replace(/[,%\s]/g, "").replace(/[Xx×]$/, ""));
    if (!Number.isNaN(na) && !Number.isNaN(nb)) return na - nb;
    return String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: "base" });
  }
  // Sorting memoized separately from filtering, so a filter keystroke re-sorts
  // but a sort click never re-filters — and an unrelated render does neither.
  // An active sort over 8,179 rows is ~106k comparisons of regex-heavy values;
  // per streamed log line, that alone was 30–100 ms of main-thread work.
  const visibleQcRows = useMemo(
    () => (qcSort.key
      ? [...(_visibleQcRows)].sort((a, b) =>
          (qcSort.dir === "desc" ? -1 : 1) * qcCompare(qcSortValue(a, qcSort.key), qcSortValue(b, qcSort.key)))
      : _visibleQcRows),
    [_visibleQcRows, qcSort]
  );
  function toggleQcSort(key) {
    setQcSort((s) => {
      if (s.key !== key) return { key, dir: "asc" };
      if (s.dir === "asc") return { key, dir: "desc" };
      return { key: null, dir: "asc" };
    });
  }
  // Sort state for the header component, which lives at module scope.
  const qcSortProps = { sort: qcSort, onSort: toggleQcSort };
  // FMDV mode shows the long-read figures (error rate, thin calls) only when
  // a long-read sample is on the table, and Dup % only when a short-read one
  // is: an Illumina FMDV project read "-" down two columns otherwise.
  const fmdvLongRead = useMemo(
    () => visibleQcRows.some((r) => r.read_type === "ont" || r["Long-read Error Rate"]),
    [visibleQcRows]
  );
  const fmdvShortRead = useMemo(
    () => visibleQcRows.some((r) => r.read_type && r.read_type !== "ont"),
    [visibleQcRows]
  );

  /* Column widths for the two wide QC tables, remembered per browser. Owned
     here rather than inside ResizableTable so the panel header can offer a
     Reset — thirteen columns of run statistics is exactly the table someone
     drags around and then wants put back. */
  const step1ColWidths = useColumnWidths("step1-results");
  const posthocColWidths = useColumnWidths("step1-posthoc");

  // Aggregate state for the header "exclude all in current view" checkbox.
  // A row from a run that stopped with an error has no VCF for Step 2 to
  // leave out, so it has no Exclude box and the header box passes it by.
  function excludeAllState() {
    const vis = visibleQcRows.filter((r) => !r._step1_error);
    const total = vis.length;
    const on = vis.reduce((n, r) => n + (excluded[excludeKey(r)] ? 1 : 0), 0);
    return { total, on, checked: total > 0 && on === total, indeterminate: on > 0 && on < total };
  }
  const excludeAllInfo = excludeAllState();

  // Compact "last activity" label for the projects list (today / 3d ago / date).
  function _formatActivity(iso) {
    if (!iso) return "";
    const t = new Date(iso).getTime();
    if (Number.isNaN(t)) return "";
    const days = Math.floor((Date.now() - t) / 86400000);
    if (days <= 0) return "today";
    if (days === 1) return "yesterday";
    if (days < 30) return `${days}d ago`;
    return iso.slice(0, 10);
  }

  // Local-date YYYY-MM-DD (not UTC) so "Today" matches the user's calendar day.
  function _isoDay(d) {
    const tzOffset = d.getTimezoneOffset() * 60000;
    return new Date(d.getTime() - tzOffset).toISOString().slice(0, 10);
  }
  // Quick range: last N days through today (inclusive). N=1 → just today.
  function setQcRangeDays(n) {
    const end = new Date();
    const start = new Date();
    start.setDate(start.getDate() - (n - 1));
    setQcDateStart(_isoDay(start));
    setQcDateEnd(_isoDay(end));
  }
  function clearQcDates() {
    setQcDateStart("");
    setQcDateEnd("");
  }

  // Select / deselect Exclude for every row currently visible (honors the
  // active flagged/name/date filters). Reuses the same debounced save as the
  // per-row toggle so a bulk change still POSTs once.
  function toggleExcludeAllVisible(checked) {
    const vis = visibleQcRows.filter((r) => !r._step1_error);
    setExcluded((prev) => {
      const next = { ...prev };
      vis.forEach((row) => { next[excludeKey(row)] = checked; });
      return next;
    });
    if (excludeSaveTimerRef.current) clearTimeout(excludeSaveTimerRef.current);
    excludeSaveTimerRef.current = setTimeout(() => {
      excludeSaveTimerRef.current = null;
      _persistExclusions();
    }, 400);
  }

  function formatPercent(value) {
    if (value === null || value === undefined || value === "") return "-";
    if (typeof value === "number" && !Number.isNaN(value)) {
      return value.toFixed(1);
    }
    if (typeof value === "string") {
      const trimmed = value.trim();
      if (!trimmed) return "-";
      if (trimmed.endsWith("%")) {
        const num = Number.parseFloat(trimmed.replace("%", ""));
        if (!Number.isNaN(num)) {
          return `${num.toFixed(1)}%`;
        }
      }
      return value;
    }
    return value;
  }

  const selected = useMemo(
    () => projects.find((p) => p.name === selectedProject),
    [projects, selectedProject]
  );

  const posthocFilteredRows = useMemo(() => {
    if (!posthocRows.length) return [];
    if (!reference) return posthocRows;
    const refNorm = normalizeReferenceName(reference);
    return posthocRows.filter((r) => normalizeReferenceName(r.Reference) === refNorm);
  }, [posthocRows, reference]);

  // Display order for the Step 1 sample list: float not-yet-run samples to the
  // top so newly added files are easy to spot in a large project, then the
  // in-flight/indeterminate ones, then finished samples. Misfits go dead last:
  // a folder with no usable reads (ignored, misfiled, or a download that never
  // landed) is never going to run, so it is not pending work and must not sit
  // above the samples that are. The backend returns samples alphabetically;
  // sort is stable so alphabetical order is preserved within each group.
  const step1StatusSorted = useMemo(() => {
    const rank = { not_started: 0, running: 1, unknown: 2, error: 3, complete: 4, sequence: 5, misfit: 6 };
    return [...step1Status].sort(
      (a, b) => (rank[a.status] ?? 5) - (rank[b.status] ?? 5)
    );
  }, [step1Status]);

  // VCFs in the comparison set called against a renamed copy of the project
  // reference: another file name, exactly the same contigs (backend
  // ref_contigs.py). They are compared as the project reference, and this
  // says so where the set is described — someone may not want that, and
  // needs to know before Build rather than find it in a tree.
  const renamedRefs = (step2RefAudit && !step2RefAudit.error && step2RefAudit.renamed) || [];
  const renamedNote = renamedRefs.length ? (
    <div className="note warning" style={{ fontSize: "0.85em" }}>
      {renamedRefs.map((r) => (
        <div key={r.reference}>
          <strong>Note:</strong> {r.count.toLocaleString()} VCF{r.count === 1 ? "" : "s"} in{" "}
          {vcfsFolderName || "vcf_database"} {r.count === 1 ? "was" : "were"} called against{" "}
          <strong>{r.reference}</strong>, a renamed copy of <strong>{step2RefAudit.project_reference}</strong>{" "}
          (every contig name and length is identical), so {r.count === 1 ? "it is" : "they are"} treated as{" "}
          {step2RefAudit.project_reference}. If that is not what you want, re-run those samples against{" "}
          {step2RefAudit.project_reference}, or exclude them from the comparison.
        </div>
      ))}
    </div>
  ) : null;

  const step1MisfitCount = useMemo(
    () => step1Status.filter((s) => s.status === "misfit").length,
    [step1Status]
  );

  const step1StatusFiltered = useMemo(() => {
    const q = step1SampleFilter.trim().toLowerCase();
    if (!q) return step1StatusSorted;
    return step1StatusSorted.filter((s) => nameMatches(s.sample || "", q));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step1StatusSorted, step1SampleFilter, projectNameAliases]);

  // --- Step 2 setup: sources, sample-name matching, run-time keep set --------

  // The reference databases that apply to this project, with their sample lists.
  // Display + tick state come from vcfDbFolders (toggled optimistically, so the
  // checkbox responds instantly); the sample lists come from step2/panels.
  const step2AvailablePanels = useMemo(() => {
    if (!importReference) return [];
    return vcfDbFolders
      .filter((f) => (f.reference || "") === importReference)
      .map((f) => ({
        ...f,
        enabled: f.enabled !== false,
        samples: step2PanelSamples[f.path] || [],
      }));
  }, [vcfDbFolders, importReference, step2PanelSamples]);

  // Every sample name currently sitting in step2/vcf_database.
  const step2SetSamples = useMemo(
    () => vcfSourceSamples.map((s) => s.sample),
    [vcfSourceSamples]
  );

  // "In the Project" = this project's own Step 1 samples. The manifest's
  // source_type is authoritative when present; step1Status covers VCFs copied
  // straight into vcf_database (or a manifest rebuilt at the destination), so
  // union both rather than trusting either alone.
  const step2ProjectSamples = useMemo(() => {
    const names = new Set(step1Status.map((s) => s.sample));
    vcfSourceSamples.forEach((s) => {
      if (s.source_type === "step1") names.add(s.sample);
    });
    return names;
  }, [step1Status, vcfSourceSamples]);

  // Samples in vcf_database that belong to this project (the intersection —
  // a Step 1 sample that was never collected can't be compared).
  const step2ProjectSamplesInSet = useMemo(
    () => step2SetSamples.filter((s) => step2ProjectSamples.has(s)),
    [step2SetSamples, step2ProjectSamples]
  );

  // Every sample name a reference database configured for this project's
  // reference holds — ticked or not, and whether or not it has been copied into
  // vcf_database yet. Needed because the manifest cannot answer this: its
  // source_type only distinguishes "step1" from "imported", so a curated panel
  // VCF, a hand-copied one and a Step 1 sample whose folder was later removed
  // all look identical there.
  const step2PanelSampleSet = useMemo(() => {
    const names = new Set();
    step2AvailablePanels.forEach((p) => (p.samples || []).forEach((s) => names.add(s)));
    return names;
  }, [step2AvailablePanels]);

  // VCFs sitting in vcf_database that no source can claim: not this project's
  // Step 1 samples, and not held by any configured reference database. Old
  // imports and hand-copied reference VCFs land here. The source tick boxes
  // cannot drop them — attributing them would be guesswork — so on the Build
  // tab they ride along in every run, which is what made a comparison of "185
  // samples, none of them mine" look inexplicable. Counted so the pane can say
  // so out loud instead of leaving it to be discovered in the results.
  const step2UnclaimedSamples = useMemo(
    () => unclaimedSamples(step2SetSamples, step2ProjectSamples, step2PanelSampleSet),
    [step2SetSamples, step2ProjectSamples, step2PanelSampleSet]
  );

  // Sample-name matching for the "compare a list" tab.
  //
  // ONE RULE: the part of a name that identifies the sample is everything LEFT
  // OF THE FIRST UNDERSCORE — the accession or lab ID. Whatever follows is a
  // label (source, host, lineage, "parsed_reads") and is ignored on BOTH sides.
  // So `ERR036186`, `ERR036186_parsed_reads` and `ERR036186_Malawi_human_L2` are
  // all the sample `ERR036186`.
  //
  // That is the rule stated in the pane, so it is the rule implemented here —
  // no extra heuristics that would make the matching behave differently from
  // what the user was told. Consequence, stated in the pane too: a leading ID
  // shared by several samples matches every one of them. All of them are kept
  // (the list is meant to be greedy) and the pane reports it as ambiguous so it
  // is never a silent surprise.
  //
  // Tiers, best match first:
  //   1 exact      — the names are identical.
  //   2 leading ID — same text left of the first underscore (4+ characters, so a
  //                  stray fragment can't sweep up the project).
  //   3 prefix     — for IDs with no underscore at all (dashed lab IDs), one
  //                  name is the other's prefix at a `-` or `.` boundary:
  //                  `13-1941` finds `13-1941-6-S4-L001`.
  // The reference metadata's answer for the names currently in the box:
  // {token: [other spellings]}. Fetched rather than computed, because the
  // mapping lives in the reference's *_metadata.xlsx and only the backend
  // reads it — see /api/projects/{p}/resolve-names for why the whole map is
  // not shipped instead.
  const [step2NameCounterparts, setStep2NameCounterparts] = useState({});
  const [step2NameSource, setStep2NameSource] = useState(null);

  useEffect(() => {
    if (step2Mode !== "list" || !selectedProject) return undefined;
    const tokens = listTokens(step2ListText);
    if (!tokens.length) {
      setStep2NameCounterparts({});
      return undefined;
    }
    // Debounced: this fires on every keystroke in a textarea people paste
    // hundreds of lines into.
    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        const res = await fetch(
          `${API_BASE}/api/projects/${encodeURIComponent(selectedProject)}/resolve-names`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ names: tokens }),
          }
        );
        if (!res.ok || cancelled) return;
        const data = await res.json();
        if (cancelled) return;
        setStep2NameCounterparts(data.counterparts || {});
        setStep2NameSource({
          file: data.metadata_file || "",
          rows: data.metadata_rows || 0,
          reference: data.reference || "",
        });
      } catch {
        // A cross-reference that cannot be fetched must not break the box:
        // matching falls back to the names as typed.
        if (!cancelled) setStep2NameCounterparts({});
      }
    }, 400);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [step2ListText, step2Mode, selectedProject]);

  // What is actually behind a listed reference file. A reference tree that
  // shares one curated master between references keeps these as symlinks, and
  // when the master is not mounted the file is there by name and absent by
  // content — which used to present as "View does nothing".
  function refFileFlags(name) {
    const f = refEditorFiles.find((x) => x.name === name);
    if (!f) return null;
    if (f.exists === false) {
      return (
        <span className="ref-editor-fileflag broken">
          {f.symlink_to
            ? <>broken link → {f.symlink_to}</>
            : <>missing on disk</>}
        </span>
      );
    }
    if (f.readable === false) {
      return <span className="ref-editor-fileflag broken">not readable by this account</span>;
    }
    if (f.symlink_to) {
      return <span className="ref-editor-fileflag">link → {f.symlink_to}</span>;
    }
    return null;
  }

  // Find a sample across the selected reference's spreadsheets. Debounced:
  // the box is typed into, and each query streams the define_filter (tens of
  // thousands of cells) the first time it is read.
  useEffect(() => {
    const q = refFindQuery.trim();
    if (!refEditorRef || q.length < 2) { setRefFindResult(null); return undefined; }
    let cancelled = false;
    setRefFindBusy(true);
    const timer = setTimeout(async () => {
      try {
        const res = await fetch(
          `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}`
          + `/find-sample?q=${encodeURIComponent(q)}`
        );
        if (cancelled) return;
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          setRefFindResult({ error: err.detail || `HTTP ${res.status}` });
          return;
        }
        setRefFindResult(await res.json());
      } catch (e) {
        if (!cancelled) setRefFindResult({ error: String(e) });
      } finally {
        if (!cancelled) setRefFindBusy(false);
      }
    }, 400);
    return () => { cancelled = true; clearTimeout(timer); setRefFindBusy(false); };
  }, [refFindQuery, refEditorRef]);

  const step2ListResolution = useMemo(
    () => resolveList(step2ListText, step2ProjectSamplesInSet, step2NameCounterparts),
    [step2ListText, step2ProjectSamplesInSet, step2NameCounterparts]
  );

  // What this run will actually compare, and what it leaves behind. The
  // arithmetic lives in step2Selection.js, where it can be tested against the
  // set shapes that produced the wrong answer in the field; this memo only
  // feeds it the current state.
  const step2RunSelection = useMemo(
    () => selectStep2Run({
      setSamples: step2SetSamples,
      projectSamples: step2ProjectSamples,
      projectSamplesInSet: step2ProjectSamplesInSet,
      panels: step2AvailablePanels,
      useVcfDb: step2UseVcfDb,
      mode: step2Mode,
      listKeep: step2ListResolution.keep,
      listIncludeDbs: step2ListIncludeDbs,
    }),
    [
      step2Mode, step2SetSamples, step2AvailablePanels, step2UseVcfDb,
      step2ProjectSamples, step2ProjectSamplesInSet, step2ListResolution, step2ListIncludeDbs,
    ]
  );

  // The remove list as vsnp3 applies it to this set. An entry can name the
  // VCF file (X_zc.vcf, X_zc) rather than the sample, and vsnp3 removes the
  // sample either way; the pane looked entries up by sample name, so those
  // samples read as compared while every run left them out. Every tier-A
  // question below asks these two, never the names as written.
  const step2BlockResolved = useMemo(
    () => resolveBlocklist(vcfSourceSamples, step2Blocklist, step2BlocklistWhere),
    [vcfSourceSamples, step2Blocklist, step2BlocklistWhere]
  );
  const step2Blocked = step2BlockResolved.blocked;
  const step2BlockedWhere = step2BlockResolved.where;

  // What vsnp3 will actually read: the selection above minus the three
  // exclusion tiers. Everything on screen counts THIS, never `keep` — `keep`
  // knows only about the source ticks, which is how a comparison the user had
  // narrowed to 25 samples still announced 8,607.
  const step2ComparisonSamples = useMemo(
    () => comparisonSamples(step2RunSelection.keep, {
      blocklist: step2Blocked,
      step1Excluded: step2QcExcluded,
      buildExcluded: step2BuildExcluded,
      panelAccessions: step2PanelAccessions,
    }),
    [step2RunSelection, step2Blocked, step2BuildExcluded, step2QcExcluded, step2PanelAccessions]
  );

  // VCFs Run copies in before it compares: the ticked reference databases'
  // samples that are not in vcf_database yet. There is no Build button, so
  // the pane counts them rather than leave them to appear only once Run starts.
  const step2PendingDbAdds = useMemo(() => {
    const wantDbs = step2Mode === "list" ? step2ListIncludeDbs : true;
    if (!wantDbs) return 0;
    const have = new Set(step2SetSamples);
    const add = new Set();
    step2AvailablePanels.forEach((p) => {
      if (!p.enabled) return;
      (p.samples || []).forEach((x) => { if (!have.has(x)) add.add(x); });
    });
    return add.size;
  }, [step2Mode, step2ListIncludeDbs, step2SetSamples, step2AvailablePanels]);

  // Samples carried by more than one file in vcf_database that this run would
  // compare. The backend flags these per row; choosing between two files would
  // decide the science by directory order, so dispatch refuses them — but only
  // the ones it stages. A duplicate the user has ticked out (or that any tier
  // excludes) never reaches vsnp3, so it must not hold the Run button.
  const step2AmbiguousSamples = useMemo(() => {
    const compared = new Set(step2ComparisonSamples);
    return [...new Set(vcfSourceSamples
      .filter((s) => s.ambiguous && compared.has(s.sample))
      .map((s) => s.sample))];
  }, [vcfSourceSamples, step2ComparisonSamples]);

  // Unclaimed VCFs that this run actually compares. The raw unclaimed set is
  // not the right number to put on screen: once the user acts on the warning
  // and ticks them out (Exclude is a tick), an exclusion tier drops them, and a
  // note still saying "compared regardless" would be telling them their fix
  // did not work.
  const step2UnclaimedSet = useMemo(() => new Set(step2UnclaimedSamples), [step2UnclaimedSamples]);
  const step2UnclaimedInRun = useMemo(
    () => step2ComparisonSamples.filter((s) => step2UnclaimedSet.has(s)),
    [step2UnclaimedSet, step2ComparisonSamples]
  );

  // Every unclaimed sample the ticks keep, compared or not. The list under the
  // warning shows these rather than only the compared ones, so a sample ticked
  // out there stays on screen to be put back.
  const step2UnclaimedInSelection = useMemo(
    () => [...step2RunSelection.keep].filter((s) => step2UnclaimedSet.has(s)),
    [step2UnclaimedSet, step2RunSelection]
  );
  // ...and their rows (one per file) for that list.
  const step2UnclaimedRows = useMemo(() => {
    const inSel = new Set(step2UnclaimedInSelection);
    return vcfSourceSamples.filter((s) => inSel.has(s.sample));
  }, [step2UnclaimedInSelection, vcfSourceSamples]);

  // "500 excluded" said nothing about why. Each held-back sample, counted once
  // under the tier that decides it.
  const step2ExclusionReasons = useMemo(
    () => exclusionReasons(step2RunSelection.keep, {
      blocklist: step2Blocked,
      step1Excluded: step2QcExcluded,
      buildExcluded: step2BuildExcluded,
      panelAccessions: step2PanelAccessions,
    }),
    [step2RunSelection, step2Blocked, step2BuildExcluded, step2QcExcluded, step2PanelAccessions]
  );

  // Groups for the rows, when shown and for this project.
  const sampleGroupsByFile = (sampleGroupsOn && sampleGroups && sampleGroups.available
    && sampleGroups.project === selectedProject) ? (sampleGroups.groups || {}) : null;
  const groupNamesLower = useMemo(
    () => new Set(((sampleGroups && sampleGroups.group_names) || []).map((g) => String(g).toLowerCase())),
    [sampleGroups]
  );

  // A filter matches a group by name (see groupFilterMatch). `q` is already
  // lower-cased by the caller.
  function groupMatches(filename, q) {
    return groupFilterMatch(sampleGroupsByFile && sampleGroupsByFile[filename], groupNamesLower, q);
  }

  // Another project's rows are other rows.
  useEffect(() => { setStep2OpenRows(new Set()); }, [selectedProject]);

  // The expanded list: Esc puts it back, the page behind it stays still, and
  // it goes when the list is hidden. Only while the list is really on screen:
  // a project that vanished under it (loadAll deselects it) must not leave the
  // page locked with nothing drawn.
  const step2ListExpandedShown = step2ListExpanded && vcfSourceOpen && vcfSourceSamples.length > 0
    && Boolean(selectedProject);
  useEffect(() => {
    if (!step2ListExpandedShown) return undefined;
    const onKey = (e) => { if (e.key === "Escape") setStep2ListExpanded(false); };
    window.addEventListener("keydown", onKey);
    const body = document.body;
    const before = body.style.overflow;
    body.style.overflow = "hidden";
    return () => { window.removeEventListener("keydown", onKey); body.style.overflow = before; };
  }, [step2ListExpandedShown]);
  useEffect(() => { setStep2ListExpanded(false); }, [selectedProject]);

  // The expanded pane: Esc puts it back, the page behind it stays still. Only
  // while its row is on the page — Hide on the row must not leave the page
  // locked with nothing drawn. The pane keeps its place in the DOM (its
  // state, scroll positions and inputs survive); only its box moves.
  const expandedPaneShown = Boolean(expandedPane) && (
    expandedPane === "projects" || expandedPane === "inputs" ? showRowProjects
      : expandedPane === "step1" || expandedPane === "step1-results" ? showRowStep1
        : expandedPane === "step2" || expandedPane === "step2-results" ? showRowStep2 : false);
  useEffect(() => {
    if (!expandedPaneShown) return undefined;
    const onKey = (e) => {
      // A dialog open over the pane takes Esc first.
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (document.querySelector(".modal-backdrop")) return;
      setExpandedPane("");
    };
    window.addEventListener("keydown", onKey);
    const body = document.body;
    const before = body.style.overflow;
    body.style.overflow = "hidden";
    return () => { window.removeEventListener("keydown", onKey); body.style.overflow = before; };
  }, [expandedPaneShown]);
  useEffect(() => { if (expandedPane && !expandedPaneShown) setExpandedPane(""); }, [expandedPane, expandedPaneShown]);
  const paneClass = (base, id) => (expandedPane === id && expandedPaneShown ? `${base} is-expanded` : base);

  // A Reference Editor card expanded: Esc puts it back (an edit box takes Esc
  // first), the page behind stays still, and it goes when the editor is
  // hidden or has no reference.
  const refCardShown = Boolean(refCardExpanded) && showRowRefEditor && Boolean(refEditorRef);
  useEffect(() => {
    if (!refCardShown) return undefined;
    const onKey = (e) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (document.querySelector(".modal-backdrop")) return;
      setRefCardExpanded("");
    };
    window.addEventListener("keydown", onKey);
    const body = document.body;
    const before = body.style.overflow;
    body.style.overflow = "hidden";
    return () => { window.removeEventListener("keydown", onKey); body.style.overflow = before; };
  }, [refCardShown]);
  useEffect(() => { if (refCardExpanded && !refCardShown) setRefCardExpanded(""); }, [refCardExpanded, refCardShown]);
  const refCardClass = (id) => (refCardExpanded === id && refCardShown ? "ref-editor-card is-expanded" : "ref-editor-card");
  const refCardHead = (id, title, what) => (
    <div className="ref-editor-head">
      <h3>{title}</h3>
      <PaneExpandButton
        expanded={refCardExpanded === id && refCardShown}
        onToggle={() => setRefCardExpanded((x) => (x === id ? "" : id))}
        what={what}
      />
    </div>
  );
  const paneExpand = (id, what) => (
    <PaneExpandButton
      expanded={expandedPane === id && expandedPaneShown}
      onToggle={() => setExpandedPane((x) => (x === id ? "" : id))}
      what={what}
    />
  );

  useEffect(() => {
    // Unticked, nothing is awaited, so the next tick counts from 0s.
    if (!sampleGroupsOn || !selectedProject) { setSampleGroupsWait(null); return undefined; }
    // Claimed now, not when the request goes out: a load still asking for an
    // older setting stops, and can no longer end this wait. The wait starts
    // now too, so the counter is there on the click; a change mid-wait
    // carries the same wait on.
    const gen = ++sampleGroupsGenRef.current;
    setSampleGroupsWait((w) => (w && w.project === selectedProject ? w : { project: selectedProject, since: Date.now() }));
    // A beat after the list lands, so a project switch's own requests reach
    // shared storage first.
    const t = setTimeout(() => { loadSampleGroups(gen); }, 600);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sampleGroupsOn, selectedProject, vcfSourceSamples, s2QualThreshold, s2MqThreshold, s2NoFilters, s2HashGroups]);

  const sampleGroupsSince = sampleGroupsOn && sampleGroupsWait && sampleGroupsWait.project === selectedProject
    ? sampleGroupsWait.since : 0;
  const sampleGroupsStatus = (() => {
    if (!sampleGroupsOn) return "the defining-SNP groups each sample falls into, for filtering";
    const g = sampleGroups && sampleGroups.project === selectedProject ? sampleGroups : null;
    // The standard counter, for as long as the groups are awaited.
    const counter = sampleGroupsSince ? <> <Elapsed since={sampleGroupsSince} /></> : null;
    if (g && g.available && g.pending) {
      const done = `${(g.total - g.pending).toLocaleString()} of ${g.total.toLocaleString()}`;
      // Every round the pane asks has gone by: say it stopped, not "…".
      if (!counter) return `Read ${done} VCFs for groups, then stopped asking. Untick and tick Show groups to read the rest.`;
      return <>Reading VCFs for groups: {done}…{counter} (once only; later looks are quick)</>;
    }
    // Nothing newer to show yet: the first look, or one after a change (the
    // rows keep the last look's groups until it lands).
    if (counter) return <>{g ? "Updating groups…" : "Reading VCFs for groups…"}{counter}</>;
    if (!g) return "";
    if (!g.available) return `Groups unavailable: ${g.reason || "unknown reason"}.`;
    const found = new Set();
    Object.values(g.groups || {}).forEach((gs) => gs.forEach((x) => found.add(x)));
    const file = String(g.define_filter || "").split("/").pop();
    return `${found.size} group${found.size === 1 ? "" : "s"} among these samples, from ${file}`
      + ` at QUAL > ${s2QualThreshold}, MQ ≥ ${s2MqThreshold}${s2NoFilters ? ", filters off" : ""}`
      + `${g.unreadable ? ` · ${g.unreadable} VCF${g.unreadable === 1 ? "" : "s"} could not be read` : ""}.`
      + " Density filtering, when on, can still change a run's groups.";
  })();

  // Which workbook holds back each sample the ticks would otherwise compare —
  // above all, the ones only a copy of the list outside the reference's own
  // folder holds back, which nobody finds by opening the reference's list.
  const step2BlockSummary = useMemo(
    () => blocklistSummary(step2RunSelection.keep, step2BlockedWhere, step2BlocklistSources),
    [step2RunSelection, step2BlockedWhere, step2BlocklistSources]
  );

  // Why Step 2 cannot run, as one string — so the button, its tooltip and the
  // note under it can never disagree, and a disabled Run always says what is
  // wrong. It used to be an unnamed boolean expression on the button, which
  // meant a veto with no on-screen cause: the mixed-reference case in
  // particular was invisible, because the note explaining it renders only in
  // the Step 1 branch that a project-level reference replaces. Empty string =
  // nothing blocking. First reason wins.
  // What the sample list is still reading, and what failed, for this project.
  const step2Load = step2ListLoad && step2ListLoad.project === selectedProject ? step2ListLoad : null;
  // "list" is the whole cascade (loadVcfSourceSamples), held only so the
  // counter keeps its start; it is never a thing the list names.
  const step2LoadPending = step2Load ? Object.keys(step2Load.pending).filter((k) => k !== "list") : [];
  const step2LoadFailed = step2Load ? step2Load.failed : {};
  // The requests whose answers decide what a run compares. The metadata names
  // are only labels, so a run need not wait for them.
  const step2RunLoadKeys = ["samples", "remove", "step1", "ticked", "panelAcc", "panels"];
  // A tick saves the whole set of ticks, so none may be made before the saved
  // ones have arrived: one made against an empty set would overwrite them.
  const step2TicksReady = Boolean(step2Load && step2Load.done && step2Load.done.ticked
    && !step2LoadPending.includes("ticked") && !step2LoadFailed.ticked);
  // What the sample list is waiting for, with the standard counter, and what
  // it could not read, with a way to ask again. Shown in the list's header
  // when it is open, and under its button when it is not, so a failure is
  // never hidden behind a closed list (or a listing that never arrived).
  const step2LoadFailedKeys = Object.keys(step2LoadFailed);
  const step2RereadHere = step2Reread && step2Reread.project === selectedProject ? step2Reread : null;
  const step2RereadBusy = Boolean(step2RereadHere && step2RereadHere.since);
  // What a Refresh found, said even when it found nothing: one more file among
  // thousands does not show in the total, and no change looks like no answer.
  const step2RereadLine = (() => {
    if (!step2RereadHere || step2RereadBusy) return null;
    const { at, added, gone } = step2RereadHere;
    const names = (files) => files.slice(0, 3).join(", ")
      + (files.length > 3 ? ` and ${(files.length - 3).toLocaleString()} more` : "");
    return (
      <div className="s2-list-fact" role="status" data-testid="step2-reread">
        Folder read again at {at}:{" "}
        {!added.length && !gone.length ? "no VCF added or removed since the last read." : null}
        {added.length ? <><strong>{added.length.toLocaleString()} new</strong> ({names(added)}){gone.length ? "; " : "."}</> : null}
        {gone.length ? <><strong>{gone.length.toLocaleString()} no longer there</strong> ({names(gone)}).</> : null}
      </div>
    );
  })();
  const step2RefreshButton = (
    <button
      type="button"
      className="ghost action s2-refresh"
      onClick={refreshStep2List}
      disabled={!selectedProject || step2RereadBusy}
      aria-busy={step2RereadBusy ? "true" : undefined}
      title={`Read the ${vcfsFolderName || "vcf_database"} folder again: picks up VCFs copied in, or deleted, outside this page`}
    >
      {step2RereadBusy ? (<>Refreshing… <Elapsed since={step2RereadHere.since} /></>) : "Refresh"}
    </button>
  );
  const step2ListStatusLines = (
    <>
      {step2RereadLine}
      {step2LoadPending.length > 0 ? (
        <div className="s2-list-fact">
          Still reading {joinWords(step2LoadPending.map((k) => STEP2_LOAD_LABELS[k] || k))}…{" "}
          <Elapsed since={step2Load.since} />
          {step2LoadPending.some((k) => k !== "names")
            ? " The marks and counts below can still change."
            : ""}
        </div>
      ) : null}
      {step2LoadFailedKeys.length > 0 ? (
        <div className="s2-list-fact is-failed">
          Could not read {joinWords(step2LoadFailedKeys.map((k) => STEP2_LOAD_LABELS[k] || k))}{" "}
          ({step2LoadFailed[step2LoadFailedKeys[0]]}).{" "}
          {step2LoadFailed.remove ? "Samples on the remove list are not marked, so the counts may be too high. " : ""}
          {step2LoadFailed.names ? "Samples show without their metadata names. " : ""}
          {step2LoadFailed.ticked ? "Ticks can be made again once the saved ones are read. " : ""}
          {step2LoadFailedKeys.some((k) => step2RunLoadKeys.includes(k)) ? "Run waits until it is read. " : ""}
          <button type="button" className="ghost action s2-retry" onClick={() => loadVcfSourceSamples()}>
            Try again
          </button>
        </div>
      ) : null}
      {step2BlocklistClosed.length > 0 ? (
        <div className="s2-list-fact" data-testid="step2-remove-closed">
          Your account cannot open{" "}
          {step2BlocklistClosed.map((p, i) => (
            <React.Fragment key={p}>{i ? ", " : ""}<code style={{wordBreak:"break-all"}}>{p}</code></React.Fragment>
          ))}
          , so any remove list there is not applied. To have it applied, ask whoever looks after that folder to let you read it.
        </div>
      ) : null}
    </>
  );

  // FMDV mode: a whole-genome comparison is the chosen lineage reference's
  // samples, and that has to hold however the project got here. Choosing the
  // reference in box 0 unticks every sample on another reference, once. A
  // sample that reached Step 1 afterwards, or a project whose choice was made
  // elsewhere, was still ticked, so Build put it in the set and Run was
  // refused with "called against a different reference — fix them in Reference
  // check", where the only fixes on offer were to re-run the sample against
  // the wrong lineage or remove it from the project. Other-reference samples
  // are kept unticked for as long as a reference is chosen.
  const fmdvCompareRef = fmdvOn ? (fmdvInfo?.step2_reference || "") : "";
  useEffect(() => {
    if (!fmdvCompareRef || !step2TicksReady) return undefined;
    const byRef = refLock.samples_by_reference || {};
    if (!byRef[fmdvCompareRef]) return undefined;
    const stray = Object.entries(byRef).filter(([r]) => r !== fmdvCompareRef)
      .flatMap(([, ss]) => ss).filter((s) => !step2BuildExcluded[s]);
    if (!stray.length) return undefined;
    setStep2BuildExcludedMany(stray, true);
    const t = setTimeout(() => loadStep2ReferenceAudit(), 1200);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fmdvCompareRef, refLock, step2TicksReady, step2BuildExcluded]);

  const step2RunBlock = useMemo(() => {
    if (!selectedProject) return "Select a project first.";
    if (!settingsReady) return "Set the vSNP3 path and Projects root in Settings first.";
    if (!reference && !projectReference) {
      // An FMDV project has no single reference: its samples sit on several
      // lineage references and the one to compare on is chosen per run, in
      // box 0. "Choose one in the Projects panel" sent people to a control
      // that is not how this mode works (Ames HPC, 2026-11-20).
      if (fmdvOn) {
        return "Choose the lineage to compare on first: box 0, “Compare on reference”, at the top of the Genome SNPs: this project tab.";
      }
      // There is no control in the Projects panel to set one after creation:
      // Step 1 records the reference chosen under Reference when it runs.
      return "This project has no reference yet. Choose one under Reference in Step 1 and run Step 1: that records it.";
    }
    const inSet = step2VcfCount > 0 || Boolean(selected && selected.step2_vcfs > 0);
    // Run gathers the set itself, so an empty folder holds Run back only when
    // there is nothing to gather either.
    const canGather = step2PendingDbAdds > 0
      || ((step2Mode === "list" || step2UseVcfDb) && step1Status.some((x) => x.status === "complete"));
    if (!inSet && !canGather) {
      return "Nothing to compare yet: run Step 1 first, or tick a reference database in box 2 that holds VCFs for this reference.";
    }
    // A run sends what the list holds, and the list's Step 1 exclusions REPLACE
    // the stored ones: a Run clicked before they arrived, or after they failed,
    // compared samples the list would have shown as held back.
    // A failure first: it is the one that needs doing something about.
    const failed = step2RunLoadKeys.filter((k) => step2LoadFailed[k]);
    if (failed.length) {
      return `Could not read ${joinWords(failed.map((k) => STEP2_LOAD_LABELS[k]))} `
        + `(${step2LoadFailed[failed[0]]}). Press Try again in the sample list below, or reload the page.`;
    }
    const waiting = step2RunLoadKeys.filter((k) => step2LoadPending.includes(k));
    if (waiting.length) {
      return `Still reading ${joinWords(waiting.map((k) => STEP2_LOAD_LABELS[k]))}; `
        + "Run waits so that it compares what the sample list shows.";
    }
    if (step2VcfCount > 0 && step2RunSelection.keep.size === 0 && step2PendingDbAdds === 0) {
      return step2Mode === "list"
        ? "None of the pasted sample names matched a sample in the comparison set."
        : "No source is ticked, so this run would compare nothing — tick this project's samples (box 1) and/or a reference database (box 2).";
    }
    // Two files claiming one sample hold different calls, and nothing here can
    // say which is meant — the classic case is an edited VCF landing beside the
    // original it was meant to replace. Dispatch refuses; surface it here so
    // the veto arrives before the click, naming the samples to fix.
    if (step2AmbiguousSamples.length > 0) {
      const shown = step2AmbiguousSamples.slice(0, 3).join(", ");
      const more = step2AmbiguousSamples.length > 3 ? `, +${step2AmbiguousSamples.length - 3} more` : "";
      return `${step2AmbiguousSamples.length} sample${step2AmbiguousSamples.length === 1 ? " has" : "s have"} two VCFs in `
        + `${vcfsFolderName || "vcf_database"} (${shown}${more}) — they hold different calls, so remove the one you do not want, or tick the sample to leave it out of this run.`;
    }
    // Sources are ticked but every sample they name is excluded (Step 1 Results,
    // the build list, or the reference blocklist). vsnp3 would be handed an
    // empty -wd, so say which stack of ticks is cancelling the other.
    if (step2VcfCount > 0 && step2ComparisonSamples.length === 0 && step2PendingDbAdds === 0) {
      return "Every sample this run would compare is excluded — clear some exclusions in Step 1 Results or in the sample list below.";
    }
    // A mixed set is not a warning, it is a wrong answer: VCFs called against
    // different references carry different coordinates, and a matrix built
    // across them is meaningless rather than merely imperfect. An audit that
    // could not run (`error`) is NOT a veto — see loadStep2ReferenceAudit.
    // FMDV mode: samples legitimately sit on several lineage references, and
    // the question is whether THIS run's samples share one. When every sample
    // the run would compare is on the chosen comparison reference, the set's
    // other references are not a veto.
    const fmdvRunOnOneRef = fmdvOn && fmdvInfo?.step2_reference
      && step2ComparisonSamples.length > 0
      && (() => {
        const onRef = new Set((refLock.samples_by_reference || {})[fmdvInfo.step2_reference] || []);
        return step2ComparisonSamples.every((s) => onRef.has(typeof s === "string" ? s : s.sample));
      })();
    if (step2RefAudit && step2RefAudit.mixed && !fmdvRunOnOneRef) {
      const n = (step2RefAudit.recoverable || []).length
        + (step2RefAudit.removable || []).length
        + (step2RefAudit.orphans || []).length;
      // No offenders but still mixed means we could not say WHICH VCFs are the
      // wrong ones — the project has no reference recorded to compare against.
      if (!n) {
        return "The comparison set holds more than one reference — see Reference check below.";
      }
      return `${n} VCF${n === 1 ? "" : "s"} in the comparison set ${n === 1 ? "was" : "were"} `
        + `called against a different reference — fix them in Reference check below.`;
    }
    if (step2RefAudit === null && step2RefAuditBusy) {
      return "Checking which references the comparison set was called against\u2026";
    }
    return "";
  }, [
    selectedProject, settingsReady, reference, projectReference, selected,
    step2VcfCount, step2RunSelection, step2ComparisonSamples, step2Mode,
    step2RefAudit, step2RefAuditBusy, step2AmbiguousSamples, vcfsFolderName, step2Load,
      fmdvOn, fmdvInfo, refLock, step2PendingDbAdds, step2UseVcfDb, step1Status,
  ]);

  // The samples the browse list hides: physically in vcf_database, but left out
  // of this run because the source they came from is unticked. Build tab only —
  // on the List tab the resolution panel already spells out what matched, and
  // the browse list stays a plain inventory of the folder.
  const step2LeftOutSet = useMemo(
    () => new Set(step2RunSelection.leaveOut),
    [step2RunSelection]
  );

  // "Files in download" shows only samples not yet run in Step 1 and not in
  // Quarantine — once a sample is run its reads are copied into step1/ (and a
  // quarantined sample's reads are moved out of download/), so it no longer
  // needs to clutter this "still to process" list.
  // Split every downloaded sample into shown (still to process) vs hidden, and
  // for hidden, why: already run in Step 1 vs in Quarantine. Downloads land the
  // reads regardless of prior state, so without this the panel silently drops a
  // just-downloaded sample and the count looks wrong (see the footnote below).
  const { shownDownloadGroups, hiddenRunGroups, hiddenQuarantinedGroups } = useMemo(() => {
    const shown = [];
    const hiddenRun = [];
    const hiddenQuarantined = [];
    for (const g of groupPairedFiles(inputs.files || [])) {
      if (isSampleRunInStep1(g.sample)) hiddenRun.push(g);
      else if (quarantine.some((q) => q.sample === g.sample)) hiddenQuarantined.push(g);
      else shown.push(g);
    }
    return {
      shownDownloadGroups: shown,
      hiddenRunGroups: hiddenRun,
      hiddenQuarantinedGroups: hiddenQuarantined,
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inputs, step1Status, quarantine]);
  const shownDownloadBytes = shownDownloadGroups.reduce((n, g) => n + (g.totalSize || 0), 0);

  // Auto-default the "All VCF table (-a)" option from the build size: on for a
  // small set (<=100 VCFs in the comparison), off for a large one (the -a table
  // gets unwieldy / slow at scale). Only until the user toggles it themselves.
  useEffect(() => {
    if (s2AllVcfTouched.current) return;
    setS2AllVcf(step2ComparisonCount > 0 && step2ComparisonCount <= 100);
  }, [step2ComparisonCount]);

  // The post-hoc table can mix samples from several projects; make sure each
  // referenced project's Kraken dir list is cached so its rows can show a
  // Krona button. Only fetches projects we haven't loaded yet.
  useEffect(() => {
    const projs = new Set(posthocFilteredRows.map((r) => r._project).filter(Boolean));
    projs.forEach((p) => {
      if (!(p in krakenDirsByProject)) loadProjectKrakenDirs(p);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [posthocFilteredRows]);

  async function pickPath(kind, title, currentValue, onPick) {
    if (!window?.vsnp?.selectPath) return;
    const picked = await window.vsnp.selectPath({
      kind,
      title,
      defaultPath: currentValue || undefined
    });
    if (picked) onPick(picked);
  }

  async function pickMultiPaths(kind, title, onPick) {
    if (!window?.vsnp?.selectPath) return;
    const picked = await window.vsnp.selectPath({
      kind,
      title,
      multiSelect: true
    });
    if (picked && Array.isArray(picked) && picked.length) onPick(picked);
  }

  // Item 2: Reference path management. Every registry read/mutation applies
  // the SAME full payload (paths + location stats + deduped references), so
  // the location rows and every reference dropdown move together — a removed
  // location can never leave a stale dropdown behind.
  function _applyRefPathsPayload(data) {
    if (data.references) setReferences(data.references);
    _applyRefPathsState(data);
  }

  function _applyRefPathsState(data) {
    setRefPaths(data.paths || []);
    setRefLocations(data.locations || []);
    setRefAddTo(data.add_to === "personal" ? "personal" : "site");
    setRefSiteReason((data.site && data.site.reason) || "");
    setRefListNotes(data.notes || []);
    setRefSiteFix(data.site_fix || null);
    setRefStoredIn(data.stored_in || null);
    setRefMovedNote(data.moved_note || "");
    setRefPathsLoadError("");
  }

  // A list that could not be read is not an empty list: clear the rows and
  // keep the reason, so the panel shows that instead of "none configured".
  function _applyRefPathsLoadError(detail) {
    setRefPaths([]);
    setRefLocations([]);
    setRefListNotes([]);
    setRefSiteFix(null);
    setRefStoredIn(null);
    setRefPathsLoadError(detail);
  }

  async function _refPathsLoadErrorFrom(res) {
    const err = await res.json().catch(() => ({}));
    return err.detail || `Could not read the reference locations (HTTP ${res.status})`;
  }

  async function loadRefPaths() {
    const res = await fetch(`${API_BASE}/api/references/paths`);
    if (res.ok) _applyRefPathsPayload(await res.json());
    else _applyRefPathsLoadError(await _refPathsLoadErrorFrom(res));
  }

  // A 403 is the filesystem refusing this account a change only the site list
  // could make (removing a site location). Re-read the lists, so the rows show
  // what can be removed, and say why.
  async function _refPathChangeFailed(res, fallback) {
    const err = await res.json().catch(() => ({}));
    const detail = err.detail || `${fallback} (HTTP ${res.status})`;
    if (res.status === 403) await loadRefPaths();
    askOnPage({ title: "Reference location not changed", message: detail, notice: true });
  }

  async function addRefPath(dirPath) {
    const res = await fetch(`${API_BASE}/api/references/paths`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: dirPath })
    });
    if (res.ok) {
      const data = await res.json();
      _applyRefPathsPayload(data);
      setRefActionNote(data.note || "");
      return true;
    }
    await _refPathChangeFailed(res, "Could not add reference location");
    return false;
  }

  async function removeRefPath(dirPath) {
    const res = await fetch(`${API_BASE}/api/references/paths`, {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: dirPath })
    });
    if (res.ok) {
      const data = await res.json();
      _applyRefPathsPayload(data);
      setRefActionNote(data.note || "");
    } else {
      await _refPathChangeFailed(res, "Could not remove reference location");
    }
  }

  // VCF DB folder management
  async function loadVcfDbFolders() {
    const res = await fetch(`${API_BASE}/api/vcf-db-folders`);
    if (res.ok) {
      const data = await res.json();
      setVcfDbFolders(data || []);
    }
  }

  async function addVcfDbFolder(path, reference) {
    if (!reference) {
      askOnPage({ notice: true, message: "Select a reference before adding a custom VCF folder — VCFs are reference-dependent." });
      return;
    }
    try {
      const res = await fetch(`${API_BASE}/api/vcf-db-folders`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "add", path, reference })
      });
      if (res.ok) {
        const data = await res.json();
        setVcfDbFolders(data || []);
      } else {
        const err = await res.json().catch(() => ({}));
        askOnPage({ notice: true, message: `Failed to add VCF folder: ${err.detail || res.statusText}` });
      }
    } catch (e) {
      askOnPage({ notice: true, message: `Cannot reach backend to add VCF folder. Is the backend running?\n\n${e.message}` });
    }
  }

  async function removeVcfDbFolder(path) {
    const res = await fetch(`${API_BASE}/api/vcf-db-folders`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "remove", path })
    });
    if (res.ok) {
      const data = await res.json();
      setVcfDbFolders(data || []);
    }
  }

  async function toggleVcfDbFolder(path) {
    const res = await fetch(`${API_BASE}/api/vcf-db-folders`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "toggle", path })
    });
    if (res.ok) {
      const data = await res.json();
      setVcfDbFolders(data || []);
    }
  }

  // Item 3: Genome download
  async function downloadGenome() {
    if (!genomeAccession.trim() || !genomeOutputDir.trim()) {
      setGenomeDownloadStatus("Accession and output directory are required.");
      return;
    }
    const finalDir = genomeOutputDir.trim();
    const finalDisplayName = genomeDisplayName.trim();
    setGenomeDownloadStatus("Starting download...");
    const res = await fetch(`${API_BASE}/api/references/download`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        accession: genomeAccession.trim(),
        output_dir: finalDir,
        display_name: finalDisplayName || null,
      })
    });
    if (!res.ok) {
      const data = await res.json();
      setGenomeDownloadStatus(`Error: ${data.detail || "Download failed"}`);
      return;
    }
    const data = await res.json();
    setGenomeJobId(data.job_id);
    setGenomeDownloadStatus(`Downloading ${data.accession}...`);
    setJobId(data.job_id);
    // The output folder became a reference location; on the personal list when
    // this account cannot write the site list, which the note says.
    if (data.note) setRefActionNote(data.note);
    loadRefPaths();
  }

  // Item 6: Reference Editor
  // Show one reference in the editor: its spreadsheets and metadata, with the
  // metadata form cleared. Both the dropdown and the project-follow use this.
  function selectRefEditorRef(refName) {
    setRefEditorRef(refName);
    setMetaStatus("");
    setMetaSingleOrig("");
    setMetaSingleDisplay("");
    setMetaBulkText("");
    loadRefEditorFiles(refName);
    loadMetadata(refName);
  }

  // From anywhere on the page to the Reference Editor, open on one reference.
  function openRefEditorOn(refName) {
    if (!refName) return;
    setShowRowRefEditor(true);
    if (refName !== refEditorRef) selectRefEditorRef(refName);
    setTimeout(() => {
      const el = document.getElementById("reference-editor");
      if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 0);
  }

  async function loadRefEditorFiles(refName) {
    if (!refName) {
      setRefEditorFiles([]);
      setRefEditorPath("");
      setRefEditorWritable(true);
      return;
    }
    const res = await fetch(`${API_BASE}/api/references/${encodeURIComponent(refName)}/files`);
    if (res.ok) {
      const data = await res.json();
      setRefEditorFiles(data.files || []);
      setRefEditorPath(data.ref_path || "");
      setRefEditorWritable(data.ref_dir_writable !== false);
    }
    // Waited for, so a caller that re-reads after an edit can say "done" only
    // once the lists on screen are the file as it now is.
    await Promise.all([loadRemoveEntries(refName), loadDfGroups(refName)]);
  }

  // The groups the define_filter holds, for the "filter positions" picker.
  async function loadDfGroups(refName) {
    if (!refName) { setDfGroups(null); return; }
    try {
      const res = await fetch(`${API_BASE}/api/references/${encodeURIComponent(refName)}/define-filter/groups`);
      const data = res.ok ? await res.json() : { available: false, reason: `could not list groups (${res.status})` };
      setDfGroups(data);
      // A group picked on another reference may not exist on this one.
      setDfFilterGroup((cur) => (cur && cur !== DF_ALL && !(data.groups || []).some((g) => g.name === cur)) ? "" : cur);
    } catch {
      setDfGroups({ available: false, reason: "could not list groups" });
    }
  }

  // `quiet`: a re-read after an edit keeps the list on screen (its filter,
  // ticks and scroll) instead of swapping it for "Loading…".
  async function loadMetadata(refName, { quiet = false } = {}) {
    if (!refName) { setMetaRows([]); setMetaFilename(null); setMetaExists(false); return; }
    if (!quiet) setMetaLoading(true);
    try {
      const res = await fetch(`${API_BASE}/api/references/${encodeURIComponent(refName)}/metadata`);
      if (res.ok) {
        const data = await res.json();
        setMetaRows(data.rows || []);
        setMetaFilename(data.filename || null);
        setMetaExists(data.exists || false);
      }
    } finally {
      setMetaLoading(false);
    }
  }

  async function addMetadataRows(rows) {
    if (!refEditorRef || !rows.length) return;
    setMetaStatus("Saving…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/metadata/add-rows`,
      { rows }
    );
    if (!res) { setMetaStatus(`Cancelled — ${CANCEL_NOTE}`); return; }
    if (res.ok) {
      const data = await res.json();
      // Say that the rest of the sheet was left alone, and where the previous
      // copy went: this file is shared, and a lab's own note columns sit to
      // the right of the two the editor writes.
      const kept = data.archived_old
        ? ` — other columns untouched; previous copy archived in .history/`
        : "";
      const shared = data.master
        ? ` — written to the shared file ${data.master}` +
          ((data.also_used_by || []).length
            ? `, also used by ${data.also_used_by.join(", ")}` : "")
        : "";
      setMetaStatus(`Saved — ${data.added} added, ${data.updated} updated (${data.rows_total} total)${kept}${shared}`);
      await loadMetadata(refEditorRef, { quiet: true });
    } else {
      const err = await res.json().catch(() => ({}));
      setMetaStatus(`Error: ${err.detail || res.status}`);
    }
  }

  // Add a defining-SNP group (group name + one or more chrom:pos positions)
  // permanently to the reference's *_define_filter.xlsx. Prompts for a
  // rationale (audited + the prior file archived, like Replace).
  async function addDefineFilterGroup() {
    if (!refEditorRef) return;
    const group = dfGroupName.trim();
    const positions = dfPositions
      .split(/[\s,;]+/)
      .map((p) => p.trim())
      .filter(Boolean);
    if (!group) { setDfStatus("Enter a group name."); return; }
    if (!positions.length) { setDfStatus("Enter at least one position (chrom:position)."); return; }
    const rationale = await askOnPage({
      title: "Add defining SNP group",
      message: `Add group "${group}" with ${positions.length} position(s) to the define_filter file?`,
      rationale: true, okLabel: "Add group",
    });
    if (!rationale || !rationale.trim()) { setDfStatus("Cancelled — nothing was added."); return; }
    setDfStatus("Saving…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/define-filter/add-group`,
      { group, positions, rationale: rationale.trim() }
    );
    if (!res) { setDfStatus(`Cancelled — ${CANCEL_NOTE}`); return; }
    if (res.ok) {
      const data = await res.json();
      setDfStatus(`Added group "${data.group}" with ${data.added} position(s): ${(data.positions || []).join(", ")}`);
      setDfGroupName("");
      setDfPositions("");
      await loadRefEditorFiles(refEditorRef);
    } else {
      const err = await res.json().catch(() => ({}));
      setDfStatus(`Error: ${err.detail || res.status}`);
    }
  }

  // Add filter positions under one group (or every group) of the
  // define_filter: vsnp3 leaves them out of that group's SNP table on the
  // next Step 2 run. Audited + archived like every other edit here.
  const DF_ALL = "\u0001all";
  async function addFilterPositions() {
    if (!refEditorRef || !dfFilterGroup) return;
    const allGroups = dfFilterGroup === DF_ALL;
    const label = allGroups ? `every group (${(dfGroups && dfGroups.all && dfGroups.all.name) || "All"})` : dfFilterGroup;
    const positions = dfFilterPositions.split(/[\s,;]+/).map((p) => p.trim()).filter(Boolean);
    if (!positions.length) { setDfFilterStatus("Enter at least one position."); return; }
    // Typed into the form, not asked for in a pop-up a browser may decline to
    // show (and then answer "cancelled" without showing anything).
    const rationale = dfFilterRationale;
    if (!rationale.trim()) { setDfFilterStatus("Not added: write a rationale first."); return; }
    setDfFilterStatus("Saving…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/define-filter/add-positions`,
      { group: allGroups ? "" : dfFilterGroup, all_groups: allGroups, positions, rationale: rationale.trim() }
    );
    if (!res) { setDfFilterStatus(`Cancelled — ${CANCEL_NOTE}`); return; }
    if (res.ok) {
      const data = await res.json();
      const added = data.added || [];
      const skipped = data.skipped || [];
      const addTxt = added.length
        ? `Added ${added.length} to ${label} (column ${data.column}): ${added.join(", ")}`
        : `Nothing added to ${label}`;
      const skipTxt = skipped.length
        ? `; skipped ${skipped.map((s) => `${s.position} (${s.why})`).join(", ")}`
        : "";
      const shared = data.master
        ? ` — written to the shared file ${data.master}` +
          ((data.also_used_by || []).length ? `, also used by ${data.also_used_by.join(", ")}` : "")
        : "";
      setDfFilterStatus(`${addTxt}${skipTxt}${shared}.${added.length ? " Takes effect the next time Step 2 runs." : ""}`);
      if (added.length) setDfFilterPositions("");
      await loadRefEditorFiles(refEditorRef);
    } else {
      const err = await res.json().catch(() => ({}));
      setDfFilterStatus(`Error: ${err.detail || res.status}`);
    }
  }

  // Add sample name(s) to the reference's *_remove_from_analysis.xlsx
  // (one per line / comma-separated). Audited + archived like Replace.
  async function addRemoveSample() {
    if (!refEditorRef) return;
    const samples = rmSampleText
      .split(/[\n,;]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (!samples.length) { setRmStatus("Enter at least one sample name."); return; }
    const rationale = await askOnPage({
      title: "Remove from analysis",
      message: `Add ${samples.length} sample name(s) to the remove_from_analysis file?`,
      rationale: true, okLabel: "Add",
    });
    if (!rationale || !rationale.trim()) { setRmStatus("Cancelled — nothing was added."); return; }
    setRmStatus("Saving…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/remove-from-analysis/add-sample`,
      { samples, rationale: rationale.trim() }
    );
    if (!res) { setRmStatus(`Cancelled — ${CANCEL_NOTE}`); return; }
    if (res.ok) {
      const data = await res.json();
      const addedTxt = (data.added || []).length ? `added ${(data.added || []).join(", ")}` : "nothing added";
      const skipTxt = (data.skipped || []).length ? `; skipped (already present): ${(data.skipped || []).join(", ")}` : "";
      const tr = Object.entries(data.translated || {});
      const trTxt = tr.length
        ? `; written as the VCF file name vsnp3 matches: ${tr.map(([a, b]) => `${a} → ${b}`).join(", ")}`
        : "";
      setRmStatus(`${addedTxt}${skipTxt}${trTxt}`);
      setRmSampleText("");
      await loadRefEditorFiles(refEditorRef);
    } else {
      const err = await res.json().catch(() => ({}));
      setRmStatus(`Error: ${err.detail || res.status}`);
    }
  }

  // ---- Editing and removing entries in the browser ------------------------
  // The other way to change these workbooks, beside Download / Excel /
  // Replace. Each call names the Excel row the list was read from and what it
  // held; the server refuses if the file moved, and the list is read again
  // after every answer, so the screen always shows the file as it now is.

  // "written to the shared file …, also used by …" when the entry is a link
  // into a curated master several references read.
  const refSharedNote = (data) => (data && data.master
    ? ` — written to the shared file ${data.master}` +
      ((data.also_used_by || []).length ? `, also used by ${data.also_used_by.join(", ")}` : "")
    : "");
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
  async function refEditError(res) {
    const err = await res.json().catch(() => ({}));
    return `Error: ${err.detail || res.status}`;
  }

  async function saveMetaRow(item, draft) {
    if (!refEditorRef) return false;
    const orig = (draft.original || "").trim();
    const disp = (draft.display_name || "").trim();
    if (!orig || !disp) {
      setMetaListStatus("Not saved: a row needs both the original name and the display label. To take a sample's label away, use Remove.");
      return false;
    }
    setMetaListStatus("Saving…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/metadata/edit-row`,
      { row: item.row, original: item.values.original, display_name: item.values.display_name,
        new_original: orig, new_display_name: disp }
    );
    if (!res) { setMetaListStatus(`Cancelled — ${CANCEL_NOTE}`); return false; }
    if (!res.ok) {
      setMetaListStatus(await refEditError(res));
      await loadMetadata(refEditorRef, { quiet: true });
      return false;
    }
    const data = await res.json();
    setMetaListStatus("Saved — reading the file again…");
    await loadMetadata(refEditorRef, { quiet: true });
    setMetaListStatus(data.no_change
      ? "Nothing to change: the row already reads that way."
      : `Saved row ${data.row}: ${orig} → ${disp}. Previous copy archived in .history/${refSharedNote(data)}.`);
    return true;
  }

  async function removeMetaRows(items) {
    if (!refEditorRef || !items.length) return false;
    const n = items.length;
    const one = n === 1 ? `${items[0].values.original} → ${items[0].values.display_name}` : "";
    const rationale = await askOnPage({
      title: n === 1 ? "Remove a metadata row" : `Remove ${n} metadata rows`,
      message: `Take ${one || `these ${n} rows`} out of ${metaFilename}?\n\n` +
        `${n === 1 ? "That sample" : "Those samples"} will then go by ${n === 1 ? "its" : "their"} VCF file name in trees and tables. ` +
        "Anything kept in other columns of a row stays where it is. The previous file is archived in .history/.",
      rationale: true, okLabel: n === 1 ? "Remove" : `Remove ${n}`,
    });
    if (!rationale || !rationale.trim()) { setMetaListStatus("Cancelled — nothing was removed."); return false; }
    setMetaListStatus("Removing…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/metadata/remove-rows`,
      { rows: items.map((it) => ({ row: it.row, original: it.values.original, display_name: it.values.display_name })),
        rationale: rationale.trim() }
    );
    if (!res) { setMetaListStatus(`Cancelled — ${CANCEL_NOTE}`); return false; }
    if (!res.ok) {
      setMetaListStatus(await refEditError(res));
      await loadMetadata(refEditorRef, { quiet: true });
      return false;
    }
    const data = await res.json();
    setMetaListStatus("Removed — reading the file again…");
    await loadMetadata(refEditorRef, { quiet: true });
    const kept = (data.cleared_rows || []).length;
    setMetaListStatus(`Removed ${plural((data.changed || []).length, "row", "rows")}` +
      (kept ? `; ${plural(kept, "row keeps", "rows keep")} the lab's other columns, so only A and B were emptied` : "") +
      `. Previous copy archived in .history/${refSharedNote(data)}.`);
    return true;
  }

  async function saveRemoveEntry(item, draft) {
    if (!refEditorRef) return false;
    const next = (draft.name || "").trim();
    if (!next) { setRmListStatus("Not saved: an entry cannot be blank. Use Remove to take it out."); return false; }
    const rationale = await askOnPage({
      title: "Change a remove-list entry",
      message: `Change ${item.values.name} to ${next} in ${rmEntries ? rmEntries.file : "the remove list"}?`,
      rationale: true, okLabel: "Change",
    });
    if (!rationale || !rationale.trim()) { setRmListStatus("Cancelled — nothing was changed."); return false; }
    setRmListStatus("Saving…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/remove-from-analysis/edit-entry`,
      { row: item.row, name: item.values.name, new_name: next, rationale: rationale.trim() }
    );
    if (!res) { setRmListStatus(`Cancelled — ${CANCEL_NOTE}`); return false; }
    if (!res.ok) {
      setRmListStatus(await refEditError(res));
      await loadRemoveEntries(refEditorRef);
      return false;
    }
    const data = await res.json();
    setRmListStatus("Saved — reading the list again…");
    await loadRefEditorFiles(refEditorRef);
    await loadStep2Blocklist();
    const tr = Object.entries(data.translated || {});
    setRmListStatus(data.no_change
      ? "Nothing to change: the entry already reads that way."
      : `Changed ${item.values.name} → ${data.written}` +
        (tr.length ? ` (${tr[0][0]} is a metadata name; written as the VCF file name vsnp3 matches)` : "") +
        `${refSharedNote(data)}. Takes effect the next time Step 2 runs.`);
    return true;
  }

  async function removeRemoveEntries(items) {
    if (!refEditorRef || !items.length) return false;
    const n = items.length;
    const rationale = await askOnPage({
      title: n === 1 ? "Take a sample off the remove list" : `Take ${n} samples off the remove list`,
      message: `Take ${n === 1 ? items[0].values.name : `these ${n} entries`} off ${rmEntries ? rmEntries.file : "the remove list"}?\n\n` +
        `${n === 1 ? "That sample is" : "Those samples are"} analysed again from the next Step 2 run on this reference, in every project. ` +
        "The previous file is archived in .history/.",
      rationale: true, okLabel: n === 1 ? "Take it off" : `Take ${n} off`,
    });
    if (!rationale || !rationale.trim()) { setRmListStatus("Cancelled — nothing was changed."); return false; }
    setRmListStatus("Removing…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/remove-from-analysis/remove-entries`,
      { entries: items.map((it) => ({ row: it.row, name: it.values.name })), rationale: rationale.trim() }
    );
    if (!res) { setRmListStatus(`Cancelled — ${CANCEL_NOTE}`); return false; }
    if (!res.ok) {
      setRmListStatus(await refEditError(res));
      await loadRemoveEntries(refEditorRef);
      return false;
    }
    const data = await res.json();
    setRmListStatus("Removed — reading the list again…");
    await loadRefEditorFiles(refEditorRef);
    await loadStep2Blocklist();
    const kept = (data.cleared_rows || []).length;
    setRmListStatus(`Took ${plural((data.changed || []).length, "entry", "entries")} off: ` +
      `${(data.changed || []).map((c) => c[0]).join(", ")}` +
      (kept ? `; ${plural(kept, "row keeps", "rows keep")} what was written beside it` : "") +
      `${refSharedNote(data)}. Takes effect the next time Step 2 runs.`);
    return true;
  }

  // The chosen group's positions, read again whenever the group list is (it
  // is after every edit, Add and Replace), so the list follows the file.
  // Returns once the NEWEST read has landed: a read overtaken by a later one
  // (the group list re-read after an edit starts one too) waits for that one,
  // so "done" is never said while the old list is still on screen.
  function loadDfEntries(refName, groupSel) {
    const gen = ++dfEntriesGen.current;
    const run = (async () => {
      if (!refName || !groupSel) { setDfEntries(null); return; }
      const all = groupSel === DF_ALL;
      setDfEntries((cur) => (cur && cur.ref === refName && cur.group === groupSel
        ? cur : { ref: refName, group: groupSel, since: Date.now(), data: null, error: "" }));
      let next;
      try {
        const q = all ? "all_groups=1" : `group=${encodeURIComponent(groupSel)}`;
        const res = await fetch(`${API_BASE}/api/references/${encodeURIComponent(refName)}/define-filter/group-entries?${q}`);
        if (res.ok) {
          next = { ref: refName, group: groupSel, data: await res.json(), error: "" };
        } else {
          const err = await res.json().catch(() => ({}));
          next = { ref: refName, group: groupSel, data: null, error: err.detail || `could not read the positions (${res.status})` };
        }
      } catch {
        next = { ref: refName, group: groupSel, data: null, error: "could not read the positions" };
      }
      if (gen !== dfEntriesGen.current) { await dfEntriesLatest.current; return; }
      setDfEntries(next);
    })();
    dfEntriesLatest.current = run;
    return run;
  }
  useEffect(() => {
    if (!refEditorRef || !dfFilterGroup || !dfGroups || !dfGroups.available) { loadDfEntries("", ""); return; }
    loadDfEntries(refEditorRef, dfFilterGroup);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refEditorRef, dfFilterGroup, dfGroups]);

  const dfGroupLabel = () => (dfFilterGroup === DF_ALL
    ? `every group (${(dfGroups && dfGroups.all && dfGroups.all.name) || "All"})` : dfFilterGroup);

  async function saveDfEntry(item, draft) {
    if (!refEditorRef || !dfFilterGroup) return false;
    const next = (draft.text || "").trim();
    if (!next) { setDfListStatus("Not saved: a position cannot be blank. Use Remove to take it out."); return false; }
    const rationale = await askOnPage({
      title: "Change a filter position",
      message: `Change ${item.values.text} to ${next} under ${dfGroupLabel()}?`,
      rationale: true, okLabel: "Change",
    });
    if (!rationale || !rationale.trim()) { setDfListStatus("Cancelled — nothing was changed."); return false; }
    setDfListStatus("Saving…");
    const all = dfFilterGroup === DF_ALL;
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/define-filter/edit-position`,
      { group: all ? "" : dfFilterGroup, all_groups: all, row: item.row, old: item.values.text,
        new: next, rationale: rationale.trim() }
    );
    if (!res) { setDfListStatus(`Cancelled — ${CANCEL_NOTE}`); return false; }
    if (!res.ok) {
      setDfListStatus(await refEditError(res));
      await loadRefEditorFiles(refEditorRef);
      return false;
    }
    const data = await res.json();
    setDfListStatus("Saved — reading the positions again…");
    await Promise.all([loadRefEditorFiles(refEditorRef), loadDfEntries(refEditorRef, dfFilterGroup)]);
    setDfListStatus(data.no_change
      ? "Nothing to change: the entry already reads that way."
      : `Changed ${item.values.text} → ${data.written} in ${dfGroupLabel()} (column ${data.column})` +
        `${refSharedNote(data)}. Takes effect the next time Step 2 runs.`);
    return true;
  }

  async function removeDfEntries(items) {
    if (!refEditorRef || !dfFilterGroup || !items.length) return false;
    const n = items.length;
    const rationale = await askOnPage({
      title: n === 1 ? "Stop filtering a position" : `Stop filtering ${n} positions`,
      message: `Take ${n === 1 ? items[0].values.text : `these ${n} entries`} out of ${dfGroupLabel()}?\n\n` +
        `${n === 1 ? "It is" : "They are"} in ${dfFilterGroup === DF_ALL ? "every" : "that group's"} SNP table again from the next Step 2 run. ` +
        "The column closes up; nothing else in the file moves. The previous file is archived in .history/.",
      rationale: true, okLabel: n === 1 ? "Remove" : `Remove ${n}`,
    });
    if (!rationale || !rationale.trim()) { setDfListStatus("Cancelled — nothing was changed."); return false; }
    setDfListStatus("Removing…");
    const all = dfFilterGroup === DF_ALL;
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/define-filter/remove-positions`,
      { group: all ? "" : dfFilterGroup, all_groups: all,
        entries: items.map((it) => ({ row: it.row, text: it.values.text })), rationale: rationale.trim() }
    );
    if (!res) { setDfListStatus(`Cancelled — ${CANCEL_NOTE}`); return false; }
    if (!res.ok) {
      setDfListStatus(await refEditError(res));
      await loadRefEditorFiles(refEditorRef);
      return false;
    }
    const data = await res.json();
    setDfListStatus("Removed — reading the positions again…");
    await Promise.all([loadRefEditorFiles(refEditorRef), loadDfEntries(refEditorRef, dfFilterGroup)]);
    setDfListStatus(`Removed ${plural((data.changed || []).length, "entry", "entries")} from ${dfGroupLabel()} ` +
      `(column ${data.column}): ${(data.changed || []).map((c) => c[0]).join(", ")}` +
      `${refSharedNote(data)}. Takes effect the next time Step 2 runs.`);
    return true;
  }

  // Delete the chosen group from the define_filter: its column goes, with the
  // defining SNP, the name and the positions it filtered.
  async function removeDefineFilterGroup() {
    if (!refEditorRef || !dfFilterGroup || dfFilterGroup === DF_ALL) return;
    const d = dfEntries && dfEntries.data;
    const defining = (d && (d.defining || []).join(", ")) || "";
    const count = d ? (d.entries || []).length : 0;
    const cols = (d && d.columns) || 1;
    const rationale = await askOnPage({
      title: `Remove the group ${dfFilterGroup}`,
      message:
        `Delete ${dfFilterGroup} from ${(d && d.file) || "the define_filter file"}?\n\n` +
        `Its ${cols > 1 ? `${cols} columns go` : "column goes"}: the defining SNP` +
        `${defining ? ` ${defining}` : ""}, the group name, and the ` +
        `${plural(count, "position", "positions")} it filtered.\n\n` +
        "From the next Step 2 run, samples carrying that SNP get no table or tree of their " +
        "own. They still appear in the All table and in every other group whose defining " +
        "SNP they carry. Nothing else in the file moves; the previous file is archived " +
        "in .history/.",
      rationale: true, okLabel: "Remove group",
    });
    if (!rationale || !rationale.trim()) { setDfGroupStatus("Cancelled — nothing was changed."); return; }
    setDfGroupStatus("Removing the group…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/define-filter/remove-group`,
      { group: dfFilterGroup, rationale: rationale.trim() }
    );
    if (!res) { setDfGroupStatus(`Cancelled — ${CANCEL_NOTE}`); return; }
    if (!res.ok) {
      setDfGroupStatus(await refEditError(res));
      await loadRefEditorFiles(refEditorRef);
      return;
    }
    const data = await res.json();
    const gone = data.removed || [];
    setDfFilterGroup("");
    setDfFind(null);
    setDfFindStatus("");
    await loadRefEditorFiles(refEditorRef);
    setDfGroupStatus(
      `Removed the group ${data.group} — ${plural(gone.length, "column", "columns")} ` +
      `(${gone.map((c) => `${c.column}: ${c.defining || "no defining SNP"}, ` +
        `${plural(c.filters, "position", "positions")}`).join("; ")})` +
      `${refSharedNote(data)}. Takes effect the next time Step 2 runs.`);
  }

  // Look one position up in every group's list at once — the question the
  // per-group list cannot answer.
  async function findDfPosition() {
    const text = dfFindText.trim();
    if (!refEditorRef || !text) return;
    const gen = ++dfFindGen.current;
    setDfFindBusy(true);
    setDfFindStatus("");
    setDfFindPicked({});
    try {
      const url = `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}` +
        `/define-filter/find-position?position=${encodeURIComponent(text)}`;
      const res = await fetch(url);
      const data = await res.json().catch(() => ({}));
      if (gen !== dfFindGen.current) return;
      if (!res.ok) { setDfFind({ error: data.detail || `could not look it up (${res.status})` }); return; }
      setDfFind(data);
      // The position itself is ticked; a range that merely covers it is not —
      // removing it would unfilter every other position inside it too.
      const picked = {};
      (data.hits || []).forEach((h, i) => { if (h.kind === "exact") picked[i] = true; });
      setDfFindPicked(picked);
    } catch {
      if (gen === dfFindGen.current) setDfFind({ error: "could not look it up" });
    } finally {
      if (gen === dfFindGen.current) setDfFindBusy(false);
    }
  }

  // Take the ticked entries out of every group at once: one edit, one
  // archived copy, one audit record.
  async function removeDfPositionEverywhere() {
    if (!refEditorRef || !dfFind || !dfFind.hits) return;
    const picked = (dfFind.hits || []).filter((_h, i) => dfFindPicked[i]);
    if (!picked.length) { setDfFindStatus("Tick at least one entry to remove."); return; }
    const rationale = dfFindRationale;
    if (!rationale.trim()) { setDfFindStatus("Not removed: write a rationale first."); return; }
    const ranges = picked.filter((h) => h.kind === "range");
    const names = picked.map((h) => h.group);
    const where = names.length <= 6
      ? names.join(", ")
      : `${names.slice(0, 5).join(", ")} and ${names.length - 5} more`;
    const ok = await askOnPage({
      title: `Stop filtering ${dfFind.position}`,
      message:
        `Take ${plural(picked.length, "entry", "entries")} out of ${where}?\n\n` +
        `${dfFind.position} is back in those SNP tables from the next Step 2 run. ` +
        (ranges.length
          ? `${ranges.length === 1 ? "One of them is a range" : `${ranges.length} of them are ranges`} ` +
            `(${ranges.map((h) => h.text).join(", ")}): removing ${ranges.length === 1 ? "it" : "them"} ` +
            "brings back every other position inside as well.\n\n"
          : "") +
        "Each column closes up; nothing else in the file moves. " +
        "The previous file is archived in .history/.",
      okLabel: `Remove ${picked.length}`,
    });
    if (!ok) { setDfFindStatus("Cancelled — nothing was changed."); return; }
    setDfFindStatus("Removing…");
    const res = await postRefEdit(
      `${API_BASE}/api/references/${encodeURIComponent(refEditorRef)}/define-filter/remove-position-everywhere`,
      { position: dfFind.position, rationale: rationale.trim(),
        entries: picked.map((h) => ({ column_number: h.column_number, name: h.name,
                                      row: h.row, text: h.text })) }
    );
    if (!res) { setDfFindStatus(`Cancelled — ${CANCEL_NOTE}`); return; }
    if (!res.ok) {
      setDfFindStatus(await refEditError(res));
      await loadRefEditorFiles(refEditorRef);
      await findDfPosition();
      return;
    }
    const data = await res.json();
    setDfFindStatus("Removed — looking again…");
    await loadRefEditorFiles(refEditorRef);
    if (dfFilterGroup) await loadDfEntries(refEditorRef, dfFilterGroup);
    await findDfPosition();
    const cols = data.columns || [];
    const said = cols.map((c) => `${c.name} (${c.removed.join(", ")})`);
    setDfFindStatus(
      `Removed ${data.position} from ${plural(cols.length, "group", "groups")}: ` +
      (said.length <= 8 ? said.join(", ") : `${said.slice(0, 6).join(", ")} and ${said.length - 6} more`) +
      `${refSharedNote(data)}. Takes effect the next time Step 2 runs.`);
  }

  // Open the xlsx in a formatted in-browser preview tab. Replaces the old
  // "Edit in Spreadsheet App" POST -> _open_path(xdg-open) flow, which was
  // a desktop-app launcher and silently no-ops in an OOD session (no display
  // on the container side; user is on a remote browser).
  function viewRefFile(refName, filename) {
    if (!refName || !filename) return;
    const url = `${API_BASE}/api/references/${encodeURIComponent(refName)}/preview-xlsx?filename=${encodeURIComponent(filename)}`;
    window.open(url, "_blank", "noopener");
  }

  // Download the raw xlsx so the user can edit offline (Excel / LibreOffice
  // / Numbers). Pair with Replace to close the offline-edit loop.
  function downloadRefFile(refName, filename) {
    if (!refName || !filename) return;
    const url = `${API_BASE}/api/references/${encodeURIComponent(refName)}/download-file?filename=${encodeURIComponent(filename)}`;
    window.open(url, "_blank", "noopener");
  }

  // T-39: re-upload an edited reference xlsx to replace in place. Opens a
  // hidden file picker, prompts for a rationale, posts multipart to the
  // upload endpoint. The backend enforces filename whitelist, size cap,
  // atomic write, and archives the old file under <ref>/.history/.
  // The link target for a reference file, when the entry is a symlink into a
  // curated master shared by several references. Replace and the in-place
  // editors write THROUGH it, so the person doing it should be told first.
  function refFileLink(name) {
    const f = refEditorFiles.find((x) => x.name === name);
    return (f && f.symlink_to) || "";
  }

  // Post a Reference Editor edit, surfacing the "may be open in Excel" warning
  // the backend raises as a 409. Accepting it retries the same edit with
  // ignore_lock. The warning is shown once and never becomes a refusal —
  // Excel's owner files outlive their sessions by years, and one of these
  // trees has carried a leftover since 2022. Returns null if the person
  // backed out.
  const CANCEL_NOTE = "the file may be open in Excel and you chose not to write over it.";

  async function postRefEdit(url, body) {
    const send = (payload) => fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    let res = await send(body);
    if (res.status === 409) {
      const err = await res.json().catch(() => ({}));
      const ok = await askOnPage({
        title: "This file may be open in Excel",
        message: `${err.detail || "That file may be open in Excel."}\n\nEdit it anyway?`,
        okLabel: "Edit anyway",
      });
      if (!ok) return null;
      res = await send({ ...body, ignore_lock: true });
    }
    return res;
  }

  function replaceRefFile(refName, expectedFilename, onReplaced) {
    if (!refName || !expectedFilename) return;
    const input = document.createElement("input");
    input.type = "file";
    input.accept = ".xlsx";
    input.style.display = "none";
    document.body.appendChild(input);
    input.addEventListener("change", async () => {
      try {
        const picked = input.files && input.files[0];
        if (!picked) return;
        if (picked.name !== expectedFilename) {
          const ok = await askOnPage({
            title: "Different file name",
            message: `The file you picked is named "${picked.name}" but the slot expects "${expectedFilename}". ` +
              `Continue anyway? The server will reject it if the filename doesn't match the allowed pattern.`,
            okLabel: "Continue",
          });
          if (!ok) return;
        }
        const rationale = await askOnPage({
          title: `Replace ${expectedFilename}`,
          message: `Why is ${expectedFilename} being replaced? ` +
            `(e.g. "added 12 newly characterised positions from Lingling 2026 panel")`,
          rationale: true, okLabel: "Replace",
        });
        if (!rationale || !rationale.trim()) return;
        // A shared master is not this reference's file to change quietly.
        const linkedTo = refFileLink(expectedFilename);
        if (linkedTo) {
          const ok = await askOnPage({
            title: "Shared file",
            message: `${expectedFilename} is a link to a shared file:\n${linkedTo}\n\n` +
              `Replacing it writes that file, so every reference linked to it changes too. ` +
              `The link is kept and the file's permissions are preserved.\n\nContinue?`,
            okLabel: "Replace shared file",
          });
          if (!ok) return;
        }
        const fd = new FormData();
        fd.append("file", picked, picked.name);
        const url = `${API_BASE}/api/references/${encodeURIComponent(refName)}/upload-file?rationale=${encodeURIComponent(rationale.trim())}`;
        let res = await fetch(url, { method: "POST", body: fd });
        if (res.status === 409) {
          const lock = await res.json().catch(() => ({}));
          const go = await askOnPage({
            title: "This file may be open in Excel",
            message: `${lock.detail || "That file may be open in Excel."}\n\nReplace it anyway?`,
            okLabel: "Replace anyway",
          });
          if (!go) return;
          // FormData is consumed by the first send; rebuild it for the retry.
          const again = new FormData();
          again.append("file", picked, picked.name);
          res = await fetch(`${url}&ignore_lock=1`, { method: "POST", body: again });
        }
        if (!res.ok) {
          const detail = await res.json().catch(() => ({}));
          askOnPage({ title: "Replace failed", message: String(detail.detail || res.status), notice: true });
          return;
        }
        const data = await res.json();
        const alsoUsedBy = (data.also_used_by || []).length
          ? `also used by: ${data.also_used_by.join(", ")}\n` : "";
        askOnPage({ title: "Replaced", notice: true, message:
          `Replaced ${data.filename}.\n` +
          (data.master ? `written to shared file: ${data.master}\n${alsoUsedBy}` : "") +
          `new sha256: ${data.new_sha256.slice(0, 12)}…\n` +
          `old archived: ${data.archived_old || "(no previous file)"}\n` +
          `audit log: ${data.audit_log}`
        });
        // Reload the reference editor's file list so the row reflects the new file.
        await loadRefEditorFiles(refName);
        // Slots with a separate preview loader (e.g. metadata) pass a refresh hook.
        if (typeof onReplaced === "function") await onReplaced();
      } finally {
        input.remove();
      }
    });
    input.click();
  }

  async function createRefFile(refName, fileType) {
    const res = await fetch(`${API_BASE}/api/references/${encodeURIComponent(refName)}/create-file`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file_type: fileType })
    });
    if (res.ok) {
      await loadRefEditorFiles(refName);
    } else {
      const data = await res.json().catch(() => ({}));
      askOnPage({ title: "Could not create the file", notice: true,
                  message: data.detail || `The server answered ${res.status}; no file was created.` });
    }
  }

  async function loadVcfsFolder(project) {
    if (!project) {
      setVcfsFolderCount(0); setVcfsFolderPath(""); setVcfsFolderName(""); setVcfsFolderSamples([]);
      return;
    }
    const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/vcfs`);
    if (selectedProjectRef.current !== project) return;   // the user has moved on
    if (res.ok) {
      const data = await res.json();
      setVcfsFolderCount(data.count || 0);
      setVcfsFolderPath(data.path || "");
      setVcfsFolderName(data.folder_name || "");
      setVcfsFolderSamples(data.samples || []);
    }
  }

  async function collectVcfs(forceSamples) {
    if (!selectedProject) return;
    setVcfsCollectError("");
    const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(selectedProject)}/vcfs/collect`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force_samples: forceSamples || [] })
    });
    if (!res.ok) {
      // Previously a failed collect was swallowed silently, so the button
      // looked like it did nothing at all.
      let detail = `Collect failed (HTTP ${res.status})`;
      try {
        const msg = await res.json();
        if (msg?.detail) detail = msg.detail;
      } catch (_) { /* non-JSON error body */ }
      setVcfsCollectError(detail);
      return;
    }
    const data = await res.json();
    setVcfsCollectResult(data);
    await loadVcfsFolder(selectedProject);
    await refreshProjects();
    // The "N samples not in vcf_database" list is derived from step1Status,
    // whose poll only runs while a Step 1 batch is running. Without this
    // refresh the list stayed frozen at its pre-collect value on an idle
    // project, which read as "the button did nothing" even though the VCFs
    // had been copied.
    await loadStep1Status();
    // Step 2's box 1 counts the samples in the vcf_database listing, which
    // only reloaded on a project switch or a Build. After a Step 1 batch
    // collected its VCFs, the Step 1 pane said "vcf_database: 26 VCFs" while
    // box 1 said "0 of this project's 26 Step 1 samples collected".
    await loadVcfSourceSamples();
  }

  async function loadAll() {
    // Config FIRST and alone: it is a quick file read, while the project scan
    // below stats thousands of sample dirs and can take minutes on a cold HPC
    // filesystem. Awaiting them together held the Settings paths — and left
    // the "Setup required" banner up — hostage to the slowest scan.
    const cfg = await fetch(`${API_BASE}/api/config`).then((r) => r.json());
    setConfig(cfg);
    setSettings({
      vsnp3_path: cfg.vsnp3_path || "",
      projects_root: cfg.projects_root || "",
      bcftools_path: cfg.bcftools_path || "",
      step1_max_parallel: cfg.step1_max_parallel ?? 3,
      sra_allow_insecure_https: Boolean(cfg.sra?.allow_insecure_https),
      saved_project_roots: Array.isArray(cfg.saved_project_roots) ? cfg.saved_project_roots : [],
      saved_vsnp3_paths: Array.isArray(cfg.saved_vsnp3_paths) ? cfg.saved_vsnp3_paths : []
    });
    // The deployed checkout's real version (git describe, same string the
    // Diagnostic Tools Dashboard shows). Empty on installs without git —
    // the built-in APP_VERSION constant stays as the fallback.
    setServerVersion(cfg.app_version || "");
    if (cfg._validation) {
      setPathValidation(cfg._validation);
    }
    setConfigLoaded(true);
    await loadProjectsAndRefs(cfg.projects_root || "");
  }

  // The project scan, separated out and made failure-visible.
  //
  // Scanning a Projects root walks every sample directory of every project, so
  // on an HPC filesystem with 9,000-sample projects it can run for a long time
  // — long enough to be cut off by the OnDemand proxy's read timeout. When
  // that happened inside the old combined Promise.all, the rejection aborted
  // loadAll() before it set anything: the pane kept displaying the PREVIOUS
  // root's projects, with no spinner, no error, and no way to tell whether it
  // was still working. The only fix was to close the app and reopen it. Now
  // the scan announces itself while it runs, says so when it fails, and can be
  // retried in place.
  async function loadProjectsAndRefs(rootLabel) {
    setProjectsScanning(rootLabel || true);
    setProjectsError("");
    try {
      const [proj, refs, dbFolders, posthocToolsResp, paths] = await Promise.all([
        fetch(`${API_BASE}/api/projects`).then((r) => {
          if (!r.ok) throw new Error(`projects scan failed (HTTP ${r.status})`);
          return r.json();
        }),
        fetch(`${API_BASE}/api/references`).then((r) => (r.ok ? r.json() : [])),
        fetch(`${API_BASE}/api/vcf-db-folders`).then((r) => r.json()).catch(() => []),
        fetch(`${API_BASE}/api/posthoc/tools`).then((r) => (r.ok ? r.json() : [])).catch(() => []),
        fetch(`${API_BASE}/api/references/paths`)
          .then(async (r) => (r.ok ? r.json() : { load_error: await _refPathsLoadErrorFrom(r) }))
          .catch(() => ({ paths: [] }))
      ]);
      if (paths.load_error) {
        _applyRefPathsLoadError(paths.load_error);
      } else {
        _applyRefPathsState(paths);
      }
      setProjects(proj);
      setReferences(refs);
      setVcfDbFolders(dbFolders || []);
      setPosthocTools(posthocToolsResp || []);
      setProjectsLoaded(true);
      if (selectedProject && !proj.find((p) => p.name === selectedProject)) {
        setSelectedProject("");
      }
    } catch (e) {
      // Do NOT leave the previous root's projects sitting there looking current.
      setProjects([]);
      setProjectsLoaded(true);
      setProjectsError(
        `${e.message || "the projects scan did not finish"}. `
        + "Large projects can take a while to scan the first time; the connection "
        + "may also have dropped. Retry — nothing on disk was changed."
      );
    } finally {
      setProjectsScanning(false);
    }
  }

  useEffect(() => {
    loadAll();
  }, []);

  // Flush a pending (debounced) exclusion save when the tab is hidden or
  // closed, so a checkbox toggled just before leaving isn't lost. keepalive
  // lets the request outlive the page — best effort only (huge sample lists
  // can exceed the keepalive body cap), and a Step 2 run re-sends the
  // authoritative exclusion set regardless.
  useEffect(() => {
    const flush = () => {
      if (!excludeSaveTimerRef.current) return;
      clearTimeout(excludeSaveTimerRef.current);
      excludeSaveTimerRef.current = null;
      _persistExclusions({ keepalive: true });
    };
    window.addEventListener("pagehide", flush);
    return () => window.removeEventListener("pagehide", flush);
  }, [selectedProject]);

  useEffect(() => {
    document.title = `vSNP GUI ${serverVersion || APP_VERSION}`;
  }, [serverVersion]);

  // Headroom on the volume holding the Projects root. Debounced because the
  // field is a free-text input — we only stat once the user stops typing.
  useEffect(() => {
    const root = (settings.projects_root || "").trim();
    if (!root) {
      setProjectsRootDisk(null);
      return;
    }
    let cancelled = false;
    const t = setTimeout(() => {
      fetch(`${API_BASE}/api/disk-usage?path=${encodeURIComponent(root)}`)
        .then((r) => (r.ok ? r.json() : null))
        .then((d) => { if (!cancelled) setProjectsRootDisk(d?.disk || null); })
        .catch(() => { if (!cancelled) setProjectsRootDisk(null); });
    }, 400);
    return () => { cancelled = true; clearTimeout(t); };
  }, [settings.projects_root]);

  // Auto-fill the "Download New Reference" output directory from the first
  // configured reference root once we have one. Under OOD the Browse button
  // isn't shown (no Electron bridge), so without this default the user has
  // to type the absolute server path by hand — and the Download button
  // stays disabled until they do. The field remains editable in case they
  // want to point somewhere else.
  useEffect(() => {
    if (!genomeOutputDir && refPaths && refPaths.length > 0) {
      setGenomeOutputDir(refPaths[0]);
    }
  }, [refPaths, genomeOutputDir]);

  useEffect(() => {
    let cancelled = false;
    setReference("");
    setImportReference("");
    setRefLock({ references: [] });
    setStep2RefAudit(null);
    setProjectReference("");
    setVcfsCollectResult(null);
    setVcfsForceSet(new Set());
    // A switch shows nothing of the previous project. Every pane's data is
    // cleared here, before the new project's requests go out, and each pane
    // says it is loading until its own project's answer lands. The old rows
    // under the new project's name read as that project's data — and on a
    // large project on shared storage they stayed on screen for minutes.
    setQcRows([]);
    setQcError("");
    setQcScan(null);
    setStep1Edits({});
    setStep1EditedCount(0);
    setStep1Status([]);
    setStep1StatusError("");
    setStep1StatusFor("");
    setQuarantine([]);
    setStep2Outputs([]);
    setStep2Failure("");
    setStep2Groups([]);
    setStep2Groupings({});
    setPosthocStatus({});
    setStep2EmptyReason(null);
    setStep2OutputsError("");
    setStep2RunsError("");
    setStep2OutputsFor("");
    setInputs({ files: [], total_bytes: 0, count: 0 });
    setSraReport({ downloaded: [], already_in_step1: [], failed: [] });
    // A download belongs to its project. The sra/progress poller restores a
    // running one for the project being opened; another project's "Downloading…"
    // must not stay on screen here.
    setSraStatus("");
    setSraJobId("");
    setSraStartedAt(0);
    setSraProgress(null);
    loadVcfsFolder(selectedProject);
    if (!selectedProject) return () => { cancelled = true; };
    // Seed projectReference from the already-loaded projects list (fast, no extra fetch)
    const proj = projects.find((p) => p.name === selectedProject);
    if (proj?.reference) setProjectReference(proj.reference);
    (async () => {
      try {
        const lockRes = await fetch(`${API_BASE}/api/projects/${selectedProject}/reference_lock`);
        if (!lockRes.ok) return;
        const lock = await lockRes.json();
        if (cancelled) return;
        setRefLock(lock);
        if (lock.references && lock.references.length === 1) {
          setReference(lock.references[0]);
          setImportReference(lock.references[0]);
          // Sync projectReference when inferred from step1 stats
          if (!projectReference) setProjectReference(lock.references[0]);
        }
      } catch {
        // keep defaults
      }
    })();
    return () => { cancelled = true; };
  }, [selectedProject]);

  useEffect(() => {
    if (!settings.vsnp3_path) return;
    runPreflight();
  }, [settings.vsnp3_path]);

  // The reference list is read when the page loads. A library built since
  // then (setup-databases fmdv in another window) is not in it, and an FMDV
  // project opened now would be told its lineages cannot be edited. Ask again,
  // once per project, when an FMDV project finds no lineage reference listed.
  const fmdvRefsAskedFor = useRef("");
  useEffect(() => {
    if (!fmdvOn || !selectedProject) return;
    if (references.some((r) => r.fmdv)) return;
    if (fmdvRefsAskedFor.current === selectedProject) return;
    fmdvRefsAskedFor.current = selectedProject;
    fetch(`${API_BASE}/api/references`)
      .then((r) => (r.ok ? r.json() : null))
      .then((refs) => { if (Array.isArray(refs) && refs.some((r) => r.fmdv)) setReferences(refs); })
      .catch(() => {});
  }, [fmdvOn, selectedProject, references]);

  // FMDV mode state follows the selected project; the lineage library is
  // fetched the first time an FMDV project is opened.
  useEffect(() => {
    let cancelled = false;
    setFmdvInfo(null);
    setStep1Sets({ live: "", live_scope: "", sets: [] });
    setStep1SetMsg("");
    if (!selectedProject) return () => { cancelled = true; };
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/fmdv`);
        if (!res.ok || cancelled) return;
        const info = await res.json();
        if (cancelled) return;
        setFmdvInfo(info);
        if (info.mode === "fmdv") {
          setFmdvScope(info.scope || "FMDV");
          loadStep1Sets(selectedProject);
          // The Step 2 comparison reference is vsnp_gui's ordinary project
          // reference; seed the run's reference state from it.
          if (info.step2_reference) setReference(info.step2_reference);
          if (!fmdvLineages) {
            const lr = await fetch(`${API_BASE}/api/fmdv/lineages`);
            if (lr.ok && !cancelled) setFmdvLineages(await lr.json());
          }
        }
      } catch { /* not an FMDV project, or no library: the panel says so */ }
    })();
    return () => { cancelled = true; };
  }, [selectedProject]);

  async function setFmdvMode(on, scope) {
    if (!selectedProject) return;
    try {
      const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/fmdv`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: on ? "fmdv" : "", ...(scope !== undefined ? { scope } : {}) }),
      });
      if (!res.ok) { setStep1StatusError(`FMDV mode: ${(await res.text()).slice(0, 300)}`); return; }
      const info = await res.json();
      setFmdvInfo(info);
      if (info.mode === "fmdv") {
        setFmdvScope(info.scope || "FMDV");
        if (!fmdvLineages) {
          const lr = await fetch(`${API_BASE}/api/fmdv/lineages`);
          if (lr.ok) setFmdvLineages(await lr.json());
        }
      }
    } catch (e) { setStep1StatusError(`FMDV mode: ${e.message || e}`); }
  }

  async function loadStep1Sets(proj) {
    const name = proj || selectedProjectRef.current || selectedProject;
    if (!name) return;
    try {
      const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(name)}/step1/sets`);
      if (!res.ok) return;
      const data = await res.json();
      if (selectedProjectRef.current === name) setStep1Sets(data);
    } catch { /* the picker simply does not appear */ }
  }

  // Switch which reference choice's Step 1 results are on screen. Nothing is
  // re-run: the backend puts one set away and brings the other back, then the
  // panels that read Step 1 are told to look again.
  async function selectStep1Set(key) {
    if (!selectedProject || !key || key === step1Sets.live) return;
    setStep1SetBusy(true);
    setStep1SetMsg("");
    try {
      const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step1/sets/select`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key }),
      });
      if (!res.ok) { setStep1SetMsg((await res.text()).slice(0, 300)); return; }
      const data = await res.json();
      setStep1Sets(data);
      setFmdvScope(data.live_scope || "FMDV");
      try {
        const info = await fetch(`${API_BASE}/api/projects/${selectedProject}/fmdv`);
        if (info.ok) setFmdvInfo(await info.json());
      } catch { /* the scope picker catches up on the next load */ }
      await loadQC({ refresh: true });
      loadStep1Status();
    } catch (e) {
      setStep1SetMsg(e.message || String(e));
    } finally {
      setStep1SetBusy(false);
    }
  }

  async function deleteStep1Set(key, label) {
    if (!selectedProject || !key) return;
    const ok = await askOnPage({
      title: "Throw away these results?",
      message: `${label} keeps a full set of alignments for this project. Deleting it frees that space `
        + "and cannot be undone. The samples and their reads are untouched, and the choice can be run again.",
      okLabel: "Delete them",
    });
    if (!ok) return;
    setStep1SetBusy(true);
    setStep1SetMsg("");
    try {
      const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step1/sets/delete`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key }),
      });
      if (!res.ok) { setStep1SetMsg((await res.text()).slice(0, 300)); return; }
      setStep1Sets(await res.json());
    } catch (e) {
      setStep1SetMsg(e.message || String(e));
    } finally {
      setStep1SetBusy(false);
    }
  }

  useEffect(() => {
    if (!jobId) return;
    setLogs([]);
    setLogsTrimmed(false);
    setJobStatus("running");
    // POLL, don't stream — see job_logtext in backend/app/main.py for why a
    // held-open EventSource is hazardous behind the OOD /rnode proxy. The pane
    // is a tail (LOG_KEEP lines) replaced wholesale each poll, so the 250 ms
    // line batching the SSE handler needed is gone with it: one setState per
    // poll, not per line.
    const id = jobId;
    let timer = null, finished = false, errors = 0;
    const applyTerminal = (status) => {
      setJobStatus(status);
      // Grab finished: it rewrote download/ (dashed names) and step1/, so pull
      // the listings back in and report the counts the staging job recorded.
      if (grabJobId && jobId === grabJobId) {
        setGrabJobStatus(status);
        if (status === "cancelled") {
          setStep1SetupMsg("Grab stopped. Whatever finished staging is kept — run Grab again to stage the rest.");
        } else if (status === "failed") {
          setStep1SetupMsg("Grab failed — see the log above for the sample it stopped on.");
        }
        loadAll();
        loadStep1Status();
        refreshProjects();
        loadGrabState();   // overwrites the line above with the job's own summary
      }
      // Step 1 job reached a terminal state: refresh sample statuses, QC
      // table, project counts, collect VCFs. "cancelled" is included so a
      // user-stopped batch still collects the VCFs of samples that finished
      // before the stop.
      if (step1JobId && jobId === step1JobId && (status === "succeeded" || status === "failed" || status === "cancelled")) {
        loadStep1Status();
        loadQC({ refresh: true });
        refreshProjects();
        collectVcfs([]);
      }
      // Step 2 job completed: refresh run list (auto-selects newest → triggers
      // loadStep2Outputs via useEffect([step2SelectedRun])), update project counts
      if (step2JobId && jobId === step2JobId && (status === "succeeded" || status === "failed")) {
        setStep2Running(false);
        loadStep2Runs(true);
        refreshProjects();
      }
      // An SRA download's end is handled by its own poller (the sra/progress
      // effect below), not here: this log pane follows whichever job was
      // started LAST, so a Grab or a Step 1 started during a download left the
      // download saying "Downloading…" with a timer that never stopped.
      // Update genome download status if this was a genome download job
      if (genomeJobId && jobId === genomeJobId) {
        if (status === "succeeded") {
          setGenomeDownloadStatus("Download complete. Refreshing references...");
          loadAll().then(() => setGenomeDownloadStatus("Download complete."));
        } else {
          setGenomeDownloadStatus(`Download ${status}`);
        }
      }
    };
    const tick = () => {
      if (finished) return;
      fetch(`${API_BASE}/api/jobs/${id}/logtext`)
        .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`http ${r.status}`))))
        .then((d) => {
          if (finished) return;
          errors = 0;
          if (typeof d.log === "string") {
            const lines = d.log.split("\n");
            if (lines.length && lines[lines.length - 1] === "") lines.pop();
            if (d.truncated || lines.length > LOG_KEEP) setLogsTrimmed(true);
            setLogs(lines.length > LOG_KEEP ? lines.slice(-LOG_KEEP) : lines);
          }
          if (d.status === "succeeded" || d.status === "failed" || d.status === "cancelled") {
            finished = true;
            applyTerminal(d.status);
            return;
          }
          timer = setTimeout(tick, 1500);
        })
        .catch(() => {
          if (finished) return;
          errors += 1;
          // Ride out proxy blips; ~80 s of nothing is the backend gone, which
          // is what the old onerror reported as "error" too.
          if (errors < 40) { timer = setTimeout(tick, 2000); return; }
          finished = true;
          setJobStatus("error");
        });
    };
    tick();
    return () => { finished = true; if (timer) clearTimeout(timer); };
  }, [jobId]);

  // SRA download progress. Polled every 3 s while the project's latest
  // download runs, and once when a project is opened, so a download started
  // before a reload (or in another tab) is picked up and shown as running.
  // The end of the download is decided here too, from the job's own status.
  useEffect(() => {
    if (!selectedProject) { setSraProgress(null); return undefined; }
    const project = selectedProject;
    let stop = false, timer = null;
    const tick = async () => {
      let d = null;
      try {
        const r = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/sra/progress`);
        if (r.ok) d = await r.json();
      } catch (_) { /* a proxy blip: try again on the next tick */ }
      if (stop || selectedProjectRef.current !== project) return;
      const live = Boolean(d && (d.status === "running" || d.status === "queued"));
      if (d && d.job_id) {
        setSraProgress(d);
        if (live) {
          setSraJobId((cur) => cur || d.job_id);
          setSraStatus((cur) => (cur.includes("Downloading") ? cur
            : `Downloading ${d.total || ""} accession${d.total === 1 ? "" : "s"}…`.replace("  ", " ")));
          const t = Date.parse(d.started_at || "");
          if (t) setSraStartedAt((cur) => cur || t);
        } else if (d.job_id === sraJobId) {
          const f = d.finished || { downloaded: [], failed: [], already_in_step1: [] };
          const ok = f.downloaded.length, bad = f.failed.length, skip = f.already_in_step1.length;
          const extra = (skip ? `, ${skip} already in Step 1` : "") + (bad ? `, ${bad} failed` : "");
          setSraStatus((cur) => {
            if (!cur.includes("Downloading")) return cur;
            if (!d.total) return d.status === "succeeded" ? "Download complete" : `Download ${d.status}`;
            if (d.status === "cancelled") return `Download stopped: ${ok + bad + skip} of ${d.total} finished${extra}`;
            return bad
              ? `Download finished: ${ok} of ${d.total} downloaded${extra}`
              : `Download complete: ${ok} of ${d.total} downloaded${extra}`;
          });
          loadSraReport(project);
          loadInputs(project);
          loadAll();
        }
      } else if (d) {
        setSraProgress(null);
      }
      if (live) timer = setTimeout(tick, 3000);
    };
    tick();
    return () => { stop = true; if (timer) clearTimeout(timer); };
  }, [selectedProject, sraJobId, sraPollKick]);

  useEffect(() => {
    if (!selectedProject || !settingsReady) return;
    setExcluded({});
    s2AllVcfTouched.current = false;  // re-apply the size-based -a default per project
    loadQC();
    loadStep1Status();
    loadQuarantine();
    // A trimming Grab can outlive the page that started it — re-attach the log
    // pane to one still running for this project, or show the last one's result.
    setGrabJobId("");
    setGrabJobStatus("");
    setStep1SetupMsg("");
    loadGrabState({ attach: true });
    setStep2Runs([]);
    setStep2SelectedRun(null);
    // That reset is not a selection to load. loadStep2Runs(true) below picks
    // this project's comparison and loads it once; without this mark the
    // [step2SelectedRun] effect saw the null first and read every group with
    // no run id, then read them all again for the pick.
    step2OutStartedRef.current = `${selectedProject}\n`;
    // Reset the run/stop UI, then ask the server whether a Step 2 job is still
    // running for this project. loadStep2Active re-sets these if so — so the
    // Stop button survives a page reload and can't leak across a project switch.
    setStep2Running(false);
    setStep2Stopping(false);
    setStep2JobStatus("");
    setStep2JobStartedAt("");
    setStep2RunDir("");
    setStep2Controllable(true);
    setStep2JobId("");
    // No direct loadStep2Outputs() here: loadStep2Runs(true) settles the run
    // selection and exactly one outputs load follows from that (see its
    // comment). The old direct call here ran the whole cascade an extra time —
    // against the PREVIOUS project's run id, since step2SelectedRun had not
    // been re-picked yet.
    loadStep2Runs(true);
    loadStep2Active();
    loadVcfSourceSamples();
    loadInputs(selectedProject);
    loadSraReport(selectedProject);
    setStep2BuiltAt("");
    setStep2VcfCount(0);
    setStep2Composition([]);
    setStep2DupDbs(0);
    setStep2DupProject(0);
    setVcfSourceSamples([]);
    setVcfSourceFilter("");
    setVcfSourceOnly("");
    setStep2ListExpanded(false);
    // Nothing of the last project's remove list, exclusions or metadata names
    // may stand in for this one's while they load: the list says it is still
    // reading them instead, and Run waits for them.
    setStep2Blocklist({});
    setStep2BlocklistIneffective([]);
    setStep2BlocklistSources([]);
    setStep2BlocklistWhere({});
    setStep2BlocklistRefDir("");
    setStep2BlocklistClosed([]);
    setStep2QcExcluded({});
    setStep2BuildExcluded({});
    setStep2PanelAccessions({});
    setProjectNameAliases({});
    setProjectNameDisplay({});
    setProjectNameSource(null);
    // Clear the import-sources textarea on project change. Otherwise paths
    // from a previous project's import (a different reference, possibly
    // different shared DBs) survive the switch and get re-injected into
    // the next build via parseAccessions(importSourcesText).
    setImportSourcesText("");
    setImportStatus("");
    setImportMismatchReport("");
    setStep2PanelSamples({});
    setStep2ListText("");
  }, [selectedProject]);

  useEffect(() => {
    if (importReference && reference !== importReference) {
      setReference(importReference);
    }
  }, [importReference, reference]);

  // Auto-populate importReference from the project-level reference so VCF
  // database filtering and import tagging always use the project's reference
  // without the user having to re-select it in the VCF Databases panel.
  useEffect(() => {
    // An FMDV project has no single project reference; its Step 2 comparison
    // reference plays that part, and it is what box 2 must filter the
    // reference databases by when the project is reopened.
    const projectRef = projectReference
      || (fmdvInfo?.mode === "fmdv" ? (fmdvInfo.step2_reference || "") : "")
      || (refLock.references.length === 1 ? refLock.references[0] : "");
    if (projectRef) setImportReference(projectRef);
  }, [projectReference, refLock.references, fmdvInfo]);

  // The Reference Editor opens on the selected project's reference. It follows
  // once per project + reference, so a manual pick in the dropdown stays put
  // until the user switches project or the project's reference changes; a
  // reload of the reference list does not undo it. A project with no
  // reference, or one that names no listed reference, leaves the editor alone.
  // An FMDV project has no single reference: each sample was placed on a
  // lineage. What its Step 2 compares on plays the part, and until one is
  // chosen, the lineage its samples are on when that is only one.
  const fmdvProjectLineages = useMemo(() => {
    if (fmdvInfo?.mode !== "fmdv") return [];
    return Object.entries(refLock.samples_by_reference || {})
      .map(([name, ss]) => ({ name, samples: (ss || []).length }))
      .sort((a, b) => b.samples - a.samples || a.name.localeCompare(b.name));
  }, [fmdvInfo, refLock.samples_by_reference]);
  const refEditorProjectRef = (() => {
    const name = fmdvInfo?.mode === "fmdv"
      ? (fmdvInfo.step2_reference || (fmdvProjectLineages.length === 1 ? fmdvProjectLineages[0].name : ""))
      : (projectReference || (refLock.references.length === 1 ? refLock.references[0] : ""));
    if (!name) return "";
    const hit = references.find((r) => r.name === name)
      || references.find((r) => r.name.toLowerCase() === name.toLowerCase());
    return hit ? hit.name : "";
  })();
  useEffect(() => {
    if (!selectedProject || !refEditorProjectRef) return;
    const key = `${selectedProject}\u0000${refEditorProjectRef}`;
    if (refEditorFollowedRef.current === key) return;
    refEditorFollowedRef.current = key;
    if (refEditorProjectRef !== refEditorRef) selectRefEditorRef(refEditorProjectRef);
  }, [selectedProject, refEditorProjectRef]);

  useEffect(() => {
    if (!selectedProject || !settingsReady) return;
    if (jobStatus !== "running") return;
    const id = setInterval(() => {
      loadStep1Status();
    }, 5000);
    return () => clearInterval(id);
  }, [jobStatus, selectedProject]);

  useEffect(() => {
    if (!selectedProject || !settingsReady) return;
    if (jobStatus === "succeeded" || jobStatus === "failed") {
      loadStep1Status();
    }
  }, [jobStatus, selectedProject]);

  useEffect(() => {
    if (!selectedProject || !settingsReady) return;
    if (!step1AutoRefreshPending) return;
    if (jobStatus !== "succeeded" && jobStatus !== "failed") return;
    loadQC({ refresh: true });
    setStep1AutoRefreshPending(false);
  }, [jobStatus, selectedProject, step1AutoRefreshPending]);

  // Poll /step1/status every 5 s while the batch is running. Reliable
  // regardless of whether the SSE connection survives the OOD proxy timeout.
  useEffect(() => {
    if (step1JobStatus !== "running") return;
    const t = setInterval(loadStep1Status, 5000);
    return () => clearInterval(t);
  }, [step1JobStatus, selectedProject]);

  // When step1JobStatus transitions from "running" → terminal, trigger the
  // same refreshes that the SSE handler would have fired. This fires via the
  // polling interval above, so it works even when SSE drops under the proxy.
  useEffect(() => {
    const prev = step1JobStatusRef.current;
    step1JobStatusRef.current = step1JobStatus;
    if (prev === "running" && step1JobStatus !== "running" && step1JobStatus !== "") {
      loadQC({ refresh: true });
      refreshProjects();
      // FMDV mode: Step 1 has just typed its samples and chosen their
      // references, and the Step 1 scope panel, the comparison-reference
      // picker and the Step 2 VP1 tab all read that from fmdvInfo. Without
      // this they showed the project as it was before the run.
      const proj = selectedProjectRef.current;
      if (proj && fmdvInfo?.mode === "fmdv") {
        // A run under a new scope creates a set of its own; the picker has to
        // show it, and show which one is now live.
        loadStep1Sets(proj);
        fetch(`${API_BASE}/api/projects/${proj}/fmdv`)
          .then((res) => (res.ok ? res.json() : null))
          .then((info) => { if (info && selectedProjectRef.current === proj) setFmdvInfo(info); })
          .catch(() => { /* the VP1 tab reads it again when shown */ });
      }
    }
  }, [step1JobStatus]);

  // Poll the job endpoint directly for step2 completion. SSE connections
  // drop under the OOD proxy for jobs that run longer than the proxy
  // read-timeout (~60 s); polling is the reliable fallback.
  useEffect(() => {
    if (!step2JobId || !selectedProject) return;
    let stopped = false;
    let t;
    const poll = async () => {
      if (stopped) return;
      try {
        const res = await fetch(`${API_BASE}/api/jobs/${step2JobId}`);
        if (!res.ok) return;
        const job = await res.json();
        setStep2JobStatus(job.status || "");
        setStep2JobStartedAt(job.started_at || job.queued_at || "");
        // Queued: say what it waits for. The slot report names the run
        // holding the slot, its project, and whether it is still alive.
        if (job.status === "queued") {
          try {
            const sr = await fetch(`${API_BASE}/api/step2/slots`);
            if (sr.ok && !stopped) {
              const slots = await sr.json();
              setStep2Slots(slots);
              // A holder that was told to stop is "stopping" until it is gone.
              setSlotStopping((id) => (id && !(slots.holders || []).some((h) => h.job_id === id) ? "" : id));
            }
          } catch {}
        } else {
          setStep2Slots((cur) => (cur ? null : cur));
        }
        // "cancelled" is the terminal state a user Stop produces — the whole
        // process tree (vsnp3 workers, RAxML) has actually exited by the time
        // the job reports it, so that's when we announce "all shut down".
        if (job.status === "succeeded" || job.status === "failed" || job.status === "cancelled") {
          stopped = true;
          clearInterval(t);
          setStep2Running(false);
          setStep2Stopping(false);
          setStep2JobStatus("");
          setStep2JobStartedAt("");
          // Always replace the "Step 2 running…" message on a terminal state —
          // otherwise a finished run keeps showing "running…" even though the
          // button has already reverted to Run.
          if (job.status === "cancelled") {
            setStep2SetupMsg("Step 2 stopped — all background processes shut down.");
          } else if (job.status === "failed") {
            setStep2SetupMsg("Step 2 failed. The error is near the end of the log: "
              + (job.log_path || "run_step2.log in the comparison folder"));
          } else {
            setStep2SetupMsg("Step 2 complete.");
          }
          loadStep2Runs(true);
          refreshProjects();
        }
      } catch {}
    };
    poll(); // check immediately so a stop/finish is reflected without a full interval wait
    // Poll faster while a stop is in flight so "Shutting down…" flips to
    // "all shut down" promptly; slower during a normal (possibly hour-long) run.
    t = setInterval(poll, step2Stopping ? 1500 : 5000);
    return () => { stopped = true; clearInterval(t); };
  }, [step2JobId, selectedProject, step2Stopping]);

  useEffect(() => {
    if (!selectedProject) return;
    // Refresh starts this selection's load itself, before the render that
    // brings it here; a second one would read every group again for nothing.
    if (step2OutStartedRef.current === `${selectedProject}\n${step2SelectedRun || ""}`) return;
    loadStep2Outputs();
  }, [step2SelectedRun]);

  useEffect(() => {
    if (!selectedProject || !settingsReady) return;
    const runningNames = Object.keys(posthocStatus).filter((n) => posthocStatus[n]?.running);
    if (!runningNames.length) return;
    // Poll only what can change: the group STATUSES. The old body re-ran the
    // entire Step 2 outputs cascade every 3 seconds — on a 63-group run that
    // was ~66 requests per tick (~1,300/minute through the OnDemand proxy),
    // each tick re-deriving group shapes and the VCF-database breakdown that
    // cannot change while a SNP-distance job runs. The full outputs reload now
    // happens exactly once, when a group's status flips running -> finished,
    // which is the moment its new files exist to be listed.
    const proj = selectedProject;
    const id = setInterval(async () => {
      // clearInterval cannot cancel an in-flight tick, so the tick itself
      // refuses to write once the project changed out from under it.
      const map = await loadPosthocStatuses(step2Groups, {
        merge: true,
        stale: () => selectedProjectRef.current !== proj,
      });
      if (!map) return;
      if (runningNames.some((n) => map[n] && !map[n].running)) {
        loadStep2Outputs();
      }
    }, 3000);
    return () => clearInterval(id);
  }, [selectedProject, settingsReady, posthocStatus, step2Groups]);

  async function createProject() {
    if (!newProjectName.trim()) return;
    const body = { name: newProjectName.trim() };
    // FMDV mode is chosen where the project is made: the reference is then
    // picked per sample at Step 1, and the Inputs panel offers the
    // Sequences tab from the start instead of after a tick further down.
    const fmdv = newProjectReference === "__fmdv__";
    if (newProjectReference && !fmdv) body.reference = newProjectReference;
    const res = await fetch(`${API_BASE}/api/projects`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      askOnPage({ notice: true, message: `Could not create project: ${detail.detail || res.status}` });
      return;
    }
    if (fmdv) {
      try {
        const r2 = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(body.name)}/fmdv`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: "fmdv", scope: "FMDV" }),
        });
        if (!r2.ok) window.alert(`Project created, but FMDV mode could not be set: ${(await r2.text()).slice(0, 200)}`);
      } catch (e) {
        window.alert(`Project created, but FMDV mode could not be set: ${e.message || e}`);
      }
    }
    setNewProjectName("");
    setNewProjectReference("");
    await loadAll();
  }

  async function setProjectRef(ref) {
    if (!selectedProject) return;
    await fetch(`${API_BASE}/api/projects/${selectedProject}/set_reference`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reference: ref })
    });
    setProjectReference(ref);
    setReference(ref);
  }

  // Re-list the projects, keeping the selection if it is still listed. The
  // selection is read LIVE (the ref) when the list lands, not from the
  // caller's render: a call made before a click — at startup, or from a job
  // callback captured at job start — used to hold an empty or older selection
  // and replace the project just clicked with the first one listed.
  async function refreshProjects() {
    const proj = await fetch(`${API_BASE}/api/projects`).then((r) => r.json());
    setProjects(proj);
    // The samples listed UNDER an expanded project come from a separate
    // fetch, made once when it was expanded and never again. Every count on
    // the card moved with the work — "FASTQ: 310 | Step1: 79" — while the
    // list below it still showed the two samples the project held when it was
    // opened, which reads as the rest having gone missing (Ames HPC,
    // 2026-11-20). Every caller of this is a moment when a project's contents
    // changed: a download, a Grab, a Step 1, an import, an archive.
    const open = projExpandedRef.current || {};
    for (const name of Object.keys(open)) {
      if (open[name]) loadProjData(name);
    }
    const current = selectedProjectRef.current;
    if (current && proj.find((p) => p.name === current)) {
      return;
    }
    setSelectedProject(proj[0]?.name || "");
  }

  async function archiveProject(name) {
    if (!(await askOnPage({ okLabel: "Archive", message: `Archive project "${name}" to projects_archive?` }))) return;
    await fetch(`${API_BASE}/api/projects/${name}/archive`, { method: "POST" });
    // An archived selection is no longer listed, so the first project is selected.
    await refreshProjects();
  }

  // deleteProject() deliberately does not exist. Archiving is the reversible
  // action the GUI offers; permanently removing a project is done from a
  // shell, where it is an explicit, attributable act.

  // --- Server-side path browser ------------------------------------------
  // One modal, two modes:
  //   "folder" — pick a directory (Projects root). Directories only.
  //   "files"  — pick FASTQs that already live on the server, multi-select, so
  //              server-side inputs are chosen in place instead of being
  //              round-tripped through a browser upload.
  // Both modes show the free/total space on the filesystem being browsed.
  function browseDirs(path, modeOverride) {
    const mode = modeOverride || folderBrowser.mode || "folder";
    const wantFiles = mode === "files";
    const qs = new URLSearchParams({ path: path || "" });
    if (wantFiles) {
      qs.set("include_files", "1");
      qs.set("exts", FASTQ_EXTS.join(","));
    }
    setFolderBrowser((s) => ({ ...s, loading: true, error: "" }));
    fetch(`${API_BASE}/api/browse-dirs?${qs.toString()}`)
      .then((r) => (r.ok ? r.json() : r.json().then((e) => { throw new Error(e.detail || "Cannot open folder"); })))
      .then((d) => setFolderBrowser((s) => ({
        ...s,
        path: d.path,
        parent: d.parent,
        entries: d.entries,
        files: d.files || [],
        disk: d.disk || null,
        writable: d.writable !== false,
        loading: false
      })))
      .catch((err) => setFolderBrowser((s) => ({ ...s, loading: false, error: err.message, files: [], disk: null })));
  }
  function openFolderBrowser() {
    setFolderBrowser({
      open: true, mode: "folder", path: "", parent: null, entries: [], files: [],
      disk: null, selected: [], loading: true, error: ""
    });
    browseDirs(settings.projects_root || "", "folder");
  }
  function openFileBrowser() {
    // Start where the user most recently worked: the last linked path, else the
    // current project's download/, else the projects root.
    const start = localPath
      || (settings.projects_root && selectedProject ? `${settings.projects_root}/${selectedProject}/download` : "")
      || settings.projects_root
      || "";
    setFolderBrowser({
      open: true, mode: "files", path: "", parent: null, entries: [], files: [],
      disk: null, selected: [], loading: true, error: ""
    });
    browseDirs(start, "files");
  }
  // Browse the machine the backend runs on and hand the chosen directory to
  // `onPick`. The caller holds a server-side path, so a browser folder input
  // is no use to it: the browser reports a folder's contents, never where it
  // sits on disk, and on a remote backend it is the wrong disk anyway.
  function openPathBrowser(start, onPick, title) {
    setFolderBrowser({
      open: true, mode: "pick", path: "", parent: null, entries: [], files: [],
      disk: null, selected: [], loading: true, error: "",
      title: title || "Select a folder", pick: onPick
    });
    browseDirs(start || settings.projects_root || "", "pick");
  }
  function chooseFolder() {
    if (folderBrowser.mode === "pick") {
      if (folderBrowser.pick) folderBrowser.pick(folderBrowser.path);
      setFolderBrowser((s) => ({ ...s, open: false, pick: null }));
      return;
    }
    setSettings((s) => ({ ...s, projects_root: folderBrowser.path }));
    setFolderBrowser((s) => ({ ...s, open: false }));
  }
  function toggleBrowserFile(path) {
    setFolderBrowser((s) => {
      const sel = new Set(s.selected || []);
      if (sel.has(path)) sel.delete(path);
      else sel.add(path);
      return { ...s, selected: Array.from(sel) };
    });
  }
  // Link the checked files, or — with nothing checked — every FASTQ in the
  // folder being viewed, which is the common case.
  async function linkBrowserSelection() {
    const chosen = (folderBrowser.selected || []).length
      ? folderBrowser.selected
      : (folderBrowser.files || []).map((f) => f.path);
    if (!chosen.length) {
      setFolderBrowser((s) => ({ ...s, error: "No FASTQ files selected." }));
      return;
    }
    const result = await linkLocalPaths(chosen);
    if (result) {
      setLocalPath(folderBrowser.path);
      setFolderBrowser((s) => ({ ...s, open: false, selected: [] }));
    }
  }

  // A refused save (a Projects root this account cannot write) saves nothing;
  // say why. The detail names the folder and the reason.
  async function _configSaveRefusal(res) {
    if (res.ok) return "";
    const body = await res.json().catch(() => ({}));
    return typeof body.detail === "string" ? body.detail : `Settings not saved (HTTP ${res.status}).`;
  }

  async function saveSettings() {
    setSettingsSaveError("");
    const res = await fetch(`${API_BASE}/api/config`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        vsnp3_path: settings.vsnp3_path,
        projects_root: settings.projects_root,
        saved_project_roots: settings.saved_project_roots,
        saved_vsnp3_paths: settings.saved_vsnp3_paths,
        bcftools_path: settings.bcftools_path,
        step1_max_parallel: settings.step1_max_parallel,
        sra: { allow_insecure_https: settings.sra_allow_insecure_https }
      })
    });
    const refused = await _configSaveRefusal(res);
    if (refused) {
      // Keep what was typed, so the one bad field can be corrected.
      setSettingsSaveError(refused);
      return;
    }
    await loadAll();
  }

  // Curated Projects-root bookmarks. Each action persists immediately (POST +
  // reload) so the list sticks without relying on the separate Save button.
  async function persistProjectRoots(next) {
    const merged = { ...settings, ...next };
    setSettings(merged);
    setSettingsSaveError("");
    const res = await fetch(`${API_BASE}/api/config`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        projects_root: merged.projects_root,
        saved_project_roots: merged.saved_project_roots
      })
    });
    // Refused: nothing was saved, and the reload below puts the saved values back.
    setSettingsSaveError(await _configSaveRefusal(res));
    await loadAll();
  }
  function saveCurrentLocation() {
    const cur = (settings.projects_root || "").trim();
    const list = settings.saved_project_roots || [];
    if (!cur || list.includes(cur)) return;
    persistProjectRoots({ saved_project_roots: [...list, cur] });
  }
  function removeSavedLocation(path) {
    persistProjectRoots({ saved_project_roots: (settings.saved_project_roots || []).filter((r) => r !== path) });
  }
  function jumpToLocation(path) {
    if (path) persistProjectRoots({ projects_root: path });
  }

  // vSNP3 install choice. The backend re-derives the site default from the
  // launch context on every load and persists ONLY an explicit override
  // ("path_overrides" in config.json) — posting "" (or the site default
  // itself) clears the override, so the app follows this deployment's shared
  // install again. Each action persists immediately, like the Projects-root
  // bookmarks above.
  async function persistVsnp3(body) {
    setSettingsSaveError("");
    const res = await fetch(`${API_BASE}/api/config`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    // Refused: nothing was saved, and the reload below puts the saved values
    // back. Said on the page, as the Projects-root bookmarks above already do
    // — this swallowed the refusal, so picking "Site default" on a deployment
    // whose shared install is not where the site says could only ever show a
    // flicker as the panel reloaded (SciComp, 2026-12-10).
    setSettingsSaveError(await _configSaveRefusal(res));
    await loadAll();
  }
  function saveCurrentVsnp3Location() {
    const cur = (settings.vsnp3_path || "").trim();
    const list = settings.saved_vsnp3_paths || [];
    if (!cur || list.includes(cur)) return;
    persistVsnp3({ saved_vsnp3_paths: [...list, cur] });
  }
  function removeSavedVsnp3Location(path) {
    persistVsnp3({ saved_vsnp3_paths: (settings.saved_vsnp3_paths || []).filter((r) => r !== path) });
  }
  function jumpToVsnp3Location(value) {
    if (!value) return;
    persistVsnp3({ vsnp3_path: value === "__site_default__" ? "" : value });
  }

  async function runPreflight() {
    setPreflight(null);
    setPreflightError("");
    const res = await fetch(`${API_BASE}/api/preflight`);
    if (!res.ok) {
      const msg = await res.json();
      setPreflightError(msg.detail || "Preflight failed");
      return;
    }
    const data = await res.json();
    setPreflight(data);
  }

  function parsePercent(value) {
    if (value === undefined || value === null) return null;
    const s = String(value).replace("%", "").trim();
    const n = Number(s);
    return Number.isFinite(n) ? n : null;
  }

  function parseDepth(value) {
    if (value === undefined || value === null) return null;
    const s = String(value).replace("X", "").trim();
    const n = Number(s);
    return Number.isFinite(n) ? n : null;
  }

  // Backend (qc_verdict.py) ships a `_qc_verdict` field on every qc_summary
  // / posthoc row: { level: "pass" | "review" | "fail", reasons: [...] }.
  // "Flagged" — used by the "show only flagged" toggle and the row-tint —
  // means anything that isn't a clean pass.
  function qcLevel(row) {
    return (row && row._qc_verdict && row._qc_verdict.level) || "pass";
  }

  function qcReasons(row) {
    return (row && row._qc_verdict && row._qc_verdict.reasons) || [];
  }

  function isFlagged(row) {
    return qcLevel(row) !== "pass";
  }

  function qcMappingRate(row) {
    // Backend already computed this in _qc_verdict.signals.mapping_rate (=
    // 100 - parsePercent(Unmapped Percent)). Falling back to a local parse
    // keeps the column populated for legacy rows that pre-date T-09 wiring.
    const sig = row?._qc_verdict?.signals?.mapping_rate;
    if (typeof sig === "number") return sig;
    const unmapped = parsePercent(row?.["Unmapped Percent"]);
    return unmapped == null ? null : 100 - unmapped;
  }

  function fmtPercent1(value) {
    return typeof value === "number" ? `${value.toFixed(1)}%` : "-";
  }

  /* Average read length, straight from the stats workbook vsnp3 writes:
     'R1 Ave Length' / 'R2 Ave Length'. seqkit hands those over as strings and
     comma-groups the big ones (an ONT run reads "5,432.1"), so Number() alone
     returns NaN — strip the separators first. R2 is absent, not empty, for
     single-end and ONT samples, which is why this returns a list rather than
     a pair. */
  function qcReadLengths(row) {
    return ["R1 Ave Length", "R2 Ave Length"]
      .map((key) => {
        const raw = row?.[key];
        if (raw === undefined || raw === null || raw === "") return null;
        const n = Number(String(raw).replace(/,/g, "").trim());
        return Number.isFinite(n) && n > 0 ? n : null;
      })
      .filter((n) => n !== null);
  }

  // One number to sort on: the mean across whatever mates the sample has, so
  // a paired sample sorts by its actual read length rather than by R1 alone.
  function qcReadLengthMean(row) {
    const lens = qcReadLengths(row);
    if (!lens.length) return null;
    return lens.reduce((a, b) => a + b, 0) / lens.length;
  }

  // Per-mate, not averaged: R1 and R2 differing is itself worth seeing, and
  // averaging them away is exactly the detail a read-length column is for.
  function fmtReadLengths(row) {
    const lens = qcReadLengths(row);
    if (!lens.length) return "-";
    return lens.map((n) => n.toFixed(1)).join(" / ");
  }

  // Strip the trailing " < N% fail threshold" / " < N× pass threshold" suffix
  // so the inline reason under a chip stays terse — the criteria widget above
  // the table already explains the thresholds; here the reader just needs to
  // see which signal tripped (e.g. "mapping rate 58.5%").
  function summarizeQcReason(reason) {
    return reason.replace(/\s*<\s*[\d.]+\s*[%×xX]\s*(pass|review|fail)\s+threshold\s*$/i, "").trim();
  }

  function QcChip({ row }) {
    const level = qcLevel(row);
    const reasons = qcReasons(row);
    return (
      <div className="qc-cell">
        <span
          className={`qc-badge qc-badge-${level}`}
          title={reasons.length ? reasons.join("\n") : "All thresholds met"}
        >
          {level === "na" ? "n/a" : level}
        </span>
        {reasons.length > 0 ? (
          <span className="qc-reason" title={reasons.join("\n")}>
            {/* An error's reason is a paragraph (the Samples list shows it
                whole); here only its first clause, the rest on hover. */}
            {level === "error" ? reasons[0].split(/[:.—]/)[0].trim() : summarizeQcReason(reasons[0])}
            {reasons.length > 1 ? <span className="qc-reason-more"> +{reasons.length - 1}</span> : null}
          </span>
        ) : null}
      </div>
    );
  }

  // Renders the live QC thresholds (from /api/config) inside a <details>
  // disclosure so users can see exactly what determines pass/review/fail
  // without digging into config.json. Per-project overrides via project.json
  // are not reflected here yet — surfacing the resolved-per-project view
  // would need a /api/projects/<p>/qc_thresholds endpoint we haven't built.
  function QcCriteriaWidget() {
    // In FMDV mode the project carries its own thresholds layer; the /fmdv
    // route returns the resolved set, which is what the verdicts use.
    const t = (fmdvOn && fmdvInfo?.qc_thresholds) || config?.qc_thresholds;
    if (!t) return null;
    const cov = t.coverage || {};
    const mr = t.mapping_rate || {};
    const gc = t.genome_coverage;
    const failPart = (c, unit) => (c.review_min == null ? " · never fails" : ` · ≥${c.review_min}${unit} review · <${c.review_min}${unit} fail`);
    return (
      <details className="qc-criteria">
        <summary>QC criteria{fmdvOn ? " (FMDV mode)" : ""}</summary>
        <ul>
          {gc ? (
            <li>
              <strong>Genome covered</strong> (Genome with Coverage):
              {" "}≥{gc.pass_min}% pass{failPart(gc, "%")}
            </li>
          ) : null}
          <li>
            <strong>Coverage</strong> (Avg Depth):
            {" "}≥{cov.pass_min}× pass{failPart(cov, "×")}
          </li>
          <li>
            <strong>Mapping rate</strong> (1 − Unmapped %):
            {" "}≥{mr.pass_min}% pass{failPart(mr, "%")}
          </li>
          <li>
            <strong>{fmdvOn ? "Reference distance / mixed serotypes" : "Contamination"}</strong>
            {fmdvOn ? " (per-sample chooser: identity < 0.90, or a second serotype ≥ 5% of VP1 reads)" : " flag (sourmash, when available)"}:
            {" "}{t.contamination_review ? "forces review" : "ignored"}
          </li>
        </ul>
        <div className="muted">
          Defaults live in <code>~/.config/vsnp_gui/config.json</code> under{" "}
          <code>qc_thresholds</code>; per-project overrides go in the project's{" "}
          <code>project.json</code>.
        </div>
      </details>
    );
  }

  function normalizeReferenceName(ref) {
    if (!ref) return "";
    const name = String(ref)
      .replace(" Forced", "")
      .replace(" by Best Reference", "")
      .trim();
    return referenceFolderName(name);
  }

  // Load the Step 1 Results rows. The server scans in the background and this
  // polls its progress ({status:"scanning", done, total}) until the rows are
  // ready — a big project shows a moving count instead of a silent request the
  // OOD proxy would kill. Pass {refresh:true} to force a rescan (new/changed
  // stats parse in seconds thanks to the server's per-file cache); without it,
  // a project already scanned this session comes back instantly.
  async function loadQC(opts = {}) {
    if (!selectedProject || !settingsReady) return;
    const refresh = opts && opts.refresh === true;
    const project = selectedProject;
    const seq = ++qcLoadSeq.current; // any newer call supersedes this one
    const superseded = () => qcLoadSeq.current !== seq;
    setQcLoading(true);
    setQcError("");
    setQcScan(null);
    let data;
    try {
      let url = `${API_BASE}/api/projects/${project}/qc_summary${refresh ? "?refresh=1" : ""}`;
      for (;;) {
        const res = await fetch(url);
        if (superseded()) return;
        if (!res.ok) {
          const msg = await res.json().catch(() => ({}));
          setQcError(msg.detail || "QC summary failed");
          setQcScan(null);
          setQcLoading(false);
          return;
        }
        data = await res.json();
        if (superseded()) return;
        if (data && data.status === "scanning") {
          setQcScan({ done: data.done || 0, total: data.total });
          await new Promise((resolve) => setTimeout(resolve, 1500));
          if (superseded()) return;
          url = `${API_BASE}/api/projects/${project}/qc_summary`;
          continue;
        }
        break;
      }
    } catch (err) {
      if (superseded()) return;
      setQcError(String(err?.message || err));
      setQcScan(null);
      setQcLoading(false);
      return;
    }
    setQcScan(null);
    const rows = Array.isArray(data) ? data : (data && data.rows) || [];
    setQcRows(rows);
    setQcRenderCap(QC_RENDER_CHUNK);
    // Surface which of these samples already have a Kraken run, so the table
    // can offer a "Krona" button alongside the "Kraken ID" (run) button.
    loadProjectKrakenDirs(project);
    // Hydrate the exclusion checkboxes from the persisted list so re-opening
    // a project shows what's actually saved on disk (no more silent drift
    // between the GUI's checkbox state and what Step 2 will honor).
    try {
      const exRes = await fetch(`${API_BASE}/api/projects/${project}/qc_exclude`);
      if (superseded()) return;
      if (exRes.ok) {
        const exData = await exRes.json();
        const samples = new Set(exData.samples || []);
        const map = {};
        rows.forEach((row) => {
          const sample = sampleKey(row);
          if (sample && samples.has(sample)) {
            map[excludeKey(row)] = true;
          }
        });
        if (superseded()) return;
        setExcluded(map);
      }
    } catch (_) {
      // Non-fatal — the table just shows everything unchecked.
    }
    // The reference a run would use, read back from what Step 1 did — but only
    // when the Results rows agree on one. In FMDV mode they do not: each sample
    // sits on its nearest lineage, so taking the FIRST row's reference put a
    // lineage beside Run that nothing had chosen, and the pill made the screen
    // read as though the comparison reference were settled. Worse, it silenced
    // the one message that says what to do ("Choose the lineage to compare on
    // first: box 0"), leaving the mixed-set veto as the only thing on screen
    // (an FMD panel, 18 December 2026). Several references = no answer here;
    // box 0 is where the choice is made.
    if (!reference) {
      const known = [...new Set(rows
        .map((r) => normalizeReferenceName(r.Reference))
        .filter((r) => r && references.some((ref) => ref.name === r)))];
      if (known.length === 1) {
        setReference(known[0]);
      }
    }
    try {
      const lockRes = await fetch(`${API_BASE}/api/projects/${project}/reference_lock`);
      if (superseded()) return;
      if (lockRes.ok) {
        const lock = await lockRes.json();
        setRefLock(lock);
        if (lock.references && lock.references.length === 1) {
          setReference(lock.references[0]);
          if (!importReference) {
            setImportReference(lock.references[0]);
          }
        }
      }
    } catch {
      setRefLock({ references: [] });
    }
    try {
      const editsRes = await fetch(`${API_BASE}/api/projects/${project}/step1/edits`);
      if (superseded()) return;
      if (editsRes.ok) {
        const edits = await editsRes.json();
        setStep1Edits(edits || {});
        const editedCount = Object.values(edits || {}).filter((e) => e?.edited).length;
        setStep1EditedCount(editedCount);
      } else {
        setStep1Edits({});
        setStep1EditedCount(0);
      }
    } catch {
      setStep1Edits({});
      setStep1EditedCount(0);
    }
    setQcLoading(false);
  }

  // Which comparison to open by default. This MUST agree with the backend
  // resolver (_resolve_step2_output_dir): an explicit run_id always wins there,
  // so sending runs[0].run_id unconditionally would pin the pane to the newest
  // folder even when that folder is a staging directory holding nothing but
  // loose VCFs — reintroducing, from this side, the exact blank pane the
  // resolver exists to prevent. Runs arrive newest-first, so find() is "newest
  // that qualifies". Older backends send neither field: both find()s miss and
  // the previous behaviour stands.
  // Timestamp, then the name someone gave the comparison. The two arrive split
  // because formatting the folder name wholesale cannot work once labels exist:
  // replacing every underscore with a space turned
  // "2026-05-28_14-55-36_HPAI_D1-1_AZ-dairy" into "…HPAI D1-1 AZ-dairy", which
  // is not what anyone typed. Falls back to the raw id on older backends.
  function step2RunTitle(r) {
    if (r.run_id === "legacy") return "Legacy (flat)";
    if (!r.stamp) return r.run_id.replace(/_/g, " ");
    const when = r.stamp.replace(/_/g, " ");
    return r.label ? `${when} — ${r.label}` : when;
  }

  // What a comparison holds, spelled out in the dropdown. The state is derived
  // server-side from the folder itself, so it reads the same for a run made at
  // the command line as for one the GUI launched. Before this, a folder that had
  // staged its VCFs and then never started looked identical here to a finished
  // comparison, which is how one came to be selected by default and reported as
  // having no outputs.
  function step2RunStateSuffix(r) {
    const n = r.staged_vcfs || 0;
    const vcfs = n ? n.toLocaleString() : "";
    // Said first: a run that failed after vsnp3 wrote its zip of the starting
    // VCFs holds a file, so its state reads "results".
    if (r.status === "failed" && r.state !== "running") {
      return ` · failed${r.group_count > 0 ? ` (${r.group_count} groups written)` : ""}`;
    }
    // A middle dot, not another em dash: the em dash already separates the
    // stamp from the label someone gave the run, and "14-55-36 — AZ-dairy —
    // 3 groups" makes the reader work out which half is the name.
    switch (r.state) {
      case "results":
        return r.group_count > 0 ? ` · ${r.group_count} groups` : " · results";
      case "running":
        return " · running now";
      case "staged":
        return ` · staged, never ran${vcfs ? ` (${vcfs} VCFs waiting)` : ""}`;
      case "interrupted":
        return ` · interrupted${vcfs ? ` (${vcfs} VCFs staged)` : ""}`;
      case "empty":
        return " · empty";
      case "unreadable":
        return " · could not be read";
      default:
        // Older backend, no state field: keep exactly what it used to show.
        return (r.status === "ok" ? " ✓" : r.status === "failed" ? " ✗" : r.status === "running" ? " …" : "")
             + (r.group_count > 0 ? ` (${r.group_count} groups)` : "");
    }
  }

  // FMDV mode splits the comparisons by kind: VP1 tree runs belong to the VP1
  // tab, vsnp3 comparisons to the Genome SNPs tabs. The selected run follows
  // the tab, newest of its kind.
  // One line for a reference-choice set: what was chosen, how many samples it
  // holds results for, and when they were made.
  function step1SetTitle(r) {
    const when = r.when ? new Date(r.when * 1000) : null;
    const stamp = when && !Number.isNaN(when.getTime())
      ? ` · ${when.toLocaleDateString()} ${when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`
      : "";
    const n = r.samples || 0;
    return `${r.label} · ${n} sample${n === 1 ? "" : "s"}${stamp}`;
  }

  const isVp1Run = (r) => /_VP1-tree(?:-|$)/.test(r?.run_id || "");
  const vp1Runs = useMemo(() => step2Runs.filter(isVp1Run), [step2Runs]);
  const genomeRuns = useMemo(() => (fmdvOn ? step2Runs.filter((r) => !isVp1Run(r)) : step2Runs), [step2Runs, fmdvOn]);
  useEffect(() => {
    if (!fmdvOn || !step2Runs.length) return;
    const cur = step2Runs.find((r) => r.run_id === step2SelectedRun);
    const wantVp1 = step2Mode === "vp1";
    if (cur && isVp1Run(cur) === wantVp1) return;
    const pool = wantVp1 ? vp1Runs : genomeRuns;
    if (pool.length) setStep2SelectedRun(pool[0].run_id);
  }, [fmdvOn, step2Mode, step2Runs, step2SelectedRun, vp1Runs, genomeRuns]);

  function pickDefaultRun(runs) {
    const live = runs.find((r) => r.live);
    if (live) return live.run_id;
    const withResults = runs.find((r) => r.has_results);
    if (withResults) return withResults.run_id;
    return runs[0].run_id;
  }

  async function loadStep2Runs(autoSelectLatest = false) {
    if (!selectedProject) return;
    // Project guard: this is called from completion callbacks whose closures
    // were captured at job START, and from the switch cascade — a slow
    // response must neither write another project's run list nor trigger an
    // outputs load for it. The ref is the live selection; the closure is not.
    const proj = selectedProject;
    const stale = () => selectedProjectRef.current !== proj;
    setStep2RunsError("");
    try {
      const res = await fetch(`${API_BASE}/api/projects/${proj}/step2/runs`);
      if (stale()) return;
      if (!res.ok) {
        let detail = "";
        try { detail = (await res.json()).detail || ""; } catch { /* not JSON */ }
        if (stale()) return;
        setStep2RunsError(
          detail || `Could not list this project's comparisons (HTTP ${res.status}).`
        );
        return;
      }
      const runs = await res.json();
      if (stale()) return;
      setStep2Runs(runs);
      if (autoSelectLatest) {
        // Exactly ONE outputs load per settled selection. Setting the state
        // fires the [step2SelectedRun] effect, which loads outputs — so this
        // function must NOT also call loadStep2Outputs() for that case, and
        // the project-switch effect must not either (it used to, which ran
        // the whole cascade 2–3 times per click, once with the PREVIOUS
        // project's run id). The direct call below covers the two cases the
        // effect cannot: the pick equals the current value (no state change,
        // no effect), and a zero-runs project (legacy flat layout).
        //
        // Compared against the LIVE selection (the ref), not this closure's
        // render-time value: a completion callback holds the selection as of
        // job start, and comparing against that could skip a needed load or
        // silently swap the pane's contents under an unchanged dropdown. The
        // pick is passed, not left to loadStep2Outputs' default: that default
        // is this closure's run too, which on a switch to a zero-runs project
        // was the PREVIOUS project's comparison.
        const pick = runs.length > 0 ? pickDefaultRun(runs) : null;
        if (pick === step2SelectedRunRef.current) {
          loadStep2Outputs(pick);
        } else {
          setStep2SelectedRun(pick);
        }
      }
      return runs;
    } catch {
      if (stale()) return;
      // A timeout lands here, and silence was the bug: on a project with
      // hundreds of comparisons this request can outlive the proxy's read
      // timeout, and the only symptom was a dropdown that never appeared.
      setStep2RunsError(
        "Could not list this project's comparisons — the request did not complete. " +
        "On a project with hundreds of them it may have timed out. Retry to try again."
      );
    }
  }

  // The Step 2 Results Refresh button. It re-lists the comparisons, not only
  // the selected one's files: a comparison run from the command line since the
  // list was read reached the dropdown only on a project switch, so Refresh
  // after running one showed the old list. A comparison that appeared since
  // the last listing is selected (newest first) — that is what the click is
  // for; otherwise the selection stays and its files are read again. Awaits
  // the outputs load itself so the button's counter runs until the pane is
  // filled; the [step2SelectedRun] effect sees that load and skips its own.
  async function refreshStep2Results() {
    if (!selectedProject) return;
    const proj = selectedProject;
    const known = new Set(step2Runs.map((r) => r.run_id));
    const runs = await loadStep2Runs(false);
    if (!runs || selectedProjectRef.current !== proj) return;
    const current = step2SelectedRunRef.current;
    const added = known.size > 0 ? runs.find((r) => !known.has(r.run_id)) : null;
    let pick = current;
    if (added) {
      pick = added.run_id;
    } else if (!runs.some((r) => r.run_id === current)) {
      // The selected comparison is gone (removed on disk), or nothing was
      // listed before: the same pick a project switch makes.
      pick = runs.length > 0 ? pickDefaultRun(runs) : null;
    }
    if (pick !== current) setStep2SelectedRun(pick);
    await loadStep2Outputs(pick);
  }

  async function loadStep2Outputs(runId = step2SelectedRun) {
    if (!selectedProject) return;
    // Supersede guard (same pattern as qcLoadSeq): a slower older call must
    // never write its response over a newer one's. Checked after every await.
    // Project staleness is part of the SAME predicate — sequence order alone
    // is not enough, because a late call started for a previously-viewed
    // project takes a NEWER sequence number and would otherwise win.
    const proj = selectedProject;
    const mySeq = ++step2OutSeqRef.current;
    step2OutStartedRef.current = `${proj}\n${runId || ""}`;
    const superseded = () =>
      step2OutSeqRef.current !== mySeq || selectedProjectRef.current !== proj;
    setStep2OutputsError("");
    const runParam = runId ? `?run_id=${encodeURIComponent(runId)}` : "";
    const res = await fetch(`${API_BASE}/api/projects/${proj}/step2_outputs${runParam}`);
    if (superseded()) return;
    if (!res.ok) {
      const msg = await res.json();
      if (superseded()) return;
      setStep2OutputsError(msg.detail || "Failed to load Step 2 outputs");
      return;
    }
    const data = await res.json();
    if (superseded()) return;
    let groups = [];
    if (Array.isArray(data)) {
      setStep2Outputs(data);
      setStep2Groups([]);
      setStep2EmptyReason(null);
      setStep2Failure("");
    } else {
      setStep2EmptyReason(data.empty_reason || null);
      setStep2Failure(data.failure || "");
      setStep2Outputs(data.top || []);
      groups = data.groups || [];
      setStep2Groups(groups);
    }
    setStep2OutputsFor(proj);
    loadStep2Groupings({ stale: superseded });
    await loadStep2VcfCount(proj, superseded);
    if (superseded()) return;
    if (groups.length) {
      loadPosthocStatuses(groups, { stale: superseded });
    } else {
      setPosthocStatus({});
    }
  }

  // The folder's totals (step2/vcf_count), and the only writer of them. Read
  // with the Step 2 outputs, and by the sample list's Refresh on its own.
  async function loadStep2VcfCount(proj, stale) {
    const mySeq = ++step2CountSeqRef.current;
    const old = () => step2CountSeqRef.current !== mySeq || stale();
    const countRes = await fetch(`${API_BASE}/api/projects/${proj}/step2/vcf_count`);
    if (old()) return;
    if (countRes.ok) {
      const countData = await countRes.json();
      if (old()) return;
      setStep2VcfCount(countData.count || 0);
      setStep2EditedCount(countData.edited_count || 0);
      setStep2ComparisonCount(
        typeof countData.comparison === "number" ? countData.comparison : (countData.count || 0)
      );
      setStep2ExcludedCount(countData.excluded || 0);
      setStep2Composition(Array.isArray(countData.composition) ? countData.composition : []);
      setStep2DupDbs(countData.duplicates_across_dbs || 0);
      setStep2DupProject(countData.duplicates_with_project || 0);
    } else {
      setStep2EditedCount(0);
      setStep2ComparisonCount(0);
      setStep2ExcludedCount(0);
      setStep2Composition([]);
      setStep2DupDbs(0);
      setStep2DupProject(0);
    }
  }

  // Refresh beside the sample list. The folder is the user's as much as the
  // app's: a VCF copied in on the command line showed only after a reload of
  // the whole page, because nothing here knew to look again. Reads the listing
  // and everything drawn from it (marks, groups, totals, the Step 1 pane's
  // count), and says what changed.
  async function refreshStep2List() {
    const proj = selectedProject;
    if (!proj || step2RereadBusy) return;
    const here = () => selectedProjectRef.current === proj;
    const before = vcfSourceSamples.map((s) => s.filename);
    setStep2Reread({ project: proj, since: Date.now() });
    // The Step 1 pane lists the samples missing from the folder. A read of
    // every sample, so it is not waited for.
    loadStep1Status();
    const [listed] = await Promise.allSettled([
      loadVcfSourceSamples(),
      loadStep2VcfCount(proj, () => !here()),
      loadVcfsFolder(proj),
    ]);
    const rows = listed.status === "fulfilled" ? listed.value : null;
    setStep2Reread((cur) => {
      if (!cur || cur.project !== proj) return cur;
      // A listing that failed is reported by the list itself, with Try again.
      if (!rows) return null;
      const was = new Set(before);
      const now = new Set(rows.map((s) => s.filename));
      return {
        project: proj,
        at: new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }),
        added: [...now].filter((f) => !was.has(f)),
        gone: before.filter((f) => !now.has(f)),
      };
    });
    if (!rows || !here()) return;
    // The header and the project's card carry the folder's counts too. Set here,
    // by the backend's own rule (_count_vcf_database), rather than by listing
    // every project again, which takes minutes cold.
    const files = rows.map((s) => s.filename);
    const counts = {
      step2_vcfs: files.filter((f) => f.endsWith(".vcf")).length,
      vcfs_count: files.filter((f) => /_zc\.vcf(\.gz)?$/.test(f)).length,
    };
    setProjects((ps) => ps.map((p) => (p.name === proj ? { ...p, ...counts } : p)));
  }

  // Which references the comparison set was actually called against, and what
  // can be done about the ones that do not belong. Cheap on a warm cache (the
  // backend keys each entry by its stat signature), so it rides along with
  // every refresh of the set rather than hiding behind a button the user has
  // to know to press.
  async function loadStep2ReferenceAudit() {
    if (!selectedProject) { setStep2RefAudit(null); return; }
    const proj = selectedProject;
    const stale = () => selectedProjectRef.current !== proj;
    setStep2RefAuditBusy(true);
    try {
      const res = await fetch(`${API_BASE}/api/projects/${proj}/step2/reference_audit`);
      if (stale()) return;
      if (!res.ok) {
        const msg = await res.json().catch(() => ({}));
        if (stale()) return;
        setStep2RefAudit({ error: msg.detail || `HTTP ${res.status}`, mixed: false });
        return;
      }
      const audit = await res.json();
      if (stale()) return;
      setStep2RefAudit(audit);
    } catch (e) {
      if (stale()) return;
      // A failed check must not become a silent veto: report it and let the
      // run proceed rather than blocking on our own inability to look.
      setStep2RefAudit({ error: e?.message || "network error", mixed: false });
    } finally {
      if (!stale()) setStep2RefAuditBusy(false);
    }
  }

  async function fixStep2References(action, samples) {
    if (!selectedProject) return;
    if (action !== "forget" && (!samples || !samples.length)) return;
    setStep2RefFixBusy(action);
    try {
      const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step2/reference_audit/fix`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, samples })
      });
      if (!res.ok) {
        const msg = await res.json().catch(() => ({}));
        askOnPage({ notice: true, message: `Could not repair the comparison set: ${msg.detail || `HTTP ${res.status}`}` });
        return;
      }
      const data = await res.json();
      if (data.audit) setStep2RefAudit(data.audit);
      if (data.skipped && data.skipped.length) {
        askOnPage({ notice: true, message: `${data.skipped.length} sample(s) were skipped — the audit no longer lists them ` +
          `under this action, or the file could not be written:\n\n${data.skipped.slice(0, 20).join("\n")}` });
      }
      // The set changed on disk: re-pull the counts and the browse list.
      await loadVcfSourceSamples();
      await loadStep2Outputs();
    } finally {
      setStep2RefFixBusy("");
    }
  }

  // The sample list's requests, tracked, so the list can say what it is still
  // waiting for — with the standard counter — and what could not be read.
  // They used to land in silence: on shared storage the metadata names came
  // half a minute after the rows, and a remove list that failed to load
  // looked exactly like one that removes nothing. `pending` counts, so a key
  // asked for twice is waited on until both answers are in.
  function step2LoadBegin(proj, key) {
    setStep2ListLoad((prev) => {
      const same = prev && prev.project === proj;
      const waiting = same && Object.keys(prev.pending).length > 0;
      const pending = { ...(same ? prev.pending : {}) };
      pending[key] = (pending[key] || 0) + 1;
      const failed = { ...(same ? prev.failed : {}) };
      delete failed[key];
      const done = { ...(same ? prev.done : {}) };
      return { project: proj, since: waiting ? prev.since : Date.now(), pending, failed, done };
    });
  }

  function step2LoadEnd(proj, key, error = "") {
    setStep2ListLoad((prev) => {
      if (!prev || prev.project !== proj) return prev;
      const pending = { ...prev.pending };
      if (pending[key] > 1) pending[key] -= 1; else delete pending[key];
      const failed = { ...prev.failed };
      const done = { ...prev.done };
      if (error) failed[key] = error; else { delete failed[key]; done[key] = true; }
      return { ...prev, pending, failed, done };
    });
  }

  // One tracked GET: the parsed body, or null when it failed (the reason is
  // kept for the list to show) or the project changed while it was out.
  async function step2ListFetch(proj, key, url) {
    step2LoadBegin(proj, key);
    let error = "";
    try {
      const res = await fetch(url);
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        error = body && body.detail ? `HTTP ${res.status}: ${body.detail}` : `HTTP ${res.status}`;
        return null;
      }
      const data = await res.json();
      return selectedProjectRef.current === proj ? data : null;
    } catch (e) {
      error = (e && e.message) || String(e);
      return null;
    } finally {
      step2LoadEnd(proj, key, error);
    }
  }

  // The rows it read, or null when the listing failed or the user moved on.
  async function loadVcfSourceSamples() {
    if (!selectedProject) return null;
    const proj = selectedProject;
    // Held from here until the requests after the listing have gone out, so
    // the wait is one wait: without it, the counter went back to 0s when the
    // listing landed and the remove list and metadata names had yet to start.
    step2LoadBegin(proj, "list");
    try {
      const samples = await step2ListFetch(proj, "samples", `${API_BASE}/api/projects/${proj}/step2/vcf_database/samples`);
      if (selectedProjectRef.current !== proj) return null;   // the user has moved on
      if (samples) {
        setVcfSourceSamples(samples);
        // step2VcfCount has ONE writer (loadStep2VcfCount, from step2/vcf_count).
        // Setting it here as well made the headline flip between two populations
        // depending on which request answered last.
      }
      // Each begins its own wait before its first await, so all are pending
      // by the time the cascade's own hold is let go.
      loadStep2ReferenceAudit();
      loadStep2BuildExclusions();
      loadStep2QcExclusions();
      loadStep2Blocklist();
      loadStep2PanelAccessions();
      loadProjectNameAliases();
      loadStep2Panels();
      return samples;
    } finally {
      step2LoadEnd(proj, "list");
    }
  }

  // Per-panel sample lists for every reference DB matching this project's
  // reference — ticked or not. Drives the Build tab's checkbox counts and, for
  // an unticked panel, the run-time "leave these out" set.
  async function loadStep2Panels() {
    if (!selectedProject) { setStep2PanelSamples({}); return; }
    const proj = selectedProject;
    // On failure the Build tab falls back to sample_count; the list says so.
    const data = await step2ListFetch(proj, "panels", `${API_BASE}/api/projects/${proj}/step2/panels`);
    if (!data) return;
    const map = {};
    (data.panels || []).forEach((p) => { map[p.path] = p.samples || []; });
    setStep2PanelSamples(map);
  }

  // Pull the Step 1 QC exclusions so the build list can pre-check (and lock)
  // samples the user already dropped in Step 1 Results.
  async function loadStep2QcExclusions() {
    if (!selectedProject) { setStep2QcExcluded({}); return; }
    const proj = selectedProject;
    const data = await step2ListFetch(proj, "step1", `${API_BASE}/api/projects/${proj}/qc_exclude`);
    if (!data) return;
    const map = {};
    (data.samples || []).forEach((s) => { map[s] = true; });
    setStep2QcExcluded(map);
  }

  // Tier A: the reference-level permanent blocklist for this project's
  // reference. Shown locked in the build list; never included in an analysis.
  async function loadStep2Blocklist() {
    if (!selectedProject) {
      setStep2Blocklist({});
      setStep2BlocklistSources([]);
      setStep2BlocklistWhere({});
      setStep2BlocklistRefDir("");
      setStep2BlocklistClosed([]);
      return;
    }
    const proj = selectedProject;
    const data = await step2ListFetch(proj, "remove", `${API_BASE}/api/projects/${proj}/step2/blocklist`);
    if (!data) return;
    const map = {};
    (data.samples || []).forEach((s) => { map[s] = true; });
    setStep2Blocklist(map);
    setStep2BlocklistIneffective(data.ineffective || []);
    setStep2BlocklistSources(data.sources || []);
    setStep2BlocklistWhere(data.where || {});
    setStep2BlocklistRefDir(data.reference_dir || "");
    setStep2BlocklistClosed(data.closed || []);
  }

  async function loadProjectNameAliases() {
    if (!selectedProject) { setProjectNameAliases({}); return; }
    const proj = selectedProject;
    // On failure the filters fall back to the names as stored; the list says so.
    const data = await step2ListFetch(proj, "names", `${API_BASE}/api/projects/${encodeURIComponent(proj)}/name-aliases`);
    if (!data) return;
    setProjectNameAliases(data.aliases || {});
    setProjectNameDisplay(data.display || {});
    setProjectNameSource({ project: proj, file: data.metadata_file || "", rows: data.metadata_rows || 0 });
  }

  // Read the groups, asking again while the backend still has VCFs to read
  // (each request reads for a bounded time, so none outlasts a proxy).
  // `gen` is the effect's claim: a newer one (another project, a changed
  // threshold) supersedes this load; without it both would keep polling.
  async function loadSampleGroups(gen) {
    const proj = selectedProject;
    const current = () => gen === sampleGroupsGenRef.current && selectedProjectRef.current === proj;
    try {
      if (!proj) { setSampleGroups(null); return; }
      const qs = new URLSearchParams({
        qual_threshold: String(s2QualThreshold),
        mq_threshold: String(s2MqThreshold),
        no_filters: s2NoFilters ? "true" : "false",
        hash_groups: s2HashGroups ? "true" : "false",
      });
      for (let round = 0; round < 60; round++) {
        const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(proj)}/step2/sample-groups?${qs}`);
        if (!current()) return;
        if (!res.ok) {
          setSampleGroups({ project: proj, available: false, reason: `the request failed (HTTP ${res.status})` });
          return;
        }
        const data = await res.json();
        if (!current()) return;
        setSampleGroups({ ...data, project: proj });
        if (!data.pending) return;
      }
    } catch (e) {
      if (current()) setSampleGroups({ project: proj, available: false, reason: String(e) });
    } finally {
      // However the wait ends (groups, a refusal, an error), its counter stops.
      if (current()) setSampleGroupsWait(null);
    }
  }

  // Does `name` — or the other name Step 2 shows for it — contain `q`?
  // `q` is already lower-cased by every caller.
  function nameMatches(name, q) {
    const n = String(name || "");
    if (n.toLowerCase().includes(q)) return true;
    const others = projectNameAliases[n];
    return Array.isArray(others) && others.some((o) => String(o).toLowerCase().includes(q));
  }

  // Accessions backed by an enabled reference panel — override Step 1 exclusions.
  async function loadStep2PanelAccessions() {
    if (!selectedProject) { setStep2PanelAccessions({}); return; }
    const proj = selectedProject;
    const data = await step2ListFetch(proj, "panelAcc", `${API_BASE}/api/projects/${proj}/step2/panel-accessions`);
    if (!data) return;
    const map = {};
    (data.samples || []).forEach((s) => { map[s] = true; });
    setStep2PanelAccessions(map);
  }

  // Step 2 build-list exclusions: a separate, Step-2-only removal set. Hydrate
  // from the backend so checkboxes survive reloads.
  async function loadStep2BuildExclusions() {
    if (!selectedProject) { setStep2BuildExcluded({}); return; }
    const proj = selectedProject;
    const data = await step2ListFetch(proj, "ticked", `${API_BASE}/api/projects/${proj}/step2/build-exclusions`);
    if (!data) return;
    const map = {};
    (data.samples || []).forEach((s) => { map[s] = true; });
    setStep2BuildExcluded(map);
  }

  async function _persistStep2BuildExclusions(map) {
    if (!selectedProject) return;
    const samples = Object.keys(map).filter((k) => map[k]);
    try {
      await fetch(`${API_BASE}/api/projects/${selectedProject}/step2/build-exclusions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ samples }),
      });
    } catch (e) { /* best-effort; debounced retry on next toggle */ }
  }

  function toggleStep2Row(key) {
    setStep2OpenRows((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key); else next.add(key);
      return next;
    });
  }

  // List only one group's samples, from a chip anywhere in the pane — or, when
  // the list already shows just that group, every sample again.
  function showStep2Group(group) {
    if (vcfSourceOpen && vcfSourceFilter.trim().toLowerCase() === group.toLowerCase()) {
      setVcfSourceFilter("");
      return;
    }
    setVcfSourceFilter(group);
    setTimeout(() => {
      if (step2ListRef.current) step2ListRef.current.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 60);
  }

  function toggleStep2BuildExcluded(sample, checked) {
    setStep2BuildExcludedMany([sample], checked);
  }

  function setStep2BuildExcludedMany(samples, checked) {
    if (!step2TicksReady) return;   // see step2TicksReady
    setStep2BuildExcluded((prev) => {
      const next = { ...prev };
      samples.forEach((s) => { next[s] = checked; });
      if (step2BuildExcludeTimerRef.current) clearTimeout(step2BuildExcludeTimerRef.current);
      step2BuildExcludeTimerRef.current = setTimeout(() => {
        step2BuildExcludeTimerRef.current = null;
        _persistStep2BuildExclusions(next);
      }, 400);
      return next;
    });
  }

  // Parse the run's vSNP3 summary into {groupName: [sample names]} so the
  // Step 2 Results search can filter groups by sample (incl. metadata in the
  // name). Loaded alongside Step 2 outputs.
  async function loadStep2Groupings({ stale = null } = {}) {
    if (!selectedProject) { setStep2Groupings({}); return; }
    const runParam = step2SelectedRun ? `?run_id=${encodeURIComponent(step2SelectedRun)}` : "";
    const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step2/groupings${runParam}`);
    // The parent cascade's supersede predicate: a stale response must not
    // overwrite the groupings a newer cascade already wrote.
    if (stale && stale()) return;
    if (res.ok) {
      const data = await res.json();
      if (stale && stale()) return;
      setStep2Groupings(data.groups || {});
    } else {
      setStep2Groupings({});
    }
  }

  async function loadPosthocStatuses(groups, { merge = false, stale = null } = {}) {
    if (!selectedProject) return null;
    const isStale = () => Boolean(stale && stale());
    // Groups belong to a specific step2 run; pass run_id so the backend looks
    // under step2/<run_id>/<group> (not step2/<group>, which no longer exists).
    const runParam = step2SelectedRun ? `&run_id=${encodeURIComponent(step2SelectedRun)}` : "";
    const statusMap = {};
    // One batched request for every group, when the backend has it — the
    // per-group loop below cost 63 round trips through the OnDemand proxy per
    // Step 2 Results load on a 63-group run, and again per 3 s poll tick. The
    // probe result is remembered so an older backend costs one 404, once.
    if (posthocBatchSupportRef.current !== false) {
      try {
        const res = await fetch(
          `${API_BASE}/api/projects/${selectedProject}/posthoc/status_all?tool=snp_analysis${runParam}`
        );
        if (res.ok) {
          posthocBatchSupportRef.current = true;
          const data = await res.json();
          if (isStale()) return null;
          const all = data.groups || {};
          // Filter to the requested groups so merge semantics stay exactly
          // what the per-group loop produced (a single-group refresh must not
          // clobber unrelated entries with a full replace).
          for (const g of groups) {
            // A requested group ABSENT from the scan is gone from disk (the
            // run was deleted mid-poll): report it not-running with no
            // outputs, so a merge cannot preserve a phantom "running" chip
            // and the poll's transition check can see it stop.
            statusMap[g.name] = all[g.name] || { running: false, outputs: [] };
          }
          setPosthocStatus((prev) => (merge ? { ...prev, ...statusMap } : statusMap));
          return statusMap;
        }
        if (res.status === 404) posthocBatchSupportRef.current = false;
      } catch {
        // fall through to the per-group loop
      }
    }
    await Promise.all(
      groups.map(async (group) => {
        try {
          const res = await fetch(
            `${API_BASE}/api/projects/${selectedProject}/posthoc/status?group=${encodeURIComponent(group.name)}&tool=snp_analysis${runParam}`
          );
          if (!res.ok) return;
          const data = await res.json();
          statusMap[group.name] = data;
        } catch {
          // ignore
        }
      })
    );
    if (isStale()) return null;
    // merge: keep other groups' statuses when refreshing just one (post-run),
    // so their "posthoc ready" chips don't vanish. Full loads replace.
    setPosthocStatus((prev) => (merge ? { ...prev, ...statusMap } : statusMap));
    return statusMap;
  }

  async function runPosthoc(groupName) {
    if (!selectedProject) return;
    setPosthocRunError("");
    const scope = posthocScopeByGroup[groupName] || "all";
    const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/posthoc/run`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ group: groupName, tool: "snp_analysis", scope, run_id: step2SelectedRun || null })
    });
    if (!res.ok) {
      const msg = await res.json().catch(() => ({}));
      setPosthocRunError(msg.detail || "Failed to start SNP analysis");
      askOnPage({ notice: true, message: msg.detail || "Failed to start SNP analysis" });
      return;
    }
    loadPosthocStatuses([{ name: groupName }], { merge: true });
  }

  function downloadOutput(path, downloadName) {
    if (!selectedProject) return;
    const nameParam = downloadName ? `&download_name=${encodeURIComponent(downloadName)}` : "";
    const url = `${API_BASE}/api/projects/${selectedProject}/download-file?path=${encodeURIComponent(path)}${nameParam}`;
    window.open(url, "_blank");
  }

  function previewXlsx(path) {
    if (!selectedProject || !path) return;
    const url = `${API_BASE}/api/projects/${selectedProject}/preview-xlsx?path=${encodeURIComponent(path)}`;
    window.open(url, "_blank", "noopener");
  }

  // Open a project file in a new tab via the existing inline-download endpoint.
  // Optional `project` arg lets post-hoc cross-project rows view files for a
  // project other than the currently-selected one.
  function viewInline(path, project) {
    const proj = project || selectedProject;
    if (!proj || !path) return;
    const url = `${API_BASE}/api/projects/${encodeURIComponent(proj)}/download-file?path=${encodeURIComponent(path)}&inline=1`;
    window.open(url, "_blank", "noopener");
  }

  // Copy a block of text (a sample list, typically) to the clipboard. The
  // textarea beside the button is the fallback the user can always select by
  // hand, so a clipboard denial here is reported and nothing more.
  async function copyText(text) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch (err) {
      askOnPage({ notice: true, message: "The browser would not give the page clipboard access — "
        + "select the list in the box and copy it by hand." });
    }
  }

  // Copy an absolute path to clipboard with a brief confirmation. Used in
  // place of the legacy "open folder in OS file manager" buttons, which were
  // a no-op under OOD (xdg-open on the server has no display, the user is
  // on a remote browser). The path is still actionable — paste into the OOD
  // Files app or scp.
  async function copyPathToClipboard(path, label) {
    if (!path) return;
    try {
      await navigator.clipboard.writeText(path);
      askOnPage({ notice: true, message: `Copied path to clipboard:\n${path}\n\nPaste into the OOD Files app or scp from a terminal.` });
    } catch (err) {
      askOnPage({ title: "Copy", message: `Copy this path (${label || "path"}):`, copyText: path });
    }
  }

  // Decide which preview button (if any) to render for a given output path.
  // The legacy "Open" button calls /api/projects/<p>/open which shells out
  // via xdg-open — useless in the web flow. So we replace it with browser-
  // native previews when we can:
  //   - xlsx/xlsm → formatted preview via /preview-xlsx (color-preserving)
  //   - tre/nwk   → tree viewer (existing button)
  //   - any text-ish / image / pdf / html → /download-file?inline=1 (new tab)
  //   - zip / bam / binary archives → no View button (DL only)
  function fileViewMode(path) {
    const p = (path || "").toLowerCase();
    if (/\.(xlsx|xlsm)$/.test(p)) return "xlsx";
    if (/\.(tre|nwk)$/.test(p)) return "tree";
    if (/\.(html?|fasta|fa|fna|nexus|nex|vcf|txt|tsv|csv|log|json|jsonl|ndjson|yaml|yml|md|pdf|png|jpe?g|gif|svg|webp)$/.test(p)) return "inline";
    return "none";
  }

  async function runBootstrap() {
    const res = await fetch(`${API_BASE}/api/bootstrap`, { method: "POST" });
    if (!res.ok) {
      const msg = await res.json();
      askOnPage({ notice: true, message: msg.detail || "Bootstrap failed to start" });
      return;
    }
    const data = await res.json();
    setJobId(data.job_id);
  }

  // Query string carrying the active Step 1 Results filters so a download
  // matches what's on screen (date range + name filter). Empty filters are
  // omitted; the backend treats absent params as "no filter".
  function qcExportQuery() {
    const params = new URLSearchParams();
    if (qcDateStart) params.set("start", qcDateStart);
    if (qcDateEnd) params.set("end", qcDateEnd);
    const q = qcFilter.trim();
    if (q) params.set("q", q);
    const s = params.toString();
    return s ? `?${s}` : "";
  }

  // Suffix for downloaded filenames so a date-scoped export is self-describing
  // in an email attachment (e.g. _2026-05-01_to_2026-05-31).
  function qcExportSuffix() {
    if (qcDateStart && qcDateEnd) return `_${qcDateStart}_to_${qcDateEnd}`;
    if (qcDateStart) return `_from_${qcDateStart}`;
    if (qcDateEnd) return `_through_${qcDateEnd}`;
    return "";
  }

  async function downloadQC() {
    if (!selectedProject) return;
    const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/qc_summary.csv${qcExportQuery()}`);
    if (!res.ok) return;
    const csv = await res.text();
    const blob = new Blob([csv], { type: "text/csv" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${selectedProject}_qc_summary${qcExportSuffix()}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  }

  async function downloadQcXlsx() {
    if (!selectedProject) return;
    const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/qc_summary.xlsx${qcExportQuery()}`);
    if (!res.ok) return;
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${selectedProject}_combined_excelworksheets${qcExportSuffix()}.xlsx`;
    a.click();
    URL.revokeObjectURL(url);
  }

  // Build the set of sample names currently flagged for exclusion. Reads from
  // refs so a debounced auto-save doesn't see stale closure state.
  function _collectExcludedSamples() {
    const samples = new Set();
    (qcRowsRef.current || []).forEach((row) => {
      const key = excludeKey(row);
      if (excludedRef.current[key]) {
        const sample = sampleKey(row);
        if (sample) samples.add(sample);
      }
    });
    return samples;
  }

  async function _persistExclusions(opts = {}) {
    if (!selectedProject) return { ok: false };
    const samples = _collectExcludedSamples();
    if (exclSavedFadeRef.current) {
      clearTimeout(exclSavedFadeRef.current);
      exclSavedFadeRef.current = null;
    }
    setExclSaveState({ phase: "saving", detail: "" });
    try {
      const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/qc_exclude`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ samples: Array.from(samples) }),
        ...(opts.keepalive ? { keepalive: true } : {})
      });
      if (!res.ok) {
        const msg = await res.json().catch(() => ({}));
        setExclSaveState({ phase: "error", detail: msg.detail || `HTTP ${res.status}` });
        return { ok: false };
      }
      setExclSaveState({ phase: "saved", detail: "" });
      // Step 2 reads its own copy of the exclusions, loaded once when the pane
      // loads. Without this refresh, un-excluding a sample in Step 1 Results
      // left Step 2 counting it as excluded AND re-asserting it in the run
      // payload — so the un-exclude was silently undone at dispatch.
      loadStep2QcExclusions();
      exclSavedFadeRef.current = setTimeout(() => {
        exclSavedFadeRef.current = null;
        setExclSaveState((s) => (s.phase === "saved" ? { phase: "idle", detail: "" } : s));
      }, 2500);
      return { ok: true, count: samples.size };
    } catch (e) {
      setExclSaveState({ phase: "error", detail: e.message || String(e) });
      return { ok: false };
    }
  }

  // Toggle handler: applies the change locally, then debounces a save so a
  // user click-storming through the QC table only POSTs once after they stop.
  // The save reports itself in the small status chip next to the QC actions;
  // there is no manual save button (a failed save shows a Retry there, and a
  // run re-sends the authoritative exclusion set regardless).
  function toggleExcluded(row, checked) {
    setExcluded((prev) => ({ ...prev, [excludeKey(row)]: checked }));
    if (excludeSaveTimerRef.current) {
      clearTimeout(excludeSaveTimerRef.current);
    }
    excludeSaveTimerRef.current = setTimeout(() => {
      excludeSaveTimerRef.current = null;
      _persistExclusions();
    }, 400);
  }

  // Flush any pending debounce and save now. Used by the failed-save Retry
  // chip and the pagehide flush.
  async function saveExclusions(opts = {}) {
    if (excludeSaveTimerRef.current) {
      clearTimeout(excludeSaveTimerRef.current);
      excludeSaveTimerRef.current = null;
    }
    return _persistExclusions(opts);
  }

  async function linkLocal(pathOverride = "") {
    const pathToUse = pathOverride || localPath;
    if (!selectedProject || !settingsReady || !pathToUse) return;
    return linkLocalPaths([pathToUse]);
  }

  // Symlink one or more server-side paths (files and/or directories) into the
  // project's download/. Returns the server's result, or null on failure.
  async function linkLocalPaths(paths) {
    if (!selectedProject || !settingsReady || !paths?.length) return null;
    setLinkLocalMsg(`Linking ${paths.length} item${paths.length !== 1 ? "s" : ""}…`);
    const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/link-local`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paths })
    });
    if (!res.ok) {
      let detail = `Link local failed (HTTP ${res.status})`;
      try {
        const msg = await res.json();
        if (msg?.detail) detail = msg.detail;
      } catch (_) { /* non-JSON error body */ }
      setLinkLocalMsg(detail);
      return null;
    }
    const data = await res.json();
    // The Ready to run list too, not only the projects: it used to keep its
    // old contents until Refresh was pressed.
    await Promise.all([loadAll(), loadInputs(selectedProject)]);
    // Say that the new files joined what was there: a second folder linked
    // after a first read as if it had replaced it, because this line counted
    // only the files just linked (SciComp, 21 December 2026).
    const nLinked = data.linked || 0;
    const nSamples = data.linked_samples || 0;
    const nBefore = data.fastq_before || 0;
    setLinkLocalMsg(
      [
        `${nLinked} file${nLinked !== 1 ? "s" : ""}`
          + (nLinked && nSamples ? ` (${nSamples} sample${nSamples !== 1 ? "s" : ""})` : "")
          + (nLinked && nBefore
            ? ` added to download/, joining the ${nBefore} already there`
            : " linked into download/"),
        data.already_present?.length ? `${data.already_present.length} already there` : null,
        data.skipped_not_fastq?.length ? `${data.skipped_not_fastq.length} skipped (not FASTQ)` : null,
        data.missing?.length ? `${data.missing.length} not found` : null
      ].filter(Boolean).join(" • ")
    );
    return data;
  }

  async function loadInputs(project) {
    if (!project) {
      setInputs({ files: [], total_bytes: 0, count: 0 });
      return;
    }
    setInputsLoading(true);
    try {
      const res = await fetch(`${API_BASE}/api/projects/${project}/inputs`);
      if (selectedProjectRef.current !== project) return;   // the user has moved on
      if (res.ok) {
        const data = await res.json();
        setInputs(data);
      } else {
        setInputs({ files: [], total_bytes: 0, count: 0 });
      }
    } catch (_) {
      if (selectedProjectRef.current !== project) return;
      setInputs({ files: [], total_bytes: 0, count: 0 });
    } finally {
      if (selectedProjectRef.current === project) setInputsLoading(false);
    }
  }

  // Load the last SRA download's per-accession outcome (empty buckets if none).
  async function loadSraReport(project) {
    if (!project) {
      setSraReport({ downloaded: [], already_in_step1: [], failed: [] });
      return;
    }
    try {
      const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/sra-download-report`);
      if (selectedProjectRef.current !== project) return;   // the user has moved on
      if (res.ok) {
        const data = await res.json();
        setSraReport({
          downloaded: data.downloaded || [],
          already_in_step1: data.already_in_step1 || [],
          failed: data.failed || [],
        });
      } else {
        setSraReport({ downloaded: [], already_in_step1: [], failed: [] });
      }
    } catch (_) {
      setSraReport({ downloaded: [], already_in_step1: [], failed: [] });
    }
  }

  // --- Project list inline sample browser (Kraken-GUI-style layout) -------
  // The arrow beside a project lists its samples beneath the name; each
  // sample expands to its Kraken results (Krona/report HTML open inline).
  async function loadProjData(project) {
    setProjData((m) => ({ ...m, [project]: { loading: true, samples: (m[project]?.samples || []), krakenDirs: (m[project]?.krakenDirs || []) } }));
    try {
      const [inRes, s1Res, kRes] = await Promise.all([
        fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/inputs`),
        fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/step1/samples`).catch(() => null),
        fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/kraken/samples`).catch(() => null),
      ]);
      const inData = inRes.ok ? await inRes.json() : { files: [] };
      const downloadSamples = groupPairedFiles(inData.files || []);
      let step1Samples = [];
      if (s1Res && s1Res.ok) {
        step1Samples = ((await s1Res.json()).samples || []).map((s) => ({
          sample: s.sample,
          isPair: !!s.is_pair,
          hasStep1: true,
          files: [],
          totalSize: 0,
          mtime: 0,
        }));
      }
      const samples = mergeProjectSamples(step1Samples, downloadSamples);
      let krakenDirs = [];
      if (kRes && kRes.ok) krakenDirs = (await kRes.json()).samples || [];
      setProjData((m) => ({ ...m, [project]: { loading: false, samples, krakenDirs } }));
    } catch (_) {
      setProjData((m) => ({ ...m, [project]: { loading: false, samples: [], krakenDirs: [] } }));
    }
  }

  // The arrow beside a project shows or hides its samples, and does nothing
  // else. Clicking the project itself only selects it (Tod, 2026-12-11: "When
  // I click on a project, I just want it to stay on that project"): it used
  // to open the sample list as well.
  async function toggleProjectExpand(project) {
    const willOpen = !projExpanded[project];
    setProjExpanded((m) => ({ ...m, [project]: willOpen }));
    if (willOpen && !projData[project]) loadProjData(project);
  }

  // Match a sample name to a Kraken output dir in either direction (Kraken may
  // have stripped more/less of the read-tag suffix than the download name).
  function krakenDirForSample(krakenDirs, sample) {
    if (!sample || !krakenDirs?.length) return null;
    if (krakenDirs.includes(sample)) return sample;
    const longer = krakenDirs.filter((d) => d.startsWith(`${sample}_`)).sort();
    if (longer.length) return longer[0];
    const shorter = krakenDirs.filter((d) => sample.startsWith(`${d}_`));
    if (shorter.length) return shorter.sort((a, b) => b.length - a.length)[0];
    return null;
  }

  // Fetch the list of Kraken output dirs for a project and cache it by name.
  // Used by the Step 1 results table to show a "Krona" button only on samples
  // that already have a Kraken run. Cheap (one request per project) and safe
  // to call repeatedly — it just refreshes the cached list.
  async function loadProjectKrakenDirs(project) {
    if (!project) return;
    try {
      const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/kraken/samples`);
      if (!res.ok) return;
      const data = await res.json();
      setKrakenDirsByProject((m) => ({ ...m, [project]: data.samples || [] }));
    } catch (_) {
      // Non-fatal — without the list, rows simply won't show a Krona button.
    }
  }

  // True when a Step 1 sample has a Kraken run (and therefore a Krona graph).
  function hasKrakenRun(project, sample) {
    return !!krakenDirForSample(krakenDirsByProject[project], sample);
  }

  // The name a sample's Kraken folder goes by. The kraken dir name (not the
  // step1 sample name) is what the backend resolves against, so pass the
  // matched dir when we have it; the backend matches either direction anyway.
  function krakenDirFor(project, sample) {
    return krakenDirForSample(krakenDirsByProject[project], sample) || sample;
  }

  // Copy a server path to the clipboard (parsed-read fastqs → paste into the
  // Inputs "server path" field, or just keep a record of where they are).
  async function copyPath(path) {
    try {
      await navigator.clipboard.writeText(path);
      setCopiedPath(path);
      setTimeout(() => setCopiedPath((c) => (c === path ? "" : c)), 1500);
    } catch (_) {
      askOnPage({ title: "Copy", message: "Copy this path:", copyText: path });
    }
  }

  // Import a single parsed-read fastq into this project's download/ (symlink),
  // so it shows up as a sample and can be re-run through Step 1.
  async function importFastqToDownload(project, path) {
    try {
      const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/link-local`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) { askOnPage({ notice: true, message: `Import failed: ${data.detail || res.status}` }); return; }
      if (project === selectedProject) await loadInputs(selectedProject);
      await loadProjData(project);
      askOnPage({ notice: true, message: data.linked ? `Imported ${data.linked} file into download/. It's now available in the Inputs panel and for Step 1.` : "Already in download/." });
    } catch (e) {
      askOnPage({ notice: true, message: `Import failed: ${e.message}` });
    }
  }

  // Expand a sample row to show ITS files: the vSNP Step 1/2 outputs (always)
  // plus any Kraken ID Parse outputs (when a kraken run exists). `sample` is the
  // step1 sample name; `krakenDir` is the (possibly differently-named) kraken
  // output dir for it, or null.
  function toggleSample(project, sample, krakenDir) {
    const key = `${project}::${sample}`;
    const willOpen = !sampleKrakenOpen[key];
    setSampleKrakenOpen((m) => ({ ...m, [key]: willOpen }));
    if (willOpen) {
      if (!sampleStep1Files[key]) loadSampleStep1(project, sample);
      if (krakenDir && !sampleKrakenFiles[key]) loadSampleKraken(project, krakenDir);
    }
  }

  async function loadSampleStep1(project, sample) {
    const key = `${project}::${sample}`;
    setSampleStep1Files((m) => ({ ...m, [key]: { loading: true, files: [] } }));
    try {
      const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/step1/samples/${encodeURIComponent(sample)}/files`);
      if (!res.ok) { setSampleStep1Files((m) => ({ ...m, [key]: { loading: false, files: [] } })); return; }
      const data = await res.json();
      setSampleStep1Files((m) => ({ ...m, [key]: { loading: false, ...data } }));
    } catch (_) {
      setSampleStep1Files((m) => ({ ...m, [key]: { loading: false, files: [] } }));
    }
  }

  // One file row in a sample's expanded output list (shared by the vSNP and
  // Kraken sections). Inline-openable files link; fastq.gz get import helpers;
  // everything has a download arrow.
  function sampleFileRow(project, f, kind = "input") {
    const base = `${API_BASE}/api/projects/${encodeURIComponent(project)}/download-file?path=${encodeURIComponent(f.path)}`;
    const isFastq = f.name.endsWith(".fastq.gz");
    // "parsed reads" is specifically Kraken output (reads targeted to a taxon and
    // written to new FASTQs). The FASTQs under a sample's vSNP outputs are the
    // input reads that were aligned, so label those "input reads".
    const fastqBadge = kind === "kraken"
      ? { text: "parsed reads", title: "Kraken-parsed reads — import to run through Step 1", bg: "var(--badge-warning-bg)", fg: "var(--badge-warning-fg)" }
      : { text: "input reads", title: "Input reads — the FASTQs staged for this sample's Step 1 run", bg: "var(--badge-info-bg)", fg: "var(--badge-info-fg)" };
    // The two kinds of report a sample folder holds look alike by name. The
    // FMDV report is the one with the call, the neighbourhood and the tree;
    // vsnp3's is its own Step 1 alignment report and says nothing of FMDV.
    const fileBadge = /_FMDV_report\.(html|pdf)$/.test(f.name)
      ? { text: "FMDV sample report", title: "The FMDV report: call, flags, QC, neighbourhood, tree, VP1 differences and sequence. Rewritten after each VP1 tree.", bg: "var(--badge-success-bg)", fg: "var(--badge-success-fg)" }
      : /_report\.(html|pdf)$/.test(f.name)
        ? { text: "vsnp3 step 1 report", title: "vsnp3's own alignment report for this Step 1 run; no FMDV content.", bg: "var(--badge-neutral-bg, #eee)", fg: "var(--badge-neutral-fg, #555)" }
        : /_VP1\.fasta$/.test(f.name) ? { text: "VP1 consensus", title: "The VP1 slice of the consensus; what the typing and the VP1 tree use.", bg: "var(--badge-info-bg)", fg: "var(--badge-info-fg)" }
        : /_consensus\.fasta$/.test(f.name) ? { text: "consensus genome", title: "Reference-anchored consensus: substitutions called, N below depth 10 or where reads disagree, no indels.", bg: "var(--badge-info-bg)", fg: "var(--badge-info-fg)" }
        : null;
    return (
      <div key={f.path} style={{ display: "flex", alignItems: "center", gap: "8px", fontSize: "12px" }}>
        <span style={{ flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={f.path}>
          {f.openable ? (
            <a href={`${base}&inline=1`} target="_blank" rel="noopener noreferrer" title={`Open ${f.relpath}`}>{f.relpath}</a>
          ) : f.relpath}
          {isFastq ? <span title={fastqBadge.title} style={{ marginLeft: 6, fontSize: "10px", padding: "0 5px", borderRadius: 8, background: fastqBadge.bg, color: fastqBadge.fg, fontWeight: 600 }}>{fastqBadge.text}</span> : null}
          {fileBadge ? <span title={fileBadge.title} style={{ marginLeft: 6, fontSize: "10px", padding: "0 5px", borderRadius: 8, background: fileBadge.bg, color: fileBadge.fg, fontWeight: 600 }}>{fileBadge.text}</span> : null}
        </span>
        <span className="muted" style={{ fontSize: "10.5px" }}>{_formatBytes(f.size)}</span>
        {isFastq ? (
          <>
            <button className="ghost-btn" style={{ fontSize: "10.5px", padding: "1px 6px" }} title="Copy this file's server path (paste into Inputs → server path)" onClick={() => copyPath(f.path)}>
              {copiedPath === f.path ? "Copied!" : "Copy path"}
            </button>
            <button className="ghost-btn" style={{ fontSize: "10.5px", padding: "1px 6px" }} title="Symlink into this project's download/ so it can be re-run through Step 1" onClick={() => importFastqToDownload(project, f.path)}>
              Import → Step 1
            </button>
          </>
        ) : null}
        <a href={`${base}&inline=0`} title={`Download ${f.name}`} style={{ textDecoration: "none" }}>⬇</a>
      </div>
    );
  }

  async function loadSampleKraken(project, sample) {
    const key = `${project}::${sample}`;
    setSampleKrakenFiles((m) => ({ ...m, [key]: { loading: true, files: [] } }));
    try {
      const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/kraken/samples/${encodeURIComponent(sample)}/files`);
      const data = await res.json();
      setSampleKrakenFiles((m) => ({ ...m, [key]: { loading: false, ...data } }));
    } catch (_) {
      setSampleKrakenFiles((m) => ({ ...m, [key]: { loading: false, present: false, files: [] } }));
    }
  }

  // Group paired-end fastq files into a single sample row in the
  // "Files in download/" list. Matches SRA convention (SRR<n>_1.fastq.gz +
  // _2.fastq.gz) and Illumina convention (Sample_R1[_001].fastq.gz +
  // _R2[_001].fastq.gz). Anything that doesn't match either stays solo.
  function groupPairedFiles(files) {
    const PAIR_RE = /^(.+?)_R?([12])(?:_\d+)?\.(?:fastq|fq)(?:\.gz)?$/i;
    const FASTQ_RE = /\.(?:fastq|fq)(?:\.gz)?$/i;
    // The same rule Grab uses (step1_staging.run_position_dropped): the
    // Illumina run position, _S7 or _S7_L001, is the flowcell's bookkeeping
    // and not part of the sample's name. Stripped here too, so this list and
    // the Step 1 folders agree about what a sample is called.
    // The server sends that name with each .fastq.gz (f.sample, from
    // step1_staging.sample_names), and it wins: the rule also keeps the run
    // position where dropping it would give two samples one name, which needs
    // every file in download/ to decide. Without it, six pairs named
    // <id>_S1_L001 … <id>_S6_L001 showed as one row of twelve files (SciComp,
    // 21 December 2026). This fallback covers files Grab does not name.
    const RUN_POS_RE = /(?:_S\d+(?:_L\d{3,4})?|-S\d+-L\d{3,4})$/;
    const sampleOf = (stem, f) => f.sample || stem.replace(RUN_POS_RE, "") || stem;
    const groups = [];
    const sampleIdx = new Map();
    for (const f of files) {
      // Only FASTQ reads are samples. Skip helper/clutter files that also live
      // in download/ (download_sra.sh, sra_crosswalk.tsv, logs, etc.).
      if (!FASTQ_RE.test(f.name)) continue;
      const m = f.name.match(PAIR_RE);
      const fmtime = Number(f.mtime) || 0;
      if (m) {
        const sample = sampleOf(m[1], f);
        if (sampleIdx.has(sample)) {
          const g = groups[sampleIdx.get(sample)];
          g.files.push(f);
          g.totalSize += f.size;
          g.isPair = g.files.length === 2;
          if (fmtime > g.mtime) g.mtime = fmtime;
        } else {
          sampleIdx.set(sample, groups.length);
          groups.push({ sample, files: [f], totalSize: f.size, isPair: false, mtime: fmtime });
        }
      } else {
        // Single-end / non-paired: derive the sample from the filename WITHOUT
        // the fastq extension, so it matches the Step 1 dir name (e.g.
        // ERR1198997.fastq.gz -> ERR1198997). Keeping the full name here made
        // isSampleRunInStep1 never match, so run single-end samples wrongly
        // stayed in "Files in download".
        const sample = sampleOf(f.name.replace(FASTQ_RE, ""), f);
        groups.push({ sample, files: [f], totalSize: f.size, isPair: false, mtime: fmtime });
      }
    }
    // A paired SRA run can come with a third, tiny file of reads whose mate is
    // missing (SRR6797355.fastq.gz beside SRR6797355_1/_2). It is not a sample:
    // Grab leaves it in download/ and Step 1 aligns the pair. Listed on its own
    // it made nine accessions read as ten samples (NCAH, 2026-12-07).
    const paired = new Set(groups.filter((g) => g.isPair).map((g) => g.sample));
    const kept = groups.filter((g) => g.isPair || !paired.has(g.sample));
    // A run folder can hold every sample twice, under its own name and again
    // under a shorter one (<id>-002_S1_L001 and <id>_S1_L001). Read files of
    // a megabyte or more whose sizes match to the byte are, in practice, the
    // same reads; the later row says so, so nobody runs a sample twice
    // without knowing. It is a size match, not a read-by-read comparison.
    const MIN_BYTES = 1024 * 1024;
    const firstWithSizes = new Map();
    for (const g of kept) {
      if (!g.files.every((f) => Number(f.size) >= MIN_BYTES)) continue;
      const key = g.files.map((f) => Number(f.size)).sort((a, b) => a - b).join(",");
      if (firstWithSizes.has(key)) g.sameSizeAs = firstWithSizes.get(key);
      else firstWithSizes.set(key, g.sample);
    }
    return kept;
  }

  // Merge step1 sample dirs with download-only FASTQ groups so both native
  // (GUI-run) and command-line / imported projects list the same samples under
  // a project. step1 samples are the ones already run (they own a
  // step1/<sample>/ dir); download groups not yet represented in step1 are
  // shown as not-yet-run inputs. A download group counts as "already in step1"
  // when a step1 dir matches its name exactly or as a `<name>_...` suffix —
  // the same tolerance _resolve_sample_dir uses (e.g. 13-1941-6 -> 13-1941-6_S4_L001).
  function mergeProjectSamples(step1Samples, downloadSamples) {
    const inStep1 = (name) =>
      step1Samples.some(
        (s) => s.sample === name || String(s.sample || "").startsWith(`${name}_`)
      );
    const extras = (downloadSamples || []).filter((d) => !inStep1(d.sample));
    const merged = [...step1Samples, ...extras];
    merged.sort((a, b) => a.sample.localeCompare(b.sample));
    return merged;
  }

  // True if this download-list sample already has a completed Step 1 run.
  // step1Status entries are keyed by the step1/ directory name. Running /
  // errored / not-started do not count as "run". A Step 1 folder is this
  // download's sample when it has the same name, the same name with a trim
  // mark (ERR015582-trim200, as Grab's staged_samples allows), or the name
  // followed by "_" (a command-line project's 13-1941-6_S4_L001). A bare
  // prefix match used to hide 25-0001-002 once 25-0001-002VI or
  // 25-0001-002-amp had run, so samples never run dropped off Ready to run.
  function isSampleRunInStep1(sampleName) {
    if (!sampleName) return false;
    return step1Status.some((s) => {
      const done = s.has_outputs || s.has_zc_vcf || s.status === "complete";
      if (!done) return false;
      const name = String(s.sample || "");
      return name === sampleName
        || name.replace(/-trim\d+$/, "") === sampleName
        || name.startsWith(`${sampleName}_`);
    });
  }

  async function deletePair(groupFiles) {
    if (!selectedProject || !groupFiles.length) return;
    const label = groupFiles.length > 1
      ? `${groupFiles.length} paired files (${groupFiles.map((f) => f.name).join(", ")})`
      : groupFiles[0].name;
    if (!(await askOnPage({ okLabel: "Delete", message: `Delete ${label}? This cannot be undone.` }))) return;
    for (const f of groupFiles) {
      try {
        const res = await fetch(
          `${API_BASE}/api/projects/${selectedProject}/inputs/${encodeURIComponent(f.name)}`,
          { method: "DELETE" },
        );
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          askOnPage({ notice: true, message: `Delete of ${f.name} failed: ${err.detail || res.statusText}` });
          return;
        }
      } catch (e) {
        askOnPage({ notice: true, message: `Delete of ${f.name} failed: ${e.message}` });
        return;
      }
    }
    loadInputs(selectedProject);
  }

  async function deleteInput(filename) {
    if (!selectedProject) return;
    if (!(await askOnPage({ okLabel: "Delete", message: `Delete ${filename}? This cannot be undone.` }))) return;
    try {
      const res = await fetch(
        `${API_BASE}/api/projects/${selectedProject}/inputs/${encodeURIComponent(filename)}`,
        { method: "DELETE" },
      );
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        askOnPage({ notice: true, message: `Delete failed: ${err.detail || res.statusText}` });
        return;
      }
    } catch (e) {
      askOnPage({ notice: true, message: `Delete failed: ${e.message}` });
      return;
    }
    await loadInputs(selectedProject);
  }

  function cancelUpload() {
    const xhr = uploadXhrRef.current;
    if (xhr) {
      xhr.abort();
      uploadXhrRef.current = null;
    }
  }

  function _formatBytes(bytes) {
    if (!bytes) return "0 B";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
    return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`;
  }

  async function uploadFiles(fileList) {
    if (!selectedProject || !settingsReady) {
      setUploadStatus("Select a project and complete Settings before uploading.");
      return;
    }
    const files = Array.from(fileList || []);
    if (!files.length) {
      setUploadStatus("No files selected.");
      return;
    }
    const totalBytes = files.reduce((sum, f) => sum + f.size, 0);
    const totalMB = (totalBytes / 1024 / 1024).toFixed(1);
    const formData = new FormData();
    files.forEach((file) => formData.append("files", file));
    const startTime = Date.now();
    const plural = files.length > 1 ? "s" : "";
    setUploadStatus(`Uploading ${files.length} file${plural} (0 / ${totalMB} MB)...`);
    await new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      uploadXhrRef.current = xhr;
      xhr.upload.addEventListener("progress", (e) => {
        if (!e.lengthComputable) return;
        const elapsed = (Date.now() - startTime) / 1000;
        const loadedMB = (e.loaded / 1024 / 1024).toFixed(1);
        const pct = ((e.loaded / e.total) * 100).toFixed(1);
        const mbps = elapsed > 0 ? (e.loaded / 1024 / 1024 / elapsed).toFixed(1) : "—";
        setUploadStatus(`Uploading ${files.length} file${plural}: ${loadedMB} / ${totalMB} MB (${pct}%, ${elapsed.toFixed(0)}s, ${mbps} MB/s)`);
      });
      xhr.addEventListener("load", () => {
        const elapsed = ((Date.now() - startTime) / 1000).toFixed(0);
        if (xhr.status >= 200 && xhr.status < 300) {
          try {
            const data = JSON.parse(xhr.responseText);
            setUploadStatus(`Uploaded ${data.uploaded} file${data.uploaded > 1 ? "s" : ""} in ${elapsed}s (${totalMB} MB)`);
          } catch {
            setUploadStatus(`Upload completed in ${elapsed}s`);
          }
        } else {
          let detail = `Upload failed (HTTP ${xhr.status})`;
          try {
            const msg = JSON.parse(xhr.responseText);
            if (msg.detail) detail = msg.detail;
          } catch {}
          setUploadStatus(detail);
        }
        resolve();
      });
      xhr.addEventListener("error", () => {
        setUploadStatus("Upload failed (network error)");
        resolve();
      });
      xhr.addEventListener("abort", () => {
        const elapsed = ((Date.now() - startTime) / 1000).toFixed(0);
        setUploadStatus(`Upload cancelled after ${elapsed}s`);
        resolve();
      });
      xhr.open("POST", `${API_BASE}/api/projects/${selectedProject}/upload`);
      xhr.send(formData);
    });
    uploadXhrRef.current = null;
    // Refresh the inputs panel so any successfully landed files appear
    // immediately. Cancelled uploads may have left a partial file behind;
    // it surfaces in the list and can be deleted via the [×] button.
    await loadInputs(selectedProject);
    await loadAll();
  }

  async function sraDownload() {
    if (!selectedProject || !settingsReady) return;
    const accessions = parseAccessions(sraText);
    if (!accessions.length) return;
    setSraStatus(`Downloading ${accessions.length} accession${accessions.length > 1 ? "s" : ""}...`);
    setSraStartedAt(Date.now());
    setSraJobId("");
    setShowRowLogs(true);
    let res;
    try {
      res = await fetch(`${API_BASE}/api/projects/${selectedProject}/sra/download`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ accessions, folder: sraFolder || null })
      });
    } catch (e) {
      setSraStatus(`Download failed: ${e.message || "network error"}`);
      return;
    }
    let data = {};
    try { data = await res.json(); } catch (_) { /* non-JSON body */ }
    if (res.status === 409) {
      // A download is already running in this project (perhaps started in
      // another tab). Not a failure: follow that one instead.
      setSraStatus(data.detail || "A download is already running in this project.");
      setSraStartedAt(0);
      setSraJobId("");
      setSraProgress(null);
      setSraPollKick((k) => k + 1);
      return;
    }
    if (!res.ok) {
      // Backend surfaces NCBI eutils failures (rate-limit, etc.) as 502 with a
      // useful `detail`. Surface it so users don't see a generic spinner that
      // never clears.
      const detail = data.detail || `HTTP ${res.status}`;
      setSraStatus(`Download failed: ${detail}`);
      return;
    }
    setSraProgress(null);
    setJobId(data.job_id);
    setSraJobId(data.job_id);
  }

  // Stop the running download. The job's whole process group is ended, so no
  // curl or fasterq-dump is left behind; a file that was arriving stays as
  // <name>.part and the next Download carries on from it.
  async function sraStop() {
    if (!sraJobId) return;
    try {
      const res = await fetch(`${API_BASE}/api/jobs/${sraJobId}/stop`, { method: "POST" });
      if (res.ok || res.status === 409) setSraStatus("Download stopped");
      else setSraStatus(`Stop failed: HTTP ${res.status}`);
    } catch (e) {
      setSraStatus(`Stop failed: ${e.message || "network error"}`);
    }
    if (selectedProject) loadInputs(selectedProject);
  }

  // `folders` is the database list to build from. Build passes the list it
  // just fetched; the state copy can be a tick behind (see gatherComparisonSet).
  async function importVcfs(folders = vcfDbFolders, { quiet = false } = {}) {
    if (!selectedProject || !settingsReady) return false;
    // Auto-populate from enabled vcfDbFolders matching the selected reference.
    // The picker UI already filters to importReference for display, but the
    // underlying state holds every shared+user DB. Without the reference
    // filter here, e.g. selecting NC_045512_wuhan-hu-1 still pulls in the
    // mtbc0_v1.1 DBs because they're "enabled by default."
    const enabledPaths = folders
      .filter((f) => f.enabled && (f.reference || "") === importReference)
      .map((f) => f.path);
    const manualPaths = parseAccessions(importSourcesText);
    const allPaths = [...new Set([...enabledPaths, ...manualPaths])];
    // Don't write allPaths back into the textarea. The textarea is
    // reserved for *user-typed* extra paths only; auto-discovered DB
    // selections bleed in here would create a feedback loop where a
    // previous reference's DB paths survive a reference/project switch
    // and get re-included in the next build (manifesting as a
    // mysterious "Mismatched 57" the user didn't ask for).
    const sources = allPaths;
    if (!sources.length) {
      if (!quiet) setImportStatus("Add at least one reference / external VCF source. (Step 1 samples are added via the Collect button in the Step 1 pane.)");
      return true;
    }
    if (!importReference) {
      setImportStatus("Reference is required");
      return false;
    }
    setImportStatus("");
    const payload = {
      source_paths: sources,
      include_step1: false,
      reference: importReference,
      action: importAction,
      on_conflict: importConflict,
      allow_mismatch: importAllowMismatch,
      prefix_duplicates: importPrefixDupes,
      dedupe: importDedupe,
      allow_fuzzy_match: importFuzzyMatch
    };
    let res = await fetch(`${API_BASE}/api/projects/${selectedProject}/import-vcfs`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (!res.ok) {
      const data = await res.json();
      if (data.detail && data.detail.startsWith("Large import")) {
        const ok = (await askOnPage({ okLabel: "Continue", message: `${data.detail} Continue?` }));
        if (!ok) { setImportStatus("Cancelled: the reference databases were not copied in."); return false; }
        payload.confirm_large = true;
        res = await fetch(`${API_BASE}/api/projects/${selectedProject}/import-vcfs`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        if (!res.ok) {
          const retry = await res.json();
          setImportStatus(`Import failed: ${retry.detail || res.statusText}`);
          return false;
        }
      } else {
        setImportStatus(`Import failed: ${data.detail || res.statusText}`);
        return false;
      }
    }
    const data = await res.json();
    setImportMismatchReport(data.mismatch_report || "");
    setImportCollisions(
      data.collisions
        ? {
            samples: data.collision_samples || [],
            dbWins: data.collision_db_wins || [],
            report: data.collision_report || "",
          }
        : null
    );
    // A missing source path (e.g. a typo'd DB) is now skipped rather than
    // aborting the whole import — surface it prominently so the user knows that
    // database was NOT included (and can fix its path), while the valid ones did.
    const missing = data.skipped_missing || [];
    if (missing.length) {
      askOnPage({ notice: true, message: `${missing.length} database path(s) were not found and were SKIPPED (not included):\n\n` +
        missing.join("\n") +
        `\n\nCheck the path for these databases. The other selected databases were imported.` });
    }
    const parts = [
      // "Imported 0" is noise on a rebuild where every reference VCF is already
      // in the set — only report it when something new actually landed. The
      // per-source composition line above shows the standing set makeup.
      data.imported ? `Imported ${data.imported}` : null,
      data.already_present ? `Already in set: ${data.already_present}` : null,
      data.renamed ? `Renamed ${data.renamed}` : null,
      data.dedup_skipped ? `Deduped (older copy): ${data.dedup_skipped}` : null,
      data.ref_skipped ? `Ref mismatch: ${data.ref_skipped}` : null,
      missing.length ? `Skipped (path not found): ${missing.length}` : null,
      data.detected_reference ? `Ref: ${data.detected_reference}` : null
    ].filter(Boolean);
    setImportStatus(parts.join(" | "));
    setImportProjectLock(selectedProject);
    setStep2BuiltAt(new Date().toISOString());
    // Run reads the set itself next, and refreshes the pane once it has
    // started: re-reading the projects here would hold the Run back.
    if (quiet) return true;
    await refreshProjects();
    await loadVcfSourceSamples();
    // Build only refreshes step2VcfCount (via loadVcfSourceSamples). The
    // excluded / comparison counts shown in the "Step 2 comparison set" note
    // are computed by the /step2/vcf_count endpoint, which is only re-pulled by
    // loadStep2Outputs. Without this, those two numbers stay stale after a
    // build until the user hits Results → Refresh (e.g. showing a phantom
    // "N excluded in Step 1" from a prior state). Refresh them here so the note
    // reflects the set that was just built.
    await loadStep2Outputs();
    return true;
  }

  async function step1Setup() {
    if (!selectedProject || !settingsReady) return;
    if (grabJobStatus === "running" || grabJobStatus === "queued") return;
    const proj = selectedProject;
    if (!grabStart.begin(proj)) return;
    // Beside the button, or as a notice when another project is on screen by now.
    const refused = (why) => (selectedProjectRef.current === proj
      ? setStep1SetupMsg(why)
      : askOnPage({ notice: true, message: `Grab did not start for ${proj}: ${why}` }));
    setStep1SetupMsg("Staging FASTQs into Step 1 — follow it in Live Logs below.");
    try {
      const res = await fetch(`${API_BASE}/api/projects/${proj}/step1/setup`, {
        method: "POST",
      });
      if (!res.ok) {
        let detail = `Grab failed (HTTP ${res.status})`;
        try {
          const msg = await res.json();
          if (msg?.detail) detail = msg.detail;
        } catch (_) { /* non-JSON error body */ }
        refused(detail);
        return;
      }
      const data = await res.json();
      // Moved to another project meanwhile: coming back re-attaches to this Grab.
      if (selectedProjectRef.current !== proj) return;
      // Point the shared Live Logs pane at the Grab job so the user can watch
      // the per-sample trim progress. loadStep1Status / loadQC already fire off
      // the jobStatus transitions this drives.
      attachGrabJob(data.job_id);
    } catch (err) {
      refused(err?.message || "Grab failed");
    } finally {
      grabStart.end(proj);
    }
  }

  function attachGrabJob(id) {
    if (!id) return;
    setGrabJobId(id);
    setGrabJobStatus("running");
    setJobId(id);
  }

  // Read back the outcome the Grab job wrote (counts staged / trimmed /
  // skipped) and, on a reload mid-Grab, re-attach the log pane to a job that is
  // still running — a trimming Grab can outlast the page.
  async function loadGrabState({ attach = false } = {}) {
    if (!selectedProject) return;
    try {
      const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step1/setup`);
      if (!res.ok) return;
      const data = await res.json();
      if (attach && data.job_id && (data.status === "running" || data.status === "queued")) {
        attachGrabJob(data.job_id);
        setStep1SetupMsg("A Grab is still staging FASTQs into Step 1 — follow it in Live Logs below.");
        return;
      }
      if (data.message) setStep1SetupMsg(data.message);
    } catch (_) { /* the summary is a convenience; the log is the record */ }
  }

  async function step1Run() {
    const effectiveRef = reference || projectReference;
    // FMDV mode needs no project-wide reference: each sample chooses its own
    // inside the batch, bounded by fmdvScope.
    if (!selectedProject || !settingsReady || (!effectiveRef && !fmdvOn)) return;
    if (step1JobStatus === "running") {
      setStep1StatusError("Step 1 is already running for this project. Wait for it to finish before starting a new run.");
      return;
    }
    const mb = parseInt(trimMb, 10);
    if (trimFastq && (!Number.isFinite(mb) || mb < 1)) {
      setStep1StatusError("Enter a trim size of at least 1 MB, or untick the trim box.");
      return;
    }
    const proj = selectedProject;
    // From here the button reads "Starting…" and counts; a second click, even
    // in the same tick, stops on this line.
    const clickedAt = new Date().toISOString();
    if (!step1Start.begin(proj)) return;
    try {
      await step1Dispatch(proj, effectiveRef === "__auto__" ? null : effectiveRef, mb, clickedAt);
    } finally {
      step1Start.end(proj);
    }
    // Started or refused, the samples' own state is the answer: a request the
    // proxy cut off may have started the batch all the same, and a refusal
    // because it is already running has to show it running.
    if (selectedProjectRef.current === proj) await loadStep1Status();
  }

  async function step1Dispatch(proj, refValue, mb, clickedAt) {
    const here = () => selectedProjectRef.current === proj;
    const failed = (why) => askOnPage({ notice: true, message: `Step 1 run failed${here() ? "" : ` for ${proj}`}: ${why}` });
    setStep1StatusError("");
    setStep2SetupMsg("Step 1 rerun started: its VCFs are added to the comparison set as each sample finishes.");
    setStep2BuiltAt("");
    setStep2VcfCount(0);
    setStep2Composition([]);
    setStep2DupDbs(0);
    setStep2DupProject(0);
    setStep2Outputs([]);
    setStep2Failure("");
    setStep2Groups([]);
    setStep2OutputsError("");
    let res;
    try {
      res = await fetch(`${API_BASE}/api/projects/${proj}/step1/run`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reference: fmdvOn ? null : refValue, fmdv_scope: fmdvOn ? fmdvScope : undefined, debug: debugMode, assemble_unmap: assembleUnmap, nanopore: nanoporeMode, force_rerun: forceRerun, trim: trimFastq, trim_mb: trimFastq ? mb : null })
      });
    } catch (e) {
      failed(e.message || "network error");
      return;
    }
    let data = {};
    try { data = await res.json(); } catch (_) { /* non-JSON body */ }
    if (!res.ok) {
      // Backend raises HTTPException with a `detail` for things like provenance
      // dispatch failures (and the 409 when a run is already active). Surface
      // that instead of silently swallowing.
      failed(data.detail || `HTTP ${res.status}`);
      return;
    }
    // Moved to another project meanwhile: this pane is no longer this run's.
    // Coming back reads the run from the server.
    if (!here()) return;
    // The server has the batch, so say so now rather than after the re-read of
    // every sample that follows.
    step1AcceptedRef.current = { jobId: data.job_id, clickedAt };
    setStep1JobStatus("running");
    setStep1JobStartedAt(clickedAt);
    setJobId(data.job_id);
    setStep1JobId(data.job_id);
    // phase "trim" means this job only trims; the batch starts when it ends and
    // the status poll re-points the log pane at it (see loadStep1Status).
    setStep1TrimJobId(data.phase === "trim" ? data.job_id : "");
    if (data.phase === "trim") {
      setStep1StatusError("");
      setStep2SetupMsg(`Trimming reads to ~${mb} MB before aligning — the batch starts when that finishes. Follow it in Live Logs below.`);
    }
    setStep1AutoRefreshPending(true);
    // T-46: samples auto-skipped from the dispatch are reported INLINE, never in
    // a modal. On a project with hundreds of misfit folders the alert stood
    // between the user and a run they had already committed to, on every single
    // Run, and named nothing they could act on from there — the Samples panel
    // below already lists every misfit and offers Remove. Skipping is the
    // designed behaviour, not an event that needs acknowledging.
    if (Array.isArray(data.skipped_samples) && data.skipped_samples.length > 0) {
      // The backend already drops "already completed" from this list (they are
      // the point of skipping, not news), so what is left is misfit input and
      // samples that failed a previous run — and only the second kind is worth
      // pointing at Force re-run for.
      const nSkipped = data.skipped_samples.length;
      const nErrored = data.skipped_samples.filter(
        (s) => /errored/i.test(String(s.reason || ""))
      ).length;
      const nInput = nSkipped - nErrored;
      // One reason family reads better unqualified ("3 held out: no usable
      // reads") than with its own count repeated back ("3 held out: 3 with…").
      let why = "";
      if (nInput && nErrored) {
        why = `: ${nInput} with no usable reads, ${nErrored} that errored before `
            + `— tick Force re-run to retry those`;
      } else if (nErrored) {
        why = ": errored in a previous run — tick Force re-run to retry";
      } else if (nInput) {
        why = ": no usable reads";
      }
      // When the batch has nothing left to align it still runs, and finishes
      // in about a second having done no work. "Step 1 started" is then the
      // wrong first word: say that nothing ran (SciComp, 18 December 2026 —
      // thirteen held-out samples, a 1.2-second batch, and half an hour spent
      // reading the previous run's tracebacks).
      setStep1SetupMsg(
        (data.dispatched === 0
          ? `Nothing ran — all ${nSkipped} sample${nSkipped === 1 ? " was" : "s were"} held out${why}. `
          : `Step 1 started — ${nSkipped} sample${nSkipped === 1 ? "" : "s"} held out${why}. `)
        + `Their folders stay under step1/.`
      );
    }
    // A provenance warning means the batch STARTED but no run record was
    // written — worth a diagnostic lab's attention, never a blocker. This one
    // stays a modal: it is an anomaly, not a routine outcome.
    if (data.provenance_warning) {
      askOnPage({ notice: true, message: `Step 1 dispatched.\n\n⚠ ${data.provenance_warning}\nThe analysis itself is unaffected.` });
    }
  }

  async function stopStep1() {
    // Stop is project-scoped, not keyed on the locally-remembered step1JobId:
    // after reconnecting from another machine (or a backend restart) the batch
    // still runs server-side but step1JobId is empty, so gating on it here — or
    // hitting /api/jobs/{id}/stop — would silently fail. The project endpoint is
    // restart-resilient (falls back to killing the orphaned wrapper's group).
    if (!selectedProject || step1JobStatus !== "running") return;
    const ok = (await askOnPage({ okLabel: "Stop Step 1", cancelLabel: "Keep running", message: "Stop the Step 1 run?\n\n" +
      "Samples that have already finished keep their results. Any samples still " +
      "running will be terminated and left incomplete — you can re-run them later." }));
    if (!ok) return;
    setStep1Stopping(true);
    try {
      const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step1/stop`, { method: "POST" });
      if (!res.ok && res.status !== 409) {
        let data = {};
        try { data = await res.json(); } catch (_) { /* non-JSON body */ }
        askOnPage({ notice: true, message: `Could not stop Step 1: ${data.detail || `HTTP ${res.status}`}` });
      }
    } catch (e) {
      askOnPage({ notice: true, message: `Could not stop Step 1: ${e.message || "network error"}` });
    } finally {
      setStep1Stopping(false);
      await loadStep1Status();
    }
  }

  async function removeStep1Sample(sample) {
    if (!selectedProject || !sample) return;
    // No confirm: Remove is not destructive — the reads move to Quarantine,
    // where Restore puts them back. The Quarantine panel says as much, and a
    // modal on every row made clearing a batch of samples a click-fest.
    try {
      const res = await fetch(
        `${API_BASE}/api/projects/${selectedProject}/step1/samples/${encodeURIComponent(sample)}`,
        { method: "DELETE" }
      );
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        askOnPage({ notice: true, message: `Could not remove ${sample}: ${data.detail || `HTTP ${res.status}`}` });
        return;
      }
    } catch (e) {
      askOnPage({ notice: true, message: `Could not remove ${sample}: ${e.message || "network error"}` });
      return;
    }
    await loadStep1Status();
    await loadQuarantine();
  }

  async function loadQuarantine() {
    if (!selectedProject) { setQuarantine([]); return; }
    const proj = selectedProject;
    const stale = () => selectedProjectRef.current !== proj;
    try {
      const res = await fetch(`${API_BASE}/api/projects/${proj}/quarantine`);
      if (stale()) return;
      if (!res.ok) { setQuarantine([]); return; }
      const data = await res.json();
      if (stale()) return;
      setQuarantine(data.quarantine || []);
    } catch {
      if (stale()) return;
      setQuarantine([]);
    }
  }

  async function restoreQuarantine(sample) {
    if (!selectedProject || !sample) return;
    try {
      const res = await fetch(
        `${API_BASE}/api/projects/${selectedProject}/quarantine/${encodeURIComponent(sample)}/restore`,
        { method: "POST" }
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        askOnPage({ notice: true, message: `Could not restore ${sample}: ${data.detail || `HTTP ${res.status}`}` });
        return;
      }
      if ((data.skipped || []).length) {
        askOnPage({ notice: true, message: `Restored ${sample}, but skipped (already in download/): ${data.skipped.join(", ")}` });
      }
    } catch (e) {
      askOnPage({ notice: true, message: `Could not restore ${sample}: ${e.message || "network error"}` });
      return;
    }
    // Reads are back in download/; a Setup will re-create the Step 1 sample.
    await loadQuarantine();
    await loadAll();
  }

  async function deleteQuarantine(sample) {
    if (!selectedProject || !sample) return;
    // No confirm, by request. Quarantine is itself the undo step — a sample only
    // reaches this button after being removed from Step 1 — and the panel above
    // states that Delete erases the reads for good. Deleting here is one click
    // with no undo; the reads are still in vcf_database / download if they were
    // ever there.
    try {
      const res = await fetch(
        `${API_BASE}/api/projects/${selectedProject}/quarantine/${encodeURIComponent(sample)}`,
        { method: "DELETE" }
      );
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        askOnPage({ notice: true, message: `Could not delete ${sample}: ${data.detail || `HTTP ${res.status}`}` });
        return;
      }
    } catch (e) {
      askOnPage({ notice: true, message: `Could not delete ${sample}: ${e.message || "network error"}` });
      return;
    }
    await loadQuarantine();
  }

  // Refresh this project's Step 1 VCFs in vcf_database (VCF edits applied).
  // `reload: false` (Run's own gathering) skips the whole-page reload, which
  // on a cold HPC filesystem can take minutes. Returns whether it worked.
  async function step2Setup({ reload = true } = {}) {
    if (!selectedProject || !settingsReady) return false;
    let res;
    try {
      res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step2/setup`, { method: "POST" });
    } catch (e) {
      setStep2SetupMsg(`Could not collect this project's Step 1 VCFs: ${e.message || "network error"}`);
      return false;
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      setStep2SetupMsg(`Could not collect this project's Step 1 VCFs: ${err.detail || res.status}`);
      return false;
    }
    {
      const data = await res.json();
      const total = data.total ?? data.linked ?? 0;
      const excluded = data.excluded ?? data.skipped_excluded ?? 0;
      const comparison = data.comparison ?? (total - excluded);
      // Invariant: total = comparison + excluded.
      const why = [];
      if (data.excluded_reference_blocklist) {
        why.push(`${data.excluded_reference_blocklist} on the reference's remove_from_analysis list`);
      }
      if (data.excluded_step1_results) {
        why.push(`${data.excluded_step1_results} excluded in Step 1 Results`);
      }
      setStep2SetupMsg(
        `vcf_database total: ${total} · VCFs for Step 2 comparison: ${comparison}`
        + (excluded
            ? ` · held out: ${excluded}${why.length ? ` (${why.join(", ")})` : ""}`
            : "")
        + (data.ref_skipped
            ? ` · left out (called against another reference): ${data.ref_skipped}`
            : "")
        + (data.edits_applied?.length
            ? ` · VCF edits applied: ${data.edits_applied.join(", ")}`
            : "")
        + (data.edits_not_applied?.length
            ? ` · VCF edits NOT applied: ${data.edits_not_applied.map((x) => x.message).join(" ")}`
            : "")
      );
    }
    if (reload) await loadAll();
    return true;
  }

  // The set Run compares, gathered by Run itself (there is no Build button):
  // this project's Step 1 VCFs refreshed into vcf_database (box 1), then the
  // ticked reference databases (box 2) copied in where any of their VCFs are
  // missing. Step 1 already adds its VCFs as each run ends; this catches what
  // it could not (a run made elsewhere, a VCF edit). Returns the folder's rows
  // as they now stand, or null when it could not (the reason is on the page).
  async function fetchStep2SetRows(proj) {
    try {
      const r = await fetch(`${API_BASE}/api/projects/${proj}/step2/vcf_database/samples`);
      if (!r.ok) {
        setStep2SetupMsg(`Could not read ${vcfsFolderName || "vcf_database"} (${r.status}).`);
        return null;
      }
      return await r.json();
    } catch (e) {
      setStep2SetupMsg(`Could not read ${vcfsFolderName || "vcf_database"}: ${e.message || "network error"}`);
      return null;
    }
  }

  async function gatherComparisonSet() {
    const proj = selectedProject;
    const wantProject = step2Mode === "list" || step2UseVcfDb;
    const wantDbs = step2Mode === "list" ? step2ListIncludeDbs : true;
    if (wantProject) {
      setStep2SetupMsg("Gathering the comparison set: this project's Step 1 VCFs…");
      if (!(await step2Setup({ reload: false }))) return null;
      if (selectedProjectRef.current !== proj) return null;
    }
    let rows = await fetchStep2SetRows(proj);
    if (!rows || !wantDbs) return rows;
    // Ask the backend which databases are ticked: a tick is saved by its own
    // request, and one made just before Run must count.
    let folders = vcfDbFolders;
    try {
      const res = await fetch(`${API_BASE}/api/vcf-db-folders`);
      if (res.ok) {
        folders = (await res.json()) || [];
        setVcfDbFolders(folders);
      }
    } catch { /* the page's list stands in */ }
    const ticked = folders.filter((f) => f.enabled !== false && (f.reference || "") === importReference);
    const have = new Set(rows.map((r) => r.sample));
    // A database whose sample list could not be read is copied in anyway:
    // the copy is idempotent, and leaving it out would drop it silently.
    const missing = ticked.some((f) => {
      const names = step2PanelSamples[f.path];
      return !names || names.some((n) => !have.has(n));
    });
    if (missing || parseAccessions(importSourcesText).length) {
      setStep2SetupMsg("Gathering the comparison set: copying in the ticked reference databases…");
      if (!(await importVcfs(folders, { quiet: true }))) return null;
      if (selectedProjectRef.current !== proj) return null;
      rows = await fetchStep2SetRows(proj);
    }
    return rows;
  }

  // What a Run started now compares, worked out from the rows just gathered
  // rather than from what the page last read: the same arithmetic as the
  // pane's own memos (step2Selection.js), fed the fresh set.
  function freshStep2Selection(rows) {
    const setSamples = rows.map((r) => r.sample);
    const projectSamples = new Set(step1Status.map((x) => x.sample));
    rows.forEach((r) => { if (r.source_type === "step1") projectSamples.add(r.sample); });
    const projectSamplesInSet = setSamples.filter((x) => projectSamples.has(x));
    const listRes = resolveList(step2ListText, projectSamplesInSet, step2NameCounterparts);
    const sel = selectStep2Run({
      setSamples, projectSamples, projectSamplesInSet,
      panels: step2AvailablePanels, useVcfDb: step2UseVcfDb, mode: step2Mode,
      listKeep: listRes.keep, listIncludeDbs: step2ListIncludeDbs,
    });
    const blocked = resolveBlocklist(rows, step2Blocklist, step2BlocklistWhere).blocked;
    const compare = comparisonSamples(sel.keep, {
      blocklist: blocked, step1Excluded: step2QcExcluded,
      buildExcluded: step2BuildExcluded, panelAccessions: step2PanelAccessions,
    });
    return { sel, compare };
  }

  async function step2Clear() {
    if (!selectedProject || !settingsReady) return;
    const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step2/clear`, { method: "POST" });
    if (res.ok) {
      setStep2SetupMsg("VCF set cleared");
      setStep2BuiltAt("");
      setStep2VcfCount(0);
      setStep2Composition([]);
      setStep2DupDbs(0);
    setStep2DupProject(0);
      setImportStatus("");
      setImportMismatchReport("");
      setVcfSourceSamples([]);
      setStep2RefAudit(null);
      setVcfSourceFilter("");
        setStep2Outputs([]);
        setStep2Failure("");
      setStep2Groups([]);
      setStep2OutputsError("");
      await loadAll();
    }
  }

  // resumeRunId dispatches vsnp3 into an existing comparison folder whose VCFs
  // are already staged, instead of building a new one. Same endpoint, same
  // dispatch path — only the staging step is skipped, so a resumed run can
  // never drift away from a normal one.
  async function step2Run(resumeRunIdArg = null) {
    if (!selectedProject || !settingsReady || step2Running) return;
    // A resume id is a run-folder name and nothing else. Anything that is not a
    // string is not an id — most plausibly a click handler's event object,
    // which is cyclic and would blow up the request's JSON.stringify — so it is
    // read as "no resume" rather than smuggled into the request body.
    const resumeRunId = typeof resumeRunIdArg === "string" && resumeRunIdArg ? resumeRunIdArg : null;
    // The setup pane's source ticks / pasted list decide what this run compares.
    // Refuse to start on an empty selection rather than quietly comparing the
    // whole database (or nothing at all). A resume is exempt: its comparison set
    // was fixed when the VCFs were staged, and it is those copies vsnp3 reads —
    // today's ticks say nothing about it.
    //
    // There is no Build button: Run gathers the set itself first (this
    // project's Step 1 VCFs, then the ticked reference databases), and works
    // out what it compares from the folder as it now stands. A resume skips
    // all of it — its VCFs were staged when it was first started.
    let fresh = null;
    if (!resumeRunId) {
      setStep2Running(true);
      setStep2RunDir("");
      const proj = selectedProject;
      const rows = await gatherComparisonSet();
      if (!rows || selectedProjectRef.current !== proj) { setStep2Running(false); return; }
      setVcfSourceSamples(rows);
      loadStep2Outputs();
      fresh = freshStep2Selection(rows);
      if (fresh.compare.length === 0) {
        setStep2Running(false);
        setStep2SetupMsg("");
        askOnPage({ notice: true, message: !rows.length
            ? "There is nothing to compare yet: this project has no finished Step 1 sample, and no ticked reference database holds VCFs for this reference."
          : step2Mode === "list"
            ? "None of the pasted sample names matched a sample in this project. Nothing to compare."
          : fresh.sel.noSourceTicked
            ? "No sources are ticked, so there is nothing to compare. Tick this project's samples and/or a reference database."
          : fresh.sel.keep.size === 0
            ? "The ticked sources hold no VCFs for this reference, so there is nothing to compare."
            : "Every sample the ticked sources name is excluded (Step 1 Results, the sample list, or the reference's remove list), so there is nothing to compare." });
        return;
      }
    }
    // Instant feedback: flip the button to a disabled "Running…" state and post
    // a starting message BEFORE the async POST so the click clearly registers.
    setStep2Running(true);
    setStep2SetupMsg("Starting Step 2…");
    // The last run's folder must not stand in for this one's while it stages.
    setStep2RunDir("");
    const effectiveRef = reference || projectReference || null;
    // Authoritative exclusion set = whatever the UI currently shows excluded
    // (build-list ∪ Step 1 QC). Sent in the request so the run can't silently
    // ignore exclusions that a debounced save hadn't flushed yet. Cancel any
    // pending debounced save so it can't later overwrite what the run persists.
    if (step2BuildExcludeTimerRef.current) {
      clearTimeout(step2BuildExcludeTimerRef.current);
      step2BuildExcludeTimerRef.current = null;
    }
    // Flush tier C (build-list) to disk now so its store is current (the run
    // also sends the set below, so the run is correct even if this save lagged).
    try { await _persistStep2BuildExclusions(step2BuildExcluded); } catch { /* run still sends the set */ }
    // Authoritative user-chosen removal set = tier B (Step 1) ∪ tier C (build)
    // ∪ this run's source selection (samples in vcf_database that the ticked
    // sources / pasted list leave out). The selection is deliberately NOT
    // persisted into the tier C store: it describes this run only, and the
    // cumulative database keeps every VCF either way.
    const selectionExclude = fresh ? fresh.sel.leaveOut : step2RunSelection.leaveOut;
    const uiExclude = Array.from(new Set([
      ...Object.keys(step2BuildExcluded).filter((k) => step2BuildExcluded[k]),
      ...Object.keys(step2QcExcluded).filter((k) => step2QcExcluded[k]),
      ...selectionExclude,
    ]));
    // Staging watch: the dispatch request copies every comparison VCF into the
    // new run folder BEFORE it answers — minutes, on an 8,000-VCF comparison —
    // and the OnDemand proxy kills requests at ~60 s while the server keeps
    // copying. So while the POST is in flight, poll the runs list (cheap since
    // v0.4.76: the new folder reports a live staged_vcfs count) and show real
    // progress instead of a frozen "Starting…". Skipped on resume: its VCFs
    // are already staged, so dispatch answers fast and there is nothing to
    // watch. The run id is not known until the POST answers, so the newest
    // list entry — which a just-created folder is, by stamp — stands in.
    let stagingPoll = null;
    let stagingStopped = false;
    const dispatchProject = selectedProject;
    const stopStagingWatch = () => {
      stagingStopped = true;
      if (stagingPoll) { clearInterval(stagingPoll); stagingPoll = null; }
    };
    if (!resumeRunId) {
      stagingPoll = setInterval(async () => {
        // clearInterval cannot cancel a tick already awaiting its fetch, so
        // the stopped flag is re-checked AFTER the awaits — otherwise an
        // in-flight tick lands its "staging…" message on top of the POST's
        // outcome message and it sticks there for the whole run. The project
        // check keeps a watch started on project A from stamping A's progress
        // into project B's pane after a mid-staging switch (and stops the
        // watch outright, so it cannot leak for the life of the page).
        if (selectedProjectRef.current !== dispatchProject) { stopStagingWatch(); return; }
        try {
          const r = await fetch(`${API_BASE}/api/projects/${dispatchProject}/step2/runs`);
          if (stagingStopped || selectedProjectRef.current !== dispatchProject) return;
          if (!r.ok) return;
          const runs = await r.json();
          if (stagingStopped || selectedProjectRef.current !== dispatchProject) return;
          const newest = runs && runs[0];
          if (newest && newest.staged_vcfs > 0 && !newest.has_results) {
            setStep2SetupMsg(
              `Starting Step 2 — staging the comparison: ${Number(newest.staged_vcfs).toLocaleString()} VCFs copied so far…`
            );
          }
        } catch { /* keep waiting; the POST outcome decides */ }
      }, 2000);
    }
    let res;
    try {
      res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step2/run`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          reference: effectiveRef,
          // What this run compares, named POSITIVELY. Sending the complement
          // (build_exclude) was the shape of the bug: a complement can only be
          // computed over the files this pane can see, so a database entry it
          // could not see was never excluded and joined every run. The tiers
          // below still travel — they maintain their stores and still feed
          // vsnp3's -remove_by_name — but they no longer define the run.
          include: fresh ? fresh.compare : step2ComparisonSamples,
          step1_exclude: Object.keys(step2QcExcluded).filter((k) => step2QcExcluded[k]),
          build_exclude: Array.from(new Set([
            ...Object.keys(step2BuildExcluded).filter((k) => step2BuildExcluded[k]),
            ...selectionExclude,
          ])),
          no_filters: s2NoFilters,
          qual_threshold: s2QualThreshold,
          n_threshold: s2NThreshold,
          mq_threshold: s2MqThreshold,
          all_vcf: s2AllVcf,
          label_style: s2LabelStyle,
          find_new_filters: s2FindNewFilters,
          hash_groups: s2HashGroups,
          show_groups: s2ShowGroups,
          html_tree: s2HtmlTree,
          dp: s2Dp,
          density_threshold: s2DensityThreshold !== "" ? parseInt(s2DensityThreshold, 10) : null,
          density_window: s2DensityWindow !== "" ? parseInt(s2DensityWindow, 10) : null,
          bootstrap: s2Bootstrap !== "" ? parseInt(s2Bootstrap, 10) || 0 : 0,
          resume_run_id: resumeRunId || null
        })
      });
    } catch (e) {
      stopStagingWatch();
      setStep2Running(false);
      if (resumeRunId) {
        setStep2SetupMsg("");
        askOnPage({ notice: true, message: `Step 2 failed to start: ${e.message || "network error"}` });
      } else {
        // The likeliest cause on a big comparison is the proxy timing the
        // request out while the server is still copying — the run is not
        // necessarily lost. Say so instead of a bare "failed", and leave a
        // note in place of the spinner; the Comparison list's own state labels
        // ("staged, never ran" with a Run button) take it from here.
        if (selectedProjectRef.current === dispatchProject) {
          setStep2SetupMsg(
            "The start request did not complete — on a large comparison the proxy can time out while VCFs are still being staged."
          );
        }
        askOnPage({ notice: true, message: `Step 2 start did not complete: ${e.message || "network error"}.\n\n` +
          "If this is a large comparison, staging may still be running on the server. " +
          "Refresh the Comparison list in a minute: the new folder will show either " +
          "“running now” (it made it) or “staged, never ran” — " +
          "which offers a Run button that starts it without re-copying anything." });
      }
      return;
    }
    stopStagingWatch();
    if (!res.ok) {
      setStep2Running(false);
      setStep2SetupMsg("");
      const msg = await res.json().catch(() => ({}));
      askOnPage({ notice: true, message: msg.detail || "Step 2 failed to start" });
      return;
    }
    const data = await res.json();
    // Guard: if we asked to exclude samples but the server excluded none, do NOT
    // silently analyze the whole database (the old bug). Stop the just-started
    // job and tell the user. `excluded_count` is absent on older backends that
    // ignore `exclude` — treat that as 0 so this still catches them.
    const excludedCount = data.excluded_count ?? 0;
    const panelExempt = data.panel_exempt_count ?? 0;
    // Only warn if we asked to exclude but NOTHING was excluded AND nothing was
    // legitimately kept via a reference panel (otherwise it's the intended
    // panel-override, not a silent miss).
    // Not applicable to a resume: the removal list that governs it is the
    // remove_by_name.xlsx already sitting in the folder, written when those
    // VCFs were staged. Comparing it against today's UI exclusions would stop a
    // perfectly good resume over a disagreement that does not affect the run.
    if (!resumeRunId && uiExclude.length > 0 && excludedCount === 0 && panelExempt === 0) {
      if (data.job_id) {
        try { await fetch(`${API_BASE}/api/jobs/${data.job_id}/stop`, { method: "POST" }); } catch {}
      }
      setStep2Running(false);
      setStep2SetupMsg("");
      askOnPage({ notice: true, message: `Step 2 was NOT run against your exclusions.\n\n` +
        `You have ${uiExclude.length} sample(s) marked excluded, but the server applied 0. ` +
        `The run was stopped so it wouldn't analyze the entire database.\n\n` +
        `Reload the page (Refresh), confirm the exclusions still show, and Run again. ` +
        `If it persists, the backend may be older than v0.3.9 — update it.` });
      return;
    }
    setStep2Outputs([]);
    setStep2Failure("");
    setStep2Groups([]);
    setStep2OutputsError("");
    setStep2EmptyReason(null);
    // Follow the folder that is now running, so a resumed comparison fills in
    // under the user's eyes instead of leaving them on the one they came from.
    if (data.run_id) setStep2SelectedRun(data.run_id);
    // Where it is being written, as the server named it, for the Run area to
    // show and copy. Never stamped onto a project the user has since moved to.
    if (selectedProjectRef.current === dispatchProject) setStep2RunDir(data.run_dir || "");
    // May come back "queued" if the global concurrency cap is full — it will
    // start automatically when a slot frees.
    setStep2JobStatus(data.status || "running");
    setStep2JobStartedAt("");
    setStep2Controllable(true);
    const blk = data.blocklist_count > 0 ? `, ${data.blocklist_count} on the remove_from_analysis list` : "";
    const kept = data.panel_exempt_count > 0 ? `, ${data.panel_exempt_count} kept via panel` : "";
    const countSuffix = excludedCount > 0
      ? ` (excluding ${excludedCount}${blk}${kept}${data.comparison_count != null ? ` · comparing ${data.comparison_count}` : ""})`
      : (kept ? ` (${data.panel_exempt_count} kept via panel)` : "");
    // Provenance capture failing must never stop an analysis, but a missing
    // run record is something a diagnostic lab needs to SEE — keep it in the
    // status note, non-blocking.
    const provWarn = data.provenance_warning ? ` — ⚠ ${data.provenance_warning}` : "";
    // Ticked samples the run left out anyway (a list changed after the pane
    // read it). Named, so a run of 97 never passes for the 100 on screen.
    const leftOut = Array.isArray(data.left_out) ? data.left_out : [];
    const leftWarn = leftOut.length
      ? ` — ⚠ ${leftOut.length} ticked sample${leftOut.length === 1 ? " was" : "s were"} left out: ` +
        leftOut.slice(0, 5).map((x) => `${x.sample} (${x.reason})`).join("; ") +
        (leftOut.length > 5 ? `; +${leftOut.length - 5} more` : "")
      : "";
    setStep2SetupMsg(
      (data.status === "queued"
        ? "Step 2 queued — will start when a run slot is free…"
        : "Step 2 running…") + countSuffix + leftWarn + provWarn
    );
    // List the new comparison. The selection above names a folder the list did
    // not hold yet, so the dropdown showed the previous comparison's name over
    // this one's pane, and had no path for this one to show and copy.
    loadStep2Runs(false);
    setStep2AutoRefreshPending(true);
    setJobId(data.job_id);
    setStep2JobId(data.job_id);
  }

  async function stopStep2() {
    if (!step2JobId || !step2Running) return;
    const ok = (await askOnPage({ okLabel: step2JobStatus === "queued" ? "Remove from queue" : "Stop Step 2", cancelLabel: "Keep it", message: step2JobStatus === "queued"
        ? "Cancel this queued Step 2 run?\n\nIt hasn't started yet — cancelling just removes it from the queue."
        : "Stop the Step 2 run?\n\n" +
          "This terminates the SNP-matrix / tree build and every background process " +
          "it spawned (vsnp3 workers, RAxML). Partial outputs for this run are " +
          "discarded — you can start a new run afterward." }));
    if (!ok) return;
    // Enter the "shutting down" phase. The backend SIGTERMs the whole process
    // group immediately and escalates to SIGKILL after a grace period; the job
    // flips to "cancelled" only once the tree has fully exited. We keep
    // step2Stopping true (showing "Shutting down…") until the poll loop sees
    // that terminal state, then it posts the "all shut down" message.
    setStep2Stopping(true);
    setStep2SetupMsg("Stopping Step 2 — shutting down background processes…");
    try {
      const res = await fetch(`${API_BASE}/api/jobs/${step2JobId}/stop`, { method: "POST" });
      // 409 = the job already finished on its own between the click and the
      // request; the poll loop will pick up its terminal status. Any other
      // non-OK is a real failure to signal — surface it and drop out of the
      // shutting-down state.
      if (!res.ok && res.status !== 409) {
        let data = {};
        try { data = await res.json(); } catch (_) { /* non-JSON body */ }
        askOnPage({ notice: true, message: `Could not stop Step 2: ${data.detail || `HTTP ${res.status}`}` });
        setStep2Stopping(false);
        setStep2SetupMsg("");
      }
    } catch (e) {
      askOnPage({ notice: true, message: `Could not stop Step 2: ${e.message || "network error"}` });
      setStep2Stopping(false);
      setStep2SetupMsg("");
    }
  }

  // Stop the Step 2 run (in whichever project) that holds the slot this
  // project's queued run is waiting for. Same endpoint as Stop; the queued run
  // then starts on its own.
  async function stopSlotHolder(h) {
    const ok = (await askOnPage({ okLabel: "Stop that run", cancelLabel: "Keep it", message: `Stop the Step 2 run in project ${h.project || "(unknown)"}${h.run_id ? ` (comparison ${h.run_id})` : ""}?\n\n` +
      "This terminates that SNP-matrix / tree build and every background process it " +
      "spawned (vsnp3 workers, RAxML); its partial outputs are discarded. This project's " +
      "queued run then starts." }));
    if (!ok) return;
    setSlotStopping(h.job_id);
    try {
      const res = await fetch(`${API_BASE}/api/jobs/${h.job_id}/stop`, { method: "POST" });
      // 409: it finished on its own between the click and the request.
      if (!res.ok && res.status !== 409) {
        let data = {};
        try { data = await res.json(); } catch (_) { /* non-JSON body */ }
        askOnPage({ notice: true, message: `Could not stop that run: ${data.detail || `HTTP ${res.status}`}` });
        setSlotStopping("");
      }
    } catch (e) {
      askOnPage({ notice: true, message: `Could not stop that run: ${e.message || "network error"}` });
      setSlotStopping("");
    }
  }

  // Rehydrate the Run/Stop UI from the server after a page reload: the Step 2
  // job id otherwise lives only in browser state, so a refresh mid-run would
  // hide the Stop button while the job keeps running server-side.
  async function loadStep2Active() {
    if (!selectedProject) return;
    // A late answer for a project the user has left must not put that
    // project's run, or its folder path, in this one's Run area.
    const proj = selectedProject;
    try {
      const res = await fetch(`${API_BASE}/api/projects/${proj}/step2/active`);
      if (!res.ok || selectedProjectRef.current !== proj) return;
      const data = await res.json();
      if (selectedProjectRef.current !== proj) return;
      if (data.job_id) {
        setStep2JobId(data.job_id);
        setStep2Running(true);
        setStep2JobStatus(data.status || "running");
        setStep2JobStartedAt(data.started_at || "");
        setStep2RunDir(data.run_dir || "");
        setStep2Controllable(data.controllable !== false);
        if (data.controllable === false) {
          // Orphaned by a backend restart — still running on the server, but
          // can't be stopped through the API. Surface it; hide the Stop button.
          setStep2SetupMsg("Step 2 is running (started before a backend restart — not stoppable from here).");
        } else {
          setStep2SetupMsg(data.status === "queued" ? "Step 2 queued…" : "Step 2 running…");
        }
      }
    } catch {}
  }

  async function loadStep1Status() {
    if (!selectedProject) return;
    // Project guard: a slow answer for the project the user has since left
    // must not land in the pane of the one they are looking at.
    const proj = selectedProject;
    const accepted = step1AcceptedRef.current;
    const stale = () => selectedProjectRef.current !== proj || step1AcceptedRef.current !== accepted;
    setStep1StatusError("");
    try {
      const res = await fetch(`${API_BASE}/api/projects/${proj}/step1/status`);
      if (stale()) return;
      if (!res.ok) {
        const msg = await res.json();
        if (stale()) return;
        setStep1StatusError(msg.detail || "Failed to load Step 1 status");
        return;
      }
      const data = await res.json();
      if (stale()) return;
      setStep1Status(data.samples || []);
      setStep1StatusFor(proj);
      setStep1JobStatus(data.job_status || "");
      setStep1JobStartedAt(data.job_id && data.job_id === accepted.jobId ? accepted.clickedAt : (data.job_started_at || ""));
      // The trim finished and the batch it queued has claimed the run: point the
      // log pane and the Stop button at the batch instead of the spent trim job.
      if (step1TrimJobId && data.job_id && data.job_id !== step1TrimJobId) {
        setStep1TrimJobId("");
        setStep1JobId(data.job_id);
        setJobId(data.job_id);
      }
    } catch (err) {
      if (stale()) return;
      setStep1StatusError("Failed to load Step 1 status");
    }
  }

  async function viewStep1Log(sample) {
    if (!selectedProject || !sample) return;
    setStep1LogSample(sample);
    setStep1LogText("");
    setStep1LogLoading(true);
    try {
      const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step1/log?sample=${encodeURIComponent(sample)}`);
      if (!res.ok) {
        const msg = await res.json();
        setStep1LogText(msg.detail || "Log not found");
        return;
      }
      const data = await res.json();
      setStep1LogText(data.log || "");
    } catch (err) {
      setStep1LogText("Failed to load log");
    } finally {
      setStep1LogLoading(false);
    }
  }

  async function getStep1Files(sample) {
    if (!selectedProject) return null;
    if (step1FilesCache[sample]) return step1FilesCache[sample];
    const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/step1/files?sample=${encodeURIComponent(sample)}`);
    if (!res.ok) return null;
    const data = await res.json();
    setStep1FilesCache((prev) => ({ ...prev, [sample]: data }));
    return data;
  }

  // Open the latest *_stats.xlsx for a sample as a formatted HTML preview
  // in a new tab — same xlsx_html renderer used by the Reference Editor
  // View buttons. The preview page has an embedded "Download xlsx" link
  // (via ?download=1) so users can still pull the file for offline edits
  // without leaving the preview.
  function viewStep1Stats(project, sample) {
    if (!project || !sample) return;
    const url = `${API_BASE}/api/projects/${encodeURIComponent(project)}/step1/samples/${encodeURIComponent(sample)}/stats/preview`;
    window.open(url, "_blank", "noopener");
  }

  // Kept for callers that explicitly want the raw xlsx (none today after the
  // Stats button migration, but the underlying download endpoint stays in
  // place for scripting / future use).
  function downloadStep1Stats(project, sample) {
    if (!project || !sample) return;
    const url = `${API_BASE}/api/projects/${encodeURIComponent(project)}/step1/samples/${encodeURIComponent(sample)}/stats/download`;
    const a = document.createElement("a");
    a.href = url;
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  }

  async function openStep1FolderModal(project, sample) {
    if (!project || !sample) return;
    setFolderModal({ open: true, project, sample, files: [], sampleDir: "", loading: true, error: "", krakenPresent: false, krakenFiles: [], krakenDir: "" });
    try {
      // Fetch vSNP step1 files and Kraken ID Parse files for the same sample
      // in parallel. Kraken outputs live in <project>/kraken/<sample>/ — the
      // same shared project dir — so we can surface them here for cross-tool
      // visibility. Kraken absence is not an error (present:false).
      const [res, krakenRes] = await Promise.all([
        fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/step1/samples/${encodeURIComponent(sample)}/files`),
        fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/kraken/samples/${encodeURIComponent(sample)}/files`).catch(() => null),
      ]);
      if (!res.ok) {
        const detail = await res.json().catch(() => ({}));
        setFolderModal((prev) => ({ ...prev, loading: false, error: detail.detail || `Failed to load files (${res.status})` }));
        return;
      }
      const data = await res.json();
      let kraken = { present: false, files: [], sample_dir: "" };
      if (krakenRes && krakenRes.ok) {
        kraken = await krakenRes.json().catch(() => kraken);
      }
      setFolderModal({
        open: true, project, sample,
        files: data.files || [], sampleDir: data.sample_dir || "",
        loading: false, error: "",
        krakenPresent: !!kraken.present,
        krakenFiles: kraken.files || [],
        krakenDir: kraken.sample_dir || "",
      });
    } catch (err) {
      setFolderModal((prev) => ({ ...prev, loading: false, error: String(err) }));
    }
  }

  function closeFolderModal() {
    setFolderModal({ open: false, project: "", sample: "", files: [], sampleDir: "", loading: false, error: "", krakenPresent: false, krakenFiles: [], krakenDir: "" });
  }

  // --- Kraken ID Parse on a single Step 1 sample -------------------------

  // mode: "full" (identify, parse, BLAST) by default; the Step 1 Results
  // "Clean reads…" button opens it on "parse_only", the read clean-up.
  function openKrakenModal(project, sample, mode = "full") {
    if (!project || !sample) return;
    const key = krakenRunKey(project, sample);
    // A run in progress for this sample is shown as it stands, not reset.
    setKrakenRuns((runs) => (runs[key]?.running
      ? runs
      : { ...runs, [key]: { ...NO_KRAKEN_RUN, project, sample, mode } }));
    showKrakenRun(key);
  }

  // Open the window on one entry of krakenRuns (also what a corner chip does).
  function showKrakenRun(key) {
    setKrakenOpenKey(key);
    krakenDbs.reload();
    fetch(`${API_BASE}/api/kraken/blast-dbs`)
      .then((r) => (r.ok ? r.json() : { current: "", databases: [] }))
      .then((info) => setKrakenBlastDbInfo({ current: info.current || "", databases: info.databases || [] }))
      .catch(() => setKrakenBlastDbInfo({ current: "", databases: [] }));
  }

  // Closing while a run is in progress just hides the window — the job keeps
  // running in the background (server-side), its poll keeps its entry current,
  // and its chip opens it again. Anything else is put away.
  function closeKrakenModal() {
    const key = krakenOpenKey;
    setKrakenRuns((runs) => (runs[key]?.running ? runs : withoutKey(runs, key)));
    setKrakenOpenKey("");
  }

  async function runKrakenForSample() {
    const key = krakenOpenKey;
    const { project, sample, mode, taxon, blastDb, running } = krakenModal;
    if (running || !project || !sample) return;
    if ((mode === "full" || mode === "parse_only") && !taxon.trim()) return;
    patchKrakenRun(key, {
      running: true, status: "running", log: [], jobId: null, stopping: 0,
      startedAt: Date.now(),
      // What this run uses, so its window still says so if the default changes.
      db: krakenDbChosen,
    });
    const refused = (why) => patchKrakenRun(key, (run) => ({
      ...run, running: false, status: "failed", log: [...run.log, `ERROR: ${why}`],
    }));
    try {
      const res = await fetch(
        `${API_BASE}/api/projects/${encodeURIComponent(project)}/kraken/run`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            sample, mode, taxon: taxon.trim() || null,
            kraken_db: krakenDbChosen || null,
            // Only a full run BLASTs; the other modes ignore this server-side.
            blast_db: mode === "full" ? ((blastDb || "").trim() || null) : null,
          }),
        }
      );
      if (!res.ok) {
        const detail = await res.json().catch(() => ({}));
        refused(detail.detail || res.status);
        return;
      }
      const { job_id } = await res.json();
      patchKrakenRun(key, { jobId: job_id });
      followKrakenRun(key, job_id);
    } catch (err) {
      refused(err.message);
    }
  }

  // Stop the run in the window. The server ends its whole process group, so
  // nothing it started is left behind; the poll then reports it as stopped.
  async function stopKrakenRun() {
    const key = krakenOpenKey;
    const { sample, jobId } = krakenModal;
    if (!jobId) return;
    const ok = await askOnPage({
      okLabel: "Stop this run", cancelLabel: "Keep running",
      message: `Stop the Kraken run on ${sample}?\n\n` +
        "Work it has not finished is lost, and running this sample again starts from the " +
        "beginning. Other Kraken runs are not affected.",
    });
    if (!ok) return;
    patchKrakenRun(key, { stopping: Date.now() });
    let why = "";
    try {
      const res = await fetch(`${API_BASE}/api/jobs/${jobId}/stop`, { method: "POST" });
      if (res.ok) return;
      // 409: it ended by itself while the question was open. Its poll says how.
      if (res.status !== 409) why = (await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`;
    } catch (e) {
      why = e.message || "network error";
    }
    patchKrakenRun(key, { stopping: 0 });
    if (why) askOnPage({ notice: true, message: `Could not stop the Kraken run on ${sample}: ${why}` });
  }

  function followKrakenRun(key, jobId) {
    // Polled, not streamed — same OOD /rnode proxy hazard as the job watcher
    // above (see job_logtext in backend/app/main.py).
    krakenPollsRef.current[key]?.close();
    let timer = null, finished = false, errors = 0, lastLog = null;
    const handle = { close() { finished = true; if (timer) { clearTimeout(timer); timer = null; } } };
    krakenPollsRef.current[key] = handle;
    const end = (status) => {
      handle.close();
      if (krakenPollsRef.current[key] === handle) delete krakenPollsRef.current[key];
      krakenEndedRef.current(key, status);
    };
    const tick = () => {
      if (finished) return;
      fetch(`${API_BASE}/api/jobs/${jobId}/logtext`)
        .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`http ${r.status}`))))
        .then((d) => {
          if (finished) return;
          errors = 0;
          // Only a log that grew is worth redrawing the page for: Kraken is
          // silent for minutes at a time, and several runs may be polling.
          if (typeof d.log === "string" && d.log !== lastLog) {
            lastLog = d.log;
            const lines = d.log.split("\n");
            if (lines.length && lines[lines.length - 1] === "") lines.pop();
            patchKrakenRun(key, { log: lines });
          }
          if (d.status === "succeeded" || d.status === "failed" || d.status === "cancelled") {
            end(d.status);
            return;
          }
          // A run nobody is looking at is asked about less often.
          timer = setTimeout(tick, krakenOpenKeyRef.current === key ? 1500 : 4000);
        })
        .catch(() => {
          if (finished) return;
          errors += 1;
          if (errors < 40) { timer = setTimeout(tick, 2000); return; }
          patchKrakenRun(key, (run) => ({
            ...run, log: [...run.log, "ERROR: The server stopped answering about this run, so its progress is no longer followed here."],
          }));
          end("failed");
        });
    };
    tick();
  }

  // A run ended. Assigned on every render, so what is refreshed is what is on
  // screen now and not what was when Run was clicked.
  krakenEndedRef.current = (key, status) => {
    const run = krakenRuns[key];
    const seen = krakenOpenKey === key;
    // Nothing more to see from a run that ended well, or was stopped, out of
    // sight. One that failed keeps its chip.
    if (!seen && status !== "failed") setKrakenRuns((runs) => withoutKey(runs, key));
    else patchKrakenRun(key, { running: false, stopping: 0, status });
    if (!run) return;
    const { project, sample } = run;
    // Refresh the project's sample browser so the new Kraken outputs
    // (incl. parsed-read fastqs) appear under the sample, and drop any
    // stale cached file list for it.
    if (projExpanded[project]) loadProjData(project);
    // Which samples have Kraken results, for the Step 1 rows' "Krona" buttons: a
    // run that worked adds one, and one stopped early takes its folder away.
    if (status !== "failed") loadProjectKrakenDirs(project);
    // A full run that failed after Kraken still made its chart.
    setKrakenChartsTick((n) => n + 1);
    if (status === "succeeded") {
      // The backend auto-imports the parsed-read fastqs into the project's
      // inputs (download/) on success; refresh the Inputs pane so they
      // show up immediately, ready to re-run through vSNP.
      if (project === selectedProject) loadInputs(project);
    }
    setSampleKrakenFiles((prev) => Object.fromEntries(
      Object.entries(prev).filter(([k]) => !k.startsWith(`${project}::`))));
    // Refresh the sample's cross-tool Kraken files if its folder is open.
    if (folderModal.open && folderModal.project === project && folderModal.sample === sample) {
      openStep1FolderModal(project, sample);
    }
  };

  // Runs already going when the page loads (a reload, or a second tab) get
  // their chips back, so they can still be watched and stopped.
  useEffect(() => {
    fetch(`${API_BASE}/api/kraken/runs/active`)
      .then((r) => (r.ok ? r.json() : { runs: [] }))
      .then(({ runs: active }) => (active || []).forEach((r) => {
        const key = krakenRunKey(r.project, r.sample);
        if (krakenPollsRef.current[key]) return;
        setKrakenRuns((runs) => ({
          ...runs,
          [key]: {
            ...NO_KRAKEN_RUN, project: r.project, sample: r.sample, mode: r.mode,
            taxon: r.taxon || "", db: r.kraken_db || "", blastDb: r.blast_db || "",
            running: true, status: "running", jobId: r.job_id, startedAt: r.started_at,
          },
        }));
        followKrakenRun(key, r.job_id);
      }))
      .catch(() => {});
    return () => Object.values(krakenPollsRef.current).forEach((h) => h.close());
  }, []);

  function downloadFolderFile(project, path) {
    if (!project || !path) return;
    const url = `${API_BASE}/api/projects/${encodeURIComponent(project)}/download-file?path=${encodeURIComponent(path)}`;
    const a = document.createElement("a");
    a.href = url;
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  }

  function formatBytes(bytes) {
    if (bytes == null) return "";
    if (bytes < 1024) return `${bytes} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let v = bytes / 1024;
    let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(v >= 10 ? 0 : 1)} ${units[i]}`;
  }

  function igvServeUrl(project, absPath) {
    return `${API_BASE}/api/projects/${encodeURIComponent(project)}/serve?path=${encodeURIComponent(absPath)}`;
  }

  async function openSampleInIgv(project, sample) {
    if (!project || !sample) {
      askOnPage({ notice: true, message: "IGV: missing project or sample." });
      return;
    }
    if (igvPopoutOpen) {
      const w = igvPopoutRef.current;
      if (w && !w.closed) {
        try {
          w.postMessage({ type: "vsnpAddSample", project, sample }, window.location.origin);
          w.focus();
        } catch (e) { /* fall through to drawer */ }
        return;
      }
      igvPopoutRef.current = null;
      setIgvPopoutOpen(false);
    }
    const res = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(project)}/step1/files?sample=${encodeURIComponent(sample)}`);
    if (!res.ok) {
      askOnPage({ notice: true, message: `IGV: cannot resolve sample files (HTTP ${res.status}).` });
      return;
    }
    const data = await res.json();
    if (!data.bam || !data.reference_fasta) {
      // Name what is actually missing, and where it looked. "BAM or reference
      // FASTA not found" gave no way to tell an unaligned sample from a broken
      // viewer, and the two were reported as the same bug.
      const missing = [];
      if (!data.bam) missing.push("no BAM");
      if (!data.reference_fasta) missing.push("no reference FASTA");
      const where = data.alignment_dir || data.sample_dir || "";
      askOnPage({ notice: true, message: `IGV cannot open ${sample}: ${missing.join(" and ")}.\n\n`
        + (data.alignment_dir
          ? `Looked in ${where}`
          : "This sample has no alignment directory, so Step 1 has not aligned "
            + "it yet — there are reads but nothing to view."
             + (where ? `\n\nSample directory: ${where}` : "")) });
      return;
    }
    const baiPath = data.bam.endsWith(".bam") ? `${data.bam}.bai` : "";
    setIgvPanel((prev) => {
      if (!prev.open) {
        const firstTrack = { project, sample, bamPath: data.bam, baiPath, displayName: sample };
        return {
          open: true,
          project,
          referenceFastaPath: data.reference_fasta,
          referenceFaiPath: `${data.reference_fasta}.fai`,
          tracks: [firstTrack],
          status: "",
        };
      }
      const prevRefName = (prev.referenceFastaPath || "").split("/").pop();
      const newRefName = (data.reference_fasta || "").split("/").pop();
      if (prevRefName !== newRefName) {
        return { ...prev, status: `Cannot mix references (${prevRefName} vs ${newRefName}).` };
      }
      if (prev.tracks.some((t) => t.project === project && t.sample === sample)) {
        return { ...prev, status: `${sample} already loaded.` };
      }
      const displayName = project !== prev.project ? `${project}/${sample}` : sample;
      const newTrack = { project, sample, bamPath: data.bam, baiPath, displayName };
      return { ...prev, tracks: [...prev.tracks, newTrack], status: "" };
    });
  }

  function closeIgvPanel() {
    if (igvBrowserRef.current) {
      try { if (igvLib) igvLib.removeBrowser(igvBrowserRef.current); } catch (e) { /* ignore */ }
      igvBrowserRef.current = null;
    }
    setIgvPanel({ open: false, project: "", referenceFastaPath: "", referenceFaiPath: "", tracks: [], status: "", height: 45, fullscreen: false });
  }

  function toggleIgvFullscreen() {
    setIgvPanel((prev) => ({ ...prev, fullscreen: !prev.fullscreen }));
  }

  function popOutIgv() {
    if (!igvPanel.open || igvPanel.tracks.length === 0) return;
    const trackParts = igvPanel.tracks.map((t) => `${t.project}:${t.sample}`);
    const base = window.location.pathname.replace(/[^/]*$/, "");
    const url = `${base}?view=igv&tracks=${encodeURIComponent(trackParts.join(","))}`;
    const w = window.open(url, "vsnp_igv_popout");
    if (!w) {
      askOnPage({ notice: true, message: "Pop out blocked by browser. Allow popups for this site and try again." });
      return;
    }
    igvPopoutRef.current = w;
    setIgvPopoutOpen(true);
    if (igvBrowserRef.current) {
      try { if (igvLib) igvLib.removeBrowser(igvBrowserRef.current); } catch (e) { /* ignore */ }
      igvBrowserRef.current = null;
    }
    setIgvPanel({ open: false, project: "", referenceFastaPath: "", referenceFaiPath: "", tracks: [], status: "", height: 45, fullscreen: false });
  }

  function startIgvResize(e) {
    e.preventDefault();
    const onMove = (ev) => {
      const distFromBottom = window.innerHeight - ev.clientY;
      const newHeight = Math.min(95, Math.max(15, (distFromBottom / window.innerHeight) * 100));
      setIgvPanel((prev) => ({ ...prev, height: newHeight }));
    };
    const onUp = () => {
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
      document.body.style.userSelect = "";
    };
    document.body.style.userSelect = "none";
    document.addEventListener("mousemove", onMove);
    document.addEventListener("mouseup", onUp);
  }

  useEffect(() => {
    if (!igvPanel.open || igvPanel.tracks.length === 0) return;
    let cancelled = false;
    if (!igvBrowserRef.current) {
      const config = {
        reference: {
          id: igvPanel.referenceFastaPath.split("/").pop().replace(/\.(fa|fasta)$/i, "") || "ref",
          fastaURL: igvServeUrl(igvPanel.project, igvPanel.referenceFastaPath),
          indexURL: igvServeUrl(igvPanel.project, igvPanel.referenceFaiPath),
        },
        tracks: igvPanel.tracks.map((t) => ({
          type: "alignment",
          format: "bam",
          name: t.displayName || t.sample,
          url: igvServeUrl(t.project || igvPanel.project, t.bamPath),
          indexURL: igvServeUrl(t.project || igvPanel.project, t.baiPath),
        })),
      };
      const target = igvContainerRef.current;
      if (!target) return;
      loadIgv().then((lib) => {
        if (cancelled) return null;
        return lib.createBrowser(target, config);
      }).then((browser) => {
        if (!browser) return;
        if (cancelled) {
          try { igvLib.removeBrowser(browser); } catch (e) { /* ignore */ }
          return;
        }
        igvBrowserRef.current = browser;
      }).catch((err) => {
        setIgvPanel((prev) => ({ ...prev, status: `IGV failed to load: ${err && err.message ? err.message : err}` }));
      });
      return () => { cancelled = true; };
    }
    const browser = igvBrowserRef.current;
    const loadedSet = new Set(
      (browser.trackViews || [])
        .map((tv) => tv && tv.track && tv.track.name)
        .filter(Boolean)
    );
    const toLoad = igvPanel.tracks.filter((t) => !loadedSet.has(t.displayName || t.sample));
    for (const t of toLoad) {
      browser.loadTrack({
        type: "alignment",
        format: "bam",
        name: t.displayName || t.sample,
        url: igvServeUrl(t.project || igvPanel.project, t.bamPath),
        indexURL: igvServeUrl(t.project || igvPanel.project, t.baiPath),
      }).catch((err) => {
        setIgvPanel((prev) => ({ ...prev, status: `Track ${t.sample} failed: ${err && err.message ? err.message : err}` }));
      });
    }
  }, [igvPanel.open, igvPanel.tracks, igvPanel.referenceFastaPath, igvPanel.project]);

  function openEditVcf(sample, project = "") {
    if (!sample) return;
    setEditVcfSample(sample);
    setEditVcfProject(project || selectedProject || "");
    setEditVcfLocus("");
    setEditVcfAlt("");
    setEditVcfNote("");
    setEditVcfReason("");
    setEditVcfCurrent(null);
    setEditVcfOpen(true);
  }

  async function fetchCurrentVcfCall() {
    const project = editVcfProject || selectedProject;
    if (!project || !editVcfSample || !editVcfLocus) {
      askOnPage({ notice: true, message: "Select a sample and locus first." });
      return;
    }
    const res = await fetch(`${API_BASE}/api/projects/${project}/vcf_lookup`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        sample: editVcfSample,
        locus: editVcfLocus
      })
    });
    if (!res.ok) {
      const msg = await res.json();
      askOnPage({ notice: true, message: typeof msg.detail === "string" ? msg.detail : "Lookup failed" });
      return;
    }
    const data = await res.json();
    setEditVcfCurrent(data);
    if (data?.alt) {
      setEditVcfAlt(String(data.alt).toUpperCase());
    }
  }

  async function submitEditVcf() {
    const project = editVcfProject || selectedProject;
    if (!project || !editVcfSample) {
      askOnPage({ notice: true, message: "Select a project to edit this sample." });
      return;
    }
    // bcftools comes from the vsnp3 conda env — the backend resolves it from
    // PATH and returns a clear error if it's genuinely missing. No client-side
    // path check needed.
    if (!editVcfLocus || !editVcfAlt) {
      askOnPage({ notice: true, message: "Locus and ALT are required." });
      return;
    }
    if (!editVcfReason) {
      askOnPage({ notice: true, message: "Please select a reason for the edit." });
      return;
    }
    const res = await fetch(`${API_BASE}/api/projects/${project}/vcf_edit`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        sample: editVcfSample,
        locus: editVcfLocus,
        new_alt: editVcfAlt,
        note: editVcfNote,
        reason: editVcfReason,
        pass_filters: editVcfPassFilters
      })
    });
    if (!res.ok) {
      const msg = await res.json();
      askOnPage({ notice: true, message: msg.detail || "VCF edit failed" });
      return;
    }
    const data = await res.json();
    const setFields = Object.entries((data.entry && data.entry.set) || {});
    const setNote = setFields.length
      ? `\nAlso set so Step 2 accepts the call: ${setFields.map(([k, v]) => `${k}=${v}`).join(", ")} (marked CURATED; measured values kept in the header and log).`
      : editVcfPassFilters
        ? "\nQUAL, MQ and AC already pass Step 2's thresholds; only the ALT changed."
        : "\nOnly the ALT changed, as requested.";
    // What happened to the copy Step 2 compares (vcf_database): updated in
    // place, not there yet, or left alone because it is not this sample's own
    // Step 1 VCF. The user is told which, here, every time.
    const dbNote = data.vcf_database?.message ? `\n\nStep 2: ${data.vcf_database.message}` : "";
    askOnPage({ notice: true, message: `VCF patched:\n${data.patched_vcf}${setNote}${dbNote}` });
    setEditVcfOpen(false);
    if (project === selectedProject) {
      await loadQC();
      setEditVcfCurrent(null);
      if (step2Mode === "build" && step2UseVcfDb) {
        await step2Setup();
      } else {
        setStep2SetupMsg(data.vcf_database?.message || "Patched VCF created. The next Step 2 Run uses it.");
      }
      await loadStep2Outputs();
    }
  }

  async function addPosthocFolder() {
    let picked = "";
    if (window?.vsnp?.selectPath) {
      picked = await window.vsnp.selectPath({
        kind: "folder",
        title: "Select Step 1 folder",
        defaultPath: settings.projects_root || undefined
      });
    } else {
      picked = (await askOnPage({ title: "Step 1 folder", message: "Enter Step 1 folder path:", okLabel: "Add", input: { placeholder: "/path/to/step1" } }));
    }
    if (!picked) return;
    setPosthocFolders((prev) => (prev.includes(picked) ? prev : [...prev, picked]));
  }

  function removePosthocFolder(path) {
    setPosthocFolders((prev) => prev.filter((p) => p !== path));
  }

  function togglePosthocCurrentProject() {
    if (!selectedProject || !settings.projects_root) return;
    const step1Path = `${settings.projects_root}/${selectedProject}/step1`;
    setPosthocFolders((prev) =>
      prev.includes(step1Path) ? prev.filter((p) => p !== step1Path) : [...prev, step1Path]
    );
  }

  async function resolvePosthocSamples(samples) {
    if (!samples.length) return;
    setPosthocResolveMsg("");
    try {
      const res = await fetch(`${API_BASE}/api/posthoc/step1/resolve_samples`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ samples })
      });
      if (!res.ok) {
        const msg = await res.json();
        setPosthocResolveMsg(msg.detail || "Sample lookup failed");
        return;
      }
      const data = await res.json();
      const foundDirs = (data.found || []).map((row) => row.sample_dir).filter(Boolean);
      setPosthocFolders((prev) => {
        const merged = [...prev];
        for (const dir of foundDirs) {
          if (!merged.includes(dir)) {
            merged.push(dir);
          }
        }
        return merged;
      });
      const missing = data.missing || [];
      const noteParts = [];
      if (foundDirs.length) noteParts.push(`Added ${foundDirs.length}`);
      if (missing.length) noteParts.push(`Missing ${missing.length}`);
      setPosthocResolveMsg(noteParts.join(" · "));
      if (missing.length) {
        setPosthocResolveMsg(`${noteParts.join(" · ")} (e.g., ${missing.slice(0, 3).join(", ")})`);
      }
    } catch {
      setPosthocResolveMsg("Sample lookup failed");
    }
  }

  async function loadPosthoc() {
    if (!posthocFolders.length) return;
    setPosthocLoading(true);
    setPosthocError("");
    try {
      const res = await fetch(`${API_BASE}/api/posthoc/step1/scan`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ folders: posthocFolders })
      });
      if (!res.ok) {
        const msg = await res.json();
        setPosthocError(msg.detail || "Post-hoc scan failed");
        setPosthocRows([]);
      } else {
        const data = await res.json();
        setPosthocRows(data || []);
      }
    } catch {
      setPosthocError("Post-hoc scan failed");
      setPosthocRows([]);
    } finally {
      setPosthocLoading(false);
    }
  }

  return (
    <div className="app">
      {/* Draggable dividers for every two-pane row on the page (see
          SplitPane.jsx). One element, no per-row wiring. */}
      <PaneSplitters />
      <header className="app-header">
        <div className="app-brand">
          <img className="app-logo" src="vSNP_icon_align_256.png" alt="vSNP alignment icon" />
          <div>
            <h1>
              vSNP GUI <span className="version-tag">{serverVersion || APP_VERSION}</span>
            </h1>
            <p>Local workflows for vSNP3 implementation</p>
          </div>
        </div>
        <div className="header-actions">
          <ThemeToggle />
          <div className="status-pill">
            <span className="dot" data-state={jobStatus}></span>
            <span>{jobStatus}</span>
          </div>
        </div>
      </header>

      <main className="layout">
        <datalist id="reference-options">
          {references.map((ref) => (
            <option key={ref.path || ref.name} value={ref.name} />
          ))}
        </datalist>
        {!configLoaded ? (
          <div className="panel alert-banner">
            <strong>Starting up…</strong> <Elapsed /> Gathering saved settings and this session's resources.
            The first load of a fresh session can take a few minutes on an HPC filesystem —
            nothing is wrong, and this message clears by itself.
          </div>
        ) : !settingsReady ? (
          <div className="panel alert-banner">
            <strong>Setup required:</strong> Set the vSNP3 path and the Projects root in Settings,
            then click Save &amp; Refresh.
          </div>
        ) : config?.projects_root_problem ? (
          <div className="panel alert-banner">
            <strong>Projects root cannot be used:</strong> {config.projects_root_problem}{" "}
            No project can be created or run there. Choose a folder you can write as the
            Projects root in Settings, then click Save &amp; Refresh.
            {config.jobs_dir ? <> Until then job logs are written to <code>{config.jobs_dir}</code>.</> : null}
            {!showSetup ? (
              <>{" "}<button className="ghost action" onClick={() => setShowSetup(true)}>Show Settings</button></>
            ) : null}
          </div>
        ) : null}
        <section className="status-strip">
          <div className="status-item">
            <span className="status-label">Project</span>
            <span className="status-value">{selected?.display_name || selected?.name || "None"}</span>
          </div>
          <div className="status-item">
            <span className="status-label">FASTQ</span>
            <span className="status-value">{selected?.fastq_count ?? 0}</span>
          </div>
          <div className="status-item">
            <span className="status-label">Step 1 Samples</span>
            <span className="status-value">{selected?.step1_samples ?? 0}</span>
          </div>
          <div className="status-item">
            <span className="status-label">VCFs Ready</span>
            <span className="status-value">{selected?.step2_vcfs ?? 0}</span>
          </div>
          <div className="status-item">
            <span className="status-label">Job Status</span>
            <span className="status-value">{jobStatus}</span>
          </div>
        </section>

        <div className="row-header">
          <h2>Setup</h2>
          <button className="ghost" onClick={() => setShowSetup(!showSetup)}>
            {showSetup ? "Hide" : "Show"}
          </button>
        </div>

        {showSetup ? (
          <div className="row-grid" style={{gridTemplateColumns: "1fr"}}>
            <section className="panel">
            <div className="panel-header">
              <h2>Settings</h2>
            </div>
            <div className="input-columns settings-stack">
              <div className="input-column">
                <label className="label" style={{fontWeight:600, color:"var(--text)", fontSize:"13px", marginBottom:0}}>Required</label>
                <div className="settings-row">
                  <label className="label">vSNP3 path</label>
                  <input
                    placeholder="/path/to/vsnp3"
                    value={settings.vsnp3_path}
                    onChange={(e) => setSettings({ ...settings, vsnp3_path: e.target.value })}
                  />
                  <span style={{display:"inline-flex", alignItems:"center", gap:"4px"}}>
                    {canPickPath ? (
                      <button
                        className="ghost action"
                        onClick={() =>
                          pickPath(
                            "directory",
                            "Select vSNP3 folder",
                            settings.vsnp3_path,
                            (value) => setSettings({ ...settings, vsnp3_path: value })
                          )
                        }
                      >
                        Choose
                      </button>
                    ) : null}
                    {pathValidation.vsnp3_path === true ? (
                      <span style={{color:"var(--success)", fontWeight:600, fontSize:"14px"}}>&#10003;</span>
                    ) : (
                      <span style={{color:"var(--danger)", fontWeight:600, fontSize:"14px"}}>&#10007;</span>
                    )}
                  </span>
                </div>
                <div className="settings-row">
                  <label className="label" />
                  <span style={{fontSize:"12px", color:"var(--muted)", display:"inline-flex", alignItems:"center", gap:"8px", flexWrap:"wrap", minWidth:0}}>
                    {config?.path_overrides?.vsnp3_path ? (
                      <>
                        <span style={{fontWeight:600, color:"var(--warning)"}}>Custom path</span>
                        <span style={{minWidth:0, overflowWrap:"anywhere"}}>
                          site default: {config?.path_defaults?.vsnp3_path || "(none detected)"}
                        </span>
                        <button
                          className="ghost action"
                          onClick={() => persistVsnp3({ vsnp3_path: "" })}
                          title="Clear the custom path and follow this deployment's shared vSNP3 install"
                        >Use site default</button>
                      </>
                    ) : (
                      <span>Site default — follows this deployment&apos;s shared tools location.</span>
                    )}
                  </span>
                  <span />
                </div>
                <div className="settings-row">
                  <label className="label">Saved vSNP3 paths</label>
                  <span style={{display:"flex", alignItems:"center", gap:"6px", flexWrap:"wrap", minWidth:0}}>
                    <select
                      value=""
                      style={{flex:"1 1 240px", minWidth:0}}
                      onChange={(e) => jumpToVsnp3Location(e.target.value)}
                      title="Jump the vSNP3 path to the site default or a saved location"
                    >
                      <option value="">↦ Jump to a location…</option>
                      <option value="__site_default__">
                        ⌂ Site default{config?.path_defaults?.vsnp3_path ? ` — ${config.path_defaults.vsnp3_path}` : ""}
                      </option>
                      {(settings.saved_vsnp3_paths || []).map((r) => (
                        <option key={r} value={r}>{r}</option>
                      ))}
                    </select>
                    <button
                      className="ghost action"
                      onClick={saveCurrentVsnp3Location}
                      disabled={
                        !settings.vsnp3_path ||
                        settings.vsnp3_path === (config?.path_defaults?.vsnp3_path || "") ||
                        (settings.saved_vsnp3_paths || []).includes(settings.vsnp3_path)
                      }
                      title="Save the current vSNP3 path as a bookmark (the site default is always offered)"
                    >★ Save current</button>
                    <button
                      className="ghost action"
                      onClick={() => removeSavedVsnp3Location(settings.vsnp3_path)}
                      disabled={!(settings.saved_vsnp3_paths || []).includes(settings.vsnp3_path)}
                      title="Remove the current vSNP3 path from saved locations"
                    >Remove</button>
                  </span>
                </div>
                <div className="settings-row">
                  <label className="label">Projects root</label>
                  <input
                    placeholder="/path/to/projects"
                    value={settings.projects_root}
                    onChange={(e) => setSettings({ ...settings, projects_root: e.target.value })}
                  />
                  <span style={{display:"inline-flex", alignItems:"center", gap:"4px"}}>
                    <button className="ghost action" onClick={openFolderBrowser}>Browse…</button>
                    {canPickPath ? (
                      <button
                        className="ghost action"
                        onClick={() =>
                          pickPath(
                            "directory",
                            "Select projects root",
                            settings.projects_root,
                            (value) => setSettings({ ...settings, projects_root: value })
                          )
                        }
                      >
                        Choose
                      </button>
                    ) : null}
                    {pathValidation.projects_root === true ? (
                      <span style={{color:"var(--success)", fontWeight:600, fontSize:"14px"}}>&#10003;</span>
                    ) : (
                      <span style={{color:"var(--danger)", fontWeight:600, fontSize:"14px"}}>&#10007;</span>
                    )}
                    <DiskSpace disk={projectsRootDisk} />
                  </span>
                </div>
                {config?.projects_root_problem && settings.projects_root === config.projects_root ? (
                  <div className="settings-row">
                    <span />
                    <span style={{color:"var(--danger)", fontSize:"13px"}}>
                      {config.projects_root_problem} Choose a folder you can write.
                    </span>
                    <span />
                  </div>
                ) : null}
                <div className="settings-row">
                  <label className="label">Saved locations</label>
                  <span style={{display:"flex", alignItems:"center", gap:"6px", flexWrap:"wrap", minWidth:0}}>
                    <select
                      value=""
                      style={{flex:"1 1 240px", minWidth:0}}
                      onChange={(e) => jumpToLocation(e.target.value)}
                      disabled={!(settings.saved_project_roots && settings.saved_project_roots.length)}
                      title="Jump the Projects root to a saved location"
                    >
                      <option value="">
                        {settings.saved_project_roots && settings.saved_project_roots.length
                          ? "↦ Jump to a saved location…"
                          : "No saved locations yet"}
                      </option>
                      {(settings.saved_project_roots || []).map((r) => (
                        <option key={r} value={r}>{r}</option>
                      ))}
                    </select>
                    <button
                      className="ghost action"
                      onClick={saveCurrentLocation}
                      disabled={!settings.projects_root || (settings.saved_project_roots || []).includes(settings.projects_root)}
                      title="Save the current Projects root as a bookmark"
                    >★ Save current</button>
                    <button
                      className="ghost action"
                      onClick={() => removeSavedLocation(settings.projects_root)}
                      disabled={!(settings.saved_project_roots || []).includes(settings.projects_root)}
                      title="Remove the current Projects root from saved locations"
                    >Remove</button>
                  </span>
                </div>
              </div>
              <div className="input-column">
                {/* No "Optional" heading: it labelled a group of one, and a
                    setting that is plainly not required needs no announcing.
                    bcftools is provided by the vsnp3 conda env (resolved from
                    PATH by the backend), so there's no path to configure. */}
                <div className="settings-row">
                  <label className="label">Max parallel</label>
                  <input
                    type="number"
                    min="1"
                    max="8"
                    style={{width:"60px"}}
                    value={settings.step1_max_parallel}
                    onChange={(e) =>
                      setSettings({ ...settings, step1_max_parallel: Number(e.target.value) || 1 })
                    }
                  />
                  <span />
                </div>
                <label className="checkbox">
                  <input
                    type="checkbox"
                    checked={settings.sra_allow_insecure_https}
                    onChange={(e) =>
                      setSettings({ ...settings, sra_allow_insecure_https: e.target.checked })
                    }
                  />
                  Allow insecure HTTPS for ENA
                </label>
              </div>
            </div>
            <div style={{display:"flex", justifyContent:"flex-end", alignItems:"center", gap:"12px", marginTop:"12px"}}>
              {settingsSaveError ? (
                <span role="alert" style={{color:"var(--danger)", fontSize:"13px", flex:"1 1 auto"}}>{settingsSaveError}</span>
              ) : null}
              <button onClick={saveSettings} title="Save these settings and reload the app with them — a new path only takes effect once this is clicked">Save &amp; Refresh</button>
            </div>
            </section>
          </div>
        ) : null}

        <div className="row-header">
          <h2>Projects & Inputs</h2>
          <button className="ghost" onClick={() => setShowRowProjects(!showRowProjects)}>
            {showRowProjects ? "Hide" : "Show"}
          </button>
        </div>

        {showRowProjects ? (
          <div className="row-grid">
          <section className={paneClass("panel", "projects")}>
            <div className="pane-head">
              <h2>Projects</h2>
              {paneExpand("projects", "the project list")}
            </div>
            <div className="row">
              <input
                placeholder="New project name (e.g. LSDV_India)"
                value={newProjectName}
                onChange={(e) => setNewProjectName(e.target.value.replace(/\s+/g, "_"))}
                title="Spaces are auto-converted to underscores. Letters, digits, _ - . are allowed; other characters will be rejected."
              />
              <select
                value={newProjectReference}
                onChange={(e) => setNewProjectReference(e.target.value)}
                title="Optional: set the reference at project creation. FMDV mode chooses the lineage reference per sample at Step 1 and adds the Sequences tab to Inputs."
                style={{ minWidth: "10rem" }}
              >
                <option value="">-- reference (optional) --</option>
                <option value="__fmdv__">FMDV mode (reference chosen per sample)</option>
                <ReferenceOptions references={references} />
              </select>
              <button onClick={createProject}>Create</button>
            </div>
            <div className="row" style={{ marginTop: "4px" }}>
              <input
                type="search"
                placeholder="Filter samples in expanded projects…"
                value={projSampleFilter}
                onChange={(e) => setProjSampleFilter(e.target.value)}
                title="Case-insensitive. Expand a project, then type to show only matching samples."
                style={{ flex: 1 }}
              />
              {projSampleFilter ? (
                <button className="ghost-btn" onClick={() => setProjSampleFilter("")} title="Clear filter">Clear</button>
              ) : null}
            </div>
            {projectsScanning ? (
              // Loud on purpose. This can run for minutes on a large influenza
              // root, and while it does the pane looks like it has simply
              // failed to load anything — so the notice has to read as "still
              // working, wait", not as a footnote.
              <div className="note scanning" style={{display:"flex", alignItems:"center", gap:"8px"}}>
                <span className="pulse-dot" />
                <span>
                  <strong>Scanning projects…</strong> <Elapsed />{" "}
                  {typeof projectsScanning === "string" && projectsScanning
                    ? <code>{projectsScanning}</code> : null}{" "}
                  Counting samples and VCFs. Large projects take a while the first
                  time; this pane updates as soon as it finishes.
                </span>
              </div>
            ) : null}
            {projectsError ? (
              <div className="note warning" style={{display:"flex", alignItems:"center", gap:"8px", flexWrap:"wrap"}}>
                <span><strong>Projects could not be listed:</strong> {projectsError}</span>
                <button
                  className="ghost-btn"
                  onClick={() => loadProjectsAndRefs(settings.projects_root || "")}
                >Retry scan</button>
              </div>
            ) : null}
            <div className="list">
              {!projectsScanning && !projectsError && projectsLoaded && projects.length === 0 ? (
                <div className="muted" style={{ padding: "6px 4px" }}>
                  No projects in this Projects root yet.
                </div>
              ) : null}
              {projects.map((p) => (
                <div key={p.name} style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
                <div
                  className={`list-item ${p.name === selectedProject ? "active" : ""}`}
                  role="button"
                  tabIndex={0}
                  onClick={() => setSelectedProject(p.name)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && e.target === e.currentTarget) setSelectedProject(p.name);
                  }}
                >
                  <div className="list-details">
                    <div className="list-title" style={{ display: "flex", alignItems: "center", gap: "0.4rem" }}>
                      <button
                        type="button"
                        className="expand-icon proj-expand"
                        aria-expanded={Boolean(projExpanded[p.name])}
                        aria-label={`${projExpanded[p.name] ? "Hide" : "Show"} the samples in ${p.display_name || p.name}`}
                        title={projExpanded[p.name] ? "Hide this project's samples" : "Show this project's samples"}
                        onClick={(e) => { e.stopPropagation(); toggleProjectExpand(p.name); }}
                      >
                        {projExpanded[p.name] ? "▾" : "▸"}
                      </button>
                      <span>{p.display_name || p.name}</span>
                      {p.scope === "shared" ? (
                        <span
                          title="Shared project (visible to all members of the project group)"
                          style={{
                            fontSize: "0.7em",
                            padding: "1px 6px",
                            borderRadius: "10px",
                            background: "var(--badge-info-bg)",
                            color: "var(--badge-info-fg)",
                            fontWeight: 600,
                            letterSpacing: "0.02em",
                          }}
                        >
                          shared
                        </span>
                      ) : null}
                      {p.reference ? (
                        <span
                          title={`Reference: ${p.reference}`}
                          style={{
                            fontSize: "0.7em",
                            padding: "1px 6px",
                            borderRadius: "10px",
                            background: "var(--badge-success-bg)",
                            color: "var(--badge-success-fg)",
                            fontWeight: 600,
                            letterSpacing: "0.02em",
                          }}
                        >
                          {p.reference}
                        </span>
                      ) : null}
                    </div>
                    <div className="list-meta">
                      {/* No `?? p.step1_vcfs` fallback: vcfs_count is set on
                          every backend path, so it never fired, and producing
                          step1_vcfs cost one directory read per sample — 24,000
                          of them on an influenza project, each time this list
                          was fetched. */}
                      FASTQ: {p.fastq_count} | Step1: {p.step1_samples} | VCF DB: {p.vcfs_count}
                      {p.counts_unreadable ? (
                        <span title="This project's folders could not be read, so its counts are unknown."> ⚠</span>
                      ) : null}
                      {p.last_activity ? (
                        <span title={`Last activity: ${p.last_activity}`}> | {_formatActivity(p.last_activity)}</span>
                      ) : null}
                    </div>
                    {p._root ? (
                      <div
                        className="list-meta"
                        style={{ fontSize: "0.72em", opacity: 0.8, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", direction: "rtl", textAlign: "left" }}
                        title={`${p._root}/${p.name}`}
                      >
                        {p._root}/{p.name}
                      </div>
                    ) : null}
                  </div>
                  <div className="list-actions">
                    <button
                      className="ghost-btn"
                      onClick={(e) => {
                        e.stopPropagation();
                        archiveProject(p.name);
                      }}
                    >
                      Archive
                    </button>
                    {/* No Delete. Archive moves a project into
                        projects_archive/ and is reversible; deleting one is
                        an irreversible rmtree of every read, alignment and
                        result it holds, and this pane is reachable without
                        authentication behind the OOD proxy. Deleting a
                        project is a deliberate command-line act. */}
                  </div>
                </div>
                {/* Samples listed beneath the project name (Kraken-GUI layout).
                    Each sample expands to its Kraken results. */}
                {projExpanded[p.name] ? (
                  <div style={{ marginLeft: "1.1rem", display: "flex", flexDirection: "column", gap: "4px" }}>
                    {projData[p.name]?.loading ? (
                      <div className="muted" style={{ fontSize: "12px" }}>Loading samples… <Elapsed /></div>
                    ) : !projData[p.name] || projData[p.name].samples.length === 0 ? (
                      <div className="muted" style={{ fontSize: "12px" }}>
                        No samples yet. Add FASTQs in the Inputs panel, or run Step 1.
                      </div>
                    ) : (() => {
                      const q = projSampleFilter.trim().toLowerCase();
                      const shown = q
                        ? projData[p.name].samples.filter((g) => g.sample.toLowerCase().includes(q))
                        : projData[p.name].samples;
                      if (q && shown.length === 0) {
                        return <div className="muted" style={{ fontSize: "12px" }}>No samples match “{projSampleFilter}”.</div>;
                      }
                      // Drawn a window at a time against the panel's own scroll box
                      // (VirtualRows scrollParent): a 23,671-sample project opened
                      // here put every sample on the page, and every keystroke in
                      // the app then redrew them. The panel looks and scrolls as it
                      // did; the 4 px between cards is inside each row, so a row's
                      // height is the whole step to the next.
                      return (
                        <VirtualRows
                          scrollParent
                          items={shown}
                          itemKey={(g) => g.sample}
                          isOpen={(g) => !!sampleKrakenOpen[`${p.name}::${g.sample}`]}
                          estimate={33}
                          tallRows={4}
                          renderItem={(g) => {
                        const krakenDir = krakenDirForSample(projData[p.name].krakenDirs, g.sample);
                        const key = `${p.name}::${g.sample}`;
                        const open = !!sampleKrakenOpen[key];
                        const kRes = sampleKrakenFiles[key];
                        return (
                          <div style={{ paddingBottom: "4px" }}>
                          <div className="sample-row" style={{ border: "1px solid var(--border)", borderRadius: "8px", background: "var(--panel-2)" }}>
                            <div
                              style={{ display: "flex", alignItems: "center", gap: "8px", padding: "6px 10px", cursor: "pointer", fontSize: "12px" }}
                              onClick={() => toggleSample(p.name, g.sample, krakenDir)}
                              title="Show this sample's output files"
                            >
                              <span className="expand-icon" style={{ fontSize: "0.7em", color: "var(--muted)" }}>{open ? "▾" : "▸"}</span>
                              <span style={{ flex: 1, fontWeight: 600, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{g.sample}</span>
                              {g.isPair ? <span className="muted" style={{ fontSize: "10.5px" }}>R1+R2</span> : null}
                              {krakenDir ? (
                                <span title="Kraken ID Parse results available" style={{ fontSize: "10px", padding: "1px 6px", borderRadius: "10px", background: "#ede9fe", color: "#5b21b6", fontWeight: 600 }}>🧬 Kraken</span>
                              ) : null}
                            </div>
                            {open ? (
                              <div style={{ borderTop: "1px solid var(--border)", padding: "4px 10px 6px 24px", display: "flex", flexDirection: "column", gap: "6px" }}>
                                <div style={{ display: "flex", flexDirection: "column", gap: "3px" }}>
                                  <span className="muted" style={{ fontSize: "10px", fontWeight: 700, letterSpacing: "0.04em", textTransform: "uppercase" }}>vSNP outputs</span>
                                  {(() => {
                                    const s1 = sampleStep1Files[key];
                                    if (!s1 || s1.loading) return <span className="muted" style={{ fontSize: "11px" }}>Loading… <Elapsed /></span>;
                                    if (!(s1.files || []).length) return <span className="muted" style={{ fontSize: "11px" }}>No Step 1 outputs yet — run Step 1 for this sample.</span>;
                                    // The FMDV report first, then the sequences, then the rest as listed.
                                    const rank = (f) => /_FMDV_report\.pdf$/.test(f.name) ? 0 : /_FMDV_report\.html$/.test(f.name) ? 1
                                      : /_VP1\.fasta$/.test(f.name) ? 2 : /_consensus\.fasta$/.test(f.name) ? 3 : 9;
                                    return s1.files.slice().sort((a, b) => rank(a) - rank(b)).map((f) => sampleFileRow(p.name, f));
                                  })()}
                                </div>
                                {krakenDir ? (
                                  <div style={{ display: "flex", flexDirection: "column", gap: "3px" }}>
                                    <span className="muted" style={{ fontSize: "10px", fontWeight: 700, letterSpacing: "0.04em", textTransform: "uppercase" }}>🧬 Kraken outputs</span>
                                    {kRes?.loading ? (
                                      <span className="muted" style={{ fontSize: "11px" }}>Loading Kraken results… <Elapsed /></span>
                                    ) : !kRes || !(kRes.files || []).length ? (
                                      <span className="muted" style={{ fontSize: "11px" }}>No Kraken output files.</span>
                                    ) : (
                                      kRes.files.map((f) => sampleFileRow(p.name, f, "kraken"))
                                    )}
                                  </div>
                                ) : null}
                              </div>
                            ) : null}
                          </div>
                          </div>
                        );
                          }}
                        />
                      );
                    })()}
                  </div>
                ) : null}
                </div>
              ))}
            </div>
          </section>

          <section className={paneClass("panel", "inputs")}>
            <div className="pane-head">
              <h2>Inputs</h2>
              {paneExpand("inputs", "the Inputs pane")}
            </div>
            <div className="input-columns">
              <div className="input-column">
                <InputTabs value={inputTab} onChange={setInputTab} fmdvOn={fmdvOn} disabled={!selectedProject} />
                {inputTab === "fastq" ? (
                <div className="input-tab-body">
                <InputHelp line="Link a folder on the server, or upload files; paired reads are matched by _R1 and _R2.">
                  <p>Browse the server for FASTQ files or a folder, pick another project&apos;s <code>download/</code>,
                  or type a path. Linked files stay where they are; uploads are copied into this project&apos;s{" "}
                  <code>download/</code>.</p>
                  <p>A sample is named from the file up to its first underscore, so <code>Mg_280_R1.fastq.gz</code>
                  becomes <code>Mg-280</code>. Pairs are recognised by <code>_R1</code>/<code>_R2</code> or <code>_1</code>/<code>_2</code>.</p>
                </InputHelp>
                {window?.vsnp?.selectPath ? (
                  <button
                    onClick={async () => {
                      const picked = await window.vsnp.selectPath({
                        kind: "folder",
                        title: "Select FASTQ folder",
                        defaultPath: settings.projects_root || undefined
                      });
                      if (picked) {
                        setLocalPath(picked);
                        await linkLocal(picked);
                      }
                    }}
                    disabled={!selectedProject || !settingsReady}
                  >
                    Choose Folder
                  </button>
                ) : (
                  <div style={{display:"flex", flexDirection:"column", gap:"4px"}}>
                    {/* Browse the server filesystem and pick the FASTQs directly.
                        The dropdown below only knows about other projects'
                        download/ folders, and the custom-path box requires the
                        user to already know the path. */}
                    <button
                      type="button"
                      disabled={!selectedProject || !settingsReady}
                      onClick={openFileBrowser}
                      title="Browse the server filesystem and select FASTQ files or a folder to link into this project"
                    >
                      Browse server files…
                    </button>
                    <select
                      value={folderPickerMode === "custom" ? "__custom__" : ""}
                      disabled={!selectedProject || !settingsReady}
                      onChange={async (e) => {
                        const value = e.target.value;
                        if (value === "__custom__") {
                          setFolderPickerMode("custom");
                          return;
                        }
                        if (value === "") return;
                        setLocalPath(value);
                        await linkLocal(value);
                      }}
                      style={{fontSize:"13px"}}
                    >
                      <option value="">Pick a folder on the server…</option>
                      {projects
                        .filter((p) => p.name !== selectedProject && p._root)
                        .map((p) => {
                          const path = `${p._root}/${p.name}/download`;
                          return (
                            <option key={path} value={path}>
                              {p.name}/download {p.scope === "shared" ? "(shared)" : ""}
                            </option>
                          );
                        })}
                      <option value="__custom__">Custom path…</option>
                    </select>
                    {folderPickerMode === "custom" ? (
                      <div style={{display:"flex", gap:"4px", alignItems:"center"}}>
                        <input
                          type="text"
                          value={localPath}
                          onChange={(e) => setLocalPath(e.target.value)}
                          placeholder="/path/to/projects/<name>/download"
                          style={{flex:1, fontSize:"12px"}}
                          onKeyDown={async (e) => {
                            if (e.key === "Enter" && localPath.trim()) {
                              await linkLocal(localPath.trim());
                            }
                          }}
                        />
                        <BusyButton
                          className="ghost"
                          busyLabel="Linking…"
                          onClick={async () => {
                            if (localPath.trim()) await linkLocal(localPath.trim());
                          }}
                          disabled={!localPath.trim() || !selectedProject || !settingsReady}
                        >
                          Link
                        </BusyButton>
                        <button
                          className="ghost"
                          onClick={() => { setFolderPickerMode("dropdown"); setLocalPath(""); }}
                          title="Back to dropdown"
                        >
                          ↶
                        </button>
                      </div>
                    ) : null}
                  </div>
                )}
                {localPath ? <div className="note">Selected: {localPath}</div> : null}
                {linkLocalMsg ? (
                  <div className="note" style={{display:"flex", alignItems:"center", gap:"8px"}}>
                    <span style={{flex:1}}>{linkLocalMsg}</span>
                    <button
                      type="button"
                      className="ghost"
                      style={{fontSize:"11px", padding:"2px 8px"}}
                      onClick={() => setLinkLocalMsg("")}
                    >
                      Dismiss
                    </button>
                  </div>
                ) : null}
                <div className="block">
                  <div className="muted" style={{fontSize:"12px", margin:"4px 0 6px"}}>…or upload / drag & drop</div>
                  <div
                    className="dropzone"
                    onDragOver={(e) => e.preventDefault()}
                    onDrop={(e) => {
                      e.preventDefault();
                      uploadFiles(e.dataTransfer.files);
                    }}
                  >
                    <input
                      ref={uploadInputRef}
                      type="file"
                      multiple
                      style={{ display: "none" }}
                      onChange={(e) => {
                        const files = Array.from(e.target.files);
                        e.target.value = "";
                        uploadFiles(files);
                      }}
                    />
                    <button
                      type="button"
                      disabled={!selectedProject || !settingsReady}
                      onClick={() => uploadInputRef.current?.click()}
                    >
                      Choose Files
                    </button>
                    <span>Or drop FASTQ.GZ files here</span>
                  </div>
                  {!selectedProject || !settingsReady ? (
                    <div className="note warning">Select a project and complete Settings to enable uploads.</div>
                  ) : null}
                  {uploadStatus ? (
                    <div className="note" style={{display:"flex", alignItems:"center", gap:"8px"}}>
                      <span style={{flex:1}}>{uploadStatus}</span>
                      {uploadStatus.startsWith("Uploading") ? (
                        <button
                          type="button"
                          className="ghost"
                          onClick={cancelUpload}
                          title="Abort the in-progress upload (partial file will appear in the list below)"
                          style={{fontSize:"11px", padding:"2px 8px"}}
                        >
                          Cancel
                        </button>
                      ) : null}
                    </div>
                  ) : null}
                </div>
                </div>
                ) : null}
                {inputTab === "minknow" ? (
                <OntRunImport
                  apiBase={API_BASE}
                  project={selectedProject}
                  enabled={!!selectedProject && settingsReady}
                  onBrowse={openPathBrowser}
                  onImported={() => { loadAll(); loadInputs(selectedProject); }}
                />
                ) : null}
                {inputTab === "sequences" ? (
                  <SeqImport
                    apiBase={API_BASE}
                    project={selectedProject}
                    fmdvOn={fmdvOn}
                    enabled={!!selectedProject && settingsReady}
                    onImported={async () => {
                      // An imported sequence is a new Step 1 folder with a
                      // typing result: the Samples list, the Results rows
                      // (rescanned, since the scanner lists folders) and the
                      // VP1 typing table all change.
                      loadAll();
                      loadInputs(selectedProject);   // Ready to run: simulated reads land in download/
                      loadStep1Status();
                      loadQC({ refresh: true });
                      if (!fmdvOn) return;          // nothing to retype outside FMDV mode
                      try {
                        const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/fmdv`);
                        if (res.ok) setFmdvInfo(await res.json());
                      } catch { /* the next project switch reloads it */ }
                    }}
                  />
                ) : null}
                {inputTab === "sra" ? (
                <div className="input-tab-body">
                <InputHelp line="Run, experiment or sample accessions, one per line; the reads download in the background.">
                  <p>SRR, ERR, DRR run accessions, or SRX/SRS/PRJNA which are expanded through NCBI first.
                  Downloads land in this project&apos;s <code>download/</code> (or the subfolder you name) and
                  appear under Ready to run. Accessions already run in Step 1 are skipped, and the crosswalk
                  records which run accessions each submitted one resolved to.</p>
                  <p>Needs a working link to NCBI and ENA; set <code>NCBI_API_KEY</code> on the backend for a
                  higher request rate.</p>
                </InputHelp>
                <textarea
                  placeholder="SRR/SRX/SRS accessions (one per line)"
                  value={sraText}
                  onChange={(e) => setSraText(e.target.value)}
                  rows={6}
                />
                <input
                  placeholder="Optional subfolder (e.g. 2026-02-01_batch1)"
                  value={sraFolder}
                  onChange={(e) => setSraFolder(e.target.value)}
                />
                <BusyButton onClick={sraDownload} disabled={!selectedProject || !settingsReady || sraDownloading} busyLabel="Starting…"
                  title={sraDownloading ? "A download is running in this project. Wait for it, or press Stop beside it first." : undefined}>
                  Download
                </BusyButton>
                {sraStatus ? (
                  <div className={`note${sraStatus.toLowerCase().includes("fail") ? " error" : ""}`}>
                    {sraStatus.includes("Downloading") ? (
                      <span className="pulse-dot" />
                    ) : null}
                    {sraStatus}
                    {sraStatus.includes("Downloading") ? <> <Elapsed since={sraStartedAt || undefined} /></> : null}
                    {sraStatus.includes("Downloading") && sraJobId ? (
                      <button type="button" className="ghost" onClick={sraStop}
                        style={{ fontSize: "11px", padding: "2px 8px", marginLeft: "8px" }}
                        title="End this download. Files already complete are kept; one that was arriving is resumed by the next Download.">
                        Stop
                      </button>
                    ) : null}
                  </div>
                ) : null}
                {sraDownloading && sraProgress && sraProgress.total > 0 ? (() => {
                  // Per accession, so a long wait says what it is waiting for:
                  // 8 of 9 finished and the ninth still arriving reads very
                  // differently from 8 of 9 and the ninth receiving nothing.
                  const p = sraProgress;
                  const f = p.finished || { downloaded: [], failed: [], already_in_step1: [] };
                  const done = f.downloaded.length + f.failed.length + f.already_in_step1.length;
                  const now = p.now || Date.now() / 1000;
                  const phase = { downloading: "arriving", converting: "converting to FASTQ",
                    finishing: "compressing", starting: "starting" };
                  return (
                    <div className="note" style={{ marginTop: "6px", fontSize: "12px" }} data-testid="sra-progress">
                      <div>
                        <b>{done} of {p.total}</b> finished
                        {f.failed.length ? <span style={{ color: "var(--danger, #b00)" }}> ({f.failed.length} failed)</span> : null}
                        {p.running && p.running.length ? ` · ${p.running.length} downloading now` : ""}
                        {p.waiting ? ` · ${p.waiting} waiting their turn` : ""}
                      </div>
                      {(p.running || []).map((r) => {
                        const quiet = Math.max(0, now - (r.last_change || r.started || now));
                        return (
                          <div key={r.accession} className="muted" style={{ marginTop: "2px" }}>
                            {r.accession}: {phase[r.phase] || r.phase}
                            {r.bytes ? `, ${_formatBytes(r.bytes)} so far` : ""}
                            {quiet >= 120 ? (
                              <b style={{ color: "var(--warning, #b26a00)" }}>
                                {" "}· nothing new for {Math.round(quiet / 60)} min
                              </b>
                            ) : null}
                          </div>
                        );
                      })}
                      {(p.running || []).some((r) => now - (r.last_change || now) >= 600) ? (
                        <div style={{ marginTop: "4px" }}>
                          A transfer that receives nothing for a minute is restarted from where it stopped,
                          so a long quiet spell means the archive is not answering. You can press <b>Stop</b>{" "}
                          and then <b>Download</b> again later: finished files are kept.
                        </div>
                      ) : null}
                    </div>
                  );
                })() : null}
                {sraProgress && sraProgress.route === "ena" && (sraDownloading || (sraProgress.finished && sraProgress.finished.failed.length)) ? (
                  <div className="note warning" style={{ marginTop: "6px", fontSize: "12px" }} data-testid="sra-route-ena">
                    <b>This computer downloads from the European archive (ENA), the slow route.</b>{" "}
                    NCBI&apos;s faster route needs the <code>fasterq-dump</code> program, which is not installed
                    for vSNP3 here. On some networks ENA crawls or keeps breaking off. Whoever looks after bdtools
                    on this computer can turn the fast route on by running, in the tools folder:
                    <pre style={{ margin: "4px 0 0" }}>bin/bdtools pull && bin/bdtools update-packages vsnp_gui</pre>
                  </div>
                ) : null}
                {/* Persistent outcome of the last download. The skipped bucket is
                    the whole point: those accessions were already aligned in Step 1
                    so they were NOT re-fetched, and they appear nowhere else in the
                    UI — this is the only on-screen confirmation that a sample
                    missing from download/ is missing on purpose, not by error. */}
                {(sraReport.already_in_step1.length > 0 || sraReport.failed.length > 0 || sraReport.downloaded.length > 0) ? (
                  <div className="note" style={{marginTop:"6px", fontSize:"12px"}}>
                    {/* While a download is running this panel is the PREVIOUS
                        attempt, and saying "Last download ... 1 failed" over a
                        run that is at that moment re-fetching the very sample
                        reads as the running one having failed (Ames, 2026-11-20:
                        "Failed - SRR34371563" on screen while SRR34371563 was
                        84% downloaded and climbing). Name which run it is, and
                        do not spring the failures open over a run that may be
                        fixing them. */}
                    <div style={{fontWeight:600, marginBottom:"3px"}}>
                      {sraDownloading ? "Previous download" : "Last download"}
                    </div>
                    {sraDownloading ? (
                      <div className="muted" style={{fontSize:"11px", marginBottom:"3px"}}>
                        The download running now is not finished; this is the attempt before it.
                      </div>
                    ) : null}
                    <div className="muted">
                      {sraReport.downloaded.length} downloaded
                      {sraReport.already_in_step1.length > 0 ? ` · ${sraReport.already_in_step1.length} already in Step 1 (skipped, not re-downloaded)` : ""}
                      {sraReport.failed.length > 0 ? ` · ${sraReport.failed.length} failed` : ""}
                    </div>
                    {sraReport.already_in_step1.length > 0 ? (
                      <details style={{marginTop:"4px"}}>
                        <summary style={{cursor:"pointer"}}>
                          Already in Step 1 — {sraReport.already_in_step1.length} skipped
                        </summary>
                        <div style={{fontFamily:"monospace", fontSize:"11px", maxHeight:"140px", overflowY:"auto", marginTop:"3px", whiteSpace:"pre-wrap"}}>
                          {sraReport.already_in_step1.join("\n")}
                        </div>
                      </details>
                    ) : null}
                    {sraReport.failed.length > 0 ? (
                      <details style={{marginTop:"4px"}} open={!sraDownloading}>
                        <summary style={{cursor:"pointer", color:"var(--danger, #b00)"}}>
                          Failed — {sraReport.failed.length}
                        </summary>
                        <div style={{fontFamily:"monospace", fontSize:"11px", maxHeight:"140px", overflowY:"auto", marginTop:"3px", whiteSpace:"pre-wrap"}}>
                          {sraReport.failed.join("\n")}
                        </div>
                      </details>
                    ) : null}
                  </div>
                ) : null}
                {inputs.files.some((f) => f.name === "sra_crosswalk.tsv") ? (
                  <div className="note" style={{marginTop:"6px", fontSize:"12px"}}>
                    <a
                      href="#"
                      onClick={(e) => { e.preventDefault(); window.open(`${API_BASE}/api/projects/${encodeURIComponent(selectedProject)}/sra-crosswalk`, "_blank", "noopener"); }}
                    >
                      View crosswalk
                    </a>
                    <span className="muted"> — sample/study accessions you submitted → run accessions actually downloaded.</span>
                  </div>
                ) : null}
                </div>
                ) : null}
              </div>
              <div className="input-column">
                {/* T-07-adjacent: file list in <project>/download/ so users can see what
                    they've uploaded (without going through OOD Files) and clean up
                    partial files left behind by a cancelled upload. */}
                {selectedProject ? (
                  <div className="block">
                    <h3 style={{display:"flex", alignItems:"center", gap:"8px", flexWrap:"wrap", rowGap:"6px"}}>
                      <span style={{flex:"1 0 auto", whiteSpace:"nowrap"}}>
                        Ready to run
                        {shownDownloadGroups.length > 0 ? (
                          <span className="count-badge" title={`${shownDownloadGroups.length} sample${shownDownloadGroups.length === 1 ? "" : "s"}, ${_formatBytes(shownDownloadBytes)}, not yet in Step 1`}>
                            {shownDownloadGroups.length}
                          </span>
                        ) : null}
                      </span>
                      {/* Every source lands here, so the step that takes it on
                          sits here too. The same Grab as the Step 1 panel's. */}
                      <button
                        type="button"
                        onClick={step1Setup}
                        disabled={!selectedProject || !settingsReady || grabBusy || step1Busy || shownDownloadGroups.length === 0}
                        className={grabBusy ? "is-running" : ""}
                        title={grabBusy ? "A Grab is in progress — watch it in Live Logs below"
                          : step1Busy ? "Step 1 batch is in progress — wait for it to finish before grabbing"
                          : shownDownloadGroups.length === 0 ? "Nothing waiting: every downloaded sample is already in Step 1"
                          : "Stage these into Step 1 as samples, ready to Run"}
                        style={{fontSize:"12px", padding:"3px 10px"}}
                      >
                        {grabBusy ? (<><span className="pulse-dot" />Grabbing… <Elapsed /></>) : "Grab into Step 1"}
                      </button>
                      {inputs.files.some((f) => f.name === "sra_crosswalk.tsv") ? (
                        <button
                          type="button"
                          className="ghost"
                          onClick={() => window.open(`${API_BASE}/api/projects/${encodeURIComponent(selectedProject)}/sra-crosswalk`, "_blank", "noopener")}
                          title="View the SRS/DRS/SRX → SRR/DRR resolution for this project. Generated by the SRA download flow."
                          style={{fontSize:"11px", padding:"2px 8px"}}
                        >
                          View crosswalk
                        </button>
                      ) : null}
                      <button
                        type="button"
                        className="ghost"
                        onClick={() => loadInputs(selectedProject)}
                        disabled={inputsLoading}
                        title="Refresh the file list"
                        style={{fontSize:"11px", padding:"2px 8px"}}
                      >
                        {inputsLoading ? <Elapsed /> : "Refresh"}
                      </button>
                    </h3>
                    {/* Why the list can be shorter than what just downloaded: a sample
                        is fetched into download/ regardless of prior state, but it's
                        hidden here once it's been run in Step 1 or moved to Quarantine.
                        Surfacing the count (with the accessions on hover) keeps that
                        from looking like a lost download. */}
                    {!inputsLoading && (hiddenRunGroups.length > 0 || hiddenQuarantinedGroups.length > 0) ? (
                      <div className="muted" style={{fontSize:"11px", marginTop:"-2px", marginBottom:"6px"}}>
                        Not shown:{" "}
                        {hiddenRunGroups.length > 0 ? (
                          <span title={hiddenRunGroups.map((g) => g.sample).join("\n")} style={{cursor:"help", textDecoration:"underline dotted"}}>
                            {hiddenRunGroups.length} already run in Step 1
                          </span>
                        ) : null}
                        {hiddenRunGroups.length > 0 && hiddenQuarantinedGroups.length > 0 ? " · " : null}
                        {hiddenQuarantinedGroups.length > 0 ? (
                          <span title={hiddenQuarantinedGroups.map((g) => g.sample).join("\n")} style={{cursor:"help", textDecoration:"underline dotted"}}>
                            {hiddenQuarantinedGroups.length} in Quarantine
                          </span>
                        ) : null}
                        {" "}(downloaded, hover to see which).
                      </div>
                    ) : null}
                    {!inputsLoading && inputs.files.length === 0 ? (
                      <div className="muted" style={{fontSize:"12px"}}>Nothing yet. Add reads or sequences on the left; they appear here.</div>
                    ) : null}
                    {!inputsLoading && inputs.files.length > 0 && shownDownloadGroups.length === 0 ? (
                      <div className="muted" style={{fontSize:"12px"}}>All downloaded samples have been run in Step 1 (or are in Quarantine).</div>
                    ) : null}
                    {shownDownloadGroups.length > 0 ? (() => {
                      const groups = shownDownloadGroups;
                      return (
                      <>
                      <div style={{display:"flex", flexDirection:"column", gap:"3px", maxHeight:"260px", overflowY:"auto"}}>
                        {groups.map((g) => {
                          const tip = g.files.map((f) => `${f.name} (${_formatBytes(f.size)})`).join("\n");
                          return (
                            <div
                              key={g.files.map((f) => f.name).join("|")}
                              style={{
                                display:"flex", alignItems:"center", gap:"8px",
                                flexWrap:"wrap", rowGap:"0",
                                padding:"4px 8px",
                                background:"var(--panel-2)",
                                border:"1px solid var(--border)",
                                borderRadius:"6px",
                                fontSize:"12px",
                              }}
                            >
                              <span
                                style={{
                                  flex:1, overflow:"hidden", textOverflow:"ellipsis", whiteSpace:"nowrap",
                                }}
                                title={`${tip}\n\nNot yet run through Step 1`}
                              >
                                {g.sample}
                                {g.isPair ? (
                                  <span className="muted" style={{marginLeft:"6px", fontSize:"10.5px"}}>
                                    paired · R1+R2
                                  </span>
                                ) : null}
                              </span>
                              <span className="muted" style={{minWidth:"70px", textAlign:"right"}}>{_formatBytes(g.totalSize)}</span>
                              <button
                                type="button"
                                className="chip-remove"
                                onClick={() => deletePair(g.files)}
                                title={g.isPair ? `Delete both ${g.files.map((f) => f.name).join(" + ")}` : `Delete ${g.files[0].name}`}
                              >
                                ×
                              </button>
                              {g.sameSizeAs ? (
                                <div
                                  className="muted"
                                  style={{flexBasis:"100%", fontSize:"10.5px", marginTop:"-2px"}}
                                  title={`Every read file here is exactly the size of ${g.sameSizeAs}'s, which in practice means the same reads saved under a second name. Sizes were compared, not the reads themselves. If it is a copy, × removes this row so the sample is not run twice.`}
                                >
                                  Probably a copy of {g.sameSizeAs} (same size)
                                </div>
                              ) : null}
                            </div>
                          );
                        })}
                      </div>
                      </>
                      );
                    })() : null}
                  </div>
                ) : null}
                <details className="quarantine-panel" open={quarantine.length > 0} style={{ marginTop: "16px", borderTop: "1px solid var(--border)", paddingTop: "10px" }}>
                  <summary style={{ cursor: "pointer", fontWeight: 600, fontSize: "14px", marginBottom: "4px" }}
                    title="Samples removed from Step 1. Nothing is deleted until you say so: Restore puts the reads back in download/, Delete erases them for good.">
                    Quarantine <span className="muted" style={{ fontSize: "12px", fontWeight: "normal" }}>({quarantine.length})</span>
                  </summary>
                  {quarantine.length ? (
                    <ul style={{ listStyle: "none", padding: 0, margin: 0, display: "flex", flexDirection: "column", gap: "6px", maxHeight: "300px", overflowY: "auto" }}>
                      {quarantine.map((q) => (
                        <li key={q.sample} style={{ display: "flex", alignItems: "center", gap: "8px", fontSize: "12px", border: "1px solid var(--border)", borderRadius: "8px", padding: "6px 8px" }}>
                          <span style={{ flex: "1 1 auto", minWidth: 0 }}>
                            <span style={{ fontWeight: 600, wordBreak: "break-all" }}>{q.sample}</span>
                            <span className="muted" style={{ display: "block", fontSize: "10.5px" }}>
                              {q.size_bytes ? `${(q.size_bytes / 1048576).toFixed(1)} MB` : "no reads"}
                              {q.removed_at ? ` • removed ${q.removed_at.replace("T", " ").replace("Z", " UTC")}` : ""}
                            </span>
                          </span>
                          <button className="ghost small" disabled={!q.restorable} title="Move the reads back to download/ so the next Setup re-creates this Step 1 sample" onClick={() => restoreQuarantine(q.sample)}>Restore</button>
                          <button className="ghost small danger-text" title="Permanently delete the held reads — cannot be undone" onClick={() => deleteQuarantine(q.sample)}>Delete</button>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <div className="muted" style={{ fontSize: "11px" }}>No removed samples. Use “Remove” on a Step 1 sample to move it here.</div>
                  )}
                </details>
              </div>
            </div>
          </section>
        </div>
        ) : null}

        <div className="row-header" id="reference-editor">
          <h2>Reference Editor</h2>
          <button className="ghost" onClick={() => setShowRowRefEditor(!showRowRefEditor)}>
            {showRowRefEditor ? "Hide" : "Show"}
          </button>
        </div>

        {showRowRefEditor ? (
          <div className="row-grid row-grid-split">
            <section className="panel">
              {/* Named for what it does. As "Reference Selection" it sat above
                  Step 1 and read as the place to choose a run's reference; a
                  first-time user chose one here and Step 1's Run stayed grey
                  (NCAH, 2026-12-07). */}
              <h2>Reference to edit</h2>
              <div className="note" style={{ marginTop: 0 }}>
                Pick a reference to view or change its spreadsheets (defining SNPs, filtered
                positions, samples left out, names). This does not choose the reference a run
                uses: that is set when you create a project, or under <b>Reference</b> in Step 1.
              </div>
              <div className="block">
                <details open={showRefPaths} onToggle={(e) => { setShowRefPaths(e.target.open); if (e.target.open) loadRefPaths(); }}>
                  <summary className="ghost action" style={{cursor:"pointer", fontSize:"0.85em"}}>
                    Reference Locations
                    {refPathsLoadError ? <span className="muted"> (cannot be read)</span> : null}
                  </summary>
                  <div className="ref-paths-list" style={{fontSize:"0.85em", marginTop:"0.3em"}}>
                    {refPathsLoadError ? (
                      <div className="note warning" style={{marginBottom:"0.5em"}}>
                        <strong>The reference locations cannot be read.</strong>{" "}
                        {refPathsLoadError}
                      </div>
                    ) : null}
                    {refListNotes.map((n) => (
                      <div key={n} className="note warning" style={{marginBottom:"0.5em"}}>{n}</div>
                    ))}
                    <RefFixBox fix={refSiteFix} personal={refAddTo === "personal"} />
                    <StoredInBlock storedIn={refStoredIn} />
                    {refMovedNote ? <div className="note" style={{marginBottom:"0.5em"}}>{refMovedNote}</div> : null}
                    {refLocations.map((loc) => {
                      // What does this location actually contribute? Spell it
                      // out so removing a redundant one is an informed act.
                      let stat = null;
                      if (loc.status === "cannot_open") {
                        stat = <span style={{color:"var(--warning, #b26a00)"}}>{loc.reason || "cannot open"} — contributes nothing</span>;
                      } else if (!loc.exists) {
                        stat = <span style={{color:"var(--warning, #b26a00)"}}>path not found — contributes nothing</span>;
                      } else if (loc.closed > 0) {
                        // Folders here this account may not open: references it
                        // cannot see. Never "no references found here".
                        const names = (loc.closed_names || []).join(", ");
                        const more = loc.closed - (loc.closed_names || []).length;
                        stat = <span style={{color:"var(--warning, #b26a00)"}}>
                          {loc.provides > 0 ? `provides ${loc.provides} reference${loc.provides === 1 ? "" : "s"}; ` : ""}
                          cannot open {loc.closed} folder{loc.closed === 1 ? "" : "s"} here ({names}{more > 0 ? ` and ${more} more` : ""}) — any references in {loc.closed === 1 ? "it are" : "them are"} not listed
                        </span>;
                      } else if (loc.provides > 0 && loc.shadowed > 0) {
                        stat = <span className="muted">provides {loc.provides} reference{loc.provides === 1 ? "" : "s"}; {loc.shadowed} more here {loc.shadowed === 1 ? "is a duplicate" : "are duplicates"} of an earlier location</span>;
                      } else if (loc.provides > 0) {
                        stat = <span className="muted">provides {loc.provides} reference{loc.provides === 1 ? "" : "s"}</span>;
                      } else if (loc.shadowed > 0) {
                        stat = <span style={{color:"var(--warning, #b26a00)"}}>all {loc.shadowed} references here duplicate an earlier location — removing this changes nothing in the dropdowns</span>;
                      } else {
                        stat = <span className="muted">no references found here</span>;
                      }
                      const source = loc.source === "fmdv"
                        ? { label: "FMDV library", title: "The FMDV reference library's lineage references. On no list: included wherever a library is built, for every user" }
                        : loc.source === "personal"
                        ? { label: REF_LIST_LABELS.personal, title: "On your personal list (see Stored in): only you see it" }
                        : loc.source === "install"
                          ? { label: REF_LIST_LABELS.install, title: "On vSNP's own list inside its install (see Stored in), shown until the site list is set up" }
                          : { label: REF_LIST_LABELS.site, title: "On the site list (see Stored in): every vSNP user here sees it" };
                      return (
                        <div key={loc.path} className="ref-path-item" style={{display:"flex", alignItems:"flex-start", gap:"0.3em", marginBottom:"0.35em"}}>
                          <div style={{flex:1, minWidth:0}}>
                            <div className="muted" style={{wordBreak:"break-all"}} title={loc.path}>{loc.path}</div>
                            <div style={{fontSize:"0.9em"}}>
                              <span className="muted" title={source.title}>[{source.label}]</span>{" "}
                              {stat}
                            </div>
                            <RefFixBox fix={loc.fix} personal={false} />
                          </div>
                          <button
                            className="ghost-btn danger"
                            style={{fontSize:"0.8em"}}
                            disabled={loc.removable === false}
                            title={loc.source === "fmdv"
                              ? "The FMDV reference library is on no list, so there is nothing to remove. It is included wherever a library is built."
                              : loc.removable === false
                              ? `This location is on the site list, which this account cannot change. ${refSiteReason}`
                              : "Remove this location from the list (no files are deleted)"}
                            onClick={() => removeRefPath(loc.path)}
                          >x</button>
                        </div>
                      );
                    })}
                    {!refLocations.length && !refPathsLoadError ? <div className="muted">No reference locations configured.</div> : null}
                    {refAddTo === "personal" && !refSiteFix ? (
                      <div className="muted" style={{marginTop:"0.3em"}}>
                        This account cannot change the site list, so a location you add goes to your personal list (only you see it).{" "}
                        <details style={{display:"inline"}}>
                          <summary style={{display:"inline", cursor:"pointer", textDecoration:"underline"}}>Why</summary>
                          {" "}{refSiteReason}
                        </details>
                      </div>
                    ) : null}
                    <div style={{display:"flex", gap:"0.3em", marginTop:"0.3em"}}>
                      <input
                        placeholder="/path/to/reference_root"
                        value={refPathInput}
                        onChange={(e) => setRefPathInput(e.target.value)}
                        style={{flex:1}}
                      />
                      <button
                        className="ghost action"
                        style={{fontSize:"0.85em"}}
                        title={refAddTo === "personal" ? "Adds to your personal list" : "Adds to the site list"}
                        onClick={async () => {
                          const trimmed = refPathInput.trim();
                          if (!trimmed) return;
                          // Keep what was typed when the add is refused.
                          if (await addRefPath(trimmed)) setRefPathInput("");
                        }}
                      >
                        Add
                      </button>
                    </div>
                    {canPickPath ? (
                      <button
                        className="ghost action"
                        style={{fontSize:"0.85em", marginTop:"0.3em"}}
                        title={refAddTo === "personal" ? "Adds to your personal list" : "Adds to the site list"}
                        onClick={() => pickPath("directory", "Add reference location", "", (dir) => addRefPath(dir))}
                      >
                        Add Location
                      </button>
                    ) : null}
                    {refActionNote ? (
                      <div className="note" style={{marginTop:"0.4em"}}>{refActionNote}</div>
                    ) : null}
                  </div>
                </details>
                <details open={showGenomeDownload} onToggle={(e) => setShowGenomeDownload(e.target.open)}>
                  <summary className="ghost action" style={{cursor:"pointer", fontSize:"0.85em", marginTop:"0.3em"}}>Download New Reference</summary>
                  <div style={{fontSize:"0.85em", marginTop:"0.3em"}}>
                    <input
                      placeholder="GenBank accession (e.g. AF2122/97)"
                      value={genomeAccession}
                      onChange={(e) => setGenomeAccession(e.target.value)}
                      style={{width:"100%", marginBottom:"0.3em"}}
                    />
                    <input
                      placeholder="Display name — optional, e.g. LSDV_NW-LW_AF325528.1"
                      value={genomeDisplayName}
                      onChange={(e) => setGenomeDisplayName(e.target.value)}
                      style={{width:"100%", marginBottom:"0.3em"}}
                      title="Becomes the directory name and the entry in the Reference dropdown. Letters, digits, _ - . only. Blank → uses the accession."
                    />
                    <div className="row" style={{gap:"0.3em", alignItems:"center"}}>
                      <input
                        placeholder="Output directory"
                        value={genomeOutputDir}
                        readOnly={canPickPath}
                        onChange={(e) => setGenomeOutputDir(e.target.value)}
                        style={{flex:1}}
                      />
                      {canPickPath ? (
                        <button className="ghost action" style={{fontSize:"0.85em"}} onClick={() => pickPath("directory", "Select output folder", "", (dir) => setGenomeOutputDir(dir))}>
                          Browse
                        </button>
                      ) : null}
                    </div>
                    {refAddTo === "personal" ? (
                      <div className="muted" style={{marginTop:"0.3em"}}>
                        An output directory that is not yet a reference location is added to your
                        personal list (see Reference Locations).
                      </div>
                    ) : null}
                    <button
                      onClick={downloadGenome}
                      disabled={!genomeAccession.trim() || !genomeOutputDir.trim() || !settingsReady}
                      style={{marginTop:"0.3em"}}
                    >
                      Download
                    </button>
                    {genomeDownloadStatus ? (
                      <div className="note" style={{marginTop:"0.3em"}}>
                        {genomeDownloadStatus.includes("Downloading") ? <span className="pulse-dot" /> : null}
                        {genomeDownloadStatus}
                        {genomeDownloadStatus.includes("Downloading") ? <> <Elapsed /></> : null}
                      </div>
                    ) : null}
                  </div>
                </details>
              </div>
              <div className="block">
                <h3>Reference Type</h3>
                <select
                  value={refEditorRef}
                  onChange={(e) => selectRefEditorRef(e.target.value)}
                  aria-label="Reference to edit"
                >
                  <option value="">Choose a reference...</option>
                  <ReferenceOptions references={references} projectLineages={fmdvProjectLineages} />
                </select>
                {selectedProject && fmdvOn ? (
                  // An FMDV project has one reference per lineage its samples
                  // landed on, each with its own defining SNPs, filter
                  // positions and remove list. Name them here, one click each,
                  // so nobody has to know a lineage's folder name to edit it.
                  <div className="note" style={{marginTop:"0.4em"}} data-testid="fmdv-editor-lineages">
                    {!references.some((r) => r.fmdv) ? (
                      <>
                        <strong>No FMDV lineage references are available.</strong> The FMDV reference
                        library has not been built here, so there is nothing to edit yet.
                      </>
                    ) : !fmdvProjectLineages.length ? (
                      <>
                        FMDV mode places each sample on its own lineage reference. Run Step 1 and the
                        lineages this project uses are listed here; each has its own defining SNPs,
                        filter positions and remove list.
                      </>
                    ) : (
                      <>
                        FMDV mode placed this project's samples on{" "}
                        {fmdvProjectLineages.length === 1 ? "one lineage reference" : `${fmdvProjectLineages.length} lineage references`}.
                        Each has its own defining SNPs, filter positions and remove list, and Step 2
                        (Genome SNPs) reads the ones for the lineage it compares on:
                        <div style={{display:"flex", flexWrap:"wrap", gap:"0.3em", marginTop:"0.35em"}}>
                          {fmdvProjectLineages.map((l) => (
                            <button
                              key={l.name}
                              className={refEditorRef === l.name ? "" : "ghost"}
                              style={{fontSize:"0.9em"}}
                              disabled={!references.some((r) => r.name === l.name)}
                              title={references.some((r) => r.name === l.name)
                                ? `Edit ${l.name}: ${l.samples} sample${l.samples === 1 ? "" : "s"} of this project`
                                : `${l.name} is not in the FMDV reference library on this machine`}
                              onClick={() => selectRefEditorRef(l.name)}
                            >
                              {l.name} ({l.samples})
                              {fmdvInfo?.step2_reference === l.name ? " · Step 2 compares on this" : ""}
                            </button>
                          ))}
                        </div>
                      </>
                    )}
                  </div>
                ) : selectedProject && refEditorProjectRef ? (
                  refEditorRef === refEditorProjectRef ? (
                    <div className="note" style={{marginTop:"0.4em"}}>
                      The selected project's reference.
                    </div>
                  ) : (
                    <div className="note" style={{marginTop:"0.4em"}}>
                      The selected project uses <strong>{refEditorProjectRef}</strong>.{" "}
                      <button className="ghost" onClick={() => selectRefEditorRef(refEditorProjectRef)}>
                        Show it
                      </button>
                    </div>
                  )
                ) : null}
                {refEditorPath ? (
                  <div className="note" style={{wordBreak:"break-all", marginTop:"0.5em"}}>
                    Directory: {refEditorPath}
                  </div>
                ) : null}
                {(() => {
                  const sel = references.find((r) => r.name === refEditorRef);
                  if (!sel || !sel.shadowed || !sel.shadowed.length) return null;
                  return (
                    <div className="note" style={{wordBreak:"break-all", marginTop:"0.3em", color:"var(--warning, #b26a00)"}}>
                      Another copy of this reference exists and is ignored (vSNP uses the
                      first location that has a name):
                      {sel.shadowed.map((s) => (
                        <div key={s.path} style={{marginTop:2}}>
                          {s.path}
                          {s.fmdv ? (
                            <div>
                              That copy is the FMDV reference library's own, and it is the one
                              FMDV mode projects run against: edits made here do not reach them.
                            </div>
                          ) : null}
                        </div>
                      ))}
                    </div>
                  );
                })()}
              </div>
            </section>
            <section className="panel">
              <h2>Edit Filter / Exclusion Spreadsheets</h2>
              {refEditorRef && !refEditorWritable ? (
                <div className="note warning" style={{fontSize:"0.85em", marginBottom:"0.6em"}}>
                  <strong>This reference is read-only to the account running the GUI.</strong>{" "}
                  Viewing, downloading and searching work; <em>Replace</em>, <em>Edit</em>, <em>Remove</em>,
                  <em> Add group</em> and <em>Add sample</em> will be refused. The directory is{" "}
                  <code>{refEditorPath}</code>.
                </div>
              ) : null}
              {refEditorRef ? (
                <div className="ref-editor-card" style={{marginBottom:"0.8em"}}>
                  <h3>Find a sample</h3>
                  <div className="muted" style={{fontSize:"0.85em", marginBottom:"0.4em"}}>
                    Search this reference’s spreadsheets for a sample name. Both spellings are
                    tried: the name as stored, and whatever <code>*_metadata.xlsx</code> renames it
                    to — so a sample listed under its metadata name is still found when you
                    search the name you know it by, and the other way round.
                  </div>
                  <input
                    value={refFindQuery}
                    onChange={(e) => setRefFindQuery(e.target.value)}
                    placeholder="Sample name or part of one (e.g. SRR1791698)"
                    spellCheck={false}
                    style={{width:"100%", boxSizing:"border-box", fontFamily:"monospace", fontSize:"0.85em"}}
                  />
                  {refFindQuery.trim().length === 1 ? (
                    <div className="muted" style={{fontSize:"0.82em", marginTop:"0.3em"}}>
                      Type at least two characters.
                    </div>
                  ) : null}
                  {refFindBusy && refFindQuery.trim().length > 1 ? (
                    <div className="note" style={{fontSize:"0.85em", marginTop:"0.4em"}}>
                      Searching… <Elapsed />
                    </div>
                  ) : null}
                  {refFindResult && refFindResult.error ? (
                    <div className="note warning" style={{fontSize:"0.85em", marginTop:"0.4em"}}>
                      {refFindResult.error}
                    </div>
                  ) : null}
                  {refFindResult && !refFindResult.error ? (
                    <div style={{marginTop:"0.4em"}}>
                      {refFindResult.also_searched && refFindResult.also_searched.length ? (
                        <div className="note" style={{fontSize:"0.82em"}}>
                          Also searched as{" "}
                          <span style={{fontFamily:"monospace"}}>
                            {refFindResult.also_searched.join(", ")}
                          </span>
                          {" "}— the name <code>{refFindResult.metadata_file}</code> gives this sample.
                        </div>
                      ) : null}
                      {refFindResult.unsearchable && refFindResult.unsearchable.length ? (
                        <div className="note warning" style={{fontSize:"0.82em"}}>
                          <strong>Not searched:</strong>{" "}
                          {refFindResult.unsearchable.map((x) => `${x.file} (${x.error})`).join("; ")}.
                          A name could be in there and not show up here.
                        </div>
                      ) : null}
                      {refFindResult.hits.length === 0 ? (
                        <div className="note" style={{fontSize:"0.85em"}}>
                          <strong>Not found</strong> in{" "}
                          {refFindResult.searched.filter((x) => !x.error).map((x) => x.file).join(", ")
                            || "any readable spreadsheet"}.
                          {!refFindResult.metadata_file ? (
                            <> This reference has no <code>*_metadata.xlsx</code>, so only the name as
                            typed could be looked for.</>
                          ) : (!refFindResult.also_searched || !refFindResult.also_searched.length) ? (
                            <> <code>{refFindResult.metadata_file}</code> has no row for this name
                            ({refFindResult.metadata_rows} rows), so there was no second spelling to
                            try.</>
                          ) : null}
                        </div>
                      ) : (
                        <>
                          <div className="note" style={{fontSize:"0.85em"}}>
                            <strong>{refFindResult.hits.length}</strong> match
                            {refFindResult.hits.length === 1 ? "" : "es"}
                            {refFindResult.truncated ? " (showing the first page)" : ""}
                          </div>
                          <div style={{maxHeight:"260px", overflowY:"auto", fontSize:"0.8em", marginTop:"4px"}}>
                            <table className="ref-find-hits">
                              <tbody>
                                {refFindResult.hits.map((h, i) => (
                                  <tr key={`${h.file}-${h.sheet}-${h.cell}-${i}`}>
                                    <td style={{whiteSpace:"nowrap"}}>
                                      <span className={h.type === "remove_from_analysis" ? "warning" : undefined}>
                                        {h.file}
                                      </span>
                                    </td>
                                    <td className="muted" style={{whiteSpace:"nowrap"}}>
                                      {h.sheet}!{h.cell}
                                    </td>
                                    <td style={{fontFamily:"monospace", wordBreak:"break-all"}}>{h.text}</td>
                                    <td className="muted" style={{whiteSpace:"nowrap", fontStyle:"italic"}}>
                                      {h.exact ? "exact" : "contains"}
                                      {h.via_metadata ? " · via metadata" : ""}
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                          {refFindResult.hits.some((h) => h.type === "remove_from_analysis") ? (
                            <div className="note warning" style={{fontSize:"0.82em", marginTop:"0.4em"}}>
                              This name appears in <strong>remove_from_analysis</strong>: samples listed
                              there are excluded from every Step 2 run against this reference.
                            </div>
                          ) : null}
                        </>
                      )}
                    </div>
                  ) : null}
                </div>
              ) : null}
              {refEditorRef ? (
                <div className="block">
                  {(() => {
                    const hasDefine = refEditorFiles.some((f) => f.type === "define_filter");
                    const hasRemove = refEditorFiles.some((f) => f.type === "remove_from_analysis");
                    const defineFile = refEditorFiles.find((f) => f.type === "define_filter");
                    const removeFile = refEditorFiles.find((f) => f.type === "remove_from_analysis");
                    return (
                      <>
                        <div className={refCardClass("define")}>
                          {refCardHead("define", "Define Filter", "the Define Filter")}
                          <div className="muted" style={{fontSize:"0.85em", marginBottom:"0.4em"}}>
                            Controls which positions are included in the SNP analysis.
                          </div>
                          {hasDefine && defineFile ? (
                            <div className="ref-editor-file-row">
                              <span className="ref-editor-filename">{defineFile.name}{refFileFlags(defineFile.name) ? " " : ""}{refFileFlags(defineFile.name)}</span>
                              <button onClick={() => viewRefFile(refEditorRef, defineFile.name)}>
                                View
                              </button>
                              <button className="ghost" onClick={() => downloadRefFile(refEditorRef, defineFile.name)}>
                                Download
                              </button>
                              <button className="ghost" onClick={() => replaceRefFile(refEditorRef, defineFile.name)}>
                                Replace
                              </button>
                            </div>
                          ) : (
                            <div className="ref-editor-file-row">
                              <span className="muted">No define_filter file found</span>
                              <button onClick={() => createRefFile(refEditorRef, "define_filter")}>
                                Create from Template
                              </button>
                            </div>
                          )}
                          {hasDefine && defineFile ? (
                            <div style={{marginTop:"0.5em"}}>
                              <div style={{fontWeight:600, fontSize:"0.85em", marginBottom:"0.3em"}}>Add defining SNP group</div>
                              <div className="muted" style={{fontSize:"0.82em", marginBottom:"0.3em"}}>
                                A group name and its absolute position(s) as <code>chrom:position</code> (e.g. <code>NC_000962:12345</code>). Separate multiple positions with spaces, commas, or new lines. A bare number is auto-prefixed with the reference's contig. This permanently adds to <code>{defineFile.name}</code>.
                              </div>
                              <input
                                placeholder="Group name (e.g. Lineage-04X)"
                                value={dfGroupName}
                                onChange={(e) => setDfGroupName(e.target.value)}
                                style={{width:"100%", boxSizing:"border-box", marginBottom:"0.3em"}}
                              />
                              <textarea
                                rows={2}
                                placeholder={"chrom:position\nor: 12345, 67890"}
                                value={dfPositions}
                                onChange={(e) => setDfPositions(e.target.value)}
                                style={{width:"100%", boxSizing:"border-box", fontFamily:"monospace", fontSize:"0.85em", resize:"vertical"}}
                              />
                              <button
                                style={{marginTop:"0.3em"}}
                                disabled={!dfGroupName.trim() || !dfPositions.trim()}
                                onClick={addDefineFilterGroup}
                              >
                                Add group
                              </button>
                              {dfStatus && <div className="note" style={{marginTop:"0.4em", fontSize:"0.85em"}}>{dfStatus}{dfStatus.endsWith("…") ? <> <Elapsed /></> : null}</div>}
                            </div>
                          ) : null}
                          {hasDefine && defineFile ? (
                            <div style={{marginTop:"0.9em"}}>
                              <div style={{fontWeight:600, fontSize:"0.85em", marginBottom:"0.3em"}}>Filter positions from a group</div>
                              <div className="muted" style={{fontSize:"0.82em", marginBottom:"0.3em"}}>
                                Positions listed under a group are left out of that group&apos;s SNP table
                                {dfGroups && dfGroups.all && dfGroups.all.name ? <>; listed under <code>{dfGroups.all.name}</code>, out of every table</> : null}.
                                Takes effect the next time Step 2 runs. Choose a group to see, edit and remove the positions
                                it filters. Enter new positions as <code>sequence:position</code> or
                                a range <code>sequence:start-end</code>, separated by spaces, commas or new lines
                                {dfGroups && (dfGroups.sequences || []).length === 1 ? <> (a bare number is read as <code>{dfGroups.sequences[0]}</code>)</> : null}.
                                You can also pick them on a SNP table: open the table and click <em>Filter positions…</em>.
                              </div>
                              {dfGroups === null ? (
                                <div className="muted" style={{fontSize:"0.82em"}}>Reading groups…</div>
                              ) : !dfGroups.available ? (
                                <div className="note warning" style={{fontSize:"0.82em"}}>Groups unavailable: {dfGroups.reason}</div>
                              ) : (
                                <>
                                  {dfGroups.file && dfGroups.file !== defineFile.name ? (
                                    <div className="note warning" style={{fontSize:"0.82em", marginBottom:"0.3em"}}>
                                      vsnp3 reads <code>{dfGroups.file}</code> as this reference&apos;s defining-SNP file; that is the file this adds to.
                                    </div>
                                  ) : null}
                                  <select
                                    value={dfFilterGroup}
                                    onChange={(e) => setDfFilterGroup(e.target.value)}
                                    style={{width:"100%", boxSizing:"border-box", marginBottom:"0.3em"}}
                                    aria-label="Group to filter positions from"
                                  >
                                    <option value="">Choose a group ({dfGroups.groups.length})…</option>
                                    {dfGroups.all && dfGroups.all.name ? (
                                      <option value={DF_ALL}>{dfGroups.all.name} — every group ({dfGroups.all.count} listed)</option>
                                    ) : null}
                                    {dfGroups.groups.map((g) => (
                                      <option key={g.name} value={g.name}>{g.name} ({g.count} listed)</option>
                                    ))}
                                  </select>
                                  {dfFilterGroup && dfEntries && dfEntries.group === dfFilterGroup ? (
                                    <div style={{marginBottom:"0.5em"}}>
                                      {dfEntries.error ? (
                                        <div className="note warning" style={{fontSize:"0.82em"}}>Positions unavailable: {dfEntries.error}</div>
                                      ) : !dfEntries.data ? (
                                        <div className="muted" style={{fontSize:"0.82em"}}>Reading the positions… <Elapsed since={dfEntries.since} /></div>
                                      ) : (
                                        <>
                                          <div className="muted" style={{fontSize:"0.82em"}}>
                                            {dfEntries.data.all_groups
                                              ? <>Column A of <code>{dfEntries.data.file}</code>: these positions are left out of every group&apos;s table.</>
                                              : <>Column {dfEntries.data.column} of <code>{dfEntries.data.file}</code>
                                                  {(dfEntries.data.defining || []).length
                                                    ? <> — the group defined by <code>{dfEntries.data.defining.join(", ")}</code></> : null}.
                                                  {dfEntries.data.columns > 1
                                                    ? ` This group has ${dfEntries.data.columns} columns; vsnp3 uses the filter list of the first, which is this one.`
                                                    : ""}</>}
                                            {" "}Edit or remove an entry here, or add more below.
                                          </div>
                                          {!dfEntries.data.all_groups && refEditorWritable && dfEntries.data.writable ? (
                                            <div style={{display:"flex", alignItems:"center", gap:"0.5em",
                                                         flexWrap:"wrap", margin:"0.35em 0 0.1em"}}>
                                              <button className="ghost danger-text" onClick={removeDefineFilterGroup}>
                                                Remove this group…
                                              </button>
                                              <span className="muted" style={{fontSize:"0.8em"}}>
                                                Deletes {dfFilterGroup} from the file: its defining SNP
                                                {(dfEntries.data.defining || []).length
                                                  ? <> <code>{dfEntries.data.defining.join(", ")}</code></> : null}
                                                {" "}and the {plural((dfEntries.data.entries || []).length, "position", "positions")} it filters.
                                                Samples carrying that SNP get no table or tree of their own; they stay
                                                in the All table and in any other group they belong to.
                                              </span>
                                            </div>
                                          ) : null}
                                          <RefEntryList
                                            label={`Positions filtered from ${dfGroupLabel()}`}
                                            noun="position" nounPlural="positions"
                                            items={dfItems}
                                            columns={DF_ENTRY_COLUMNS}
                                            writable={refEditorWritable && dfEntries.data.writable}
                                            notWritableReason={dfEntries.data.not_writable_reason}
                                            expanded={refCardExpanded === "define" && refCardShown}
                                            onSave={saveDfEntry}
                                            onRemove={removeDfEntries}
                                            status={dfListStatus}
                                            emptyText="No positions are filtered for this group yet."
                                            filterPlaceholder="Filter the positions…"
                                          />
                                        </>
                                      )}
                                    </div>
                                  ) : null}
                                  {dfGroupStatus ? (
                                    <div className="note" style={{margin:"0.3em 0", fontSize:"0.85em"}}>
                                      {dfGroupStatus}{dfGroupStatus.endsWith("…") ? <> <Elapsed /></> : null}
                                    </div>
                                  ) : null}
                                  {dfFilterGroup ? (
                                    <div style={{fontWeight:600, fontSize:"0.82em", margin:"0.2em 0 0.2em"}}>
                                      Add positions to {dfGroupLabel()}
                                    </div>
                                  ) : null}
                                  <textarea
                                    rows={3}
                                    placeholder={(dfGroups.sequences || []).length === 1
                                      ? `${dfGroups.sequences[0]}:1234567\n1234568\n${dfGroups.sequences[0]}:1000-1200`
                                      : "sequence:position\nsequence:start-end"}
                                    value={dfFilterPositions}
                                    onChange={(e) => setDfFilterPositions(e.target.value)}
                                    style={{width:"100%", boxSizing:"border-box", fontFamily:"monospace", fontSize:"0.85em", resize:"vertical"}}
                                    aria-label="Positions to filter"
                                  />
                                  <input
                                    placeholder="Rationale (required; kept in the audit log)"
                                    value={dfFilterRationale}
                                    onChange={(e) => setDfFilterRationale(e.target.value)}
                                    style={{width:"100%", boxSizing:"border-box", marginTop:"0.3em"}}
                                    aria-label="Rationale for filtering these positions"
                                  />
                                  <button
                                    style={{marginTop:"0.3em"}}
                                    disabled={!dfFilterGroup || !dfFilterPositions.trim() || !dfFilterRationale.trim()}
                                    onClick={addFilterPositions}
                                  >
                                    Add to filter
                                  </button>
                                </>
                              )}
                              {dfFilterStatus && <div className="note" style={{marginTop:"0.4em", fontSize:"0.85em"}}>{dfFilterStatus}{dfFilterStatus.endsWith("…") ? <> <Elapsed /></> : null}</div>}
                            </div>
                          ) : null}
                          {hasDefine && defineFile && dfGroups && dfGroups.available ? (
                            <div style={{marginTop:"0.9em"}}>
                              <div style={{fontWeight:600, fontSize:"0.85em", marginBottom:"0.3em"}}>Find a position in every group</div>
                              <div className="muted" style={{fontSize:"0.82em", marginBottom:"0.3em"}}>
                                Answers: which groups leave this position out? Every group&apos;s list and
                                {dfGroups.all && dfGroups.all.name ? <> the <code>{dfGroups.all.name}</code> column</> : <> the first column</>}
                                {" "}are searched at once — you do not have to know which group to look in.
                                Then take it out of all of them in one go. Write it as
                                {" "}<code>sequence:position</code>
                                {(dfGroups.sequences || []).length === 1 ? <> (a bare number is read as <code>{dfGroups.sequences[0]}</code>)</> : null}.
                              </div>
                              <div style={{display:"flex", gap:"0.4em", alignItems:"center"}}>
                                <input
                                  placeholder={(dfGroups.sequences || []).length === 1
                                    ? `${dfGroups.sequences[0]}:1234567  or  1234567` : "sequence:position"}
                                  value={dfFindText}
                                  spellCheck={false}
                                  onChange={(e) => setDfFindText(e.target.value)}
                                  onKeyDown={(e) => { if (e.key === "Enter") findDfPosition(); }}
                                  style={{flex:"1 1 auto", minWidth:0, boxSizing:"border-box",
                                          fontFamily:"monospace", fontSize:"0.85em"}}
                                  aria-label="Position to look for in every group"
                                />
                                <button disabled={!dfFindText.trim() || dfFindBusy} onClick={findDfPosition}>
                                  Find
                                </button>
                              </div>
                              {dfFindBusy ? (
                                <div className="note" style={{fontSize:"0.85em", marginTop:"0.4em"}}>
                                  Looking in every group… <Elapsed />
                                </div>
                              ) : null}
                              {dfFind && dfFind.error ? (
                                <div className="note warning" style={{fontSize:"0.85em", marginTop:"0.4em"}}>{dfFind.error}</div>
                              ) : null}
                              {dfFind && !dfFind.error && !dfFindBusy ? (
                                <div style={{marginTop:"0.4em"}}>
                                  {dfFind.defines ? (
                                    <div className="note warning" style={{fontSize:"0.82em", marginBottom:"0.3em"}}>
                                      <code>{dfFind.position}</code> is the defining SNP of
                                      {" "}<strong>{dfFind.defines}</strong> — it is what puts samples in that
                                      group, not a position any list filters. To take it out, choose
                                      {" "}{dfFind.defines} above and use <em>Remove this group</em>.
                                    </div>
                                  ) : null}
                                  {(dfFind.hits || []).length === 0 ? (
                                    <div className="note" style={{fontSize:"0.85em"}}>
                                      <strong>{dfFind.position}</strong> is not filtered anywhere: none of the
                                      {" "}{dfFind.groups_total} groups leaves it out, nor does
                                      {dfFind.all_name ? <> <code>{dfFind.all_name}</code></> : <> the first column</>}.
                                    </div>
                                  ) : (
                                    <>
                                      <div className="note" style={{fontSize:"0.85em"}}>
                                        <strong>{dfFind.position}</strong> is left out by
                                        {" "}{plural(dfFind.hits.length, "entry", "entries")} in
                                        {" "}{dfFind.groups_total} groups. Untick anything that should stay.
                                      </div>
                                      {dfFind.hits.length > 3 ? (
                                        <div style={{display:"flex", gap:"0.4em", alignItems:"center", marginTop:"0.3em"}}>
                                          <button className="ghost" style={{fontSize:"0.8em", padding:"0.1em 0.5em"}}
                                            onClick={() => setDfFindPicked(Object.fromEntries(dfFind.hits.map((_h, i) => [i, true])))}>
                                            Tick all
                                          </button>
                                          <button className="ghost" style={{fontSize:"0.8em", padding:"0.1em 0.5em"}}
                                            onClick={() => setDfFindPicked({})}>
                                            Tick none
                                          </button>
                                          <button className="ghost" style={{fontSize:"0.8em", padding:"0.1em 0.5em"}}
                                            onClick={() => setDfFindPicked(Object.fromEntries(
                                              dfFind.hits.map((h, i) => [i, h.kind === "exact"])))}>
                                            Only the position itself
                                          </button>
                                        </div>
                                      ) : null}
                                      <div style={{maxHeight:"240px", overflowY:"auto", fontSize:"0.8em", marginTop:"4px"}}>
                                        <table className="ref-find-hits">
                                          <tbody>
                                            {dfFind.hits.map((h, i) => (
                                              <tr key={`${h.column}-${h.row}`}>
                                                <td style={{width:"1.6em"}}>
                                                  <input
                                                    type="checkbox"
                                                    checked={!!dfFindPicked[i]}
                                                    onChange={(e) => setDfFindPicked((cur) => ({...cur, [i]: e.target.checked}))}
                                                    aria-label={`Remove ${h.text} from ${h.group}`}
                                                  />
                                                </td>
                                                <td style={{whiteSpace:"nowrap"}}>
                                                  {h.all_groups ? <strong>{h.group}</strong> : h.group}
                                                </td>
                                                <td className="muted" style={{whiteSpace:"nowrap"}}>column {h.column}</td>
                                                <td style={{fontFamily:"monospace"}}>{h.text}</td>
                                                <td className="muted" style={{whiteSpace:"nowrap", fontStyle:"italic"}}>
                                                  {h.kind === "range"
                                                    ? "a range — covers other positions too"
                                                    : (h.all_groups ? "every group" : "")}
                                                </td>
                                              </tr>
                                            ))}
                                          </tbody>
                                        </table>
                                      </div>
                                      {dfFind.writable === false ? (
                                        <div className="note warning" style={{fontSize:"0.82em", marginTop:"0.3em"}}>
                                          Read-only: {dfFind.not_writable_reason}
                                        </div>
                                      ) : (
                                        <>
                                          <input
                                            placeholder="Rationale (required; kept in the audit log)"
                                            value={dfFindRationale}
                                            onChange={(e) => setDfFindRationale(e.target.value)}
                                            style={{width:"100%", boxSizing:"border-box", marginTop:"0.3em"}}
                                            aria-label="Rationale for removing this position"
                                          />
                                          <button
                                            style={{marginTop:"0.3em"}}
                                            disabled={!Object.values(dfFindPicked).some(Boolean) || !dfFindRationale.trim()}
                                            onClick={removeDfPositionEverywhere}
                                          >
                                            Remove from {Object.values(dfFindPicked).filter(Boolean).length} of {dfFind.hits.length}
                                          </button>
                                        </>
                                      )}
                                    </>
                                  )}
                                </div>
                              ) : null}
                              {dfFindStatus && <div className="note" style={{marginTop:"0.4em", fontSize:"0.85em"}}>{dfFindStatus}{dfFindStatus.endsWith("…") ? <> <Elapsed /></> : null}</div>}
                            </div>
                          ) : null}
                        </div>

                        <div className={refCardClass("remove")}>
                          {refCardHead("remove", "Remove from Analysis", "the remove list")}
                          <div className="muted" style={{fontSize:"0.85em", marginBottom:"0.4em"}}>
                            Lists samples or regions to exclude from the analysis.
                          </div>
                          {hasRemove && removeFile ? (
                            <div className="ref-editor-file-row">
                              <span className="ref-editor-filename">{removeFile.name}{refFileFlags(removeFile.name) ? " " : ""}{refFileFlags(removeFile.name)}</span>
                              <button onClick={() => viewRefFile(refEditorRef, removeFile.name)}>
                                View
                              </button>
                              <button className="ghost" onClick={() => downloadRefFile(refEditorRef, removeFile.name)}>
                                Download
                              </button>
                              <button className="ghost" onClick={() => replaceRefFile(refEditorRef, removeFile.name)}>
                                Replace
                              </button>
                            </div>
                          ) : (
                            <div className="ref-editor-file-row">
                              <span className="muted">No remove_from_analysis file found</span>
                              <button onClick={() => createRefFile(refEditorRef, "remove_from_analysis")}>
                                Create from Template
                              </button>
                            </div>
                          )}
                          {hasRemove && removeFile ? (
                            <div style={{marginTop:"0.5em"}}>
                              <div style={{fontWeight:600, fontSize:"0.85em", marginBottom:"0.3em"}}>On the list</div>
                              <div className="muted" style={{fontSize:"0.82em", marginBottom:"0.3em"}}>
                                Each sample here is left out of every Step 2 run on this reference, in every project.
                                vsnp3 matches the <em>VCF file name</em> (no extension); the second column is what
                                trees and tables call that sample. Edit or remove an entry here, or in Excel.
                              </div>
                              {rmEntries && rmEntries.ineffective && rmEntries.ineffective.length ? (
                                <div className="note warning" style={{fontSize:"0.82em", marginBottom:"0.4em"}}>
                                  <strong>{rmEntries.ineffective.length} entr{rmEntries.ineffective.length === 1 ? "y" : "ies"} in this
                                  file {rmEntries.ineffective.length === 1 ? "is" : "are"} written as a metadata name and remove
                                  nothing:</strong>{" "}
                                  <span style={{fontFamily:"monospace"}}>
                                    {rmEntries.ineffective.slice(0, 5).map((e) => `${e.name} → ${e.stored}`).join(", ")}
                                    {rmEntries.ineffective.length > 5 ? ` … (+${rmEntries.ineffective.length - 5})` : ""}
                                  </span>
                                  <div style={{marginTop:"0.3em"}}>
                                    <button onClick={normalizeRemoveNames} disabled={!refEditorWritable}>
                                      Rewrite as file names
                                    </button>
                                  </div>
                                </div>
                              ) : null}
                              {rmEntries ? (
                                <RefEntryList
                                  label="Samples removed from analysis"
                                  noun="entry" nounPlural="entries"
                                  items={rmItems}
                                  columns={RM_ENTRY_COLUMNS}
                                  writable={refEditorWritable}
                                  expanded={refCardExpanded === "remove" && refCardShown}
                                  onSave={saveRemoveEntry}
                                  onRemove={removeRemoveEntries}
                                  status={rmListStatus}
                                  flagAt="label"
                                  emptyText="No samples are on this list."
                                  filterPlaceholder="Filter the list…"
                                />
                              ) : (
                                <div className="muted" style={{fontSize:"0.82em", marginBottom:"0.4em"}}>Reading the list…</div>
                              )}
                              <div style={{fontWeight:600, fontSize:"0.85em", margin:"0.6em 0 0.3em"}}>Add sample to remove</div>
                              <div className="muted" style={{fontSize:"0.82em", marginBottom:"0.3em"}}>
                                Sample name(s) to permanently exclude from analysis for this reference. One per line or
                                comma-separated. Adds to <code>{removeFile.name}</code>. A name pasted from a SNP table — the
                                metadata spelling — is translated to the file name before it is written, and the status
                                line says so.
                              </div>
                              {selectedProject && vcfsFolderSamples.length > 0 && rmEntries ? (() => {
                                // vsnp3 drops a file named <entry>, <entry>.vcf or <entry>_zc.vcf.
                                const listed = new Set((rmEntries.entries || []).map((e) => e.name));
                                const onList = (s) => {
                                  const f = String(s.filename || "");
                                  return listed.has(f) || listed.has(f.replace(/\.vcf$/, "")) || listed.has(f.replace(/_zc\.vcf$/, ""));
                                };
                                const off = vcfsFolderSamples.filter((s) => !onList(s));
                                const on = vcfsFolderSamples.length - off.length;
                                return (
                                  <div style={{margin:"0.2em 0 0.5em", padding:"0.4em 0.5em", background:"var(--panel-2)", borderRadius:"6px", fontSize:"0.82em"}}>
                                    <div style={{fontWeight:600, marginBottom:"0.2em"}}>
                                      {vcfsFolderName}: {on} / {vcfsFolderSamples.length} of this project&apos;s samples are on this list
                                    </div>
                                    {off.length > 0 ? (
                                      <details>
                                        <summary style={{cursor:"pointer", color:"var(--muted)"}}>
                                          {off.length} not on it — click to pre-fill
                                        </summary>
                                        <ul style={{listStyle:"none", padding:0, margin:"0.3em 0", maxHeight:"12em", overflowY:"auto"}}>
                                          {off.map((s) => (
                                            <li key={s.filename} style={{display:"flex", gap:"0.4em", alignItems:"center", marginBottom:"0.15em"}}>
                                              <code style={{flex:"0 0 auto"}}>{s.sample}</code>
                                              <button
                                                className="ghost action"
                                                style={{fontSize:"0.8em", padding:"0 0.3em"}}
                                                onClick={() => setRmSampleText((t) => {
                                                  const have = t.split(/[\n,;]+/).map((x) => x.trim()).filter(Boolean);
                                                  return have.includes(s.sample) ? t : [...have, s.sample].join("\n");
                                                })}
                                              >
                                                Fill
                                              </button>
                                            </li>
                                          ))}
                                        </ul>
                                      </details>
                                    ) : <div>Every sample in it is on the list.</div>}
                                  </div>
                                );
                              })() : null}
                              <textarea
                                rows={2}
                                placeholder={"sample_name\nanother_sample"}
                                value={rmSampleText}
                                onChange={(e) => setRmSampleText(e.target.value)}
                                style={{width:"100%", boxSizing:"border-box", fontFamily:"monospace", fontSize:"0.85em", resize:"vertical"}}
                              />
                              <button
                                style={{marginTop:"0.3em"}}
                                disabled={!rmSampleText.trim()}
                                onClick={addRemoveSample}
                              >
                                Add sample
                              </button>
                              {rmStatus && <div className="note" style={{marginTop:"0.4em", fontSize:"0.85em"}}>{rmStatus}{rmStatus.endsWith("…") ? <> <Elapsed /></> : null}</div>}
                            </div>
                          ) : null}
                        </div>

                        <div className={refCardClass("meta")}>
                          {refCardHead("meta", "Sample Metadata", "the sample metadata")}
                          <div className="muted" style={{fontSize:"0.85em", marginBottom:"0.4em"}}>
                            Maps VCF file-stem names to human-readable labels in vSNP3 trees and tables. Column 1 = original name (VCF stem, e.g. <code>99-0100</code>), Column 2 = display label.
                            Edit or remove a row here, or in Excel.
                          </div>
                          {metaLoading ? (
                            <div className="note"><span className="pulse-dot" /> Loading… <Elapsed /></div>
                          ) : metaExists && metaFilename ? (
                            <>
                              <div className="ref-editor-file-row" style={{marginBottom:"0.4em"}}>
                                <span className="ref-editor-filename">{metaFilename}{refFileFlags(metaFilename) ? " " : ""}{refFileFlags(metaFilename)}</span>
                                <button onClick={() => viewRefFile(refEditorRef, metaFilename)}>View</button>
                                <button className="ghost" onClick={() => downloadRefFile(refEditorRef, metaFilename)}>Download</button>
                                <button className="ghost" onClick={() => replaceRefFile(refEditorRef, metaFilename, () => loadMetadata(refEditorRef))}>Replace</button>
                              </div>
                              <RefEntryList
                                label="Sample metadata rows"
                                noun="row" nounPlural="rows"
                                items={metaItems}
                                columns={META_ENTRY_COLUMNS}
                                writable={refEditorWritable}
                                expanded={refCardExpanded === "meta" && refCardShown}
                                onSave={saveMetaRow}
                                onRemove={removeMetaRows}
                                status={metaListStatus}
                                emptyText="The file exists but holds no rows yet."
                                filterPlaceholder="Filter by name or label…"
                              />
                            </>
                          ) : (
                            <div className="muted" style={{fontSize:"0.85em", marginBottom:"0.5em"}}>No metadata file found — one will be created as <code>{refEditorRef}_metadata.xlsx</code> when you add the first entry.</div>
                          )}

                          {selectedProject && vcfsFolderSamples.length > 0 ? (() => {
                            const metaOrigSet = new Set(metaRows.map(r => r.original));
                            const missing = vcfsFolderSamples.filter(s => !metaOrigSet.has(s.sample));
                            const covered = vcfsFolderSamples.length - missing.length;
                            return (
                              <div style={{marginTop:"0.4em", padding:"0.4em 0.5em", background:"var(--panel-2,rgba(0,0,0,0.03))", borderRadius:"6px", fontSize:"0.82em"}}>
                                <div style={{fontWeight:600, marginBottom:"0.2em"}}>
                                  {vcfsFolderName} coverage: {covered} / {vcfsFolderSamples.length} samples have metadata
                                </div>
                                {missing.length > 0 ? (
                                  <details>
                                    <summary style={{cursor:"pointer", color:"var(--muted,#666)"}}>
                                      {missing.length} missing — click to pre-fill
                                    </summary>
                                    <ul style={{listStyle:"none", padding:0, margin:"0.3em 0"}}>
                                      {missing.map(s => (
                                        <li key={s.sample} style={{display:"flex", gap:"0.4em", alignItems:"center", marginBottom:"0.15em"}}>
                                          <code style={{flex:"0 0 auto"}}>{s.sample}</code>
                                          <button
                                            className="ghost action"
                                            style={{fontSize:"0.8em", padding:"0 0.3em"}}
                                            onClick={() => { setMetaSingleOrig(s.sample); setMetaSingleDisplay(s.sample); }}
                                          >
                                            Fill
                                          </button>
                                        </li>
                                      ))}
                                    </ul>
                                  </details>
                                ) : <div style={{color:"var(--accent,green)"}}>All samples covered</div>}
                              </div>
                            );
                          })() : null}

                          <div style={{marginTop:"0.5em"}}>
                            <div style={{fontWeight:600, fontSize:"0.85em", marginBottom:"0.3em"}}>Add single entry</div>
                            <div style={{display:"flex", gap:"0.3em", alignItems:"center", flexWrap:"wrap"}}>
                              <input
                                placeholder="Original name (VCF stem)"
                                value={metaSingleOrig}
                                onChange={(e) => setMetaSingleOrig(e.target.value)}
                                style={{flex:"1 1 10em", minWidth:"8em"}}
                              />
                              <span style={{color:"var(--muted,#888)"}}>→</span>
                              <input
                                placeholder="Display label"
                                value={metaSingleDisplay}
                                onChange={(e) => setMetaSingleDisplay(e.target.value)}
                                style={{flex:"1 1 10em", minWidth:"8em"}}
                                onKeyDown={(e) => {
                                  if (e.key === "Enter" && metaSingleOrig.trim() && metaSingleDisplay.trim()) {
                                    addMetadataRows([{original: metaSingleOrig.trim(), display_name: metaSingleDisplay.trim()}]);
                                    setMetaSingleOrig("");
                                    setMetaSingleDisplay("");
                                  }
                                }}
                              />
                              <button
                                disabled={!metaSingleOrig.trim() || !metaSingleDisplay.trim()}
                                onClick={() => {
                                  addMetadataRows([{original: metaSingleOrig.trim(), display_name: metaSingleDisplay.trim()}]);
                                  setMetaSingleOrig("");
                                  setMetaSingleDisplay("");
                                }}
                              >Add</button>
                            </div>
                          </div>

                          <div style={{marginTop:"0.5em"}}>
                            <button
                              className="ghost action"
                              style={{fontSize:"0.85em"}}
                              onClick={() => setMetaBulkOpen(!metaBulkOpen)}
                            >
                              {metaBulkOpen ? "Hide bulk paste" : "Bulk paste (tab-delimited)"}
                            </button>
                            {metaBulkOpen && (
                              <div style={{marginTop:"0.3em"}}>
                                <div className="muted" style={{fontSize:"0.82em", marginBottom:"0.2em"}}>
                                  Paste two tab-separated columns, one row per line: <code>original_name{"\\t"}display_label</code>. Existing originals will be overwritten.
                                </div>
                                <textarea
                                  rows={6}
                                  style={{width:"100%", fontFamily:"monospace", fontSize:"0.85em", resize:"vertical"}}
                                  placeholder={"99-0100\tBovine TB isolate A\n2023-0055\tBrucella field strain"}
                                  value={metaBulkText}
                                  onChange={(e) => setMetaBulkText(e.target.value)}
                                />
                                <button
                                  style={{marginTop:"0.3em"}}
                                  disabled={!metaBulkText.trim()}
                                  onClick={() => {
                                    const rows = metaBulkText
                                      .split("\n")
                                      .map((line) => line.split("\t").map((s) => s.trim()))
                                      .filter((parts) => parts.length >= 2 && parts[0] && parts[1])
                                      .map(([original, display_name]) => ({ original, display_name }));
                                    if (!rows.length) {
                                      setMetaStatus("No valid rows found — ensure two tab-separated columns.");
                                      return;
                                    }
                                    addMetadataRows(rows);
                                    setMetaBulkText("");
                                    setMetaBulkOpen(false);
                                  }}
                                >
                                  Add {metaBulkText.split("\n").filter((l) => l.includes("\t") && l.trim()).length} rows
                                </button>
                              </div>
                            )}
                          </div>

                          {metaStatus && (
                            <div className="note" style={{marginTop:"0.4em", fontSize:"0.85em"}}>{metaStatus}{metaStatus.endsWith("…") ? <> <Elapsed /></> : null}</div>
                          )}
                        </div>

                        <div className="note" style={{marginTop:"0.8em"}}>
                          <strong>View</strong> opens a formatted, read-only preview in a new tab (cell colors and conditional formatting preserved).
                          <br />
                          <strong>Download</strong> saves the .xlsx so you can edit it locally in Excel, Numbers, or LibreOffice.
                          <br />
                          <strong>Edit</strong> and <strong>Remove</strong> in a list change the file itself, in place: only the
                          cells of that entry, so anything else a lab keeps in the sheet stays. Removing closes the gap, except
                          where a row holds other columns, which are kept. Each change is archived under <code>.history/</code> and
                          recorded in the audit log, as Replace is. <strong>Expand</strong> shows a card over most of the window.
                          <br />
                          <strong>Replace</strong> uploads your edited copy back to the reference dir. You'll be asked for a rationale (recorded in <code>&lt;audit root&gt;/reference-changes.jsonl</code>); the previous version is archived under <code>.history/</code> and is recoverable. Filename must match exactly — only <code>*_define_filter.xlsx</code> and <code>*_remove_from_analysis.xlsx</code> can be replaced via this path.
                        </div>
                        <button
                          className="ghost action"
                          style={{marginTop:"0.4em"}}
                          onClick={() => { loadRefEditorFiles(refEditorRef); loadMetadata(refEditorRef); }}
                        >
                          Refresh file list
                        </button>
                      </>
                    );
                  })()}
                </div>
              ) : (
                <div className="block">
                  <div className="note">Select a reference type on the left to edit its filter, exclusion, and metadata spreadsheets.</div>
                </div>
              )}
            </section>
          </div>
        ) : null}

        <div className="row-header">
          <h2>Step 1</h2>
          <button className="ghost" onClick={() => setShowRowStep1(!showRowStep1)}>
            {showRowStep1 ? "Hide" : "Show"}
          </button>
        </div>

        {showRowStep1 ? (
          <div className="row-grid row-grid-split">
          <section className={paneClass("panel run-panel", "step1")}>
            <div className="pane-head">
              <h2>Step 1</h2>
              {paneExpand("step1", "the Step 1 pane")}
            </div>
            <div className="block">
              <h3>Reference</h3>
              {/* The ordinary reference comes first and FMDV mode, the special
                  case, below it. With the FMDV box on top, the chooser under it
                  read as part of FMDV mode, and a first-time user picked the
                  reference in the Reference Editor instead and found Run grey
                  (NCAH, 2026-12-07). */}
              {fmdvOn ? null : projectReference ? (
                <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
                  <span
                    style={{
                      padding: "3px 10px",
                      borderRadius: "10px",
                      background: "var(--badge-success-bg)",
                      color: "var(--badge-success-fg)",
                      fontWeight: 600,
                      fontSize: "0.9em",
                    }}
                  >
                    {projectReference}
                  </span>
                  <span className="muted" style={{ fontSize: "0.8em" }}>
                    (set when the project was made; to use another reference, make a new project)
                  </span>
                  {renamedRefs.length ? (
                    <span className="muted" style={{ fontSize: "0.8em", flexBasis: "100%" }}>
                      {renamedRefs.map((r) =>
                        `${r.count.toLocaleString()} VCF${r.count === 1 ? "" : "s"} in ${vcfsFolderName || "vcf_database"} `
                        + `name ${r.reference}, a renamed copy of this reference (identical contigs)`
                      ).join("; ")} — treated as {projectReference}.
                    </span>
                  ) : null}
                </div>
              ) : (
                <>
                  <div className="muted" style={{ fontSize: "0.85em", marginBottom: "0.3em" }}>
                    The reference genome every sample in this run is aligned to.
                  </div>
                  <select
                    value={reference}
                    onChange={(e) => setReference(e.target.value)}
                    aria-label="Reference for Step 1"
                  >
                    <option value="">Select reference</option>
                    <option value="__auto__">Auto-detect (best match)</option>
                    <ReferenceOptions references={references} />
                  </select>
                  {refLock.references && refLock.references.length > 1 ? (
                    <div className="note error">
                      Mixed references detected — split into separate runs:
                      {refLock.references.map((r) => {
                        const samples = (refLock.samples_by_reference || {})[r] || [];
                        const shown = samples.slice(0, 4).join(", ") + (samples.length > 4 ? `, +${samples.length - 4} more` : "");
                        return (
                          <div key={r} style={{ marginTop: 2 }}>
                            <b>{r}</b>{shown ? <span className="muted"> — {shown}</span> : null}
                          </div>
                        );
                      })}
                    </div>
                  ) : refLock.references && refLock.references.length === 1 ? (
                    <div className="inline-help">
                      <span className="muted">Reference detected</span>
                      <span
                        className="help-icon"
                        data-tooltip={`Detected reference from Step 1: ${refLock.references[0]}. You can override for a new Step 1 run.`}
                      >
                        ?
                      </span>
                    </div>
                  ) : null}
                </>
              )}
              <label className="checkbox" style={{ marginTop: "0.5em" }} title="FMDV topotypes within a serotype differ by up to 21%, so the lineage reference is chosen per sample. See docs/FMDV_MODE.md.">
                <input
                  type="checkbox"
                  checked={fmdvOn}
                  disabled={!selectedProject || step1Busy}
                  onChange={(e) => setFmdvMode(e.target.checked, e.target.checked ? fmdvScope : undefined)}
                />
                FMDV mode, foot-and-mouth disease virus only: choose the lineage reference per sample
              </label>
              {fmdvOn ? (
                <FmdvScopePicker
                  lineages={fmdvLineages}
                  scope={fmdvScope}
                  disabled={step1Busy}
                  onChange={(s) => { setFmdvScope(s); setFmdvMode(true, s); }}
                />
              ) : null}
              {/* The scope has been changed away from the results on screen.
                  Say what Run will do before it is clicked: a different
                  reference means every sample is aligned again, and the
                  results already made are kept, not replaced. */}
              {fmdvOn && step1Sets.live_scope && fmdvScope !== step1Sets.live_scope ? (
                <div className="note" style={{ fontSize: "0.85em", marginTop: "0.4em" }}>
                  This is a different reference choice from the results now in <b>Step 1 Results</b>,
                  {" "}which are <b>{(step1Sets.sets || []).find((r) => r.live)?.label || step1Sets.live_scope}</b>.
                  {" "}<b>Run</b> aligns the samples again against this choice and keeps the other results:
                  both appear in the <b>Reference choice</b> list in Step 1 Results, and you can switch
                  between them without running anything again.
                </div>
              ) : null}
            </div>
            <div className="block">
              <label className="checkbox">
                <input
                  type="checkbox"
                  checked={debugMode}
                  onChange={(e) => setDebugMode(e.target.checked)}
                />
                Debug (keep intermediates, skip cleanup)
              </label>
              <label className="checkbox">
                <input
                  type="checkbox"
                  checked={assembleUnmap}
                  onChange={(e) => setAssembleUnmap(e.target.checked)}
                />
                Assemble unmapped reads
              </label>
              <label className="checkbox">
                <input
                  type="checkbox"
                  checked={nanoporeMode}
                  onChange={(e) => setNanoporeMode(e.target.checked)}
                />
                Nanopore (ONT) reads
              </label>
              <label className="checkbox" title="By default, samples already marked Complete are skipped so re-running a batch (e.g. after adding newly-parsed samples) only aligns the new ones. Tick this to re-align everything.">
                <input
                  type="checkbox"
                  checked={forceRerun}
                  onChange={(e) => setForceRerun(e.target.checked)}
                />
                Force re-run (re-align samples already Complete)
              </label>
              <div
                className="checkbox"
                style={{ flexWrap: "wrap" }}
                title="A 1 GB pair of FASTQs usually carries far more depth than the alignment needs, and every extra read costs Step 1 time. Tick this and Run cuts each staged FASTQ over the size below down to its first reads before aligning it — a pair is cut to the same read count on both sides, so R1 and R2 headers stay matched, and a single-file input (ONT long reads) is cut on whole reads. The sample is renamed <sample>-trim<MB>, so the alignment, its VCF and the tree label all say the reads were trimmed; the untouched originals stay in download/. Samples already under the size are left exactly as they are."
              >
                <label className="checkbox">
                  <input
                    type="checkbox"
                    checked={trimFastq}
                    onChange={(e) => setTrimFastq(e.target.checked)}
                  />
                  Trim FASTQs to
                </label>
                <input
                  type="number"
                  min="1"
                  step="50"
                  value={trimMb}
                  disabled={!trimFastq}
                  onChange={(e) => setTrimMb(e.target.value)}
                  style={{ width: "5em" }}
                />
                MB
              </div>
              {trimFastq ? (
                <div className="note" style={{ marginTop: "0.4em" }}>
                  On <b>Run</b>, samples over {parseInt(trimMb, 10) || 0} MB are cut to their
                  first reads and renamed <b>&lt;sample&gt;-trim{parseInt(trimMb, 10) || 0}</b> —
                  that name carries through to the VCF and the tree. Paired reads keep
                  matching headers; samples already under the size are left as they are,
                  and the untrimmed originals stay in download/.
                </div>
              ) : null}
              <div className="step1-actions">
                <button
                  onClick={step1Setup}
                  className={grabBusy ? "is-running" : ""}
                  disabled={!selectedProject || !settingsReady || grabBusy || step1Busy}
                  title={
                    grabBusy
                      ? "A Grab is in progress — watch it in Live Logs below"
                      : step1Busy
                        ? "Step 1 batch is in progress — wait for it to finish before grabbing"
                        : "Stage the ready-to-run FASTQs from download/ into Step 1 as samples (they appear below as Not Started, ready to Run)."
                  }
                >
                  {grabBusy ? (<><span className="pulse-dot" />Grabbing… <Elapsed /></>) : "Grab ready-to-run samples"}
                </button>
                <button
                  onClick={step1Run}
                  className={step1Busy ? "is-running" : ""}
                  disabled={!selectedProject || !settingsReady || (!reference && !projectReference && !fmdvOn) || step1Busy || grabBusy}
                  title={
                    step1Busy
                      ? "Step 1 batch is in progress — wait for it to finish"
                      : grabBusy
                        ? "A Grab is still staging FASTQs into Step 1 — wait for it to finish"
                        : !settingsReady
                          ? "Settings are not complete: the vSNP3 path and the projects folder must be set"
                          : (!reference && !projectReference && !fmdvOn)
                            ? "Choose a reference under Reference above first"
                            : ""
                  }
                >
                  {step1Busy ? (
                    <>
                      <span className="pulse-dot" />
                      {step1JobStatus === "running" ? "Running… " : "Starting… "}
                      <Elapsed since={step1JobStatus === "running" ? step1JobStartedAt : step1StartAt} />
                    </>
                  ) : "Run"}
                </button>
                {step1JobStatus === "running" ? (
                  <button
                    className="danger"
                    onClick={stopStep1}
                    disabled={step1Stopping}
                    title="Terminate the running Step 1 batch. Finished samples keep their results."
                  >
                    {step1Stopping ? (<>Stopping… <Elapsed /></>) : "Stop"}
                  </button>
                ) : null}
              </div>
              {step1StartAt && step1JobStatus !== "running" ? (
                <div className="note" role="status" style={{ marginTop: "0.4em" }} data-testid="step1-starting">
                  Run received. Checking the samples, then starting them. There is no need to click again.
                </div>
              ) : null}
              {selectedProject && settingsReady && !reference && !projectReference && !fmdvOn ? (
                <div className="note" style={{ marginTop: "0.4em" }} data-testid="step1-needs-reference">
                  Run turns on once a reference is chosen under <b>Reference</b> above. The
                  Reference Editor further up the page does not set it: that only picks which
                  reference&apos;s spreadsheets to edit.
                </div>
              ) : null}
              {step1SetupMsg ? (
                <div className="note" style={{marginTop:"0.4em"}}>
                  <span style={{flex:1}}>{step1SetupMsg}</span>
                  <button
                    type="button"
                    className="ghost"
                    style={{fontSize:"11px", padding:"2px 8px", marginLeft:"8px"}}
                    onClick={() => setStep1SetupMsg("")}
                  >
                    Dismiss
                  </button>
                </div>
              ) : null}
            </div>
            <div className="step1-status">
              <div className="step1-status-header">
                <span>Samples</span>
                <BusyButton onClick={loadStep1Status} disabled={!selectedProject} busyLabel="Refreshing…">Refresh</BusyButton>
              </div>
              {step1Status.length ? (
                <input
                  type="text"
                  placeholder="Filter samples…"
                  value={step1SampleFilter}
                  onChange={(e) => setStep1SampleFilter(e.target.value)}
                  style={{ width: "100%", marginBottom: "6px" }}
                />
              ) : null}
              {step1StatusError ? <div className="note error">{step1StatusError}</div> : null}
              {selectedProject && step1StatusFor !== selectedProject && !step1StatusError ? (
                <div className="note"><span className="pulse-dot" /> Loading samples for {selectedProject}… <Elapsed /></div>
              ) : step1Status.length ? (
                step1StatusFiltered.length ? (
                // Drawn a window at a time (VirtualRows): a project whose 23,671
                // imported VCFs each have a Step 1 folder put 166,000 elements on
                // the page here, and every keystroke anywhere redrew them — 128 ms
                // a key in the Step 2 filter, against 30 without them.
                <VirtualRows
                  className="sample-list step1-vlist"
                  role="list"
                  aria-label="Step 1 samples"
                  items={step1StatusFiltered}
                  itemKey={(s) => s.sample}
                  isOpen={(s) => Boolean(s.reason || s.held_out)}
                  tallRows={2}
                  estimate={34}
                  resetKey={step1SampleFilter.trim()}
                  renderItem={(s) => (
                    <div className="step1-row" role="listitem">
                      <span
                        className={`badge ${s.status}`}
                        title={
                          s.status === "misfit"
                            ? "Held out of every Run — this folder has no usable reads, so vsnp3 has nothing to align. Fix the folder, or Remove it to file it in Quarantine."
                            : s.status === "sequence"
                              ? "An imported sequence. With simulated reads: Grab, then Run, and it goes through Step 1 like any sample. Without: typed from its VP1 and placed on the VP1 tree, never aligned."
                              : ""
                        }
                      >
                        {s.status.replace("_", " ")}
                      </span>
                      {/* A sample the last Run passed over says so here. Its
                          badge and its log are from an earlier run, and
                          without this line a batch that held everything out —
                          and so finished in a second having done nothing —
                          reads as a screenful of fresh failures. */}
                      <span className="sample-name" title={s.held_out ? `Held out of the last Run: ${s.held_out}` : (s.reason || "")}>
                        {s.sample}
                        {s.held_out ? (
                          <span className="muted" style={{ display: "block", fontSize: "0.78em", fontWeight: "normal", whiteSpace: "normal" }}>
                            <b>Held out of the last Run</b> — {s.held_out}.
                            {s.status === "error" || s.status === "complete"
                              ? " The badge and log here are from an earlier run."
                              : ""}
                          </span>
                        ) : s.reason ? (
                          <span className="muted" style={{ display: "block", fontSize: "0.78em", fontWeight: "normal", whiteSpace: "normal" }}>
                            {s.reason}
                          </span>
                        ) : null}
                      </span>
                      <div className="sample-actions">
                        <button onClick={() => viewStep1Log(s.sample)} disabled={!s.has_log}>
                          View log
                        </button>
                        <button
                          className="ghost small danger-text"
                          title="Move this sample to Quarantine. Its reads move out of download/ (so Grab won't re-add it) and the Step 1 folder goes; nothing is deleted — Restore it from the Quarantine panel under Inputs. Samples already in vcf_database are unaffected."
                          disabled={s.status === "running"}
                          onClick={() => removeStep1Sample(s.sample)}
                        >
                          Remove
                        </button>
                      </div>
                    </div>
                  )}
                />
                ) : (
                  <div className="note">No samples match “{step1SampleFilter.trim()}”.</div>
                )
              ) : (
                <div className="note">No Step 1 samples yet.</div>
              )}
              {step1Status.length > 6 ? <div className="scroll-note">Scroll for more samples.</div> : null}
              {step1MisfitCount > 0 ? (
                <div className="note" style={{fontSize:"0.82em", marginTop:"0.3em"}}>
                  {step1MisfitCount} misfit{step1MisfitCount === 1 ? "" : "s"} at the bottom of the list —
                  folders with no usable reads (ignored, misfiled, or a download that never landed).
                  A Run always holds them out; Remove files one in Quarantine if you want it gone.
                </div>
              ) : null}
              {step1Status.length > 0 ? (
                <div style={{borderTop:"1px solid var(--border)", marginTop:"0.5em", paddingTop:"0.5em"}}>
                  <div style={{display:"flex", justifyContent:"space-between", alignItems:"center", fontSize:"0.85em"}}>
                    <span><strong>{vcfsFolderName || "vcf_database"}</strong>: {vcfsFolderCount} VCF{vcfsFolderCount !== 1 ? "s" : ""}</span>
                    <BusyButton
                      className="ghost"
                      style={{fontSize:"0.8em"}}
                      busyLabel="Collecting…"
                      title="Copy every passing Step 1 VCF into the cumulative vcf_database. Large projects can take a minute."
                      onClick={() => collectVcfs([])}
                      onError={(err) => setVcfsCollectError(err?.message || String(err))}
                    >
                      Collect Step 1 VCFs
                    </BusyButton>
                  </div>
                  {vcfsCollectError ? (
                    <div className="note warning" style={{fontSize:"0.82em", marginTop:"0.2em"}}>{vcfsCollectError}</div>
                  ) : vcfsCollectResult ? (
                    <div className="note" style={{fontSize:"0.82em", marginTop:"0.2em"}}>
                      {[
                        vcfsCollectResult.auto_added.length ? `+${vcfsCollectResult.auto_added.length} added` : null,
                        vcfsCollectResult.force_added.length ? `+${vcfsCollectResult.force_added.length} force-added` : null,
                        vcfsCollectResult.already_present.length ? `${vcfsCollectResult.already_present.length} already present` : null,
                        vcfsCollectResult.edits_applied?.length ? `${vcfsCollectResult.edits_applied.length} VCF edit${vcfsCollectResult.edits_applied.length === 1 ? "" : "s"} applied` : null,
                        vcfsCollectResult.excluded_skipped?.length ? `${vcfsCollectResult.excluded_skipped.length} excluded (skipped)` : null,
                        vcfsCollectResult.no_vcf?.length ? `${vcfsCollectResult.no_vcf.length} with no VCF` : null,
                      ].filter(Boolean).join(" • ") || "Up to date"}
                    </div>
                  ) : null}
                  {vcfsCollectResult?.shadowed?.length ? (
                    <div className="note warning" style={{fontSize:"0.82em", marginTop:"0.2em"}}>
                      <strong>
                        {vcfsCollectResult.shadowed.length} sample
                        {vcfsCollectResult.shadowed.length === 1 ? "" : "s"} already had a DIFFERENT VCF under
                        the same name in {vcfsFolderName || "vcf_database"}, so this project's Step 1 call is
                        not the one being compared:
                      </strong>{" "}
                      {vcfsCollectResult.shadowed.slice(0, 10).join(", ")}
                      {vcfsCollectResult.shadowed.length > 10
                        ? `, +${vcfsCollectResult.shadowed.length - 10} more`
                        : ""}.{" "}
                      Collect never overwrites a VCF this project's Step 1 did not produce, and that
                      includes putting a VCF edit over it. Usually a reference database's copy of the same
                      public accession, copied in for a ticked reference database. To compare your own call, delete that
                      sample's VCF from the folder and Collect again.
                    </div>
                  ) : null}
                  {vcfsCollectResult?.edits_not_applied?.length ? (
                    <div className="note warning" style={{fontSize:"0.82em", marginTop:"0.2em"}}>
                      {vcfsCollectResult.edits_not_applied.map((x) => (
                        <div key={x.sample}>{x.message}</div>
                      ))}
                    </div>
                  ) : null}
                  {(() => {
                    const notCollected = step1Status.filter(s =>
                      !s.in_vcfs_folder &&
                      s.status !== "not_started" &&
                      s.status !== "misfit" &&
                      s.status !== "sequence" &&   // an imported sequence has no VCF to collect
                      s.status !== "running"
                    );
                    if (!notCollected.length) return null;
                    const hasAnyVcf = notCollected.some(s => s.has_zc_vcf);
                    return (
                      <details style={{marginTop:"0.3em"}}>
                        <summary style={{cursor:"pointer", fontSize:"0.82em", color:"var(--muted,#666)"}}>
                          {notCollected.length} sample{notCollected.length !== 1 ? "s" : ""} not in vcf_database
                          {hasAnyVcf ? " — check to add" : ""}
                        </summary>
                        <ul style={{listStyle:"none", padding:0, margin:"0.3em 0 0.2em 0"}}>
                          {notCollected.map(s => (
                            <li key={s.sample} style={{display:"flex", gap:"0.3em", alignItems:"center", fontSize:"0.82em", marginBottom:"0.15em"}}>
                              <input
                                type="checkbox"
                                checked={vcfsForceSet.has(s.sample)}
                                disabled={!s.has_zc_vcf}
                                onChange={(e) => {
                                  setVcfsForceSet(prev => {
                                    const next = new Set(prev);
                                    if (e.target.checked) next.add(s.sample);
                                    else next.delete(s.sample);
                                    return next;
                                  });
                                }}
                                style={{width:"auto"}}
                              />
                              <span className={`badge ${s.status}`} style={{fontSize:"0.75em"}}>{s.status.replace("_"," ")}</span>
                              <span style={{opacity: s.has_zc_vcf ? 1 : 0.5}}>{s.sample}</span>
                              {!s.has_zc_vcf ? <span className="muted" style={{fontSize:"0.78em"}}>(no VCF)</span> : null}
                            </li>
                          ))}
                        </ul>
                        {hasAnyVcf ? (
                          <BusyButton
                            style={{fontSize:"0.82em"}}
                            disabled={vcfsForceSet.size === 0}
                            busyLabel="Adding…"
                            onClick={async () => {
                              // Await before clearing the selection: the old
                              // code cleared it on the same tick, so a failed
                              // add lost the user's checkboxes too.
                              await collectVcfs(Array.from(vcfsForceSet));
                              setVcfsForceSet(new Set());
                            }}
                            onError={(err) => setVcfsCollectError(err?.message || String(err))}
                          >
                            Add {vcfsForceSet.size > 0 ? `${vcfsForceSet.size} ` : ""}checked to vcf_database
                          </BusyButton>
                        ) : null}
                      </details>
                    );
                  })()}
                </div>
              ) : null}
              {step1LogSample ? (
                <div className="modal-backdrop" onClick={() => setStep1LogSample("")}>
                  <div className="modal modal-wide log-viewer" onClick={(e) => e.stopPropagation()}>
                    <div className="log-title" style={{ fontWeight: 700 }}>Log: {step1LogSample}</div>
                    <pre>{step1LogLoading ? <>Loading… <Elapsed /></> : (step1LogText || "No log content")}</pre>
                    <div className="modal-actions">
                      <CopyLogButton text={() => step1LogText} />
                      <button onClick={() => setStep1LogSample("")}>Close</button>
                    </div>
                  </div>
                </div>
              ) : null}
            </div>
          </section>

          <section className={paneClass("panel qc-panel", "step1-results")}>
            <div className="qc-header">
              <h2>Step 1 Results</h2>
              <div className="qc-actions">
                <div className="mode-toggle">
                  <button
                    className={step1ResultsTab === "results" ? "active" : ""}
                    onClick={() => setStep1ResultsTab("results")}
                  >
                    Results
                  </button>
                  <button
                    className={step1ResultsTab === "posthoc" ? "active" : ""}
                    onClick={() => setStep1ResultsTab("posthoc")}
                  >
                    Post-hoc
                  </button>
                </div>
                {step1ResultsTab === "results" ? (
                  <>
                    <button onClick={() => loadQC({ refresh: true })} disabled={!selectedProject || qcLoading}>
                      {qcLoading ? (<>Loading… <Elapsed /></>) : "Refresh"}
                    </button>
                    <button onClick={downloadQC} disabled={!selectedProject}>Download CSV</button>
                    <button onClick={downloadQcXlsx} disabled={!selectedProject}>Download XLSX</button>
                    {/* Only once there is something to undo — an always-present
                        Reset invites "reset to what?" of a table nobody has
                        touched. */}
                    {step1ColWidths.resized ? (
                      <button className="ghost rt-reset" onClick={step1ColWidths.reset}
                              title="Put every column back to its automatic width">
                        Reset widths
                      </button>
                    ) : null}
                    {exclSaveState.phase === "saving" ? (
                      <span className="muted" style={{ fontSize: "0.85em", alignSelf: "center" }}>Saving exclusions… <Elapsed /></span>
                    ) : exclSaveState.phase === "saved" ? (
                      <span className="muted" style={{ fontSize: "0.85em", alignSelf: "center" }}>Exclusions saved ✓</span>
                    ) : exclSaveState.phase === "error" ? (
                      <button
                        onClick={() => saveExclusions()}
                        className="ghost"
                        style={{ color: "var(--danger, #c62828)" }}
                        title={`Exclusion save failed${exclSaveState.detail ? `: ${exclSaveState.detail}` : ""}. Click to retry. A Step 2 run re-sends your exclusions either way, so a failed background save never silently changes a run.`}
                      >
                        Exclusion save failed — Retry
                      </button>
                    ) : null}
                  </>
                ) : (
                  <>
                    <button
                      className={posthocFolders.includes(`${settings.projects_root}/${selectedProject}/step1`) ? "ghost active" : "ghost"}
                      onClick={togglePosthocCurrentProject}
                      disabled={!selectedProject || !settings.projects_root}
                    >
                      Current Project
                    </button>
                    <button onClick={addPosthocFolder}>Add Step 1 Folder</button>
                    <button onClick={loadPosthoc} disabled={!posthocFolders.length || posthocLoading}>
                      {posthocLoading ? (<>Loading… <Elapsed /></>) : "Load"}
                    </button>
                    {posthocColWidths.resized ? (
                      <button className="ghost rt-reset" onClick={posthocColWidths.reset}
                              title="Put every column back to its automatic width">
                        Reset widths
                      </button>
                    ) : null}
                  </>
                )}
                {paneExpand("step1-results", "Step 1 Results")}
              </div>
            </div>
            {step1ResultsTab === "results" ? (
              <>
                {qcScan ? (
                  <div className="note" style={{ display: "flex", alignItems: "center", gap: "0.6rem", flexWrap: "wrap" }}>
                    <progress
                      value={qcScan.total ? qcScan.done : undefined}
                      max={qcScan.total || undefined}
                      style={{ minWidth: "10rem" }}
                    />
                    <span>
                      Reading sample stats… <Elapsed />{" "}
                      {qcScan.total ? `${qcScan.done} of ${qcScan.total}` : "starting"}
                      {" "}— the first load of a big project builds a cache; loading it again is fast.
                    </span>
                  </div>
                ) : (
                  <div className="note">
                    {allQcRows.length
                      ? <>
                          {qcDateStart || qcDateEnd || qcFilter.trim() || showFlaggedOnly
                            ? `Showing ${visibleQcRows.length} of ${allQcRows.length} sample(s) for ${selectedProject}.`
                            : `Loaded ${allQcRows.length} sample(s) for ${selectedProject}.`}
                          {step1ErrorRows.length
                            ? ` ${step1ErrorRows.length} of them stopped with an error in Step 1 and have no results; their rows say why and offer Kraken.`
                            : null}
                        </>
                      : qcLoading
                        ? <>Loading Step 1 results for {selectedProject}… <Elapsed /></>
                        : "No stats loaded yet."}
                  </div>
                )}
                {fmdvOn && (step1Sets.sets || []).length > 1 ? (
                  <div className="row" style={{ alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
                    <label htmlFor="step1-set-pick" style={{ fontWeight: 600, whiteSpace: "nowrap", fontSize: "0.9em" }}
                      title="Each line is one reference choice this project has been run under. The results below are that choice's.">
                      Reference choice:
                    </label>
                    <select id="step1-set-pick" value={step1Sets.live} disabled={step1SetBusy}
                      style={{ flex: 1, minWidth: "14rem" }}
                      onChange={(e) => selectStep1Set(e.target.value)}>
                      {(step1Sets.sets || []).map((r) => (
                        <option key={r.key} value={r.key}>{step1SetTitle(r)}</option>
                      ))}
                    </select>
                    {step1SetBusy ? <span className="muted" style={{ fontSize: "0.85em" }}>Switching… <Elapsed /></span> : null}
                  </div>
                ) : null}
                {fmdvOn && (step1Sets.sets || []).length > 1 ? (
                  <div className="muted" style={{ fontSize: "0.85em" }}>
                    Every choice&apos;s results are kept. Switching between them runs nothing again; Step 2, the
                    reports and IGV all read whichever choice is shown here.
                    <details style={{ marginTop: "0.25em" }}>
                      <summary>The choices this project keeps</summary>
                      <div style={{ padding: "0.25em 0" }}>
                        Each one holds a full set of alignments, so several of them take several times the space.
                        <ul style={{ margin: "0.4em 0 0 1.1em" }}>
                          {(step1Sets.sets || []).map((r) => (
                            <li key={r.key}>
                              {step1SetTitle(r)}{r.live ? " — shown now" : null}{" "}
                              {!r.live ? (
                                <button className="ghost" style={{ fontSize: "0.8em" }} disabled={step1SetBusy}
                                  onClick={() => deleteStep1Set(r.key, r.label)}
                                  title="Throw away this choice's kept results and free the space. The samples and their reads are untouched.">
                                  Delete…
                                </button>
                              ) : null}
                            </li>
                          ))}
                        </ul>
                      </div>
                    </details>
                  </div>
                ) : null}
                {step1SetMsg ? <div className="note error">{step1SetMsg}</div> : null}
                <div className="row" style={{ alignItems: "center", gap: "0.75rem", flexWrap: "wrap" }}>
                  <label className="checkbox">
                    <input
                      type="checkbox"
                      checked={showFlaggedOnly}
                      onChange={(e) => setShowFlaggedOnly(e.target.checked)}
                    />
                    Show only flagged samples
                  </label>
                  <input
                    type="search"
                    placeholder="Filter samples…"
                    value={qcFilter}
                    onChange={(e) => setQcFilter(e.target.value)}
                    title="Case-insensitive: show only samples whose name matches as you type."
                    style={{ flex: 1, minWidth: "10rem" }}
                  />
                </div>
                <div className="row" style={{ alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
                  <span className="muted" style={{ fontSize: "0.85em" }} title="Filter by the date each sample was run through Step 1.">Run date:</span>
                  <input
                    type="date"
                    value={qcDateStart}
                    max={qcDateEnd || undefined}
                    onChange={(e) => setQcDateStart(e.target.value)}
                    title="Start date (inclusive). Leave blank for open-ended."
                  />
                  <span className="muted">–</span>
                  <input
                    type="date"
                    value={qcDateEnd}
                    min={qcDateStart || undefined}
                    onChange={(e) => setQcDateEnd(e.target.value)}
                    title="End date (inclusive). Set start = end for a single day."
                  />
                  <button className="ghost" style={{ fontSize: "0.8em" }} onClick={() => setQcRangeDays(1)} title="Samples run today">Today</button>
                  <button className="ghost" style={{ fontSize: "0.8em" }} onClick={() => setQcRangeDays(7)} title="Samples run in the last 7 days">Last 7d</button>
                  <button className="ghost" style={{ fontSize: "0.8em" }} onClick={() => setQcRangeDays(30)} title="Samples run in the last 30 days">Last 30d</button>
                  {(qcDateStart || qcDateEnd) ? (
                    <button className="ghost" style={{ fontSize: "0.8em" }} onClick={clearQcDates} title="Clear the date filter">Clear dates</button>
                  ) : null}
                </div>
                {qcError ? <div className="note error">{qcError}</div> : null}
                <QcCriteriaWidget />
                {fmdvOn && selectedProject ? (() => {
                  // The run report for the outbreak team sits at the project root:
                  // every sample's call on one page, with the serotype trees.
                  const root = `${selected?._root || settings.projects_root}/${selectedProject}`;
                  return (
                    <span style={{ display: "inline-flex", alignItems: "center", gap: "0.4em", marginLeft: "0.8em" }}>
                      <span className="muted" style={{ fontSize: "0.85em" }} title="One page for the outbreak team: every sample's call, the notes that change how a call is read, and the serotype trees. Rewritten at the end of each Step 1 and after each VP1 tree.">FMDV run report:</span>
                      <button className="ghost" onClick={() => viewInline(`${root}/FMDV_run_report.html`)}>HTML</button>
                      <button className="ghost" onClick={() => downloadOutput(`${root}/FMDV_run_report.pdf`, `${selectedProject}_FMDV_run_report.pdf`)}>PDF</button>
                    </span>
                  );
                })() : null}
                <div className="qc-table scrollable">
                  <ResizableTable widths={step1ColWidths}>
                    <thead>
                      <tr>
                        <th title="Toggle Exclude for every sample currently shown (honors the date / name / flagged filters).">
                          <div className="cell-inline" style={{ gap: "4px", justifyContent: "center" }}>
                            <input
                              type="checkbox"
                              ref={(el) => { if (el) el.indeterminate = excludeAllInfo.indeterminate; }}
                              checked={excludeAllInfo.checked}
                              disabled={!excludeAllInfo.total}
                              onChange={(e) => toggleExcludeAllVisible(e.target.checked)}
                              title="Select / deselect Exclude for all samples in the current view"
                            />
                            <span>Exclude</span>
                          </div>
                          <Grip label="Exclude" />
                        </th>
                        <QcSortTh {...qcSortProps} sortKey="qc">QC</QcSortTh>
                        <QcSortTh {...qcSortProps} sortKey="sample">Sample</QcSortTh>
                        <QcSortTh {...qcSortProps} sortKey="read_type">Read type</QcSortTh>
                        <QcSortTh {...qcSortProps} sortKey="run_date">Run date</QcSortTh>
                        <th><span className="rt-th-label">Files</span><Grip label="Files" /></th>
                        <QcSortTh {...qcSortProps} sortKey="Reference">Reference</QcSortTh>
                        {fmdvOn ? (
                          <>
                            {/* FMDV mode, long reads: the chooser's answer, the
                                consensus numbers and the long-read calling
                                figures. Dup %, read length and Q20 are left
                                out: for ONT they read "not marked" or sit at
                                80% on every sample. Groups goes last, since
                                it reads "No defining SNPs" until a topotype
                                database exists. */}
                            <QcSortTh {...qcSortProps} sortKey="fmdv_serotype" title="Serotype of the lineage reference the chooser put the sample on.">Serotype</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="fmdv_lineage" title="Topotype or lineage of that reference.">Lineage</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="fmdv_vp1_lineage" title="VP1 typing: the lineage of the nearest annotated GenBank VP1 to the sample's VP1 consensus (blastn). Named by GenBank, not by the 79-genome library.">Topotype (VP1)</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="fmdv_identity" title="Identity of the reads to the chosen reference. Divergence of the sample from the library genome plus, for ONT, the read error.">Identity</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="fmdv_reads" title="Reads in the sample's FASTQ.">Reads</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="Average Depth" title="Mean read depth over the reference.">Avg Depth</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="mapping" title="Reads mapped to the chosen reference. Host and other reads make up the rest; the FMDV pass line is 20%.">Mapping %</QcSortTh>
                            {fmdvLongRead ? <QcSortTh {...qcSortProps} sortKey="fmdv_error_rate" title="Long reads only: mismatches and indels per aligned base. About 2% is clean; 6% or more points to a mixed sample or a distant reference.">Error rate</QcSortTh> : null}
                            {fmdvShortRead ? <QcSortTh {...qcSortProps} sortKey="Duplicate Percent of Mapped Reads" title="Short reads only: mapped reads marked duplicate and set aside before calling.">Dup %</QcSortTh> : null}
                            <QcSortTh {...qcSortProps} sortKey="Genome with Coverage" title="Percent of reference positions covered by at least one read.">Genome covered %</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="fmdv_genome_called" title="Percent of reference positions with a called base in the consensus: depth 10 or more and an unambiguous call. The FMDV QC lines are 90% pass and 70% fail.">Genome called %</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="fmdv_vp1_called" title="Percent of VP1 positions with a called base in the consensus. The VP1 tree takes samples at 50% or more.">VP1 called %</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="Quality SNPs" title="vsnp3's quality SNP calls against the chosen lineage reference. Hundreds are normal for a sample a few percent from the library genome; this is distance from the reference, not a quality figure.">SNPs vs reference</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="Ambiguous SNPs" title="Sites where the reads disagree with each other (vsnp3 AC=1). Hundreds on one sample against single digits on the rest is a mixed infection.">Mixed sites</QcSortTh>
                            {fmdvLongRead ? <QcSortTh {...qcSortProps} sortKey="fmdv_thin_calls" title="Long reads only: calls raised to the N floor by the long-read model; the consensus masks these sites.">Thin calls</QcSortTh> : null}
                            <QcSortTh {...qcSortProps} sortKey="Groups" title="Defining-SNP groups, once a topotype database exists for the reference.">Groups</QcSortTh>
                          </>
                        ) : (
                          <>
                            <QcSortTh {...qcSortProps} sortKey="Groups">Groups</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="Average Depth">Avg Depth</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="mapping">Mapping %</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="Percent Ref with Zero Coverage">Zero Cov %</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="Duplicate Percent of Mapped Reads">Dup %</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="read_length">Avg Read Len</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="R1 Passing Q20">R1 Q20</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="R2 Passing Q20">R2 Q20</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="Genome with Coverage">Genome Cov</QcSortTh>
                            <QcSortTh {...qcSortProps} sortKey="Quality SNPs">Quality SNPs</QcSortTh>
                          </>
                        )}
                      </tr>
                    </thead>
                    <tbody>
                      {visibleQcRows
                        .slice(0, qcRenderCap)
                        .map((row) => {
                          const key = sampleKey(row);
                          const editInfo = step1Edits[key];
                          const level = qcLevel(row);
                          return (
                            <tr key={row._file || `step1-error:${key}`} className={`qc-row qc-${level}`}>
                              <td>
                                {row._step1_error ? null : (
                                  <input
                                    type="checkbox"
                                    checked={Boolean(excluded[excludeKey(row)])}
                                    onChange={(e) => toggleExcluded(row, e.target.checked)}
                                    title="Exclude: leave this sample out of Step 2. The tick saves by itself; the next Step 2 run leaves the sample out."
                                  />
                                )}
                              </td>
                              <td><QcChip row={row} /></td>
                              <td>
                                <div className="cell-inline">
                                  <span>{row._sample || row.sample || "-"}</span>
                                  {editInfo?.edited ? <span className="badge edited">Edited</span> : null}
                                  {sampleKey(row) && hasKrakenRun(selectedProject, sampleKey(row)) ? (
                                    <button
                                      type="button"
                                      className="badge kraken"
                                      data-testid="kraken-ran"
                                      title="Kraken has been run on this sample. Click to open its Files, where there is one Krona button for each Kraken database it was run against."
                                      onClick={() => setOpenStep1FilesRow(sampleKey(row))}
                                    >
                                      ✓ Kraken
                                    </button>
                                  ) : null}
                                  {row._step1_error && selectedProject ? (
                                    <button
                                      className="ghost"
                                      style={{ fontSize: "11px", padding: "1px 7px" }}
                                      data-testid="kraken-error-row"
                                      title="Step 1 stopped on this sample, so there is nothing else to show for it. Kraken classifies its reads to say what is in it; the window also offers full identification and read clean-up."
                                      onClick={() => openKrakenModal(selectedProject, key, "kraken_only")}
                                    >
                                      Kraken ID…
                                    </button>
                                  ) : null}
                                  {level !== "pass" && !row._step1_error && row.read_type !== "sequence" && selectedProject && sampleKey(row) ? (
                                    <button
                                      className="ghost"
                                      style={{ fontSize: "11px", padding: "1px 7px" }}
                                      data-testid="clean-reads"
                                      title="Keep only this sample's reads of the organism you name (Kraken, Parse reads only), ready to align again. For a sample with low mapping or contamination."
                                      onClick={() => openKrakenModal(selectedProject, sampleKey(row), "parse_only")}
                                    >
                                      Clean reads…
                                    </button>
                                  ) : null}
                                </div>
                              </td>
                              <td>{readTypeBadge(row.read_type)}</td>
                              <td title={row._run_date || ""}>{qcRunDate(row) || "-"}</td>
                              <td>
                                <details
                                  className="inline-details"
                                  open={openStep1FilesRow === sampleKey(row)}
                                >
                                  <summary
                                    onClick={(e) => {
                                      e.preventDefault();
                                      const key = sampleKey(row);
                                      setOpenStep1FilesRow((prev) => (prev === key ? "" : key));
                                    }}
                                  >
                                    Files
                                  </summary>
                                  <div className="inline-files">
                                    <button
                                      onClick={() => openStep1FolderModal(selectedProject, sampleKey(row))}
                                      disabled={!sampleKey(row)}
                                    >
                                      Open Folder
                                    </button>
                                    {/* Same rule as the other Files panel: a row
                                        with no alignment (hasAlignment) was
                                        never aligned, so there is no BAM and
                                        IGV can only error. There are TWO of
                                        these panels and the first fix patched
                                        only the other one. */}
                                    {row._step1_error ? null : (<>
                                    <button
                                      onClick={() => openSampleInIgv(selectedProject, sampleKey(row))}
                                      disabled={!sampleKey(row) || !hasAlignment(row)}
                                      title={hasAlignment(row)
                                        ? "Open this sample's reads in IGV"
                                        : "No alignment for this sample yet — Step 1 has not aligned it, so there is no BAM to show."}
                                    >
                                      IGV
                                    </button>
                                    <button
                                      onClick={() => openEditVcf(sampleKey(row), selectedProject)}
                                      disabled={!sampleKey(row)}
                                    >
                                      Edit VCF
                                    </button>
                                    {editInfo?.edit_log ? (
                                      <button onClick={() => viewInline(editInfo.edit_log)}>Edit Log</button>
                                    ) : null}
                                    {sampleKey(row) ? (
                                      <button onClick={() => viewStep1Stats(selectedProject, sampleKey(row))}>Stats</button>
                                    ) : null}
                                    </>)}
                                    {fmdvOn && sampleKey(row) && row._file && row.read_type !== "sequence" ? (() => {
                                      // An imported sequence has no report yet
                                      // (the report scripts take folders with a
                                      // chooser result), so no dead buttons.
                                      const dir = String(row._file).replace(/\/[^/]*$/, "");
                                      const stem = `${dir}/${sampleKey(row)}_FMDV_report`;
                                      return (<>
                                        <button onClick={() => viewInline(`${stem}.html`)} title="This sample's FMDV report: call, flags, QC, neighbourhood, tree, VP1 differences and sequence.">FMDV report</button>
                                        <button onClick={() => downloadOutput(`${stem}.pdf`, `${sampleKey(row)}_FMDV_report.pdf`)} title="The same report as a PDF, for printing or sending.">PDF</button>
                                      </>);
                                    })() : null}
                                    {sampleKey(row) && hasKrakenRun(selectedProject, sampleKey(row)) ? (
                                      <KronaCharts
                                        apiBase={API_BASE}
                                        project={selectedProject}
                                        sample={krakenDirFor(selectedProject, sampleKey(row))}
                                        open={openStep1FilesRow === sampleKey(row)}
                                        refreshKey={krakenChartsTick}
                                      />
                                    ) : null}
                                    {sampleKey(row) ? (
                                      <button
                                        className="ghost action"
                                        title="Run Kraken ID Parse (species ID / contamination screen) on this sample"
                                        onClick={() => openKrakenModal(selectedProject, sampleKey(row))}
                                      >
                                        🧬 Kraken ID
                                      </button>
                                    ) : null}
                                  </div>
                                </details>
                              </td>
                              <td title={row.Reference || undefined}>{row.Reference ? referenceCellLabel(row.Reference) : "-"}</td>
                              {fmdvOn ? (
                                <>
                                  {/* The serotype is the sample's, so it stays empty unless the
                                      capsid said so: a reference picked on the conserved part of
                                      the genome alone carries none (see fmdv_choose_reference.py),
                                      and this cell used to print its serotype anyway. */}
                                  <td title={row.read_type === "sequence"
                                    ? "Serotype as entered at import (from the nearest panel VP1, or the record's own label)."
                                    : row.fmdv_serotype_supported === false
                                    ? `Not determined: no read reached the serotyping region (VP1), so nothing here establishes a serotype. The sample was aligned to ${row.fmdv_chosen || "a reference"}, chosen on the conserved part of the genome, which splits between serotypes at random.`
                                    : row.fmdv_mixed && row.fmdv_serotype_share
                                    ? "Mixed serotypes: " + Object.entries(row.fmdv_serotype_share).map(([k, v]) => `${k} ${Math.round(v * 100)}%`).join(", ")
                                    : row.fmdv_composition_basis === "undetermined"
                                      ? "Serotype of the lineage reference the chooser put this sample on. Too few reads reached any VP1 to say whether a second serotype is present."
                                      : "Serotype of the lineage reference the chooser put this sample on (competitive mapping to the VP1 panel)."}>
                                    {row.fmdv_serotype_supported === false
                                      ? <span className="muted">not determined</span>
                                      : <>{row.fmdv_serotype || "-"}{row.fmdv_mixed ? " ⚠" : row.fmdv_composition_basis === "undetermined" ? " ?" : ""}</>}
                                  </td>
                                  <td title={row.read_type === "sequence" ? "Lineage as entered at import; the Topotype (VP1) column is what the typing says." : (row.fmdv_chosen || "Topotype or lineage of the chosen reference.")}>{row.fmdv_lineage || "-"}</td>
                                  <td title={row.fmdv_vp1_status === "typed"
                                    ? `Nearest VP1 record: ${row.fmdv_vp1_nearest || "-"} at ${typeof row.fmdv_vp1_identity === "number" ? row.fmdv_vp1_identity.toFixed(1) + "%" : "-"}.` + (row.fmdv_vp1_note ? " " + row.fmdv_vp1_note : "")
                                    : (row.fmdv_vp1_status || "Not typed: Step 1 types each sample as its consensus is written; the Step 2 VP1 tab retypes a project.")}>
                                    {row.fmdv_vp1_status === "typed" ? `${row.fmdv_vp1_serotype || ""} ${row.fmdv_vp1_lineage || "unassigned"}`.trim() : "-"}
                                    {row.fmdv_vp1_note ? " ⚠" : ""}
                                  </td>
                                  <td title={row.fmdv_distant
                                    ? "Distant: the closest library genome is still far from the reads (identity under 0.90)."
                                    : "Identity of the reads to the chosen reference over the VP1 panel vote."}>
                                    {typeof row.fmdv_identity === "number" ? row.fmdv_identity.toFixed(3) : "-"}{row.fmdv_distant ? " ⚠" : ""}
                                  </td>
                                  <td title={row.read_type === "sequence" ? `Imported sequence (${row.fmdv_source || "fasta"}${row.fmdv_import_source ? ", " + row.fmdv_import_source : ""}): ${row.fmdv_import_class || "record"} of ${typeof row.fmdv_import_length === "number" ? row.fmdv_import_length.toLocaleString() : "?"} nt, no reads.`
                                    : row.read_type === "simulated" ? `SIMULATED reads from an imported sequence (${row.fmdv_source || "fasta"}${row.fmdv_import_source ? ", " + row.fmdv_import_source : ""}): perfect, uniform, none over N. Depth and mapping describe the simulation.`
                                    : "Reads in the sample's FASTQ."}>
                                    {row.read_type === "sequence" ? <span className="muted">none</span> : typeof row.fmdv_reads === "number" ? row.fmdv_reads.toLocaleString() : (row["R1 Read Count"] || "-")}{row.read_type === "simulated" ? <span className="muted"> sim</span> : null}
                                  </td>
                                  <td title={row.read_type === "simulated" ? "Simulated reads: depth describes the simulation and is not shown." : undefined}>{row.read_type === "simulated" ? "-" : (row["Average Depth"] || "-")}</td>
                                  <td title={row.read_type === "simulated" ? "Simulated reads: mapping rate describes the simulation and is not shown." : undefined}>{row.read_type === "simulated" ? "-" : fmtPercent1(qcMappingRate(row))}</td>
                                  {fmdvLongRead ? (
                                    <td title={row["Long-read Error Rate"] || (row.read_type === "ont" ? "Mismatches and indels per aligned base (samtools stats). About 2% is clean; 6% or more points to a mixed sample or a distant reference." : "Long reads only.")}>
                                      {row.read_type === "simulated" ? "-" : typeof row.fmdv_error_rate === "number" ? `${row.fmdv_error_rate.toFixed(2)}%` : "-"}
                                    </td>
                                  ) : null}
                                  {fmdvShortRead ? (
                                    <td title={row.read_type === "ont" ? "Not marked for long reads." : "Mapped reads marked duplicate and set aside before calling."}>
                                      {row.read_type === "ont" || row.read_type === "simulated" ? "-" : (row["Duplicate Percent of Mapped Reads"] || "-")}
                                    </td>
                                  ) : null}
                                  <td title={row.read_type === "simulated" ? "Simulated reads: coverage describes the simulation and is not shown." : "Percent of reference positions covered by at least one read."}>{row.read_type === "simulated" ? "-" : formatPercent(row["Genome with Coverage"])}</td>
                                  <td title={row.read_type === "simulated" ? "Simulated reads: not a measurement." : "Percent of the reference genome with a called base in the consensus (depth 10 or more, unambiguous)."}>
                                    {row.read_type === "simulated" ? "-" : typeof row.fmdv_genome_called === "number" ? `${row.fmdv_genome_called.toFixed(1)}%` : "-"}
                                  </td>
                                  <td title="Percent of VP1 with a called base in the consensus. The VP1 tree takes samples at 50% or more.">
                                    {typeof row.fmdv_vp1_called === "number" ? `${row.fmdv_vp1_called.toFixed(1)}%` : "-"}
                                  </td>
                                  <td title="Quality SNP calls against the chosen lineage reference: distance from the reference, not a quality figure.">{row["Quality SNPs"] || "-"}</td>
                                  <td title="vsnp3's AC=1 calls: sites where the reads disagree. Hundreds on one sample, against single digits on the rest, is a mixed infection.">{row["Ambiguous SNPs"] ?? "-"}</td>
                                  {fmdvLongRead ? (
                                    <td title={row["Long-read Calls Limited to N"] || (row.read_type === "ont" ? "Calls raised to the N floor by the long-read model; the consensus masks these sites." : "Long reads only.")}>
                                      {row.read_type === "simulated" ? "-" : typeof row.fmdv_thin_calls === "number" ? row.fmdv_thin_calls : "-"}
                                    </td>
                                  ) : null}
                                  <td title={row.Groups ? String(row.Groups) : undefined}>{row.Groups || "-"}</td>
                                </>
                              ) : (
                                <>
                                  <td title={row.Groups ? String(row.Groups) : undefined}>{row.Groups || "-"}</td>
                                  <td>{row["Average Depth"] || "-"}</td>
                                  <td>{fmtPercent1(qcMappingRate(row))}</td>
                                  <td>{formatPercent(row["Percent Ref with Zero Coverage"])}</td>
                                  <td>{formatPercent(row["Duplicate Percent of Mapped Reads"])}</td>
                                  <td title="Average read length per mate (R1 / R2), as reported in the stats workbook">{fmtReadLengths(row)}</td>
                                  <td>{formatPercent(row["R1 Passing Q20"])}</td>
                                  <td>{formatPercent(row["R2 Passing Q20"])}</td>
                                  <td>{formatPercent(row["Genome with Coverage"])}</td>
                                  <td>{row["Quality SNPs"] || "-"}</td>
                                </>
                              )}
                            </tr>
                          );
                        })}
                    </tbody>
                  </ResizableTable>
                </div>
                {visibleQcRows.length > qcRenderCap ? (
                  <div className="note" style={{ display: "flex", alignItems: "center", gap: "0.6rem", flexWrap: "wrap" }}>
                    <span>
                      Showing the first {qcRenderCap} of {visibleQcRows.length} rows (filters, downloads and
                      “exclude all” still act on every row).
                    </span>
                    <button className="ghost" onClick={() => setQcRenderCap((c) => c + 2000)}>Show 2000 more</button>
                    <button className="ghost" onClick={() => setQcRenderCap(visibleQcRows.length)}>Show all</button>
                  </div>
                ) : null}
                {allQcRows.length > 8 ? <div className="scroll-note">Scroll for more samples.</div> : null}
              </>
            ) : (
              <>
                <div className="note">
                  Add Step 1 folders to build a temporary merged view for IGV sanity checks.
                </div>
                <div className="posthoc-inputs">
                  <div className="inline-fields">
                    <input
                      placeholder="Sample ID (e.g., SRR10321141)"
                      value={posthocSampleInput}
                      onChange={(e) => setPosthocSampleInput(e.target.value)}
                    />
                    <button
                      className="ghost"
                      onClick={() => {
                        const sample = posthocSampleInput.trim();
                        if (sample) {
                          resolvePosthocSamples([sample]);
                          setPosthocSampleInput("");
                        }
                      }}
                    >
                      Add sample
                    </button>
                  </div>
                  <textarea
                    placeholder="Paste sample IDs (one per line)"
                    value={posthocSampleList}
                    onChange={(e) => setPosthocSampleList(e.target.value)}
                    rows={3}
                  />
                  <button
                    className="ghost"
                    onClick={() => {
                      const samples = posthocSampleList
                        .split(/[\n,]+/)
                        .map((s) => s.trim())
                        .filter(Boolean);
                      if (samples.length) {
                        resolvePosthocSamples(samples);
                      }
                    }}
                  >
                    Add list
                  </button>
                  {posthocResolveMsg ? <div className="note">{posthocResolveMsg}</div> : null}
                </div>
                {posthocFolders.length ? (
                  <ul className="posthoc-list">
                    {posthocFolders.map((p) => (
                      <li key={p}>
                        <span>{p}</span>
                        <button className="ghost" onClick={() => removePosthocFolder(p)}>Remove</button>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <div className="muted">No folders added yet.</div>
                )}
                {posthocError ? <div className="note error">{posthocError}</div> : null}
                {reference ? (
                  <div className="note">Filtering to reference: {reference}</div>
                ) : null}
                {posthocFilteredRows.length ? (
                  <>
                  <QcCriteriaWidget />
                  <div className="qc-table scrollable">
                    <ResizableTable widths={posthocColWidths}>
                      <thead>
                        <tr>
                          <th><span className="rt-th-label">Source</span><Grip label="Source" /></th>
                          <th><span className="rt-th-label">QC</span><Grip label="QC" /></th>
                          <th><span className="rt-th-label">Sample</span><Grip label="Sample" /></th>
                          <th><span className="rt-th-label">Files</span><Grip label="Files" /></th>
                          <th><span className="rt-th-label">Reference</span><Grip label="Reference" /></th>
                          <th><span className="rt-th-label">Groups</span><Grip label="Groups" /></th>
                          <th><span className="rt-th-label">Avg Depth</span><Grip label="Avg Depth" /></th>
                          <th><span className="rt-th-label">Mapping %</span><Grip label="Mapping %" /></th>
                          <th><span className="rt-th-label">Zero Cov %</span><Grip label="Zero Cov %" /></th>
                          <th><span className="rt-th-label">Dup %</span><Grip label="Dup %" /></th>
                          <th><span className="rt-th-label">Avg Read Len</span><Grip label="Avg Read Len" /></th>
                          <th><span className="rt-th-label">R1 Q20</span><Grip label="R1 Q20" /></th>
                          <th><span className="rt-th-label">R2 Q20</span><Grip label="R2 Q20" /></th>
                          <th><span className="rt-th-label">Genome Cov</span><Grip label="Genome Cov" /></th>
                          <th><span className="rt-th-label">Quality SNPs</span><Grip label="Quality SNPs" /></th>
                        </tr>
                      </thead>
                      <tbody>
                        {posthocFilteredRows.map((row) => {
                          const sampleDir = row._sample_dir || (row._file ? row._file.replace(/\/[^/]+$/, "") : "");
                          const sampleName = row._sample || row.sample || "-";
                          const isEdited = Boolean(row._edited);
                          const editLog = row._edit_log || "";
                          const level = qcLevel(row);
                          return (
                          <tr key={row._file} className={`qc-row qc-${level}`}>
                            <td>{row._project || "-"}</td>
                            <td><QcChip row={row} /></td>
                            <td>
                              <div className="cell-inline">
                                <span>{sampleName}</span>
                                {isEdited ? <span className="badge edited">Edited</span> : null}
                                {row._project && (row._sample || row.sample) && hasKrakenRun(row._project, row._sample || row.sample) ? (
                                  <button
                                    type="button"
                                    className="badge kraken"
                                    data-testid="kraken-ran"
                                    title="Kraken has been run on this sample. Click to open its Files, where there is one Krona button for each Kraken database it was run against."
                                    onClick={() => setOpenStep1FilesRow(sampleKey(row))}
                                  >
                                    ✓ Kraken
                                  </button>
                                ) : null}
                                {level !== "pass" && row.read_type !== "sequence" && row._project && (row._sample || row.sample) ? (
                                    <button
                                      className="ghost"
                                      style={{ fontSize: "11px", padding: "1px 7px" }}
                                      data-testid="clean-reads"
                                      title="Keep only this sample's reads of the organism you name (Kraken, Parse reads only), ready to align again. For a sample with low mapping or contamination."
                                      onClick={() => openKrakenModal(row._project, (row._sample || row.sample), "parse_only")}
                                    >
                                      Clean reads…
                                    </button>
                                  ) : null}
                              </div>
                            </td>
                            <td>
                              <details
                                className="inline-details"
                                open={openStep1FilesRow === sampleKey(row)}
                              >
                                <summary
                                  onClick={(e) => {
                                    e.preventDefault();
                                    const key = sampleKey(row);
                                    setOpenStep1FilesRow((prev) => (prev === key ? "" : key));
                                  }}
                                >
                                  Files
                                </summary>
                                <div className="inline-files">
                                  <button
                                    onClick={() => openStep1FolderModal(row._project || "", row._sample || row.sample || "")}
                                    disabled={!(row._project && (row._sample || row.sample))}
                                  >
                                    Open Folder
                                  </button>
                                  {/* Offered only when this sample HAS an
                                      alignment (hasAlignment). A sample without
                                      one was never aligned — it has reads and nothing
                                      else — so IGV has no BAM to show and the
                                      button could only ever produce an error.
                                      Offering it anyway is how "IGV is broken"
                                      gets reported for a project that is merely
                                      part-way through Step 1. */}
                                  <button
                                    onClick={() => openSampleInIgv(row._project || "", row._sample || row.sample || "")}
                                    disabled={!(row._project && (row._sample || row.sample)) || !hasAlignment(row)}
                                    title={hasAlignment(row)
                                      ? "Open this sample's reads in IGV"
                                      : "No alignment for this sample yet — Step 1 has not aligned it, so there is no BAM to show."}
                                  >
                                    IGV
                                  </button>
                                  <button
                                    onClick={() =>
                                      openEditVcf(row._sample || row.sample || "", row._project || "")
                                    }
                                  >
                                    Edit VCF
                                  </button>
                                  {editLog ? (
                                    <button onClick={() => viewInline(editLog, row._project)}>Edit Log</button>
                                  ) : null}
                                  {row._project && (row._sample || row.sample) ? <button onClick={() => viewStep1Stats(row._project, row._sample || row.sample)}>Stats</button> : null}
                                  {row._project && (row._sample || row.sample) && hasKrakenRun(row._project, row._sample || row.sample) ? (
                                    <KronaCharts
                                      apiBase={API_BASE}
                                      project={row._project}
                                      sample={krakenDirFor(row._project, row._sample || row.sample)}
                                      open={openStep1FilesRow === sampleKey(row)}
                                      refreshKey={krakenChartsTick}
                                    />
                                  ) : null}
                                  {row._project && (row._sample || row.sample) ? (
                                    <button
                                      className="ghost action"
                                      title="Run Kraken ID Parse (species ID / contamination screen) on this sample"
                                      onClick={() => openKrakenModal(row._project, row._sample || row.sample)}
                                    >
                                      🧬 Kraken ID
                                    </button>
                                  ) : null}
                                </div>
                              </details>
                            </td>
                            <td title={row.Reference || undefined}>{row.Reference ? referenceCellLabel(row.Reference) : "-"}</td>
                            <td title={row.Groups ? String(row.Groups) : undefined}>{row.Groups || "-"}</td>
                            <td>{row["Average Depth"] || "-"}</td>
                            <td>{fmtPercent1(qcMappingRate(row))}</td>
                            <td>{formatPercent(row["Percent Ref with Zero Coverage"])}</td>
                            <td>{formatPercent(row["Duplicate Percent of Mapped Reads"])}</td>
                            <td title="Average read length per mate (R1 / R2), as reported in the stats workbook">{fmtReadLengths(row)}</td>
                            <td>{formatPercent(row["R1 Passing Q20"])}</td>
                            <td>{formatPercent(row["R2 Passing Q20"])}</td>
                            <td>{formatPercent(row["Genome with Coverage"])}</td>
                            <td>{row["Quality SNPs"] || "-"}</td>
                          </tr>
                        )})}
                      </tbody>
                    </ResizableTable>
                  </div>
                  </>
                ) : (
                  <div className="note">No post-hoc results loaded yet.</div>
                )}
              </>
            )}
          </section>
        </div>
        ) : null}

        {expandedPaneShown ? (
          <div className="pane-backdrop" onClick={() => setExpandedPane("")} />
        ) : null}
        {refCardShown ? (
          <div className="pane-backdrop" onClick={() => setRefCardExpanded("")} />
        ) : null}

        <PageAskHost />

        {igvPanel.open ? (
          <div
            style={{
              position: "fixed",
              left: 0,
              right: 0,
              bottom: 0,
              top: igvPanel.fullscreen ? 0 : "auto",
              height: igvPanel.fullscreen ? "100vh" : `${igvPanel.height}vh`,
              background: "var(--panel)",
              borderTop: igvPanel.fullscreen ? "none" : "1px solid var(--border)",
              boxShadow: igvPanel.fullscreen ? "none" : "0 -4px 12px rgba(0,0,0,0.12)",
              zIndex: 9000,
              display: "flex",
              flexDirection: "column",
            }}
          >
            {!igvPanel.fullscreen ? (
              <div
                onMouseDown={startIgvResize}
                title="Drag to resize"
                style={{
                  height: "6px",
                  cursor: "ns-resize",
                  background: "var(--panel-2)",
                  borderBottom: "1px solid var(--border)",
                }}
              />
            ) : null}
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: "1rem",
                padding: "0.4rem 0.8rem",
                borderBottom: "1px solid var(--border)",
                background: "var(--panel-2)",
              }}
            >
              <strong>IGV</strong>
              <span className="muted" style={{ fontSize: "0.85em" }}>
                {igvPanel.referenceFastaPath ? igvPanel.referenceFastaPath.split("/").pop() : ""}
                {igvPanel.tracks.length ? ` · ${igvPanel.tracks.length} track${igvPanel.tracks.length === 1 ? "" : "s"}` : ""}
                {(() => {
                  const projects = Array.from(new Set(igvPanel.tracks.map((t) => t.project).filter(Boolean)));
                  return projects.length ? ` · ${projects.join(", ")}` : "";
                })()}
              </span>
              {igvPanel.status ? (
                <span style={{ color: "var(--danger)", fontSize: "0.85em" }}>{igvPanel.status}</span>
              ) : null}
              <span style={{ flex: 1 }} />
              <button onClick={popOutIgv} title="Open this panel in a new tab">Pop out</button>
              <button onClick={toggleIgvFullscreen} title="Toggle fullscreen">
                {igvPanel.fullscreen ? "Exit fullscreen" : "Fullscreen"}
              </button>
              <button onClick={closeIgvPanel}>Close</button>
            </div>
            <div ref={igvContainerRef} style={{ flex: 1, overflow: "auto" }} />
          </div>
        ) : null}

        {folderModal.open ? (
          <div className="modal-backdrop" onClick={closeFolderModal}>
            <div className="modal modal-wide" onClick={(e) => e.stopPropagation()}>
              <h3>Sample folder</h3>
              <div className="note">
                <div><strong>{folderModal.sample}</strong>{folderModal.project ? <span> (Project: {folderModal.project})</span> : null}</div>
                {folderModal.sampleDir ? <div className="muted" style={{ wordBreak: "break-all" }}>{folderModal.sampleDir}</div> : null}
              </div>
              {folderModal.loading ? (
                <div className="note">Loading… <Elapsed /></div>
              ) : folderModal.error ? (
                <div className="error">{folderModal.error}</div>
              ) : folderModal.files.length === 0 ? (
                <div className="note">No files in this folder.</div>
              ) : (
                <div className="folder-modal-files" style={{ maxHeight: "60vh", overflow: "auto" }}>
                  <ResizableTable id="folder-modal.files">
                    <thead>
                      <tr>
                        <th><span className="rt-th-label">File</span><Grip label="File" /></th>
                        <th><span className="rt-th-label">Type</span><Grip label="Type" /></th>
                        <th style={{ textAlign: "right" }}>
                          <span className="rt-th-label">Size</span><Grip label="Size" />
                        </th>
                        <th></th>
                      </tr>
                    </thead>
                    <tbody>
                      {folderModal.files.map((f) => (
                        <tr key={f.relpath}>
                          <td style={{ wordBreak: "break-all" }}>{f.relpath}</td>
                          <td>{f.type}</td>
                          <td style={{ textAlign: "right" }}>{formatBytes(f.size)}</td>
                          <td>
                            <button onClick={() => downloadFolderFile(folderModal.project, f.path)}>Download</button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </ResizableTable>
                </div>
              )}
              {!folderModal.loading && !folderModal.error ? (
                <div className="kraken-cross-tool" style={{ marginTop: 16 }}>
                  <h4 style={{ marginBottom: 4 }}>Kraken ID results</h4>
                  {!folderModal.krakenPresent ? (
                    <div className="muted">No Kraken ID Parse run for this sample yet.</div>
                  ) : folderModal.krakenFiles.length === 0 ? (
                    <div className="muted">Kraken folder exists but contains no files.</div>
                  ) : (
                    <>
                      {folderModal.krakenDir ? (
                        <div className="muted" style={{ wordBreak: "break-all", marginBottom: 4 }}>{folderModal.krakenDir}</div>
                      ) : null}
                      <div className="folder-modal-files" style={{ maxHeight: "30vh", overflow: "auto" }}>
                        <ResizableTable id="folder-modal.kraken">
                          <thead>
                            <tr>
                              <th><span className="rt-th-label">File</span><Grip label="File" /></th>
                              <th><span className="rt-th-label">Type</span><Grip label="Type" /></th>
                              <th style={{ textAlign: "right" }}>Size</th>
                              <th></th>
                            </tr>
                          </thead>
                          <tbody>
                            {folderModal.krakenFiles.map((f) => {
                              const isFastq = f.relpath.endsWith(".fastq.gz") || f.name?.endsWith(".fastq.gz");
                              return (
                              <tr key={f.relpath}>
                                <td style={{ wordBreak: "break-all" }}>
                                  {f.relpath}
                                  {isFastq ? <span title="Parsed reads — add to the project to re-run through Step 1" style={{ marginLeft: 6, fontSize: "10px", padding: "0 5px", borderRadius: 8, background: "var(--badge-warning-bg)", color: "var(--badge-warning-fg)", fontWeight: 600 }}>parsed reads</span> : null}
                                </td>
                                <td>{f.type}</td>
                                <td style={{ textAlign: "right" }}>{formatBytes(f.size)}</td>
                                <td style={{ whiteSpace: "nowrap" }}>
                                  {isFastq ? (
                                    <button
                                      onClick={() => importFastqToDownload(folderModal.project, f.path)}
                                      title="Symlink this parsed-read file into the project's download/ so it can be run through Step 1"
                                      style={{ marginRight: 6 }}
                                    >
                                      Add to project
                                    </button>
                                  ) : null}
                                  <button onClick={() => downloadFolderFile(folderModal.project, f.path)}>Download</button>
                                </td>
                              </tr>
                              );
                            })}
                          </tbody>
                        </ResizableTable>
                      </div>
                    </>
                  )}
                </div>
              ) : null}
              <div className="modal-actions">
                <button onClick={closeFolderModal}>Close</button>
              </div>
            </div>
          </div>
        ) : null}

        <KrakenRunStack runs={krakenRuns} openKey={krakenOpenKey} onOpen={showKrakenRun} />

        {krakenRuns[krakenOpenKey] ? (
          <div className="modal-backdrop" onClick={closeKrakenModal}>
            <div className="modal modal-wide" onClick={(e) => e.stopPropagation()}>
              <h3>Run Kraken ID Parse</h3>
              <div className="note">
                Sample: <strong>{krakenModal.sample}</strong>
                {krakenModal.project ? <span> (Project: {krakenModal.project})</span> : null}
                <div className="muted" style={{ marginTop: 4 }}>
                  Classifies reads against Kraken2 to identify species / screen for contamination.
                  Output is written next to this sample under <code>kraken/{krakenModal.sample}/</code> and
                  also appears in the Kraken ID Parse app.
                </div>
              </div>

              {/* Mode choice — full identification vs Kraken/Krona only */}
              <div className="kraken-mode-choice" style={{ display: "flex", flexDirection: "column", gap: 8, margin: "12px 0" }}>
                <label className={`kraken-mode-card ${krakenModal.mode === "full" ? "selected" : ""}`}
                       style={{ display: "flex", gap: 10, alignItems: "flex-start", padding: "10px 12px", border: "1px solid var(--border)", borderRadius: 10, cursor: krakenModal.running ? "not-allowed" : "pointer", background: krakenModal.mode === "full" ? "var(--panel-2)" : "transparent" }}>
                  <input type="radio" name="krakenMode" checked={krakenModal.mode === "full"} disabled={krakenModal.running}
                         onChange={() => setKrakenModal((m) => ({ ...m, mode: "full" }))} style={{ marginTop: 3 }} />
                  <div>
                    <div style={{ fontWeight: 700 }}>Full identification</div>
                    <div className="muted" style={{ fontSize: 12 }}>Kraken2 classify → parse target reads → assemble → BLAST. Best for confirming species. Needs a target taxon.</div>
                  </div>
                </label>
                <label className={`kraken-mode-card ${krakenModal.mode === "parse_only" ? "selected" : ""}`}
                       style={{ display: "flex", gap: 10, alignItems: "flex-start", padding: "10px 12px", border: "1px solid var(--border)", borderRadius: 10, cursor: krakenModal.running ? "not-allowed" : "pointer", background: krakenModal.mode === "parse_only" ? "var(--panel-2)" : "transparent" }}>
                  <input type="radio" name="krakenMode" checked={krakenModal.mode === "parse_only"} disabled={krakenModal.running}
                         onChange={() => setKrakenModal((m) => ({ ...m, mode: "parse_only" }))} style={{ marginTop: 3 }} />
                  <div>
                    <div style={{ fontWeight: 700 }}>Parse reads only (skip BLAST)</div>
                    <div className="muted" style={{ fontSize: 12 }}>Kraken2 classify → extract the target taxon's reads, then stop. Skips assembly and BLAST. The parsed reads are auto-imported into this project's inputs for re-running through vSNP. Needs a target taxon.</div>
                  </div>
                </label>
                <label className={`kraken-mode-card ${krakenModal.mode === "kraken_only" ? "selected" : ""}`}
                       style={{ display: "flex", gap: 10, alignItems: "flex-start", padding: "10px 12px", border: "1px solid var(--border)", borderRadius: 10, cursor: krakenModal.running ? "not-allowed" : "pointer", background: krakenModal.mode === "kraken_only" ? "var(--panel-2)" : "transparent" }}>
                  <input type="radio" name="krakenMode" checked={krakenModal.mode === "kraken_only"} disabled={krakenModal.running}
                         onChange={() => setKrakenModal((m) => ({ ...m, mode: "kraken_only" }))} style={{ marginTop: 3 }} />
                  <div>
                    <div style={{ fontWeight: 700 }}>Kraken + Krona only</div>
                    <div className="muted" style={{ fontSize: 12 }}>Quick classification + interactive Krona chart. Skips read parsing, assembly and BLAST. No target taxon needed.</div>
                  </div>
                </label>
              </div>

              {/* Kraken2 database — what this run will use, switched for just
                  this run, and added to from here (the same list the Kraken ID
                  Parse app shows). */}
              <div style={{ marginBottom: 8 }}>
                <label className="label">Kraken2 database</label>
                <KrakenDbPicker
                  store={krakenDbs}
                  value={krakenDbChosen}
                  onChange={(path) => setKrakenModal((m) => ({ ...m, db: path }))}
                  disabled={krakenModal.running}
                  browse={(start, pick) => openPathBrowser(start, pick, "Select a Kraken2 database folder")}
                />
              </div>

              {/* BLAST database — only a full identification run reaches the
                  BLAST step, so it is shown only for that mode. The list is the one
                  the Kraken ID Parse tool's Settings manages. */}
              {krakenModal.mode === "full" ? (
                <div style={{ marginBottom: 8 }}>
                  <label className="label">BLAST database</label>
                  <select
                    value={krakenModal.blastDb || krakenBlastDbInfo.current}
                    disabled={krakenModal.running}
                    onChange={(e) => setKrakenModal((m) => ({ ...m, blastDb: e.target.value }))}
                  >
                    {krakenBlastDbInfo.databases.map((p) => (
                      <option key={p} value={p}>
                        {p}{p === krakenBlastDbInfo.current ? "  (current)" : ""}
                        {p === "nt" ? "  — NCBI remote" : ""}
                      </option>
                    ))}
                  </select>
                  <div className="muted" style={{ fontSize: 11, marginTop: 3 }}>
                    Used by the identification BLAST at the end of the run. Add databases in the
                    Kraken ID Parse app's Settings; they appear here.
                  </div>
                </div>
              ) : null}

              {krakenModal.mode === "full" || krakenModal.mode === "parse_only" ? (
                <div style={{ marginBottom: 8 }}>
                  <label className="label">Target name</label>
                  <TargetNamePicker
                    value={krakenModal.taxon}
                    onChange={(name) => setKrakenModal((m) => ({ ...m, taxon: name }))}
                    disabled={krakenModal.running}
                    project={krakenModal.project}
                    store={krakenTargets}
                  />
                </div>
              ) : null}

              {krakenModal.log.length > 0 || krakenModal.running ? (
                <><div style={{ display: "flex", justifyContent: "flex-end", marginTop: 8 }}>
                  <CopyLogButton text={() => krakenModal.log.join("\n")} />
                </div>
                <div className="log" ref={krakenLogRef} style={{ maxHeight: "32vh", overflow: "auto", marginTop: 8 }}>
                  {krakenModal.log.length === 0 ? (
                    <span className="log-placeholder">Starting… <Elapsed since={krakenModal.startedAt} /></span>
                  ) : (
                    krakenModal.log.map((line, i) => (
                      <div key={i} className={line.startsWith("ERROR") ? "log-line error" : "log-line"}>{line}</div>
                    ))
                  )}
                </div></>
              ) : null}

              {krakenModal.running ? (
                <div className="note" style={{ marginTop: 8 }}>
                  This runs in the background — you can close this window and keep working.
                  Results (incl. parsed-read FASTQs) appear under the sample in the Projects list when done.
                </div>
              ) : null}
              {krakenModal.status === "succeeded" ? (
                <div className="note" style={{ marginTop: 8 }}>
                  {krakenModal.mode === "kraken_only"
                    ? <>Open <b>Files</b> on this sample's row in Step 1 (it now shows <b>✓ Kraken</b>) to open
                       the Krona graph. There is one Krona button for each Kraken database the sample was run against,
                       named for the database.</>
                    : <>The cleaned reads were <strong>added to this project</strong> as a new sample
                       (listed under <b>Ready to run</b> in Inputs). To align them: in <b>Step 1</b>, click{" "}
                       <b>Grab ready-to-run samples</b>, then <b>Run</b>. Samples already Complete are
                       skipped, so only the new one is aligned. The Krona graph is under <b>Files</b> on
                       this sample's row in Step 1, named for its Kraken database; expand the sample in the
                       Projects list for the other outputs.</>}
                </div>
              ) : null}

              <div className="modal-actions" style={{ marginTop: 12 }}>
                {krakenModal.status === "succeeded" ? <span className="muted" style={{ marginRight: "auto", color: "var(--success)" }}>✓ Finished</span> : null}
                {krakenModal.status === "failed" ? <span className="muted" style={{ marginRight: "auto", color: "var(--danger)" }}>Run failed — see log above.</span> : null}
                {krakenModal.status === "cancelled" ? <span className="muted" style={{ marginRight: "auto" }}>■ Stopped</span> : null}
                <button
                  onClick={runKrakenForSample}
                  disabled={krakenModal.running || krakenDbs.find(krakenDbChosen)?.status !== "ok" || ((krakenModal.mode === "full" || krakenModal.mode === "parse_only") && !krakenModal.taxon.trim())}
                >
                  {krakenModal.running ? (<>Running… <Elapsed since={krakenModal.startedAt} /></>) : krakenModal.status === "idle" ? "▶ Run" : "Run again"}
                </button>
                {krakenModal.running ? (
                  <button className="danger" onClick={stopKrakenRun} disabled={krakenModal.stopping || !krakenModal.jobId}
                          title="End this Kraken run and everything it started">
                    {krakenModal.stopping ? (<>Stopping… <Elapsed since={krakenModal.stopping} /></>) : "■ Stop"}
                  </button>
                ) : null}
                <button className="ghost" onClick={closeKrakenModal}>
                  {krakenModal.running ? "Run in background" : "Close"}
                </button>
              </div>
            </div>
          </div>
        ) : null}

        {editVcfOpen ? (
          <div className="modal-backdrop">
            <div className="modal">
              <h3>Edit VCF</h3>
              <div className="note">
                Editing sample: <strong>{editVcfSample}</strong>
                {editVcfProject || selectedProject ? (
                  <span> (Project: {editVcfProject || selectedProject})</span>
                ) : null}
              </div>
              <label className="label">Locus (contig:pos)</label>
              <input
                placeholder="MTBC0:123456"
                value={editVcfLocus}
                onChange={(e) => setEditVcfLocus(e.target.value)}
              />
              <div className="inline-fields">
                <button className="ghost" onClick={fetchCurrentVcfCall}>Fetch current</button>
                {editVcfCurrent ? (
                  <span className="muted">
                    Current: {editVcfCurrent.ref} → {editVcfCurrent.alt}
                  </span>
                ) : null}
              </div>
              <label className="label">Correct ALT</label>
              <input
                placeholder="A/C/G/T/N"
                value={editVcfAlt}
                onChange={(e) => setEditVcfAlt(e.target.value.toUpperCase())}
              />
              <label className="label">Reason</label>
              <select value={editVcfReason} onChange={(e) => setEditVcfReason(e.target.value)}>
                <option value="">Select reason</option>
                <option value="low_support">Low support in IGV</option>
                <option value="mixed_signal">Mixed signal</option>
                <option value="mapping_issue">Mapping issue</option>
                <option value="contamination">Contamination/mixture</option>
                <option value="other">Other</option>
              </select>
              <label className="label">Note (optional)</label>
              <input
                placeholder="Reason for edit"
                value={editVcfNote}
                onChange={(e) => setEditVcfNote(e.target.value)}
              />
              <label style={{display:"flex", gap:"0.5em", alignItems:"flex-start", marginTop:"0.6em", fontSize:"0.9em"}}>
                <input type="checkbox" checked={editVcfPassFilters}
                       onChange={(e) => setEditVcfPassFilters(e.target.checked)}
                       style={{marginTop:"0.2em"}} />
                <span>
                  <strong>Make Step 2 accept this call.</strong> Step 2 filters a SNP on
                  <code> QUAL</code> (&gt;150), <code>MQ</code> (≥56) and <code>AC</code> (=2) and
                  ignores everything else, so a heterozygous or low-quality record keeps coming out
                  as N, an ambiguity code or the reference base whatever you set the ALT to. With
                  this on, any of those three the record fails is set to a documented value
                  (<code>QUAL=999</code> — the same number vsnp3 itself writes for an asserted
                  quality — <code>MQ=60</code>, <code>AC=2</code> with <code>GT=1/1</code>), the
                  record is flagged <code>CURATED</code>, and the measured numbers are kept in the
                  file header and the log. Gates the record already passes are left as measured.
                </span>
              </label>
              <details style={{marginTop:"0.6em", fontSize:"0.82em"}}>
                <summary style={{cursor:"pointer"}}>What this changes, exactly</summary>
                <div className="muted" style={{marginTop:"0.3em"}}>
                  <p style={{marginTop:0}}>
                    <strong>The ALT allele of this one record, a <code>CURATED</code> flag in its
                    INFO column, and — with the box above ticked — whichever of QUAL, MQ, AC
                    (plus AN and GT alongside AC) fail Step 2’s thresholds.</strong> FILTER,
                    <code> DP</code>, <code>AD</code> and every other field are copied through
                    unchanged: they are what the aligner and caller measured, and nothing here can
                    measure them again.
                  </p>
                  <p>
                    <code>AD</code> in particular still counts reads for the <em>original</em> allele.
                    That is deliberate — it is the evidence you reviewed — and the header line
                    written for this edit records the original QUAL, MQ, AC and GT beside the new
                    ones, so nobody reading the file later can mistake a curated value for a
                    measured one.
                  </p>
                  <p style={{marginBottom:0}}>
                    Nothing is written over your original VCF. The edit goes to a separate
                    <code> vcf_edits/</code> copy beside the sample, is appended to
                    <code> &lt;sample&gt;_patchlog.jsonl</code>, and is stamped into the patched
                    file’s own VCF header — so it stays visible after it is copied into{" "}
                    <strong>{vcfsFolderName || "vcf_database"}</strong>. Every later Step 2 Run uses the
                    edited copy.
                  </p>
                </div>
              </details>
              <div className="modal-actions">
                <button className="ghost" onClick={() => setEditVcfOpen(false)}>Cancel</button>
                <button onClick={submitEditVcf}>Apply</button>
              </div>
            </div>
          </div>
        ) : null}

        <div className="row-header">
          <h2>Step 2</h2>
          <button className="ghost" onClick={() => setShowRowStep2(!showRowStep2)}>
            {showRowStep2 ? "Hide" : "Show"}
          </button>
        </div>

        {showRowStep2 ? (
          <div className="row-grid row-grid-split">
          <section className={paneClass("panel run-panel", "step2")}>
            <div className="pane-head">
              <h2>Step 2</h2>
              {paneExpand("step2", "the Step 2 pane")}
            </div>
            <div className="block">
              <p className="muted" style={{marginTop:0, marginBottom:"0.5em", fontSize:"0.85em"}}>
                Step 2 compares a set of VCFs to build the SNP matrix and tree. Tick the sources that go
                into the comparison, then Run.
              </p>
              <div className="mode-toggle">
                {fmdvOn ? (
                  <button
                    className={step2Mode === "vp1" ? "active" : ""}
                    onClick={() => setStep2Mode("vp1")}
                    title="Serotype, topotype and lineage by VP1, and the VP1 tree: the first question for an FMDV sample."
                  >
                    VP1
                  </button>
                ) : null}
                <button
                  className={step2Mode === "build" ? "active" : ""}
                  onClick={() => setStep2Mode("build")}
                >
                  {fmdvOn ? "Genome SNPs: this project" : "Compare this project"}
                </button>
                <button
                  className={step2Mode === "list" ? "active" : ""}
                  onClick={() => setStep2Mode("list")}
                >
                  {fmdvOn ? "Genome SNPs: list" : "Compare a list of samples"}
                </button>
              </div>
              <p className="muted" style={{marginTop:"0.5em", marginBottom:0, fontSize:"0.8em"}}>
                {step2Mode === "vp1"
                  // Said in terms of the question, not the method. The old
                  // line ("Each sample's VP1 consensus typed against the
                  // GenBank VP1 sets, and a VP1 tree per serotype with the
                  // panel and context genomes") used "typed", "panel" and
                  // "context" as terms of art, and read as though a sample
                  // were being used as a reference (Ames HPC, 2026-11-20).
                  ? "Start here: what each sample is — its serotype, topotype and lineage — and where it sits among published FMDV strains. Each sample's VP1 gene is compared against thousands of published VP1 sequences; the closest matches name the strain and go into a family tree with it. No reference is chosen and nothing is mapped: this works across serotypes. Genome SNPs, on the next tab, is the finer comparison for samples already known to share one lineage."
                  : step2Mode === "build"
                  ? (fmdvOn
                      // Why the whole genome, when FMDV typing is done on VP1:
                      // VP1 names the strain, the rest of the genome separates
                      // samples the strain name cannot (Tod, 2026-12-23 — "it
                      // sounded like all the SNPs are in the VP1").
                      ? "This project's own samples compared on one lineage reference, at every position of the genome — not VP1 alone. VP1 is where serotype, topotype and lineage are defined, and is the comparable unit across laboratories, but differences are spread over the whole genome, and it is those that separate samples of one lineage from each other. Add any reference database you want them compared against."
                      : "The normal path: this project's own samples, plus any reference database you want them compared against.")
                  : `Paste sample names to compare just those samples out of this project — optionally alongside the reference databases ticked on the ${fmdvOn ? "Genome SNPs: this project" : "Compare this project"} tab.`}
              </p>
            </div>

            {step2Mode === "vp1" ? (
              <FmdvVp1Panel
                apiBase={API_BASE}
                project={selectedProject}
                fmdvInfo={fmdvInfo}
                disabled={step1Busy}
                onInfo={setFmdvInfo}
                onTreeDone={() => refreshStep2Results()}
                onLogJob={(id) => setJobId(id)}
                step1Done={step1Status.filter((s) => s.status === "complete").length}
                treeBuilding={vp1Runs.some((r) => r.state === "running")}
              />
            ) : step2Mode === "build" ? (
              <div className="block">
                {fmdvOn ? (
                  <div className="step2-src" title="In FMDV mode each sample was mapped to its own lineage reference. A comparison is made on one reference at a time; Run collects only that reference's VCFs and refuses a mixed set.">
                    <div className="step2-src-head">
                      <span className="step2-src-num">0</span>
                      Compare on reference
                    </div>
                    <select
                      value={fmdvInfo?.step2_reference || ""}
                      disabled={step2Running}
                      onChange={async (e) => {
                        const v = e.target.value;
                        setReference(v);
                        // Box 2 filters the reference databases by
                        // importReference, which outside FMDV mode comes from
                        // the project's single reference. An FMDV project has
                        // none, so without this the databases box stays on
                        // "not set - select a reference in the Projects panel"
                        // however the comparison reference is chosen, and the
                        // ticking below happens where the user cannot see it.
                        setImportReference(v);
                        // The comparison is this reference's samples: untick
                        // the rest in the build list (persisted, so the
                        // Reference check and Run read the same selection).
                        const byRef = refLock.samples_by_reference || {};
                        const onRef = new Set(byRef[v] || []);
                        const others = Object.entries(byRef).filter(([r]) => r !== v).flatMap(([, ss]) => ss);
                        if (v) {
                          setStep2BuildExcludedMany(others, true);
                          setStep2BuildExcludedMany([...onRef], false);
                          setTimeout(() => loadStep2ReferenceAudit(), 1200);
                          // Box 2: of the databases built on this reference,
                          // tick the one named for its serotype (SAT1 for a
                          // SAT1-I comparison) and untick the rest, FMDV_all
                          // included: across serotypes only the recombining
                          // half of the genome aligns, so that tree says
                          // nothing about serotype (docs/FMDV_MODE.md).
                          const sero = v.split("-")[0].toUpperCase();
                          for (const f of vcfDbFolders.filter((f) => (f.reference || "") === v)) {
                            const name = (f.path || "").split("/").filter(Boolean).pop() || "";
                            const want = name.toUpperCase() === sero;
                            if ((f.enabled !== false) !== want) await toggleVcfDbFolder(f.path);
                          }
                        }
                        await setFmdvMode(true, undefined);
                        try {
                          const res = await fetch(`${API_BASE}/api/projects/${selectedProject}/fmdv`, {
                            method: "POST", headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ step2_reference: v }),
                          });
                          if (res.ok) setFmdvInfo(await res.json());
                          else setStep2SetupMsg(`Comparison reference: ${(await res.text()).slice(0, 300)}`);
                        } catch (err) { setStep2SetupMsg(`Comparison reference: ${err.message || err}`); }
                      }}
                    >
                      <option value="">Choose the lineage reference to compare on…</option>
                      {Object.entries(refLock.samples_by_reference || {}).sort().map(([r, ss]) => (
                        <option key={r} value={r}>{r} ({ss.length} sample{ss.length === 1 ? "" : "s"})</option>
                      ))}
                    </select>
                    <div className="step2-src-hint">
                      Samples mapped to other lineage references stay in Step 1 and are left out of this
                      comparison. Run Step 2 once per reference you want a tree and SNP matrix for.
                    </div>
                    <FmdvRefFiles
                      apiBase={API_BASE}
                      reference={fmdvInfo?.step2_reference || ""}
                      known={references.some((r) => r.name === (fmdvInfo?.step2_reference || ""))}
                      refreshKey={refEditorFiles}
                      onEdit={() => openRefEditorOn(fmdvInfo?.step2_reference || "")}
                    />
                  </div>
                ) : null}
                <div className="step2-src">
                  <div className="step2-src-head">
                    <span className="step2-src-num">1</span>
                    This project's samples
                  </div>
                  <label className="checkbox step2-src-row">
                    <input
                      type="checkbox"
                      checked={step2UseVcfDb}
                      onChange={(e) => setStep2UseVcfDb(e.target.checked)}
                    />
                    <span style={{flex:1}} title={vcfsFolderPath}>
                      <strong>{vcfsFolderName || "vcf_database"}</strong>
                      <span className="muted" style={{marginLeft:"6px"}}>
                        ({step2ProjectSamplesInSet.length} of this project's {step1Status.length} Step 1 sample{step1Status.length === 1 ? "" : "s"} collected)
                      </span>
                    </span>
                    <span className="step2-src-tag">this project</span>
                  </label>
                  <div className="step2-src-hint">
                    Every Step 1 sample that finishes is copied into this project's{" "}
                    <strong>{vcfsFolderName || "vcf_database"}</strong> folder, which is what Step 2 reads, and
                    <strong> Run</strong> adds any that are missing before it starts. Anything you excluded in
                    Step 1 Results is left out of the comparison automatically. Leave this ticked unless you
                    want to compare the reference databases on their own.
                  </div>
                  {renamedNote}
                </div>

                <div className="step2-src">
                  <div className="step2-src-head">
                    <span className="step2-src-num">2</span>
                    Reference databases to compare against
                    <span className="muted" style={{fontWeight:400, marginLeft:"6px"}}>(optional)</span>
                    <span
                      className="help-icon"
                      style={{marginLeft:"6px"}}
                      data-tooltip="A curated folder of *_zc.vcf / *_zc.vcf.gz files for one reference — e.g. a minimum tree or a representative panel. Shared databases are managed on the server; add your own under More options. Ticking one adds its VCFs to the comparison; unticking one leaves its samples out, even once Run has copied them in. Run copies in a ticked database's VCFs before it starts."
                    >
                      ?
                    </span>
                  </div>
                  <div className="step2-src-row" style={{gap:"0.5rem"}}>
                    <span className="muted" style={{fontSize:"0.85em"}}>Reference:</span>
                    {importReference ? (
                      <span
                        style={{
                          padding: "2px 8px",
                          borderRadius: "10px",
                          background: "var(--badge-success-bg)",
                          color: "var(--badge-success-fg)",
                          fontWeight: 600,
                          fontSize: "0.85em",
                        }}
                      >
                        {importReference}
                      </span>
                    ) : (
                      <span className="muted" style={{fontSize:"0.85em"}}>
                        {fmdvOn
                          ? "not chosen yet — choose the lineage in box 0 above"
                          : "not set yet — Step 1 records it (choose it under Reference in Step 1)"}
                      </span>
                    )}
                  </div>
                  {!importReference ? (
                    <div className="step2-src-hint">
                      {fmdvOn
                        ? "Nothing to choose here yet. This project's samples sit on several lineage references; "
                          + "pick the one this run compares on in box 0 above, and the reference databases built on "
                          + "that lineage are listed here."
                        : "This project has no reference yet. Choose one under Reference in Step 1 and run Step 1; "
                          + "the databases for that reference are listed here once it is recorded."}
                    </div>
                  ) : !step2AvailablePanels.length ? (
                    <div className="step2-src-hint">
                      No reference databases are configured for {importReference} yet — Step 2 will compare this
                      project's samples on their own. Add a folder of VCFs under <em>More options</em> below if
                      you have one.
                    </div>
                  ) : (
                    <>
                      {step2AvailablePanels.map((folder, i) => {
                        const isShared = folder.scope === "shared";
                        const lname = (folder.name || "").toLowerCase();
                        const isSynthetic = lname.includes("synthetic") || lname.includes("from_assembly");
                        const n = folder.samples.length || folder.sample_count || 0;
                        return (
                          <label className="checkbox step2-src-row" key={folder.path || i}>
                            <input
                              type="checkbox"
                              checked={folder.enabled}
                              onChange={() => toggleVcfDbFolder(folder.path)}
                              title={isShared ? "Shared lab database — the tick is yours alone" : "Include this folder"}
                            />
                            <span
                              title={folder.path}
                              style={{flex:1, overflow:"hidden", textOverflow:"ellipsis", whiteSpace:"nowrap", opacity: folder.enabled ? 1 : 0.55}}
                            >
                              <strong>{folder.name || (folder.path || "").split("/").pop() || folder.path}</strong>
                              <span className="muted" style={{marginLeft:"6px"}}>({n} sample{n === 1 ? "" : "s"})</span>
                              {isSynthetic ? <span className="muted" style={{marginLeft:"6px", fontStyle:"italic"}}>[from-assembly]</span> : null}
                            </span>
                            {isShared ? (
                              <span className="step2-src-tag" title="Shared lab database — managed on the server; the tick is per-user">
                                shared
                              </span>
                            ) : (
                              <button
                                className="chip-remove"
                                onClick={(e) => { e.preventDefault(); removeVcfDbFolder(folder.path); }}
                                title="Remove this folder from your list"
                              >
                                x
                              </button>
                            )}
                          </label>
                        );
                      })}
                      <div className="step2-src-hint">
                        A ticked database is added to the comparison, so your samples are placed against a known
                        panel.
                      </div>
                    </>
                  )}
                  <details className="step2-advanced">
                    <summary>More options — add your own folder, copy / link, duplicate handling</summary>
                    <div style={{display:"flex", flexDirection:"column", gap:"4px", marginTop:"6px"}}>
                      <div style={{display:"flex", gap:"4px", alignItems:"center"}}>
                        {canPickPath ? (
                          <button
                            className="ghost action"
                            style={{fontSize:"12px"}}
                            disabled={!importReference}
                            title={importReference ? "Browse for a VCF folder" : "Set the project reference first"}
                            onClick={async () => {
                              const picked = await window.vsnp.selectPath({
                                kind: "folder",
                                title: "Select VCF database folder"
                              });
                              if (picked) {
                                await addVcfDbFolder(picked, importReference);
                              }
                            }}
                          >
                            Browse
                          </button>
                        ) : null}
                        <input
                          type="text"
                          value={manualVcfFolderPath}
                          onChange={(e) => setManualVcfFolderPath(e.target.value)}
                          disabled={!importReference}
                          placeholder={importReference ? `/path/to/VCFs (will tag as ${importReference})` : "Set the project reference first"}
                          title="To find a path: In Finder, right-click a folder → Get Info → copy 'Where' path, then add the folder name"
                          style={{flex:1, fontSize:"12px"}}
                          onKeyDown={(e) => {
                            if (e.key === "Enter" && manualVcfFolderPath.trim() && importReference) {
                              addVcfDbFolder(manualVcfFolderPath.trim(), importReference);
                              setManualVcfFolderPath("");
                            }
                          }}
                        />
                        <button
                          className="ghost action"
                          onClick={() => {
                            if (manualVcfFolderPath.trim() && importReference) {
                              addVcfDbFolder(manualVcfFolderPath.trim(), importReference);
                              setManualVcfFolderPath("");
                            }
                          }}
                          disabled={!manualVcfFolderPath.trim() || !importReference}
                        >
                          Add
                        </button>
                      </div>
                      <div className="muted" style={{fontSize:"11px"}}>
                        {canPickPath
                          ? "Browse for a folder, or type a path and click Add — it then appears as a tickable database above"
                          : "Tip: In Finder, right-click folder → Get Info → copy the path from \"Where\". The folder then appears as a tickable database above."}
                      </div>
                    </div>
                    <label className="checkbox" style={{marginTop:"8px"}}>
                      <input
                        type="checkbox"
                        checked={importPrefixDupes}
                        onChange={(e) => setImportPrefixDupes(e.target.checked)}
                      />
                      Prefix duplicates with source folder name
                    </label>
                    <label className="checkbox">
                      <input
                        type="checkbox"
                        checked={importDedupe}
                        onChange={(e) => setImportDedupe(e.target.checked)}
                      />
                      Deduplicate identical sample IDs (keep newest)
                    </label>
                    <label className="checkbox">
                      <input
                        type="checkbox"
                        checked={importFuzzyMatch}
                        onChange={(e) => setImportFuzzyMatch(e.target.checked)}
                      />
                      Allow fuzzy reference match (mtbc0_v1 ≈ mtbc0_v1.1) (TEMP)
                    </label>
                    <label className="checkbox">
                      <input
                        type="checkbox"
                        checked={importAllowMismatch}
                        onChange={(e) => setImportAllowMismatch(e.target.checked)}
                      />
                      Allow reference mismatches (not recommended)
                    </label>
                    <div className="row" style={{marginTop:"6px"}}>
                      <select value={importAction} onChange={(e) => setImportAction(e.target.value)}>
                        <option value="copy">Copy files</option>
                        <option value="link">Link files</option>
                      </select>
                      <select value={importConflict} onChange={(e) => setImportConflict(e.target.value)}>
                        <option value="skip">Skip conflicts</option>
                        <option value="rename">Rename conflicts</option>
                        <option value="overwrite">Overwrite conflicts</option>
                      </select>
                    </div>
                    <div className="row">
                      <button className="ghost action" onClick={step2Clear} disabled={!selectedProject || !settingsReady} title="Empty this project's Step 2 comparison set (step2/vcf_database). The Step 1 VCFs themselves are untouched.">Clear comparison set</button>
                      <button
                        className="ghost action"
                        onClick={() => copyPathToClipboard(`${settings.projects_root}/${selectedProject}/step2/vcf_database`, "vcf_database path")}
                        disabled={!selectedProject}
                        title="Copy the absolute server path to clipboard — paste into the OOD Files app or scp"
                      >
                        Copy vcf_database path
                      </button>
                    </div>
                  </details>
                </div>

                <div className="step2-src">
                  <div className="step2-callout" style={{marginTop:0}}>
                    <p><strong>What the tick boxes do — and what they don&apos;t do.</strong></p>
                    <p>
                      <strong>They decide what the next Run compares.</strong> Nothing more. A sample excluded in
                      Step 1 Results, or ticked out in the list below, is left out the same way.
                    </p>
                    <p>
                      <strong>Run only ever adds files.</strong> The{" "}
                      <strong>{vcfsFolderName || "vcf_database"}</strong> folder is a permanent, growing
                      collection of this project&apos;s VCFs: Step 1 adds each sample as it finishes, and Run
                      copies in whatever else is missing (the ticked reference databases) before it starts.
                      Nothing is ever deleted from it.
                    </p>
                    <p>
                      <strong>So unticking a source deletes nothing.</strong> Its VCFs stay in the folder — they
                      are simply skipped by the next Run. Tick it again and they are back in the comparison. The
                      one exception is <em>Clear comparison set</em> under More options, which really does empty
                      the folder.
                    </p>
                  </div>
                  {step2Composition.length > 0 && (
                    <div
                      className="note"
                      title="Where the comparison-set VCFs come from. Each VCF is counted once, under the first database (in order) whose panel contains it; whatever no panel claims is this project's own vcf_database samples. Counts sum to the comparison total. Read again whenever the set changes."
                    >
                      Comparison set by source:
                      {step2Composition.map((c, i) => (
                        <span key={c.name}>
                          {i > 0 ? " | " : " "}
                          <strong>{c.name}</strong>: {c.count}
                        </span>
                      ))}
                      {step2DupDbs > 0 ? (
                        <span
                          className="muted"
                          title="Comparison samples carried by two or more of the ticked reference databases. Each is included once, under the first database that claims it — which is why a database's count above can be smaller than the number of VCFs it holds."
                        >
                          {" "}· shared between databases: <strong>{step2DupDbs}</strong>
                        </span>
                      ) : null}
                      {step2DupProject > 0 ? (
                        <span
                          className="muted"
                          title="Comparison samples that are both a reference-database accession and a sample this project ran through Step 1. They are counted under the database above, so this project's own bucket can read 0 even though its samples are all in the comparison."
                        >
                          {" "}· also in this project's Step 1: <strong>{step2DupProject}</strong>
                        </span>
                      ) : null}
                    </div>
                  )}
                  {step2RunSelection.noSourceTicked ? (
                    <div className="note warning" style={{fontSize:"0.82em"}}>
                      <strong>Nothing is ticked, so this run would compare nothing.</strong> Every one of the{" "}
                      {step2SetSamples.length} VCFs in <strong>{vcfsFolderName || "vcf_database"}</strong> is left out.
                      Tick this project's samples in box 1 and/or a reference database in box 2. The files are not
                      deleted — an untick only decides what the next Run compares.
                    </div>
                  ) : step2RunSelection.leaveOut.length > 0 ? (
                    <div className="note warning" style={{fontSize:"0.82em"}}>
                      <strong>This run will skip {step2RunSelection.leaveOut.length} sample
                      {step2RunSelection.leaveOut.length === 1 ? "" : "s"}.</strong> {step2RunSelection.leaveOut.length === 1 ? "It is" : "They are"} in{" "}
                      <strong>{vcfsFolderName || "vcf_database"}</strong>, but the source {step2RunSelection.leaveOut.length === 1 ? "it came" : "they came"} from is
                      unticked above, so {step2RunSelection.leaveOut.length === 1 ? "it is" : "they are"} left out of the comparison and
                      {step2RunSelection.leaveOut.length === 1 ? " is" : " are"} hidden from the sample list below. The files are not deleted —
                      tick the source again to include {step2RunSelection.leaveOut.length === 1 ? "it" : "them"}.
                    </div>
                  ) : null}
                  {/* VCFs no tick box can reach. They are compared whatever the
                      ticks say, so the pane has to name them: they were the whole
                      of a run that looked like it had picked 185 samples at random. */}
                  {!step2RunSelection.noSourceTicked && step2UnclaimedInSelection.length > 0 ? (
                    <div className={step2UnclaimedInRun.length > 0 ? "note warning" : "note"} style={{fontSize:"0.82em"}}>
                      {step2UnclaimedInRun.length > 0 ? (
                        <>
                          <strong>{step2UnclaimedInRun.length} VCF{step2UnclaimedInRun.length === 1 ? "" : "s"} in{" "}
                          {vcfsFolderName || "vcf_database"} {step2UnclaimedInRun.length === 1 ? "has" : "have"} no Step 1 folder
                          in this project.</strong>{" "}
                          {step2UnclaimedInRun.length === 1 ? "It was" : "They were"} copied or imported in earlier — no folder of
                          {step2UnclaimedInRun.length === 1 ? " its" : " their"} name is under step1/ — and no reference database set
                          up for this reference holds {step2UnclaimedInRun.length === 1 ? "it" : "them"}, so no tick box above can
                          drop {step2UnclaimedInRun.length === 1 ? "it" : "them"} and{" "}
                          {step2UnclaimedInRun.length === 1 ? "it is" : "they are"} included regardless. To leave{" "}
                          {step2UnclaimedInRun.length === 1 ? "it" : "them"} out, tick{" "}
                          {step2UnclaimedInRun.length === 1 ? "it" : "them"} in the list here (they are marked{" "}
                          <em>no Step 1 folder</em> in the sample list too), or use <em>Compare a list of samples</em>, which
                          compares only what you name.
                        </>
                      ) : (
                        <>
                          <strong>The {step2UnclaimedInSelection.length} VCF{step2UnclaimedInSelection.length === 1 ? "" : "s"} in{" "}
                          {vcfsFolderName || "vcf_database"} with no Step 1 folder in this project{" "}
                          {step2UnclaimedInSelection.length === 1 ? "is" : "are all"} excluded from this run.</strong>
                        </>
                      )}
                      <Step2UnclaimedList
                        samples={step2UnclaimedRows}
                        tiers={{
                          blocklist: step2Blocked,
                          step1Excluded: step2QcExcluded,
                          buildExcluded: step2BuildExcluded,
                          panelAccessions: step2PanelAccessions,
                        }}
                        where={step2BlockedWhere}
                        sources={step2BlocklistSources}
                        refName={projectReference || reference}
                        refDir={step2BlocklistRefDir}
                        meta={projectNameDisplay}
                        dbFolderName={vcfsFolderName || "vcf_database"}
                        groupsByFile={sampleGroupsByFile}
                        groupsNote={`None at QUAL > ${s2QualThreshold}, MQ ≥ ${s2MqThreshold}${s2NoFilters ? ", filters off" : ""}.`}
                        onToggle={toggleStep2BuildExcluded}
                        onSetMany={setStep2BuildExcludedMany}
                        ready={step2TicksReady}
                        onCopy={copyText}
                        activeGroup={vcfSourceOpen ? vcfSourceFilter.trim() : ""}
                        onGroup={showStep2Group}
                      />
                    </div>
                  ) : null}
                </div>
              </div>
            ) : (
              <div className="block">
                <div className="step2-src">
                  <div className="step2-src-head">
                    <span className="step2-src-num">1</span>
                    Paste the samples to compare
                    <span
                      className="help-icon"
                      style={{marginLeft:"6px"}}
                      data-tooltip="One name per line; spaces and commas also separate names. A line starting with # is ignored, a tab-delimited spreadsheet paste uses the first column, and a pasted file name (…_zc.vcf.gz) is accepted. Sample names and the reference-metadata names a SNP table shows both work — paste either. Only samples in this project that have been collected into vcf_database can match."
                    >
                      ?
                    </span>
                  </div>
                  <textarea
                    rows={6}
                    value={step2ListText}
                    onChange={(e) => setStep2ListText(e.target.value)}
                    placeholder={"ERR036186\nERR036186_Malawi_human_L2\nSRR1723693"}
                    spellCheck={false}
                    style={{width:"100%", boxSizing:"border-box", fontFamily:"monospace", fontSize:"0.85em"}}
                  />
                  <div className="step2-callout">
                    <p>
                      <strong>How a name is matched: only the part left of the first underscore counts.</strong>
                    </p>
                    <p>
                      That leading part — the accession or lab ID — is the whole of what gets compared. Everything
                      after the first underscore is treated as a label (host, country, lineage,{" "}
                      <code>parsed_reads</code>) and is ignored, on your list <em>and</em> on the project's sample
                      names. All three of these mean the sample <code>ERR036186</code>:
                    </p>
                    <table>
                      <tbody>
                        <tr><td className="mono">ERR036186</td><td className="muted">the ID on its own</td></tr>
                        <tr><td className="mono">ERR036186_parsed_reads</td><td className="muted">ID + a pipeline suffix</td></tr>
                        <tr><td className="mono">ERR036186_Malawi_human_L2</td><td className="muted">ID + a descriptive label</td></tr>
                      </tbody>
                    </table>
                    <p>
                      <strong>What you need:</strong> one name per line, and the part before the first underscore
                      spelled correctly (at least 4 characters). The rest of the line does not matter. An ID with
                      no underscore at all (a dashed lab ID such as <code>13-1941-6-S4-L001</code>) has to be
                      given in full, or as a leading piece of it (<code>13-1941</code>).
                    </p>
                    <p>
                      <strong>Names copied out of a SNP table work too.</strong> Step 2 writes that first column
                      through the reference’s <code>*_metadata.xlsx</code>, so a sample this project ran as{" "}
                      <code>EPI-ISL-19152935</code> appears there as{" "}
                      <code>GISAID-19152935_FAV-0863-5_Razorbill_2022_CAN-NL</code> — two names with nothing in
                      common to compare. The same metadata file is read back here, so you can paste either
                      spelling, or a mixture, and box 3 says how many were matched that way.
                    </p>
                    <p>
                      <strong>Watch for this:</strong> if two samples share a leading ID — say the same accession
                      sequenced twice — one pasted name matches <em>both</em>, and both are included. Box 3 lists
                      every case of that as “matched more than one sample”. Read it before you press Run.
                    </p>
                    <p>
                      Only samples that are in <strong>this project</strong> and in{" "}
                      <strong>{vcfsFolderName || "vcf_database"}</strong> can match: Step 1 adds each sample there
                      as it finishes. Names that match nothing are listed in box 3 and ignored. Nothing is added to or
                      removed from the folder; the samples you don't list are simply left out of this run.
                    </p>
                  </div>
                </div>

                <div className="step2-src">
                  <div className="step2-src-head">
                    <span className="step2-src-num">2</span>
                    Compare them against a reference database?
                    <span className="muted" style={{fontWeight:400, marginLeft:"6px"}}>(optional)</span>
                  </div>
                  <label className="checkbox step2-src-row">
                    <input
                      type="checkbox"
                      checked={step2ListIncludeDbs}
                      onChange={(e) => setStep2ListIncludeDbs(e.target.checked)}
                    />
                    <span style={{flex:1}}>
                      Also include the reference databases ticked on the {fmdvOn ? "Genome SNPs: this project" : "Compare this project"} tab
                      <span className="muted" style={{marginLeft:"6px"}}>
                        ({step2AvailablePanels.filter((p) => p.enabled).map((p) => p.name).join(", ") || "none ticked"})
                      </span>
                    </span>
                  </label>
                  <div className="step2-src-hint">
                    Leave this off to compare your listed samples on their own. Turn it on to place them in a
                    known panel — the same databases, ticked in box 2 of the{" "}
                    {fmdvOn ? "Genome SNPs: this project" : "Compare this project"} tab. Run copies them in first.
                  </div>
                </div>

                <div className="step2-src">
                  <div className="step2-src-head">
                    <span className="step2-src-num">3</span>
                    What this will run
                  </div>
                  {!step2ListText.trim() ? (
                    <div className="step2-src-hint">Paste some sample names above to see what will be compared.</div>
                  ) : (
                    <>
                      {/* step2ComparisonSamples, never keep.size: keep counts what
                          the list matched, before the exclusion tiers have had their
                          say, so this box and the note beside Run were two different
                          numbers for the same run on the same screen. */}
                      <div className="note">
                        <strong>{step2ComparisonSamples.length}</strong> sample
                        {step2ComparisonSamples.length === 1 ? "" : "s"} will be compared
                        {" — "}{step2RunSelection.fromList} matched from your list
                        {step2ListIncludeDbs ? ` + ${step2RunSelection.fromDbs} added by the ticked databases` : ""}
                        {step2RunSelection.keep.size - step2ComparisonSamples.length > 0
                          ? ` · ${step2RunSelection.keep.size - step2ComparisonSamples.length} of them excluded`
                          : ""}
                        {step2RunSelection.leaveOut.length
                          ? ` · ${step2RunSelection.leaveOut.length} other sample${step2RunSelection.leaveOut.length === 1 ? "" : "s"} in vcf_database left out of this run`
                          : ""}
                      </div>
                      {step2ListResolution.viaMetadata ? (
                        <div className="note" style={{fontSize:"0.82em"}}>
                          <strong>{step2ListResolution.viaMetadata} name
                          {step2ListResolution.viaMetadata === 1 ? "" : "s"} matched through the reference
                          metadata</strong> — they are written the way a SNP table writes them, and were
                          cross-referenced back to the sample names in this project.
                        </div>
                      ) : null}
                      {step2ListResolution.unmatched.length ? (
                        <div className="note warning" style={{fontSize:"0.82em"}}>
                          <strong>{step2ListResolution.unmatched.length} name
                          {step2ListResolution.unmatched.length === 1 ? "" : "s"} matched nothing</strong> in this
                          project and {step2ListResolution.unmatched.length === 1 ? "was" : "were"} ignored:{" "}
                          <span style={{fontFamily:"monospace"}}>
                            {step2ListResolution.unmatched.slice(0, 20).join(", ")}
                            {step2ListResolution.unmatched.length > 20 ? ` … (+${step2ListResolution.unmatched.length - 20})` : ""}
                          </span>
                          {step2NameSource && !step2NameSource.file ? (
                            <div style={{marginTop:"3px"}}>
                              Reference <strong>{step2NameSource.reference || "?"}</strong> has no
                              {" "}<code>*_metadata.xlsx</code>, so names written the way a SNP table writes
                              them cannot be cross-referenced back to samples. Add one in the Reference Editor.
                            </div>
                          ) : null}
                        </div>
                      ) : null}
                      {step2ListResolution.ambiguous.length ? (
                        <div className="note warning" style={{fontSize:"0.82em"}}>
                          <strong>{step2ListResolution.ambiguous.length} name
                          {step2ListResolution.ambiguous.length === 1 ? "" : "s"} matched more than one sample</strong>
                          {" "}— they share a leading ID, and <strong>every match is included</strong>. Check these
                          are all wanted before you Run:
                          <div style={{fontFamily:"monospace", marginTop:"3px"}}>
                            {step2ListResolution.ambiguous.slice(0, 8).map((a) => (
                              <div key={a.token}>{a.token} → {a.matches.join(", ")}</div>
                            ))}
                            {step2ListResolution.ambiguous.length > 8
                              ? <div className="muted">… and {step2ListResolution.ambiguous.length - 8} more</div>
                              : null}
                          </div>
                        </div>
                      ) : null}
                      {step2ListResolution.rows.length ? (
                        <details style={{marginTop:"4px"}}>
                          <summary style={{cursor:"pointer", fontSize:"0.85em"}}>
                            Show the {step2ListResolution.rows.length} matched name
                            {step2ListResolution.rows.length === 1 ? "" : "s"}
                          </summary>
                          <div style={{maxHeight:"220px", overflowY:"auto", fontSize:"0.8em", fontFamily:"monospace", marginTop:"4px"}}>
                            {step2ListResolution.rows.map((r) => (
                              <div key={r.token} style={{padding:"1px 0"}}>
                                {r.token}
                                <span className="muted"> → </span>
                                {r.matches.join(", ")}
                                {r.via ? (
                                  <span className="muted" style={{fontFamily:"sans-serif", fontStyle:"italic"}}>
                                    {" (via reference metadata)"}
                                  </span>
                                ) : r.tier > 1 ? (
                                  <span className="muted" style={{fontFamily:"sans-serif", fontStyle:"italic"}}>
                                    {r.tier === 2 ? " (same leading ID)" : " (leading piece of the name)"}
                                  </span>
                                ) : null}
                              </div>
                            ))}
                          </div>
                        </details>
                      ) : null}
                    </>
                  )}
                  <div className="step2-src-hint">
                    Then press <strong>Run</strong>. The list decides what <em>this run</em> compares and nothing
                    else: <strong>{vcfsFolderName || "vcf_database"}</strong> is not changed, and the samples left
                    out are not deleted.
                  </div>
                </div>
              </div>
            )}

            {step2Mode !== "vp1" ? (<>
            <div className="block">
                {importCollisions && importCollisions.samples.length > 0 ? (
                  // Two very different pieces of news share this shape. "A database's
                  // copy disagrees with the call already in the set" is worth knowing
                  // but needs nothing done — it is not painted as a warning. "A
                  // database's copy is standing in for this project's own Step 1
                  // result" is the one to act on, and only that turns the box yellow.
                  <div
                    className={importCollisions.dbWins.length > 0 ? "note warning" : "note"}
                    style={{marginBottom:"6px"}}
                  >
                    <strong>
                      {importCollisions.samples.length} sample
                      {importCollisions.samples.length === 1 ? "" : "s"} arrived under a name already in{" "}
                      <code>{vcfsFolderName || "vcf_database"}</code> with <em>different variant calls</em>.
                    </strong>{" "}
                    Copying in never overwrites, so the copy that was already there is the one being compared and the
                    new one was skipped. (Same accession, same calls, different header — the usual case — is not
                    counted here.){" "}
                    {importCollisions.samples.slice(0, 10).join(", ")}
                    {importCollisions.samples.length > 10 ? `, +${importCollisions.samples.length - 10} more` : ""}.
                    {importCollisions.dbWins.length > 0 ? (
                      <div style={{marginTop:"4px"}}>
                        <strong>{importCollisions.dbWins.length} of these</strong>{" "}
                        {importCollisions.dbWins.length === 1 ? "is" : "are"} a reference database's VCF standing
                        in for this project's own Step 1 result:{" "}
                        {importCollisions.dbWins.slice(0, 10).join(", ")}
                        {importCollisions.dbWins.length > 10 ? `, +${importCollisions.dbWins.length - 10} more` : ""}.
                        {" "}To compare your own call instead, delete that sample's VCF from{" "}
                        {vcfsFolderName || "vcf_database"} and Run again.
                      </div>
                    ) : (
                      <div style={{marginTop:"4px"}} className="muted">
                        The calls being compared are the ones already in the folder — for a sample this project
                        ran itself, that is its own Step 1 result. Nothing to do.
                      </div>
                    )}
                    {importCollisions.report ? (
                      <div style={{marginTop:"4px"}}>
                        <button className="ghost action" onClick={() => viewInline(importCollisions.report)}>
                          View collision report
                        </button>
                      </div>
                    ) : null}
                  </div>
                ) : null}
                {importMismatchReport ? (
                  <button
                    className="ghost action"
                    onClick={() => viewInline(importMismatchReport)}
                  >
                    View mismatch report
                  </button>
                ) : null}
                {importStatus ? <div className="note">{importStatus}</div> : null}
                {(vcfSourceSamples.length > 0 || step2LoadPending.includes("samples") || step2LoadFailed.samples
                  || (step2Load && step2Load.done.samples)) && (
                  <div style={{marginTop:"6px"}} ref={step2ListRef}>
                    {vcfSourceSamples.length === 0 ? (
                      // The first look at a big set: nothing to browse until
                      // the listing lands, so say that it is coming. (A Refresh of
                      // an empty folder says so on its own button.)
                      step2LoadPending.includes("samples") && !step2RereadBusy ? (
                        <div className="muted" style={{fontSize:"0.85em"}}>
                          Reading the samples in {vcfsFolderName || "vcf_database"}…{" "}
                          <Elapsed since={step2Load ? step2Load.since : undefined} />
                        </div>
                      ) : step2LoadFailed.samples ? null : (
                        // An empty folder is when someone copies VCFs in by
                        // hand, so it is named, with the way to look again.
                        <div className="s2-list-title">
                          <span>No VCF files in {vcfsFolderName || "vcf_database"} yet</span>
                          {step2RefreshButton}
                        </div>
                      )
                    ) : (
                    <div className="s2-list-title">
                      <span>
                      {(() => {
                        // Files, the unit the folder holds and Run stages: one
                        // row per file. The first number is everything in the
                        // folder; the second, shown once anything is held back
                        // (Step 1 Results, a tick here, the remove list, an
                        // unticked source), is the files the next Run compares.
                        const total = vcfSourceSamples.length;
                        const compared = new Set(step2ComparisonSamples);
                        const toRun = vcfSourceSamples.filter((r) => compared.has(r.sample)).length;
                        const nDbs = step2AvailablePanels.filter((p) => p.enabled).length;
                        return (
                          <>
                            {total.toLocaleString()} VCF file{total === 1 ? "" : "s"} in {vcfsFolderName || "vcf_database"}
                            {toRun !== total ? (
                              <span className="s2-list-torun">
                                {" "}· {toRun.toLocaleString()} will be run
                              </span>
                            ) : null}
                            {step2PendingDbAdds > 0 ? (
                              <span className="s2-list-more">
                                {" "}· and {step2PendingDbAdds.toLocaleString()} more that Run copies in from the ticked
                                reference database{nDbs === 1 ? "" : "s"} first
                              </span>
                            ) : null}
                          </>
                        );
                      })()}
                      </span>
                      {step2RefreshButton}
                    </div>
                    )}
                    {vcfSourceSamples.length === 0 && (step2LoadFailed.samples || step2RereadLine) ? (
                      <div className="s2-list-status">{step2ListStatusLines}</div>
                    ) : null}
                    {vcfSourceOpen && vcfSourceSamples.length > 0 && (() => {
                      const dbName = vcfsFolderName || "vcf_database";
                      const refName = projectReference || reference || "this reference";
                      const q = vcfSourceFilter.trim().toLowerCase();
                      const matching = q
                        ? vcfSourceSamples.filter(s => nameMatches(s.sample, q) || s.filename.toLowerCase().includes(q)
                            || groupMatches(s.filename, q))
                        : vcfSourceSamples;
                      // Untick a source and its VCFs leave the run, so they leave this
                      // list too — showing them unmarked reads as "still included".
                      // The files are untouched; the toggle brings them back struck through.
                      const inRun = vcfSourceShowLeftOut
                        ? matching
                        : matching.filter(s => !step2LeftOutSet.has(s.sample));
                      const listedTotal = vcfSourceShowLeftOut
                        ? vcfSourceSamples.length
                        : vcfSourceSamples.length - step2LeftOutSet.size;
                      // Why a sample is held back, under the one reason that decides
                      // it, in the order a run applies them: the remove list (nothing
                      // here overrides it), then Step 1 Results, then a tick here.
                      const reasonOf = (s) => {
                        if (step2LeftOutSet.has(s.sample)) return "";
                        if (step2Blocked[s.sample]) return "remove";
                        if (step2QcExcluded[s.sample] && !step2PanelAccessions[s.sample]) return "step1";
                        if (step2BuildExcluded[s.sample]) return "ticked";
                        return "";
                      };
                      const held = { remove: new Set(), step1: new Set(), ticked: new Set() };
                      inRun.forEach((s) => { const r = reasonOf(s); if (r) held[r].add(s.sample); });
                      const only = vcfSourceOnly === "compared"
                        ? (step2ComparedShown ? "compared" : "")
                        : (vcfSourceOnly && held[vcfSourceOnly] ? vcfSourceOnly : "");
                      const filtered = only === "compared"
                        ? inRun.filter((s) => step2ComparedShown.has(s.sample))
                        : only ? inRun.filter((s) => reasonOf(s) === only) : inRun;
                      const narrowed = Boolean(q || only);
                      // The run's own total. No one search shows it: a tick stays
                      // with its sample from one search to the next, so a run can
                      // be picked over several.
                      const runCounting = step2RunLoadKeys.some((k) => step2LoadPending.includes(k));
                      const runUnread = step2RunLoadKeys.filter((k) => step2LoadFailed[k]);
                      const runKnown = !runCounting && runUnread.length === 0;
                      const comparedN = step2ComparisonSamples.length;
                      // Every sample the run compares, whichever search picked it,
                      // so the search is cleared; one typed after that looks
                      // within them.
                      const toggleCompared = () => {
                        if (only === "compared") {
                          setVcfSourceOnly("");
                          setStep2ComparedShown(null);
                          return;
                        }
                        setVcfSourceFilter("");
                        setStep2ComparedShown(new Set(step2ComparisonSamples));
                        setVcfSourceOnly("compared");
                      };
                      // What the two bulk buttons would tick or untick: the shown
                      // rows whose box can change (not the remove list, not Step 1
                      // Results, not a source left unticked).
                      const toggleable = [...new Set(filtered
                        .filter(s => !step2LeftOutSet.has(s.sample) && !step2Blocked[s.sample]
                          && !(step2QcExcluded[s.sample] && !step2PanelAccessions[s.sample]))
                        .map(s => s.sample))];
                      const toExclude = toggleable.filter(n => !step2BuildExcluded[n]);
                      const toInclude = toggleable.filter(n => step2BuildExcluded[n]);
                      const fmt = (n) => n.toLocaleString();
                      const HELD_LABEL = { remove: "on the remove list", step1: "excluded in Step 1", ticked: "ticked here" };
                      const HELD_COLOR = { remove: "var(--warning, #8a6d3b)", step1: "var(--danger, #a94442)", ticked: "var(--danger, #a94442)" };
                      // The hard filters, by count, so "Include all" plainly leaves them out.
                      const stay = [
                        held.remove.size ? `the ${fmt(held.remove.size)} on the remove list` : "",
                        held.step1.size ? `the ${fmt(held.step1.size)} excluded in Step 1` : "",
                      ].filter(Boolean);

                      // --- What the list knows about itself, one line each ---
                      const namesSrc = projectNameSource && projectNameSource.project === selectedProject ? projectNameSource : null;
                      const loaded = (k) => Boolean(step2Load && step2Load.done && step2Load.done[k]
                        && !step2LoadPending.includes(k) && !step2LoadFailed[k]);
                      const namesKnown = Boolean(namesSrc) && loaded("names");
                      const setNames = [...new Set(vcfSourceSamples.map((s) => s.sample))];
                      const named = namesKnown ? setNames.filter((n) => projectNameDisplay[n]).length : 0;
                      const metaFile = namesSrc ? String(namesSrc.file || "").split("/").pop() : "";
                      const removeKnown = loaded("remove");
                      const blockedInSet = setNames.filter((n) => step2Blocked[n]).length;
                      const listedNames = Object.keys(step2Blocklist).length;
                      const unmatchedNames = listedNames - step2BlockResolved.matched.size;
                      const removeFiles = step2BlocklistSources.map((x) => x.path);

                      const renderRow = (s) => {
                        const lockedByBlocklist = !!step2Blocked[s.sample];
                        const blockWhy = lockedByBlocklist
                          ? blockReason(s.sample, step2BlockedWhere, step2BlocklistSources)
                          : null;
                        const inPanel = !!step2PanelAccessions[s.sample];
                        // A reference-panel accession overrides a Step 1 exclusion (it's an
                        // external panel VCF, not a Step 1 sample). Blocklist still wins.
                        const qcExcludedRaw = !!step2QcExcluded[s.sample];
                        const keptByPanel = qcExcludedRaw && inPanel && !lockedByBlocklist;
                        const effectiveQc = qcExcludedRaw && !inPanel;
                        const locked = lockedByBlocklist || effectiveQc; // tier A/B — not toggleable here
                        const isExcluded = !!step2BuildExcluded[s.sample] || locked;
                        // Only visible when the user asked to see what this run drops.
                        const leftOut = step2LeftOutSet.has(s.sample);
                        const struck = isExcluded || leftOut;
                        const metaLabel = projectNameDisplay[s.sample];
                        const rowGroups = sampleGroupsByFile ? sampleGroupsByFile[s.filename] : null;
                        // The manifest only knows "step1" vs "imported", so the
                        // badge used to read "ref db" for everything that was not
                        // a Step 1 sample — including hand-copied VCFs and Step 1
                        // samples whose folder was later removed. On a project
                        // with no reference database configured at all, a list of
                        // 185 rows every one of which claimed "ref db" was simply
                        // false. Only a sample a configured database actually
                        // holds gets that badge; the rest are "imported".
                        //
                        // "no Step 1 folder" is the warning's set exactly (unclaimedSamples):
                        // "imported" alone also covered a VCF imported under the name of
                        // one of this project's Step 1 samples, which box 1 does claim —
                        // so pointing people at "imported" to find the unclaimed ones
                        // pointed them at thousands of rows on a big set.
                        const inRefDb = s.source_type !== "step1" && step2PanelSampleSet.has(s.sample);
                        const origin = s.source_type === "step1"
                          ? "step1"
                          : (inRefDb ? "ref db" : (step2UnclaimedSet.has(s.sample) ? "no Step 1 folder" : "imported"));
                        const palette = origin === "step1"
                          ? {bg:"var(--accent-subtle, #dff0d8)", fg:"var(--accent-dark, #3c763d)"}
                          : origin === "ref db"
                            ? {bg:"var(--info-subtle, #d9edf7)", fg:"var(--info-dark, #31708f)"}
                            : origin === "no Step 1 folder"
                              ? {bg:"var(--badge-warning-bg, #fef3c7)", fg:"var(--badge-warning-fg, #92400e)"}
                              : {bg:"var(--panel-2, #f1ede6)", fg:"var(--muted, #6e7b82)"};
                        const originText = origin === "step1"
                          ? "Collected from this project's Step 1."
                          : origin === "ref db"
                            ? "Held by a reference database configured for this project's reference."
                            : origin === "no Step 1 folder"
                              ? `No folder named ${s.sample} under this project's step1/, and no reference database set up for this reference holds it: the VCF was copied or imported into ${dbName}. No tick box above can drop it; tick the box on the left to leave it out.`
                              : `Not recorded as collected from this project's Step 1 (imported, or copied into ${dbName} by hand), but it has the name of one of this project's Step 1 samples, so box 1 above decides whether it is compared.`;
                        const open = step2OpenRows.has(s.filename);
                        const src = String(s.source_path || "");
                        // Only the rows in view are drawn (VirtualRows), so a row may
                        // carry what it needs; the ▸ still shows on hover and on an
                        // open row only (styles.css).
                        const rowEl = (
                        <div
                          className={`sample-row${open ? " is-open" : ""}`}
                          onClick={(e) => {
                            // The checkbox and the chevron act for themselves; a
                            // drag that selected text is a selection, not a click.
                            if (e.target.closest("input, button, a")) return;
                            if (selectionWithin(e.currentTarget)) return;
                            toggleStep2Row(s.filename);
                          }}
                          style={{display:"flex", alignItems:"center", gap:"8px", padding:"2px 8px", borderBottom:"1px solid var(--border)", opacity: struck ? 0.55 : 1}}
                        >
                          <input
                            type="checkbox"
                            checked={isExcluded}
                            disabled={locked || leftOut || !step2TicksReady}
                            onChange={e => toggleStep2BuildExcluded(s.sample, e.target.checked)}
                            onKeyDown={e => { if (e.key === "Enter") { e.preventDefault(); toggleStep2Row(s.filename); } }}
                            title={leftOut
                              ? "Left out of this run — the source it came from is unticked above; tick that source to include it"
                              : !step2TicksReady && !locked
                              ? "Waiting for this list's saved ticks to load"
                              : lockedByBlocklist
                              ? "On the reference's remove_from_analysis list — click the row for the workbook and row"
                              : keptByPanel
                                ? "In an enabled reference panel — kept in Step 2 even though this accession was excluded in Step 1"
                                : (effectiveQc
                                  ? "Excluded in Step 1 Results — change it there to include in Step 2"
                                  : (isExcluded ? "Excluded from Step 2 — uncheck to include" : "Exclude this sample from Step 2"))}
                            style={{flexShrink:0, cursor: (locked || leftOut || !step2TicksReady) ? "not-allowed" : "pointer"}}
                          />
                          <span style={{flex:"1 1 auto", minWidth:0, overflow:"hidden", textOverflow:"ellipsis", whiteSpace:"nowrap"}}>
                            {/* Only the name is struck: a line through the reason
                                made the one thing that explains the row the
                                hardest part of it to read. */}
                            <span style={{textDecoration: struck ? "line-through" : "none"}}>{s.sample}</span>
                            {leftOut ? (
                              <span style={{color:"var(--warning, #8a6d3b)", fontFamily:"sans-serif", fontStyle:"italic"}}> — source unticked, not in this run</span>
                            ) : lockedByBlocklist ? (
                              <span style={{color:"var(--warning, #8a6d3b)", fontFamily:"sans-serif", fontStyle:"italic", fontWeight:600}}> — {removeListLabel(blockWhy)}</span>
                            ) : keptByPanel ? (
                              <span style={{color:"var(--success, #2e7d32)", fontFamily:"sans-serif", fontStyle:"italic"}}> — in reference panel (kept despite Step 1 exclusion)</span>
                            ) : effectiveQc ? (
                              <span style={{color:"var(--danger, #a94442)", fontFamily:"sans-serif", fontStyle:"italic"}}> — excluded in Step 1</span>
                            ) : null}
                            {s.ambiguous ? (
                              <span
                                title="Two files in vcf_database claim this sample. They hold different calls, so a run that compares this sample refuses rather than letting directory order choose. Delete or rename the one you do not want, or tick the sample to leave it out of this run."
                                style={{color:"var(--danger, #a94442)", fontFamily:"sans-serif", fontStyle:"italic", fontWeight:600}}
                              > — two files for this sample</span>
                            ) : null}
                            {metaLabel && metaLabel !== s.sample && (
                              <span style={{color:"var(--muted)", fontFamily:"sans-serif", fontStyle:"italic"}}> — {metaLabel}</span>
                            )}
                            {rowGroups && rowGroups.length ? (
                              <span style={{color:"var(--accent)", fontFamily:"sans-serif", fontWeight:600}}> · {rowGroups.join(", ")}</span>
                            ) : null}
                          </span>
                          <span
                            title={originText}
                            style={{
                              flexShrink:0,
                              fontSize:"0.8em",
                              padding:"0 4px",
                              borderRadius:"3px",
                              background: palette.bg,
                              color: palette.fg,
                            }}
                          >
                            {origin}
                          </span>
                        </div>
                        );
                        if (!open) return rowEl;
                        return (
                        <>
                          {rowEl}
                          <SampleDetail
                            sample={s.sample}
                            file={s.filename}
                            meta={metaLabel && metaLabel !== s.sample ? metaLabel : ""}
                            groups={sampleGroupsByFile ? (rowGroups || []) : null}
                            groupsNote={rowGroups
                              ? `None at QUAL > ${s2QualThreshold}, MQ ≥ ${s2MqThreshold}${s2NoFilters ? ", filters off" : ""}.`
                              : "Not read yet."}
                            run={runStatus({
                              leftOut, mode: step2Mode, blockWhy,
                              refName: projectReference || reference, refDir: step2BlocklistRefDir,
                              qcExcluded: effectiveQc, keptByPanel,
                              buildExcluded: !!step2BuildExcluded[s.sample],
                            })}
                            origin={originText}
                            source={src && !src.endsWith(`/${dbName}/${s.filename}`) ? src : ""}
                            activeGroup={vcfSourceFilter.trim()}
                            onGroup={(g) => setVcfSourceFilter((f) => (f.trim().toLowerCase() === g.toLowerCase() ? "" : g))}
                          />
                        </>
                        );
                      };

                      return (
                      <>
                      {step2ListExpandedShown ? (
                        <div className="s2-list-backdrop" onClick={() => setStep2ListExpanded(false)} />
                      ) : null}
                      <div
                        className={`s2-list-panel${step2ListExpandedShown ? " is-expanded" : ""}`}
                        role={step2ListExpandedShown ? "dialog" : undefined}
                        aria-modal={step2ListExpandedShown ? "true" : undefined}
                        aria-label={step2ListExpandedShown ? `Samples in ${dbName}` : undefined}
                      >
                        {step2ListExpandedShown ? (
                          <div className="s2-list-titlebar">
                            <strong>{fmt(listedTotal)} samples in {dbName}</strong>
                            {step2RefreshButton}
                            <span className="muted">Esc or Collapse returns to the page</span>
                          </div>
                        ) : null}
                        <div className="s2-list-head">
                          <div className="s2-list-filterrow">
                            <div className="s2-filter">
                              <input
                                ref={vcfSourceFilterRef}
                                type="text"
                                placeholder={sampleGroupsOn ? "Filter by name, metadata or group…" : "Filter by name or metadata…"}
                                value={vcfSourceFilter}
                                onChange={e => setVcfSourceFilter(e.target.value)}
                                // Esc empties the box first, the way a search field does;
                                // only an empty box lets it through to put the list back.
                                onKeyDown={(e) => {
                                  if (e.key === "Escape" && vcfSourceFilter) {
                                    e.preventDefault();
                                    e.stopPropagation();
                                    setVcfSourceFilter("");
                                  }
                                }}
                                style={{fontSize:"0.85em", padding:"3px 26px 3px 6px"}}
                              />
                              {vcfSourceFilter ? (
                                <button
                                  type="button"
                                  className="s2-filter-clear"
                                  aria-label="Clear the filter"
                                  title="Clear the filter (Esc)"
                                  onClick={() => {
                                    setVcfSourceFilter("");
                                    if (vcfSourceFilterRef.current) vcfSourceFilterRef.current.focus();
                                  }}
                                >
                                  ×
                                </button>
                              ) : null}
                            </div>
                            <button
                              type="button"
                              className="ghost action s2-expand"
                              aria-pressed={step2ListExpandedShown}
                              onClick={() => setStep2ListExpanded((x) => !x)}
                              title={step2ListExpandedShown
                                ? "Put the list back in its place on the page (Esc)"
                                : "Show this list over most of the window, for reading a big set; Esc puts it back"}
                            >
                              {step2ListExpandedShown ? <CollapseIcon /> : <ExpandIcon />}
                              {step2ListExpandedShown ? "Collapse" : "Expand"}
                            </button>
                          </div>
                          <div style={{display:"flex", flexWrap:"wrap", alignItems:"center", gap:"8px", marginTop:"4px", fontFamily:"sans-serif", fontSize:"0.8em"}}>
                            <label className="checkbox" style={{margin:0}}
                              title="The groups each sample will fall into, read from its VCF by vsnp3's rules and the defining-SNP workbook, at the thresholds under Step 2 Options. The filter then matches a group name too.">
                              <input
                                type="checkbox"
                                checked={sampleGroupsOn}
                                onChange={(e) => {
                                  const on = e.target.checked;
                                  setSampleGroupsOn(on);
                                  try { window.localStorage.setItem("vsnp_gui.step2.showGroups", on ? "1" : "0"); } catch { /* per-browser nicety only */ }
                                }}
                              />
                              Show groups
                            </label>
                            <span className="muted">{sampleGroupsStatus}</span>
                          </div>
                          {/* What is still on its way, with the standard counter.
                              The rows are on screen before the remove list and the
                              metadata names, and without this they looked final. */}
                          {step2ListStatusLines}
                          {namesKnown ? (
                            !namesSrc.file ? (
                              <div className="s2-list-fact">
                                No metadata workbook (<code>*meta*.xlsx</code>) in {refName}’s folder, so samples show
                                under their file names, as in vsnp3’s tables.
                              </div>
                            ) : named === 0 ? (
                              <div className="s2-list-fact is-warn">
                                <code>{metaFile}</code> ({fmt(namesSrc.rows)} row{namesSrc.rows === 1 ? "" : "s"}) names none of
                                these {fmt(setNames.length)} samples. vsnp3 looks each VCF’s file name up in its first column
                                (with or without <code>.vcf</code> and <code>_zc</code>), so its tables will show these under
                                their file names too.
                              </div>
                            ) : (
                              <div className="s2-list-fact">
                                Metadata names for {fmt(named)} of {fmt(setNames.length)} samples, from <code>{metaFile}</code>.
                              </div>
                            )
                          ) : null}
                          {removeKnown && blockedInSet === 0 ? (
                            removeFiles.length === 0 ? (
                              <div className="s2-list-fact">No remove_from_analysis list for {refName}, so it leaves nothing out.</div>
                            ) : (
                              <div className="s2-list-fact">
                                The remove_from_analysis list (<code style={{wordBreak:"break-all"}}>{removeFiles.join(", ")}</code>)
                                names {fmt(listedNames)} sample{listedNames === 1 ? "" : "s"}, and none of them is a VCF in this set,
                                so it leaves nothing out. vsnp3 matches a listed name to a VCF file named <code>NAME</code>,{" "}
                                <code>NAME.vcf</code> or <code>NAME_zc.vcf</code>.
                              </div>
                            )
                          ) : null}
                        </div>
                        {step2BlocklistIneffective.length ? (
                          <div className="note warning" style={{fontSize:"0.82em"}}>
                            <strong>{step2BlocklistIneffective.length} entr{step2BlocklistIneffective.length === 1 ? "y" : "ies"} in
                            the reference’s remove_from_analysis list {step2BlocklistIneffective.length === 1 ? "is" : "are"} written
                            as a metadata name and will remove nothing.</strong> vsnp3 matches VCF file names, so{" "}
                            {step2BlocklistIneffective.slice(0, 3).map((e) => (
                              <span key={e.name}><code>{e.name}</code> (file name <code>{e.stored}</code>) </span>
                            ))}
                            {step2BlocklistIneffective.length > 3 ? `and ${step2BlocklistIneffective.length - 3} more ` : ""}
                            stay in every run. Fix them in the Reference Editor (“Rewrite as file names”).
                          </div>
                        ) : null}
                        {/* Which workbook holds each struck-through sample back. The
                            second note is the answer to "blocked, but not in the
                            remove_from_analysis file": a copy of the list in another
                            folder of the reference's name, which vsnp3 never reads
                            and the Reference Editor never opens. */}
                        {step2BlockSummary.own.length > 0 ? (() => {
                          const n = step2BlockSummary.own.reduce((t, o) => t + o.names.length, 0);
                          return (
                            <div className="note" style={{fontSize:"0.82em"}}>
                              <strong>{n} sample{n === 1 ? " is" : "s are"} on the reference’s remove_from_analysis
                              list</strong>, so every Step 2 run against {refName} leaves {n === 1 ? "it" : "them"} out.{" "}
                              {step2BlockSummary.own.length === 1 ? "The list is " : "The lists are "}
                              {step2BlockSummary.own.map((o, i) => (
                                <span key={o.source.path}>
                                  {i > 0 ? " and " : ""}<code style={{wordBreak:"break-all"}}>{o.source.path}</code>
                                  {step2BlockSummary.own.length > 1 ? ` (${o.names.length})` : ""}
                                </span>
                              ))}
                              . {n === 1 ? "It is" : "Each one is"} struck through below with the row it is on; change
                              the list in the Reference Editor.
                              {unmatchedNames > 0
                                ? ` ${fmt(unmatchedNames)} other name${unmatchedNames === 1 ? "" : "s"} on it match${unmatchedNames === 1 ? "es" : ""} no VCF in this set.`
                                : ""}
                              {step2BlockSummary.own.length > 1
                                ? " vsnp3 stops with an error when a reference folder holds more than one remove list, so merge them into one."
                                : ""}
                            </div>
                          );
                        })() : null}
                        {step2BlockSummary.elsewhere.length > 0 ? (() => {
                          const n = step2BlockSummary.elsewhere.reduce((t, o) => t + o.names.length, 0);
                          return (
                            <div className="note warning" style={{fontSize:"0.82em"}}>
                              <strong>{n} sample{n === 1 ? " is" : "s are"} left out by a remove_from_analysis list
                              that is not the reference’s own.</strong>{" "}
                              {n === 1 ? "It is" : "They are"} listed in{" "}
                              {step2BlockSummary.elsewhere.map((o, i) => (
                                <span key={o.source.path}>
                                  {i > 0 ? " and " : ""}<code style={{wordBreak:"break-all"}}>{o.source.path}</code>
                                  {step2BlockSummary.elsewhere.length > 1 ? ` (${o.names.length})` : ""}
                                </span>
                              ))}
                              , in a second folder named {refName} in another reference location. vsnp3 reads only
                              the first folder of that name
                              {step2BlocklistRefDir ? <> (<code style={{wordBreak:"break-all"}}>{step2BlocklistRefDir}</code>)</> : null}
                              , which is the one the Reference Editor shows, so {n === 1 ? "this sample is" : "these samples are"} not
                              in the list you see there. This app still leaves out every name in every copy. To put{" "}
                              {n === 1 ? "it" : "them"} back, delete {n === 1 ? "its row" : "their rows"} or{" "}
                              {step2BlockSummary.elsewhere.length === 1 ? "that workbook" : "those workbooks"}
                              {n <= 8 ? <>: {step2BlockSummary.elsewhere.flatMap((o) => o.names).join(", ")}.</> : "."}
                            </div>
                          );
                        })() : null}
                        {/* Above the rows, not in them: in reach wherever the list is
                            scrolled to. */}
                        <div className="s2-list-bar">
                          <div style={{padding:"3px 8px", fontSize:"0.9em", fontFamily:"sans-serif", color:"var(--muted)", borderBottom:"1px solid var(--border)"}}>
                            {filtered.length === listedTotal
                              ? `${fmt(filtered.length)} samples`
                              : `${fmt(filtered.length)} of ${fmt(listedTotal)} samples`}
                            {/* Each reason a sample is held back, counted once under
                                the one that decides it; a count shows only those.
                                They count the whole search, so not beside the run's
                                own list, where none of them is shown. */}
                            {only !== "compared" && ["remove", "step1", "ticked"].map((k) => (held[k].size > 0 || only === k ? (
                              <span key={k}>
                                {" · "}
                                <button
                                  type="button"
                                  className="s2-count-link"
                                  aria-pressed={only === k}
                                  onClick={() => setVcfSourceOnly((o) => (o === k ? "" : k))}
                                  style={{color: HELD_COLOR[k]}}
                                  title={only === k
                                    ? "Show every sample again"
                                    : `Show only the ${fmt(held[k].size)} ${HELD_LABEL[k]}`}
                                >
                                  {fmt(held[k].size)} {HELD_LABEL[k]}
                                </button>
                                {only === k ? <span> (shown alone — click to show all)</span> : null}
                              </span>
                            ) : null))}
                            {/* Not a number until the lists that decide it are in: a
                                count made without the remove list read as final. */}
                            {(!narrowed || only === "compared") && (runCounting ? (
                              <span> · counting what will be compared…</span>
                            ) : runUnread.length ? (
                              <span> · not counted until {joinWords(runUnread.map((k) => STEP2_LOAD_LABELS[k]))} can be read</span>
                            ) : (
                              <span> · <strong>{fmt(comparedN)}</strong> will be compared</span>
                            ))}
                            {only !== "compared" && step2LeftOutSet.size > 0 && (
                              <span style={{color:"var(--warning, #8a6d3b)"}}>
                                {" · "}{step2LeftOutSet.size} not in this run{" "}
                                ({step2Mode === "list" ? "not on your list" : "source unticked"}){" — "}
                                <button
                                  type="button"
                                  onClick={() => setVcfSourceShowLeftOut(v => !v)}
                                  style={{background:"none", border:"none", padding:0, font:"inherit", color:"inherit", textDecoration:"underline", cursor:"pointer"}}
                                >
                                  {vcfSourceShowLeftOut ? "hide them" : "show them"}
                                </button>
                              </span>
                            )}
                          </div>
                          {/* Search, then act on everything found: exclude it, or
                              exclude everything and put back just what a search
                              finds. A tick is an exclusion, as on each row. */}
                          <div style={{display:"flex", flexWrap:"wrap", alignItems:"center", gap:"6px", padding:"4px 8px", borderBottom:"1px solid var(--border)", fontFamily:"sans-serif"}}>
                            <button type="button" className="ghost action" disabled={!toExclude.length || !step2TicksReady}
                              onClick={() => setStep2BuildExcludedMany(toExclude, true)}
                              title={narrowed ? "Tick every sample shown, leaving them all out of this run" : "Tick every sample, leaving them all out of this run; then filter and put back just the ones to compare"}>
                              {narrowed ? "Exclude all shown" : "Exclude all"} ({fmt(toExclude.length)})
                            </button>
                            <button type="button" className="ghost action" disabled={!toInclude.length || !step2TicksReady}
                              onClick={() => setStep2BuildExcludedMany(toInclude, false)}
                              title={narrowed ? "Untick every sample shown, putting them back in this run" : "Untick every sample ticked here, putting them all back in this run"}>
                              {narrowed ? "Include all shown" : "Include all"} ({fmt(toInclude.length)})
                            </button>
                            {/* The run as the ticks leave it, across every search:
                                the buttons' counts are only ever the one on screen. */}
                            <button type="button"
                              className={`ghost action${only === "compared" ? " active" : ""}`}
                              aria-pressed={only === "compared"}
                              disabled={only !== "compared" && (!runKnown || comparedN === 0)}
                              onClick={toggleCompared}
                              title={only === "compared"
                                ? "Show every sample in the list again"
                                : runCounting
                                  ? "Still reading what decides the run; the count comes when it is in"
                                  : runUnread.length
                                    ? `Not counted until ${joinWords(runUnread.map((k) => STEP2_LOAD_LABELS[k]))} can be read`
                                    : comparedN === 0
                                      ? "Nothing is left to compare: every sample is ticked, or held back above"
                                      : "List only the samples this run will compare, whichever search picked them"}>
                              {only === "compared"
                                ? "Show every sample"
                                : !runKnown
                                  ? "Show what this run compares"
                                  : comparedN === 0
                                    ? "Nothing to compare"
                                    : `Show the ${fmt(comparedN)} this run compares`}
                            </button>
                            <span style={{color:"var(--muted)", fontSize:"0.85em"}}>
                              {only === "compared" ? (
                                <>
                                  A sample ticked out here stays in view, struck through, until you show every sample.{" "}
                                </>
                              ) : (
                                <>
                                  {narrowed
                                    ? "These act on the samples shown. The rest keep their ticks, so a run can be picked over several searches."
                                    : "Filter first to act on just the samples it finds. Ticks stay from one search to the next."}{" "}
                                  {stay.length
                                    ? `${joinWords(stay).replace(/^t/, "T")} stay out whatever these do.`
                                    : "Samples on the remove list or excluded in Step 1 stay as they are."}{" "}
                                </>
                              )}
                              Click a sample to see all of it.
                            </span>
                          </div>
                        </div>
                        <VirtualRows
                          className="s2-list-rows"
                          style={step2ListExpandedShown ? undefined : {maxHeight:"320px"}}
                          items={filtered}
                          itemKey={(s) => s.filename}
                          isOpen={(s) => step2OpenRows.has(s.filename)}
                          renderItem={renderRow}
                          resetKey={`${q}|${only}|${vcfSourceShowLeftOut}`}
                          empty={(
                            <div style={{padding:"8px", color:"var(--muted)", fontFamily:"sans-serif"}}>
                              {only === "compared"
                                ? (q
                                  ? "None of the samples this run compares matches the filter."
                                  : "None of them is in the list now. Show every sample to pick again.")
                                : only
                                ? `None of the samples shown is ${HELD_LABEL[only]}.`
                                : matching.length > 0
                                  ? "Every sample here is left out of this run — its source is unticked above."
                                  : "No samples match"}
                            </div>
                          )}
                        />
                      </div>
                      </>
                      );
                    })()}
                  </div>
                )}
                {importProjectLock && selectedProject !== importProjectLock ? (
                  <div className="note error">
                    VCF set built for {importProjectLock}. Switch back to run Step 2 there.
                  </div>
                ) : null}
            </div>

            <details className="step2-options-panel">
              <summary style={{cursor:"pointer", fontWeight:500, fontSize:"0.9em"}}>Step 2 Options</summary>
              <div className="step2-options-grid">
                <div className="step2-options-col">
                  <label className="checkbox">
                    <input type="checkbox" checked={s2AllVcf} onChange={(e) => { s2AllVcfTouched.current = true; setS2AllVcf(e.target.checked); }} />
                    All VCF table (-a)
                  </label>
                  <label className="checkbox">
                    <input type="checkbox" checked={s2NoFilters} onChange={(e) => setS2NoFilters(e.target.checked)} />
                    No filters (-n)
                  </label>
                  <label className="checkbox">
                    <input type="checkbox" checked={s2FindNewFilters} onChange={(e) => setS2FindNewFilters(e.target.checked)} />
                    Find new filters (-i)
                  </label>
                  <label className="checkbox">
                    <input type="checkbox" checked={s2HashGroups} onChange={(e) => setS2HashGroups(e.target.checked)} />
                    Also run hashed (#) groups (-hash)
                    <span
                      className="help-icon"
                      data-tooltip={`In the reference's defining-SNP file (${projectReference || reference || "<reference>"}_define_filter.xlsx) a group can be held back by putting a # in front of its defining SNP position — e.g. #MTBC0:2096350. Those groups are skipped on a normal run: they are the provisional / under-review lineages, kept in the file but not analysed. Tick this and vsnp3 strips the # and runs them too, so you get a table and tree for every group in the file, held-back ones included. Nothing else about the run changes.`}
                    >
                      ?
                    </span>
                  </label>
                  <div className="option-hint">
                    Groups whose defining SNP is commented out with a <code>#</code> in the reference's
                    defining-SNP file are normally skipped (provisional / under-review lineages). Tick this to
                    analyse those groups as well.
                  </div>
                  <label className="checkbox">
                    <input type="checkbox" checked={s2ShowGroups} onChange={(e) => setS2ShowGroups(e.target.checked)} />
                    Show groups in table (--show_groups)
                  </label>
                  <label className="checkbox">
                    <input type="checkbox" checked={s2HtmlTree} onChange={(e) => setS2HtmlTree(e.target.checked)} />
                    HTML tree (-html_tree)
                  </label>
                  <label className="checkbox">
                    <input
                      type="checkbox"
                      checked={s2LabelStyle === "rich"}
                      onChange={(e) => setS2LabelStyle(e.target.checked ? "rich" : "short")}
                    />
                    Use rich labels for VCF refs (labeled trees)
                  </label>
                  <label className="checkbox">
                    <input type="checkbox" checked={s2Dp} onChange={(e) => setS2Dp(e.target.checked)} />
                    Avg depth in tables (-dp)
                  </label>
                </div>
                <div className="step2-options-col">
                  <label className="option-field">
                    <span>QUAL threshold (-w)</span>
                    <input type="number" value={s2QualThreshold} onChange={(e) => setS2QualThreshold(parseInt(e.target.value, 10) || 0)} style={{width:"5em"}} />
                    <span className="muted" style={{fontSize:"0.8em"}}>default: 150</span>
                  </label>
                  <label className="option-field">
                    <span>N threshold (-x)</span>
                    <input type="number" value={s2NThreshold} onChange={(e) => setS2NThreshold(parseInt(e.target.value, 10) || 0)} style={{width:"5em"}} />
                    <span className="muted" style={{fontSize:"0.8em"}}>default: 50</span>
                  </label>
                  <label className="option-field">
                    <span>MQ threshold (-y)</span>
                    <input type="number" value={s2MqThreshold} onChange={(e) => setS2MqThreshold(parseInt(e.target.value, 10) || 0)} style={{width:"5em"}} />
                    <span className="muted" style={{fontSize:"0.8em"}}>default: 56</span>
                  </label>
                  <label className="option-field">
                    <span>Density threshold</span>
                    <input type="number" value={s2DensityThreshold} placeholder="3" onChange={(e) => setS2DensityThreshold(e.target.value)} style={{width:"5em"}} />
                    <span className="muted" style={{fontSize:"0.8em"}}>default: 3</span>
                  </label>
                  <label className="option-field">
                    <span>Density window (bp)</span>
                    <input type="number" value={s2DensityWindow} placeholder="20" onChange={(e) => setS2DensityWindow(e.target.value)} style={{width:"5em"}} />
                    <span className="muted" style={{fontSize:"0.8em"}}>default: 20</span>
                  </label>
                  <label className="option-field"
                         title={"Off by default. With 0 replicates RAxML computes the best tree "
                                + "only, and the trees this run writes carry no support values — "
                                + "the tree viewer's Bootstrap control has nothing to show. Set "
                                + "100 to get them. The bootstrap is the slow part of Step 2: on "
                                + "a large group it can multiply the tree-building time several "
                                + "times over, so leave it off unless the support values are what "
                                + "you are after."}>
                    <span>Bootstrap (replicates)</span>
                    <input type="number" min="0" value={s2Bootstrap} placeholder="0" onChange={(e) => setS2Bootstrap(e.target.value)} style={{width:"5em"}} />
                    <span className="muted" style={{fontSize:"0.8em"}}>0 = off (no support values) · 100 typical · much slower</span>
                  </label>
                </div>
              </div>
            </details>

            {step2RefAudit
              && (step2RefAudit.mixed || step2RefAudit.error
                  || (step2RefAudit.unusable || []).length) ? (
              <div className="block">
                <h3 style={{ margin: "0 0 0.3rem" }}>Reference check</h3>
                {step2RefAudit.error ? (
                  <div className="note warning">
                    Could not check the comparison set's references: {step2RefAudit.error}.
                    Step 2 is not blocked by a check that could not run — but confirm the set is
                    single-reference before trusting the tree.
                    <div style={{ marginTop: "0.3rem" }}>
                      <button className="ghost small" onClick={loadStep2ReferenceAudit}>Re-check</button>
                    </div>
                  </div>
                ) : !step2RefAudit.project_reference && fmdvOn ? (
                  /* Not an error in FMDV mode, and not something the Projects
                     panel settles. Step 1 maps every sample to its nearest
                     lineage, so a project of many serotypes holds VCFs on many
                     references; in red, with "no way to tell which of them are
                     the wrong ones", that read as Step 1 having gone wrong. */
                  <div className="note">
                    <strong>Nothing is wrong here.</strong> This project's samples were called against{" "}
                    {(step2RefAudit.db_references || []).length} lineage references, which is what FMDV mode
                    does: Step 1 maps each sample to its nearest lineage. Whole-genome SNPs compare{" "}
                    <strong>one lineage at a time</strong>. Choose it in box 0, &ldquo;Compare on reference&rdquo;,
                    at the top of the <strong>Genome SNPs: this project</strong> tab; the samples on other references are
                    left out of that run, and you can run again for another lineage.
                    {(() => {
                      const rows = Object.entries(refLock.samples_by_reference || {})
                        .map(([r, ss]) => [r, ss.length]).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
                      if (!rows.length) return null;
                      return (
                        <details style={{ marginTop: "0.35rem" }}>
                          <summary>The {rows.length} references, and how many samples are on each</summary>
                          <div style={{ fontFamily: "monospace", fontSize: "0.85em", marginTop: "0.25rem" }}>
                            {rows.map(([r, n]) => <div key={r}>{String(n).padStart(3, " ")}{"  "}{r}</div>)}
                          </div>
                        </details>
                      );
                    })()}
                    <div className="muted" style={{ marginTop: "0.3rem", fontSize: "0.9em" }}>
                      For serotype and topotype across all of them, use the <strong>VP1</strong> tab: it needs no
                      reference to be chosen.
                    </div>
                    {/* The question this note leaves open, and the one the
                        screen was silent about: these samples belong together,
                        so how do they get into ONE matrix? Pinning the genome
                        in Step 1 is the answer, and the coverage cost is the
                        reason it is not the default (an FMD panel measured 18
                        December 2026: a serotype O isolate pinned to a SAT2
                        genome covered 52% of it, against 99% of its own
                        lineage). */}
                    <div className="muted" style={{ marginTop: "0.3rem", fontSize: "0.9em" }}>
                      To compare several of them in <strong>one</strong> whole-genome run, put them on one reference:
                      in Step 1 set <strong>Genome</strong> under the scope boxes, tick <strong>Force re-run</strong>,
                      and run Step 1 again — every sample then maps to that genome. Stay inside a serotype. Pinned to
                      another serotype's genome a sample covers about half of it instead of nearly all, and the matrix
                      is then mostly missing data.
                    </div>
                  </div>
                ) : !step2RefAudit.project_reference ? (
                  <div className="note error">
                    The comparison set holds VCFs called against{" "}
                    <strong>{(step2RefAudit.db_references || []).join(", ")}</strong>, and this project has no
                    reference recorded — so there is no way to tell which of them are the wrong ones. Run Step 1
                    with the reference chosen under Reference in Step 1 (that records it), then re-check.
                    <div style={{ marginTop: "0.3rem" }}>
                      <button className="ghost small" onClick={loadStep2ReferenceAudit}
                              disabled={step2RefAuditBusy}>
                        {step2RefAuditBusy ? "Re-checking…" : "Re-check"}
                      </button>
                    </div>
                  </div>
                ) : (
                  <>
                    {step2RefAudit.mixed && fmdvOn ? (
                      <div className="note">
                        Comparing on <strong>{step2RefAudit.project_reference}</strong>. The set also holds VCFs
                        called against other lineage references ({(step2RefAudit.db_references || [])
                          .filter((r) => r !== step2RefAudit.project_reference).length}); their samples are being
                        left out of this run, which is how FMDV mode compares. This clears by itself in a moment;
                        if it does not, press Re-check.
                        <div style={{ marginTop: "0.3rem" }}>
                          <button className="ghost small" onClick={loadStep2ReferenceAudit} disabled={step2RefAuditBusy}>
                            {step2RefAuditBusy ? "Re-checking…" : "Re-check"}
                          </button>
                        </div>
                      </div>
                    ) : step2RefAudit.mixed ? (
                      <div className="note error">
                        This project's reference is <strong>{step2RefAudit.project_reference}</strong>, but the
                        comparison set holds VCFs called against{" "}
                        <strong>{(step2RefAudit.db_references || [])
                          .filter((r) => r !== step2RefAudit.project_reference).join(", ")}</strong>.
                        SNP positions from different references are different coordinates, so a matrix built
                        across them is meaningless — Step 2 stays disabled until the set is single-reference.
                      </div>
                    ) : fmdvOn ? (
                      <div className="note">
                        Comparing on <strong>{step2RefAudit.project_reference}</strong>: Step 2 can run. Samples
                        on other lineage references are left out of this comparison, as FMDV mode intends. To
                        compare those, choose their reference in box 0 and run again.
                      </div>
                    ) : (
                      <div className="note">
                        The comparison set is single-reference (<strong>
                        {step2RefAudit.project_reference}</strong>) and Step 2 can run. The samples below are
                        left out of it and still need attention.
                      </div>
                    )}

                    {(step2RefAudit.recoverable || []).length ? (
                      <div className="note" style={{ marginTop: "0.4rem" }}>
                        <strong>{step2RefAudit.recoverable.length} sample
                        {step2RefAudit.recoverable.length === 1 ? "" : "s"} can be fixed in place.</strong>{" "}
                        {step2RefAudit.recoverable.length === 1 ? "It has" : "They have"} a run against{" "}
                        {step2RefAudit.project_reference} as well, so the wrong copy in the set can simply be
                        swapped for the right one. Nothing in step1 is touched and nothing has to be re-run.
                        <div style={{ marginTop: "0.35rem" }}>
                          <BusyButton
                            busyLabel="Re-collecting…"
                            onClick={() => fixStep2References(
                              "recollect", step2RefAudit.recoverable.map((d) => d.sample))}
                          >
                            Re-collect {step2RefAudit.recoverable.length} sample
                            {step2RefAudit.recoverable.length === 1 ? "" : "s"} from the{" "}
                            {step2RefAudit.project_reference} run
                          </BusyButton>
                        </div>
                        <details style={{ marginTop: "0.35rem" }}>
                          <summary>Show these {step2RefAudit.recoverable.length}</summary>
                          <textarea
                            readOnly
                            rows={Math.min(12, Math.max(3, step2RefAudit.recoverable.length))}
                            style={{ width: "100%", fontFamily: "monospace", fontSize: "0.8em" }}
                            value={step2RefAudit.recoverable.map((d) => d.sample).join("\n")}
                          />
                        </details>
                      </div>
                    ) : null}

                    {(step2RefAudit.unusable || []).length ? (fmdvOn ? (
                      /* FMDV mode: these are the other lineages' samples, not
                         samples that "must be re-run or removed from the
                         project". */
                      <details className="note" style={{ marginTop: "0.4rem" }}>
                        <summary>
                          {step2RefAudit.unusable.length} sample{step2RefAudit.unusable.length === 1 ? " is" : "s are"} on
                          other lineage references and left out of this run
                        </summary>
                        <textarea
                          readOnly
                          rows={Math.min(14, Math.max(3, step2RefAudit.unusable.length))}
                          style={{ width: "100%", fontFamily: "monospace", fontSize: "0.8em", marginTop: "0.3rem" }}
                          value={step2RefAudit.unusable.join("\n")}
                        />
                      </details>
                    ) : (
                      <div className="note warning" style={{ marginTop: "0.4rem" }}>
                        <strong>{step2RefAudit.unusable.length} sample
                        {step2RefAudit.unusable.length === 1 ? " has" : "s have"} no{" "}
                        {step2RefAudit.project_reference} run at all.</strong>{" "}
                        Nothing here can fix {step2RefAudit.unusable.length === 1 ? "it" : "them"}:{" "}
                        {step2RefAudit.unusable.length === 1 ? "it" : "they"} must be re-run against{" "}
                        {step2RefAudit.project_reference} or removed from the project. Run leaves
                        {step2RefAudit.unusable.length === 1 ? " it" : " them"} out of the comparison set from
                        now on, and this list stays here once{" "}
                        {step2RefAudit.unusable.length === 1 ? "its VCF has" : "their VCFs have"} been
                        dropped, so you keep the list of what still needs doing.
                        <textarea
                          readOnly
                          rows={Math.min(14, Math.max(3, step2RefAudit.unusable.length))}
                          style={{ width: "100%", fontFamily: "monospace", fontSize: "0.8em", marginTop: "0.3rem" }}
                          value={step2RefAudit.unusable.join("\n")}
                        />
                        <div style={{ display: "flex", gap: "0.4rem", marginTop: "0.35rem", flexWrap: "wrap" }}>
                          <button
                            className="ghost small"
                            onClick={() => copyText(step2RefAudit.unusable.join("\n"))}
                          >
                            Copy list
                          </button>
                          <BusyButton
                            className="ghost small"
                            busyLabel="Dismissing…"
                            title={"Dismisses these for good: they stop being reported here, and a later "
                                   + "Run will not bring them back. No VCF, sample or run is touched — "
                                   + "Run still keeps them out of the comparison set, because their "
                                   + "reference cannot be compared with the rest."}
                            onClick={() => fixStep2References("forget", step2RefAudit.unusable)}
                          >
                            Dismiss these {step2RefAudit.unusable.length}
                          </BusyButton>
                          {(step2RefAudit.removable || []).length ? (
                            <BusyButton
                              className="danger"
                              busyLabel="Dropping…"
                              title={"Deletes these VCFs from step2/vcf_database only. The samples, their "
                                     + "reads and their step1 alignment directories are left untouched."}
                              onClick={() => fixStep2References(
                                "drop", step2RefAudit.removable.map((d) => d.sample))}
                            >
                              Drop {step2RefAudit.removable.length} of these from the comparison set
                            </BusyButton>
                          ) : (
                            <span className="muted" style={{ fontSize: "0.85em", alignSelf: "center" }}>
                              None of them is in the comparison set — nothing to drop.
                            </span>
                          )}
                        </div>
                        {(step2RefAudit.removable || []).length ? (
                        <div className="muted" style={{ marginTop: "0.35rem", fontSize: "0.85em" }}>
                          Removing the Step 1 sample does <strong>not</strong> take its VCF out of the
                          comparison set on its own — the set deliberately keeps VCFs whose Step 1 source is
                          gone, which is how imported and historical runs survive. Drop
                          {step2RefAudit.removable.length === 1 ? " it" : " them"} here as well.
                        </div>
                        ) : null}
                      </div>
                    )) : null}

                    {(step2RefAudit.orphans || []).length ? (
                      <div className="note warning" style={{ marginTop: "0.4rem" }}>
                        <strong>{step2RefAudit.orphans.length} wrong-reference VCF
                        {step2RefAudit.orphans.length === 1 ? "" : "s"} with no Step 1 source.</strong>{" "}
                        Imported or historical{" "}
                        {step2RefAudit.orphans.length === 1 ? "copy" : "copies"} — there is no run here to
                        swap in, so dropping {step2RefAudit.orphans.length === 1 ? "it" : "them"} is the only
                        option.
                        <textarea
                          readOnly
                          rows={Math.min(10, Math.max(3, step2RefAudit.orphans.length))}
                          style={{ width: "100%", fontFamily: "monospace", fontSize: "0.8em", marginTop: "0.3rem" }}
                          value={step2RefAudit.orphans.map((d) => d.sample).join("\n")}
                        />
                        <div style={{ marginTop: "0.35rem" }}>
                          <BusyButton
                            className="danger"
                            busyLabel="Dropping…"
                            onClick={() => fixStep2References(
                              "drop", step2RefAudit.orphans.map((d) => d.sample))}
                          >
                            Drop {step2RefAudit.orphans.length} orphaned VCF
                            {step2RefAudit.orphans.length === 1 ? "" : "s"}
                          </BusyButton>
                        </div>
                      </div>
                    ) : null}

                    {(step2RefAudit.ignored || []).length ? (
                      <div className="muted" style={{ marginTop: "0.4rem", fontSize: "0.85em" }}>
                        {step2RefAudit.ignored.length} sample
                        {step2RefAudit.ignored.length === 1 ? "" : "s"} dismissed from this list.
                        {" "}Still kept out of the comparison set — dismissing changed what is reported,
                        not what is compared.{" "}
                        <BusyButton
                          className="ghost small"
                          busyLabel="Restoring…"
                          onClick={() => fixStep2References("unforget", step2RefAudit.ignored)}
                        >
                          Show them again
                        </BusyButton>
                      </div>
                    ) : null}
                    {step2RefAudit.unknown ? (
                      <div className="note" style={{ marginTop: "0.4rem" }}>
                        {step2RefAudit.unknown} VCF{step2RefAudit.unknown === 1 ? "" : "s"} in the set
                        record no <code>##reference=</code> header, so {step2RefAudit.unknown === 1
                          ? "its reference" : "their references"} could not be determined. These are not
                        counted as mismatches.
                      </div>
                    ) : null}

                    <div style={{ marginTop: "0.4rem" }}>
                      <button className="ghost small" onClick={loadStep2ReferenceAudit}
                              disabled={step2RefAuditBusy}>
                        {step2RefAuditBusy ? "Re-checking…" : "Re-check"}
                      </button>
                    </div>
                  </>
                )}
              </div>
            ) : null}

            {step2Mode !== "build" ? renamedNote : null}

            <div className="block">
                {(reference || projectReference) ? (
                  <div style={{ display: "flex", alignItems: "center", gap: "0.4rem", marginBottom: "0.4rem" }}>
                    <span className="muted" style={{ fontSize: "0.8em" }}>Reference:</span>
                    <span
                      style={{
                        padding: "2px 8px",
                        borderRadius: "10px",
                        background: "var(--badge-success-bg)",
                        color: "var(--badge-success-fg)",
                        fontWeight: 600,
                        fontSize: "0.85em",
                      }}
                    >
                      {reference || projectReference}
                    </span>
                    {projectReference && !reference ? (
                      <span className="muted" style={{ fontSize: "0.75em" }}>(from project)</span>
                    ) : null}
                  </div>
                ) : null}
                <button
                  onClick={() => step2Run()}
                  className={step2Running ? "is-running" : ""}
                  title={step2Running
                    ? "Step 2 is running — building the SNP matrix and tree"
                    : step2RunBlock}
                  disabled={step2Running || Boolean(step2RunBlock)}
                >
                {step2Running
                  ? (<><span className="pulse-dot" />{step2JobStatus === "queued" ? "Queued…" : "Running…"} <Elapsed since={step2JobStartedAt} /></>)
                  : "Run"}
              </button>
              {!step2Running && step2RunBlock ? (
                <div className="note error" style={{ marginTop: "0.35rem" }}>
                  <strong>Run is disabled:</strong> {step2RunBlock}
                </div>
              ) : null}
              {step2Running && step2Controllable ? (
                <button
                  className="danger"
                  onClick={stopStep2}
                  disabled={step2Stopping}
                  title={
                    step2JobStatus === "queued"
                      ? "Cancel this queued Step 2 run before it starts."
                      : "Terminate the running Step 2 build and every background process it spawned (vsnp3 workers, RAxML)."
                  }
                >
                  {step2Stopping ? (<>Shutting down… <Elapsed /></>) : (step2JobStatus === "queued" ? "Cancel" : "Stop")}
                </button>
              ) : null}
              {step2Running && step2JobStatus === "queued" && step2Slots ? (
                <Step2QueueNote slots={step2Slots} jobId={step2JobId} onStop={stopSlotHolder} stopping={slotStopping} />
              ) : null}
              {step2SetupMsg ? (
                <div className="note muted" style={{ fontSize: "0.85em" }}>
                  {step2SetupMsg}{step2SetupMsg.endsWith("…") ? <> <Elapsed /></> : null}
                </div>
              ) : null}
              <div className="note">
                {(() => {
                  // Say what THIS RUN will compare, not just how big the
                  // cumulative folder is — "VCFs in set: 9372" next to Run
                  // reads as "9372 will run" when a pasted list picked 10.
                  const inSet = (typeof step2VcfCount === "number" && step2VcfCount > 0)
                    ? step2VcfCount
                    : (selected ? selected.step2_vcfs || 0 : 0);
                  // What Run copies in before it compares (there is no Build).
                  const pending = step2PendingDbAdds > 0
                    ? ` · Run first copies in ${step2PendingDbAdds} VCF${step2PendingDbAdds === 1 ? "" : "s"} from the ticked reference database${step2AvailablePanels.filter((p) => p.enabled).length === 1 ? "" : "s"}`
                    : "";
                  if (!inSet) {
                    if (!selected) return "";
                    const gather = [
                      (step2Mode === "list" || step2UseVcfDb) && step1Status.some((x) => x.status === "complete")
                        ? "collects this project's Step 1 VCFs" : "",
                      step2PendingDbAdds > 0
                        ? `copies in ${step2PendingDbAdds} VCF${step2PendingDbAdds === 1 ? "" : "s"} from the ticked reference database${step2AvailablePanels.filter((p) => p.enabled).length === 1 ? "" : "s"}`
                        : "",
                    ].filter(Boolean);
                    return gather.length && !step2RunBlock
                      ? `VCFs in set: 0 — Run first ${gather.join(" and ")}`
                      : "VCFs in set: 0";
                  }
                  const runN = step2RunSelection.keep.size;
                  const outN = step2RunSelection.leaveOut.length;
                  // runN counts only what the source ticks / pasted list keep;
                  // cmpN is what vsnp3 will actually read, once Step 1 Results,
                  // the build list and the reference blocklist have had their
                  // say. Reporting runN was how a comparison the user had
                  // narrowed to 25 samples still announced 8,607 — and "ready
                  // to Run" is only true when step2RunBlock has no objection.
                  const cmpN = step2ComparisonSamples.length;
                  const ready = step2RunBlock ? "" : " — ready to Run";
                  // Where the excluded ones went: "5 excluded by the
                  // remove_from_analysis list", or "5 excluded: 3 by …, 2 in …".
                  const r = step2ExclusionReasons;
                  const whyParts = [
                    [r.blocklist, "by the remove_from_analysis list"],
                    [r.step1, "in Step 1 Results"],
                    [r.build, "in the sample list"],
                  ].filter(([n]) => n > 0);
                  const excludedText = (n) => (whyParts.length === 1
                    ? `${n} excluded ${whyParts[0][1]}`
                    : `${n} excluded${whyParts.length ? `: ${whyParts.map(([k, t]) => `${k} ${t}`).join(", ")}` : ""}`);
                  if (step2Mode === "list") {
                    if (runN === 0) {
                      return `VCFs in set: ${inSet} — paste sample names above to choose what this run compares`;
                    }
                    const dbs = step2RunSelection.fromDbs > 0
                      ? ` + ${step2RunSelection.fromDbs} from the ticked databases` : "";
                    const dropped = runN - cmpN > 0
                      ? ` · ${excludedText(runN - cmpN)}` : "";
                    const others = outN > 0
                      ? ` · ${outN} other${outN === 1 ? "" : "s"} in vcf_database stay out of this run` : "";
                    return `This run compares ${cmpN} sample${cmpN === 1 ? "" : "s"} `
                      + `(${step2RunSelection.fromList} from your list${dbs})${dropped}${others}${pending}${ready}`;
                  }
                  if (step2RunSelection.noSourceTicked) {
                    return `VCFs in set: ${inSet} — tick a source above to choose what this run compares`;
                  }
                  const excludedN = runN - cmpN;
                  const unclaimedN = step2UnclaimedInRun.length;
                  const why = [];
                  if (outN > 0) why.push(`${outN} left out by unticked sources`);
                  if (excludedN > 0) why.push(excludedText(excludedN));
                  if (unclaimedN > 0) why.push(`includes ${unclaimedN} with no Step 1 folder`);
                  return `This run compares ${cmpN} of the ${inSet} VCFs in the set`
                    + (why.length ? ` (${why.join("; ")})` : "")
                    + pending + ready;
                })()}
              </div>
              {step2EditedCount > 0 ? (
                <div className="note warning">
                  Edited samples detected: {step2EditedCount}. Step 2 will use patched VCFs when available.
                </div>
              ) : step1EditedCount > 0 ? (
                <div className="note warning">
                  Edited samples available: {step1EditedCount}. The next Run includes them.
                </div>
              ) : null}
              {selected ? (
                // Once the server has named the run's folder, say exactly
                // where it is: step2/ alone sent people looking through
                // hundreds of dated folders for the one that was running.
                step2Running && step2RunDir ? (
                  <div className="note s2-folder">
                    {step2JobStatus === "queued"
                      ? "This comparison will be written to:"
                      : "This comparison is being written to:"}{" "}
                    <span className="s2-folder-path">{step2RunDir}</span>{" "}
                    <CopyValue text={step2RunDir} what="the comparison folder's path" />
                  </div>
                ) : (
                  <div className="note">
                    Outputs will be written to a new dated folder in:{" "}
                    {selected._root || settings.projects_root}/{selected.name}/step2
                  </div>
                )
              ) : null}
            </div>
            </>) : null}
          </section>

          <section className={paneClass("panel results-panel", "step2-results")}>
            <div className="qc-header">
              <h2>Step 2 Results</h2>
              <div className="qc-actions">
                <BusyButton
                  onClick={refreshStep2Results}
                  disabled={!selectedProject}
                  busyLabel="Refreshing…"
                  onError={(e) => setStep2OutputsError(`Refresh did not complete: ${e?.message || e}`)}
                  title="List this project's comparisons again — including any run from the command line — and re-read the selected one's results"
                >
                  Refresh
                </BusyButton>
                {paneExpand("step2-results", "Step 2 Results")}
              </div>
            </div>
            {fmdvOn ? (
              <div className="mode-toggle" style={{ marginBottom: "0.6em" }}>
                <button className={step2Mode === "vp1" ? "active" : ""} onClick={() => setStep2Mode("vp1")}
                  title="VP1 typing, neighbourhoods, site tables and the VP1 tree.">VP1</button>
                <button className={step2Mode !== "vp1" ? "active" : ""} onClick={() => { if (step2Mode === "vp1") setStep2Mode("build"); }}
                  title="The whole-genome SNP comparisons on one lineage reference.">Genome SNPs</button>
              </div>
            ) : null}
            {fmdvOn && step2Mode === "vp1" ? (
              <FmdvVp1Results
                apiBase={API_BASE}
                project={selectedProject}
                runs={vp1Runs}
                selectedRun={step2SelectedRun}
                onSelectRun={(id) => setStep2SelectedRun(id)}
                onRefresh={() => refreshStep2Results()}
                groups={step2Groups}
                loading={!!selectedProject && step2OutputsFor !== selectedProject}
                fmdvInfo={fmdvInfo}
                previewXlsx={previewXlsx}
                viewInline={viewInline}
                downloadOutput={downloadOutput}
                treeUrlFor={(path) => `${window.location.pathname.replace(/[^/]*$/, "")}?view=tree&project=${encodeURIComponent(selectedProject)}&path=${encodeURIComponent(path)}`}
              />
            ) : (<>
            {genomeRuns.length > 0 ? (
              <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", marginBottom: "0.5rem" }}>
                <label style={{ fontWeight: 600, whiteSpace: "nowrap", fontSize: "0.9em" }}>Comparison:</label>
                <select
                  value={step2SelectedRun || ""}
                  onChange={(e) => setStep2SelectedRun(e.target.value || null)}
                  style={{ flex: 1 }}
                >
                  {genomeRuns.map((r) => (
                    <option key={r.run_id} value={r.run_id}>
                      {step2RunTitle(r)}
                      {step2RunStateSuffix(r)}
                    </option>
                  ))}
                </select>
              </div>
            ) : null}
            {(() => {
              // The selected comparison's own folder, to copy and send on: the
              // dropdown names it by its date, which is not a place to look.
              const row = step2Runs.find((r) => r.run_id === step2SelectedRun);
              return row && row.path ? (
                <div className="note s2-folder s2-folder-selected">
                  Folder: <span className="s2-folder-path">{row.path}</span>{" "}
                  <CopyValue text={row.path} what="this comparison's folder path" />
                </div>
              ) : null;
            })()}
            {step2RunsError ? (
              <div className="note warning" style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
                <span><strong>Comparison list unavailable:</strong> {step2RunsError}</span>
                <button className="ghost-btn" onClick={() => loadStep2Runs(true)}>Retry</button>
              </div>
            ) : null}
            {step2EditedCount > 0 && settings.projects_root && selectedProject ? (
              <div className="note">
                Edited samples included in this run.{" "}
                <button
                  className="link-button"
                  onClick={() =>
                    viewInline(`${settings.projects_root}/${selectedProject}/step2/edited_samples.json`)
                  }
                >
                  View edited sample list
                </button>
              </div>
            ) : null}
            {posthocRunError ? <div className="note error">{posthocRunError}</div> : null}
            {step2OutputsError ? <div className="note error">{step2OutputsError}</div> : null}
            {selectedProject && step2OutputsFor !== selectedProject && !step2OutputsError && !step2RunsError ? (
              <div className="note"><span className="pulse-dot" /> Loading Step 2 results for {selectedProject}… <Elapsed /></div>
            ) : (() => {
              const snpTool = posthocTools.find((tool) => tool.id === "snp_analysis");
              const snpToolAvailable = snpTool ? snpTool.available : true;
              const snpToolMissing = snpTool && !snpTool.available;
              const shouldHideOutput = (item) => {
                const path = item?.path || "";
                const fileName = path.split("/").pop() || "";
                if (fileName.startsWith("~$")) return true;
                // SNP-distance results sit in the group folder now, so this
                // list also sees that tool's working files. Anything it writes
                // for itself is hidden by a leading dot (its filtered
                // alignment, its run lock); the rest are named here, including
                // the two spellings older runs left under posthoc/.
                if (fileName.startsWith(".")) return true;
                if (fileName.endsWith(".lock")) return true;
                if (fileName === "filtered_step1.fasta") return true;
                if (fileName === "snp_distances.txt") return true;
                if (fileName === "snp_matrix.tsv") return true;
                if (fileName === "stats.json") return true;
                return path.includes("_labeled_labeled");
              };
              const filteredStep2Outputs = step2Outputs.filter((item) => !shouldHideOutput(item));
              const filteredStep2Groups = step2Groups
                .map((group) => ({
                  ...group,
                  files: (group.files || []).filter((item) => !shouldHideOutput(item)),
                }))
                .filter((group) => group.files.length);
              const groupCount = filteredStep2Groups.reduce((sum, g) => sum + (g.files?.length || 0), 0);
              const totalCount = filteredStep2Outputs.length + groupCount;
              const sortedStep2Outputs = filteredStep2Outputs.slice().sort((a, b) => {
                if (s2AllVcf) {
                  const aIsAll = /-all$/i.test(a.label || "");
                  const bIsAll = /-all$/i.test(b.label || "");
                  if (aIsAll !== bIsAll) return aIsAll ? -1 : 1;
                }
                return (a.label || "").localeCompare(b.label || "");
              });
              const sortedStep2Groups = filteredStep2Groups.slice().sort((a, b) => {
                if (s2AllVcf) {
                  const aIsAll = /-all$/i.test(a.name || "");
                  const bIsAll = /-all$/i.test(b.name || "");
                  if (aIsAll !== bIsAll) return aIsAll ? -1 : 1;
                }
                return (a.name || "").localeCompare(b.name || "");
              });
              // Step 2 group search: greedy, case-insensitive match against the
              // sample names listed for each group in the run summary HTML
              // (names usually carry metadata, e.g. a state code), so typing
              // "tx" surfaces every group containing a TX sample.
              const groupSearchAvailable = Object.keys(step2Groupings).length > 0;
              const groupQuery = step2GroupSearch.trim().toLowerCase();
              const searchedStep2Groups = (groupQuery && groupSearchAvailable)
                ? sortedStep2Groups.filter((g) =>
                    g.name.toLowerCase().includes(groupQuery) ||
                    (step2Groupings[g.name] || []).some((m) => m.toLowerCase().includes(groupQuery))
                  )
                : sortedStep2Groups;
              return (
                <>
                  {step2Failure ? (
                    <div className="note warning">
                      <strong>This comparison failed.</strong> {step2Failure}{/[.!?]$/.test(step2Failure) ? " " : ". "}
                      The full log is <code>run_step2.log</code> in the comparison folder.
                    </div>
                  ) : null}
                  {/* Group search sits ABOVE .results-list on purpose. That div is
                      the scroll container (max-height + overflow:auto), so a search
                      box inside it scrolled out of view the moment you started
                      looking through the groups it filters — the one control you
                      need while scrolling was the first thing to leave. Here it is
                      directly under the Comparison picker and stays put. */}
                  {sortedStep2Groups.length && groupSearchAvailable ? (
                    <div className="step2-group-search">
                      <input
                        type="text"
                        placeholder="Search groups by sample (e.g. TX)…"
                        value={step2GroupSearch}
                        onChange={(e) => setStep2GroupSearch(e.target.value)}
                      />
                      {groupQuery ? (
                        <span className="step2-group-search-count">
                          {searchedStep2Groups.length} of {sortedStep2Groups.length}
                        </span>
                      ) : null}
                      {step2GroupSearch ? (
                        <button className="ghost action" onClick={() => setStep2GroupSearch("")}>Clear</button>
                      ) : null}
                    </div>
                  ) : null}
                  {snpToolMissing ? (
                    <div className="note warning">
                      SNP distances unavailable: missing {snpTool.missing?.join(", ") || "dependencies"}.
                    </div>
                  ) : null}
                  <div className="results-list">
                  {sortedStep2Outputs.length ? (
                    sortedStep2Outputs.map((item) => (
                      <div key={item.path} className="results-item">
                        <div className="results-main">
                      <div className="results-name">{item.label}</div>
                      <div className="results-path">{item.path}</div>
                    </div>
                    <div className="results-actions">
                      {(() => {
                        const mode = fileViewMode(item.path);
                        if (mode === "xlsx") {
                          return <button onClick={() => previewXlsx(item.path)} title="View formatted xlsx in a new tab">View</button>;
                        }
                        if (mode === "inline") {
                          return <button onClick={() => viewInline(item.path)} title="Open in a new browser tab">View</button>;
                        }
                        return null;
                      })()}
                      <button onClick={() => downloadOutput(item.path, item.download_name)} title="Download file">DL</button>
                    </div>
                  </div>
                ))
              ) : null}
              {sortedStep2Groups.length ? (
                <div className="results-groups">
                  {groupQuery && groupSearchAvailable && searchedStep2Groups.length === 0 ? (
                    <div className="note" style={{margin:"0.3rem 0"}}>No groups contain a sample matching “{step2GroupSearch.trim()}”.</div>
                  ) : null}
                  {searchedStep2Groups.map((group) => (
                    <details key={group.name} className="results-group">
                      <summary>
                        <div className="group-summary">
                          <span className="group-name">
                            {group.name}
                            {/* The group's shape, deliberately quieter than the
                                name: lighter, smaller, not bold. It answers "how
                                big is this group" without competing for the eye
                                with the thing you are actually scanning for. */}
                            {group.sample_count > 0 && group.snp_count > 0 ? (
                              <span className="group-dims"
                                    title={`${group.sample_count.toLocaleString()} sample`
                                           + `${group.sample_count === 1 ? "" : "s"} × `
                                           + `${group.snp_count.toLocaleString()} SNP position`
                                           + `${group.snp_count === 1 ? "" : "s"} — the shape of `
                                           + "this group's SNP tables, read off its alignment "
                                           + "(the reference/outgroup is not counted as a sample)"}>
                                {group.sample_count.toLocaleString()}×{group.snp_count.toLocaleString()}
                              </span>
                            ) : null}
                          </span>
                          <div className="group-actions">
                            {(() => {
                              const canRunPosthoc = snpToolAvailable && group.posthoc_possible;
                              const posthocState = posthocStatus[group.name];
                              const hasPosthocOutputs = posthocState?.outputs?.some((o) => o.exists);
                              // What the last SNP-distance run has to say for
                              // itself. A failed run writes stats.json and
                              // nothing else, and stats.json is hidden from the
                              // file list — so without this the group showed a
                              // ready chip over an empty list and the failure
                              // was invisible. Twice, in the report that led
                              // here.
                              const posthocTrouble =
                                !posthocState?.running &&
                                (posthocState?.status === "error" || posthocState?.status === "insufficient_data")
                                  ? posthocState
                                  : null;
                              if (!canRunPosthoc && !hasPosthocOutputs && !posthocTrouble) {
                                return null;
                              }
                              const posthocHelp =
                                "SNP distances for this group. Runs snp-dists on the group's alignment to quantify how many SNPs separate the isolates, and writes three files into this group's list below:\n" +
                                "• snp_matrix.csv — pairwise SNP-distance matrix (every isolate vs every other)\n" +
                                "• kdp.png — density plot of all pairwise distances (how tight/spread the group is)\n" +
                                "• closest_neighbor.png — each isolate's distance to its nearest match\n\n" +
                                "Use it to see how closely related isolates are (e.g. possible transmission links within N SNPs). The tree shows topology; this puts numbers on the distances.\n\n" +
                                "Include: 'samples + reference' counts the reference-panel genomes alongside your Step 1 samples; 'only samples' restricts to your Step 1 (sequenced) samples. (The root/outgroup is excluded either way.)";
                              return (
                                <>
                                  {hasPosthocOutputs ? (
                                    <span className="group-chip" title="SNP-distance results are available in this group's file list below.">distances ready</span>
                                  ) : null}
                                  {posthocTrouble ? (
                                    <span
                                      className="group-chip warning"
                                      title={
                                        posthocTrouble.message ||
                                        (posthocTrouble.status === "error"
                                          ? "The last SNP-distance run for this group failed."
                                          : "The last SNP-distance run for this group had too little data to plot.")
                                      }
                                    >
                                      {posthocTrouble.status === "error"
                                        ? "distances failed"
                                        : "too few distances"}
                                    </span>
                                  ) : null}
                                  {canRunPosthoc ? (
                                    <>
                                      <select
                                        className="small-select"
                                        value={posthocScopeByGroup[group.name] || "all"}
                                        title="Which isolates to include in the SNP-distance calculation."
                                        onChange={(e) =>
                                          setPosthocScopeByGroup((prev) => ({
                                            ...prev,
                                            [group.name]: e.target.value
                                          }))
                                        }
                                      >
                                        <option value="all">Include: samples + reference</option>
                                        <option value="step1_only">Include: only samples</option>
                                      </select>
                                      <button
                                        className="small"
                                        disabled={posthocStatus[group.name]?.running}
                                        title={posthocStatus[group.name]?.running ? "SNP-distance analysis is running." : posthocHelp}
                                        onClick={(e) => {
                                          e.preventDefault();
                                          e.stopPropagation();
                                          runPosthoc(group.name);
                                        }}
                                      >
                                        {posthocStatus[group.name]?.running ? "SNP distances (running)" : "SNP distances"}
                                      </button>
                                    </>
                                  ) : null}
                                </>
                              );
                            })()}
                          </div>
                        </div>
                      </summary>
                      {(() => {
                        // The reason, spelled out where the missing files
                        // would have been. The chip in the header says a run
                        // went wrong; opening the group is when you want to
                        // know what.
                        const st = posthocStatus[group.name];
                        if (!st || st.running || !st.message) return null;
                        if (st.status !== "error" && st.status !== "insufficient_data") return null;
                        return (
                          <div className={st.status === "error" ? "note error" : "note"}>
                            <strong>SNP distances:</strong> {st.message}
                          </div>
                        );
                      })()}
                      {group.files.map((item) => {
                        const isTre = (item.label || "").toLowerCase().endsWith(".tre");
                        const treeBase = window.location.pathname.replace(/[^/]*$/, "");
                        const treeUrl = isTre ? `${treeBase}?view=tree&project=${encodeURIComponent(selectedProject)}&path=${encodeURIComponent(item.path)}` : "";
                        return (
                          <div key={item.path} className="results-item">
                            <div className="results-main">
                              <div className="results-name">{item.label}</div>
                              <div className="results-path">{item.path}</div>
                            </div>
                            <div className="results-actions">
                              {(() => {
                                const mode = fileViewMode(item.path);
                                if (mode === "tree") {
                                  return <button onClick={() => window.open(treeUrl, "_blank", "noopener")} title="Open tree viewer in a new tab">View tree</button>;
                                }
                                if (mode === "xlsx") {
                                  return <button onClick={() => previewXlsx(item.path)} title="View formatted xlsx in a new tab">View</button>;
                                }
                                if (mode === "inline") {
                                  return <button onClick={() => viewInline(item.path)} title="Open in a new browser tab">View</button>;
                                }
                                return null;
                              })()}
                              <button onClick={() => downloadOutput(item.path, item.download_name)} title="Download file">DL</button>
                            </div>
                          </div>
                        );
                      })}
                    </details>
                  ))}
                </div>
              ) : null}
              {!step2Outputs.some((item) => item.type !== "log") && !step2Groups.length ? (
                <Step2EmptyPane
                  reason={step2EmptyReason}
                  failed={!!step2Failure}
                  runId={step2SelectedRun}
                  runTitle={(() => {
                    const row = step2Runs.find((r) => r.run_id === step2SelectedRun);
                    return row ? step2RunTitle(row) : "";
                  })()}
                  jumpTitle={(() => {
                    const id = step2EmptyReason && step2EmptyReason.newest_with_results;
                    const row = id && step2Runs.find((r) => r.run_id === id);
                    return row ? step2RunTitle(row) : "";
                  })()}
                  busy={step2Running}
                  onResume={(id) => step2Run(id)}
                  onJumpTo={(id) => setStep2SelectedRun(id)}
                />
              ) : null}
                  </div>
                  {totalCount > 8 ? <div className="scroll-hint">Scroll for more results</div> : null}
                </>
              );
            })()}
            </>)}
          </section>
        </div>
        ) : null}

        <div className="row-header">
          <h2>Logs</h2>
          <CopyLogButton text={() => (logsTrimmed
            ? `[… earlier lines trimmed from this view — the complete log is saved with the job on the server]\n${logs.join("\n")}`
            : logs.join("\n"))} />
          {logsTrimmed ? (
            <span className="muted" style={{ fontSize: "0.78em" }}>
              showing the last {LOG_KEEP.toLocaleString()} lines
            </span>
          ) : null}
          <button className="ghost" onClick={() => setShowRowLogs(!showRowLogs)}>
            {showRowLogs ? "Hide" : "Show"}
          </button>
        </div>

        {showRowLogs ? (
          <section className="panel log-panel">
            <h2>Live Logs</h2>
            <div className="log">
              {jobId ? (
                logs.length ? logs.map((l, i) => {
                  let cls = "";
                  if (l.includes("[MISSING]") || l.includes("[DEPENDENCY_ERROR]") || l.includes("[FAILED]")) cls = "log-error";
                  else if (l.includes("[OK]")) cls = "log-success";
                  return <div key={i} className={cls}>{l}</div>;
                }) : (jobId === step2JobId && step2JobStatus === "queued"
                  ? <div>Queued — waiting for a Step 2 run slot; the Run area above says which run holds it… <Elapsed since={step2JobStartedAt} /></div>
                  : <div>Waiting for output… <Elapsed /></div>)
              ) : (
                <div>No job running</div>
              )}
            </div>
            <div className="footer-note">
              Project: {selected?.name || "None"}
            </div>
          </section>
        ) : null}
      </main>

      <CitationFooter tool="vsnp_gui" />

      {folderBrowser.open && (
        <div
          onClick={() => setFolderBrowser((s) => ({ ...s, open: false }))}
          style={{ position: "fixed", inset: 0, background: "rgba(0,0,0,0.45)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 1000 }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{ background: "var(--panel, #fff)", color: "inherit", borderRadius: 10, width: "min(640px, 92vw)", maxHeight: "80vh", display: "flex", flexDirection: "column", boxShadow: "0 10px 40px rgba(0,0,0,0.3)" }}
          >
            <div style={{ padding: "12px 16px", borderBottom: "1px solid var(--border, #ddd)", fontWeight: 700, display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 12 }}>
              <span>{folderBrowser.mode === "files" ? "Select FASTQ files on the server"
                : folderBrowser.mode === "pick" ? (folderBrowser.title || "Select a folder")
                : "Select a projects root"}</span>
              <DiskSpace disk={folderBrowser.disk} style={{ fontWeight: 400 }} />
            </div>
            <div style={{ padding: "10px 16px", display: "flex", gap: 6, alignItems: "center" }}>
              <button type="button" className="ghost" disabled={!folderBrowser.parent || folderBrowser.loading} onClick={() => browseDirs(folderBrowser.parent)}>↑ Up</button>
              <input
                style={{ flex: 1 }}
                value={folderBrowser.path}
                onChange={(e) => setFolderBrowser((s) => ({ ...s, path: e.target.value }))}
                onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); browseDirs(folderBrowser.path); } }}
              />
              <button type="button" className="ghost" onClick={() => browseDirs(folderBrowser.path)}>Go</button>
            </div>
            <div style={{ flex: 1, overflow: "auto", padding: "0 16px", minHeight: 160 }}>
              {folderBrowser.loading ? (
                <div className="muted" style={{ padding: 12 }}>Loading… <Elapsed /></div>
              ) : folderBrowser.error ? (
                <div className="muted" style={{ padding: 12, color: "var(--danger, #c00)" }}>{folderBrowser.error}</div>
              ) : folderBrowser.entries.length === 0 && !(folderBrowser.files || []).length ? (
                <div className="muted" style={{ padding: 12 }}>
                  {folderBrowser.mode === "files" ? "No sub-folders or FASTQ files here." : "No sub-folders here."}
                </div>
              ) : (
                <>
                  {folderBrowser.entries.map((e) => (
                    <div
                      key={e.path}
                      onClick={() => browseDirs(e.path)}
                      style={{ padding: "7px 8px", cursor: "pointer", borderRadius: 6, display: "flex", gap: 8, alignItems: "center" }}
                      onMouseEnter={(ev) => (ev.currentTarget.style.background = "var(--panel-2, #f0f0f0)")}
                      onMouseLeave={(ev) => (ev.currentTarget.style.background = "transparent")}
                    >
                      <span>📁</span><span>{e.name}</span>
                    </div>
                  ))}
                  {(folderBrowser.files || []).map((f) => (
                    <label
                      key={f.path}
                      style={{ padding: "7px 8px", cursor: "pointer", borderRadius: 6, display: "flex", gap: 8, alignItems: "center" }}
                      onMouseEnter={(ev) => (ev.currentTarget.style.background = "var(--panel-2, #f0f0f0)")}
                      onMouseLeave={(ev) => (ev.currentTarget.style.background = "transparent")}
                    >
                      <input
                        type="checkbox"
                        style={{ width: "auto", margin: 0 }}
                        checked={(folderBrowser.selected || []).includes(f.path)}
                        onChange={() => toggleBrowserFile(f.path)}
                      />
                      <span>🧬</span>
                      <span style={{ flex: 1 }}>{f.name}</span>
                      <span className="muted" style={{ fontSize: "12px" }}>{formatBytes(f.size)}</span>
                    </label>
                  ))}
                </>
              )}
            </div>
            {folderBrowser.mode === "folder" && !folderBrowser.loading && !folderBrowser.error && folderBrowser.writable === false ? (
              <div style={{ padding: "6px 16px", fontSize: "13px", color: "var(--danger, #c00)" }}>
                You cannot write this folder, so no project can be created here. Choose a folder you can write.
              </div>
            ) : null}
            {folderBrowser.mode === "files" && (folderBrowser.files || []).length ? (
              <div style={{ padding: "6px 16px", display: "flex", gap: 8, alignItems: "center", fontSize: "12px" }}>
                <button
                  type="button"
                  className="ghost"
                  style={{ fontSize: "12px", padding: "2px 8px" }}
                  onClick={() => setFolderBrowser((s) => ({ ...s, selected: (s.files || []).map((f) => f.path) }))}
                >
                  Select all {folderBrowser.files.length}
                </button>
                <button
                  type="button"
                  className="ghost"
                  style={{ fontSize: "12px", padding: "2px 8px" }}
                  disabled={!(folderBrowser.selected || []).length}
                  onClick={() => setFolderBrowser((s) => ({ ...s, selected: [] }))}
                >
                  Clear
                </button>
                <span className="muted">{(folderBrowser.selected || []).length} selected</span>
              </div>
            ) : null}
            <div style={{ padding: "12px 16px", borderTop: "1px solid var(--border, #ddd)", display: "flex", justifyContent: "flex-end", gap: 8 }}>
              <button type="button" className="ghost" onClick={() => setFolderBrowser((s) => ({ ...s, open: false }))}>Cancel</button>
              {folderBrowser.mode === "files" ? (
                <BusyButton
                  busyLabel="Linking…"
                  onClick={linkBrowserSelection}
                  disabled={folderBrowser.loading || !folderBrowser.path}
                  onError={(err) => setFolderBrowser((s) => ({ ...s, error: err?.message || String(err) }))}
                  title="Symlink the selection into this project's download/ folder"
                >
                  {(folderBrowser.selected || []).length
                    ? `Link ${folderBrowser.selected.length} selected`
                    : `Link all FASTQs in this folder`}
                </BusyButton>
              ) : (
                <button type="button" onClick={chooseFolder} disabled={folderBrowser.loading || !folderBrowser.path}>Select this folder</button>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
