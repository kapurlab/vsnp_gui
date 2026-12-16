import { useEffect, useMemo, useRef, useState } from "react";
import Elapsed from "./Elapsed.jsx";
import FmdvTreeProgress from "./FmdvTreeProgress.jsx";

// The VP1 tree button for an FMDV project. POST fmdv/vp1_tree starts
// bin/fmdv_vp1_tree.py as a background job (mafft alignment of the samples'
// VP1 against the serotype's panel and context set, then raxmlHPC or iqtree);
// the tree lands under step2/<stamp>_VP1-tree[-SEROTYPE]/ and the Step 2
// Results list shows it like any comparison. One serotype per tree: the
// VP1 of two serotypes differ too much for one alignment to mean anything.
//
// `building` is true while Step 2 Results lists a VP1 tree of this project as
// running. This button knew only about a build IT had started, in this tab:
// after a reload it read "Build VP1 tree" again beside a build still going,
// and a second click started a second RAxML on the same cores.
//
// Two ways to run RAxML, one control. "Fast" is the rapid bootstrap under
// the CAT approximation (GTRCAT), RAxML's recommended mode for large
// alignments, with 50 bootstraps; "Thorough" is the same run under GTRGAMMA
// with 100. On the same 230-sequence alignment the thorough tree took 151 s
// and the fast one 70 s on a 128-thread server, and the demonstration site
// runs about 4.6 times slower, which made the thorough tree too long to
// watch. Picking a mode sets its bootstrap count; the count can then be
// changed on its own.
const TREE_MODES = {
  fast: { label: "Fast (GTRCAT)", bootstraps: 50,
    title: "RAxML's rapid bootstrap under the CAT approximation of rate variation: the bootstraps and the search run under CAT and the final tree is scored under GAMMA. Several times faster than the thorough run on a tree of a few hundred sequences, with the same lineages." },
  thorough: { label: "Thorough (GTRGAMMA)", bootstraps: 100,
    title: "RAxML's rapid bootstrap with the search under GTRGAMMA. The run the first FMDV trees used; several times slower than the fast one." },
};

export default function FmdvVp1Tree({ apiBase, project, fmdvInfo, disabled, onDone, onLogJob, building = false }) {
  const [serotype, setSerotype] = useState("");
  const [mode, setMode] = useState("fast");
  const [bootstraps, setBootstraps] = useState(TREE_MODES.fast.bootstraps);
  const [jobId, setJobId] = useState("");
  const [status, setStatus] = useState("");
  const [msg, setMsg] = useState("");
  // The project whose tree was asked for and not yet answered, so the button
  // says so from the click rather than once the server has started the job.
  const [starting, setStarting] = useState("");
  const pollRef = useRef(null);
  const projectRef = useRef(project);
  projectRef.current = project;

  // Serotypes present among the samples Step 1 placed, plus the sequences
  // imported without reads (their serotype is the one entered at import),
  // with counts.
  const serotypes = useMemo(() => {
    const n = {};
    for (const c of Object.values(fmdvInfo?.chosen || {})) {
      if (c?.serotype) n[c.serotype] = (n[c.serotype] || 0) + 1;
    }
    for (const [name, imp] of Object.entries(fmdvInfo?.imports || {})) {
      if (imp?.serotype && !fmdvInfo?.chosen?.[name]) n[imp.serotype] = (n[imp.serotype] || 0) + 1;
    }
    // Most samples first, so the default tree is the one most of the run is in.
    return Object.entries(n).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  }, [fmdvInfo]);

  useEffect(() => {
    setJobId(""); setStatus(""); setMsg("");
  }, [project]);

  useEffect(() => {
    // Default to the only serotype, or the first when the choice is stale.
    if (serotypes.length && !serotypes.some(([s]) => s === serotype)) setSerotype(serotypes[0][0]);
  }, [serotypes, serotype]);

  useEffect(() => {
    if (!jobId) return undefined;
    const tick = async () => {
      try {
        const res = await fetch(`${apiBase}/api/jobs/${jobId}`);
        if (!res.ok) return;
        const job = await res.json();
        setStatus(job.status || "");
        if (job.status && job.status !== "running" && job.status !== "queued") {
          clearInterval(pollRef.current);
          pollRef.current = null;
          setJobId("");
          if (job.status === "succeeded") {
            setMsg(`VP1 tree built${serotype ? ` for ${serotype}` : ""}. It is listed in Step 2 Results (the VP1-tree comparison).`);
          } else {
            setMsg(`VP1 tree ${job.status}. The job log says which step failed.`);
          }
          if (onDone) onDone(job);
        }
      } catch (_) { /* transient */ }
    };
    pollRef.current = setInterval(tick, 3000);
    tick();
    return () => { if (pollRef.current) clearInterval(pollRef.current); };
  }, [jobId]);

  async function start() {
    if (starting === project) return;
    setMsg("");
    setStarting(project);
    try {
      const res = await fetch(`${apiBase}/api/projects/${encodeURIComponent(project)}/fmdv/vp1_tree`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ serotype, mode, bootstraps: Math.max(0, Math.min(1000, Math.round(Number(bootstraps) || 0))) }),
      });
      const body = await res.json().catch(() => ({}));
      if (projectRef.current !== project) return;  // another project is on screen now
      if (!res.ok) { setMsg(body.detail || `HTTP ${res.status}`); return; }
      setJobId(body.job_id);
      // Live Logs follows this build. It shows whichever job was last
      // attached to it, so during a tree build it was still showing the Step
      // 2 comparison that ran before — lines about a finished run, under a
      // tree that was still working (Ames HPC, 2026-11-20).
      if (onLogJob) onLogJob(body.job_id);
      // Step 2 Results lists the run as soon as its folder exists, marked
      // running. Without this it went on saying "No VP1 tree yet" for the
      // whole build, beside a button that said Building.
      if (onDone) setTimeout(() => onDone({ status: "running" }), 3000);
      setStatus("running");
      // No "a few minutes": that is true of one lineage and wrong by hours for
      // a serotype spread over many. The line under the button says where the
      // build is.
      const how = body.model ? ` (${body.model}, ${body.bootstraps} bootstrap${body.bootstraps === 1 ? "" : "s"}, ${body.threads} threads)` : "";
      setMsg(`Aligning VP1 of ${body.samples} sample${body.samples === 1 ? "" : "s"} with their GenBank neighbours, then building the tree with ${body.tree_tool}${how}. Minutes when the samples sit in one lineage; longer when they are spread across a serotype, because the tree then carries hundreds of GenBank records, and several times longer for the thorough run.`);
    } catch (e) {
      if (projectRef.current === project) setMsg(`VP1 tree: ${e.message || e}`);
    } finally {
      setStarting((cur) => (cur === project ? "" : cur));
    }
  }

  const tools = fmdvInfo?.vp1_tree || {};
  const asked = Boolean(project) && starting === project;
  const mine = asked || status === "running" || status === "queued";
  const running = mine || building;
  const noSamples = serotypes.length === 0;
  const why = !tools.ready
    ? "The programs that align sequences and build trees are missing from the environment. On your own computer: bin/bdtools install vsnp_gui; on a shared install: bin/bdtools update-packages vsnp_gui."
    : noSamples ? "Run Step 1 first: the tree is built from each sample's VP1 sequence."
    : running ? "A tree is already being built for this project. They run one at a time." : "";

  return (
    <div style={{ display: "flex", alignItems: "center", gap: "0.5em", flexWrap: "wrap" }}>
      <span className="muted" style={{ fontSize: "0.85em" }}>Serotype:</span>
      <select value={serotype} disabled={disabled || running || noSamples} onChange={(e) => setSerotype(e.target.value)}
        title="One tree per serotype: VP1 differs too much between serotypes for a single tree across them to mean anything.">
        {serotypes.map(([s, n]) => <option key={s} value={s}>{s} ({n} sample{n === 1 ? "" : "s"})</option>)}
        {noSamples ? <option value="">no samples yet</option> : null}
      </select>
      <span className="muted" style={{ fontSize: "0.85em" }}>Tree:</span>
      <select value={mode} disabled={disabled || running}
        onChange={(e) => { setMode(e.target.value); setBootstraps(TREE_MODES[e.target.value].bootstraps); }}
        title={TREE_MODES[mode].title}>
        {Object.entries(TREE_MODES).map(([k, m]) => <option key={k} value={k} title={m.title}>{m.label}</option>)}
      </select>
      <input type="number" min={0} max={1000} step={10} value={bootstraps} disabled={disabled || running}
        style={{ width: "4.5em" }} onChange={(e) => setBootstraps(e.target.value)}
        title="Bootstrap replicates. The support value on each branch is the share of replicates that contain it; 0 builds the best tree alone, with no support values." />
      <span className="muted" style={{ fontSize: "0.85em" }}>bootstraps</span>
      <button onClick={start} className={running ? "is-running" : ""} disabled={disabled || running || noSamples || !tools.ready || !serotype}
        title={why || `Build a tree of the ${serotype} samples with the published strains closest to them (${TREE_MODES[mode].label.toLowerCase()}, ${bootstraps} bootstraps). Minutes when the samples sit in one lineage; longer when they are spread across the serotype.`}>
        {running ? (<><span className="pulse-dot" />Building… {mine ? <Elapsed /> : null}</>) : "Build VP1 tree"}
      </button>
      {running && !asked ? <FmdvTreeProgress apiBase={apiBase} project={project} /> : null}
      {msg ? <span className="muted" style={{ fontSize: "0.85em", flexBasis: "100%" }}>{msg}</span> : null}
    </div>
  );
}
