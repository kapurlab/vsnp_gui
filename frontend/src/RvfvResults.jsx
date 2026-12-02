import { useCallback, useEffect, useRef, useState } from "react";

const knownSegments = { NC_014397: "L", NC_014396: "M", NC_014395: "S" };
const text = (value, fallback = "Not recorded") => value == null || value === "" ? fallback : String(value);
const percent = (value) => value != null && Number.isFinite(Number(value)) ? `${Number(value).toFixed(1)}%` : "Not recorded";

export default function RvfvResults({ apiBase, project, refreshKey, busy = false }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [job, setJob] = useState("");
  const [message, setMessage] = useState("");
  const [filter, setFilter] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const generation = useRef(0);
  const base = `${apiBase}/api/projects/${encodeURIComponent(project)}/rvfv`;
  const refresh = useCallback(async (signal) => {
    try {
      const response = await fetch(`${base}/results`, { signal });
      if (!response.ok) throw new Error(`Could not read saved RVFV results (${response.status})`);
      const result = await response.json();
      if (!signal?.aborted) { setData(result); setError(""); }
    } catch (e) { if (e.name !== "AbortError") setError(e.message); }
  }, [base]);
  useEffect(() => {
    generation.current += 1;
    setData(null); setJob(""); setMessage(""); setFilter(""); setSubmitting(false);
    const controller = new AbortController(); refresh(controller.signal);
    return () => controller.abort();
  }, [refresh]);
  useEffect(() => {
    const controller = new AbortController(); refresh(controller.signal);
    return () => controller.abort();
  }, [refresh, refreshKey]);
  useEffect(() => {
    if (!job) return;
    const controller = new AbortController();
    let timer;
    async function poll() {
      try {
        const response = await fetch(`${apiBase}/api/jobs/${encodeURIComponent(job)}`, { signal: controller.signal });
        if (!response.ok) throw new Error(`Report job status unavailable (${response.status})`);
        const status = await response.json();
        if (["succeeded", "failed", "cancelled"].includes(status.status)) {
          setMessage(status.status === "succeeded" ? "Sample and run reports updated." : `Report job ${status.status}. HTML may be available; check the job log for PDF or rendering errors.`);
          setJob(""); await refresh(controller.signal); return;
        }
        setMessage(`Report generation ${status.status || "running"}. Saved analysis is unchanged.`);
        timer = setTimeout(poll, 2000);
      } catch (e) {
        if (e.name !== "AbortError") { setError(e.message); timer = setTimeout(poll, 5000); }
      }
    }
    poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [job, apiBase, refresh]);
  async function generate() {
    const current = generation.current;
    setSubmitting(true); setError("");
    try {
      const response = await fetch(`${base}/reports`, { method: "POST" });
      if (!response.ok) throw new Error(`Could not generate reports (${response.status})`);
      const result = await response.json();
      if (current === generation.current) { setJob(result.job_id); setMessage("Generating reports from saved results…"); }
    } catch (e) { if (current === generation.current) setError(e.message); }
    finally { if (current === generation.current) setSubmitting(false); }
  }
  function reportLinks(sample, available = {}) {
    const stem = sample ? `step1/${encodeURIComponent(sample)}/${encodeURIComponent(sample)}_RVFV_report` : `${encodeURIComponent(project)}_RVFV_run_report`;
    return ["html", "pdf"].map(ext => available[ext]
      ? <a key={ext} href={`${base}/reports/${stem}.${ext}`} target="_blank" rel="noopener noreferrer" style={{ marginRight: 10, color: "var(--accent)" }}>{ext.toUpperCase()}</a>
      : <span key={ext} className="muted" style={{ marginRight: 10 }}>{ext.toUpperCase()} unavailable</span>);
  }
  const samples = data?.samples || [];
  const lineageCounts = {};
  const concordanceCounts = {};
  for (const row of samples) {
    const label = row.gn?.status === "typed" && row.gn?.lineage ? row.gn.lineage : "No marker call";
    lineageCounts[label] = (lineageCounts[label] || 0) + 1;
    const concordance = row.concordance || "Not assessed";
    concordanceCounts[concordance] = (concordanceCounts[concordance] || 0) + 1;
  }
  const rows = (data?.samples || []).filter(row => row.sample.toLowerCase().includes(filter.toLowerCase()));
  return <section data-testid="rvfv-results" style={{ border: "1px solid #b97824", borderRadius: 8, padding: 16, margin: "16px 0", overflowWrap: "anywhere" }}>
    <h3 style={{ marginTop: 0 }}>RVFV typing &amp; phylogenetic context <span style={{ background: "var(--badge-warning-bg)", color: "var(--badge-warning-fg)", fontSize: "0.8em", padding: "2px 7px", borderRadius: 4, marginLeft: 8 }}>Experimental</span></h3>
    <p>Not clinically validated. These views display saved results; generating reports does not rerun typing or phylogenetics.</p>
    {data?.report_context && <p style={{ borderLeft: "3px solid #b97824", paddingLeft: 12 }}><strong>Data source:</strong> {data.report_context}</p>}
    <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 16 }}>
      <div><strong>Stage 1 · Mapping and recovery</strong><p>Coordinate reference, sequencing provenance, and L/M/S recovery. Mapping success is not lineage confidence.</p></div>
      <div><strong>Stage 2 · Typing</strong><p>Saved M/Gn marker-panel call, followed by any separately saved L/M/S assignments. Each retains its scheme, panel, and evidence.</p></div>
      <div><strong>Then · Phylogenetic context</strong><p>Reports render existing trees and recorded support. Matching labels do not establish transmission; discordance alone is not a reassortment diagnosis.</p></div>
    </div>
    <div className="row" style={{ gap: 12, flexWrap: "wrap", alignItems: "center" }}>
      <button onClick={generate} disabled={busy || !!job || submitting}>Generate sample + run reports</button>
      <button className="ghost" onClick={() => refresh()}>Refresh saved results</button>
      <span>Run report: {reportLinks(null, data?.reports)}</span>
    </div>
    {message && <p role="status">{message}{job ? ` Job ${job}` : ""}</p>}
    {error && <p role="alert" className="note error">{error}</p>}
    <p className="muted">{data ? `${data.samples.length} sample folders; missing results remain in the total.` : "Loading saved results…"} L/M/S below refer to full-segment assignments, separate from M/Gn. Confidence labels are shown as saved, not calculated here.</p>
    <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(230px, 1fr))", gap: 16 }}>
      <div><h4>Saved M/Gn lineage counts</h4><ul>{Object.entries(lineageCounts).sort(([a], [b]) => a.localeCompare(b)).map(([label, count]) => <li key={label}>{label}: <strong>{count}</strong></li>)}</ul></div>
      <div><h4>Cross-segment concordance</h4><ul>{Object.entries(concordanceCounts).map(([label, count]) => <li key={label}>{label}: <strong>{count}</strong></li>)}</ul><p className="muted">Missing, unresolved and conflicting evidence remain distinct. Discordance requires review; it is not a reassortment diagnosis.</p></div>
    </div>
    <details style={{ margin: "16px 0" }}><summary>Saved trees, panel context and branch support</summary>
      <p>Displays the recorded comparison only. Panel membership and published context are shown only when included in the saved tree and metadata. Branch support is separate from assignment confidence.</p>
      <a href={`${base}/trees`} target="_blank" rel="noopener noreferrer">Open saved trees in a full page</a>
      <iframe key={base} src={`${base}/trees`} title="Saved RVFV trees and branch support" loading="lazy" sandbox="allow-same-origin" style={{ width: "100%", height: 640, border: "1px solid var(--border)", background: "white", marginTop: 12 }} />
    </details>
    <label>Find sample <input value={filter} onChange={e => setFilter(e.target.value)} placeholder="Sample name" /></label>
    <div style={{ overflowX: "auto", maxHeight: 520, marginTop: 12 }}>
      <table style={{ width: "100%", minWidth: 1060, tableLayout: "fixed", fontSize: "0.9em" }}><colgroup>{[240, 130, 160, 160, 160, 210].map((width, i) => <col key={i} style={{ width }} />)}</colgroup><thead><tr>{["Sample / report", "Saved M/Gn", "L assignment", "M assignment", "S assignment", "Concordance"].map(h => <th key={h}>{h}</th>)}</tr></thead>
      <tbody>{rows.map(row => {
        const records = row.segment_typing.records;
        const gn = row.gn || {};
        const recovery = Object.fromEntries((row.consensus?.segments || []).map(s => [s.segment || knownSegments[String(s.chrom).split(".")[0]], s.called_percent]));
        return <tr key={row.sample} style={{ verticalAlign: "top" }}>
          <td style={{ minWidth: 190, padding: 8 }}><strong>{row.sample}</strong><div>{reportLinks(row.sample, row.reports)}</div>
            {row.report_stale && <div style={{ background: "var(--badge-warning-bg)", color: "var(--badge-warning-fg)", padding: 4 }}>Saved results changed; regenerate report</div>}
            <details><summary>Evidence and provenance</summary>
              <p><b>Mapping reference:</b> {text(row.consensus?.reference)}<br/><b>Called:</b> {['L','M','S'].map(s => `${s} ${percent(recovery[s])}`).join(' · ')}</p>
              <p><b>Gn scheme:</b> {text(gn.scheme)}<br/><b>Panel digest:</b> {text(gn.panel?.digest)}<br/><b>Identity:</b> {percent(gn.best?.identity)} · <b>Margin:</b> {text(gn.margin)} bits<br/><b>Reason:</b> {text(gn.reason)}</p>
              <p><b>Segment source:</b> {text(row.segment_typing.analysis_context)}<br/><b>Scheme:</b> {text(row.segment_typing.scheme)}<br/><b>Policy:</b> {text(row.segment_typing.policy_version)}</p>
              {records.map(r => <p key={r.segment}><b>{r.segment}:</b> {text(r.reason)}<br/>Candidate: {text(r.candidate, "None")} · Accession: {text(r.accession)}</p>)}
            </details>
          </td>
          <td style={{ padding: 8 }}>{gn.status === 'typed' && gn.lineage ? gn.lineage : 'No call'}<div className="muted">{text(gn.status, 'No saved result')}</div>{gn.reason && <div>{gn.reason}</div>}</td>
          {records.map(r => <td key={r.segment} style={{ padding: 8, minWidth: 130 }}><strong>{r.status === 'assigned' && r.assignment ? r.assignment : 'Unassigned'}</strong><div>{text(r.confidence, 'Not assessed')}</div><div className="muted">{text(r.status, 'Unavailable')}</div></td>)}
          <td style={{ padding: 8 }}>{row.concordance}{row.segment_typing.report_warnings?.map(w => <p key={w} style={{ background: "var(--badge-warning-bg)", color: "var(--badge-warning-fg)", padding: 4 }}>{w}</p>)}</td>
        </tr>;
      })}</tbody></table>
      {data && !rows.length && <p>No matching sample folders.</p>}
    </div>
  </section>;
}
