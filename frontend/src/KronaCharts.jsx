import { useEffect, useState } from "react";

// The Krona buttons of one sample's Files panel: one per Kraken database the
// sample was run against, each named for it.
//
// A chart's file name carries only the time of its run, so the server says
// which database made each one (/kraken/samples/{s}/charts; how it knows is in
// backend/app/kraken_charts.py). A database run twice shows its newest chart;
// the older ones stay in Open Folder. A chart whose database was not recorded
// keeps a button of its own, named by when it ran, never by a guessed database.
//
// The list is read when the panel opens and again after each Kraken run ends
// (refreshKey), so a run with a second database adds its button without the
// project being opened again.
export default function KronaCharts({ apiBase, project, sample, open, refreshKey }) {
  const [charts, setCharts] = useState(null); // null: not read yet

  useEffect(() => {
    if (!open || !project || !sample) return undefined;
    let live = true;
    fetch(`${apiBase}/api/projects/${encodeURIComponent(project)}/kraken/samples/${encodeURIComponent(sample)}/charts`,
      { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => { if (live && d) setCharts(d.charts || []); })
      .catch(() => {});
    return () => { live = false; };
  }, [apiBase, project, sample, open, refreshKey]);

  const krona = `${apiBase}/api/projects/${encodeURIComponent(project)}/kraken/samples/${encodeURIComponent(sample)}/krona`;

  // Until the list is in, the one button there always was: it opens the newest.
  if (charts === null) {
    return (
      <a className="ghost action" href={krona} target="_blank" rel="noopener noreferrer"
         title="Open the interactive Krona chart from this sample's newest Kraken run">
        📊 Krona
      </a>
    );
  }
  if (!charts.length) {
    return (
      <span className="muted krona-none"
            title="This sample has a Kraken folder but no Krona chart in it: the run stopped or failed before the chart was made. Run Kraken ID again, or look in Open Folder.">
        No Krona chart
      </span>
    );
  }

  const shown = [];
  const runsPerDb = {};
  for (const c of charts) { // newest first
    if (!c.database) { shown.push(c); continue; }
    runsPerDb[c.database] = (runsPerDb[c.database] || 0) + 1;
    if (runsPerDb[c.database] === 1) shown.push(c);
  }
  return shown.map((c) => {
    const others = c.database ? runsPerDb[c.database] - 1 : 0;
    const title = c.database
      ? `Krona chart from the Kraken run of ${c.run_at} with the ${c.database} database. Opens in a new tab.`
        + (others ? ` The newest of ${others + 1} runs with this database; the earlier charts are in Open Folder.` : "")
      : `Krona chart from the Kraken run of ${c.run_at}. Which database it used was not recorded, so it is named by its date. Opens in a new tab.`;
    return (
      <a key={c.relpath} className="ghost action krona-db" href={`${krona}?chart=${encodeURIComponent(c.relpath)}`}
         target="_blank" rel="noopener noreferrer" title={title}>
        <span>📊 Krona</span>
        <span className="krona-db-name">{c.database || c.run_at}</span>
      </a>
    );
  });
}
