import React, { useState } from "react";
import Elapsed from "./Elapsed.jsx";

/**
 * The Kraken runs that are out of sight, one chip each, stacked in the corner
 * with the oldest at the top. A chip opens its own run's window.
 *
 * Each sample's run is its own: starting a second one used to take over the
 * single chip, and the first could not be reached again until it finished.
 * A run that failed out of sight keeps its chip, so it does not just vanish;
 * opening it shows the log, and closing that window puts it away.
 *
 * Past a few, a line under them says how many there are (the stack scrolls
 * rather than climb the page, so some may be out of view) and folds them away.
 */
const FOLD_FROM = 4;

export default function KrakenRunStack({ runs, openKey, onOpen }) {
  const [folded, setFolded] = useState(false);
  const shown = Object.entries(runs)
    .filter(([key, run]) => key !== openKey && (run.running || run.status === "failed"))
    .sort(([, a], [, b]) => new Date(a.startedAt) - new Date(b.startedAt));
  if (!shown.length) return null;
  const foldable = shown.length >= FOLD_FROM;
  const failed = shown.filter(([, run]) => !run.running).length;
  const chips = (
    <div className="kraken-stack-runs">
      {shown.map(([key, run]) => (
        <button
          key={key}
          className={run.running ? "ghost kraken-chip" : "ghost kraken-chip is-failed"}
          onClick={() => onOpen(key)}
          title={`${run.sample} (project ${run.project}): ${run.running
            ? "Kraken is running. Click to see its log or stop it."
            : "this Kraken run failed. Click to see why."}`}
        >
          {run.running ? <span className="pulse-dot" /> : null}
          <span className="kraken-chip-name">🧬 Kraken: {run.sample}</span>
          {run.running
            ? <span>— {run.stopping ? "stopping…" : "running…"} <Elapsed since={run.startedAt} /> (view)</span>
            : <span>— failed (view)</span>}
        </button>
      ))}
    </div>
  );
  return (
    <div className="kraken-stack">
      {foldable && folded ? null : chips}
      {foldable ? (
        <button className="ghost kraken-chip" onClick={() => setFolded(!folded)} aria-expanded={!folded}>
          {failed < shown.length ? <span className="pulse-dot" /> : null}
          {shown.length} Kraken runs{failed ? `, ${failed} failed` : ""} ({folded ? "show" : "hide"})
        </button>
      ) : null}
    </div>
  );
}
