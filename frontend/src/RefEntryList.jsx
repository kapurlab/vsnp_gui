import React, { useCallback, useEffect, useMemo, useState } from "react";
import VirtualRows from "./VirtualRows.jsx";
import Elapsed from "./Elapsed.jsx";

// The entries of one reference workbook, listed so they can be changed or
// taken out in the browser: the metadata's rows, the remove list's names, one
// group's filter positions. The workbook can still be edited in Excel
// (Download, edit, Replace); this is the other way to do it.
//
// Each item names the Excel row it was read from. The parent's onSave and
// onRemove send that row with what it held, and the server refuses if the
// file changed under the list, so an edit can never land on the wrong entry.
//
// Long lists (a metadata sheet can hold tens of thousands of rows, a group can
// filter two thousand positions) draw only the rows in view (VirtualRows); the
// filter box searches all of them, and "Select all shown" + "Remove selected"
// act on everything the filter leaves.
//
//   items    [{ key, row, values: {field: text}, flag?, flagTone? }]
//   columns  [{ field, label, mono?, editable?, placeholder?, width? }]
//   flagAt   the column a row's flag is drawn in (the first, by default)
//   onSave   async (item, values) -> true once saved (the editor then closes)
//   onRemove async (items) -> true once removed

export default function RefEntryList({
  items,
  columns,
  noun = "entry",
  nounPlural = "entries",
  writable = true,
  notWritableReason = "",
  expanded = false,
  onSave,
  onRemove,
  emptyText = "Nothing listed.",
  filterPlaceholder = "Filter…",
  label = "Entries",
  height = "14em",
  flagAt = "",
  status = "",        // what the last edit here did; "…" at the end ticks
}) {
  const [filter, setFilter] = useState("");
  const [selected, setSelected] = useState(() => new Set());
  const [editing, setEditing] = useState("");
  const [draft, setDraft] = useState({});
  // While an edit is out (its question, then the request), the buttons rest;
  // the card's status line says what is happening and ticks.
  const [busy, setBusy] = useState(null);

  // A re-read list is a new list: what was ticked may have moved or gone.
  useEffect(() => { setSelected(new Set()); }, [items]);

  const shown = useMemo(() => {
    const q = filter.trim().toLowerCase();
    if (!q) return items;
    return items.filter((it) => columns.some((c) =>
      String(it.values[c.field] ?? "").toLowerCase().includes(q))
      || String(it.flag || "").toLowerCase().includes(q));
  }, [items, columns, filter]);

  // Stable, so the list's row offsets are not recounted on every render.
  const itemKey = useCallback((it) => it.key, []);
  const isOpen = useCallback((it) => it.key === editing, [editing]);

  const picked = items.filter((it) => selected.has(it.key));
  const allShownPicked = shown.length > 0 && shown.every((it) => selected.has(it.key));
  const canEdit = writable && Boolean(onSave);
  const canRemove = writable && Boolean(onRemove);
  const editable = columns.filter((c) => c.editable);

  const toggle = (key, on) => setSelected((cur) => {
    const next = new Set(cur);
    if (on) next.add(key); else next.delete(key);
    return next;
  });
  const pickShown = (on) => setSelected((cur) => {
    const next = new Set(cur);
    for (const it of shown) { if (on) next.add(it.key); else next.delete(it.key); }
    return next;
  });

  const startEdit = (it) => {
    setEditing(it.key);
    const d = {};
    for (const c of editable) d[c.field] = String(it.values[c.field] ?? "");
    setDraft(d);
  };
  const cancelEdit = () => { setEditing(""); setDraft({}); };

  async function save(it) {
    if (busy) return;
    const changed = editable.some((c) => (draft[c.field] ?? "").trim() !== String(it.values[c.field] ?? "").trim());
    if (!changed) { cancelEdit(); return; }
    setBusy({ what: "Saving", since: Date.now() });
    try {
      const ok = await onSave(it, draft);
      if (ok) cancelEdit();
    } finally {
      setBusy(null);
    }
  }

  async function remove(list) {
    if (busy || !list.length) return;
    setBusy({ what: "Removing", since: Date.now() });
    try {
      const ok = await onRemove(list);
      if (ok) setSelected(new Set());
    } finally {
      setBusy(null);
    }
  }

  const flagField = flagAt || columns[0].field;
  // A fixed width for the buttons, so the header lines up with the rows.
  const actionsW = canEdit && editable.length && canRemove ? "9.8em" : (canEdit || canRemove ? "5em" : "0px");
  const grid = {
    display: "grid",
    gridTemplateColumns: `${canRemove ? "1.6em " : ""}${columns.map((c) => c.width || "minmax(0, 1fr)").join(" ")} ${actionsW}`,
    alignItems: "center",
    columnGap: "0.6em",
  };

  return (
    <div className={`ref-entries${expanded ? " is-expanded" : ""}`}>
      <div className="ref-entries-bar">
        <input
          type="search"
          value={filter}
          placeholder={filterPlaceholder}
          onChange={(e) => setFilter(e.target.value)}
          aria-label={`Filter the ${nounPlural}`}
          className="ref-entries-filter"
        />
        <span className="muted ref-entries-count">
          {filter.trim() ? `${shown.length} of ${items.length}` : `${items.length} ${items.length === 1 ? noun : nounPlural}`}
        </span>
        {canRemove && picked.length > 0 ? (
          <>
            <button type="button" className="ghost action ref-remove-picked" disabled={Boolean(busy)}
              onClick={() => remove(picked)}
              title={`Take the ${picked.length} ticked ${picked.length === 1 ? noun : nounPlural} out of the file`}>
              Remove {picked.length} selected
            </button>
            <button type="button" className="ghost action" disabled={Boolean(busy)}
              onClick={() => setSelected(new Set())}>
              Clear selection
            </button>
          </>
        ) : null}
      </div>
      {status ? (
        <div className="note ref-entries-status">
          {status}{status.endsWith("…") ? <> <Elapsed /></> : null}
        </div>
      ) : null}
      {!writable && notWritableReason ? (
        <div className="note warning" style={{fontSize:"0.82em", margin:"0.3em 0"}}>
          Read-only: {notWritableReason}
        </div>
      ) : null}
      <div className="ref-entries-head" style={grid} role="row">
        {canRemove ? (
          <input type="checkbox" checked={allShownPicked} disabled={!shown.length || Boolean(busy)}
            onChange={(e) => pickShown(e.target.checked)}
            aria-label={`Select all ${shown.length} shown`}
            title={`Select all ${shown.length} shown`} />
        ) : null}
        {columns.map((c) => <span key={c.field}>{c.label}</span>)}
        <span />
      </div>
      <VirtualRows
        className="ref-entries-rows"
        style={expanded ? undefined : { maxHeight: height }}
        items={shown}
        itemKey={itemKey}
        isOpen={isOpen}
        resetKey={filter}
        aria-label={label}
        empty={<div className="muted ref-entries-empty">{items.length ? "No match for the filter." : emptyText}</div>}
        renderItem={(it) => {
          const isEditing = it.key === editing;
          return (
            <div className={`ref-entries-row${selected.has(it.key) ? " is-picked" : ""}${isEditing ? " is-editing" : ""}`} style={grid}>
              {canRemove ? (
                <input type="checkbox" checked={selected.has(it.key)} disabled={Boolean(busy)}
                  onChange={(e) => toggle(it.key, e.target.checked)}
                  aria-label={`Select ${it.values[columns[0].field]}`} />
              ) : null}
              {columns.map((c) => (
                <span key={c.field} className={`ref-entries-cell${c.mono ? " mono" : ""}`}
                  title={[String(it.values[c.field] ?? ""), c.field === flagField ? it.flag : ""].filter(Boolean).join(" — ")}>
                  {isEditing && c.editable ? (
                    <input
                      value={draft[c.field] ?? ""}
                      placeholder={c.placeholder || c.label}
                      autoFocus={c === editable[0]}
                      onChange={(e) => setDraft((d) => ({ ...d, [c.field]: e.target.value }))}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") { e.preventDefault(); save(it); }
                        if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); cancelEdit(); }
                      }}
                      aria-label={c.label}
                      className={c.mono ? "mono" : ""}
                    />
                  ) : (
                    <>
                      {String(it.values[c.field] ?? "")
                        || (c.field === flagField && it.flag ? null : <span className="muted">—</span>)}
                      {c.field === flagField && it.flag ? (
                        <span className={`ref-entries-flag${it.flagTone === "warn" ? " warn" : ""}${String(it.values[c.field] ?? "") ? "" : " alone"}`}>{it.flag}</span>
                      ) : null}
                    </>
                  )}
                </span>
              ))}
              <span className="ref-entries-actions">
                {isEditing ? (
                  <>
                    <button type="button" className="action" disabled={Boolean(busy)} onClick={() => save(it)}>Save</button>
                    <button type="button" className="ghost action" disabled={Boolean(busy)} onClick={cancelEdit}>Cancel</button>
                  </>
                ) : (
                  <>
                    {canEdit && editable.length ? (
                      <button type="button" className="ghost action" disabled={Boolean(busy) || Boolean(editing)}
                        onClick={() => startEdit(it)} title={`Change this ${noun} in the file`}>Edit</button>
                    ) : null}
                    {canRemove ? (
                      <button type="button" className="ghost action" disabled={Boolean(busy) || Boolean(editing)}
                        onClick={() => remove([it])} title={`Take this ${noun} out of the file`}>Remove</button>
                    ) : null}
                  </>
                )}
              </span>
            </div>
          );
        }}
      />
    </div>
  );
}
