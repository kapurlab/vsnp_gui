"""RVFV mode: everything the backend adds for a Rift Valley fever project.

A project whose project.json carries "mode": "rvfv" maps every sample to ONE
three-segment coordinate reference and answers the lineage question afterwards
from the M segment's Gn marker slice. That is the whole difference from FMDV
mode, where the reference is chosen per sample because serotypes do not align
across the capsid. RVFV needs no chooser and no primer clipping step, so Step 1
in this mode is stock vsnp3 with two scripts after it:

    bin/rvfv_consensus.py   per-segment masked consensus, then the Gn slice
    bin/rvfv_gn_type.py     the M/Gn lineage call, or a stated reason there is none

Both are run only after vsnp3 returns 0, and neither can fail a sample.

It lives in its own module so main.py gains three hook points rather than a
mode's worth of code: the Step 1 plan, the Results columns, and a router.
"""
from __future__ import annotations

import json
import html
import importlib.util
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

MODE = "rvfv"
REFERENCE = "RVFV_A_ZH-548"          # bin/rvfv_reflib.py ISOLATES[0]["safe"]
BIN_DIR = Path(__file__).resolve().parent.parent.parent / "bin"
_spec = importlib.util.spec_from_file_location("rvfv_report_state", BIN_DIR / "rvfv_report_state.py")
report_state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report_state)


def report_command(project: Path, lib: Path, *, run_only=False, python_exe="") -> str:
    """Presentation only: never invokes a caller or changes saved analysis."""
    args = [python_exe or sys.executable, str(BIN_DIR / (
        "rvfv_run_report.py" if run_only else "rvfv_sample_report.py")), "--project", str(project)]
    if not run_only:
        args += ["--lib", str(lib)]
    return shlex.join(args)


def reference_folder(lib: Path) -> Path:
    """The vsnp3 reference folder Step 1 is handed: the library's three-segment
    coordinate reference, built by `rvfv_reflib.py build`."""
    return Path(lib) / "reference_options" / REFERENCE


def library_ready(lib: Path) -> Dict[str, Any]:
    """What is present, so a caller can say which build step is missing rather
    than fail inside vsnp3."""
    lib = Path(lib)
    folder = reference_folder(lib)
    return {"library": str(lib),
            "marker": (lib / "marker.json").is_file(),
            "reference": folder.is_dir() and (folder / f"{REFERENCE}.fasta").is_file(),
            "panel": (lib / "panels" / "gn.fasta").is_file(),
            "reference_folder": str(folder)}


def panel_summary(lib: Path) -> Dict[str, Any]:
    """The panel version document and the marker interval, for the API and the
    report. Empty values rather than an error when the panel is not built."""
    lib = Path(lib)
    out: Dict[str, Any] = {"ready": False, "panel": {}, "marker": {}}
    version = lib / "panels" / "gn.json"
    marker = lib / "marker.json"
    for key, path in (("panel", version), ("marker", marker)):
        if path.is_file():
            try:
                out[key] = json.loads(path.read_text())
            except (OSError, ValueError):
                out[key] = {}
    out["ready"] = bool(out["panel"].get("records")) and bool(out["marker"].get("length"))
    # Nested under "built", not merged: library_ready's own "panel" is a flag
    # and this "panel" is the version document.
    state = library_ready(lib)
    out["library"] = state["library"]
    out["reference_folder"] = state["reference_folder"]
    out["built"] = {k: state[k] for k in ("marker", "reference", "panel")}
    return out


def step1_plan(lib: Path, python_exe: str = "") -> Tuple[str, str]:
    """(reference argument for vsnp3, the shell line that runs after a sample).

    The reference is handed over as a folder with -t, as FMDV mode does, so the
    Reference and Groups cells and Step 2's one-reference rule keep working.
    The after-sample line is indented to sit inside run_sample's success branch
    and never changes the sample's exit code."""
    folder = reference_folder(lib)
    python = python_exe or "python3"
    consensus = str(BIN_DIR / "rvfv_consensus.py")
    typer = str(BIN_DIR / "rvfv_gn_type.py")
    lib_arg = shlex.quote(str(lib))
    line = (
        "    " + shlex.quote(python) + " " + shlex.quote(consensus)
        + " --sample-dir \"$(pwd)\" --lib " + lib_arg
        + " >>\"$LOG\" 2>&1 || echo \"RVFV: consensus failed for $d\" | tee -a \"$LOG\""
        # The lineage call (blastn of the Gn slice against the versioned
        # panel). Needs BLAST+; without it the sample is left uncalled, not
        # failed, and the reason is in rvfv_gn_type.json.
        + "\n    " + shlex.quote(python) + " " + shlex.quote(typer)
        + " --sample-dir \"$(pwd)\" --lib " + lib_arg
        + " >>\"$LOG\" 2>&1 || echo \"RVFV: Gn typing failed for $d\" | tee -a \"$LOG\""
        + "\n    " + shlex.quote(python) + " " + shlex.quote(str(BIN_DIR / "rvfv_sample_report.py"))
        + " --sample-dir \"$(pwd)\" --lib " + lib_arg
        + " >>\"$LOG\" 2>&1 || echo \"RVFV: report generation failed for $d; saved analysis retained\" | tee -a \"$LOG\""
    )
    return f"-t {shlex.quote(str(folder))}", line


def flag_rows(rows: list, step1_dir: Path) -> None:
    """The Results columns for an RVFV project, read from the two JSON files
    Step 1 leaves in each sample folder.

    A call and a no-call are shown the same way: `rvfv_status` carries the
    reason when there is no lineage, and `rvfv_margin` says how far ahead of
    the next lineage the call was, so a thin call is visible as a thin call
    rather than as a confident one."""
    for row in rows:
        if not isinstance(row, dict):
            continue
        sample_dir = Path(step1_dir) / str(row.get("sample") or "")
        c = sample_dir / "rvfv_consensus.json"
        if c.is_file():
            try:
                cj = json.loads(c.read_text())
            except (OSError, ValueError):
                cj = {}
            row["rvfv_segments_called"] = cj.get("called_percent")
            row["rvfv_gn_called"] = cj.get("marker_called_percent")
            row["rvfv_segment_calls"] = ", ".join(
                f"{s.get('chrom')} {s.get('called_percent')}%" for s in (cj.get("segments") or [])
                if isinstance(s, dict))
        t = sample_dir / "rvfv_gn_type.json"
        if t.is_file():
            try:
                tj = json.loads(t.read_text())
            except (OSError, ValueError):
                tj = {}
            best = tj.get("best") or {}
            runner = tj.get("runner_up") or {}
            row["rvfv_status"] = tj.get("status")
            row["rvfv_lineage"] = tj.get("lineage")
            row["rvfv_scheme"] = tj.get("scheme")
            row["rvfv_identity"] = best.get("identity")
            row["rvfv_nearest"] = " ".join(str(x) for x in (best.get("accession"), best.get("isolate"),
                                                            best.get("country"), best.get("year")) if x)
            row["rvfv_margin"] = tj.get("margin")
            row["rvfv_runner_up"] = runner.get("lineage")
            row["rvfv_tied_lineages"] = ", ".join(tj.get("tied_lineages") or [])
            row["rvfv_informative_sites"] = tj.get("informative_sites")
            row["rvfv_panel_sites"] = tj.get("panel_variable_sites")
            row["rvfv_panel_digest"] = (tj.get("panel") or {}).get("digest")
            row["rvfv_reason"] = tj.get("reason")


def project_lineages(step1_dir: Path) -> Dict[str, Any]:
    """What a finished run says, counted: lineages called, and samples left
    unresolved or untyped with their reasons. The denominators the published
    benchmark asks for are the point, so no-calls are counted beside calls."""
    called: Dict[str, int] = {}
    no_call: List[Dict[str, str]] = []
    total = 0
    for t in sorted(Path(step1_dir).glob("*/rvfv_gn_type.json")):
        total += 1
        try:
            tj = json.loads(t.read_text())
        except (OSError, ValueError):
            continue
        if tj.get("status") == "typed" and tj.get("lineage"):
            called[tj["lineage"]] = called.get(tj["lineage"], 0) + 1
        else:
            no_call.append({"sample": tj.get("sample") or t.parent.name,
                            "status": tj.get("status") or "", "reason": tj.get("reason") or ""})
    return {"samples": total, "called": dict(sorted(called.items())), "no_call": no_call,
            "call_rate": round(sum(called.values()) / total, 3) if total else None}


def typing_ready(env_bin: str = "") -> bool:
    """Whether a lineage can actually be called: blastn on PATH, or in the
    tools environment Step 1 runs under.

    Worth its own answer because a missing BLAST+ does not fail a sample. Step
    1 writes the consensus and the marker slice, leaves the sample uncalled and
    says so only in the run log, so a panel that reported nothing but "ready"
    would be describing a run that types nothing."""
    if shutil.which("blastn"):
        return True
    return bool(env_bin) and (Path(env_bin) / "blastn").exists()


def mode_summary(project_dir: Path, lib: Path, mode: str, env_bin: str = "") -> Dict[str, Any]:
    """What the interface needs to draw the mode, for ANY project: whether this
    one is in RVFV mode, what the library has built, whether a call can be made
    at all, and the run's calls so far.

    Unlike the typing endpoints this answers for a project that is not in RVFV
    mode, because the control that turns the mode on has to be drawn before the
    mode exists."""
    out = panel_summary(lib)
    out["mode"] = MODE if mode == MODE else ""
    out["reference"] = REFERENCE
    out["typing_ready"] = typing_ready(env_bin)
    out["calls"] = project_lineages(Path(project_dir) / "step1") if mode == MODE else {}
    return out


class GnTypeRequest(BaseModel):
    force: bool = True               # recall samples that already have a result
    min_called: Optional[float] = None
    min_identity: Optional[float] = None


class RvfvModePayload(BaseModel):
    mode: Optional[str] = None       # "rvfv" to turn the mode on, "" to turn it off


def make_router(load_config: Callable[[], Dict], project_dir_for: Callable[[Dict, str], Path],
                project_mode: Callable[[Path], str], lib_for: Callable[[Dict], Path],
                start_job: Callable[..., str], tool_env: Callable[[], Dict],
                job_cwd: Path, update_meta: Callable[[Path, Dict], Dict]) -> APIRouter:
    """The RVFV endpoints, with main.py's own helpers passed in rather than
    imported, so this module does not import main and main needs one line."""
    router = APIRouter()

    def _project(project: str) -> Tuple[Dict, Path]:
        cfg = load_config()
        project_dir = project_dir_for(cfg, project)
        if not project_dir.exists():
            raise HTTPException(status_code=404, detail="Project not found")
        return cfg, project_dir

    def _rvfv_project(project: str) -> Tuple[Dict, Path]:
        cfg, project_dir = _project(project)
        if project_mode(project_dir) != MODE:
            raise HTTPException(status_code=400, detail="Not an RVFV project")
        return cfg, project_dir

    @router.get("/api/projects/{project}/rvfv")
    def rvfv_get(project: str):
        """Whether this project is in RVFV mode, what the library has built and
        what has been called. Answers for any project, since the control that
        turns the mode on is drawn from it."""
        cfg, project_dir = _project(project)
        return mode_summary(project_dir, lib_for(cfg), project_mode(project_dir),
                            (tool_env() or {}).get("env_bin", ""))

    @router.post("/api/projects/{project}/rvfv")
    def rvfv_set(project: str, payload: RvfvModePayload):
        """Turn RVFV mode on or off for a project. Turning it on does not build
        the library; the summary says what is missing."""
        cfg, project_dir = _project(project)
        if payload.mode is not None:
            m = (payload.mode or "").strip().lower()
            if m not in ("", MODE):
                raise HTTPException(status_code=400, detail=f"mode must be '{MODE}' or empty")
            current = project_mode(project_dir)
            if m == MODE and current and current != MODE:
                raise HTTPException(status_code=400, detail=(
                    f"This project is in {current} mode. Turn that off before turning RVFV mode on."))
            # Only write when something changes, so a project's file is not
            # touched by the interface merely asking.
            if m != current:
                update_meta(project_dir, {"mode": m})
        return mode_summary(project_dir, lib_for(cfg), project_mode(project_dir),
                            (tool_env() or {}).get("env_bin", ""))

    @router.post("/api/projects/{project}/rvfv/gn_type")
    def rvfv_gn_type(project: str, payload: GnTypeRequest):
        """Call every sample's M/Gn lineage (bin/rvfv_gn_type.py --project) as a
        background job: the way to type samples run before the panel existed,
        or again after the panel version changes. Step 1 calls each new sample
        itself."""
        cfg, project_dir = _rvfv_project(project)
        lib = lib_for(cfg)
        ready = library_ready(lib)
        if not ready["panel"]:
            raise HTTPException(status_code=400, detail=(
                f"No Gn panel under {lib}. Build one with bin/rvfv_reflib.py panel --lib <library>."))
        env = tool_env()
        path_parts = [env["env_bin"]] if env.get("env_bin") else []
        path_parts += [str(Path(sys.executable).parent)]
        args = [sys.executable, "-u", str(BIN_DIR / "rvfv_gn_type.py"),
                "--project", str(project_dir), "--lib", str(lib), "--threads", "8"]
        if payload.force:
            args.append("--force")
        for flag, value in (("--min-called", payload.min_called), ("--min-identity", payload.min_identity)):
            if value is not None:
                args += [flag, str(float(value))]
        command = ("PATH=" + shlex.quote(":".join([p for p in path_parts if p] + ["$PATH"])) + " "
                   + " ".join(shlex.quote(p) for p in args))
        job_id = start_job(name=f"rvfv_gn_type:{project}", command=command, cwd=job_cwd)
        return {"job_id": job_id, "library": str(lib)}

    @router.get("/api/projects/{project}/rvfv/panel")
    def rvfv_panel(project: str):
        """The panel version, the marker interval and what the run has called
        so far: the provenance a reviewer needs beside a lineage."""
        cfg, project_dir = _rvfv_project(project)
        out = panel_summary(lib_for(cfg))
        out["reference"] = REFERENCE
        out["calls"] = project_lineages(project_dir / "step1")
        return out

    @router.get("/api/projects/{project}/rvfv/results")
    def rvfv_results(project: str):
        _, project_dir = _rvfv_project(project)
        step1 = project_dir / "step1"
        samples = [report_state.sample_summary(p) for p in sorted(step1.iterdir())
                   if p.is_dir() and not p.name.startswith((".", "_"))
                   and p.resolve().is_relative_to(project_dir.resolve())] if step1.is_dir() else []
        return {"experimental": True, "notice": report_state.EXPERIMENTAL,
                "samples": samples,
                "report_context": report_state.read_json(project_dir / "project.json").get("report_context", ""),
                "reports": {ext: (project_dir / f"{project_dir.name}_RVFV_run_report.{ext}").is_file()
                            for ext in ("html", "pdf")},
                "report_status": report_state.read_json(project_dir / "rvfv_run_report_status.json")}

    @router.get("/api/projects/{project}/rvfv/trees", response_class=HTMLResponse)
    def rvfv_saved_trees(project: str):
        """Render existing trees only; never launches inference or typing."""
        _, project_dir = _rvfv_project(project)
        name = "rvfv_saved_tree_display"
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, BIN_DIR / "rvfv_report_trees.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        trees = sys.modules[name]
        step1 = project_dir / "step1"
        samples = [p.name for p in step1.iterdir() if p.is_dir()
                   and not p.name.startswith((".", "_"))
                   and p.resolve().is_relative_to(project_dir.resolve())] if step1.is_dir() else []
        support = []
        for run, tree, root, matched, meta in trees.available(project_dir, samples):
            labels = [node.name for node in trees.walk(root) if node.kids and node.name]
            support.append("<details><summary>" + html.escape(str(tree.relative_to(project_dir)))
                           + " — all saved internal-node labels</summary><p>Method: "
                           + html.escape(str(meta.get("support_method") or "Not recorded; labels are not assumed to be support"))
                           + "</p><p>" + html.escape(", ".join(labels) or "No internal-node labels recorded") + "</p></details>")
        body = "<!doctype html><html><head><meta charset='utf-8'><title>Saved RVFV trees</title><style>body{font:15px system-ui;margin:20px;color:#17242c;background:white}svg{max-width:100%;height:auto}.source{overflow-wrap:anywhere}details{margin:16px 0}</style></head><body>"
        body += "<h1>Saved phylogenetic context · Experimental</h1><p>Not clinically validated. Existing topology, labels and metadata only; no analysis is run. A missing marker tree or missing panel context is not replaced by a whole-genome tree. Branch support does not measure assignment confidence.</p>"
        body += trees.figures(project_dir, samples) + "<h2>Recorded node labels</h2>" + "".join(support) + "</body></html>"
        return HTMLResponse(body, headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox allow-same-origin", "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @router.post("/api/projects/{project}/rvfv/reports")
    def rvfv_reports_generate(project: str):
        cfg, project_dir = _rvfv_project(project)
        job_id = start_job(name=f"rvfv_reports:{project}",
                           command=report_command(project_dir, lib_for(cfg)), cwd=job_cwd,
                           category="rvfv_reports", max_concurrent=1)
        return {"job_id": job_id, "analysis_rerun": False}

    @router.get("/api/projects/{project}/rvfv/reports/{report_path:path}")
    def rvfv_report_file(project: str, report_path: str):
        _, project_dir = _rvfv_project(project)
        rel = Path(report_path)
        parts = rel.parts
        ext = rel.suffix
        valid = ext in (".html", ".pdf") and (
            len(parts) == 1 and rel.name == f"{project_dir.name}_RVFV_run_report{ext}" or
            len(parts) == 3 and parts[0] == "step1" and not parts[1].startswith((".", "_"))
            and parts[2] == f"{parts[1]}_RVFV_report{ext}")
        target = (project_dir / rel).resolve()
        if not valid or not target.is_relative_to(project_dir.resolve()) or not target.is_file():
            raise HTTPException(status_code=404, detail="Report not found")
        return FileResponse(target, media_type="text/html" if ext == ".html" else "application/pdf",
                            headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox allow-same-origin",
                                     "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    return router
