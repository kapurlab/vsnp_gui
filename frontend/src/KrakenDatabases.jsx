import { useState } from "react";
import CopyLogButton from "./CopyLogButton.jsx";
import Elapsed from "./Elapsed.jsx";
import { askOnPage } from "./pageAsk.jsx";

// The Kraken2 databases a run can use: choosing one, adding one, and seeing
// which are closed to this account and what opens them.
//
// The list is the site's shared one (a file an admin keeps, read by every
// user), then the ones this user added, then the ones bdtools installed. Both
// Kraken ID Parse and the vSNP GUI show it, from the same backend module
// (kraken_databases.py), so a database added in either is in both.
//
// SHARED with vsnp_gui (frontend/src/KrakenDatabases.jsx there): keep the two
// files identical. Each GUI passes its own API paths as `endpoints`, and its
// own folder browser as `browse(start, onPick)`.

// This tool's API. vsnp_gui passes its own (under /api/kraken/…).
export const KRAKEN_GUI_DB_ENDPOINTS = {
  list: "./api/kraken-dbs",
  add: "./api/kraken-dbs/add",
  remove: "./api/kraken-dbs/remove",
};

const GROUPS = [
  ["shared", "Shared with everyone here"],
  ["yours", "Added by you"],
  ["found", "Installed with bdtools"],
];
const THREE_FILES = "hash.k2d, opts.k2d and taxo.k2d";

const usable = (d) => !!d && d.status === "ok";
const size = (d) => (d.size_bytes ? ` (${(d.size_bytes / 1073741824).toFixed(1)} GB)` : "");
const problem = (d) => ({
  closed: "cannot open", missing: "not found", incomplete: "incomplete",
}[d.status] || "cannot be used");
// Why, in a sentence. With a fix box to follow, the box gives the particulars.
const whyNot = (d) => (d.fix ? "Your account cannot open this database." : `This database cannot be used: ${d.reason}.`);

const EMPTY = { databases: [], current: "", current_note: "", shared: null, browse_start: "" };

export function useKrakenDatabases(endpoints = KRAKEN_GUI_DB_ENDPOINTS) {
  const [info, setInfo] = useState(EMPTY);
  const [since, setSince] = useState(0);      // when the read on screen began
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState("");

  async function reload() {
    setSince(Date.now());
    setLoadError("");
    try {
      const r = await fetch(endpoints.list);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      setInfo({ ...EMPTY, ...d });
      setLoaded(true);
      return d;
    } catch (e) {
      setLoadError(`The Kraken2 databases could not be listed (${e.message}).`);
      return null;
    } finally {
      setSince(0);
    }
  }
  async function post(path, body) {
    const r = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      const why = d.detail && typeof d.detail === "object" ? d.detail : { message: d.detail || `HTTP ${r.status}` };
      throw Object.assign(new Error(why.message), { fix: why.fix, holds: why.holds || [] });
    }
    setInfo({ ...EMPTY, ...d });
    setLoaded(true);
    return d;
  }
  return {
    ...info, since, loaded, loadError, reload,
    find: (path) => info.databases.find((d) => d.path === path) || null,
    add: (path, share) => post(endpoints.add, { path, share }),
    remove: (path, source) => post(endpoints.remove, { path, source }),
  };
}

// What is in the way and what its owner runs, as vSNP's Reference Locations
// shows it for a closed reference folder.
function FixBox({ fix }) {
  if (!fix) return null;
  const commands = (lines, what) => (
    <div className="kdb-commands">
      <pre>{lines.join("\n")}</pre>
      <CopyLogButton text={lines.join("\n")} title={`Copy ${what}`} />
    </div>
  );
  return (
    <div className="note warning kdb-fix">
      <strong>{fix.problem}</strong>
      {fix.commands ? (
        <>
          <div>
            {fix.you_own_it
              ? "You own it, so you can run:"
              : fix.owner && fix.owner !== "root" && fix.owner !== "unknown"
                ? `Ask ${fix.owner} (the owner) or an admin to run:`
                : "Ask an admin to run:"}
          </div>
          {commands(fix.commands, "the commands")}
          {(fix.nfs4_commands || []).length ? (
            <>
              <div>This is an NFSv4 file system, where chmod can rewrite the ACL. To grant access with an ACL instead:</div>
              {commands(fix.nfs4_commands, "the NFSv4 ACL commands")}
            </>
          ) : null}
          {(fix.notes || []).map((n) => <div key={n} className="muted">{n}</div>)}
          {(fix.recheck || []).length ? <div>To check afterwards: <code>{fix.recheck.join("; ")}</code></div> : null}
        </>
      ) : null}
    </div>
  );
}

function CheckAgain({ store }) {
  return (
    <button type="button" className="ghost kdb-again" onClick={() => store.reload()} disabled={!!store.since}>
      {store.since ? <>Checking… <Elapsed since={store.since} /></> : "Check again"}
    </button>
  );
}

// The dropdown: each database's name first, because a long path is cut off at
// its end. One that cannot be used is listed, named as such, and cannot be chosen.
export function KrakenDbSelect({ store, value, onChange, disabled }) {
  const known = !!store.find(value);
  return (
    <select value={known ? value : ""} disabled={disabled} aria-label="Kraken2 database"
      onChange={(e) => { if (e.target.value) onChange(e.target.value); }}>
      {known ? null : <option value="">Choose a database…</option>}
      {GROUPS.map(([source, label]) => {
        const rows = store.databases.filter((d) => d.source === source);
        return rows.length ? (
          <optgroup key={source} label={label}>
            {rows.map((d) => (
              <option key={d.path} value={d.path} disabled={!usable(d)}>
                {d.name}{usable(d) ? size(d) : ` — ${problem(d)}`} — {d.path}
              </option>
            ))}
          </optgroup>
        ) : null;
      })}
    </select>
  );
}

// Under the dropdown: what is wrong with the database chosen, and which shared
// ones this account cannot open. `brief` when the manager is open below, which
// shows how to open each one.
export function KrakenDbNotes({ store, value, brief }) {
  const chosen = store.find(value);
  const closed = store.databases.filter((d) => d.source === "shared" && d.status === "closed" && d.path !== value);
  return (
    <>
      {store.loadError ? (
        <div className="kdb-line kdb-bad">{store.loadError} <CheckAgain store={store} /></div>
      ) : null}
      {store.current_note && value === store.current ? <div className="kdb-line">{store.current_note}</div> : null}
      {chosen && !usable(chosen) ? (
        <>
          <div className="kdb-line kdb-bad">
            {whyNot(chosen)} {brief ? null : <CheckAgain store={store} />}
          </div>
          {brief ? null : <FixBox fix={chosen.fix} />}
        </>
      ) : null}
      {closed.length && !brief ? (
        <details className="kdb-closed">
          <summary>
            {closed.length === 1
              ? `The shared database ${closed[0].name} is closed to your account. How to open it`
              : `${closed.length} shared databases are closed to your account (${closed.map((d) => d.name).join(", ")}). How to open them`}
          </summary>
          {closed.map((d) => (
            <div key={d.path}>
              {d.fix ? null : <div className="kdb-line">{d.path}: {d.reason}.</div>}
              <FixBox fix={d.fix} />
            </div>
          ))}
          <CheckAgain store={store} />
        </details>
      ) : null}
    </>
  );
}

// Add a database, and every list with what each entry is. `active` marks the
// one in use; with `onUse`, each row can be made that one. `onAdded(path, data)`
// hears about every successful add.
export function KrakenDbManager({ store, active, onUse, onAdded, onRemoved, browse, disabled }) {
  const [draft, setDraft] = useState("");
  const [share, setShare] = useState(true);
  const [busy, setBusy] = useState(0);        // since, while checking and saving
  const [msg, setMsg] = useState(null);       // {text, error, fix, holds}
  const shared = store.shared || {};

  async function save(path = draft) {
    if (!path.trim() || busy) return;
    setDraft(path);
    setBusy(Date.now());
    setMsg(null);
    try {
      const d = await store.add(path, shared.writable ? share : null);
      setDraft("");
      setMsg({ text: d.result.note });
      if (onAdded) onAdded(d.result.path, d);
    } catch (e) {
      setMsg({ text: e.message, error: true, fix: e.fix, holds: e.holds });
    } finally {
      setBusy(0);
    }
  }

  async function removeDb(d) {
    if (d.source === "shared" && !(await askOnPage({
      okLabel: "Remove for everyone",
      message: `Take ${d.path} off the shared list? It leaves the database list of everyone here, in vSNP and in Kraken ID Parse. No files are deleted.`,
    }))) return;
    setMsg(null);
    try {
      const res = await store.remove(d.path, d.source);
      setMsg({ text: res.result.note });
      if (onRemoved) onRemoved(d.path, res);
    } catch (e) {
      setMsg({ text: e.message, error: true });
    }
  }

  return (
    <div className="target-manager">
      <div className="tm-head">Add a database</div>
      <div className="row tight">
        <input
          placeholder={`The folder that holds ${THREE_FILES}`}
          aria-label="Kraken2 database folder"
          value={draft}
          onChange={(e) => { setDraft(e.target.value); setMsg(null); }}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); save(); } }}
          disabled={!!busy || disabled}
        />
        {browse ? (
          <button type="button" className="ghost" disabled={!!busy || disabled}
            title="Find the folder; choosing it adds it"
            onClick={() => browse((!msg && draft.trim()) || store.browse_start, (dir) => save(dir))}>Browse…</button>
        ) : null}
        <button type="button" onClick={() => save()} disabled={!draft.trim() || !!busy || disabled}>
          {busy ? <>Checking… <Elapsed since={busy} /></> : "Add"}
        </button>
      </div>
      {shared.writable ? (
        <label className="kdb-share">
          <input type="checkbox" checked={share} disabled={!!busy} onChange={(e) => setShare(e.target.checked)} />
          Share it with everyone here
        </label>
      ) : null}
      {msg ? <div className={`tm-msg${msg.error ? " error" : ""}`} role="status">{msg.text}</div> : null}
      {msg && msg.holds && msg.holds.length ? (
        <div className="tm-chips">
          {msg.holds.map((p) => (
            <button key={p} type="button" className="tm-chip" onClick={() => save(p)} title={`Add ${p}`}>
              {p.split("/").pop()}
            </button>
          ))}
        </div>
      ) : null}
      {msg ? <FixBox fix={msg.fix} /> : null}

      {GROUPS.map(([source, label]) => {
        const rows = store.databases.filter((d) => d.source === source);
        const isShared = source === "shared";
        if (!rows.length && !(isShared && shared.file)) return null;
        return (
          <div key={source} className="kdb-group">
            <div className="tm-head">{label} <span className="muted">({rows.length})</span></div>
            {rows.map((d) => (
              <div key={d.path}>
                <div className="kdb-row">
                  <div className="kdb-row-main">
                    <strong>{d.name}</strong>{size(d)}
                    {d.path === active ? <strong className="kdb-active"> selected</strong> : null}
                    <div className="kdb-path muted">{d.path}</div>
                    {usable(d) ? null : <div className="kdb-bad">{whyNot(d)}</div>}
                  </div>
                  {onUse && usable(d) ? (
                    <button type="button" className="ghost" onClick={() => onUse(d.path)}
                      disabled={disabled || d.path === active}
                      title="Use this database for new runs">Use</button>
                  ) : null}
                  {d.removable ? (
                    <button type="button" className="chip-remove" onClick={() => removeDb(d)} disabled={disabled}
                      aria-label={`Remove ${d.path} from the list`}
                      title={isShared ? "Take it off the shared list (no files are deleted)" : "Take it off your list (no files are deleted)"}>×</button>
                  ) : null}
                </div>
                <FixBox fix={d.fix || d.limited} />
              </div>
            ))}
            {isShared ? (
              <>
                {rows.length ? null : <div className="form-hint">None yet.</div>}
                <div className="form-hint">
                  Kept in <code>{shared.file}</code> ({shared.state}). Everyone here sees these in vSNP and in Kraken ID Parse.
                  {shared.writable || !shared.readable ? null : " A database you add is yours only."}
                </div>
                {shared.readable === false ? <><div className="kdb-line kdb-bad">{shared.reason}</div><FixBox fix={shared.fix} /></> : null}
              </>
            ) : null}
          </div>
        );
      })}
      {store.databases.some((d) => !usable(d)) ? <div><CheckAgain store={store} /></div> : null}
    </div>
  );
}

// Dropdown, notes and, behind Manage…, the manager. With nothing to choose the
// manager is simply open: adding one is the only thing left to do. It stays open
// after an add, which says there what was added and for whom.
export default function KrakenDbPicker({ store, value, onChange, disabled, browse }) {
  const [open, setOpen] = useState(false);
  if (!store.loaded && !store.loadError) {
    return <div className="form-hint">Reading the list of databases… <Elapsed since={store.since || undefined} /></div>;
  }
  const none = store.loaded && !store.databases.some(usable);
  const showManager = open || none;
  return (
    <div className="target-picker">
      {store.databases.length ? (
        <div className="row tight">
          <KrakenDbSelect store={store} value={value} onChange={onChange} disabled={disabled} />
          {none ? null : (
            <button type="button" className={`ghost${open ? " action" : ""}`} aria-expanded={open}
              onClick={() => setOpen((x) => !x)} title="Add or remove Kraken2 databases">
              {open ? "Done" : "Manage…"}
            </button>
          )}
        </div>
      ) : store.loaded ? (
        <div className="kdb-line">There is no Kraken2 database here yet. Add one to run Kraken.</div>
      ) : null}
      <KrakenDbNotes store={store} value={value} brief={showManager} />
      {showManager ? (
        <KrakenDbManager store={store} active={value} onAdded={(p) => { setOpen(true); onChange(p); }} browse={browse} disabled={disabled} />
      ) : null}
    </div>
  );
}
