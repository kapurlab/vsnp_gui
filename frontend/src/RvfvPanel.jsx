import { useEffect, useState } from "react";

// The RVFV mode block in Step 1's Reference pane: what the library has built,
// which panel version a call is made against, and what the run has called.
//
// It is small on purpose. RVFV mode has no per-sample reference chooser and no
// scope to set, so there is nothing here to configure: the mode's own settings
// are the marker interval and the two thresholds, and both are properties of
// the panel rather than of a project. What a person needs beside a lineage is
// the provenance, so that is what this shows.
//
// A lineage label only means something together with the scheme that produced
// it and the panel version it was called against, which is why the panel digest
// is on screen rather than in a log. See docs/RVFV_MODE.md.
export default function RvfvPanel({ apiBase, project, info, busy = false, onInfo, onError }) {
  const [jobId, setJobId] = useState("");
  const [msg, setMsg] = useState("");

  useEffect(() => { setJobId(""); setMsg(""); }, [project]);

  const built = info?.built || {};
  const panel = info?.panel || {};
  const marker = info?.marker || {};
  const calls = info?.calls || {};
  const missing = ["reference", "marker", "panel"].filter((k) => !built[k]);
  // marker.json carries the interval as its parts, and the panel counts its
  // lineages as a table of lineage to record count, not as a total.
  const interval = marker.chrom && marker.start && marker.end
    ? `${marker.chrom}:${marker.start}-${marker.end}` : "";
  const lineageCount = panel.lineages && typeof panel.lineages === "object"
    ? Object.keys(panel.lineages).length
    : (typeof panel.lineages === "number" ? panel.lineages : null);

  async function recall() {
    if (!project) return;
    setMsg("");
    try {
      const res = await fetch(`${apiBase}/api/projects/${encodeURIComponent(project)}/rvfv/gn_type`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force: true }),
      });
      if (!res.ok) {
        const text = (await res.text()).slice(0, 300);
        setMsg(text);
        if (onError) onError(`RVFV typing: ${text}`);
        return;
      }
      const out = await res.json();
      setJobId(out.job_id || "");
      setMsg("Typing every sample against the panel.");
      // The calls on screen are now stale; ask for them again.
      const again = await fetch(`${apiBase}/api/projects/${encodeURIComponent(project)}/rvfv`);
      if (again.ok && onInfo) onInfo(await again.json());
    } catch (e) {
      setMsg(String(e.message || e));
      if (onError) onError(`RVFV typing: ${e.message || e}`);
    }
  }

  return (
    <div className="note" style={{ marginBottom: "0.5em" }} data-testid="rvfv-panel">
      <div style={{ fontWeight: 600, marginBottom: "0.4em" }}>Experimental RVFV workflow · not clinically validated</div>
      {missing.length ? (
        <div>
          The reference library is not built: {missing.join(", ")} missing under{" "}
          <code>{info?.library || "the library folder"}</code>. Build it with{" "}
          <code>bin/rvfv_reflib.py build --lib &lt;library&gt;</code>, then its panel with{" "}
          <code>bin/rvfv_reflib.py panel --lib &lt;library&gt;</code>. Step 1 will not start in
          this mode until both are there.
        </div>
      ) : (
        <>
          <div>
            <strong>Stage 1: mapping.</strong> Every sample is mapped to <code>{info?.reference}</code>. <strong>Stage 2: marker typing.</strong> The lineage is read from{" "}
            {interval ? <code>{interval}</code> : "the Gn marker"}
            {typeof marker.length === "number" ? `, ${marker.length} nt` : ""}, against{" "}
            {typeof panel.records === "number" ? `${panel.records} panel records` : "the panel"}
            {lineageCount ? ` covering ${lineageCount} lineages` : ""}
            {panel.scheme ? ` of the ${panel.scheme} scheme` : ""}
            {panel.digest ? <> (panel <code>{String(panel.digest).slice(0, 12)}</code>)</> : null}.
          </div>
          {info?.typing_ready === false ? (
            <div style={{ marginTop: "0.35em", fontWeight: 600 }}>
              BLAST+ is not on the path Step 1 runs under, so no lineage will be called. The
              consensus and the Gn slice are still written, and the run log says the same.
              Install BLAST+ in the tools environment, then type the samples again here.
            </div>
          ) : null}
          <div style={{ marginTop: "0.35em" }}>
            {calls.samples
              ? <>
                  {Object.keys(calls.called || {}).length
                    ? <>Called: {Object.entries(calls.called).map(([l, n]) => `${l} (${n})`).join(", ")}. </>
                    : <>No sample has a lineage yet. </>}
                  {(calls.no_call || []).length
                    ? `${calls.no_call.length} of ${calls.samples} without a call.`
                    : `All ${calls.samples} samples called.`}
                </>
              : "No samples typed yet. Step 1 types each sample as it finishes."}
          </div>
          <div className="row" style={{ marginTop: "0.4em" }}>
            <button
              className="ghost-btn"
              data-testid="rvfv-retype"
              disabled={!project || busy}
              onClick={recall}
              title="Call every sample again against the panel now installed. Use this after the panel version changes, or for samples run before the panel existed."
            >
              Retype saved Gn markers
            </button>
            {jobId ? <span className="muted" style={{ marginLeft: "0.5em" }}>job {jobId}</span> : null}
          </div>
          {(calls.no_call || []).length ? (
            <details style={{ marginTop: "0.35em" }}>
              <summary>{calls.no_call.length} without a call</summary>
              <ul style={{ margin: "0.3em 0 0 1em" }}>
                {calls.no_call.slice(0, 20).map((s) => (
                  <li key={s.sample}>{s.sample}: {s.status}{s.reason ? ` (${s.reason})` : ""}</li>
                ))}
              </ul>
              {calls.no_call.length > 20 ? <div className="muted">and {calls.no_call.length - 20} more.</div> : null}
            </details>
          ) : null}
        </>
      )}
      {msg ? <div style={{ marginTop: "0.35em" }}>{msg}</div> : null}
    </div>
  );
}
