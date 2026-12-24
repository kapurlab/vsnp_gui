from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Query, Request
from fastapi.responses import Response, FileResponse, HTMLResponse, JSONResponse
from fastapi.responses import StreamingResponse
from fastapi.encoders import jsonable_encoder
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
from pathlib import Path
from urllib.parse import quote
from typing import List, Literal, Optional, Dict, Any, Set, Tuple
import zipfile
import csv
import fnmatch
import io
import socket
import json
import errno
import os
import time
from stat import S_ISREG
import subprocess
import shutil
import gzip
import signal
import sys
import logging
import shlex
import re
import hashlib
import functools
import tempfile
import threading
from datetime import datetime as _dt, timezone as _timezone

# Serializes Step 1 dispatch so a fast double-click can't start two batches
# that race over the same per-sample dirs. The check ("is a job already
# running?") and the claim (write .step1_job_id) span ~200 lines; without this
# lock both requests pass the check before either claims. uvicorn runs
# single-process here, so a threading.Lock is sufficient.
_STEP1_DISPATCH_LOCK = threading.Lock()

# Per-sample status cache for the Step 1 status endpoint. A terminal sample
# (complete or error) is re-derived only when its directory changes: the key
# is the sample dir's own mtime, which every run moves — the batch removes
# alignment_*/ before it starts, vsnp3 writes a new timestamped stats workbook
# when it finishes, and the batch touches the directory after writing
# exit_code so that a failed re-run that left nothing new behind is seen too.
# That one mtime comes from the listing every request of a project switch
# shares (step1_index), so a poll over a mostly-finished project costs nothing
# per sample beyond that listing, instead of re-globbing every sample's whole
# output tree every 5 seconds (what tripped "Failed to load Step 1 status").
# It used to be keyed on .provenance/exit_code's mtime, which cost a stat per
# sample per poll of its own and left every sample completed from the command
# line (no sentinel) uncached and re-listed on every poll.
# Maps sample_dir path -> (dir_mtime_ns, cached_entry_without_in_vcfs_folder).
# Access is under the GIL from the sync-endpoint threadpool; dict get/set are
# atomic enough that no extra lock is warranted.
_STEP1_STATUS_CACHE: Dict[str, tuple] = {}

# The same answers on disk, in <project>/step1/, so a backend that has just
# started — every Open OnDemand launch — does not list every sample dir to
# rebuild them. Keyed per sample on the sample dir's mtime, which notices a
# change made while no backend was watching (outputs deleted, a re-run's
# cleanup, a finished run). Version 2: version 1 carried the exit_code mtime
# as a second key.
_STEP1_STATUS_DISK_BASENAME = ".step1_status_cache.json"
_STEP1_STATUS_DISK_VERSION = 2
# step1 dir -> ((size, mtime_ns) of the file, its samples), so a poll only
# re-reads the file when it changed.
_STEP1_STATUS_DISK_MEMO: Dict[str, Tuple[tuple, Dict[str, list]]] = {}
# `reason` is cached with the rest: for a terminal sample it is fixed text
# (the error hint, or the note on a sample aligned before this GUI), and
# re-deriving it for a cached entry dropped that note.
_STEP1_STATUS_FIELDS = ("status", "has_log", "has_outputs", "has_zc_vcf", "reason")


def _step1_status_disk_load(step1_dir: Path) -> Dict[str, list]:
    path = step1_dir / _STEP1_STATUS_DISK_BASENAME
    try:
        st = path.stat()
    except OSError:
        return {}
    sig = (st.st_size, st.st_mtime_ns)
    hit = _STEP1_STATUS_DISK_MEMO.get(str(step1_dir))
    if hit is not None and hit[0] == sig:
        return hit[1]
    samples: Dict[str, list] = {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") == _STEP1_STATUS_DISK_VERSION and isinstance(data.get("samples"), dict):
            samples = data["samples"]
    except Exception:
        samples = {}
    _STEP1_STATUS_DISK_MEMO[str(step1_dir)] = (sig, samples)
    return samples


def _step1_status_disk_save(step1_dir: Path, updates: Dict[str, list], present: set) -> None:
    """Merge `updates` into the file, atomically, dropping samples no longer in
    `present`. Best-effort: a project this user cannot write simply stays
    uncached, and nothing depends on the file."""
    if not updates:
        return
    path = step1_dir / _STEP1_STATUS_DISK_BASENAME
    tmp = None
    try:
        merged = {k: v for k, v in _step1_status_disk_load(step1_dir).items() if k in present}
        merged.update(updates)
        fd, tmp = tempfile.mkstemp(prefix=_STEP1_STATUS_DISK_BASENAME + ".", dir=str(step1_dir))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": _STEP1_STATUS_DISK_VERSION, "samples": merged}, fh)
        os.replace(tmp, path)
        tmp = None
        try:
            os.chmod(path, 0o664)  # share the cache with the project's group
        except OSError:
            pass
        step1_index.touched(step1_dir)
    except Exception:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass
    _STEP1_STATUS_DISK_MEMO.pop(str(step1_dir), None)


def _forget_step1_caches(step1_dir: Path) -> None:
    """Drop every remembered answer about this project's Step 1 folder.

    Switching reference-choice sets (app.step1_sets) moves finished results in
    and out of the sample folders. Every cache here is keyed on a sample
    folder's own mtime, which such a move changes, so this is belt and braces —
    except for the QC rows, which are held in memory per step1 folder and would
    otherwise keep showing the set that has just been put away.
    """
    prefix = str(step1_dir) + os.sep
    for key in [k for k in _STEP1_STATUS_CACHE if k.startswith(prefix)]:
        _STEP1_STATUS_CACHE.pop(key, None)
    _STEP1_STATUS_DISK_MEMO.pop(str(step1_dir), None)
    try:
        step1_index.invalidate(step1_dir)
    except Exception:  # a cache that cannot be cleared must not fail a run
        pass
    with _QC_STATE_LOCK:
        _QC_SCANS.pop(str(step1_dir), None)


def _step1_status_from_disk(stored: Any, dir_mtime: Optional[int]) -> Optional[Dict[str, Any]]:
    """The cached fields of one stored sample, when its key still matches."""
    if not (isinstance(stored, list) and len(stored) == 2 and dir_mtime is not None):
        return None
    if stored[0] != dir_mtime or not isinstance(stored[1], dict):
        return None
    fields = stored[1]
    if fields.get("status") not in ("complete", "error"):
        return None
    if not all(isinstance(fields.get(k), bool) for k in ("has_log", "has_outputs", "has_zc_vcf")):
        return None
    if not isinstance(fields.get("reason"), str):
        return None
    return {k: fields[k] for k in _STEP1_STATUS_FIELDS}

from app.config import (
    load_config, save_config, SITE_ROOT, TOOLS_ROOT, DB_ROOT, DB_ROOTS, CONFIG_PATH,
    apply_site_paths, set_path_override, site_path_defaults, fmdv_reflib, fmdv_reflib_candidates,
)
from app.jobs import JobManager
from app import name_aliases
from app.request_safety import install_request_safety
from app import qc_verdict
from app import provenance_writer
from app import step1_staging
from app import ont_import
from app import seq_import
from app import fmdv_tree_progress
from app import duration
from app import kraken_charts
from app import ref_contigs
from app import vp1_exclusions
from app import vp1_groups
from app import igv_annotation
from app import sample_groups
from app import step1_index
from app import step1_sets
from app import stats_workbooks
from app.fanout import fan_out
from app.step2_staging import removal_keys, removals_that_bite, stage_step2_vcfs, vsnp3_would_remove
from app.step2_inventory import (
    Entry, db_entries, duplicate_samples, is_analyzable, is_db_vcf, import_tail, sample_of,
)
from app.step2_reconcile import reconcile as _reconcile_run
from app.projects import (
    create_project,
    list_projects,
    ensure_project_dirs,
    archive_project,
    # delete_project is deliberately NOT imported — see the note where the
    # delete route used to be. Nothing served over HTTP may remove a project.
    update_project_meta,
    projects_root_problem,
    resolve_project_dir,
    vcf_db_dir,
    SCOPE_PERSONAL,
    SCOPE_SHARED,
)
from app.refs import (
    list_references,
    reference_roots,
    find_gff_for_fasta,
    seed_site_list,
    move_own_home_entries,
    survey as reference_survey,
    site_list_status,
    add_reference_location,
    remove_reference_location,
    unresolved_reference_message,
    install_list_file,
    stored_in as reference_lists_stored_in,
    os_error_text,
    SiteListRefused,
    PERSONAL as REF_PERSONAL,
)
from app.sra import (expand_accessions, expand_accessions_with_mapping, build_download_script,
                     SRAExpansionError, write_crosswalk_tsv,
                     is_valid_accession as sra_is_valid_accession,
                     progress_summary as sra_progress_summary)
from app.posthoc import (
    LEGACY_SUBDIR as POSTHOC_LEGACY_SUBDIR,
    get_tool as posthoc_get_tool,
    list_tools as posthoc_list_tools,
    output_path as posthoc_output_path,
    tool_status as posthoc_tool_status,
)

app = FastAPI(title="vSNP GUI API")
logger = logging.getLogger("uvicorn.error")

install_request_safety(app)


def _failure_reason(exc: BaseException) -> str:
    """One line for the screen: what went wrong, and with which file."""
    if isinstance(exc, OSError) and exc.strerror:
        text = f"{exc.strerror}: {exc.filename}" if exc.filename else exc.strerror
    else:
        text = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    return text[:500]


@app.exception_handler(Exception)
def _unhandled_failure(request: Request, exc: Exception):
    """An error no route expected, answered with its reason.

    The bare "Internal Server Error" reached the screen as "HTTP 500" and
    nothing else, so on a shared site the cause could only be read from the
    server's log by someone able to find it (USDA SciComp, twice). The pages
    already show `detail`. Starlette raises the error again after this answer,
    so the traceback is still logged.
    """
    return JSONResponse(status_code=500, content={"detail": _failure_reason(exc)})


def _is_open_dir(p: Path) -> bool:
    """Is `p` a folder this account can get to? False, not an error, when a
    folder above it is closed to the account: Path.is_dir() raises there (until
    Python 3.14), and on a shared site the locations one person registered are
    not all open to the next."""
    try:
        return p.is_dir()
    except OSError:
        return False


def _open_subdirs(p: Path) -> List[Path]:
    """The folders in `p`, by name; none when this account cannot list it."""
    try:
        return [d for d in sorted(p.iterdir()) if _is_open_dir(d)]
    except OSError:
        return []


cfg = load_config()

# Job logs go to <projects_root>/.jobs when this account can write the Projects
# root, and otherwise to a folder of this user's own beside config.json, so a
# root it cannot write never stops the app from starting. Every start died on
# USDA SciComp making /project/<group>/.../.jobs after a read-only group folder
# was saved as the root, and the only way out was editing config.json by hand.
# Settings shows the problem (GET /api/config "projects_root_problem").
FALLBACK_JOBS_DIR = CONFIG_PATH.parent / "jobs"


def _jobs_dir_for(cfg_in: Dict) -> Tuple[str, Path]:
    """(why the Projects root cannot be used or "", where job logs go). Creates
    the root when it is missing and this account can create it, as startup
    always has."""
    problem = projects_root_problem(cfg_in.get("projects_root", ""))
    if not problem:
        root = Path(str(cfg_in["projects_root"]).strip())
        try:
            root.mkdir(parents=True, exist_ok=True)
            return "", root / ".jobs"
        except OSError as exc:
            problem = f"{root} could not be created ({os_error_text(exc)})."
    return problem, FALLBACK_JOBS_DIR


def _place_jobs(cfg_in: Dict) -> str:
    """Point new job logs where a restart would, and return why the Projects
    root cannot be used ("" when it can). Called on every Settings read and
    save, so the logs follow a new root at once, and a root made writable
    outside the app (a chmod, a new group) is used without a restart."""
    problem, jobs_dir = _jobs_dir_for(cfg_in)
    job_manager.use_jobs_dir(jobs_dir)
    return problem


_problem, _jobs_dir = _jobs_dir_for(cfg)
if _problem:
    logger.warning("projects root: %s Job logs go to %s until another root is chosen "
                   "in Settings.", _problem, _jobs_dir)
job_manager = JobManager(_jobs_dir)

# Once per site: carry vsnp3's own reference list (inside its install) into the
# site's reference location list, which is where the locations live from then
# on (see refs.py). Only an account that can write the site list does it; the
# upstream author's shipped paths are left out when they do not exist here, and
# a path in this account's home folder goes to its personal list instead. Then,
# every start: this account's home-folder entries already on the site list move
# to its personal list (other users never see them; see refs.in_home_folder).
try:
    _seeded = seed_site_list(cfg, save_config)
    if not _seeded["seeded"] and _seeded["reason"]:
        logger.info("reference locations: site list not seeded yet: %s", _seeded["reason"])
except Exception as _exc:  # never block startup on the reference list
    logger.warning("reference locations: site list seeding skipped: %s", _exc)
try:
    move_own_home_entries(cfg, save_config)
except Exception as _exc:  # never block startup on the reference list
    logger.warning("reference locations: home-folder entries not moved: %s", _exc)


def _resolve_app_version() -> str:
    """Version of the deployed checkout — the exact string the Diagnostic
    Tools Dashboard shows for this tool (`git describe --tags --always`,
    the same command bdtools runs). Resolved once at startup; empty when
    git or the .git dir is unavailable, in which case the frontend falls
    back to its built-in constant."""
    try:
        out = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parents[2]),
             "describe", "--tags", "--always"],
            capture_output=True, text=True, timeout=10,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


APP_VERSION = _resolve_app_version()


def _project_roots(cfg_in: Dict) -> List:
    """Build the list of (scope, root) pairs from config. Personal first
    (so it wins on name collisions), then shared if present."""
    personal = cfg_in.get("projects_root", "").strip()
    shared = cfg_in.get("shared_projects_root", "").strip()
    out = []
    if personal:
        out.append((SCOPE_PERSONAL, Path(personal)))
    if shared:
        out.append((SCOPE_SHARED, Path(shared)))
    return out


def _project_dir_for(cfg_in: Dict, name: str) -> Path:
    """Resolve a project name to its on-disk directory across roots.
    Falls back to the personal root if the project doesn't exist yet
    (e.g. mid-create). Raises ValueError on invalid names."""
    if "/" in name or name.startswith("."):
        raise ValueError("Invalid project name")
    found = resolve_project_dir(_project_roots(cfg_in), name)
    if found is not None:
        return found
    return Path(cfg_in.get("projects_root", "")) / name


def _resolve_qc_thresholds(cfg: Dict, project_dir: Path | None = None) -> Dict:
    """Merge thresholds: module DEFAULTS < user cfg < project.json override."""
    project_layer = None
    if project_dir is not None:
        pj = project_dir / "project.json"
        if pj.is_file():
            try:
                project_layer = json.loads(pj.read_text()).get("qc_thresholds")
            except (json.JSONDecodeError, OSError):
                project_layer = None
    return qc_verdict.merge_thresholds(cfg.get("qc_thresholds"), project_layer)


def _int_or_none(value) -> Optional[int]:
    """"7,269" or 7269 -> 7269; anything else -> None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _fmdv_flag_qc_rows(rows: list, step1_dir: Path) -> None:
    """FMDV mode: the per-sample chooser's flags become the QC engine's
    contamination signal (review, never fail). `distant` means the closest
    available lineage genome is still far from the reads, so the consensus
    step and a closer reference are needed before the SNPs are trusted; it is
    not a fault of the sample. `mixed` means a second serotype holds 5% or
    more of the VP1 reads, above the 1 to 2% of barcode crosstalk."""
    records = step1_index.json_records(
        step1_dir, ("fmdv_consensus.json", "fmdv_vp1_type.json", "fmdv_reference.json"))
    for row in rows:
        if not isinstance(row, dict):
            continue
        # Three long-read figures the FMDV table shows as numbers. The stats
        # workbook has them as prose: "7,269" reads, "2.12% (0.0212 measured
        # by samtools stats ...)" and "0 of 610 (...); 40 thin calls raised to
        # the N floor; ...". Parsed here so the columns sort numerically.
        row["fmdv_reads"] = _int_or_none(row.get("R1 Read Count"))
        m = re.match(r"\s*([0-9.]+)\s*%", str(row.get("Long-read Error Rate") or ""))
        row["fmdv_error_rate"] = float(m.group(1)) if m else None
        m = re.search(r"(\d[\d,]*) thin calls", str(row.get("Long-read Calls Limited to N") or ""))
        row["fmdv_thin_calls"] = int(m.group(1).replace(",", "")) if m else None
        docs = records.get(str(row.get("sample") or ""), {})
        # The consensus block's numbers: how much of the genome and of VP1
        # was called (depth >= 10 and an unambiguous base), the two figures
        # a reader needs before trusting a Step 2 group or a VP1 tree.
        if "fmdv_consensus.json" in docs:
            cj = docs["fmdv_consensus.json"] or {}
            row["fmdv_genome_called"] = cj.get("called_percent")
            row["fmdv_vp1_called"] = cj.get("vp1_called_percent")
            row["fmdv_consensus_length"] = cj.get("length")
        # VP1 typing (bin/fmdv_vp1_type.py): the lineage name from the nearest
        # annotated GenBank VP1, which the reads vote over 79 genomes cannot give.
        if "fmdv_vp1_type.json" in docs:
            tj = docs["fmdv_vp1_type.json"] or {}
            best = tj.get("best") or {}
            row["fmdv_vp1_status"] = tj.get("status")
            # "consensus" (sliced from the sample's own genome consensus) or
            # "reads" (built from the reads against the nearest published VP1,
            # because the consensus was too incomplete to read). A different
            # measurement, so the table and the report say which.
            row["fmdv_vp1_source"] = tj.get("vp1_source") or ""
            row["fmdv_vp1_serotype"] = tj.get("serotype")
            row["fmdv_topotype"] = tj.get("topotype")
            row["fmdv_vp1_lineage"] = tj.get("lineage")
            row["fmdv_vp1_identity"] = tj.get("identity")
            row["fmdv_vp1_nearest"] = " ".join(x for x in (best.get("accession"), best.get("isolate"), best.get("country"), str(best.get("year") or "")) if x)
            row["fmdv_vp1_note"] = tj.get("note")
        d = docs.get("fmdv_reference.json")
        if d is None:  # not there, or unreadable
            continue
        reasons = []
        if d.get("distant"):
            ident = d.get("identity")
            reasons.append("distant reference" + (f", identity {ident:.2f}" if isinstance(ident, (int, float)) else ""))
        if d.get("mixed"):
            share = d.get("serotype_share") or {}
            top = ", ".join(f"{k} {v:.0%}" for k, v in list(share.items())[:3])
            reasons.append("mixed serotypes" + (f" ({top})" if top else ""))
        if reasons:
            row["_contamination"] = True
            row["_contamination_reason"] = "; ".join(reasons)
        # The chooser's own answer, for the Results table. Without these the
        # table showed only the Illumina QC columns and nothing about which
        # lineage reference the sample was put on or how well it fitted.
        chosen = d.get("chosen") or {}
        # The serotype column is the sample's serotype, so it is filled only
        # when the capsid said so. A reference chosen on the conserved part of
        # the genome alone carries no serotype (see fmdv_choose_reference.py),
        # and printing its serotype there put "SAT1" against a SAT2 sample on
        # a panel measured 18 December 2026. The chosen reference is still
        # named in its own column, and the row is flagged for review.
        row["fmdv_serotype_supported"] = d.get("serotype_supported", True)
        row["fmdv_serotype"] = chosen.get("serotype") if row["fmdv_serotype_supported"] else ""
        if chosen and not row["fmdv_serotype_supported"]:
            reasons.append("serotype not determined: no read reached VP1")
            row["_contamination"] = True
            row["_contamination_reason"] = "; ".join(reasons)
        row["fmdv_lineage"] = chosen.get("lineage")
        row["fmdv_chosen"] = chosen.get("safe")
        row["fmdv_f_match"] = d.get("f_match")
        row["fmdv_distant"] = bool(d.get("distant"))
        row["fmdv_mixed"] = bool(d.get("mixed"))
        # "vp1" when the serotype composition and the mixture flag rest on
        # VP1 reads; "undetermined" when too few reads reached any VP1.
        row["fmdv_composition_basis"] = d.get("composition_basis") or ("vp1" if d.get("serotype_share") else "")
        row["fmdv_identity"] = d.get("identity")
        row["fmdv_serotype_share"] = d.get("serotype_share")


def _flag_imported_rows(rows: list, imports: Dict[str, Tuple[str, Dict]]) -> None:
    """Badge every row whose reads were simulated from an imported sequence
    (`imports` is seq_import.import_records). In place, in any project: the row
    keeps vsnp3's numbers, marked so nobody reads depth or mapping rate as a
    measurement of a sample. _annotate_qc_rows then gives it no QC verdict."""
    for row in rows:
        if not isinstance(row, dict) or row.get("read_type") == "sequence":
            continue
        _name, ij = imports.get(str(row.get("sample") or ""), ("", {}))
        if ij.get("reads") == "simulated":
            row["read_type"] = "simulated"
            row["import_source"] = ij.get("source") or ""
            row["import_kind"] = ij.get("kind") or "fasta"
            row["import_depth"] = (ij.get("simulated_reads") or {}).get("depth")
            # The names the FMDV columns read. Kept for every project so one
            # set of table code serves both.
            row["fmdv_source"] = ij.get("kind") or "fasta"
            row["fmdv_import_source"] = ij.get("source") or ""
            row["fmdv_import_class"] = ij.get("class") or ""
            row["fmdv_import_length"] = ij.get("length")


def _annotate_qc_rows(rows: list, thresholds: Dict) -> list:
    """Attach `_qc_verdict` to each row in place. Returns the same list."""
    for row in rows:
        if isinstance(row, dict):
            if row.get("read_type") in ("sequence", "simulated"):
                # An imported sequence: no reads, or perfect simulated ones.
                # Nothing was measured, so no threshold applies. Not a pass.
                why = ("imported sequence, simulated reads: depth, mapping and coverage describe the simulation, QC does not apply"
                       if row.get("read_type") == "simulated" else "imported sequence, no reads: QC does not apply")
                row["_qc_verdict"] = {"level": "na", "reasons": [why], "signals": {}}
                continue
            row["_qc_verdict"] = qc_verdict.compute_verdict(row, thresholds)
    return rows


def _imported_sequence_rows(rows: list, step1_dir: Path, imports: Dict[str, Tuple[str, Dict]],
                            mode: str = "") -> List[Dict[str, Any]]:
    """Results rows for the samples imported as sequences (`imports` is
    seq_import.import_records) that Step 1 has not run yet: no stats workbook,
    so the scanner never sees them. Read columns stay blank; in FMDV mode the
    typing columns are filled by _fmdv_flag_qc_rows afterwards."""
    present = {str(r.get("sample") or r.get("_sample") or "") for r in rows if isinstance(r, dict)}
    out: List[Dict[str, Any]] = []
    for sample, (record_name, d) in imports.items():
        if sample in present:
            continue
        meta = d.get("metadata") or {}
        row = {
            "sample": sample, "_sample": sample, "_file": str(step1_dir / sample / record_name),
            # simulated reads not yet run show as such; once Step 1 has run
            # the workbook row takes over (see _flag_imported_rows).
            "read_type": "simulated" if d.get("reads") == "simulated" else "sequence",
            "_run_date": (d.get("imported") or "")[:10], "Reference": "",
            "import_source": d.get("source") or "", "import_kind": d.get("kind") or "fasta",
            "import_depth": (d.get("simulated_reads") or {}).get("depth"),
            "fmdv_source": d.get("kind") or "fasta", "fmdv_import_source": d.get("source") or "",
            "fmdv_import_class": d.get("class") or "", "fmdv_import_length": d.get("length"),
        }
        if mode == "fmdv":
            row.update({"fmdv_serotype": meta.get("serotype") or "", "fmdv_lineage": meta.get("topotype") or "",
                        "fmdv_country": meta.get("country") or "", "fmdv_year": meta.get("year") or ""})
        out.append(row)
    return out


def _project_reference(project_dir: Path) -> str:
    """Return the project's locked reference, or "" if not yet set.
    Reads project.json["reference"] only — callers that want the inferred
    value should call the reference_lock endpoint and let it write it back."""
    meta_path = project_dir / "project.json"
    if not meta_path.exists():
        return ""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return ""
    return (meta.get("reference") or "").strip()


def _project_reference_dir(project_dir: Path, cfg: Dict) -> Optional[Path]:
    """The reference directory this project is locked to, or None.

    Resolved by NAME against the registered roots, first hit wins — vsnp3's own
    `-t` rule, and the same walk _project_reference_fasta_and_gff makes. Not
    via list_references: that lists every root's every child and opens each one
    to decide whether it looks like a reference, and this is called on the SNP
    table preview path where a locked reference name needs one is_dir() per
    root, not a survey of the shared reference tree.
    """
    return _reference_dir_named(cfg, _project_reference(project_dir))


def _reference_dir_named(cfg: Dict, ref_name: str) -> Optional[Path]:
    """The reference directory vsnp3 would resolve `ref_name` to, or None.

    The same first-hit-wins walk as _project_reference_dir, for a reference that
    is named by a request rather than recorded in project.json. This is also the
    folder Step 1 and Step 2 hand vsnp3 (`-t <folder>`, see _vsnp3_reference_arg).
    """
    if not ref_name:
        return None
    for root in reference_roots(cfg):
        ref_dir = root / ref_name
        try:
            if ref_dir.is_dir():
                return ref_dir
        except OSError:
            continue
    return None


def _vsnp3_reference_arg(cfg: Dict, ref_name: str) -> str:
    """`-t <reference folder>` for a vsnp3 run, or 400 when no reference
    location has a folder of that name.

    vsnp3's -t takes a name OR a folder: Ref_Options checks os.path.isdir()
    first and, for a folder, reads its files with metadata_gather(), the same
    function a name match calls on the folder it finds. So handing it the
    folder this app resolved (first location with that name, vsnp3's own rule)
    gets exactly the files `-t <name>` gets, from the same folder, while vsnp3
    never consults the list inside its install. That list broke on shared
    installs (unwritable, reset by conda, 0600 after a save), and a run that
    resolved there could use a different folder than the one this app showed.

    Not `-r <fasta> -b <gbk>` instead: given -r, vsnp3_step1.py ignores -t
    entirely and sets reference_type to None, so the Groups column (defining-SNP
    group calls) is never filled and the stats lose their Reference cell. Not
    explicit -s/-m/-remove_by_name in Step 2 either: the file choice is
    vsnp3's (3.37 changed it to match on file names rather than whole paths),
    and with the folder it applies its own rule. One visible difference: the
    stats' Reference cell and Step 2's summary name the folder, not just the
    name, which reference_lock and the UI read back to the name.
    """
    if not ref_name:
        return ""
    ref_dir = _reference_dir_named(cfg, ref_name)
    if ref_dir is None:
        raise HTTPException(status_code=400, detail=unresolved_reference_message(cfg, ref_name))
    return f"-t {shlex.quote(str(ref_dir))}"


def _auto_detect_preflight(cfg: Dict) -> str:
    """Step 1 with no reference ("Auto-detect"): vsnp3 picks one with sourmash,
    from the list and ref_db.sbt.zip inside its install, and this app has no
    folder to hand it. So that list must be readable; vsnp3 3.36/3.37 open it
    unguarded and every sample would stop on a traceback. Returns "" (no -t)."""
    rop = install_list_file(cfg)
    try:
        with open(rop, encoding="utf-8", errors="replace"):
            pass
    except OSError as exc:
        why = ("does not exist" if isinstance(exc, FileNotFoundError)
               else f"cannot be read by this account ({os_error_text(exc)})")
        raise HTTPException(status_code=400, detail=(
            f"Auto-detect is done by vSNP itself, from the reference list inside "
            f"its install, {rop}, which {why}. Choose a reference instead; those "
            f"are found through this app's reference locations."))
    return ""


def _contig_matcher(cfg: Dict, project_dir: Path,
                    reference: Optional[str] = None) -> ref_contigs.ContigMatcher:
    """A check of VCFs against the coordinate system of the project's reference.

    For the VCFs whose file name says they were called against something else:
    a renamed copy of the same FASTA leaves the name wrong and the contigs
    right, and only the contigs decide whether positions can be compared (see
    ref_contigs). `reference` overrides the project's own, for an import that
    names one. Disabled — every answer False, the name-only behaviour — when
    there is no reference or its FASTA cannot be read from here.
    """
    name = reference if reference is not None else _project_reference(project_dir)
    contigs = ref_contigs.reference_contigs(_reference_dir_named(cfg, name)) if name else None
    step2 = project_dir / "step2"
    cache = step2 / ref_contigs.CACHE_BASENAME if contigs and step2.is_dir() else None
    return ref_contigs.ContigMatcher(contigs, cache, root=project_dir)


def _newest_vcf(vcfs: List[Path]) -> Path:
    """The VCF Build and Re-collect would take from a run directory: newest on disk."""
    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0
    return max(vcfs, key=_mtime)


def _project_run_key(by_ref: Dict[str, List[Path]], reference: str,
                     alias_map: Dict[str, str],
                     matcher: Optional[ref_contigs.ContigMatcher] = None,
                     same=None) -> Optional[str]:
    """Which of a sample's alignment_<ref>/ runs is against `reference`, or None.

    By directory name first — exact, alias-resolved, spelling variant — which
    costs nothing. Only when no name matches is a run's VCF read for its
    contigs, and then it is the one Re-collect would copy (the newest in that
    directory), because those are the positions that would join the set. The
    suffix-less legacy alignment/ is never chosen: Build does not collect from
    it while a named run exists, and this has to agree with Build. `same` is the
    caller's memoised _same_reference(a, b, alias_map), when it has one.
    """
    same = same or (lambda a, b: _same_reference(a, b, alias_map))
    key = next((k for k in by_ref if same(k, reference)), None)
    if key is not None or matcher is None or not matcher.enabled:
        return key
    for k, vcfs in by_ref.items():
        if k and vcfs and matcher.matches(_newest_vcf(vcfs)):
            return k
    return None


def _project_metadata_file(project_dir: Path, cfg: Dict) -> Optional[Path]:
    """The metadata workbook behind this project's reference, if it has one."""
    return name_aliases.metadata_file(_project_reference_dir(project_dir, cfg))


def _file_fingerprint(tag: str, path: Optional[Path]) -> str:
    """Cache-key material for one file: identity plus size and mtime."""
    if not path:
        return f"{tag}:none"
    try:
        st = path.stat()
        return f"{tag}:{path}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return f"{tag}:none"


# (vcf_refs.csv path, mtime, size) -> NameAliases of the GUI's own tree labels.
_LABEL_ALIAS_CACHE: Dict[tuple, Any] = {}


def _project_sample_names(project_dir: Path) -> List[str]:
    """Every sample this project holds: Step 1 folders and vcf_database stems.
    Used by the /name-aliases endpoint only — once per project selection.

    One scandir per folder, and the entry types it reports. Path.is_file()
    asked the storage about each VCF in turn: 23,706 round trips on the Ames
    modified_NL set, about 33 s at 1 ms each, and the pane showed no metadata
    names until they were done. A link still costs its one stat."""
    names: set = set()
    try:
        with os.scandir(project_dir / "step1") as it:
            for d in it:
                if d.name.startswith(("_", ".")):
                    continue
                try:
                    if d.is_dir():
                        names.add(d.name)
                except OSError:
                    pass
    except OSError:
        pass
    try:
        with os.scandir(vcf_db_dir(project_dir / "step2")) as it:
            for f in it:
                if ".vcf" not in f.name:
                    continue
                try:
                    if f.is_file():
                        names.add(name_aliases.vsnp3_file_keys(f.name)[-1])
                except OSError:
                    pass
    except OSError:
        pass
    return sorted(names)


# (vcf_refs.csv path, mtime, size) -> PrefixLabelAliases
_LABEL_ALIAS_CACHE: Dict[tuple, Any] = {}


def _label_aliases(cfg: Dict):
    """The GUI's tree-tip relabelling as an alias index — see
    name_aliases.PrefixLabelAliases for why it is undone per lookup instead of
    expanded over the project's samples. Both label styles are indexed, because
    a tree does not say which one its run used."""
    csv_path = _find_vcf_refs_csv(cfg)
    if not csv_path:
        return None
    try:
        st = csv_path.stat()
    except OSError:
        return None
    key = (str(csv_path), st.st_mtime_ns, st.st_size)
    hit = _LABEL_ALIAS_CACHE.get(key)
    if hit is not None:
        return hit
    rows: List[tuple] = []
    for style in ("short", "rich"):
        try:
            rows.extend((ident, friendly) for ident, friendly in _load_vcf_label_map(cfg, style).items())
        except Exception as e:                       # a malformed csv
            logger.warning("vcf_refs label map (%s) unreadable: %s", style, e)
    idx = name_aliases.PrefixLabelAliases(rows, path=str(csv_path))
    if len(_LABEL_ALIAS_CACHE) > 4:
        _LABEL_ALIAS_CACHE.clear()
    _LABEL_ALIAS_CACHE[key] = idx
    return idx


# (metadata fingerprint, label fingerprint) -> combined index, so the fold is
# paid once per change of either file rather than once per request.
_PROJECT_ALIAS_CACHE: Dict[tuple, Any] = {}


def _aliases_fingerprint(project_dir: Path, cfg: Dict) -> str:
    """Cache-key material for everything _project_aliases reads.

    A rendered SNP table's IGV links depend on these two files, so a change to
    either has to invalidate the preview cache exactly as an edit to the table
    does. Nothing about the project's sample list is in the key: the relabel
    index no longer depends on it.
    """
    return "|".join([
        _file_fingerprint("meta", _project_metadata_file(project_dir, cfg)),
        _file_fingerprint("labels", _find_vcf_refs_csv(cfg)),
    ])


def _project_aliases(project_dir: Path, cfg: Dict):
    """Every other name this project's samples go by: the reference metadata's
    display names AND the GUI's tree-tip labels, in one index.

    The one place the rest of the backend asks "what else is this sample
    called?". Empty (and harmless) for a project with neither source.
    """
    key = (_aliases_fingerprint(project_dir, cfg),)
    hit = _PROJECT_ALIAS_CACHE.get(key)
    if hit is not None:
        return hit
    idx = name_aliases.ChainedAliases(
        name_aliases.load(_project_metadata_file(project_dir, cfg)),
        _label_aliases(cfg),
    )
    if len(_PROJECT_ALIAS_CACHE) > 8:
        _PROJECT_ALIAS_CACHE.clear()
    _PROJECT_ALIAS_CACHE[key] = idx
    return idx


def _project_reference_fasta_and_gff(project_dir: Path, cfg: Dict) -> tuple[str, str]:
    """Resolve a project's reference fasta + GFF paths for IGV consumption.

    Used by step1_files for imported-VCF samples (those that exist only in
    step2/vcf_database/, never went through Step 1, so have no alignment dir
    to crib the reference from).

    Strategy 1 — borrow from any step1 sample that DOES have an alignment
    dir in this project. Cheap when at least one sample was aligned here.

    Strategy 2 — use project.json's "reference" name to look up the dir
    under the configured reference roots. Needed for pure-import projects.

    Returns ("", "") when neither strategy finds a fasta — caller should
    surface that as a friendly error rather than a partial IGV view.
    """
    step1_dir = project_dir / "step1"
    if step1_dir.is_dir():
        for d in sorted(step1_dir.iterdir()):
            if not d.is_dir():
                continue
            fastas = _align_glob(d, "*.fasta")
            if fastas:
                gff = find_gff_for_fasta(fastas[0], cfg)
                return str(fastas[0]), (str(gff) if gff else "")
    ref_name = _project_reference(project_dir)
    if ref_name:
        for root in reference_roots(cfg):
            ref_dir = root / ref_name
            if not _is_open_dir(ref_dir):
                continue
            fastas = sorted(ref_dir.glob("*.fasta"))
            if fastas:
                gff = find_gff_for_fasta(fastas[0], cfg)
                return str(fastas[0]), (str(gff) if gff else "")
    return "", ""


def _path_under_any_project_root(cfg_in: Dict, target: Path) -> bool:
    """Security check for /serve, /download-file, /posthoc/open: target
    must resolve under any configured projects root."""
    target = target.resolve()
    for _scope, root in _project_roots(cfg_in):
        try:
            if str(target).startswith(str(root.resolve()) + "/") or target == root.resolve():
                return True
        except OSError:
            continue
    return False


def _wrapper_pids(script_path: Path) -> List[int]:
    """PIDs of any process whose command line references the wrapper script.

    Used to detect (and, via _terminate_step1_wrapper, kill) an orphaned bash
    wrapper that survived a backend reload, where in-memory JobManager state is
    gone but the batch is still running.
    """
    try:
        result = subprocess.run(
            ["pgrep", "-f", str(script_path)],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    pids: List[int] = []
    for line in result.stdout.split():
        try:
            pids.append(int(line))
        except ValueError:
            continue
    return pids


def _wrapper_process_alive(script_path: Path) -> bool:
    """True if an orphaned wrapper process for the script is still running."""
    return bool(_wrapper_pids(script_path))


def _terminate_step1_wrapper(script_path: Path) -> bool:
    """Kill an orphaned Step 1 batch by signaling its process group(s).

    Restart-resilient counterpart to JobManager.stop_job: after a backend
    reload the in-memory job (and its Popen handle) is gone, so stop_job can't
    find anything to signal. The wrapper is launched with start_new_session=True
    (jobs.py), so its PID == its process-group id and every vsnp3 worker it
    spawned shares that group. We rediscover the live wrapper via pgrep, derive
    the group(s), SIGTERM them, then SIGKILL survivors after a grace period in a
    daemon thread so the request returns immediately. Returns True if at least
    one group was signaled."""
    pgids = set()
    for pid in _wrapper_pids(script_path):
        try:
            pgids.add(os.getpgid(pid))
        except ProcessLookupError:
            continue
    if not pgids:
        return False

    def _signal_all(sig: int) -> None:
        for pgid in pgids:
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                continue

    _signal_all(signal.SIGTERM)

    def _escalate() -> None:
        # Poll for the grace period; SIGKILL anything still alive.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if not _wrapper_process_alive(script_path):
                return
            time.sleep(0.5)
        _signal_all(signal.SIGKILL)

    threading.Thread(target=_escalate, daemon=True).start()
    return True


def _script_bin_dir(cfg: Dict) -> Optional[Path]:
    vsnp3_path = cfg.get("vsnp3_path", "").strip()
    if not vsnp3_path:
        return None
    candidate = Path(vsnp3_path) / "bin"
    return candidate if candidate.is_dir() else None


def _require_vsnp3_script(cfg: Dict, script: str) -> Path:
    """Absolute path to a vsnp3 script inside the CONFIGURED install.

    Refuses rather than falling back to PATH. The fallback is what made a
    half-present install dangerous instead of merely broken: references were read
    from <vsnp3_path>/dependencies while the analysis ran from whatever other
    vsnp3 happened to be first on PATH, so Step 2 completed against reference
    data the user had never edited. Failing here costs a settings change; the
    alternative costs a result nobody can tell is wrong.
    """
    configured = (cfg.get("vsnp3_path") or "").strip()
    if configured:
        candidate = Path(configured) / "bin" / script
        if candidate.is_file():
            return candidate
    on_path = shutil.which(script)
    detail = (
        f"vsnp3 is not usable at the configured path: {configured or '(unset)'} "
        f"has no bin/{script}."
    )
    if on_path:
        detail += (
            f" A different vsnp3 is on PATH ({on_path}); it is NOT being used, "
            "because it is not the install chosen here, and a run must not "
            "silently fall through to another one. "
            f"Set vsnp3_path to {Path(on_path).resolve().parent.parent} in Settings "
            "if that is the install you want."
        )
    else:
        detail += " Set vsnp3_path in Settings to a vsnp3 install."
    raise HTTPException(status_code=500, detail=detail)


def _tool_bin_dir(cfg: Dict) -> Optional[Path]:
    bcftools_path = cfg.get("bcftools_path", "").strip()
    if bcftools_path:
        candidate = Path(bcftools_path).expanduser().resolve().parent
        if candidate.is_dir():
            return candidate
    return None


def build_env(cfg: Dict) -> Dict[str, str]:
    current_path = os.environ.get("PATH", "")
    path_parts: List[str] = []
    tool_bin = _tool_bin_dir(cfg)
    script_bin = _script_bin_dir(cfg)
    if tool_bin:
        path_parts.append(str(tool_bin))
    if script_bin:
        path_parts.append(str(script_bin))
    if current_path:
        path_parts.append(current_path)
    return {"PATH": ":".join(path_parts)}


# T-07 provenance helpers ---------------------------------------------------


def _ood_session_id() -> Optional[str]:
    """Best-effort OOD session UUID extraction.

    OOD's batch_connect spawns uvicorn with cwd somewhere under
    `~/ondemand/data/sys/dashboard/batch_connect/sys/vsnp_gui/output/<UUID>/`.
    If the env doesn't expose the UUID directly (it usually doesn't), we
    derive from the cwd path. Returns None if neither source succeeds —
    actor.ood_session_id will be null in the metadata, which is acceptable.
    """
    sid = os.environ.get("OOD_SESSION_ID") or os.environ.get("OOD_BC_SESSION_ID")
    if sid:
        return sid
    try:
        for parent in [Path.cwd()] + list(Path.cwd().parents):
            if parent.parent.name == "output":
                # Looks like .../output/<UUID>/...; UUID is the dir whose parent
                # is named "output".
                return parent.name
    except OSError:
        pass
    return None


def _current_user() -> str:
    """User identity to record in provenance actor block."""
    return os.environ.get("USER") or str(os.getuid()) if hasattr(os, "getuid") else "unknown"


def _is_shared_project(cfg: Dict, project_dir: Path) -> bool:
    """True iff project_dir lies under cfg['shared_projects_root']."""
    shared_root = cfg.get("shared_projects_root", "")
    if not shared_root:
        return False
    try:
        project_dir.resolve().relative_to(Path(shared_root).resolve())
        return True
    except (ValueError, OSError):
        return False


def _step1_sample_names(step1_dir: Path) -> List[str]:
    """Discover step1 sample names: subdirs holding at least one *.fastq.gz.

    One name-suffix test replaces the old three-glob chain
    (*_R1*.fastq.gz or *_1*.fastq.gz or *.fastq.gz): any name the first two
    patterns match necessarily ends in .fastq.gz, so the boolean is identical.
    Answered from the Step 1 index (step1_index): the one listing every
    request of a project switch shares, and per-directory facts keyed on each
    directory's mtime, so a sample seen before costs no directory read at all,
    in this process or the next. Dot-prefixed read names are skipped
    explicitly to keep glob's hidden-file exclusion.

    Filters out hidden / underscore-prefixed dirs (the writer's _provenance/
    sibling) so they don't get treated as samples.

    NB: this is the *discovery* function — it accepts any dir that looks
    sample-shaped, including single-end-only. Callers that actually
    dispatch a batch should use `_step1_dispatch_plan()` which applies the
    stricter "paired + non-junk" gate.
    """
    lst = step1_index.listing(step1_dir)
    fx = step1_index.facts(step1_dir, lst)
    return [
        s.name for s in lst.regular()
        if any(not f[0].startswith(".") for f in fx.get(s.name, {}).get("fq", []))
    ]


def _step1_browser_samples(step1_dir: Path) -> List[Dict]:
    """List step1 sample dirs for the inline project sample browser.

    A step1 sample is any non-hidden subdirectory of step1/ (the writer's
    _provenance/ sibling and dot-dirs are excluded). Unlike
    _step1_sample_names(), this does NOT require reads to still be present:
    a command-line / imported project keeps its reads inside step1/<sample>/,
    but a native GUI run may have had them removed after alignment — either
    way the sample dir (with its vSNP outputs) is a real sample and should
    list. `is_pair` is best-effort from whatever reads remain on disk, mirroring
    the R1/R2 detection used elsewhere; it only drives the "R1+R2" badge.

    From the Step 1 index: the same patterns and the same rule as pathlib's
    glob (case-sensitive, dotfiles included), applied to the read names the
    index recorded for each directory, so a project seen before is answered
    without listing a single sample dir."""
    lst = step1_index.listing(step1_dir)
    fx = step1_index.facts(step1_dir, lst)
    out: List[Dict] = []
    for s in lst.regular():
        names = [f[0] for f in fx.get(s.name, {}).get("fq", [])]
        has_r2 = any(
            fnmatch.fnmatchcase(n, "*_R2*.fastq.gz") or fnmatch.fnmatchcase(n, "*_2*.fastq.gz")
            for n in names
        )
        out.append({"sample": s.name, "is_pair": has_r2})
    return out


# T-46 Phase 1: filter at dispatch time so Step 1 doesn't abort on samples
# that vsnp3 can't actually process (single-end, or suspiciously small
# fastqs that are usually SRA submission errors). Without this, one bad
# sample takes down the whole batch because T-07 provenance dispatch
# requires every sample's inputs hash cleanly.
#
# The floor is config-driven (config.DEFAULTS["step1_min_fastq_bytes"]); this
# constant is the fallback default. 50 KB catches the ~43-47 KB junk seen in
# the LSDV batch while PASSING legitimately small viral/amplicon reads — a
# 1 MB floor (the original) wrongly flagged SARS-CoV-2 amplicon (~200 KB).
_T46_JUNK_FASTQ_BYTES = 50 * 1024  # 50 KB (fallback; see step1_min_fastq_bytes)


def _safe_stat_size(p: Path) -> Optional[int]:
    """File size, or None if the file is missing / a broken symlink. Step1
    sample dirs are symlinks into download/, which can point at sources that
    were since removed (e.g. SRA fastqs deleted, or a Kraken parsed-read source
    cleaned up) — stat() then raises and must not 500 the whole run."""
    try:
        return p.stat().st_size
    except OSError:
        return None


def _align_glob(sample_dir: Path, pattern: str) -> List[Path]:
    """Match a Step-1 output under alignment_<reference>/, falling back to the
    suffix-less alignment/ that pre-GUI runs (vSNP2-era pipelines, external
    Slurm batches) left behind — those samples must read as Complete and their
    VCFs must collect, instead of sitting at 'Not Started' forever. The GUI
    layout wins when both exist (a re-run supersedes the legacy dir). READ side
    only: the re-run cleanup keeps its strict alignment_* glob, so a dispatch
    can never delete a legacy alignment/."""
    return sorted(sample_dir.glob(f"alignment_*/{pattern}")) or sorted(
        sample_dir.glob(f"alignment/{pattern}")
    )


class _AlignListing:
    """_align_glob for one sample, answered from one listing per directory.

    _align_glob lists the sample dir and every alignment_*/ in it afresh for
    each pattern, and the status endpoint asks four patterns of every sample:
    four listings of each directory where one answers all of them. Same rules
    as the pathlib glob it replaces — case-sensitive, dotfiles included, an
    alignment_* that is not a directory contributes nothing — and the same
    fallback to the suffix-less alignment/ when no alignment_*/ matches.
    """

    def __init__(self, sample_dir: Path):
        self._dir = sample_dir
        self._entries: Dict[str, bool] = {}   # name -> is_symlink
        try:
            with os.scandir(sample_dir) as it:
                for e in it:
                    try:
                        self._entries[e.name] = e.is_symlink()
                    except OSError:
                        self._entries[e.name] = False
        except OSError:
            pass
        self._named: List[Tuple[str, List[str]]] = []
        for name in sorted(n for n in self._entries if fnmatch.fnmatchcase(n, "alignment_*")):
            try:
                self._named.append((name, os.listdir(sample_dir / name)))
            except OSError:
                continue
        self._legacy: Optional[List[str]] = None

    def glob(self, pattern: str) -> List[Path]:
        hits = sorted(
            self._dir / d / f for d, files in self._named for f in files
            if fnmatch.fnmatchcase(f, pattern)
        )
        if hits:
            return hits
        if self._legacy is None:
            try:
                self._legacy = os.listdir(self._dir / "alignment") if "alignment" in self._entries else []
            except OSError:
                self._legacy = []
        return sorted(self._dir / "alignment" / f for f in self._legacy if fnmatch.fnmatchcase(f, pattern))

    def exists(self, name: str) -> bool:
        """Path.exists() for a direct child: present, and not a dangling link."""
        if name not in self._entries:
            return False
        return not self._entries[name] or os.path.exists(self._dir / name)


def _step1_output_files(
    listing: "_AlignListing",
) -> Tuple[Optional[Path], Optional[Path], Optional[Path]]:
    """(annotated VCF, de-duplicated BAM, zero-coverage VCF) under the sample's
    alignment_*/ — or the plain alignment/ of a vSNP2-era run — each None when
    absent. The zero-coverage VCF is *_zc.vcf (which also matches vsnp3's
    *_nanopore_zc.vcf) or its .gz."""
    vcf = next(iter(listing.glob("*_filtered_hapall_annotated.vcf")), None)
    nodup = next(iter(listing.glob("*_nodup.bam")), None)
    zc_vcf = next(iter(listing.glob("*_zc.vcf")), None) or next(
        iter(listing.glob("*_zc.vcf.gz")), None
    )
    return vcf, nodup, zc_vcf


def _step1_outputs_complete(
    vcf: Optional[Path], nodup: Optional[Path], zc_vcf: Optional[Path]
) -> bool:
    """Whether the outputs on disk are those of a finished Step 1 — the rule
    for a sample with no .provenance/exit_code sentinel: run from the command
    line, or a GUI run whose sentinel write raced. One rule, shared by the
    status list, the dispatch plan and VCF collection, so they cannot disagree
    about which samples are done.

    The zero-coverage VCF is the completion artifact. vsnp3 writes it last of
    the alignment outputs, after variant calling, and it is the file VCF
    collection and Step 2 consume. The annotated VCF is not: vsnp3 writes
    *_filtered_hapall_annotated.vcf only when a GenBank annotation was
    supplied, so a run against an unannotated reference leaves *_zc.vcf and
    *_nodup.bam and nothing else. Requiring the annotated VCF read every such
    command-line run as Not Started — listed as pending, dispatched (and
    re-aligned) by a plain Run, never collected — on a project with thousands
    of them. The annotated VCF + BAM pair still counts, as before, for a run
    that got that far; a BAM alone is a run that stopped before its VCF.
    """
    return zc_vcf is not None or bool(vcf and nodup)


def _step1_is_complete(sample_dir: Path) -> bool:
    """True if a sample already finished Step 1 successfully — the same signal
    the status endpoint uses: a `.provenance/exit_code` of 0, or the finished
    outputs of _step1_outputs_complete. Used to skip re-aligning samples that
    are already Complete when a batch is re-run after adding new samples
    (re-running would delete alignment_* and redo the slow alignment)."""
    ec = sample_dir / ".provenance" / "exit_code"
    if ec.exists():
        try:
            return ec.read_text(encoding="utf-8").strip() == "0"
        except OSError:
            return False
    return _step1_outputs_complete(*_step1_output_files(_AlignListing(sample_dir)))


# What the last Run held out, so the Samples list can say so on the rows
# themselves. A plain Run skips a sample that ran and failed, and the batch
# then finishes in a second having done nothing — while the held-out rows
# still show the earlier run's red Error badge and its log. On SciComp
# (18 December 2026) that read as thirteen fresh failures: the one-line notice
# under the Run button said what had happened, but the thirteen rows under it
# said otherwise, and the rows win. Keyed on the job id, so it describes THAT
# run and no other.
_STEP1_HELD_OUT_BASENAME = ".step1_held_out.json"


def _step1_write_held_out(step1_dir: Path, job_id: str, skipped: List[Dict[str, Any]]) -> None:
    """Record the samples this dispatch held out. Never raises: a note on a row
    is not a reason for a run to fail."""
    path = step1_dir / _STEP1_HELD_OUT_BASENAME
    try:
        if skipped:
            path.write_text(json.dumps({
                "job_id": job_id,
                "samples": {str(s.get("sample")): str(s.get("reason") or "") for s in skipped},
            }), encoding="utf-8")
        else:
            path.unlink(missing_ok=True)
    except (OSError, TypeError, ValueError):
        pass


def _step1_held_out(step1_dir: Path, job_id: str) -> Dict[str, str]:
    """{sample: why} for the samples the CURRENT run held out, else {}."""
    if not job_id:
        return {}
    try:
        rec = json.loads((step1_dir / _STEP1_HELD_OUT_BASENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(rec, dict) or rec.get("job_id") != job_id:
        return {}
    samples = rec.get("samples")
    return {str(k): str(v) for k, v in samples.items()} if isinstance(samples, dict) else {}


def _step1_errored(sample_dir: Path) -> bool:
    """True if the sample has a terminal non-zero exit_code sentinel — it ran and
    failed. Used to skip auto-retrying it on a plain Run (Force re-run overrides)."""
    ec = sample_dir / ".provenance" / "exit_code"
    if not ec.exists():
        return False
    try:
        return ec.read_text(encoding="utf-8").strip() not in ("", "0")
    except OSError:
        return False


# Exit code the Step 1 batch writes when the FMDV chooser could not pick a
# reference (bin/fmdv_choose_reference.py returns 3 for "no in-scope match").
# vsnp3 itself never exits 3 on purpose, and the sample's fmdv_reference.json
# is checked as well, so the two together identify the case.
_STEP1_NO_REFERENCE_EXIT = 3

# The 20 reads one genome needs before the chooser will vote for it
# (MIN_VOTES in bin/fmdv_choose_reference.py), and the floor used instead of
# a fraction when a record does not say how many reads were looked at.
MIN_FMDV_VOTES = 20
MIN_FMDV_READS_TO_TYPE = 10


def _step1_no_reference(sample_dir: Path) -> Optional[Dict[str, Any]]:
    """The chooser's result when the sample failed only because no FMDV
    reference could be chosen: exit_code is the chooser's code and
    fmdv_reference.json records no chosen genome. None otherwise."""
    ec = sample_dir / ".provenance" / "exit_code"
    try:
        if ec.read_text(encoding="utf-8").strip() != str(_STEP1_NO_REFERENCE_EXIT):
            return None
        ref = json.loads((sample_dir / "fmdv_reference.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(ref, dict) or ref.get("chosen"):
        return None
    return ref


def _step1_no_reference_reason(ref: Dict[str, Any]) -> str:
    """One line for the Samples list from the chooser's JSON.

    Two different things end here and they need different words. A sample with
    plenty of FMDV reads that no library genome collects is a lineage the
    library does not hold. A sample with almost no FMDV reads at all is not
    that: it is a sample with almost no virus in it, and telling its owner to
    add a library genome sends them after the wrong thing. On a panel
    measured 18 December 2026 three directly sequenced clinical samples each had
    nought to two FMDV reads in the 40,000 looked at (and 37 in 3.8 million
    when the whole file was read); their cultured counterparts typed cleanly.
    """
    best = 0
    for key in ("top_vp1", "top_genome"):
        rows = ref.get(key) or []
        if rows and isinstance(rows[0], dict):
            best = max(best, int(rows[0].get("reads") or 0))
    scope = ref.get("scope") or "FMDV"
    # `best` is in there because a genome that collected reads is FMDV in the
    # sample whatever the panel totals say.
    evidence = max(int(ref.get("fmdv_reads") or 0), int(ref.get("vp1_reads") or 0), best)
    looked_at, read = "", 0
    passes = ref.get("reads_passes") or []
    if passes and isinstance(passes[-1], dict) and passes[-1].get("reads_read"):
        read = int(passes[-1]["reads_read"])
        looked_at = f" of the {read:,} reads looked at"
    where = f"in scope {scope}" if scope != "FMDV" else "in the library"
    # Which cause to lead with. A sample where fewer than one read in a
    # thousand is FMDV has too little virus in it, and no library would have
    # let it be typed; telling its owner to add a library genome sends them
    # after the wrong thing, which is what this said before 18 December 2026.
    # Both causes are named either way, because one run cannot rule the other
    # out — only their order changes.
    scarce = (evidence < read / 1000) if read else (evidence < MIN_FMDV_READS_TO_TYPE)
    cause = ("Almost no FMDV in this sample, which is the sequencing and not the analysis: a run "
             "that enriches for the virus, such as the P1 amplicon, gives a sample like this far "
             "more to work with. If the virus is in fact abundant here, its lineage may have no "
             "genome in the library; a plain Run retries it."
             if scarce else
             "The sample's lineage may have no genome in the library yet; a plain Run retries it.")
    return (f"No FMDV reference could be chosen: {evidence} read{'' if evidence == 1 else 's'}"
            f"{looked_at} map to FMDV, and no genome {where} collects the "
            f"{MIN_FMDV_VOTES} needed (best {best}). {cause}")


def _step1_input_issue(sample_dir: Path, min_bytes: int) -> Optional[str]:
    """Return a user-readable reason the sample's INPUT can't be dispatched
    (no fastq / broken link / too small), or None if the input is usable.
    Shared by the dispatcher (to skip) and the status endpoint (to explain a
    sample that's stuck at 'not started')."""
    r1_matches = sorted(sample_dir.glob("*_R1*.fastq.gz")) or sorted(sample_dir.glob("*_1.fastq.gz"))
    r2_matches = sorted(sample_dir.glob("*_R2*.fastq.gz")) or sorted(sample_dir.glob("*_2.fastq.gz"))
    all_fq = sorted(sample_dir.glob("*.fastq.gz"))
    if r1_matches:
        r1 = r1_matches[0]
        r2 = r2_matches[0] if r2_matches else None
    elif all_fq:
        r1 = all_fq[0]
        r2 = None
    else:
        return "no fastq files in the sample directory"
    r1_size = _safe_stat_size(r1)
    r2_size = _safe_stat_size(r2) if r2 is not None else None
    if r1_size is None or (r2 is not None and r2_size is None):
        missing = [m.name for m in (r1, r2) if m is not None and _safe_stat_size(m) is None]
        return f"fastq missing or broken link ({', '.join(missing)}); its source was removed — re-import the reads"
    detail = f"R1={r1_size}" + (f", R2={r2_size}" if r2_size is not None else "")
    if seq_import.read_import_json(sample_dir).get("reads") == "simulated":
        # Reads simulated from an imported sequence (app.seq_import): perfect,
        # uniform reads from a small genome gzip to a few KB, so the junk floor
        # (meant for truncated downloads and bad SRA submissions) does not apply.
        # Only an empty read is unusable.
        if r1_size == 0 or (r2_size is not None and r2_size == 0):
            return f"simulated reads are empty ({detail} bytes) — re-import the sequence"
        return None
    if r1_size < min_bytes or (r2_size is not None and r2_size < min_bytes):
        return f"input too small ({detail} bytes, under the {min_bytes}-byte floor) — likely a truncated/failed download or SRA submission error"
    return None


def _step1_status_reason(status: str, sample_dir: Path, min_bytes: int) -> str:
    """Human-readable explanation for a non-complete sample's state, shown inline
    in the Samples list so 'Not started'/'Misfit'/'Error' aren't opaque. Empty
    string when there's nothing to explain (a genuinely queued sample, or one
    that completed)."""
    if status == "error":
        ref = _step1_no_reference(sample_dir)
        if ref is not None:
            return _step1_no_reference_reason(ref)
        return "Failed during Step 1 — open View log for the error."
    if status == "unknown":
        return "Interrupted before finishing (batch killed / OOM / restart) — re-run to retry."
    if status in ("not_started", "misfit"):
        # If the input is unusable it will never run until fixed; say why.
        # (An unusable input is what makes a sample a misfit in the first
        # place, so this always returns a reason for that status.)
        return _step1_input_issue(sample_dir, min_bytes) or ""
    return ""


def _step1_dispatch_plan(
    step1_dir: Path, min_bytes: int = _T46_JUNK_FASTQ_BYTES, force_rerun: bool = False
) -> tuple[List[str], List[Dict[str, Any]]]:
    """Decide which sample dirs to actually dispatch and which to skip.

    Returns (samples_to_run, skipped) where `skipped` is a list of
    {"sample", "reason", "size_bytes"} dicts surfaced back to the UI so the
    user knows what was excluded and why. Reasons are user-readable
    strings — they end up in an alert in the GUI.

    Skip rules (in order):
      0. Already completed (exit_code 0, or finished outputs on disk — see
         _step1_outputs_complete) → skip so a re-run after adding new samples
         doesn't re-align finished ones. Errored before → skip too, except a
         sample the FMDV chooser found no reference for (_step1_no_reference),
         which is retried.
         Overridden by `force_rerun` (the GUI's "Force re-run" option).
      1. No fastq files at all in the sample dir → skip.
      2. R1 (or the lone single-end read) is a broken symlink / missing —
         the download source was removed → skip so it doesn't crash the batch.
      3. Read(s) < min_bytes → suspiciously small. Default floor is 50 KB
         (config: step1_min_fastq_bytes), which catches the 43-47 KB SRA
         submission errors while passing legitimately small viral/amplicon
         reads (SARS-CoV-2 amplicon is ~200 KB).
         Reads simulated from an imported sequence (app.seq_import, reads ==
         "simulated" in imported_sequence.json) are exempt: a 100-fold perfect
         simulation of an 8 kb FMDV genome gzips to a few KB. Only an empty
         simulated read is held back.

    Rules 1-3 are the same _step1_input_issue check the status endpoint uses to
    call a never-run sample a "misfit" — the two must agree, or the Samples list
    would show something as runnable that a Run then silently holds back.

    Both paired-end and single-end inputs are dispatched: vsnp3 accepts a lone
    ``-r1`` (its help: "A single read file can also be supplied to this option")
    and auto-selects nanopore alignment by read length, so single-end Illumina
    and long-read/ONT are first-class. The generated batch script picks the right
    ``-r1``/``-r2`` combination and sets ``--nanopore`` per sample by read length.
    """
    samples: List[str] = []
    skipped: List[Dict[str, Any]] = []
    for p in sorted(step1_dir.iterdir()):
        if not p.is_dir() or p.name.startswith(("_", ".")):
            continue
        if seq_import.import_json_path(p) is not None and next(p.glob("*.fastq.gz"), None) is None:
            # A sequence imported without reads (app.seq_import): nothing to
            # align, and not a skip worth reporting. One imported as
            # simulated reads has a FASTQ once Grabbed and runs like any sample.
            continue
        if not force_rerun and _step1_is_complete(p):
            skipped.append({
                "sample": p.name,
                "reason": "already completed in a previous run (use Force re-run to re-align)",
                "size_bytes": 0,
            })
            continue
        if not force_rerun and _step1_errored(p) and _step1_no_reference(p) is None:
            # Ran and failed before. Don't silently retry on every plain Run
            # (a sample that reliably fails — e.g. bcftools on some ONT data —
            # would re-hang the batch each time). Force re-run overrides.
            # The exception is a sample the FMDV chooser could not place: that
            # failure costs seconds, and the fix (a genome added to the
            # library, a wider scope) is on the library side, so a plain Run
            # tries it again.
            skipped.append({
                "sample": p.name,
                "reason": "it errored in a previous run; tick Force re-run to retry",
                "size_bytes": 0,
            })
            continue
        issue = _step1_input_issue(p, min_bytes)
        if issue:
            skipped.append({"sample": p.name, "reason": issue, "size_bytes": 0})
            continue
        samples.append(p.name)
    return samples, skipped


def wrap_cmd(cfg: Dict, command: str) -> str:
    # PYTHONWARNINGS suppresses two classes of cosmetic noise from each vsnp3
    # worker:
    #   - SyntaxWarning: belt-and-suspenders for any regex literals we haven't
    #     patched yet (the known sites in step1/step2 are fixed in
    #     deploy/vsnp3-patches/v3.16-kapurlab.patch).
    #   - DeprecationWarning from markupsafe's __version__ access. vsnp3 still
    #     uses the deprecated attribute; harmless but spams logs once per
    #     subprocess. Scoped to the markupsafe module so other deprecation
    #     warnings still surface.
    env_prefix = 'PYTHONWARNINGS="ignore::SyntaxWarning,ignore::DeprecationWarning:markupsafe"'
    path_parts: List[str] = []
    tool_bin = _tool_bin_dir(cfg)
    script_bin = _script_bin_dir(cfg)
    if tool_bin:
        path_parts.append(str(tool_bin))
    if script_bin:
        path_parts.append(str(script_bin))
    if path_parts:
        return f"{env_prefix} PATH=\"{':'.join(path_parts)}:$PATH\" {command}"
    return f"{env_prefix} {command}"


def _load_vcf_label_map(cfg: Dict[str, str], label_style: str) -> Dict[str, str]:
    mapping_csv = _find_vcf_refs_csv(cfg)
    if not mapping_csv:
        return {}
    import re as _re
    def _short_label(name: str) -> str:
        name = name.strip()
        if name.lower().startswith("lineage "):
            parts = name.split()
            if len(parts) > 1 and parts[1].isdigit():
                return f"L{parts[1]}"
        if name.lower().startswith("m. "):
            name = name[3:]
        m = _re.match(r"^(L\\d+)\\b", name, _re.IGNORECASE)
        if m:
            return m.group(1).upper()
        tokens = _re.findall(r"[A-Za-z0-9]+", name)
        if not tokens:
            return name or "REF"
        first = tokens[0]
        if first.lower().startswith("l") and first[1:].isdigit():
            return first.upper()
        return first[:1].upper() + first[1:]
    def _rich_label(name: str) -> str:
        name = name.strip()
        if name.lower().startswith("m. "):
            name = name[3:]
        tokens = _re.findall(r"[A-Za-z0-9]+", name)
        if not tokens:
            return name or "REF"
        return "_".join(tokens)
    out: Dict[str, str] = {}
    with mapping_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        for row in reader:
            if len(row) < 2:
                continue
            label, ident = row[0].strip(), row[1].strip()
            if not label or not ident or "number" in label.lower():
                continue
            friendly = _rich_label(label) if label_style == "rich" else _short_label(label)
            out[ident] = friendly
    return out


# Step 2 comparison folders live directly under step2/, named by the vsnp3 run
# stamp (e.g. step2/2026-06-05_13-11-21). Older projects nested them under
# step2/runs/<ts>; those are still recognized for reads.
#
# TWO patterns, because the question is asked for two different reasons.
#
# _STEP2_COMPARISON_RE identifies a comparison folder. It accepts a LABEL after
# the stamp, because people name their comparisons and the GUI used to punish
# them for it: an exact-match-only rule made 203 folders across three influenza
# projects invisible — 2026-04-01_08-21-32_owl_subset,
# 2026-05-28_14-55-36_HPAI_D1-1_AZ-dairy, 2026-02-24_13-52-45_all_vcf, and so on
# — which is precisely the subset someone cared enough about to name. The time is
# optional too (2026-04-24_D1-1_Group-2d2b, 2025-04-25 are both real). A leading
# date is still required, so an unrelated folder under step2/ is not swept in.
#
# _STEP2_STAMP_ONLY_RE stays exact, and is used where the question is "is this a
# nested run folder rather than a results group". Only the GUI creates those, and
# it always names them exactly, so the strict rule is right there — and using the
# permissive one would hide a group legitimately named with a leading date, which
# is the same class of bug (results present, GUI cannot see them) in reverse.
_STEP2_COMPARISON_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})(?:_(?P<time>\d{2}-\d{2}-\d{2}))?(?P<label>.*)$"
)
_STEP2_STAMP_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")

# Dirs under step2/ that are NOT analysis-group output dirs (the VCF database,
# the legacy runs/ wrapper, and the provenance store).
_STEP2_NON_GROUP_DIRS = ("vcf_database", "vcf_source", "runs", "_provenance")


def _step2_split_run_name(name: str) -> Optional[Dict[str, str]]:
    """Split a comparison folder name into stamp / sort key / label, or None.

    `sort_key` is what chronological ordering must use instead of the raw name.
    Sorting the names themselves is subtly wrong once labels exist: of four real
    same-day folders, plain lexicographic order puts 2026-04-24_D1-1_Group-2d2b
    — which carries no time at all — AHEAD of 2026-04-24_23-59-59, while a bare
    2025-04-25 sorts BEHIND every timed folder of its own day. Two opposite
    conventions in one list, and "newest with results" is what the results pane
    relies on to choose a default. Missing time reads as 00-00-00, so a
    date-only folder sorts at the start of its day, and the label only ever
    breaks ties.
    """
    m = _STEP2_COMPARISON_RE.match(name)
    if not m:
        return None
    date, time = m.group("date"), m.group("time")
    label = m.group("label").lstrip("_- ").strip()
    return {
        "stamp": f"{date}_{time}" if time else date,
        "sort_key": f"{date}_{time or '00-00-00'}",
        "label": label,
    }


def _step2_runs_newest_first(run_ids) -> List[str]:
    """Comparison ids, newest first, ordered by their parsed stamp.

    Shared by every caller that used to say sorted(..., reverse=True) on the raw
    names, so the dropdown, the default-run resolver and the "where are my
    results" pointer can never disagree about which comparison is newest.
    """
    def key(run_id: str):
        parts = _step2_split_run_name(run_id)
        # Anything unparseable (a legacy step2/runs/<name>) sorts last rather
        # than crashing the ordering.
        return (parts["sort_key"], parts["label"]) if parts else ("", run_id)
    return sorted(run_ids, key=key, reverse=True)


def _step2_run_dirs(step2_dir: Path) -> Dict[str, Path]:
    """Map run_id -> run directory for a project's step2 area.

    Runs now live directly under ``step2/`` as timestamp-named dirs. Projects
    created before the change kept them under ``step2/runs/<ts>``; those are
    still picked up (the new location wins on a name clash)."""
    runs: Dict[str, Path] = {}
    if step2_dir.is_dir():
        for d in step2_dir.iterdir():
            if d.is_dir() and _STEP2_COMPARISON_RE.match(d.name):
                runs[d.name] = d
    legacy = step2_dir / "runs"
    if legacy.is_dir():
        for d in legacy.iterdir():
            if d.is_dir() and d.name not in runs:
                runs[d.name] = d
    return runs


# ---------------------------------------------------------------------------
# What a run folder actually holds.
#
# A comparison folder passes through states the GUI had no name for, and the one
# it could not name is the one that broke it. step2/run works in this order:
# make the folder, copy every comparison VCF into it, then launch vsnp3 against
# it. vsnp3 consumes those VCFs and writes group folders in their place. So
# "thousands of loose VCFs and no group folders" is the NORMAL state of every
# run for as long as staging takes — minutes on the 8,000-VCF influenza project
# — and the PERMANENT state of a run whose job never started, or died before
# vsnp3 ran.
#
# The results pane counts group folders, so it read that state as "newest
# comparison, no results" and printed "No Step 2 outputs found yet." with 294
# finished comparisons sitting beside it. Naming the state is what lets the
# resolver skip it, the dropdown label it, and the pane explain it.
# ---------------------------------------------------------------------------

# What vsnp3 will actually READ out of a run folder. It discovers inputs with
# glob('*vcf'), so a .vcf.gz staged beside them is counted by nobody: staging
# decompresses instead of copying, and this set says so.
_STEP2_STAGED_VCF_SUFFIXES = (".vcf",)

# vsnp3 drops this in its working directory while a comparison is in flight. It
# is the only in-band progress signal a command-line run leaves behind, and
# nothing in the GUI read it before.
_STEP2_VSNP3_RUNNING_MARKER = "step2_is_running__individual_folders_may_be_complete"

# Written by provenance_writer.append_run_command at dispatch, so its presence
# means the GUI, not the command line, prepared this folder.
_STEP2_GUI_CMD_FILE = "vsnp_gui_step2_run_cmd.txt"

# The run's log, in the comparison folder beside its results, named as Step 1
# names a sample's (run_step1.log). It used to be <projects_root>/.jobs/<random
# id>.log: when a 10,000-sample run failed, the one file holding the error was
# in a hidden folder under a name nobody had been given.
STEP2_LOG_NAME = "run_step2.log"


def _step2_log_path(run_dir: Path) -> Optional[Path]:
    """Where this run's log goes, or None for the job runner's own folder.

    An earlier attempt's log (the folder is being run again) is kept, renamed
    with the time it ended, so running again never erases why it failed before.
    None when the folder cannot be written: a job whose log cannot be opened
    would never start, where vsnp3 itself says what is wrong.
    """
    log = run_dir / STEP2_LOG_NAME
    try:
        if log.exists():
            ended = _dt.fromtimestamp(log.stat().st_mtime).strftime("%Y-%m-%d_%H-%M-%S")
            log.rename(run_dir / f"run_step2_{ended}.log")
        log.touch()
    except OSError as exc:
        logger.warning("Step 2 log cannot be written in %s: %s", run_dir, exc)
        return None
    return log

# Top-level files that are themselves a result, so a run holding one is never
# reported empty. Mirrors what step2_outputs puts in `top`.
_STEP2_TOP_OUTPUT_SUFFIXES = (".html", ".zip")
_STEP2_TOP_OUTPUT_NAMES = ("mismatch_report.csv",)

# Suffixes settled by name alone — see _step2_run_shape for why that matters.
_STEP2_INERT_SUFFIXES = (
    ".xlsx", ".xls", ".txt", ".json", ".csv", ".tsv", ".log", ".png", ".pdf",
    ".svg", ".fasta", ".fa", ".fna", ".tre", ".nwk", ".newick",
)


def _dir_holds_a_file(d: Path) -> bool:
    """True on the FIRST file found, so a wide group folder is never walked.

    Mirrors what step2_outputs will actually render for a group: files at the
    top of the folder, plus anything under its posthoc/ subfolder. The two
    predicates have to agree — if this one says yes where the pane says no, the
    resolver lands on a folder the pane then draws as empty, which is the
    original bug wearing a different hat.
    """
    posthoc = None
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    if e.is_file(follow_symlinks=True):
                        return True
                    if e.name == "posthoc" and e.is_dir(follow_symlinks=False):
                        posthoc = e.path
                except OSError:
                    continue
    except OSError:
        return False
    if posthoc is None:
        return False
    try:
        with os.scandir(posthoc) as it:
            for e in it:
                try:
                    if e.is_file(follow_symlinks=True):
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _step2_run_shape(run_dir: Path) -> Dict[str, Any]:
    """What one run folder holds: one readdir, and no os.stat it can avoid.

    Cost is the point. The listing this feeds runs over every comparison in the
    project — 282 of them on the Ames owl project — and a staging folder among
    them holds one copy of every VCF in the comparison. The previous spelling,
    ``sum(1 for d in run_entry.iterdir() if d.is_dir())``, paid an os.stat per
    entry, so 8,000 loose VCFs cost 8,000 stats. That is where an 89-second run
    listing came from on modified_NL_not_annotated — past the OOD proxy's ~60 s
    read timeout, so its dropdown never arrived at all.

    Two things keep it cheap. Entries carrying a data-file suffix are settled by
    NAME, before is_dir() is ever called, so the staging case does no stat
    whatsoever — including on a filesystem whose readdir returns no d_type,
    where scandir would otherwise fall back to lstat. And nothing is counted
    that is not needed: group folders are counted because the dropdown shows the
    number, but only enough of them are opened to answer "did this run produce
    anything", which stops at the first non-empty one.
    """
    shape: Dict[str, Any] = {
        "readable": True,
        "groups": 0,
        "staged_vcfs": 0,
        "has_top_output": False,
        "has_gui_cmd": False,
        "running_marker": False,
        "has_results": False,
    }
    group_paths: List[str] = []
    try:
        with os.scandir(run_dir) as it:
            for entry in it:
                name = entry.name
                low = name.lower()
                # Name-only decisions first. Every `continue` below is one stat
                # not performed, which is what makes a staging folder cheap.
                if low.endswith(_STEP2_STAGED_VCF_SUFFIXES):
                    shape["staged_vcfs"] += 1
                    continue
                if low.endswith(_STEP2_TOP_OUTPUT_SUFFIXES) or low in _STEP2_TOP_OUTPUT_NAMES:
                    shape["has_top_output"] = True
                    continue
                if name == _STEP2_GUI_CMD_FILE:
                    shape["has_gui_cmd"] = True
                    continue
                if name == _STEP2_VSNP3_RUNNING_MARKER:
                    shape["running_marker"] = True
                    continue
                if low.endswith(_STEP2_INERT_SUFFIXES):
                    continue
                if name.startswith(".") or name in _STEP2_NON_GROUP_DIRS:
                    continue
                if _STEP2_STAMP_ONLY_RE.match(name):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                shape["groups"] += 1
                group_paths.append(entry.path)
    except OSError:
        shape["readable"] = False
        return shape

    if shape["has_top_output"]:
        shape["has_results"] = True
    else:
        for path in group_paths:
            if _dir_holds_a_file(Path(path)):
                shape["has_results"] = True
                break
    return shape


_VP1_TREE_STALE_S = 15 * 60.0


def _vp1_tree_run_state(run_dir: Path, run_id: str) -> str:
    """"running" or "interrupted" for a VP1 tree folder that has no tree yet;
    "" for any other folder, including a finished tree.

    The job manager forgets a job when the backend restarts, and the RAxML it
    started keeps going on its own, so liveness cannot come from the job. The
    log RAxML appends to does the job instead: a write within the last fifteen
    minutes is a build still running (a bootstrap replicate on 2,000 VP1
    sequences takes about 30 s), anything older is a build that died."""
    if "_VP1-tree" not in run_id:
        return ""
    vp1 = run_dir / "VP1"
    try:
        if not vp1.is_dir() or any(vp1.glob("*.tre")):
            return ""
        newest = max((p.stat().st_mtime for p in vp1.iterdir()), default=0.0)
    except OSError:
        return ""
    if newest and time.time() - newest < _VP1_TREE_STALE_S:
        return "running"
    # RAxML writes nothing during its final search after the bootstraps,
    # which on a large alignment is longer than the staleness window, so a
    # quiet folder is only interrupted when no process names it any more.
    return "running" if _process_names_path(vp1) else "interrupted"


def _process_names_path(path: Path) -> bool:
    """True when a live process has this path on its command line (the
    mafft or RAxML a tree build started, found again after a backend restart
    that forgot the job). Linux /proc first; pgrep -f elsewhere."""
    needle = str(path)
    proc = Path("/proc")
    if proc.is_dir():
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if needle.encode() in cmdline:
                return True
        return False
    try:
        return subprocess.run(["pgrep", "-f", needle], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _step2_run_state(shape: Dict[str, Any], is_live: bool) -> str:
    """Name the state, from the folder plus whether a job is alive on it.

    The marker alone cannot mean "running": vsnp3 leaves it behind when it is
    killed, and a stale marker reported as running forever is the same silent
    dead end in different words. Liveness decides; the marker only separates
    "was interrupted" from "was never started".
    """
    if not shape["readable"]:
        return "unreadable"
    if shape["has_results"]:
        return "results"
    if is_live:
        return "running"
    if shape["running_marker"]:
        return "interrupted"
    if shape["staged_vcfs"]:
        return "staged"
    return "empty"


def _step2_live_run_id(step2_dir: Path) -> str:
    """The run id a live Step 2 job is working in, or "".

    Costs one JobManager lookup (plus, for a run orphaned by a backend restart,
    one liveness check) — resolved ONCE per listing, not per run folder.
    """
    if not _step2_active_job(step2_dir):
        return ""
    try:
        return (step2_dir / ".current_run").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _find_group_fasta(group_dir: Path) -> Optional[Path]:
    for pattern in ("*.fasta", "*.fa", "*.fna"):
        matches = sorted(group_dir.glob(pattern))
        if matches:
            return matches[-1]
    return None


# str(path) -> (mtime_ns, size, (records, columns, has_outgroup)). A finished
# run's alignments are write-once, so the key is exact: one fstat replaces a
# full read for an unchanged file, and a rewritten file changes size/mtime and
# recomputes. Without this, step2_outputs streamed EVERY group's alignment on
# EVERY call — 116 MB and ~1.5–3 s of line iteration per request on a 63-group
# run, repeated 2–3× per project switch and every 3 s while a posthoc job was
# being polled: the dominant steady-state load on a shared login node.
_FASTA_DIMS_CACHE: Dict[str, tuple] = {}
_FASTA_DIMS_CACHE_MAX = 8192


def _fasta_dims(fasta_path: Optional[Path]) -> tuple[int, int, bool]:
    """(records, alignment columns, is one of them the outgroup) — one pass.

    The record count already had to be read here to decide whether the
    SNP-distance tool can run, so the group's SHAPE comes free with it: every
    record in an alignment is the same length, so the first one's length is
    the number of SNP positions, and that is exactly the column count of the
    group's SNP tables (verified equal on every group of a 63-group run).

    Taking it from the alignment rather than from a table is not just cheaper,
    it is the only source that gives ONE number for a wide group: vSNP3 splits
    a cascade table at 10,000 columns, so MTBC0-All's 102,165 positions arrive
    as eleven files, and no single one of them describes the group.

    Only the first record's lines are measured — the `records == 1` test costs
    a comparison per line and saves reading 100 MB of sequence into strings.
    """
    if not fasta_path:
        return 0, 0, False
    try:
        st = fasta_path.stat()
    except OSError:
        return 0, 0, False
    key = str(fasta_path)
    hit = _FASTA_DIMS_CACHE.get(key)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    records = 0
    columns = 0
    has_outgroup = False
    try:
        with fasta_path.open("r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                if line.startswith(">"):
                    records += 1
                    if line[1:].strip().lower() == "root":
                        has_outgroup = True
                    continue
                if records == 1:
                    columns += len(line.strip())
    except OSError:
        return 0, 0, False
    if len(_FASTA_DIMS_CACHE) > _FASTA_DIMS_CACHE_MAX:
        _FASTA_DIMS_CACHE.clear()
    _FASTA_DIMS_CACHE[key] = (st.st_mtime_ns, st.st_size, (records, columns, has_outgroup))
    return records, columns, has_outgroup


def _step2_read_run_metadata(run_dir: Path) -> Dict[str, Any]:
    """started_at / status / reference from run_metadata.json, defensively.

    The guard is wider than it looks like it needs to be, for a reason. These
    folders are written by vsnp3 from the command line as often as by the GUI,
    and the previous spelling caught only JSONDecodeError and OSError around the
    read — so FIVE conditions in any ONE folder returned a 500 for the whole
    listing: dispatch_state present but null, a reference stored as a bare
    string by an older schema, `null` as the file's entire contents, one
    non-UTF-8 byte (UnicodeDecodeError is a ValueError, not an OSError, so it
    walked straight through), and an unreadable file. The frontend dropped that
    500 without a word, so one bad folder out of 282 left no dropdown, no
    comparisons, and no error anywhere in the UI.
    """
    out: Dict[str, Any] = {"started_at": None, "status": "unknown", "reference": "",
                           "failure": ""}
    meta_path = run_dir / "run_metadata.json"
    try:
        if not meta_path.exists():
            # No record at all: a command-line run, or a GUI run whose
            # provenance write failed. Neither is a reason to claim "running" —
            # the derived state below is the honest answer for those.
            return out
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return out
    if not isinstance(meta, dict):
        return out
    started = meta.get("started_at")
    out["started_at"] = started if isinstance(started, str) else None
    status = meta.get("status")
    out["status"] = status if isinstance(status, str) and status else "running"
    failure = meta.get("failure")
    if isinstance(failure, dict) and isinstance(failure.get("reason"), str):
        out["failure"] = failure["reason"]
    dispatch = meta.get("dispatch_state")
    if isinstance(dispatch, dict):
        ref = dispatch.get("reference")
        if isinstance(ref, dict):
            name = ref.get("name")
            out["reference"] = name if isinstance(name, str) else ""
        elif isinstance(ref, str):
            out["reference"] = ref
    return out


# figtree_groups.tsv is gone, deliberately.
#
# It was written into every comparison folder from a scan of the WHOLE
# vcf_database — one row per database entry, taxon name and all — so a run
# comparing ten samples shipped a tab-separated list of every isolate in the
# project. Nothing read it: no FigTree annotation step, nothing in vsnp3,
# nothing in this GUI. A file that names every sample you have, sitting in a
# folder you hand to someone who should see ten of them, has to justify its
# existence, and this one could not.


def _count_vcfs(folder: Path) -> int:
    """Count *.vcf and *.vcf.gz files at the top level of a DB folder."""
    try:
        return sum(
            1 for p in folder.iterdir()
            if p.is_file() and (p.name.endswith(".vcf") or p.name.endswith(".vcf.gz"))
        )
    except OSError:
        return 0


def _resolved_vcf_db_folders(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Discover VCF DBs as a 2-level tree under vcf_db_folders_root:
        <root>/<reference>/<db_name>/*.vcf

    Each entry carries:
        path           absolute folder path
        reference      parent dir name (matches vsnp3 reference key)
        name           leaf folder name (display name)
        sample_count   live count of *.vcf / *.vcf.gz at top level
        enabled        bool (user toggle; shared entries always True in V1)
        scope          "shared" | "user"

    Shared entries (auto-discovered) are emitted first; user entries (explicit
    config list) follow. Paths are deduplicated. User entries must declare
    their reference in the config item dict; legacy plain-string entries are
    surfaced with reference="" and the GUI can prompt the user to set one."""
    result: List[Dict[str, Any]] = []
    seen: set = set()

    def _emit(path: Path, reference: str, scope: str, enabled: bool):
        p = str(path.resolve())
        if p in seen:
            return
        result.append({
            "path": p,
            "reference": reference,
            "name": path.name,
            "sample_count": _count_vcfs(path),
            "enabled": enabled,
            "scope": scope,
        })
        seen.add(p)

    disabled_shared = set(cfg.get("disabled_vcf_db_paths", []) or [])
    root = cfg.get("vcf_db_folders_root", "")
    if root:
        for ref_dir in _open_subdirs(Path(root)):
            for db_dir in _open_subdirs(ref_dir):
                resolved = str(db_dir.resolve())
                _emit(db_dir, reference=ref_dir.name, scope="shared",
                      enabled=resolved not in disabled_shared)

    for entry in cfg.get("vcf_db_folders", []) or []:
        if isinstance(entry, dict):
            raw = entry.get("path")
            enabled = entry.get("enabled", True)
            reference = entry.get("reference", "") or ""
        else:
            raw = str(entry)
            enabled = True
            reference = ""
        if not raw:
            continue
        p = Path(raw).expanduser()
        _emit(p, reference=reference, scope="user", enabled=bool(enabled))
    return result


# (config key) -> (csv path or None, time this answer expires)
_VCF_REFS_CSV_CACHE: Dict[tuple, tuple] = {}
_VCF_REFS_CSV_NEGATIVE_TTL = 60.0


def _find_vcf_refs_csv(cfg: Dict[str, str]) -> Optional[Path]:
    """Where the tree-relabel csv is, remembered.

    Discovery walks every panel folder under vcf_db_folders_root and COUNTS
    the VCFs in each (_resolved_vcf_db_folders) — fine once per Step 2 run,
    which is all it used to be asked for, and not fine on every SNP-table
    preview, list-box keystroke and group search, which now consult the alias
    index. A found path is re-validated with one stat; "no csv" — the case for
    every reference without a panel — is believed for a minute.
    """
    key = (
        str(cfg.get("vcf_db_folders_root", "") or ""),
        json.dumps(cfg.get("vcf_db_folders", []) or [], sort_keys=True, default=str),
        str(cfg.get("vsnp3_path", "") or ""),
        str(cfg.get("projects_root", "") or ""),
    )
    now = time.monotonic()
    hit = _VCF_REFS_CSV_CACHE.get(key)
    if hit is not None:
        found, expires = hit
        if found is not None:
            if found.exists():
                return found
        elif now < expires:
            return None
    found = _discover_vcf_refs_csv(cfg)
    if len(_VCF_REFS_CSV_CACHE) > 16:
        _VCF_REFS_CSV_CACHE.clear()
    _VCF_REFS_CSV_CACHE[key] = (found, now + (0 if found else _VCF_REFS_CSV_NEGATIVE_TTL))
    return found


def _discover_vcf_refs_csv(cfg: Dict[str, str]) -> Optional[Path]:
    candidates: List[Path] = []
    for folder in _resolved_vcf_db_folders(cfg):
        path = Path(folder["path"])
        candidates.append(path / "VCF_refs.csv")
        candidates.append(path / "vcf_refs.csv")
        candidates.append(path.parent / "VCF_refs.csv")
        candidates.append(path.parent / "vcf_refs.csv")
    vsnp3_path = Path(cfg.get("vsnp3_path", ""))
    if vsnp3_path:
        candidates.append(vsnp3_path / "VCF_REFS" / "VCF_refs.csv")
        candidates.append(vsnp3_path / "VCF_REFS" / "vcf_refs.csv")
    projects_root = Path(cfg.get("projects_root", ""))
    if projects_root:
        parent = projects_root.parent
        candidates.append(parent / "VCF_REFS" / "VCF_refs.csv")
        candidates.append(parent / "VCF_REFS" / "vcf_refs.csv")
    for c in candidates:
        try:
            if c.exists():
                return c
        except OSError:      # in a folder closed to this account
            continue
    return None


def _build_tree_label_script(step2_dir: Path, cfg: Dict[str, str], label_style: str) -> Optional[Path]:
    mapping_csv = _find_vcf_refs_csv(cfg)
    if not mapping_csv:
        return None
    script_path = step2_dir / "_label_trees.py"
    script = """\
import csv
import io
import re
from pathlib import Path

mapping_csv = Path("__MAPPING_CSV__")
step2_dir = Path("__STEP2_DIR__")
label_style = "__LABEL_STYLE__"

def short_label(name: str) -> str:
    name = name.strip()
    if name.lower().startswith("lineage "):
        parts = name.split()
        if len(parts) > 1 and parts[1].isdigit():
            return "L{}".format(parts[1])
    if name.lower().startswith("m. "):
        name = name[3:]
    m = re.match(r"^(L\\d+)\\b", name, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    tokens = re.findall(r"[A-Za-z0-9]+", name)
    if not tokens:
        return name or "REF"
    first = tokens[0]
    if first.lower().startswith("l") and first[1:].isdigit():
        return first.upper()
    return first[:1].upper() + first[1:]

def rich_label(name: str) -> str:
    name = name.strip()
    if name.lower().startswith("m. "):
        name = name[3:]
    tokens = re.findall(r"[A-Za-z0-9]+", name)
    if not tokens:
        return name or "REF"
    return "_".join(tokens)

def load_mapping(path: Path):
    out = {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        for row in reader:
            if len(row) < 2:
                continue
            label, ident = row[0].strip(), row[1].strip()
            if not label or not ident or "number" in label.lower():
                continue
            if label_style == "rich":
                friendly = rich_label(label)
            else:
                friendly = short_label(label)
            out[ident] = friendly + "_" + ident
    return out

mapping = load_mapping(mapping_csv)
if not mapping:
    raise SystemExit(0)

def load_color_map(step2_dir: Path):
    # Map accession -> color based on source type (sample vs reference)
    db_dir = step2_dir / "vcf_database"
    if not db_dir.exists():
        db_dir = step2_dir / "vcf_source"
    manifest = db_dir / ".vcf_source_manifest.csv"
    out = {}
    if not manifest.exists():
        return out
    with manifest.open("r", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            name = (row.get("filename") or "").strip()
            source_type = (row.get("source_type") or "").strip()
            m = re.search(r"(SRR\\d+|ERR\\d+|DRR\\d+|SRX\\d+|ERX\\d+|DRX\\d+)", name)
            if not m:
                continue
            ident = m.group(1)
            out[ident] = "#d1495b" if source_type == "step1" else "#2b6cb0"
    return out

color_map = load_color_map(step2_dir)

def annotate_newick(text: str, color_map: dict) -> str:
    # Add FigTree-style color annotations before branch length.
    def repl(match):
        label = match.group(2)
        m = re.search(r"(SRR\\d+|ERR\\d+|DRR\\d+|SRX\\d+|ERX\\d+|DRX\\d+)", label)
        if not m:
            return match.group(0)
        ident = m.group(1)
        color = color_map.get(ident)
        if not color:
            return match.group(0)
        return match.group(1) + label + "[&!color=" + color + "]:"
    return re.sub(r"([,(])([^:(),]+):", repl, text)

tree_files = list(step2_dir.rglob("*.tre")) + list(step2_dir.rglob("*.tree")) + list(step2_dir.rglob("*.nwk"))
for path in tree_files:
    if "_labeled" in path.stem:
        continue
    text = path.read_text(encoding="utf-8", errors="ignore")
    for ident, label in mapping.items():
        text = re.sub(rf"\\b" + re.escape(ident) + r"(_zc\\.vcf(?:\\.gz)?)\\b", label + r"\\1", text)
        text = re.sub(rf"\\b" + re.escape(ident) + r"\\b", label, text)
    labeled = path.with_name(path.stem + "_labeled" + path.suffix)
    labeled.write_text(text, encoding="utf-8")
    # Write a NEXUS file with color annotations for FigTree
    annotated = annotate_newick(text, color_map)
    nexus_path = labeled.with_suffix(".nexus")
    nexus_path.write_text(
        \"#NEXUS\\nbegin trees;\\n  tree tree1 = \" + annotated.strip() + \"\\nend;\\n\",
        encoding=\"utf-8\"
    )
"""
    script = (
        script.replace("__MAPPING_CSV__", str(mapping_csv))
        .replace("__STEP2_DIR__", str(step2_dir))
        # Substituted into a Python string literal in the generated program, so
        # a value containing a quote would inject code. Only "short" and "rich"
        # mean anything (see _load_vcf_label_map); anything else was already
        # treated as "short", so pinning it here changes no behaviour.
        .replace("__LABEL_STYLE__", label_style if label_style in ("short", "rich") else "short")
    )
    script_path.write_text(script, encoding="utf-8")
    return script_path


def conda_python_cmd(cfg: Dict, code: str, args: Optional[List[str]] = None) -> List[str]:
    args = args or []
    return [sys.executable, "-c", code, *args]


class ConfigUpdate(BaseModel):
    vsnp3_path: Optional[str] = None
    projects_root: Optional[str] = None
    shared_projects_root: Optional[str] = None
    saved_project_roots: Optional[List[str]] = None
    saved_vsnp3_paths: Optional[List[str]] = None
    bcftools_path: Optional[str] = None
    step1_max_parallel: Optional[int] = None
    sra: Optional[Dict] = None


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1)
    scope: Optional[str] = None  # "personal" (default) or "shared"
    reference: Optional[str] = None


class SraRequest(BaseModel):
    accessions: List[str]
    folder: Optional[str] = None


# FASTQ names the server-side picker offers and link-local accepts. Step 1
# pairs on _1/_2 (or _R1/_R2) of gzipped reads, so uncompressed .fastq is
# deliberately not in this list.
_FASTQ_SUFFIXES = (".fastq.gz", ".fq.gz")


class LinkLocalRequest(BaseModel):
    path: str = ""
    # Multi-select from the server-side file picker. Each entry is an absolute
    # path to a FASTQ (or a directory, treated the same as `path`). Kept
    # separate from `path` so existing single-path callers are unchanged.
    paths: List[str] = []


class OntImportSample(BaseModel):
    barcode: str
    sample: str = ""          # empty: the barcode name is used


class OntImportRequest(BaseModel):
    """A MinKNOW run folder to import as one FASTQ per barcode (app.ont_import)."""
    run_dir: str
    samples: List[OntImportSample] = []   # commit only: the barcodes to import
    include_unclassified: bool = False


class SeqImportRow(BaseModel):
    """One edited row of a sequence-import preview (app.seq_import)."""
    id: int
    name: str = ""
    role: str = "sample"        # sample | context
    serotype: str = ""
    lineage: str = ""
    country: str = ""
    year: str = ""
    host: str = ""
    accession: str = ""
    isolate: str = ""


class SeqImportCommitRequest(BaseModel):
    token: str
    rows: List[SeqImportRow] = []
    # How deep the simulated reads are made (seq_import.clamp_depth holds it
    # to 1..1000; anything unusable falls back to 100).
    depth: Optional[int] = None


class ImportVcfRequest(BaseModel):
    source_paths: List[str] = []
    include_step1: bool = False
    reference: Optional[str] = None
    action: Optional[str] = "copy"  # copy | link
    on_conflict: Optional[str] = "skip"  # skip | overwrite | rename
    allow_mismatch: bool = False
    prefix_duplicates: bool = False
    dedupe: bool = False
    allow_fuzzy_match: bool = True
    confirm_large: bool = False


class Step1Request(BaseModel):
    reference: Optional[str] = None
    debug: bool = False
    assemble_unmap: bool = False
    nanopore: bool = False
    force_rerun: bool = False   # re-align even samples already marked Complete
    # Cap each staged FASTQ at roughly trim_mb megabytes before aligning it.
    # Off by default: an untrimmed run aligns exactly the reads Grab staged,
    # which is what every existing project expects.
    trim: bool = False
    trim_mb: Optional[int] = 200
    # FMDV mode only: bounds the per-sample reference choice. "FMDV" (any
    # lineage), a serotype such as "SAT1", a lineage such as "SAT1/I", or a
    # pinned "genome:<safe>". Ignored unless project.json has "mode": "fmdv".
    fmdv_scope: Optional[str] = None


# ---- FMDV mode -------------------------------------------------------------
# A project whose project.json carries "mode": "fmdv" chooses its reference
# PER SAMPLE inside the Step 1 batch (bin/fmdv_choose_reference.py), because
# FMDV topotypes within one serotype differ by up to 21% and nanopore reads
# stop mapping past roughly 10 to 15%. Everything from -t onwards is the
# ordinary vsnp3 path. See docs/FMDV_MODE.md.
_FMDV_SCOPE_RE = re.compile(r"^(FMDV|[A-Za-z0-9]+(?:/[A-Za-z0-9.+-]+)?|genome:[A-Za-z0-9._-]+)$")


def _project_mode(project_dir: Path) -> str:
    try:
        return str(json.loads((project_dir / "project.json").read_text()).get("mode", "") or "").strip().lower()
    except (OSError, json.JSONDecodeError, AttributeError):
        return ""


def _require_fmdv_scope(value: Optional[str]) -> str:
    v = (value or "FMDV").strip()
    if not _FMDV_SCOPE_RE.match(v):
        raise HTTPException(status_code=400, detail=f"Invalid FMDV reference scope: {v!r}")
    return v


def _project_fmdv_scope(project_dir: Path) -> str:
    """The Step 1 scope lives in its own project.json key. The ordinary
    `reference` key keeps vsnp_gui's meaning, the reference a Step 2
    comparison is made on, so Build's filter and Run's veto work unchanged."""
    try:
        return str(json.loads((project_dir / "project.json").read_text()).get("fmdv_scope", "") or "").strip()
    except (OSError, json.JSONDecodeError, AttributeError):
        return ""


def _fmdv_primer_set(lib: Path, project_dir: Path) -> str:
    """Path of the amplicon primer FASTA for this project, or "" for none."""
    try:
        want = str(json.loads((project_dir / "project.json").read_text()).get("fmdv_primers", "") or "").strip()
    except (OSError, ValueError):
        want = ""
    if want.lower() == "none":
        return ""
    pdir = lib / "primers"
    if want:
        cand = pdir / Path(want).name
        return str(cand) if cand.is_file() else ""
    sets = sorted(pdir.glob("*.fasta")) if pdir.is_dir() else []
    default = pdir / "default.fasta"
    if default.is_file():
        return str(default)
    return str(sets[0]) if len(sets) == 1 else ""


def _fmdv_is_lib_reference(cfg: Dict, name: str) -> bool:
    """True when `name` is a genome in the FMDV library (a safe name)."""
    lib = fmdv_reflib(cfg)
    try:
        idx = json.loads((lib / "lineages.json").read_text())
    except (OSError, ValueError):
        return False
    return any(g.get("safe") == name for g in idx.get("genomes", []))


class Step2Request(BaseModel):
    reference: Optional[str] = None
    no_filters: bool = False
    qual_threshold: Optional[int] = 150
    n_threshold: Optional[int] = 50
    mq_threshold: Optional[int] = 56
    all_vcf: bool = True
    label_style: Optional[str] = "short"
    find_new_filters: bool = False
    hash_groups: bool = False
    show_groups: bool = False
    html_tree: bool = False
    dp: bool = False
    density_threshold: Optional[int] = None
    density_window: Optional[int] = None
    bootstrap: int = 0
    # Authoritative exclusion sets the UI sends so the run never silently
    # ignores exclusions a debounced save hadn't flushed. Kept as two tiers so
    # the panel exemption can apply to Step 1 exclusions only (build-list
    # exclusions are explicit per-run choices and are never exempted).
    step1_exclude: Optional[List[str]] = None   # tier B
    build_exclude: Optional[List[str]] = None   # tier C
    # The samples this run compares, named positively. THIS is what decides the
    # run; the exclusion tiers above only maintain their stores and still feed
    # vsnp3's -remove_by_name. Sending the complement instead was the shape of
    # the bug: a complement can only be computed over the files the selection UI
    # could see, so any database entry it could not see was, by construction,
    # never excluded and always compared. When absent (an older frontend) the
    # denylist path below is taken unchanged.
    include: Optional[List[str]] = None
    # Deprecated merged field (older frontends). Treated as build-list (tier C)
    # so it is never panel-exempted — safe default.
    exclude: Optional[List[str]] = None
    # Dispatch vsnp3 into an EXISTING run folder whose VCFs are already staged,
    # instead of making a new folder and copying them again. Set by the results
    # pane's "Run this comparison" button on a run that staged and then never
    # started. Re-staging 8,000 VCFs that are already sitting there is minutes
    # of pointless copying, and it would strand the original folder for the
    # resolver to keep stepping over.
    resume_run_id: Optional[str] = None


class PosthocRunRequest(BaseModel):
    group: str
    tool: str
    scope: Optional[str] = "all"
    # Which step2 run the group belongs to. Groups live under a timestamped run
    # dir (step2/<run_id>/<group>); without this the group can't be located and
    # the run 404s on the current layout. None → resolver picks current/latest.
    run_id: Optional[str] = None


class PosthocScanRequest(BaseModel):
    folders: List[str]


class PosthocResolveRequest(BaseModel):
    samples: List[str]
    roots: Optional[List[str]] = None


class VcfEditRequest(BaseModel):
    sample: str
    locus: str
    new_alt: str
    note: Optional[str] = ""
    reason: Optional[str] = ""
    user: Optional[str] = ""
    # Raise the quality gates Step 2 filters on (QUAL, MQ, AC) to values that
    # pass, for a call the curator has confirmed in IGV. On by default: an edit
    # that Step 2 then discards is the reported problem. See _curation_plan.
    pass_filters: Optional[bool] = True


class VcfLookupRequest(BaseModel):
    sample: str
    locus: str


@app.get("/api/health")
def health():
    return {"status": "ok"}


def _path_is_executable(path_str: str) -> bool:
    p = Path(path_str)
    return p.is_file() and os.access(p, os.X_OK)


@app.get("/api/config")
def get_config():
    cfg = load_config()
    root_dir = Path(__file__).resolve().parent.parent.parent
    cfg["gui_root"] = str(root_dir)
    # Deployed checkout's version (git describe) — what the dashboard shows.
    cfg["app_version"] = APP_VERSION
    # What this launch context would use on its own, so Settings can label the
    # effective values "Site default" vs "Custom" and offer a one-click reset.
    cfg["path_defaults"] = site_path_defaults(
        (cfg.get("path_overrides") or {}).get("vsnp3_path", "")
    )
    # Why the Projects root cannot be used ("" when it can), and where job logs
    # are going meanwhile; the app shows both until another root is chosen.
    cfg["projects_root_problem"] = _place_jobs(cfg)
    cfg["jobs_dir"] = str(job_manager.jobs_dir)
    shared_root = cfg.get("shared_projects_root", "").strip()
    cfg["_validation"] = {
        "vsnp3_path": Path(cfg.get("vsnp3_path", "")).is_dir() if cfg.get("vsnp3_path", "").strip() else False,
        "projects_root": not cfg["projects_root_problem"] and Path(str(cfg["projects_root"]).strip()).is_dir(),
        "shared_projects_root": Path(shared_root).is_dir() if shared_root else None,
        "bcftools_path": _path_is_executable(cfg.get("bcftools_path", "")) if cfg.get("bcftools_path", "").strip() else None,
    }
    return cfg


def _cleaned_path_list(paths: List[str]) -> List[str]:
    # Curated, user-managed bookmarks (add/remove in Settings). Store a
    # de-duplicated, order-preserving list of non-empty paths.
    seen, cleaned = set(), []
    for r in paths:
        r = (r or "").strip()
        if r and r not in seen:
            seen.add(r)
            cleaned.append(r)
    return cleaned


@app.post("/api/config")
def update_config(update: ConfigUpdate):
    cfg = load_config()
    # A new Projects root this account cannot write is refused before anything
    # is saved: once saved, every start used to die making <root>/.jobs. The
    # root already saved is not re-judged, so a Save of other settings is never
    # held hostage to it; the app reports that one instead (get_config).
    new_root = None
    if update.projects_root is not None:
        new_root = update.projects_root.strip()
        if new_root.startswith("~"):
            new_root = str(Path(new_root).expanduser())
        if new_root != (cfg.get("projects_root") or "").strip():
            problem = projects_root_problem(new_root)
            if problem:
                raise HTTPException(
                    status_code=400,
                    detail=f"Projects root not saved: {problem} Nothing was changed; "
                           "choose a folder this account can write.",
                )
    # Site-derived paths: an explicit value is stored as a per-user override;
    # empty — or exactly the site default — clears it, so the setting follows
    # the launch context again (set_path_override in config.py).
    if update.vsnp3_path is not None:
        set_path_override(cfg, "vsnp3_path", update.vsnp3_path)
    if update.bcftools_path is not None:
        set_path_override(cfg, "bcftools_path", update.bcftools_path)
    if update.shared_projects_root is not None:
        set_path_override(cfg, "shared_projects_root", update.shared_projects_root)
    if new_root is not None:
        cfg["projects_root"] = new_root
    if update.saved_project_roots is not None:
        cfg["saved_project_roots"] = _cleaned_path_list(update.saved_project_roots)
    if update.saved_vsnp3_paths is not None:
        cfg["saved_vsnp3_paths"] = _cleaned_path_list(update.saved_vsnp3_paths)
    if update.step1_max_parallel is not None:
        cfg["step1_max_parallel"] = update.step1_max_parallel
    if update.sra is not None:
        cfg["sra"].update(update.sra)
    # Recompute the effective values from the (possibly changed) overrides so
    # the response reflects what the next run will actually use.
    apply_site_paths(cfg)
    save_config(cfg)
    # New job logs follow the root now, as they would after a restart.
    cfg["projects_root_problem"] = _place_jobs(cfg)
    cfg["jobs_dir"] = str(job_manager.jobs_dir)
    return cfg


def _disk_usage_for(p: Path) -> Optional[Dict[str, int]]:
    """Free/total bytes for the filesystem holding `p`, or None if unavailable.

    Shown in the folder picker so a project root is not chosen on a volume that
    cannot hold the run — a Step 1 batch of a few thousand samples is easily
    several TB of intermediates.
    """
    try:
        usage = shutil.disk_usage(p)
    except OSError:
        return None
    return {"total": usage.total, "free": usage.free, "used": usage.used}


@app.get("/api/browse-dirs")
def browse_dirs(path: str = "", include_files: bool = False, exts: str = ""):
    """List sub-directories of `path` for the project-root folder picker.

    Runs as the OOD session user, so the OS filesystem permissions are the only
    limit on what can be browsed (no artificial base restriction). Defaults to
    the user's home when no path is given. Returns the resolved path, its parent
    (null at the filesystem root), the immediate sub-directories, and the free /
    total bytes on the filesystem holding it.

    With ?include_files=1 the response also carries the immediate regular files,
    optionally narrowed to a comma-separated ?exts= suffix list (case
    insensitive, e.g. ".fastq.gz,.fq.gz"). This backs the server-side file
    picker for "Add local FASTQ", so files that already live on the server are
    selected in place rather than round-tripped through a browser upload.
    """
    try:
        p = (Path(path).expanduser() if path.strip() else Path.home()).resolve()
    except (OSError, RuntimeError):
        raise HTTPException(status_code=400, detail="Invalid path")
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"Not a directory: {p}")
    suffixes = tuple(
        s.strip().lower() for s in exts.split(",") if s.strip()
    )
    entries: List[Dict[str, str]] = []
    files: List[Dict] = []
    try:
        for child in sorted(p.iterdir(), key=lambda c: c.name.lower()):
            if child.name.startswith("."):
                continue
            try:
                if child.is_dir():
                    entries.append({"name": child.name, "path": str(child)})
                elif include_files and child.is_file():
                    if suffixes and not child.name.lower().endswith(suffixes):
                        continue
                    try:
                        size = child.stat().st_size
                    except OSError:
                        size = 0
                    files.append(
                        {"name": child.name, "path": str(child), "size": size}
                    )
            except OSError:
                continue
    except PermissionError:
        raise HTTPException(status_code=403, detail=f"Permission denied: {p}")
    parent = str(p.parent) if p.parent != p else None
    return {
        "path": str(p),
        "parent": parent,
        "entries": entries,
        "files": files,
        "disk": _disk_usage_for(p),
        # A hint for the Projects-root picker, from permission bits: one call,
        # nothing written while browsing. Saving the root makes the real check
        # (projects_root_problem), which writes.
        "writable": os.access(p, os.W_OK | os.X_OK),
    }


@app.get("/api/disk-usage")
def disk_usage(path: str = ""):
    """Free/total bytes for the filesystem holding `path` (blank -> home).

    Used by the Settings panel to show headroom for the current Projects root
    without re-listing its contents.
    """
    try:
        p = (Path(path).expanduser() if path.strip() else Path.home()).resolve()
    except (OSError, RuntimeError):
        raise HTTPException(status_code=400, detail="Invalid path")
    return {"path": str(p), "disk": _disk_usage_for(p)}


class VcfDbFolderAction(BaseModel):
    action: str  # "add", "remove", "toggle"
    path: Optional[str] = None
    index: Optional[int] = None
    reference: Optional[str] = None  # required for "add" — which reference this DB targets


@app.get("/api/vcf-db-folders")
def get_vcf_db_folders():
    cfg = load_config()
    return _resolved_vcf_db_folders(cfg)


@app.post("/api/vcf-db-folders")
def update_vcf_db_folders(payload: VcfDbFolderAction):
    """Mutates the user's explicit vcf_db_folders list. Shared (auto-discovered)
    entries are read-only — managed via the filesystem at vcf_db_folders_root."""
    cfg = load_config()
    folders = cfg.get("vcf_db_folders", [])
    target_path = (
        str(Path(payload.path).expanduser().resolve())
        if payload.path
        else None
    )
    if payload.action == "add":
        if not target_path:
            raise HTTPException(status_code=400, detail="path is required for add")
        ref = (payload.reference or "").strip()
        if not ref:
            raise HTTPException(status_code=400, detail="reference is required for add")
        if not any(
            (f.get("path") if isinstance(f, dict) else str(f)) == target_path
            for f in folders
        ):
            folders.append({"path": target_path, "enabled": True, "reference": ref})
    elif payload.action == "remove":
        if target_path:
            folders = [
                f for f in folders
                if (f.get("path") if isinstance(f, dict) else str(f)) != target_path
            ]
        elif payload.index is not None and 0 <= payload.index < len(folders):
            folders.pop(payload.index)
    elif payload.action == "toggle":
        # First check if path matches a user-explicit entry — flip its enabled.
        # Otherwise treat as a shared path: add/remove from disabled_vcf_db_paths.
        idx = None
        if target_path:
            for i, f in enumerate(folders):
                fp = f.get("path") if isinstance(f, dict) else str(f)
                if fp == target_path:
                    idx = i
                    break
        elif payload.index is not None and 0 <= payload.index < len(folders):
            idx = payload.index
        if idx is not None and isinstance(folders[idx], dict):
            folders[idx]["enabled"] = not folders[idx].get("enabled", True)
        elif target_path:
            disabled = list(cfg.get("disabled_vcf_db_paths", []) or [])
            if target_path in disabled:
                disabled = [p for p in disabled if p != target_path]
            else:
                disabled.append(target_path)
            cfg["disabled_vcf_db_paths"] = disabled
    else:
        raise HTTPException(status_code=400, detail="action must be add, remove, or toggle")
    cfg["vcf_db_folders"] = folders
    save_config(cfg)
    return _resolved_vcf_db_folders(cfg)


class RefPathRequest(BaseModel):
    path: str


class RefDownloadRequest(BaseModel):
    accession: str
    output_dir: str
    display_name: Optional[str] = None


@app.get("/api/references")
def references():
    return list_references(load_config())


def _reference_paths_payload(cfg: Dict, note: Optional[str] = None) -> Dict:
    """One consistent answer for every reference-location read and change: the
    effective paths, per-location rows (which list each came from, what it
    provides, whether it can be opened), and the deduped reference list, so the
    location rows and the reference dropdowns can never disagree about what a
    change did.

    Add always works (the site list when this account can write it, else the
    personal list), so `writable` is always true; `add_to` and `site` say where
    an Add goes and why. `notes` carries lists that could not be read, which
    are reported here and never fail the request. `note` reports the change
    just made, e.g. that it went to the personal list."""
    s = reference_survey(cfg)
    site = s["site"]
    return {
        "paths": [e["path"] for e in s["entries"]],
        "locations": s["locations"],
        "references": s["references"],
        "writable": True,
        "add_to": "site" if site["writable"] else REF_PERSONAL,
        "site": site,
        "personal_file": str(CONFIG_PATH),
        # Where the locations come from, shown always in the pane's "Stored
        # in" block: the site list's path and state, this user's config.json
        # and its key, and vSNP's own list until the site list is seeded.
        "stored_in": reference_lists_stored_in(cfg, site, str(CONFIG_PATH)),
        "notes": s["notes"],
        # What an admin runs when the site list's permissions are not right
        # (refs.site_list_fix): the problem, the commands with this site's
        # paths filled in, and how to re-check. None when they are right.
        "site_fix": s["site_fix"],
        # Set once this backend moved this account's home-folder entries from
        # the site list to its personal list (refs.move_own_home_entries).
        "moved_note": s["moved_note"],
        "note": note,
    }


def _site_list_change_error(cfg: Dict, what: str, exc: OSError) -> HTTPException:
    """A change to the site list that failed with something other than a plain
    refusal (those fall back to the personal list, or are SiteListRefused)."""
    status = site_list_status(cfg)
    if isinstance(exc, SiteListRefused):
        return HTTPException(status_code=403, detail=f"Could not {what}. {exc.reason}")
    refused = isinstance(exc, PermissionError) or exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS}
    return HTTPException(
        status_code=403 if refused else 500,
        detail=(f"Could not {what}. Account {status['account']} could not save the site "
                f"list {status['file']} (OS error: {os_error_text(exc)})"),
    )


@app.get("/api/references/paths")
def ref_paths():
    return _reference_paths_payload(load_config())


@app.post("/api/references/paths")
def ref_path_add(payload: RefPathRequest):
    p = Path(payload.path).expanduser().resolve()
    if not _is_dir_quiet(p):
        raise HTTPException(status_code=400, detail=f"Directory not found: {p}")
    cfg = load_config()
    try:
        result = add_reference_location(cfg, str(p), save_config)
    except OSError as exc:
        raise _site_list_change_error(cfg, f"add {p} to the reference locations", exc) from exc
    return _reference_paths_payload(load_config(), result["note"])


@app.delete("/api/references/paths")
def ref_path_remove(payload: RefPathRequest):
    cfg = load_config()
    try:
        result = remove_reference_location(cfg, payload.path, save_config)
    except OSError as exc:
        raise _site_list_change_error(
            cfg, f"remove {payload.path} from the reference locations", exc) from exc
    return _reference_paths_payload(load_config(), result["note"])


def _is_dir_quiet(p: Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


_REF_DISPLAY_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# A reference type / NCBI accession as it may appear on a generated command line.
# Same charset as the display-name rule above, which was already applied to
# display_name while the sibling values went unchecked. Real values are things
# like "Mycobacterium_AF2122", "NC_045512_wuhan-hu-1", "para-CP033688",
# "NC_000962.3" — all covered.
_REF_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _require_ref_token(value: str, field: str) -> str:
    """Reject a reference/accession that could not be a real one.

    These values reach generated shell scripts. Rather than rely only on
    quoting at each of the several interpolation sites, the value is refused at
    the door if it is not shaped like a reference name — a whitelist, so a
    future call site that forgets to quote cannot be exploited either. A
    well-formed but unknown reference passes here; Step 1 and Step 2 then
    refuse it when no reference location has a folder of that name
    (_vsnp3_reference_arg), saying where to add one.
    """
    v = (value or "").strip()
    if not v:
        return v
    if len(v) > 128 or not _REF_TOKEN_RE.match(v):
        raise HTTPException(
            status_code=400,
            detail=(f"Invalid {field}: {v!r}. A reference name or accession may "
                    "contain only letters, digits, dot, underscore and hyphen."),
        )
    return v


@app.post("/api/references/download")
def ref_download(payload: RefDownloadRequest):
    cfg = load_config()
    vsnp3_path = Path(cfg["vsnp3_path"])
    accession = payload.accession.strip()
    if not accession:
        raise HTTPException(status_code=400, detail="Accession is required")
    # The sibling display_name below was already allowlisted with the same rule;
    # accession was not, and it reaches a generated bash script (and the cd path,
    # since subdir_name defaults to it).
    accession = _require_ref_token(accession, "accession")
    output_dir = Path(payload.output_dir).expanduser().resolve()
    # A download into a folder that is not yet a reference location adds it:
    # to the site list when this account can write it, else to the personal
    # list (said in the response's `note`), so no account is refused here.
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise HTTPException(status_code=400, detail=f"Cannot create output directory: {e}")

    # Optional display name controls the subdir name (and therefore the entry
    # shown in the Reference dropdown). File stems inside still use the
    # accession — matches the lab's existing convention where dir name and
    # file prefixes can differ (e.g. mtbc0_v1.1/ dir contains H37_*.xlsx).
    display_name = (payload.display_name or "").strip()
    if display_name:
        if len(display_name) > 100:
            raise HTTPException(status_code=400, detail="Display name too long (max 100 chars)")
        if display_name.startswith("."):
            raise HTTPException(status_code=400, detail="Display name cannot start with '.'")
        if not _REF_DISPLAY_NAME_RE.match(display_name):
            raise HTTPException(
                status_code=400,
                detail="Display name may only contain letters, digits, underscore, hyphen, and period",
            )
        subdir_name = display_name
    else:
        subdir_name = accession
    # A reference with this NAME anywhere in the registered locations is the
    # same selection to vsnp3 (`-t` resolves by name) — downloading another
    # copy would only create a shadowed duplicate.
    existing = next(
        (r for r in list_references(cfg) if r["name"] == subdir_name), None
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail=(
                f"A reference named '{subdir_name}' is already available "
                f"(from {existing['path']}). Use a different display name, or "
                f"remove the existing reference first."
            ),
        )
    acc_dir = output_dir / subdir_name
    if acc_dir.exists() and any(acc_dir.iterdir()):
        raise HTTPException(
            status_code=409,
            detail=f"Reference directory already exists and is non-empty: {acc_dir}",
        )
    acc_dir.mkdir(parents=True, exist_ok=True)
    # Copy template files from dependencies, renaming "template" to accession
    template_dir = vsnp3_path / "dependencies"
    for tpl in ["template_define_filter.xlsx", "template_remove_from_analysis.xlsx"]:
        src = template_dir / tpl
        dest_name = tpl.replace("template", accession)
        dest = acc_dir / dest_name
        if src.is_file() and not dest.exists():
            shutil.copy2(str(src), str(dest))
    # Build script: download fasta/gbk/gff
    lines = [
        "#!/bin/bash",
        "set -euo pipefail",
        f"cd {shlex.quote(str(acc_dir))}",
        f"vsnp3_download_fasta_gbk_gff_by_acc.py -a {shlex.quote(accession)} -fbg",
    ]
    script_content = "\n".join(lines) + "\n"
    script_path = acc_dir / "download_ref.sh"
    script_path.write_text(script_content, encoding="utf-8")
    script_path.chmod(0o755)
    # Add parent dir to the reference locations
    try:
        added = add_reference_location(cfg, str(output_dir), save_config)
    except OSError as exc:
        raise _site_list_change_error(
            cfg, f"add {output_dir} to the reference locations", exc) from exc
    job_id = job_manager.start_job(
        name="ref_download",
        command=wrap_cmd(cfg, f"bash {shlex.quote(str(script_path))}"),
        cwd=acc_dir,
        env=build_env(cfg)
    )
    return {"job_id": job_id, "accession": accession, "target_dir": str(acc_dir),
            "note": added["note"] if added["list"] == REF_PERSONAL else None}


@app.get("/api/references/{ref_name}/files")
def ref_files(ref_name: str):
    cfg = load_config()
    refs = list_references(cfg)
    ref = next((r for r in refs if r["name"] == ref_name), None)
    if not ref:
        raise HTTPException(status_code=404, detail=f"Reference not found: {ref_name}")
    ref_dir = Path(ref["path"])

    def _entry(f: Path, kind: str) -> Dict[str, Any]:
        """One listed file, plus enough to explain a file that will not open.

        `exists` follows symlinks, so a reference tree that links its
        spreadsheets to a master copy that is not mounted here lists a file
        that is there by name and absent by content. Saying so in the listing
        is the difference between "View does nothing" and "this link points
        somewhere this machine cannot see".
        """
        entry: Dict[str, Any] = {
            "name": f.name,
            "path": str(f),
            "exists": f.exists(),
            "type": kind,
        }
        if f.is_symlink():
            try:
                entry["symlink_to"] = os.readlink(f)
            except OSError:
                entry["symlink_to"] = "?"
        if entry["exists"]:
            entry["readable"] = os.access(f, os.R_OK)
        lock = _excel_lock_info(f)
        if lock:
            entry["excel_lock"] = lock
        return entry

    files = [_entry(f, "define_filter") for f in ref_dir.glob("*define_filter*")]
    files += [_entry(f, "remove_from_analysis") for f in ref_dir.glob("*remove_from_analysis*")]
    files += [_entry(f, "metadata") for f in ref_dir.glob("*meta*xlsx")
              if not f.name.startswith("~$")]
    return {
        "ref_name": ref_name,
        "ref_path": str(ref_dir),
        "ref_dir_writable": os.access(ref_dir, os.W_OK | os.X_OK),
        "files": files,
    }


# --- Find a sample in a reference's spreadsheets ---------------------------
#
# Asked for because the answer to "is this sample held back?" lived in files
# nobody could search: the define_filter, the remove_from_analysis list and the
# metadata are all spreadsheets, the editor could only download them, and the
# name you have is often not the name they use. A sample stored as
# `EPI-ISL-19152935` is written `GISAID-19152935_FAV-0863-5_Razorbill_2022_CAN-NL`
# wherever the metadata has been applied, so looking for one spelling finds
# nothing while the other sits in the file.
#
# So the search runs over BOTH spellings of whatever is typed, and says which
# one each hit matched.

# Cells scanned per workbook. A define_filter is a few hundred KB and tens of
# thousands of cells; this stops a mis-shaped workbook from being walked to its
# last cell on a request thread.
_REF_SEARCH_MAX_CELLS = 400_000
# (path, mtime_ns, size) -> [(sheet, coordinate, text)]. Searching is typed
# into a box one character at a time, so the same workbook is re-read on every
# keystroke without this.
_REF_SEARCH_CACHE: Dict[tuple, tuple] = {}
_REF_SEARCH_CACHE_MAX = 6


def _ref_sheet_cells(path: Path) -> tuple:
    """Every non-empty text cell of a workbook, as (cells, error).

    `error` is "" on success and a one-line reason otherwise. A workbook that
    could not be opened must not read as a workbook the name is not in: an
    empty result and a failed read look identical to whoever searched.
    """
    try:
        st = path.stat()
    except OSError as e:
        return [], f"cannot be read ({e.strerror or e})"
    key = (str(path), st.st_mtime_ns, st.st_size)
    hit = _REF_SEARCH_CACHE.get(key)
    if hit is not None:
        return hit
    import openpyxl
    cells: List[tuple] = []
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as e:
        logger.warning("reference search: cannot open %s: %s", path, e)
        out = ([], f"not readable as a spreadsheet ({type(e).__name__})")
        _REF_SEARCH_CACHE[key] = out
        return out
    try:
        seen = 0
        for ws in wb.worksheets:
            for row in ws.iter_rows():
                for cell in row:
                    seen += 1
                    if seen > _REF_SEARCH_MAX_CELLS:
                        raise StopIteration
                    v = cell.value
                    if v is None:
                        continue
                    text = str(v).strip()
                    if text:
                        cells.append((ws.title, cell.coordinate, text))
    except StopIteration:
        logger.warning("reference search: stopped at %d cells in %s",
                       _REF_SEARCH_MAX_CELLS, path)
    finally:
        wb.close()
    if len(_REF_SEARCH_CACHE) >= _REF_SEARCH_CACHE_MAX:
        _REF_SEARCH_CACHE.clear()
    out = (cells, "")
    _REF_SEARCH_CACHE[key] = out
    return out


@app.get("/api/references/{ref_name}/find-sample")
def ref_find_sample(ref_name: str, q: str = Query(..., min_length=1, max_length=200),
                    limit: int = Query(200, ge=1, le=2000)):
    """Where a sample name appears in this reference's spreadsheets.

    Searches the define_filter, the remove_from_analysis list and the metadata
    workbook for the name as typed AND for its other spelling, which the
    metadata supplies. Each hit says which file, which sheet, which cell, and
    which spelling found it — so "not held back" and "held back under a name
    you did not search for" stop looking the same.

    Substring matches are included and marked; an exact cell match is listed
    first, because that is what an entry in a sample list actually looks like.
    """
    ref_dir = Path(_ref_entry(ref_name)["path"])
    token = q.strip()
    if not token:
        raise HTTPException(status_code=400, detail="Nothing to search for")

    aliases = name_aliases.for_reference_dir(ref_dir)
    # What to look for: the name as typed, then whatever the metadata calls the
    # same sample. Labelled, so a hit can say how it was found.
    spellings: List[tuple] = [(token, "")]
    for other in aliases.counterparts(token):
        spellings.append((other, token))

    def _kind(name: str) -> str:
        low = name.lower()
        if "define_filter" in low:
            return "define_filter"
        if "remove_from_analysis" in low:
            return "remove_from_analysis"
        if "meta" in low:
            return "metadata"
        return "other"

    targets = [f for f in sorted(ref_dir.glob("*.xlsx"))
               if not f.name.startswith("~$") and _kind(f.name) != "other"]

    hits: List[Dict[str, Any]] = []
    searched: List[Dict[str, Any]] = []
    for f in targets:
        cells, why = _ref_sheet_cells(f)
        searched.append({"file": f.name, "type": _kind(f.name),
                         "cells": len(cells), "error": why})
        for sheet, coord, text in cells:
            low = text.lower()
            for spelling, via in spellings:
                sl = spelling.lower()
                if sl == low:
                    exact = True
                elif sl in low:
                    exact = False
                else:
                    continue
                hits.append({
                    "file": f.name,
                    "type": _kind(f.name),
                    "sheet": sheet,
                    "cell": coord,
                    "text": text,
                    "exact": exact,
                    # "" when the name as typed found it; otherwise the
                    # spelling the user gave, which the metadata translated.
                    "matched_spelling": spelling,
                    "via_metadata": bool(via),
                })
                break
    hits.sort(key=lambda h: (not h["exact"], h["via_metadata"], h["file"], h["cell"]))

    meta = name_aliases.metadata_file(ref_dir)
    return {
        "reference": ref_name,
        "query": token,
        "also_searched": [sp for sp, via in spellings if via],
        "metadata_file": meta.name if meta else "",
        "metadata_rows": len(aliases),
        "searched": searched,
        # Files the search could not actually look inside. "Not found" means
        # nothing until this is empty.
        "unsearchable": [x for x in searched if x["error"]],
        "truncated": len(hits) > limit,
        "hits": hits[:limit],
    }


def _ref_cell_text(v: Any) -> str:
    """A cell as the editors compare it: text, trimmed; blank for None."""
    return "" if v is None else str(v).strip()


def _read_metadata_rows(meta_path: Path) -> List[Dict[str, Any]]:
    """Columns A and B of the metadata sheet, with the Excel row of each.

    The row is what lets the browser edit or remove one entry: the editors find
    it there, check it still holds what the browser was shown, and only fall
    back to searching for it when the file moved under them. `more` says the
    row also holds something past column B (a lab's own notes), which a
    removal leaves where it is."""
    import openpyxl
    wb = openpyxl.load_workbook(meta_path, read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        out: List[Dict[str, Any]] = []
        for i, row in enumerate(ws.iter_rows(values_only=True), start=1):
            if not row:
                continue
            a = _ref_cell_text(row[0])
            if not a:
                continue
            b = _ref_cell_text(row[1]) if len(row) > 1 else ""
            more = any(_ref_cell_text(v) for v in row[2:])
            out.append({"row": i, "original": a, "display_name": b, "more": more})
        return out
    finally:
        wb.close()


def _metadata_path(ref_dir: Path) -> Optional[Path]:
    """The reference's metadata workbook: the one every reader here uses."""
    return name_aliases.metadata_file(ref_dir)


@app.get("/api/references/{ref_name}/metadata")
def ref_get_metadata(ref_name: str):
    cfg = load_config()
    refs = list_references(cfg)
    ref = next((r for r in refs if r["name"] == ref_name), None)
    if not ref:
        raise HTTPException(status_code=404, detail=f"Reference not found: {ref_name}")
    ref_dir = Path(ref["path"])
    meta_path = _metadata_path(ref_dir)
    if meta_path is None:
        return {"rows": [], "filename": None, "exists": False}
    try:
        rows = _read_metadata_rows(meta_path)
    except Exception as exc:  # noqa: BLE001 — say why instead of a bare 500
        raise HTTPException(status_code=500,
                            detail=f"{meta_path.name} could not be read: {exc}")
    return {"rows": rows, "filename": meta_path.name, "exists": True}


# Every mutator below saves through `guarded_save`: it reopens the workbook it
# just wrote and refuses to leave behind one with fewer sheets, rows or columns
# than the one it opened. These are SHARED files — a lab keeps its own notes in
# the columns past the ones vSNP3 reads — and an edit that rebuilt a metadata
# sheet from the two columns the GUI understands once erased every one of them.
# "The file did not shrink" is now checked on disk rather than assumed.
_XLSX_GUARDED_SAVE = r"""
def shape_of(wb):
    return (len(wb.sheetnames),
            max(ws.max_row for ws in wb.worksheets),
            max(ws.max_column for ws in wb.worksheets))

def guarded_save(wb, target, before, rows_too=True):
    import openpyxl, sys
    wb.save(target)
    chk = openpyxl.load_workbook(target)
    after = shape_of(chk)
    chk.close()
    shrank = after[0] < before[0] or after[2] < before[2]
    if rows_too and after[1] < before[1]:
        shrank = True
    if shrank:
        sys.stderr.write('ERR:shrank:{}:{}'.format(before, after))
        sys.exit(9)
"""


# openpyxl mutator for a reference's *_metadata.xlsx: column A is the stored
# name, column B the display name vSNP3 relabels to. Rows are edited IN PLACE
# and appended below the last occupied row — anything in column C onward, on
# any sheet, is untouched. Emits a JSON summary on stdout.
_METADATA_ADD_CODE = _XLSX_GUARDED_SAVE + r"""
import openpyxl, json, os, sys
target = sys.argv[1]
rows = json.load(open(sys.argv[2]))
if os.path.exists(target):
    wb = openpyxl.load_workbook(target)
    ws = wb.worksheets[0]
else:
    wb = openpyxl.Workbook()
    ws = wb.active
before = shape_of(wb)
at_row = {}
last = 0
for r in range(1, ws.max_row + 1):
    a = ws.cell(row=r, column=1).value
    if a is not None and str(a).strip():
        at_row.setdefault(str(a).strip(), r)
    for c in range(1, ws.max_column + 1):
        v = ws.cell(row=r, column=c).value
        if v is not None and str(v).strip():
            last = r        # a row is occupied by ANY cell, a note column included
            break
added, updated, unchanged = [], [], []
row = last
for item in rows:
    orig = str(item['original']).strip()
    disp = str(item['display_name']).strip()
    r = at_row.get(orig)
    if r:
        if str(ws.cell(row=r, column=2).value or '').strip() == disp:
            unchanged.append(orig)
        else:
            ws.cell(row=r, column=2, value=disp)
            updated.append(orig)
    else:
        row += 1
        ws.cell(row=row, column=1, value=orig)
        ws.cell(row=row, column=2, value=disp)
        at_row[orig] = row
        added.append(orig)
guarded_save(wb, target, before)
print(json.dumps({'added': added, 'updated': updated,
                  'unchanged': unchanged, 'rows_total': len(at_row)}))
"""


class MetadataAddRequest(BaseModel):
    rows: List[Dict[str, str]]
    rationale: str = ""
    # Set by the browser after the "open in Excel" warning was shown and
    # accepted. Never defaulted on: the warning must be seen once.
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/metadata/add-rows")
def ref_add_metadata_rows(ref_name: str, payload: MetadataAddRequest):
    cfg = load_config()
    refs = list_references(cfg)
    ref = next((r for r in refs if r["name"] == ref_name), None)
    if not ref:
        raise HTTPException(status_code=404, detail=f"Reference not found: {ref_name}")
    ref_dir = Path(ref["path"])
    if not payload.rows:
        raise HTTPException(status_code=400, detail="No rows provided")
    for row in payload.rows:
        if not str(row.get("original", "")).strip():
            raise HTTPException(status_code=400, detail="Each row requires a non-empty 'original' field")
        if not str(row.get("display_name", "")).strip():
            raise HTTPException(status_code=400, detail="Each row requires a non-empty 'display_name' field")

    meta_path = _metadata_path(ref_dir) or ref_dir / f"{ref_name}_metadata.xlsx"

    # This used to read columns A and B and write the workbook back out of
    # them, which is not an edit but a replacement: a reference whose metadata
    # carried a lab's own note columns came back two columns wide, and the
    # notes were gone with no archived copy to recover them from. Mutate the
    # sheet in place instead, and archive + audit it like every other edit to
    # a shared reference file.
    master = _edit_target_or_403(ref_dir, meta_path)
    excel_lock = _warn_if_open_in_excel(meta_path, payload.ignore_lock)
    _refuse_if_fragile(meta_path)
    old_sha, archived = _backup_ref_file(ref_dir, meta_path, _archive_dir_for(ref_dir, master))
    wanted = [{"original": str(r["original"]).strip(),
               "display_name": str(r["display_name"]).strip()} for r in payload.rows]
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, dir=str(ref_dir)) as tf:
        json.dump(wanted, tf)
        tmp_json = tf.name
    try:
        result = subprocess.run(
            conda_python_cmd(cfg, _METADATA_ADD_CODE, [str(meta_path), tmp_json]),
            text=True, capture_output=True
        )
    finally:
        Path(tmp_json).unlink(missing_ok=True)

    if result.returncode != 0:
        err = (result.stderr or "").strip()
        if archived and err.startswith("ERR:shrank"):
            # The written file lost something. Put the original back rather
            # than leaving the user to find it in .history/.
            shutil.copy2(archived, meta_path)
            raise HTTPException(
                status_code=500,
                detail=("Refused the edit: writing it would have shrunk "
                        f"{meta_path.name}. The file is unchanged."),
            )
        raise HTTPException(status_code=500, detail=f"Failed to write metadata: {err}")
    try:
        summary = json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        summary = {}

    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": "metadata_add_rows",
        "reference": ref_name,
        "filename": meta_path.name,
        "user": _current_os_user(),
        "rationale": (payload.rationale or "").strip(),
        "added": summary.get("added", []),
        "updated": summary.get("updated", []),
        "old_sha256": old_sha,
        "new_sha256": _sha256_of_path(meta_path),
        "archived_old": archived,
        "target": str(meta_path),
        **_shared_master_fields(ref_dir, master),
        # The workbook looked open in Excel and the warning was overridden.
        # If the row later turns out not to be in the file, this is why.
        **({"edited_over_excel_lock": excel_lock} if excel_lock else {}),
    }
    audit_path = _t39_audit_append(record, _archive_dir_for(ref_dir, master))
    return {
        "filename": meta_path.name,
        "rows_total": summary.get("rows_total", 0),
        "added": len(summary.get("added", [])),
        "updated": len(summary.get("updated", [])),
        "unchanged": len(summary.get("unchanged", [])),
        "archived_old": archived,
        "audit_log": audit_path,
        **_shared_master_fields(ref_dir, master),
    }


# Excel writes a "~$<name>" owner file beside a workbook it has open, and the
# GUI has always skipped those so one is never mistaken for a real workbook.
# What it never did was READ one. An edit made while someone has the workbook
# open in Excel lands on the last SAVED copy; Excel neither notices nor
# re-reads, and the moment that person saves, their in-memory copy goes over
# the top and the GUI's row is gone. Nothing errors, and the audit log is left
# asserting a change the file no longer contains.
#
# This is a warning and not a refusal, because the signal is unreliable in the
# one direction that matters: Excel leaves the owner file behind on a crash or
# a dropped share, and those orphans last for years. On the Ames HPC the
# define_filter for Mycobacterium_AF2122 has carried one since December 2022,
# and a reference metadata workbook carried one dated eight months BEFORE its
# own last save. Refusing on presence would have made both permanently
# uneditable. So: say who, say when, say whether it looks stale, and let the
# person decide.
# Past this, an owner file is read as a leftover rather than a live session.
_EXCEL_LOCK_STALE_DAYS = 7


def _excel_lock_owner(lock: Path) -> str:
    """The user name Excel recorded in a "~$" owner file, or "".

    The name is stored as a length byte followed by UTF-16LE text. Anything
    unexpected falls back to the lock file's own owner, and then to "" —
    a warning that cannot name anybody is still worth showing.
    """
    try:
        data = lock.read_bytes()
        if data:
            n = data[0]
            name = data[2:2 + n * 2].decode("utf-16-le", errors="ignore").strip("\x00").strip()
            if name.isprintable() and name:
                return name
    except OSError:
        pass
    try:
        import pwd
        return pwd.getpwuid(lock.stat().st_uid).pw_name
    except Exception:  # noqa: BLE001
        return ""


def _excel_lock_info(target: Path) -> Optional[Dict[str, Any]]:
    """The Excel owner file beside `target`, described — or None."""
    lock = target.parent / f"~${target.name}"
    try:
        st = lock.stat()
    except OSError:
        return None
    when = _dt.fromtimestamp(st.st_mtime, _timezone.utc)
    age_days = max(0, int((time.time() - st.st_mtime) // 86400))
    # AGE is the only sound signal. "Older than the workbook's own last save"
    # looks like a stale lock and is not one: Excel stamps the owner file when
    # the workbook is OPENED and the workbook itself on every save, so a live
    # session that has saved once always has the older lock. Judging by that
    # would have called a real session a leftover. Seven days is well past any
    # plausible sitting-open session and well short of the orphans in the
    # field, which run to months and years.
    return {
        "lock_file": lock.name,
        "owner": _excel_lock_owner(lock),
        "modified": when.strftime("%Y-%m-%d %H:%M UTC"),
        "age_days": age_days,
        "looks_stale": age_days >= _EXCEL_LOCK_STALE_DAYS,
    }


def _warn_if_open_in_excel(target: Path, proceed: bool) -> Optional[Dict[str, Any]]:
    """409 once when a workbook looks open in Excel; proceed when told to.

    Returns the lock description so the caller can put it in the audit record:
    an edit made over a live Excel session may be about to be discarded, and
    the log should say the warning was shown and overridden.
    """
    info = _excel_lock_info(target)
    if info is None or proceed:
        return info
    who = f" by {info['owner']}" if info["owner"] else ""
    if info["looks_stale"]:
        reading = (f"That lock is {info['age_days']} days old and looks like a "
                   f"leftover — Excel abandons these on a crash or a dropped "
                   f"share — so it is probably safe.")
    else:
        reading = ("If somebody is really in that file, your change will be "
                   "discarded the moment they save, and nothing will say so. "
                   "Excel also leaves these behind when it crashes, so it may "
                   "be nobody at all.")
    raise HTTPException(
        status_code=409,
        detail=(f"{target.name} may be open in Excel{who}: {info['lock_file']} "
                f"was last touched {info['modified']}. {reading}"),
    )


# A curated reference tree keeps ONE spreadsheet and links it into every
# reference that uses it — on the USDA Ames HPC a single FileMakerTB_metadata.xlsx
# under vsnp_dependencies/ is the metadata for a dozen references. An edit made
# here has to reach THAT file and leave the link alone.
#
# Replacing the link with a private copy is not a smaller change, it is a
# different one, and it went wrong in two ways at once. The reference quietly
# stopped sharing: the curated master kept the old content and the other
# references never saw the edit. And because installing a file by RENAME puts a
# new inode at the path, the replacement arrived owned by whoever ran the GUI,
# mode 600, with the tree's ACL gone — a workbook the whole group could read
# became one only the uploader could. Both are avoided the same way: write
# through the existing file instead of over it.
def _link_master(target: Path) -> Optional[Path]:
    """The real file behind a reference entry, when that entry is a symlink."""
    try:
        if not target.is_symlink():
            return None
        return Path(os.path.realpath(target))
    except OSError:
        return None


def _can_write_file(p: Path) -> bool:
    """Whether this account can really write `p` — ACLs included.

    os.access() answers from the mode bits, and on the filesystems these trees
    live on an ACL is what actually grants or denies access. Ask the kernel the
    question that cannot be wrong: open it. "r+b" neither creates nor truncates.
    """
    try:
        with p.open("r+b"):
            return True
    except OSError:
        return False


def _edit_target_or_403(ref_dir: Path, target: Path) -> Optional[Path]:
    """Confirm we can edit `target` where it actually lives; return its master.

    None means an ordinary file in the reference directory. A Path means the
    entry is a link and that is the file the bytes must land in. Refusing here
    costs nothing; the same refusal after an upload, or half way through
    archiving, costs the file.
    """
    master = _link_master(target)
    if master is None:
        if not os.access(ref_dir, os.W_OK | os.X_OK):
            raise HTTPException(
                status_code=403,
                detail=f"This reference directory is not writable by the account "
                       f"running the GUI: {ref_dir}",
            )
        if target.exists() and not _can_write_file(target):
            raise HTTPException(
                status_code=403,
                detail=f"{target.name} is not writable by the account running the GUI.",
            )
        return None
    if not master.exists():
        raise HTTPException(
            status_code=404,
            detail=f"{target.name} is a link to {master}, which this machine cannot "
                   f"see — there is nothing to edit.",
        )
    if not _can_write_file(master):
        raise HTTPException(
            status_code=403,
            detail=f"{target.name} is a link to the shared master {master}, which "
                   f"the account running the GUI cannot write. Ask whoever curates "
                   f"that file for write access, or edit it there. The GUI will not "
                   f"replace the link with a private copy — that would un-share this "
                   f"reference silently.",
        )
    return master


def _references_sharing(master: Path, exclude_dir: Path) -> List[str]:
    """Other references whose entry links to the same master file.

    An edit through one of them changes the file all of them read, so the
    answer belongs in the audit record and on the screen.
    """
    names: List[str] = []
    try:
        refs = list_references(load_config())
    except Exception:  # noqa: BLE001 — a sharing list is never worth a 500
        return names
    for r in refs:
        d = Path(r["path"])
        try:
            if d.samefile(exclude_dir):
                continue
            entries = list(d.glob("*.xlsx"))
        except OSError:
            continue
        for f in entries:
            if f.is_symlink() and _link_master(f) == master:
                names.append(r["name"])
                break
    return sorted(names)


def _archive_dir_for(ref_dir: Path, master: Optional[Path]) -> Path:
    """Where the previous version goes.

    Beside the MASTER when the entry is a link: that is where the file lives,
    several references read it, and a history filed under whichever reference
    happened to be open would be invisible from the others. Falls back to the
    reference's own .history/ when the master's directory will not take one.
    """
    if master is not None:
        d = master.parent / ".history"
        try:
            d.mkdir(parents=True, exist_ok=True)
            return d
        except OSError:
            pass
    return ref_dir / ".history"


def _shared_master_fields(ref_dir: Path, master: Optional[Path]) -> Dict[str, Any]:
    """Audit and response fields naming the shared file an edit actually reached."""
    if master is None:
        return {}
    return {"master": str(master), "also_used_by": _references_sharing(master, ref_dir)}


# Parts of an .xlsx that openpyxl does not read, and therefore cannot write
# back: a load/save round trip drops them without a word. Every editor below
# edits through openpyxl, so a workbook carrying one is refused rather than
# quietly flattened. Replace still works on such a file — it swaps the bytes
# whole — and so does editing it in Excel. None of the 41 reference workbooks
# in the shipped set carry any of these, so this refuses nothing that works
# today; it closes the one way an in-place edit could still lose something.
_XLSX_FRAGILE_PARTS = (
    ("xl/charts/", "charts"),
    ("xl/drawings/", "drawings or images"),
    ("xl/pivotCache/", "pivot tables"),
    ("xl/pivotTables/", "pivot tables"),
    ("xl/vbaProject.bin", "macros"),
)


def _xlsx_round_trip_risk(target: Path) -> List[str]:
    """What editing `target` through openpyxl would silently delete."""
    if not target.exists():
        return []
    try:
        with zipfile.ZipFile(target) as z:
            names = z.namelist()
    except (OSError, zipfile.BadZipFile):
        return []
    found: List[str] = []
    for prefix, label in _XLSX_FRAGILE_PARTS:
        if label not in found and any(n.startswith(prefix) for n in names):
            found.append(label)
    return found


def _refuse_if_fragile(target: Path) -> None:
    """400 rather than edit a workbook openpyxl would strip something out of."""
    risk = _xlsx_round_trip_risk(target)
    if risk:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{target.name} contains {', '.join(risk)}, which this editor "
                "cannot preserve. Edit the file directly, or use Replace to "
                "upload an edited copy — both keep it intact."
            ),
        )


def _backup_ref_file(ref_dir: Path, target: Path,
                     history_dir: Optional[Path] = None) -> tuple[str, str]:
    """Copy an existing reference file aside under .history/ before mutating it.

    Returns (old_sha256, archived_path) — both empty strings if the target
    doesn't exist yet. Mirrors the archiving the Replace (upload-file) flow
    does, so add-group / add-sample edits are equally recoverable. `copy2`
    follows a symlink, so the archive holds the master's BYTES and not a
    pointer that would track the master's next edit. Pass `history_dir` to
    file it beside a shared master instead of under this one reference.
    """
    if not target.exists():
        return "", ""
    old_sha = _sha256_of_path(target)
    history_dir = history_dir or (ref_dir / ".history")
    history_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    archived = history_dir / f"{ts}_{old_sha[:8]}_{target.name}"
    shutil.copy2(target, archived)
    return old_sha, str(archived)


def _current_os_user() -> str:
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:
        return os.environ.get("USER", "")


def _ref_dir_or_404(ref_name: str) -> Path:
    cfg = load_config()
    ref = next((r for r in list_references(cfg) if r["name"] == ref_name), None)
    if not ref:
        raise HTTPException(status_code=404, detail=f"Reference not found: {ref_name}")
    return Path(ref["path"]).resolve()


class DefineFilterAddGroupRequest(BaseModel):
    group: str
    positions: List[str]
    rationale: str
    ignore_lock: bool = False


# openpyxl mutator for the defining-SNP filter: appends one column per
# position (header = chrom:pos, row 2 = group name), preserving the rest of
# the sheet's formatting. Detects the contig prefix from existing column
# headers so the user may type a bare position. Rejects malformed or
# duplicate positions. Emits a JSON summary on stdout, "ERR:<code>" on stderr.
_DEFINE_FILTER_ADD_CODE = _XLSX_GUARDED_SAVE + r"""
import openpyxl, json, sys, re
target = sys.argv[1]
payload = json.load(open(sys.argv[2]))
group = str(payload['group']).strip()
positions = payload['positions']
wb = openpyxl.load_workbook(target)
ws = wb.worksheets[0]
before = shape_of(wb)
chrom = None
for c in range(2, ws.max_column + 1):
    v = ws.cell(row=1, column=c).value
    if v is not None and ':' in str(v):
        chrom = str(v).split(':', 1)[0].lstrip('#').strip()
        break
existing = set()
for c in range(1, ws.max_column + 1):
    v = ws.cell(row=1, column=c).value
    if v is not None and str(v).strip():
        existing.add(str(v).strip().lstrip('#'))
norm = []
for p in positions:
    p = str(p).strip()
    if not p:
        continue
    if ':' not in p:
        if not chrom:
            sys.stderr.write('ERR:no_chrom'); sys.exit(2)
        p = '{}:{}'.format(chrom, p)
    if not re.fullmatch(r'\S+:\d+', p):
        sys.stderr.write('ERR:bad_position:' + p); sys.exit(3)
    if p in existing or p in norm:
        sys.stderr.write('ERR:dup_position:' + p); sys.exit(4)
    norm.append(p)
if not norm:
    sys.stderr.write('ERR:no_positions'); sys.exit(5)
col = ws.max_column
for p in norm:
    col += 1
    ws.cell(row=1, column=col, value=p)
    ws.cell(row=2, column=col, value=group)
guarded_save(wb, target, before)
print(json.dumps({'chrom': chrom, 'positions': norm, 'group': group}))
"""


@app.post("/api/references/{ref_name}/define-filter/add-group")
def ref_define_filter_add_group(ref_name: str, payload: DefineFilterAddGroupRequest):
    """Add a defining-SNP group to a reference's *_define_filter.xlsx.

    A group is one or more absolute positions (chrom:pos) that map to a
    single group name. Each position becomes its own column (header = the
    position, row 2 = the group name) — the format vSNP3 reads. This is a
    permanent edit to a shared reference file, so it follows the same
    backup + audit-log flow as the Replace action.
    """
    cfg = load_config()
    ref_dir = _ref_dir_or_404(ref_name)
    group = (payload.group or "").strip()
    if not group:
        raise HTTPException(status_code=400, detail="Group name is required")
    positions = [str(p).strip() for p in (payload.positions or []) if str(p).strip()]
    if not positions:
        raise HTTPException(status_code=400, detail="At least one position is required")
    if not (payload.rationale or "").strip():
        raise HTTPException(status_code=400, detail="A rationale is required")

    define_files = [
        f for f in ref_dir.glob("*define_filter*.xlsx") if not f.name.startswith("~$")
    ]
    if not define_files:
        raise HTTPException(
            status_code=404,
            detail="No define_filter file found for this reference. Create one from template first.",
        )
    target = define_files[0]

    master = _edit_target_or_403(ref_dir, target)
    excel_lock = _warn_if_open_in_excel(target, payload.ignore_lock)
    _refuse_if_fragile(target)
    old_sha, archived = _backup_ref_file(ref_dir, target, _archive_dir_for(ref_dir, master))
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, dir=str(ref_dir)) as tf:
        json.dump({"group": group, "positions": positions}, tf)
        tmp_json = tf.name
    try:
        result = subprocess.run(
            conda_python_cmd(cfg, _DEFINE_FILTER_ADD_CODE, [str(target), tmp_json]),
            text=True, capture_output=True,
        )
    finally:
        Path(tmp_json).unlink(missing_ok=True)

    if result.returncode != 0:
        err = (result.stderr or "").strip()
        if err.startswith("ERR:no_chrom"):
            detail = "Could not detect a contig prefix — enter positions as chrom:position (e.g. NC_000962:12345)."
        elif err.startswith("ERR:bad_position:"):
            detail = f"Invalid position '{err.split(':',2)[2]}' — use chrom:position with a numeric position."
        elif err.startswith("ERR:dup_position:"):
            detail = f"Position '{err.split(':',2)[2]}' is already in the define_filter file."
        elif err.startswith("ERR:no_positions"):
            detail = "No valid positions provided."
        else:
            detail = f"Failed to add group: {err}"
        raise HTTPException(status_code=400, detail=detail)
    try:
        summary = json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        summary = {"group": group, "positions": positions}

    new_sha = _sha256_of_path(target)
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": "define_filter_add_group",
        "reference": ref_name,
        "filename": target.name,
        "user": _current_os_user(),
        "rationale": payload.rationale.strip(),
        "group": group,
        "positions": summary.get("positions", positions),
        "old_sha256": old_sha,
        "new_sha256": new_sha,
        "archived_old": archived,
        "target": str(target),
        **_shared_master_fields(ref_dir, master),
        # The workbook looked open in Excel and the warning was overridden.
        # If the row later turns out not to be in the file, this is why.
        **({"edited_over_excel_lock": excel_lock} if excel_lock else {}),
    }
    audit_path = _t39_audit_append(record, _archive_dir_for(ref_dir, master))
    return {
        "ok": True,
        "filename": target.name,
        "group": group,
        "positions": summary.get("positions", positions),
        "added": len(summary.get("positions", positions)),
        "archived_old": archived,
        "audit_log": audit_path,
        **_shared_master_fields(ref_dir, master),
    }


# ---------------------------------------------------------------------------
# Per-group filter positions in the defining-SNP workbook.
#
# vsnp3 reads the workbook three ways (vsnp3_group_on_defining_snps.Group):
#   row 1, columns B..  the defining SNP of each group (abs_pos)
#   row 2               the group's name; column A's is the "All" table's name
#   rows 3..            positions to leave out — column A from EVERY table,
#                       a group's column from that group's table only.
# The filter list is looked up by group NAME through pandas' header=1 read,
# which renames a repeated name "name.1", so when one group spans several
# defining-SNP columns only the FIRST column's filter rows are ever applied.
# That first column is the one written here. Single positions match the
# table's abs_pos as exact text; "chrom:start-end" ranges are expanded, with
# commas allowed in the numbers (Group.list_expansion).
# ---------------------------------------------------------------------------

_DF_LAYOUT_MEMO: Dict[tuple, Dict[str, Any]] = {}
_DF_LAYOUT_LOCK = threading.Lock()


def _df_text(v: Any) -> str:
    return "" if v is None else str(v)


def _define_filter_layout(path: Path) -> Dict[str, Any]:
    """Columns of a defining-SNP workbook: names, defining SNPs and filter rows.

    Read-only and memoised on (size, mtime) — a 2,000-row, 239-column file
    reads in under 0.1 s, but the SNP-table page asks on every pick session.
    """
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    with _DF_LAYOUT_LOCK:
        hit = _DF_LAYOUT_MEMO.get(key)
    if hit is not None:
        return hit
    import openpyxl
    from openpyxl.utils import get_column_letter
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        rows = [tuple(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    finally:
        wb.close()
    ncols = max((len(r) for r in rows), default=0)

    def cell(r: int, c: int) -> Any:
        return rows[r][c] if r < len(rows) and c < len(rows[r]) else None

    columns: List[Dict[str, Any]] = []
    for c in range(ncols):
        filled = [(r + 1, t) for r in range(2, len(rows))
                  for t in [_df_text(cell(r, c)).strip()] if t]
        columns.append({
            "column": c + 1,
            "letter": get_column_letter(c + 1),
            "header": _df_text(cell(0, c)).strip(),
            "name": _df_text(cell(1, c)),
            "entries": [t for _r, t in filled],
            # The Excel row of each entry, in step with `entries`: what the
            # Reference Editor's edit and remove name, so they find that cell.
            "entry_rows": [r for r, _t in filled],
        })
    groups: List[Dict[str, Any]] = []
    by_name: Dict[str, Dict[str, Any]] = {}
    for col in columns[1:]:
        if not col["name"].strip():
            continue
        g = by_name.get(col["name"])
        if g is None:
            g = {"name": col["name"], "column": col["column"], "letter": col["letter"],
                 "entries": col["entries"], "entry_rows": col["entry_rows"],
                 "defining": [], "columns": 0}
            by_name[col["name"]] = g
            groups.append(g)
        g["columns"] += 1
        if col["header"]:
            g["defining"].append(col["header"].lstrip("#"))
    all_col = columns[0] if columns else None
    out = {
        "file": path.name,
        "all": ({"name": all_col["name"], "column": 1, "letter": "A",
                 "entries": all_col["entries"], "entry_rows": all_col["entry_rows"]}
                if all_col else None),
        "groups": groups,
        "header_chroms": sorted({
            h.lstrip("#").split(":", 1)[0]
            for col in columns[1:] for h in [col["header"]] if ":" in h
        }),
    }
    with _DF_LAYOUT_LOCK:
        if len(_DF_LAYOUT_MEMO) > 16:
            _DF_LAYOUT_MEMO.clear()
        _DF_LAYOUT_MEMO[key] = out
    return out


def _define_filter_column(layout: Dict[str, Any], group: str,
                          all_groups: bool) -> Optional[Dict[str, Any]]:
    """The column a filter for `group` lives in (column A for every group)."""
    if all_groups:
        return layout.get("all")
    for g in layout["groups"]:
        if g["name"] == group:
            return g
    stripped = group.strip()
    for g in layout["groups"]:
        if g["name"].strip() == stripped:
            return g
    return None


_DF_POS_RE = re.compile(r"(\d[\d,]*)(?:-(\d[\d,]*))?")


def _parse_filter_entry(text: str) -> Optional[Tuple[str, int, int]]:
    """chrom:pos or chrom:start-end as vsnp3 expands it, or None."""
    chrom, sep, rest = text.strip().rpartition(":")
    if not sep or not chrom:
        return None
    m = _DF_POS_RE.fullmatch(rest.strip())
    if not m:
        return None
    a = int(m.group(1).replace(",", ""))
    b = int(m.group(2).replace(",", "")) if m.group(2) else a
    return chrom, a, b


def _filter_covers(entries: List[str]):
    """A test for "this position is already filtered by these entries".

    A single position counts only as the exact text vsnp3 compares
    (`isin`); a range counts by numbers, because vsnp3 expands it."""
    exact = set()
    ranges: List[Tuple[str, int, int]] = []
    for e in entries:
        p = _parse_filter_entry(e)
        if p and "-" in e.rpartition(":")[2]:
            ranges.append(p)
        else:
            exact.add(e.strip())

    def covers(canon: str, parsed: Tuple[str, int, int]) -> bool:
        if canon in exact:
            return True
        chrom, a, b = parsed
        return any(rc == chrom and ra <= a and b <= rb for rc, ra, rb in ranges)
    return covers


def _plan_filter_positions(raw: List[str], layout: Dict[str, Any],
                           column: Dict[str, Any], all_groups: bool,
                           contigs: Optional[Tuple]) -> Tuple[List[str], List[Dict[str, str]]]:
    """Normalise typed/picked positions and split them into new and skipped.

    Raises 400 for anything vsnp3 could not use, so nothing is written for a
    batch with one bad entry in it. Positions are written the way the SNP
    tables spell them (chrom:pos, no commas, no leading zeros), because a
    single position is matched as text."""
    names = [n for n, _len in contigs] if contigs else []
    lengths = dict(contigs) if contigs else {}
    if len(names) == 1:
        default_chrom = names[0]
    elif not names and len(layout.get("header_chroms") or []) == 1:
        default_chrom = layout["header_chroms"][0]
    else:
        default_chrom = None

    covers_here = _filter_covers(column["entries"])
    covers_all = (_filter_covers(layout["all"]["entries"])
                  if not all_groups and layout.get("all") else None)
    all_name = (layout.get("all") or {}).get("name") or "the All column"

    to_add: List[str] = []
    skipped: List[Dict[str, str]] = []
    seen = set()
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        if ":" not in text:
            if not default_chrom:
                seqs = ", ".join(names) if names else "unknown"
                raise HTTPException(
                    status_code=400,
                    detail=(f"'{text}' has no sequence name, and this reference has "
                            f"{len(names) or 'an unknown number of'} sequences ({seqs}). "
                            "Write it as sequence:position. Nothing was added."))
            text = f"{default_chrom}:{text}"
        parsed = _parse_filter_entry(text)
        if not parsed:
            raise HTTPException(
                status_code=400,
                detail=(f"'{item}' is not a position. Use sequence:position or "
                        "sequence:start-end. Nothing was added."))
        chrom, a, b = parsed
        if a < 1 or b < a:
            raise HTTPException(
                status_code=400,
                detail=f"'{item}': a range must run from low to high, starting at 1. Nothing was added.")
        if names and chrom not in lengths:
            raise HTTPException(
                status_code=400,
                detail=(f"'{item}': {chrom} is not a sequence in this reference "
                        f"(it has {', '.join(names)}). Nothing was added."))
        if lengths and b > lengths[chrom]:
            raise HTTPException(
                status_code=400,
                detail=(f"'{item}' is past the end of {chrom} "
                        f"({lengths[chrom]:,} bases). Nothing was added."))
        canon = f"{chrom}:{a}" if a == b else f"{chrom}:{a}-{b}"
        if canon in seen:
            continue
        seen.add(canon)
        if covers_here(canon, (chrom, a, b)):
            skipped.append({"position": canon, "why": "already listed"})
        elif covers_all and covers_all(canon, (chrom, a, b)):
            skipped.append({"position": canon,
                            "why": f"already left out of every table by {all_name}"})
        else:
            to_add.append(canon)
    # A position inside a range given in the same batch adds nothing.
    batch_ranges = [e for e in to_add if "-" in e.rpartition(":")[2]]
    if batch_ranges:
        covers_batch = _filter_covers(batch_ranges)
        kept: List[str] = []
        for canon in to_add:
            parsed = _parse_filter_entry(canon)
            if canon not in batch_ranges and parsed and covers_batch(canon, parsed):
                skipped.append({"position": canon, "why": "inside a range in the same list"})
            else:
                kept.append(canon)
        to_add = kept
    if not to_add and not skipped:
        raise HTTPException(status_code=400, detail="No positions were given.")
    return to_add, skipped


# openpyxl mutator: appends positions below the last non-empty cell of ONE
# column. Gaps higher in the column are left alone (some files use them), and
# nothing else in the workbook is touched. Re-checks the column's name and its
# entries against the live file, so an edit that raced this one is never
# duplicated or written into a column that moved.
_DEFINE_FILTER_ADD_POSITIONS_CODE = _XLSX_GUARDED_SAVE + r"""
import openpyxl, json, sys
target = sys.argv[1]
payload = json.load(open(sys.argv[2]))
col = int(payload['column'])
wb = openpyxl.load_workbook(target)
ws = wb.worksheets[0]
before = shape_of(wb)
name = ws.cell(row=2, column=col).value
if ('' if name is None else str(name)) != payload['name']:
    sys.stderr.write('ERR:moved'); sys.exit(2)
last = 2
present = set()
for r in range(3, ws.max_row + 1):
    v = ws.cell(row=r, column=col).value
    if v is not None and str(v).strip():
        last = r
        present.add(str(v).strip())
added = []
row = last
for p in payload['positions']:
    if p in present:
        continue
    row += 1
    ws.cell(row=row, column=col, value=p)
    present.add(p)
    added.append(p)
if added:
    guarded_save(wb, target, before)
print(json.dumps({'added': added, 'first_row': last + 1, 'last_row': row}))
"""


def _define_filter_add_positions(ref_name: str, ref_dir: Path, group: str,
                                 all_groups: bool, positions: List[str],
                                 rationale: str, ignore_lock: bool,
                                 source: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Add filter positions under one group (or All) in the workbook vsnp3 reads.

    Shared by the Reference Editor and the SNP-table page. Same safety path as
    every other reference edit: refuse links we cannot write through, warn on
    an Excel lock, refuse a workbook openpyxl would flatten, archive the old
    bytes, guarded save, audit record."""
    cfg = load_config()
    if not (rationale or "").strip():
        raise HTTPException(status_code=400, detail="A rationale is required")
    target, why = sample_groups.define_filter_of(ref_dir)
    if target is None:
        raise HTTPException(status_code=404, detail=f"No filter file to edit: {why}.")
    layout = _define_filter_layout(target)
    column = _define_filter_column(layout, group or "", all_groups)
    if column is None:
        what = "All column" if all_groups else f"group named '{group}'"
        raise HTTPException(status_code=404, detail=f"{target.name} has no {what}.")
    to_add, skipped = _plan_filter_positions(
        positions, layout, column, all_groups, ref_contigs.reference_contigs(ref_dir))
    label = column["name"] or "All"
    base = {
        "ok": True, "filename": target.name, "group": label, "all_groups": all_groups,
        "column": column["letter"], "skipped": skipped,
    }
    if not to_add:
        return {**base, "added": [], "no_change": True}

    master = _edit_target_or_403(ref_dir, target)
    excel_lock = _warn_if_open_in_excel(target, ignore_lock)
    _refuse_if_fragile(target)
    old_sha, archived = _backup_ref_file(ref_dir, target, _archive_dir_for(ref_dir, master))
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False,
                                     dir=str(ref_dir)) as tf:
        json.dump({"column": column["column"], "name": column["name"],
                   "positions": to_add}, tf)
        tmp_json = tf.name
    try:
        result = subprocess.run(
            conda_python_cmd(cfg, _DEFINE_FILTER_ADD_POSITIONS_CODE, [str(target), tmp_json]),
            text=True, capture_output=True,
        )
    finally:
        Path(tmp_json).unlink(missing_ok=True)
    if result.returncode != 0:
        err = (result.stderr or "").strip()
        if err.startswith("ERR:moved"):
            detail = (f"{target.name} changed while this was being saved — column "
                      f"{column['letter']} is no longer '{label}'. Nothing was added; "
                      "reload and try again.")
        elif err.startswith("ERR:shrank"):
            detail = f"Refused: saving would have lost part of {target.name}. Nothing was changed."
        else:
            detail = f"Failed to add positions: {err[-400:]}"
        raise HTTPException(status_code=400, detail=detail)
    summary = json.loads(result.stdout.strip() or "{}")
    added = summary.get("added") or []
    new_sha = _sha256_of_path(target)
    if not added:
        # Another edit got there first; the archive holds identical bytes.
        if archived and new_sha == old_sha:
            Path(archived).unlink(missing_ok=True)
        return {**base, "added": [], "no_change": True}
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": "define_filter_add_positions",
        "reference": ref_name,
        "filename": target.name,
        "user": _current_os_user(),
        "rationale": rationale.strip(),
        "group": label,
        "all_groups": all_groups,
        "column": column["letter"],
        "positions": added,
        "skipped": skipped,
        "old_sha256": old_sha,
        "new_sha256": new_sha,
        "archived_old": archived,
        "target": str(target),
        **({"source": source} if source else {}),
        **_shared_master_fields(ref_dir, master),
        **({"edited_over_excel_lock": excel_lock} if excel_lock else {}),
    }
    audit_path = _t39_audit_append(record, _archive_dir_for(ref_dir, master))
    return {
        **base,
        "added": added,
        "rows": [summary.get("first_row"), summary.get("last_row")],
        "archived_old": archived,
        "audit_log": audit_path,
        **_shared_master_fields(ref_dir, master),
    }


@app.get("/api/references/{ref_name}/define-filter/groups")
def ref_define_filter_groups(ref_name: str):
    """The groups in the filter file vsnp3 reads, with how many positions each
    already leaves out — what the Reference Editor's group picker lists."""
    ref_dir = _ref_dir_or_404(ref_name)
    target, why = sample_groups.define_filter_of(ref_dir)
    if target is None:
        return {"available": False, "reason": why, "file": "", "all": None, "groups": []}
    try:
        layout = _define_filter_layout(target)
    except Exception as exc:  # noqa: BLE001 — say why instead of a bare 500
        return {"available": False, "reason": f"{target.name} could not be read: {exc}",
                "file": target.name, "all": None, "groups": []}
    contigs = ref_contigs.reference_contigs(ref_dir)
    all_col = layout.get("all")
    return {
        "available": True, "reason": "", "file": layout["file"],
        "all": ({"name": all_col["name"], "count": len(all_col["entries"])}
                if all_col else None),
        "groups": [{"name": g["name"], "count": len(g["entries"]), "column": g["letter"]}
                   for g in layout["groups"]],
        "sequences": [n for n, _len in contigs] if contigs else [],
    }


class DefineFilterAddPositionsRequest(BaseModel):
    group: str = ""
    all_groups: bool = False
    positions: List[str]
    rationale: str
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/define-filter/add-positions")
def ref_define_filter_add_positions(ref_name: str, payload: DefineFilterAddPositionsRequest):
    """Leave positions out of one group's SNP table (or, with all_groups, out
    of every table) by listing them under that group in the filter file."""
    return _define_filter_add_positions(
        ref_name, _ref_dir_or_404(ref_name), payload.group, payload.all_groups,
        payload.positions, payload.rationale, payload.ignore_lock)


def _remove_list_summary(ref_dir: Path) -> Dict[str, Any]:
    """The remove_from_analysis file's name and entries, for the table page."""
    try:
        info = _remove_list_entries(ref_dir)
    except Exception:  # noqa: BLE001 — the page can still filter positions
        return {"remove_file": "", "removed": []}
    return {"remove_file": info.get("file", ""),
            "removed": [e["name"] for e in info.get("entries", [])]}


def _snp_table_filter_target(project: str, path: str) -> Dict[str, Any]:
    """Which reference, filter file and group a Step 2 SNP table belongs to.

    A group's tables sit in step2/<run>/<group>/ (or the legacy
    step2/runs/<run>/<group>/), and vsnp3 names that folder after the group —
    the All table's folder after column A's name. The reference is the
    project's own: that is what the next Step 2 run, where the edit takes
    effect, will read."""
    cfg = load_config()
    try:
        project_dir = _project_dir_for(cfg, project)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    table = Path(path).resolve()
    step2 = (project_dir / "step2").resolve()
    try:
        rel = table.relative_to(step2)
    except ValueError:
        return {"available": False, "reason": "This table is not part of a Step 2 run."}
    parts = rel.parts
    if parts and parts[0] == "runs":
        parts = parts[1:]
    if (len(parts) != 3 or not _STEP2_COMPARISON_RE.match(parts[0])
            or table.suffix.lower() not in (".xlsx", ".xlsm")):
        return {"available": False,
                "reason": "Only a group's SNP table (step2/<run>/<group>/) can add to a group's filter."}
    group = parts[1]
    # The reference THIS run compared on, which is not always the project's
    # current one. In FMDV mode a project's samples sit on several lineage
    # references and the comparison reference is chosen per run, so after
    # comparing on SAT2-IX and then switching to O-ME-SA, opening the older
    # SAT2-IX table reached for O-ME-SA's spreadsheets. The position tools
    # usually failed loudly ("has no group named SAT2-IX-group", which reads
    # like the file had changed); "Filter samples" needs only the reference,
    # so it succeeded — and put the sample on the OTHER lineage's
    # remove_from_analysis list, where nothing the user was looking at would
    # ever show it (2026-12-23).
    # The run records what it used (run_metadata.json); the project's own
    # reference is the fallback for a run that has no record, which is every
    # command-line run and every run made before that file was written.
    run_dir = table.parent.parent
    ref_name = _step2_read_run_metadata(run_dir)["reference"] or _project_reference(project_dir)
    ref_dir = _reference_dir_named(cfg, ref_name)
    if not ref_name or ref_dir is None:
        return {"available": False, "group": group,
                "reason": ("The reference this comparison ran against could not be found"
                           + (f" ({ref_name})." if ref_name else "."))}
    # Known from here on, whatever the define_filter holds: "Filter samples"
    # needs only the reference and its remove list.
    base = {"group": group, "reference": ref_name, "ref_dir": ref_dir,
            "project_dir": project_dir, **_remove_list_summary(ref_dir)}
    target, why = sample_groups.define_filter_of(ref_dir)
    if target is None:
        return {**base, "available": False, "reason": f"No filter file to add to: {why}."}
    try:
        layout = _define_filter_layout(target)
    except Exception as exc:  # noqa: BLE001 — say why instead of a bare 500
        return {**base, "available": False, "file": target.name,
                "reason": f"{target.name} could not be read: {exc}"}
    all_col = layout.get("all")
    is_all = bool(all_col and all_col["name"] and all_col["name"] == group)
    column = all_col if is_all else _define_filter_column(layout, group, False)
    if column is None:
        return {**base, "available": False, "file": target.name,
                "reason": (f"{target.name} has no group named '{group}' (vsnp3 names "
                           "the folder after the group, so the file may have changed "
                           "since this run).")}
    writable, why_not = True, ""
    try:
        _edit_target_or_403(ref_dir, target)
    except HTTPException as exc:
        writable, why_not = False, str(exc.detail)
    return {
        "available": True, "reason": "", "project_dir": project_dir,
        "ref_dir": ref_dir, "reference": ref_name, "file": target.name,
        "group": group, "is_all": is_all,
        "all_name": (all_col or {}).get("name") or "",
        "entries": column["entries"],
        "all_entries": [] if is_all else ((all_col or {}).get("entries") or []),
        # Positions that already define a group, so "Add defining SNP" can say so.
        "defining": _defining_positions(layout),
        # The reference's remove list, so "Filter samples" can mark who is on it.
        "remove_file": base["remove_file"], "removed": base["removed"],
        "writable": writable, "not_writable_reason": why_not,
    }


@app.get("/api/projects/{project}/snp-table-filter")
def snp_table_filter_context(project: str, path: str = Query(...)):
    """What the SNP-table page needs to offer "Filter positions": the group,
    the file, and the positions it already leaves out."""
    ctx = _snp_table_filter_target(project, path)
    return {k: v for k, v in ctx.items() if k not in ("project_dir", "ref_dir")}


@app.get("/api/projects/{project}/snp-table-filter/download")
def snp_table_filter_download(project: str, path: str = Query("")):
    """The define_filter workbook behind a SNP table's "Download define filter"
    link: the same file the Reference Editor's Define Filter Download gives,
    chosen by vsnp3's own rule (define_filter_of), so it is the one the next
    Step 2 run reads and the table's filter tools write.

    `path` is the table the link was clicked on, so the file follows the
    reference THAT comparison ran against — in FMDV mode the project's current
    comparison lineage is not always the one an older table was built on. No
    path (an older page) falls back to the project's own reference.

    The link opens a tab, so a refusal is a readable page, never bare JSON."""
    from app import xlsx_html
    cfg = load_config()
    try:
        project_dir = _project_dir_for(cfg, project)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    ref_dir, ref_name = None, ""
    if isinstance(path, str) and path:
        ctx = _snp_table_filter_target(project, path)
        ref_dir, ref_name = ctx.get("ref_dir"), ctx.get("reference") or ""
    if ref_dir is None:
        ref_dir, ref_name = _project_reference_dir(project_dir, cfg), _project_reference(project_dir)
    target, why = sample_groups.define_filter_of(ref_dir)
    if target is None:
        return HTMLResponse(status_code=404, content=xlsx_html.message_page(
            "No define filter to download",
            f"There is no define filter to download: {why}.",
            filename=ref_name or "",
            back_hint="Close this tab to return to the table. The Reference "
                      "Editor can create one from the template."))
    return _fresh_file_response(
        target,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=target.name,
    )


# ---------------------------------------------------------------------------
# The same two cleanup tools on a VP1 tree table.
#
# A VP1 tree run is not a vSNP3 run: it reads no define_filter and no
# remove_from_analysis, and its rows sit on several lineage references and on
# GenBank records, so there is no one reference whose spreadsheets could speak
# for it. Offering the Step 2 buttons there would be controls that change
# nothing. Instead the project keeps its own list (app/vp1_exclusions.py),
# which bin/fmdv_vp1_tree.py and bin/fmdv_vp1_tables.py read.
#
# The answers deliberately take the SHAPE the Step 2 tools answer with, so the
# table page drives both with one piece of code and only the wording differs.
# ---------------------------------------------------------------------------

def _vp1_table_filter_target(project: str, path: str) -> Dict[str, Any]:
    """What the VP1 table page needs: the project's list, and what is on it."""
    from app import vp1_sites
    cfg = load_config()
    try:
        project_dir = _project_dir_for(cfg, project)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    table = Path(path).resolve()
    try:
        table.relative_to((project_dir / "step2").resolve())
    except ValueError:
        return {"available": False, "kind": "vp1",
                "reason": "This table is not part of a Step 2 run."}
    if not vp1_sites.TABLE_RE.match(table.name):
        return {"available": False, "kind": "vp1",
                "reason": "Only a VP1 tree run's site table can be cleaned up this way."}
    taxa, sites = vp1_exclusions.summary(project_dir)
    anchor = vp1_sites.anchor_of(table.parent) or {}
    defined = vp1_groups.defining(project_dir)
    writable = os.access(project_dir, os.W_OK)
    return {
        "available": True, "kind": "vp1", "reason": "",
        "project_dir": project_dir,
        "file": vp1_exclusions.FILENAME,
        # The page's own vocabulary, filled in for the Step 2 shape.
        "group": "this project's VP1 analysis", "is_all": True, "all_name": "",
        "entries": sites, "all_entries": [], "defining": defined,
        "groups_file": vp1_groups.FILENAME,
        "reference": anchor.get("contig") or "",
        "remove_file": vp1_exclusions.FILENAME, "removed": taxa,
        "writable": writable,
        "not_writable_reason": "" if writable else
            f"This project folder cannot be written to: {project_dir}",
        "effect_positions": ("Left out of these tables the next time the VP1 tables are "
                             "rebuilt; the alignment and the tree keep the column, so the "
                             "tree beside this table does not move."),
        "effect_samples": ("Dropped from the alignment, the tree and these tables the next "
                           "time the VP1 tree is rebuilt."),
    }


@app.get("/api/projects/{project}/vp1-table-filter")
def vp1_table_filter_context(project: str, path: str = Query(...)):
    ctx = _vp1_table_filter_target(project, path)
    return {k: v for k, v in ctx.items() if k != "project_dir"}


class Vp1FilterAddRequest(BaseModel):
    path: str
    positions: List[str] = []
    rationale: str = ""
    all_groups: bool = False      # the page sends it; a VP1 list has no groups
    ignore_lock: bool = False


@app.post("/api/projects/{project}/vp1-table-filter/add")
def vp1_table_filter_add(project: str, payload: Vp1FilterAddRequest):
    """Leave picked site columns out of this project's VP1 tables."""
    ctx = _vp1_table_filter_target(project, payload.path)
    if not ctx.get("available"):
        raise HTTPException(status_code=400, detail=ctx.get("reason") or "Not available")
    if not ctx["writable"]:
        raise HTTPException(status_code=403, detail=ctx["not_writable_reason"])
    try:
        out = vp1_exclusions.add(ctx["project_dir"], "sites", payload.positions,
                                 payload.rationale, _current_os_user())
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # The Step 2 tools answer with a column and rows in the workbook they
    # wrote; a JSON list has neither, and the page prints only what it is given.
    return {**out, "skipped": [{"position": p, "why": "already left out"} for p in out["skipped"]],
            "column": "", "rows": None}


class Vp1FilterRemoveTaxaRequest(BaseModel):
    path: str
    samples: List[str] = []
    rationale: str = ""
    ignore_lock: bool = False


@app.post("/api/projects/{project}/vp1-table-filter/remove-samples")
def vp1_table_filter_remove_taxa(project: str, payload: Vp1FilterRemoveTaxaRequest):
    """Leave picked taxa out of this project's VP1 analysis."""
    ctx = _vp1_table_filter_target(project, payload.path)
    if not ctx.get("available"):
        raise HTTPException(status_code=400, detail=ctx.get("reason") or "Not available")
    if not ctx["writable"]:
        raise HTTPException(status_code=403, detail=ctx["not_writable_reason"])
    try:
        out = vp1_exclusions.add(ctx["project_dir"], "taxa", payload.samples,
                                 payload.rationale, _current_os_user())
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {**out, "translated": {}}


@app.get("/api/projects/{project}/vp1-table-filter/states")
def vp1_table_filter_states(project: str, path: str = Query(...), site: str = Query(...)):
    """What is called at one site of this table, and in how many rows.

    A defining SNP is a position AND the base there, so the page has to offer
    the bases that are actually there rather than let someone type one. They
    are read from the table the user is looking at, so what is offered is what
    is on screen."""
    import openpyxl
    ctx = _vp1_table_filter_target(project, path)
    if not ctx.get("available"):
        raise HTTPException(status_code=400, detail=ctx.get("reason") or "Not available")
    table = Path(path).resolve()
    want = (site or "").strip()
    try:
        wb = openpyxl.load_workbook(table, read_only=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"This table could not be read: {exc}")
    try:
        ws = wb.active
        col = None
        states: Dict[str, int] = {}
        samples: Dict[str, int] = {}
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0:
                for ci, v in enumerate(row):
                    if v is not None and str(v).strip() == want:
                        col = ci
                        break
                if col is None:
                    raise HTTPException(status_code=400,
                                        detail=f"{want} is not a column of this table.")
                continue
            if col >= len(row):
                continue
            v = row[col]
            s = str(v).strip().upper() if v is not None else ""
            if not s or s in ("-", "N", "X"):
                continue
            states[s] = states.get(s, 0) + 1
            if len(row) > 1 and str(row[1] or "").strip() == "sample":
                samples[s] = samples.get(s, 0) + 1
    finally:
        wb.close()
    return {"site": want,
            "states": [{"state": s, "rows": n, "samples": samples.get(s, 0)}
                       for s, n in sorted(states.items(), key=lambda kv: (-kv[1], kv[0]))]}


class Vp1GroupAddRequest(BaseModel):
    path: str
    position: str
    state: str
    group: str
    rationale: str = ""
    ignore_lock: bool = False


@app.post("/api/projects/{project}/vp1-table-filter/add-group")
def vp1_table_add_group(project: str, payload: Vp1GroupAddRequest):
    """Define a group on this project's VP1 analysis by one defining SNP.

    It writes a definition and nothing else: the next VP1 tables run adds that
    group's own tables beside the run's, and leaves the run's tables, the
    alignment and the tree exactly as they were."""
    ctx = _vp1_table_filter_target(project, payload.path)
    if not ctx.get("available"):
        raise HTTPException(status_code=400, detail=ctx.get("reason") or "Not available")
    if not ctx["writable"]:
        raise HTTPException(status_code=403, detail=ctx["not_writable_reason"])
    try:
        out = vp1_groups.add(ctx["project_dir"], payload.group, payload.position,
                             payload.state, payload.rationale, _current_os_user())
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # The Step 2 answer carries the workbook column it wrote; a JSON file has
    # none, and the page prints only what it is given.
    return {**out, "column": "", "copied": 0}


class Vp1FilterUndoRequest(BaseModel):
    path: str
    positions: List[str] = []
    taxa: List[str] = []
    groups: List[str] = []


@app.post("/api/projects/{project}/vp1-table-filter/undo")
def vp1_table_filter_undo(project: str, payload: Vp1FilterUndoRequest):
    """Take sites or taxa off the list again. A cleanup tool with no way back
    is a trap: a position removed in error would otherwise need the JSON file
    edited by hand."""
    ctx = _vp1_table_filter_target(project, payload.path)
    if not ctx.get("available"):
        raise HTTPException(status_code=400, detail=ctx.get("reason") or "Not available")
    if not ctx["writable"]:
        raise HTTPException(status_code=403, detail=ctx["not_writable_reason"])
    n = 0
    for key, values in (("sites", payload.positions), ("taxa", payload.taxa)):
        if values:
            n += vp1_exclusions.remove(ctx["project_dir"], key, values)["removed"]
    if payload.groups:
        n += vp1_groups.remove(ctx["project_dir"], payload.groups)["removed"]
    taxa, sites = vp1_exclusions.summary(ctx["project_dir"])
    return {"removed": n, "filename": vp1_exclusions.FILENAME, "sites": sites, "taxa": taxa,
            "defining": vp1_groups.defining(ctx["project_dir"])}


class SnpTableFilterAddRequest(BaseModel):
    path: str
    positions: List[str]
    all_groups: bool = False
    rationale: str
    ignore_lock: bool = False


@app.post("/api/projects/{project}/snp-table-filter/add")
def snp_table_filter_add(project: str, payload: SnpTableFilterAddRequest):
    """Add positions picked on a SNP table to that table's group filter (or to
    every group's). The group and reference come from where the table is, not
    from the request, so a page cannot write into some other group."""
    ctx = _snp_table_filter_target(project, payload.path)
    if not ctx.get("available"):
        raise HTTPException(status_code=400, detail=ctx.get("reason") or "Not available")
    all_groups = bool(payload.all_groups or ctx["is_all"])
    return _define_filter_add_positions(
        ctx["reference"], ctx["ref_dir"], ctx["group"], all_groups,
        payload.positions, payload.rationale, payload.ignore_lock,
        source={"project": project, "table": str(Path(payload.path).name)})


# ---------------------------------------------------------------------------
# A new defining-SNP group, picked on a SNP table.
#
# One new column at the end of the workbook: row 1 the defining position, row
# 2 the group's name, rows 3+ its filter positions. vsnp3 keeps groups by NAME
# (groupings_dict[group]), so a second column with an existing name silently
# replaces that group's samples; and pandas renames a repeated row-1 header
# "pos.1", which then matches nothing. Both are refused. Names are compared
# ignoring case too, because each group becomes a folder and two names that
# differ only in case are one folder on macOS.
# ---------------------------------------------------------------------------

_DF_GROUP_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def _defining_positions(layout: Dict[str, Any]) -> Dict[str, str]:
    """Every single position that is (part of) a group's defining SNP -> group.

    A row-1 header may hold "pos1, pos2" (all required) or "pos!" (must be
    absent); each position in it counts."""
    out: Dict[str, str] = {}
    for g in layout["groups"]:
        for header in g["defining"]:
            for part in header.split(","):
                p = part.strip().rstrip("!").strip()
                if p:
                    out.setdefault(p, g["name"])
    return out


# openpyxl mutator: one new column after the last used one. Re-checks the name
# and the position against the live file so a concurrent edit cannot make a
# duplicate.
_DEFINE_FILTER_NEW_GROUP_CODE = _XLSX_GUARDED_SAVE + r"""
import openpyxl, json, sys
from openpyxl.utils import get_column_letter
target = sys.argv[1]
payload = json.load(open(sys.argv[2]))
wb = openpyxl.load_workbook(target)
ws = wb.worksheets[0]
before = shape_of(wb)
name, pos = payload['group'], payload['position']
last = 0
for c in range(1, ws.max_column + 1):
    h = ws.cell(row=1, column=c).value
    n = ws.cell(row=2, column=c).value
    if n is not None and str(n).strip().lower() == name.lower():
        sys.stderr.write('ERR:dup_name:' + str(n)); sys.exit(2)
    if h is not None:
        parts = [p.strip().rstrip('!').strip() for p in str(h).lstrip('#').split(',')]
        if pos in parts:
            sys.stderr.write('ERR:dup_position:' + ('' if n is None else str(n))); sys.exit(3)
    if any(ws.cell(row=r, column=c).value not in (None, '') for r in (1, 2)):
        last = c
col = max(last, 1) + 1
# A column past the last group may still hold something below row 2 (a note, a
# stray cell): never write over it, take the first column that is empty.
while any(ws.cell(row=r, column=col).value not in (None, '') for r in range(1, ws.max_row + 1)):
    col += 1
ws.cell(row=1, column=col, value=pos)
ws.cell(row=2, column=col, value=name)
for i, f in enumerate(payload['filters']):
    ws.cell(row=3 + i, column=col, value=f)
guarded_save(wb, target, before, rows_too=True)
print(json.dumps({'column': get_column_letter(col), 'filters': len(payload['filters'])}))
"""


def _define_filter_new_group(ref_name: str, ref_dir: Path, group: str, position: str,
                             copy_from: Optional[str], rationale: str, ignore_lock: bool,
                             source: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Add a group defined by one position, optionally starting its filter list
    as a copy of another group's (what a subgroup's column usually holds)."""
    cfg = load_config()
    group = (group or "").strip()
    if not (rationale or "").strip():
        raise HTTPException(status_code=400, detail="A rationale is required")
    if not _DF_GROUP_NAME_RE.fullmatch(group):
        raise HTTPException(status_code=400, detail=(
            f"'{group}' cannot be a group name. Use letters, digits, '.', '_' and '-', "
            "starting with a letter or digit (it becomes the group's folder name)."))
    target, why = sample_groups.define_filter_of(ref_dir)
    if target is None:
        raise HTTPException(status_code=404, detail=f"No filter file to edit: {why}.")
    layout = _define_filter_layout(target)
    all_name = ((layout.get("all") or {}).get("name") or "").strip()
    taken = {g["name"].strip().lower(): g["name"] for g in layout["groups"]}
    if all_name:
        taken.setdefault(all_name.lower(), all_name)
    if group.lower() in taken:
        raise HTTPException(status_code=400, detail=(
            f"{target.name} already has a group named '{taken[group.lower()]}'. vsnp3 keeps "
            "one group per name, so a second one would silently replace it. Pick another name."))

    parsed = _parse_filter_entry(position or "")
    if not parsed or parsed[1] != parsed[2]:
        raise HTTPException(status_code=400, detail=(
            f"'{position}' is not a single position (sequence:position)."))
    chrom, pos_n, _ = parsed
    contigs = ref_contigs.reference_contigs(ref_dir)
    lengths = dict(contigs) if contigs else {}
    if lengths and chrom not in lengths:
        raise HTTPException(status_code=400, detail=(
            f"{chrom} is not a sequence in this reference (it has {', '.join(lengths)})."))
    if lengths and not (1 <= pos_n <= lengths[chrom]):
        raise HTTPException(status_code=400, detail=(
            f"{position} is past the end of {chrom} ({lengths[chrom]:,} bases)."))
    canon = f"{chrom}:{pos_n}"
    defining = _defining_positions(layout)
    if canon in defining:
        raise HTTPException(status_code=400, detail=(
            f"{canon} already defines '{defining[canon]}'. A position can define only one "
            "group: vsnp3 renames a repeated row-1 position and it then matches nothing."))

    filters: List[str] = []
    if copy_from:
        col = _define_filter_column(layout, copy_from, False)
        if col is None:
            raise HTTPException(status_code=404, detail=f"{target.name} has no group named '{copy_from}'.")
        filters = list(col["entries"])

    master = _edit_target_or_403(ref_dir, target)
    excel_lock = _warn_if_open_in_excel(target, ignore_lock)
    _refuse_if_fragile(target)
    old_sha, archived = _backup_ref_file(ref_dir, target, _archive_dir_for(ref_dir, master))
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False,
                                     dir=str(ref_dir)) as tf:
        json.dump({"group": group, "position": canon, "filters": filters}, tf)
        tmp_json = tf.name
    try:
        result = subprocess.run(
            conda_python_cmd(cfg, _DEFINE_FILTER_NEW_GROUP_CODE, [str(target), tmp_json]),
            text=True, capture_output=True,
        )
    finally:
        Path(tmp_json).unlink(missing_ok=True)
    if result.returncode != 0:
        if archived and _sha256_of_path(target) == old_sha:
            Path(archived).unlink(missing_ok=True)
        err = (result.stderr or "").strip()
        if err.startswith("ERR:dup_name:"):
            detail = (f"{target.name} already has a group named '{err.split(':', 2)[2]}' "
                      "(added since this page loaded). Nothing was added.")
        elif err.startswith("ERR:dup_position:"):
            detail = (f"{canon} already defines '{err.split(':', 2)[2]}' (added since this "
                      "page loaded). Nothing was added.")
        elif err.startswith("ERR:shrank"):
            detail = f"Refused: saving would have lost part of {target.name}. Nothing was changed."
        else:
            detail = f"Failed to add the group: {err[-400:]}"
        raise HTTPException(status_code=400, detail=detail)
    summary = json.loads(result.stdout.strip() or "{}")
    new_sha = _sha256_of_path(target)
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": "define_filter_add_group",
        "reference": ref_name,
        "filename": target.name,
        "user": _current_os_user(),
        "rationale": rationale.strip(),
        "group": group,
        "positions": [canon],
        "column": summary.get("column"),
        "filters_copied_from": copy_from or "",
        "filters": len(filters),
        "old_sha256": old_sha,
        "new_sha256": new_sha,
        "archived_old": archived,
        "target": str(target),
        **({"source": source} if source else {}),
        **_shared_master_fields(ref_dir, master),
        **({"edited_over_excel_lock": excel_lock} if excel_lock else {}),
    }
    audit_path = _t39_audit_append(record, _archive_dir_for(ref_dir, master))
    return {
        "ok": True, "filename": target.name, "group": group, "position": canon,
        "column": summary.get("column"), "filters": len(filters),
        "filters_copied_from": copy_from or "",
        "archived_old": archived, "audit_log": audit_path,
        **_shared_master_fields(ref_dir, master),
    }


class SnpTableNewGroupRequest(BaseModel):
    path: str
    position: str
    group: str
    copy_filters: bool = True
    rationale: str
    ignore_lock: bool = False


@app.post("/api/projects/{project}/snp-table-filter/add-group")
def snp_table_new_group(project: str, payload: SnpTableNewGroupRequest):
    """Add a defining-SNP group picked on a SNP table. Its filter list starts as
    a copy of the table's own group's (unless asked not to, and never from the
    All column, whose list already applies to every group)."""
    ctx = _snp_table_filter_target(project, payload.path)
    if not ctx.get("available"):
        raise HTTPException(status_code=400, detail=ctx.get("reason") or "Not available")
    copy_from = ctx["group"] if (payload.copy_filters and not ctx["is_all"]) else None
    return _define_filter_new_group(
        ctx["reference"], ctx["ref_dir"], payload.group, payload.position, copy_from,
        payload.rationale, payload.ignore_lock,
        source={"project": project, "table": str(Path(payload.path).name)})


class SnpTableRemoveSamplesRequest(BaseModel):
    path: str
    samples: List[str]
    rationale: str
    ignore_lock: bool = False


@app.post("/api/projects/{project}/snp-table-filter/remove-samples")
def snp_table_remove_samples(project: str, payload: SnpTableRemoveSamplesRequest):
    """Add samples picked on a SNP table to the reference's remove_from_analysis
    list. That list is the REFERENCE's: it drops them from every Step 2 run on
    this reference, in every project. A display name is written as the VCF file
    name vsnp3 matches (see _remove_list_add_samples)."""
    ctx = _snp_table_filter_target(project, payload.path)
    if not ctx.get("reference") or not ctx.get("ref_dir"):
        raise HTTPException(status_code=400, detail=ctx.get("reason") or "Not available")
    return _remove_list_add_samples(
        ctx["reference"], ctx["ref_dir"], payload.samples, payload.rationale,
        payload.ignore_lock,
        source={"project": project, "table": str(Path(payload.path).name)})


class RemoveSampleAddRequest(BaseModel):
    samples: List[str]
    rationale: str
    ignore_lock: bool = False


# openpyxl mutator for remove_from_analysis: appends sample names to the
# single (header-less) column A, skipping any already present. Emits a JSON
# summary {"added": [...], "skipped": [...]} on stdout.
_REMOVE_SAMPLE_ADD_CODE = _XLSX_GUARDED_SAVE + r"""
import openpyxl, json, sys
target = sys.argv[1]
payload = json.load(open(sys.argv[2]))
samples = payload['samples']
wb = openpyxl.load_workbook(target)
ws = wb.worksheets[0]
before = shape_of(wb)
existing = set()
last = 0
for r in range(1, ws.max_row + 1):
    v = ws.cell(row=r, column=1).value
    if v is not None and str(v).strip():
        existing.add(str(v).strip())
    # vsnp3 reads column 1, but a reviewer's notes may sit to the right of it
    # or below the last name. Append past the last row holding ANYTHING, so a
    # new name never lands on a row someone else has already written on.
    for c in range(1, ws.max_column + 1):
        cv = ws.cell(row=r, column=c).value
        if cv is not None and str(cv).strip():
            last = r
            break
added, skipped = [], []
row = last
for s in samples:
    s = str(s).strip()
    if not s:
        continue
    if s in existing:
        skipped.append(s)
        continue
    row += 1
    ws.cell(row=row, column=1, value=s)
    existing.add(s)
    added.append(s)
guarded_save(wb, target, before)
print(json.dumps({'added': added, 'skipped': skipped}))
"""


@app.post("/api/references/{ref_name}/remove-from-analysis/add-sample")
def ref_remove_add_sample(ref_name: str, payload: RemoveSampleAddRequest):
    """Add sample name(s) to a reference's *_remove_from_analysis.xlsx.

    vSNP3 reads column 1 (no header) as sample names to drop from analysis.
    Permanent edit to a shared reference file → backup + audit-log flow.
    """
    return _remove_list_add_samples(ref_name, _ref_dir_or_404(ref_name), payload.samples,
                                    payload.rationale, payload.ignore_lock)


def _remove_list_add_samples(ref_name: str, ref_dir: Path, samples_given: List[str],
                             rationale: str, ignore_lock: bool,
                             source: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Shared by the Reference Editor and the SNP-table page's "Filter samples"."""
    cfg = load_config()
    given = [str(s).strip() for s in (samples_given or []) if str(s).strip()]
    if not given:
        raise HTTPException(status_code=400, detail="At least one sample name is required")
    if not (rationale or "").strip():
        raise HTTPException(status_code=400, detail="A rationale is required")
    # vsnp3 applies this list to the VCF FILES, before any renaming: it looks
    # for <name>, <name>.vcf and <name>_zc.vcf in the working directory. A
    # metadata display name — the spelling every SNP table shows, and so the
    # one most likely to be pasted here — matches no file and removes nothing,
    # silently. Write the stored name instead, and say so.
    aliases = name_aliases.for_reference_dir(ref_dir)
    translated: Dict[str, str] = {}
    samples: List[str] = []
    for name in given:
        stored = aliases.original_of(name) if aliases else None
        if stored and stored != name_aliases.vsnp3_file_keys(name)[-1]:
            translated[name] = stored
            name = stored
        if name not in samples:
            samples.append(name)

    remove_files = [
        f for f in ref_dir.glob("*remove_from_analysis*.xlsx") if not f.name.startswith("~$")
    ]
    if not remove_files:
        raise HTTPException(
            status_code=404,
            detail="No remove_from_analysis file found for this reference. Create one from template first.",
        )
    target = remove_files[0]

    master = _edit_target_or_403(ref_dir, target)
    excel_lock = _warn_if_open_in_excel(target, ignore_lock)
    _refuse_if_fragile(target)
    old_sha, archived = _backup_ref_file(ref_dir, target, _archive_dir_for(ref_dir, master))
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, dir=str(ref_dir)) as tf:
        json.dump({"samples": samples}, tf)
        tmp_json = tf.name
    try:
        result = subprocess.run(
            conda_python_cmd(cfg, _REMOVE_SAMPLE_ADD_CODE, [str(target), tmp_json]),
            text=True, capture_output=True,
        )
    finally:
        Path(tmp_json).unlink(missing_ok=True)

    if result.returncode != 0:
        raise HTTPException(status_code=400, detail=f"Failed to add sample: {(result.stderr or '').strip()}")
    try:
        summary = json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        summary = {"added": samples, "skipped": []}

    new_sha = _sha256_of_path(target)
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": "remove_from_analysis_add_sample",
        "reference": ref_name,
        "filename": target.name,
        "user": _current_os_user(),
        "rationale": rationale.strip(),
        **({"source": source} if source else {}),
        "added": summary.get("added", samples),
        "skipped": summary.get("skipped", []),
        "translated": translated,
        "old_sha256": old_sha,
        "new_sha256": new_sha,
        "archived_old": archived,
        "target": str(target),
        **_shared_master_fields(ref_dir, master),
        # The workbook looked open in Excel and the warning was overridden.
        # If the row later turns out not to be in the file, this is why.
        **({"edited_over_excel_lock": excel_lock} if excel_lock else {}),
    }
    audit_path = _t39_audit_append(record, _archive_dir_for(ref_dir, master))
    return {
        "ok": True,
        "filename": target.name,
        "added": summary.get("added", samples),
        "skipped": summary.get("skipped", []),
        # {as given: as written} for every name that was a metadata display
        # name; empty when everything was already a file name.
        "translated": translated,
        "archived_old": archived,
        "audit_log": audit_path,
        **_shared_master_fields(ref_dir, master),
    }


def _remove_list_entries(ref_dir: Path) -> Dict[str, Any]:
    """Every entry of a reference's remove_from_analysis list, and whether vsnp3
    can act on it.

    An entry is effective when it names a VCF file stem. One that is instead
    the metadata's display name for a sample is `ineffective`: vsnp3 will find
    no such file and the sample stays in every run, while the GUI's build list
    would show it as blocked. Both the Step 2 pane and the Reference Editor
    read this so the two never disagree in silence.
    """
    files = [f for f in ref_dir.glob("*remove_from_analysis*.xlsx")
             if not f.name.startswith("~$")]
    if not files:
        return {"file": "", "entries": [], "ineffective": []}
    target = files[0]
    aliases = name_aliases.for_reference_dir(ref_dir)
    entries: List[Dict[str, Any]] = []
    ineffective: List[Dict[str, str]] = []
    for name, row in _read_remove_xlsx_rows(target):
        stored = aliases.original_of(name) if aliases else None
        as_stem = name_aliases.vsnp3_file_keys(name)[-1]
        bad = bool(stored) and stored != as_stem
        # What the SNP tables and trees call this sample: the metadata's
        # display name for the file name written here, when it has one.
        label = "" if bad else ((aliases.display_of(name) if aliases else None) or "")
        entries.append({"name": name, "row": row, "effective": not bad,
                        "stored": stored or "", "label": label if label != name else ""})
        if bad:
            ineffective.append({"name": name, "stored": stored})
    return {"file": target.name, "entries": entries, "ineffective": ineffective}


@app.get("/api/references/{ref_name}/remove-from-analysis/entries")
def ref_remove_entries(ref_name: str):
    """The remove list as written, with the entries vsnp3 cannot match."""
    return _remove_list_entries(_ref_dir_or_404(ref_name))


class RemoveNormalizeRequest(BaseModel):
    rationale: str
    ignore_lock: bool = False


_REMOVE_NORMALIZE_CODE = _XLSX_GUARDED_SAVE + r"""
import openpyxl, json, sys
target = sys.argv[1]
mapping = json.load(open(sys.argv[2]))
wb = openpyxl.load_workbook(target)
ws = wb.worksheets[0]
before = shape_of(wb)
changed = []
present = set()
for r in range(1, ws.max_row + 1):
    v = ws.cell(row=r, column=1).value
    if v is not None and str(v).strip():
        present.add(str(v).strip())
for r in range(1, ws.max_row + 1):
    cell = ws.cell(row=r, column=1)
    v = cell.value
    if v is None:
        continue
    name = str(v).strip()
    new = mapping.get(name)
    if new is None or new == name:
        continue
    if new in present:
        cell.value = None          # the file name is already listed, before or after
    else:
        cell.value = new
        present.add(new)
    changed.append([name, new])
# rows_too=False: clearing a duplicate that sat on the last row legitimately
# shortens the sheet. Columns and sheets must still all be there.
guarded_save(wb, target, before, rows_too=False)
print(json.dumps({'changed': changed}))
"""


@app.post("/api/references/{ref_name}/remove-from-analysis/normalize")
def ref_remove_normalize(ref_name: str, payload: RemoveNormalizeRequest):
    """Rewrite the remove list's metadata-name entries as the file names vsnp3
    matches. Archived and audited like every other edit to a reference file."""
    cfg = load_config()
    ref_dir = _ref_dir_or_404(ref_name)
    if not (payload.rationale or "").strip():
        raise HTTPException(status_code=400, detail="A rationale is required")
    state = _remove_list_entries(ref_dir)
    if not state["file"]:
        raise HTTPException(status_code=404, detail="No remove_from_analysis file found for this reference")
    if not state["ineffective"]:
        return {"ok": True, "filename": state["file"], "changed": []}
    target = ref_dir / state["file"]
    mapping = {e["name"]: e["stored"] for e in state["ineffective"]}
    master = _edit_target_or_403(ref_dir, target)
    excel_lock = _warn_if_open_in_excel(target, payload.ignore_lock)
    _refuse_if_fragile(target)
    old_sha, archived = _backup_ref_file(ref_dir, target, _archive_dir_for(ref_dir, master))
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, dir=str(ref_dir)) as tf:
        json.dump(mapping, tf)
        tmp_json = tf.name
    try:
        result = subprocess.run(
            conda_python_cmd(cfg, _REMOVE_NORMALIZE_CODE, [str(target), tmp_json]),
            text=True, capture_output=True,
        )
    finally:
        Path(tmp_json).unlink(missing_ok=True)
    if result.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Failed to rewrite: {(result.stderr or '').strip()}")
    try:
        summary = json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        summary = {"changed": [[k, v] for k, v in mapping.items()]}
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": "remove_from_analysis_normalize_names",
        "reference": ref_name,
        "filename": target.name,
        "user": _current_os_user(),
        "rationale": payload.rationale.strip(),
        "changed": summary.get("changed", []),
        "old_sha256": old_sha,
        "new_sha256": _sha256_of_path(target),
        "archived_old": archived,
        "target": str(target),
        **_shared_master_fields(ref_dir, master),
        # The workbook looked open in Excel and the warning was overridden.
        # If the row later turns out not to be in the file, this is why.
        **({"edited_over_excel_lock": excel_lock} if excel_lock else {}),
    }
    audit_path = _t39_audit_append(record, _archive_dir_for(ref_dir, master))
    return {"ok": True, "filename": target.name, "changed": summary.get("changed", []),
            "archived_old": archived, "audit_log": audit_path,
            **_shared_master_fields(ref_dir, master)}


# ---------------------------------------------------------------------------
# Editing and removing entries in the browser.
#
# The three dependency workbooks can be edited in Excel, as vsnp3 has always
# had them, or here. Here, an entry is named by the Excel row the browser was
# shown AND by what it held; the mutator checks the row still holds that, and
# only when the file moved under the browser does it look for the entry
# elsewhere (refusing if it finds none, or more than one). It writes only the
# cells it owns: columns A-B of the metadata, column A of the remove list, one
# column's filter rows of the defining-SNP workbook.
#
# Removing:
#   - a list row (metadata, remove list) is deleted, closing the gap, when it
#     holds nothing else. vsnp3 reads a blank remove-list row as the name
#     "nan" and counts a blank metadata row as ignored, so a gap is not free.
#     A row that also holds a lab's own notes keeps them: only the owned
#     cells are emptied. A sheet with merged cells, conditional formatting,
#     validation, tables, formulas, filters or defined names is never
#     row-deleted either, because openpyxl does not move those with the rows.
#   - a filter position closes up its own column only (Excel's "delete cells,
#     shift up"), so the column stays contiguous and nothing beside it moves.
#
# After saving, the mutator re-reads the workbook and compares every value on
# every sheet with what the edit should have produced. Any other difference
# and the edit is refused and the archived copy put back.
# ---------------------------------------------------------------------------

_REF_CELL_EDIT_CODE = _XLSX_GUARDED_SAVE + r"""
import openpyxl, json, sys
from openpyxl.utils import get_column_letter
target = sys.argv[1]
p = json.load(open(sys.argv[2]))
wb = openpyxl.load_workbook(target)
ws = wb.worksheets[0]
before = shape_of(wb)

def txt(v):
    return '' if v is None else str(v).strip()

def same(v, want):
    t = txt(v)
    if t == want:
        return True
    # pandas reads a whole number in a column with blanks as a float, so the
    # browser may have been shown "1234.0" for a cell holding 1234.
    return isinstance(v, (int, float)) and want.endswith('.0') and t == want[:-2]

def fail(code, what=''):
    sys.stderr.write('ERR:' + code + (':' + what if what else ''))
    sys.exit(2)

def grids(book):
    return [[list(r) for r in sh.iter_rows(values_only=True)] for sh in book.worksheets]

def norm(rows, width):
    out = [tuple((list(r) + [None] * width)[:width]) for r in rows]
    out = [tuple(None if v == '' else v for v in r) for r in out]
    while out and all(v is None for v in out[-1]):
        out.pop()
    return out

snap = grids(wb)
expected = [[list(r) for r in g] for g in snap]
V0 = snap[0]
nrows = len(V0)

def V(r, c):
    if r < 1 or r > nrows:
        return None
    row = V0[r - 1]
    return row[c - 1] if c - 1 < len(row) else None

def put(r, c, v):
    row = expected[0][r - 1]
    while len(row) < c:
        row.append(None)
    row[c - 1] = v

mode, op = p['mode'], p['op']
# 'column' is one group's list; 'columns' is the same removal across several
# groups' lists in one edit (one archive, one audit record, one check).
cols_p = p['cols'] if mode == 'columns' else ([p] if mode == 'column' else [])
width = max([before[2], max(p.get('owned') or [1]), int(p.get('column') or 1)]
            + [int(c['column']) for c in cols_p])
out = {'changed': [], 'deleted_rows': [], 'cleared_rows': [], 'columns': []}

if mode == 'rows':
    keys, owned = p['keys'], p['owned']

    def locate(t):
        want = [str(x).strip() for x in t['expect']]
        hit = lambda r: all(same(V(r, c), w) for c, w in zip(keys, want))
        hint = int(t.get('row') or 0)
        if hint and hit(hint):
            return hint
        found = [r for r in range(1, nrows + 1) if hit(r)]
        if len(found) != 1:
            fail('moved', want[0])
        return found[0]

    if op == 'set':
        r = locate(p['target'])
        new = {int(k): str(v).strip() for k, v in p['set'].items()}
        k0 = keys[0]
        if k0 in new:
            if not new[k0]:
                fail('blank')
            for rr in range(1, nrows + 1):
                if rr != r and same(V(rr, k0), new[k0]):
                    fail('dup', new[k0])
        for c, v in sorted(new.items()):
            if c not in owned:
                fail('not_owned', str(c))
            if txt(V(r, c)) != v:
                out['changed'].append([txt(V(r, c)), v])
                ws.cell(row=r, column=c).value = v
                put(r, c, v)
        out['row'] = r
    elif op == 'remove':
        rows = sorted({locate(t) for t in p['targets']}, reverse=True)
        # Older openpyxl (3.0) has no sheet-scoped names; both iterate.
        plain = not (ws.merged_cells.ranges or list(ws.conditional_formatting)
                     or ws.data_validations.dataValidation or ws.tables
                     or ws.auto_filter.ref or ws.print_area
                     or list(wb.defined_names) or list(getattr(ws, 'defined_names', None) or [])
                     or any(isinstance(v, str) and v.startswith('=')
                            for g in snap for row in g for v in row))
        for r in rows:
            rest = [V(r, c) for c in range(1, width + 1) if c not in owned]
            out['changed'].append([txt(V(r, c)) for c in owned])
            if plain and not any(txt(v) for v in rest):
                ws.delete_rows(r)
                del expected[0][r - 1]
                out['deleted_rows'].append(r)
            else:
                for c in owned:
                    if V(r, c) is not None:
                        ws.cell(row=r, column=c).value = None
                    put(r, c, None)
                out['cleared_rows'].append(r)
        out['changed'].reverse()        # top of the sheet first
        out['deleted_rows'].sort()
        out['cleared_rows'].sort()
    else:
        fail('bad_op', op)
elif mode in ('column', 'columns'):
    if mode == 'columns' and op != 'remove':
        fail('bad_op', op)
    for cp in cols_p:
        col = int(cp['column'])
        L = get_column_letter(col)
        if ('' if V(2, col) is None else str(V(2, col))) != cp['name']:
            fail('moved_col')
        last = 2
        for r in range(3, nrows + 1):
            if txt(V(r, col)):
                last = r

        def locate(t, col=col, last=last):
            want = str(t['expect']).strip()
            hint = int(t.get('row') or 0)
            if 3 <= hint <= last and same(V(hint, col), want):
                return hint
            found = [r for r in range(3, last + 1) if same(V(r, col), want)]
            if len(found) != 1:
                fail('moved', want)
            return found[0]

        if op == 'set':
            r = locate(cp['target'])
            v = str(cp['value']).strip()
            if not v:
                fail('blank')
            for rr in range(3, last + 1):
                if rr != r and same(V(rr, col), v):
                    fail('dup', v)
            if txt(V(r, col)) != v:
                out['changed'].append([txt(V(r, col)), v])
                ws.cell(row=r, column=col).value = v
                put(r, col, v)
            out['row'] = r
        elif op == 'remove':
            gone = sorted({locate(t) for t in cp['targets']}, reverse=True)
            took = []
            for r in gone:
                took.append(txt(V(r, col)))
                if r < last:
                    ws.move_range('{0}{1}:{0}{2}'.format(L, r + 1, last), rows=-1)
                else:
                    ws.cell(row=r, column=col).value = None
                last -= 1
            dropped = set(gone)
            keep = [V(r, col) for r in range(3, nrows + 1) if r not in dropped]
            keep += [None] * (nrows - 2 - len(keep))
            for i, v in enumerate(keep):
                put(3 + i, col, v)
            took.reverse()              # top of the column first
            out['changed'] += [[t, cp['name']] for t in took]
            out['deleted_rows'] = sorted(set(out['deleted_rows']) | set(gone))
            out['columns'].append({'column': L, 'name': cp['name'], 'removed': took,
                                   'deleted_rows': sorted(gone)})
        else:
            fail('bad_op', op)
else:
    fail('bad_mode', mode)

if out['changed']:
    guarded_save(wb, target, before, rows_too=(op != 'remove'))
    chk = openpyxl.load_workbook(target)
    got = grids(chk)
    chk.close()
    if len(got) != len(expected) or any(
            norm(a, width) != norm(b, width) for a, b in zip(got, expected)):
        sys.stderr.write('ERR:changed')
        sys.exit(9)
print(json.dumps(out))
"""


def _run_ref_cell_edit(ref_name: str, ref_dir: Path, target: Path, plan: Dict[str, Any],
                       action: str, rationale: str, ignore_lock: bool,
                       record_extra: Dict[str, Any]) -> Dict[str, Any]:
    """One browser edit of a reference workbook, on the path every other takes.

    Refuse a link we cannot write through, warn once on an Excel lock, refuse
    a workbook openpyxl would flatten, archive the old bytes, edit, check the
    result against the edit, audit. Returns the mutator's summary with the
    archive, audit log and shared-master fields."""
    cfg = load_config()
    master = _edit_target_or_403(ref_dir, target)
    excel_lock = _warn_if_open_in_excel(target, ignore_lock)
    _refuse_if_fragile(target)
    old_sha, archived = _backup_ref_file(ref_dir, target, _archive_dir_for(ref_dir, master))
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False,
                                     dir=str(ref_dir)) as tf:
        json.dump(plan, tf)
        tmp_json = tf.name
    try:
        result = subprocess.run(
            conda_python_cmd(cfg, _REF_CELL_EDIT_CODE, [str(target), tmp_json]),
            text=True, capture_output=True,
        )
    finally:
        Path(tmp_json).unlink(missing_ok=True)
    if result.returncode != 0:
        lines = (result.stderr or "").strip().splitlines()
        err = lines[-1] if lines else ""
        guard_tripped = err.startswith("ERR:shrank") or err.startswith("ERR:changed")
        if archived and guard_tripped:
            # The saved file is not what the edit should have made. Put the
            # original back rather than leave the person to find .history/.
            shutil.copy2(archived, target)
        elif archived and _sha256_of_path(target) == old_sha:
            Path(archived).unlink(missing_ok=True)
        what = err.split(":", 2)[2] if err.count(":") >= 2 else ""
        if err.startswith("ERR:moved_col"):
            detail = (f"{target.name} changed since this list was read: the column no "
                      "longer holds this group. Nothing was changed; the list has been read again.")
        elif err.startswith("ERR:moved"):
            detail = (f"{target.name} changed since this list was read: '{what}' is not "
                      "where it was, or is there more than once. Nothing was changed; "
                      "the list has been read again.")
        elif err.startswith("ERR:dup"):
            detail = f"'{what}' is already in {target.name}. Nothing was changed."
        elif err.startswith("ERR:blank"):
            detail = "An entry cannot be blank: use Remove to take it out. Nothing was changed."
        elif guard_tripped:
            detail = (f"Refused: the saved {target.name} differed from the edit outside the "
                      "cells it meant to change. The original was put back; nothing was changed.")
        else:
            detail = f"The edit failed: {(result.stderr or '').strip()[-400:]}"
        raise HTTPException(status_code=500 if guard_tripped else 400, detail=detail)
    try:
        summary = json.loads(result.stdout.strip() or "{}")
    except json.JSONDecodeError:
        summary = {}
    new_sha = _sha256_of_path(target)
    if not summary.get("changed"):
        if archived and new_sha == old_sha:
            Path(archived).unlink(missing_ok=True)
        return {**summary, "ok": True, "no_change": True, "filename": target.name}
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": action,
        "reference": ref_name,
        "filename": target.name,
        "user": _current_os_user(),
        "rationale": (rationale or "").strip(),
        **record_extra,
        "changed": summary.get("changed", []),
        "deleted_rows": summary.get("deleted_rows", []),
        "cleared_rows": summary.get("cleared_rows", []),
        "old_sha256": old_sha,
        "new_sha256": new_sha,
        "archived_old": archived,
        "target": str(target),
        **_shared_master_fields(ref_dir, master),
        **({"edited_over_excel_lock": excel_lock} if excel_lock else {}),
    }
    audit_path = _t39_audit_append(record, _archive_dir_for(ref_dir, master))
    return {
        **summary,
        "ok": True,
        "filename": target.name,
        "archived_old": archived,
        "audit_log": audit_path,
        **_shared_master_fields(ref_dir, master),
    }


def _require_rationale(rationale: str) -> str:
    text = (rationale or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="A rationale is required")
    return text


class MetadataEditRowRequest(BaseModel):
    row: int = 0
    original: str
    display_name: str = ""
    new_original: str
    new_display_name: str
    rationale: str = ""
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/metadata/edit-row")
def ref_metadata_edit_row(ref_name: str, payload: MetadataEditRowRequest):
    """Change one metadata row's stored name and/or display label, in place.

    Like Add, no rationale is asked: a label is not a filter. The edit is still
    archived and audited."""
    ref_dir = _ref_dir_or_404(ref_name)
    target = _metadata_path(ref_dir)
    if target is None:
        raise HTTPException(status_code=404, detail="This reference has no metadata file.")
    new_orig = (payload.new_original or "").strip()
    new_disp = (payload.new_display_name or "").strip()
    if not new_orig or not new_disp:
        raise HTTPException(status_code=400, detail=(
            "Both the original name and the display label are needed. To take a "
            "sample's label away, use Remove."))
    plan = {"mode": "rows", "op": "set", "keys": [1, 2], "owned": [1, 2],
            "target": {"row": payload.row,
                       "expect": [payload.original, payload.display_name]},
            "set": {"1": new_orig, "2": new_disp}}
    return _run_ref_cell_edit(
        ref_name, ref_dir, target, plan, "metadata_edit_row", payload.rationale,
        payload.ignore_lock,
        {"was": [payload.original.strip(), payload.display_name.strip()],
         "now": [new_orig, new_disp]})


class MetadataRemoveRowsRequest(BaseModel):
    rows: List[Dict[str, Any]]      # {row, original, display_name}
    rationale: str
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/metadata/remove-rows")
def ref_metadata_remove_rows(ref_name: str, payload: MetadataRemoveRowsRequest):
    """Take samples' labels out of the metadata. Each sample then goes by its
    VCF file name in trees and tables."""
    rationale = _require_rationale(payload.rationale)
    ref_dir = _ref_dir_or_404(ref_name)
    target = _metadata_path(ref_dir)
    if target is None:
        raise HTTPException(status_code=404, detail="This reference has no metadata file.")
    targets = [{"row": int(r.get("row") or 0),
                "expect": [str(r.get("original", "")), str(r.get("display_name", ""))]}
               for r in payload.rows if str(r.get("original", "")).strip()]
    if not targets:
        raise HTTPException(status_code=400, detail="No rows were given.")
    plan = {"mode": "rows", "op": "remove", "keys": [1, 2], "owned": [1, 2],
            "targets": targets}
    return _run_ref_cell_edit(
        ref_name, ref_dir, target, plan, "metadata_remove_rows", rationale,
        payload.ignore_lock, {})


def _remove_list_file(ref_dir: Path) -> Path:
    files = [f for f in ref_dir.glob("*remove_from_analysis*.xlsx")
             if not f.name.startswith("~$")]
    if not files:
        raise HTTPException(status_code=404, detail=(
            "No remove_from_analysis file found for this reference. Create one from template first."))
    return files[0]


class RemoveEntryEditRequest(BaseModel):
    row: int = 0
    name: str
    new_name: str
    rationale: str
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/remove-from-analysis/edit-entry")
def ref_remove_edit_entry(ref_name: str, payload: RemoveEntryEditRequest):
    """Rename one remove-list entry. A metadata display name is written as the
    VCF file name vsnp3 matches, as Add does."""
    rationale = _require_rationale(payload.rationale)
    ref_dir = _ref_dir_or_404(ref_name)
    target = _remove_list_file(ref_dir)
    given = (payload.new_name or "").strip()
    if not given:
        raise HTTPException(status_code=400, detail=(
            "An entry cannot be blank: use Remove to take it out. Nothing was changed."))
    aliases = name_aliases.for_reference_dir(ref_dir)
    written = given
    stored = aliases.original_of(given) if aliases else None
    if stored and stored != name_aliases.vsnp3_file_keys(given)[-1]:
        written = stored
    translated = {given: written} if written != given else {}
    plan = {"mode": "rows", "op": "set", "keys": [1], "owned": [1],
            "target": {"row": payload.row, "expect": [payload.name]},
            "set": {"1": written}}
    out = _run_ref_cell_edit(
        ref_name, ref_dir, target, plan, "remove_from_analysis_edit_entry", rationale,
        payload.ignore_lock,
        {"was": payload.name.strip(), "now": written,
         **({"translated": translated} if translated else {})})
    return {**out, "written": written, "translated": translated}


class RemoveEntriesRemoveRequest(BaseModel):
    entries: List[Dict[str, Any]]   # {row, name}
    rationale: str
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/remove-from-analysis/remove-entries")
def ref_remove_remove_entries(ref_name: str, payload: RemoveEntriesRemoveRequest):
    """Take entries off the remove list: those samples are analysed again from
    the next Step 2 run on this reference."""
    rationale = _require_rationale(payload.rationale)
    ref_dir = _ref_dir_or_404(ref_name)
    target = _remove_list_file(ref_dir)
    targets = [{"row": int(e.get("row") or 0), "expect": [str(e.get("name", ""))]}
               for e in payload.entries if str(e.get("name", "")).strip()]
    if not targets:
        raise HTTPException(status_code=400, detail="No entries were given.")
    plan = {"mode": "rows", "op": "remove", "keys": [1], "owned": [1], "targets": targets}
    return _run_ref_cell_edit(
        ref_name, ref_dir, target, plan, "remove_from_analysis_remove_entries", rationale,
        payload.ignore_lock, {})


def _define_filter_target_column(ref_dir: Path, group: str, all_groups: bool):
    """(file, layout, column) for one group's filter list, or an HTTP error."""
    target, why = sample_groups.define_filter_of(ref_dir)
    if target is None:
        raise HTTPException(status_code=404, detail=f"No filter file: {why}.")
    try:
        layout = _define_filter_layout(target)
    except Exception as exc:  # noqa: BLE001 — say why instead of a bare 500
        raise HTTPException(status_code=500, detail=f"{target.name} could not be read: {exc}")
    column = _define_filter_column(layout, group or "", all_groups)
    if column is None:
        what = "All column" if all_groups else f"group named '{group}'"
        raise HTTPException(status_code=404, detail=f"{target.name} has no {what}.")
    return target, layout, column


@app.get("/api/references/{ref_name}/define-filter/group-entries")
def ref_define_filter_group_entries(ref_name: str, group: str = "", all_groups: int = 0):
    """The positions one group's column leaves out (or column A's, for every
    group), each with its Excel row: what the Reference Editor lists to edit."""
    ref_dir = _ref_dir_or_404(ref_name)
    target, _layout, column = _define_filter_target_column(ref_dir, group, bool(all_groups))
    writable, why_not = True, ""
    try:
        _edit_target_or_403(ref_dir, target)
    except HTTPException as exc:
        writable, why_not = False, str(exc.detail)
    entries = []
    for row, text in zip(column.get("entry_rows") or [], column["entries"]):
        entries.append({"row": row, "text": text,
                        "range": "-" in text.rpartition(":")[2],
                        "valid": _parse_filter_entry(text) is not None})
    return {
        "file": target.name,
        "group": column["name"] or "All",
        "all_groups": bool(all_groups),
        "column": column["letter"],
        "columns": column.get("columns", 1),
        "defining": column.get("defining", []),
        "entries": entries,
        "writable": writable,
        "not_writable_reason": why_not,
    }


class DefineFilterEditPositionRequest(BaseModel):
    group: str = ""
    all_groups: bool = False
    row: int = 0
    old: str
    new: str
    rationale: str
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/define-filter/edit-position")
def ref_define_filter_edit_position(ref_name: str, payload: DefineFilterEditPositionRequest):
    """Change one filter entry in a group's column: a position, or a range.

    The new text is checked as Add checks it (a sequence of this reference,
    within its length, low to high) and written as the SNP tables spell it."""
    rationale = _require_rationale(payload.rationale)
    ref_dir = _ref_dir_or_404(ref_name)
    target, layout, column = _define_filter_target_column(
        ref_dir, payload.group, payload.all_groups)
    old = (payload.old or "").strip()
    # Judge the new text against the column as it would be without the old one,
    # so narrowing a range is not refused as "already listed".
    others = [e for e in column["entries"] if e != old]
    try:
        to_add, skipped = _plan_filter_positions(
            [payload.new], layout, {**column, "entries": others}, payload.all_groups,
            ref_contigs.reference_contigs(ref_dir))
    except HTTPException as exc:
        # Add's wording; this is a change, and nothing was changed.
        raise HTTPException(status_code=exc.status_code, detail=str(exc.detail).replace(
            "Nothing was added.", "Nothing was changed."))
    if not to_add:
        why = skipped[0]["why"] if skipped else "nothing to write"
        raise HTTPException(status_code=400, detail=(
            f"'{payload.new.strip()}' is not written: {why}. Nothing was changed; "
            "to drop the old entry, use Remove."))
    new = to_add[0]
    plan = {"mode": "column", "op": "set", "column": column["column"],
            "name": column["name"], "target": {"row": payload.row, "expect": old},
            "value": new}
    out = _run_ref_cell_edit(
        ref_name, ref_dir, target, plan, "define_filter_edit_position", rationale,
        payload.ignore_lock,
        {"group": column["name"] or "All", "all_groups": payload.all_groups,
         "column": column["letter"], "was": old, "now": new})
    return {**out, "group": column["name"] or "All", "column": column["letter"], "written": new}


class DefineFilterRemovePositionsRequest(BaseModel):
    group: str = ""
    all_groups: bool = False
    entries: List[Dict[str, Any]]   # {row, text}
    rationale: str
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/define-filter/remove-positions")
def ref_define_filter_remove_positions(ref_name: str, payload: DefineFilterRemovePositionsRequest):
    """Take filter entries out of a group's column, closing the column up.
    Those positions are in that group's SNP table again from the next Step 2."""
    rationale = _require_rationale(payload.rationale)
    ref_dir = _ref_dir_or_404(ref_name)
    target, _layout, column = _define_filter_target_column(
        ref_dir, payload.group, payload.all_groups)
    targets = [{"row": int(e.get("row") or 0), "expect": str(e.get("text", ""))}
               for e in payload.entries if str(e.get("text", "")).strip()]
    if not targets:
        raise HTTPException(status_code=400, detail="No positions were given.")
    plan = {"mode": "column", "op": "remove", "column": column["column"],
            "name": column["name"], "targets": targets}
    out = _run_ref_cell_edit(
        ref_name, ref_dir, target, plan, "define_filter_remove_positions", rationale,
        payload.ignore_lock,
        {"group": column["name"] or "All", "all_groups": payload.all_groups,
         "column": column["letter"]})
    return {**out, "group": column["name"] or "All", "column": column["letter"]}


def _canon_search_position(ref_dir: Path, layout: Dict[str, Any], text: str) -> Tuple[str, int]:
    """One typed position as the filter lists spell it: (chrom:pos, pos).

    Same reading as Add: a bare number takes the only sequence's name, and a
    position past the end of its sequence is refused rather than searched for."""
    text = (text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Type a position to look for.")
    contigs = ref_contigs.reference_contigs(ref_dir)
    names = [n for n, _len in contigs] if contigs else []
    lengths = dict(contigs) if contigs else {}
    if ":" not in text:
        if len(names) == 1:
            text = f"{names[0]}:{text}"
        elif not names and len(layout.get("header_chroms") or []) == 1:
            text = f"{layout['header_chroms'][0]}:{text}"
        else:
            seqs = ", ".join(names) if names else "unknown"
            raise HTTPException(status_code=400, detail=(
                f"'{text}' has no sequence name, and this reference has "
                f"{len(names) or 'an unknown number of'} sequences ({seqs}). "
                "Write it as sequence:position."))
    parsed = _parse_filter_entry(text)
    if not parsed:
        raise HTTPException(status_code=400, detail=(
            f"'{text}' is not a position. Look for one position, as sequence:position."))
    chrom, a, b = parsed
    if a != b:
        raise HTTPException(status_code=400, detail=(
            f"'{text}' is a range. Look for one position; the answer says which "
            "ranges cover it."))
    if names and chrom not in lengths:
        raise HTTPException(status_code=400, detail=(
            f"{chrom} is not a sequence in this reference (it has {', '.join(names)})."))
    if lengths and not (1 <= a <= lengths[chrom]):
        raise HTTPException(status_code=400, detail=(
            f"{chrom}:{a} is past the end of {chrom} ({lengths[chrom]:,} bases)."))
    return f"{chrom}:{a}", a


def _df_find_position(ref_dir: Path, position: str) -> Dict[str, Any]:
    """Which columns of the filter file leave this position out, and whether it
    defines a group — the whole-file answer the per-group list cannot give."""
    target, why = sample_groups.define_filter_of(ref_dir)
    if target is None:
        raise HTTPException(status_code=404, detail=f"No filter file: {why}.")
    try:
        layout = _define_filter_layout(target)
    except Exception as exc:  # noqa: BLE001 — say why instead of a bare 500
        raise HTTPException(status_code=500, detail=f"{target.name} could not be read: {exc}")
    canon, pos_n = _canon_search_position(ref_dir, layout, position)
    chrom = canon.rpartition(":")[0]

    def hits_in(col: Dict[str, Any], group: str, is_all: bool) -> List[Dict[str, Any]]:
        found = []
        for row, text in zip(col.get("entry_rows") or [], col["entries"]):
            t = text.strip()
            parsed = _parse_filter_entry(t)
            if t == canon:
                kind = "exact"
            elif parsed and parsed[0] == chrom and parsed[1] <= pos_n <= parsed[2] \
                    and "-" in t.rpartition(":")[2]:
                kind = "range"
            else:
                continue
            found.append({"group": group, "all_groups": is_all, "column": col["letter"],
                          "column_number": col["column"], "name": col["name"],
                          "row": row, "text": t, "kind": kind})
        return found

    hits: List[Dict[str, Any]] = []
    all_col = layout.get("all")
    if all_col:
        hits += hits_in({**all_col, "letter": "A", "column": 1},
                        all_col["name"] or "All", True)
    for g in layout["groups"]:
        hits += hits_in(g, g["name"], False)
    defines = _defining_positions(layout).get(canon, "")
    return {"file": target.name, "position": canon, "hits": hits,
            "groups_total": len(layout["groups"]),
            "all_name": (all_col or {}).get("name") or "",
            "defines": defines, "target": target, "layout": layout}


@app.get("/api/references/{ref_name}/define-filter/find-position")
def ref_define_filter_find_position(ref_name: str, position: str = ""):
    """Look one position up in every group's filter list at once, and say
    whether it is also a group's defining SNP."""
    ref_dir = _ref_dir_or_404(ref_name)
    out = _df_find_position(ref_dir, position)
    target = out.pop("target")
    out.pop("layout")
    writable, why_not = True, ""
    try:
        _edit_target_or_403(ref_dir, target)
    except HTTPException as exc:
        writable, why_not = False, str(exc.detail)
    return {**out, "writable": writable, "not_writable_reason": why_not}


class DefineFilterRemoveEverywhereRequest(BaseModel):
    position: str
    entries: List[Dict[str, Any]]   # {column_number, name, row, text}
    rationale: str
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/define-filter/remove-position-everywhere")
def ref_define_filter_remove_position_everywhere(
        ref_name: str, payload: DefineFilterRemoveEverywhereRequest):
    """Take one position out of every group that lists it, and out of column A,
    in a single edit: one archived copy, one audit record, one check."""
    rationale = _require_rationale(payload.rationale)
    ref_dir = _ref_dir_or_404(ref_name)
    target, why = sample_groups.define_filter_of(ref_dir)
    if target is None:
        raise HTTPException(status_code=404, detail=f"No filter file: {why}.")
    by_col: Dict[int, Dict[str, Any]] = {}
    for e in payload.entries:
        col = int(e.get("column_number") or 0)
        text = str(e.get("text", "")).strip()
        if col < 1 or not text:
            continue
        cp = by_col.setdefault(col, {"column": col, "name": str(e.get("name", "")),
                                     "targets": []})
        cp["targets"].append({"row": int(e.get("row") or 0), "expect": text})
    if not by_col:
        raise HTTPException(status_code=400, detail="No entries were given.")
    plan = {"mode": "columns", "op": "remove",
            "cols": [by_col[c] for c in sorted(by_col)]}
    out = _run_ref_cell_edit(
        ref_name, ref_dir, target, plan, "define_filter_remove_position_everywhere",
        rationale, payload.ignore_lock,
        {"position": payload.position,
         "groups": [{"name": by_col[c]["name"] or "All",
                     "entries": [t["expect"] for t in by_col[c]["targets"]]}
                    for c in sorted(by_col)]})
    return {**out, "position": payload.position}


# openpyxl mutator: deletes whole columns of a define_filter — a group's
# defining SNP, its name and the positions it filters. Every other column is
# compared cell by cell after the save, because this is the one edit here that
# changes the shape of the sheet.
_DEFINE_FILTER_REMOVE_GROUP_CODE = r"""
import openpyxl, json, sys
from openpyxl.utils import get_column_letter
target = sys.argv[1]
p = json.load(open(sys.argv[2]))
wb = openpyxl.load_workbook(target)
ws = wb.worksheets[0]

def grid(sheet):
    return [[None if v == '' else v for v in row]
            for row in sheet.iter_rows(values_only=True)]

def norm(rows):
    out = [list(r) for r in rows]
    width = max([len(r) for r in out] or [0])
    out = [r + [None] * (width - len(r)) for r in out]
    while out and all(v is None for v in out[-1]):
        out.pop()
    return out

snap = [grid(sh) for sh in wb.worksheets]
cols = sorted({int(c) for c in p['columns']}, reverse=True)
removed = []
for col in cols:
    name = ws.cell(row=2, column=col).value
    name = '' if name is None else str(name).strip()
    if name != str(p['name']).strip():
        sys.stderr.write('ERR:moved_col:' + name)
        sys.exit(2)
    head = ws.cell(row=1, column=col).value
    n = 0
    for r in range(3, ws.max_row + 1):
        v = ws.cell(row=r, column=col).value
        if v is not None and str(v).strip():
            n += 1
    removed.append({'column': get_column_letter(col), 'name': name,
                    'defining': '' if head is None else str(head).strip(),
                    'filters': n})
    ws.delete_cols(col)
expected = [[[v for i, v in enumerate(row) if (i + 1) not in set(cols)] for row in snap[0]]]
expected += [[list(r) for r in g] for g in snap[1:]]
wb.save(target)
chk = openpyxl.load_workbook(target)
got = [grid(sh) for sh in chk.worksheets]
chk.close()
if len(got) != len(expected) or any(norm(a) != norm(b) for a, b in zip(got, expected)):
    sys.stderr.write('ERR:changed')
    sys.exit(9)
removed.reverse()
print(json.dumps({'removed': removed}))
"""


class DefineFilterRemoveGroupRequest(BaseModel):
    group: str
    defining: str = ""      # one column's row-1 text; blank = every column of the group
    rationale: str
    ignore_lock: bool = False


@app.post("/api/references/{ref_name}/define-filter/remove-group")
def ref_define_filter_remove_group(ref_name: str, payload: DefineFilterRemoveGroupRequest):
    """Delete a defining-SNP group from the filter file: its column goes, with
    the defining SNP, the group name and the positions it filtered.

    From the next Step 2 run, samples carrying that SNP get no table or tree of
    their own: vsnp3 puts a sample in every group whose defining SNP it carries,
    so the others it belongs to are unaffected, and it is still in the All
    table. Column A (every group) is not a group and is refused."""
    rationale = _require_rationale(payload.rationale)
    cfg = load_config()
    ref_dir = _ref_dir_or_404(ref_name)
    target, why = sample_groups.define_filter_of(ref_dir)
    if target is None:
        raise HTTPException(status_code=404, detail=f"No filter file to edit: {why}.")
    try:
        layout = _define_filter_layout(target)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"{target.name} could not be read: {exc}")
    group = (payload.group or "").strip()
    all_name = ((layout.get("all") or {}).get("name") or "").strip()
    if all_name and group.lower() == all_name.lower():
        raise HTTPException(status_code=400, detail=(
            f"'{all_name}' is column A — the list that applies to every group, not a group. "
            "Remove its positions from the list instead."))
    col = _define_filter_column(layout, group, False)
    if col is None:
        raise HTTPException(status_code=404, detail=f"{target.name} has no group named '{group}'.")
    # Every column carrying this group's name, so a group split over several
    # columns goes whole; `defining` narrows it to one of them.
    wanted = (payload.defining or "").strip()
    members = _df_group_columns(target, col["name"], wanted)
    if not members:
        raise HTTPException(status_code=404, detail=(
            f"{target.name} has no column of '{col['name']}' defined by '{wanted}'."))
    master = _edit_target_or_403(ref_dir, target)
    excel_lock = _warn_if_open_in_excel(target, payload.ignore_lock)
    _refuse_if_fragile(target)
    old_sha, archived = _backup_ref_file(ref_dir, target, _archive_dir_for(ref_dir, master))
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False,
                                     dir=str(ref_dir)) as tf:
        json.dump({"name": col["name"], "columns": [m["column"] for m in members]}, tf)
        tmp_json = tf.name
    try:
        result = subprocess.run(
            conda_python_cmd(cfg, _DEFINE_FILTER_REMOVE_GROUP_CODE, [str(target), tmp_json]),
            text=True, capture_output=True,
        )
    finally:
        Path(tmp_json).unlink(missing_ok=True)
    if result.returncode != 0:
        err = (result.stderr or "").strip().splitlines()
        err = err[-1] if err else ""
        if archived and err.startswith("ERR:changed"):
            shutil.copy2(archived, target)
        elif archived and _sha256_of_path(target) == old_sha:
            Path(archived).unlink(missing_ok=True)
        if err.startswith("ERR:moved_col"):
            detail = (f"{target.name} changed since this page read it: that column no longer "
                      f"holds '{col['name']}'. Nothing was changed.")
        elif err.startswith("ERR:changed"):
            detail = (f"Refused: the saved {target.name} differed from the edit outside the "
                      "columns it meant to delete. The original was put back; nothing was changed.")
        else:
            detail = f"The group was not removed: {(result.stderr or '').strip()[-400:]}"
        raise HTTPException(status_code=500 if err.startswith("ERR:changed") else 400,
                            detail=detail)
    summary = json.loads(result.stdout.strip() or "{}")
    removed = summary.get("removed") or []
    new_sha = _sha256_of_path(target)
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": "define_filter_remove_group",
        "reference": ref_name,
        "filename": target.name,
        "user": _current_os_user(),
        "rationale": rationale,
        "group": col["name"],
        "removed_columns": removed,
        "old_sha256": old_sha,
        "new_sha256": new_sha,
        "archived_old": archived,
        "target": str(target),
        **_shared_master_fields(ref_dir, master),
        **({"edited_over_excel_lock": excel_lock} if excel_lock else {}),
    }
    audit_path = _t39_audit_append(record, _archive_dir_for(ref_dir, master))
    return {
        "ok": True, "filename": target.name, "group": col["name"], "removed": removed,
        "whole_group": not wanted or len(removed) == col.get("columns", 1),
        "archived_old": archived, "audit_log": audit_path,
        **_shared_master_fields(ref_dir, master),
    }


def _df_group_columns(target: Path, name: str, defining: str = "") -> List[Dict[str, Any]]:
    """The columns of a define_filter that carry this group name, each with its
    row-1 defining SNP. `defining` keeps only the column with that header."""
    import openpyxl
    from openpyxl.utils import get_column_letter
    wb = openpyxl.load_workbook(target, read_only=True, data_only=True)
    try:
        rows = [tuple(r) for r in wb.worksheets[0].iter_rows(min_row=1, max_row=2,
                                                             values_only=True)]
    finally:
        wb.close()
    heads = rows[0] if rows else ()
    names = rows[1] if len(rows) > 1 else ()
    out: List[Dict[str, Any]] = []
    for i, n in enumerate(names):
        if i == 0:
            continue            # column A is the every-group list, never a group
        if _df_text(n).strip() != name.strip():
            continue
        head = _df_text(heads[i] if i < len(heads) else "").strip()
        if defining and head.lstrip("#").strip() != defining.lstrip("#").strip():
            continue
        out.append({"column": i + 1, "letter": get_column_letter(i + 1),
                    "defining": head, "name": name})
    return out


class RefCreateFileRequest(BaseModel):
    file_type: str  # "define_filter" or "remove_from_analysis"


@app.post("/api/references/{ref_name}/create-file")
def ref_create_file(ref_name: str, payload: RefCreateFileRequest):
    cfg = load_config()
    refs = list_references(cfg)
    ref = next((r for r in refs if r["name"] == ref_name), None)
    if not ref:
        raise HTTPException(status_code=404, detail=f"Reference not found: {ref_name}")
    ref_dir = Path(ref["path"])
    # vsnp3 ships its templates in <install>/dependencies. This read a
    # `vsnp3_path` that was never defined here, so every Create from Template
    # was a NameError and a bare 500 (found 2026-11-18).
    configured = (cfg.get("vsnp3_path") or "").strip()
    template_dir = Path(configured) / "dependencies" if configured else None
    if payload.file_type == "define_filter":
        template_name = "template_define_filter.xlsx"
        dest_name = f"{ref_name}_define_filter.xlsx"
    elif payload.file_type == "remove_from_analysis":
        template_name = "template_remove_from_analysis.xlsx"
        dest_name = f"{ref_name}_remove_from_analysis.xlsx"
    else:
        raise HTTPException(status_code=400, detail="file_type must be define_filter or remove_from_analysis")
    dest = ref_dir / dest_name
    if dest.exists():
        raise HTTPException(status_code=400, detail=f"File already exists: {dest_name}")
    template = template_dir / template_name if template_dir else None
    if template is not None and template.exists():
        shutil.copy2(template, dest)
    else:
        # Create an empty xlsx if no template exists
        code = (
            "import pandas as pd, sys; "
            "pd.DataFrame().to_excel(sys.argv[1], index=False)"
        )
        cmd_list = conda_python_cmd(cfg, code, [str(dest)])
        result = subprocess.run(cmd_list, text=True, capture_output=True)
        if result.returncode != 0:
            raise HTTPException(status_code=500, detail=f"Failed to create file: {result.stderr.strip()}")
    return {"created": str(dest), "name": dest_name}


def _ref_entry(ref_name: str) -> Dict:
    """The list_references entry for `ref_name`, or 404."""
    cfg = load_config()
    ref = next((r for r in list_references(cfg) if r["name"] == ref_name), None)
    if not ref:
        raise HTTPException(status_code=404, detail=f"Reference not found: {ref_name}")
    return ref


def _ref_dir_entry(ref_dir: Path, filename: str) -> Path:
    """The path of `filename` inside `ref_dir`, confined to a direct child.

    Confinement is LEXICAL, and that is the whole point of this function.
    `filename` must be one path component — no separator, no `.`/`..`, no
    leading dot — so `ref_dir / filename` cannot name anything but an entry of
    that directory, whatever the file it names turns out to be.

    What this deliberately does NOT do is re-resolve the joined path and demand
    that the RESULT still sit under the reference directory. That check was
    here, and on a reference tree whose spreadsheets are SYMLINKS to a curated
    master copy it refused every one of them: on the USDA Ames HPC the whole
    Reference Editor went read-only — View, Download and Replace all came back
    `400 Path not allowed` — while the same build worked everywhere the files
    happened to be real files. It never protected anything, either. Following
    that link is a choice made by whoever curates the reference tree, not a
    traversal the requester can steer: the request supplies a bare name, and
    anyone able to plant a symlink in a reference directory could equally plant
    the file itself.

    This is the same widening `_serve_path_allowed` already makes for igv.js,
    for the same reason and with the same reasoning — see its docstring.
    """
    name = (filename or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Filename is required")
    if name != Path(name).name or name in (".", "..") or name.startswith("."):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid filename: {filename!r} must be a plain file name "
                   f"inside the reference directory, with no path separators",
        )
    return ref_dir / name


def _resolve_ref_file(ref_name: str, filename: str) -> Path:
    """Resolve a reference-dir-relative filename to an existing file.

    Raises HTTPException on validation failures. Used by the reference
    preview / download endpoints. See _ref_dir_entry for the confinement rule.
    """
    ref_dir = Path(_ref_entry(ref_name)["path"])
    target = _ref_dir_entry(ref_dir, filename)
    if not target.exists():
        # A dangling symlink is the one "missing" file worth naming precisely:
        # it is listed by /files, looks present in the editor, and reads as a
        # bug in the GUI rather than as a reference tree pointing at something
        # that is not mounted on this machine.
        if target.is_symlink():
            try:
                dest = os.readlink(target)
            except OSError:
                dest = "?"
            raise HTTPException(
                status_code=404,
                detail=f"{target.name} is a symlink to {dest} — which does "
                       f"not exist on this machine",
            )
        raise HTTPException(status_code=404, detail="File not found")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return target


@app.get("/api/references/{ref_name}/preview-xlsx", response_class=HTMLResponse)
def ref_preview_xlsx(ref_name: str, filename: str = Query(...), download: int = 0):
    """Render a reference-dir xlsx as a self-contained HTML page. With
    ?download=1, return the raw xlsx instead — used by the "Download xlsx"
    link inside the preview page (a real relative link that re-enters this
    route with the filename param preserved)."""
    target = _resolve_ref_file(ref_name, filename)
    if target.suffix.lower() not in (".xlsx", ".xlsm"):
        raise HTTPException(status_code=400, detail="Only .xlsx/.xlsm supported")
    if download:
        return _fresh_file_response(
            target,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=target.name,
        )
    from app import xlsx_html
    try:
        html_page = xlsx_html.xlsx_to_html(
            target,
            download_href=f"?filename={quote(filename, safe='')}&download=1",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"xlsx render failed: {type(e).__name__}: {e}")
    return HTMLResponse(content=html_page)


@app.get("/api/references/{ref_name}/download-file")
def ref_download_file(ref_name: str, filename: str = Query(...), inline: int = 0):
    """Serve a file from a reference directory. Default = attachment;
    ?inline=1 lets the browser render in-tab where it can. Used by the
    Reference Editor's Download button."""
    target = _resolve_ref_file(ref_name, filename)
    suffix = target.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif suffix == ".xls":
        media_type = "application/vnd.ms-excel"
    elif suffix == ".csv":
        media_type = "text/csv"
    else:
        media_type = "application/octet-stream"
    headers = {}
    if not inline:
        headers["Content-Disposition"] = f'attachment; filename="{target.name}"'
    return _fresh_file_response(target, media_type=media_type, headers=headers)


# T-39: re-upload reference xlsx to replace in place. Closes the offline-edit
# loop (download → edit locally in Excel/Numbers/LibreOffice → re-upload).
# Intentionally narrow:
#   - Only the three known reference xlsx filenames are accepted (defining
#     filter, remove_from_analysis, and metadata). Other reference files
#     (.fasta, .gbk, .gff, best_reference.txt) are read-only via this endpoint.
#   - 10 MB hard cap; these files are typically < 100 KB.
#   - Old file moved aside to <ref>/.history/ with a timestamp prefix —
#     recoverable without `git`.
#   - Audit log appended to /srv/kapurlab/audit/reference-changes.jsonl
#     (best-effort; fall back to <ref>/.history/_audit.jsonl if the shared
#     audit dir isn't writable).
#   - No approval queue. T-17a will layer the proposal+admin-review flow on
#     top when shipped.
_T39_ALLOWED_REF_FILENAMES = re.compile(r"^[A-Za-z0-9._-]+_(define_filter|remove_from_analysis|metadata)\.xlsx$")
_T39_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_T39_SHARED_AUDIT_PATH = SITE_ROOT / "audit" / "reference-changes.jsonl"


def _fresh_file_response(*args, **kwargs) -> FileResponse:
    """A FileResponse the browser must check with the server before reusing.

    With no Cache-Control, a browser may hand back a download it already holds
    without asking: it treats a response as fresh for a tenth of the time since
    its Last-Modified. A reference workbook last changed in March 2025 then
    stays "fresh" for about two months, so the define_filter downloaded a minute
    after an edit came back as it was before it (reproduced 2026-11-18).
    no-cache makes the browser ask every time; these are small files, and the
    answer is always the file as it is now."""
    resp = FileResponse(*args, **kwargs)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def _sha256_of_path(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _t39_audit_append(record: dict, fallback_dir: Path) -> str:
    """Append one JSON line to the audit log. Returns the path actually used."""
    line = json.dumps(record, sort_keys=True) + "\n"
    try:
        _T39_SHARED_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _T39_SHARED_AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line)
        return str(_T39_SHARED_AUDIT_PATH)
    except (OSError, PermissionError):
        fallback = fallback_dir / "_audit.jsonl"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        with fallback.open("a", encoding="utf-8") as fh:
            fh.write(line)
        return str(fallback)


@app.post("/api/references/{ref_name}/upload-file")
async def ref_upload_file(
    ref_name: str,
    file: UploadFile = File(...),
    rationale: str = Query(..., min_length=1, max_length=4000),
    ignore_lock: int = Query(0),
):
    ref_dir = Path(_ref_entry(ref_name)["path"])

    # Filename validation: client-provided name only; we ignore any path
    # components and enforce the strict whitelist.
    upload_name = Path(file.filename or "").name
    if not upload_name or not _T39_ALLOWED_REF_FILENAMES.match(upload_name):
        raise HTTPException(
            status_code=400,
            detail="Only *_define_filter.xlsx, *_remove_from_analysis.xlsx, or *_metadata.xlsx may be replaced via this endpoint",
        )

    target = _ref_dir_entry(ref_dir, upload_name)

    # Can we edit this file where it actually lives? Worth answering before
    # 10 MB is read off the wire, and worth answering in words: a shared
    # reference set mounted read-only for the web user (the common HPC
    # arrangement) otherwise failed deep inside the install with an OSError
    # traceback, which reads as a broken upload rather than as a deliberate
    # permission boundary. When the entry is a link, the file to check — and
    # later to write — is the master it points at, not this directory.
    master = _edit_target_or_403(ref_dir, target)
    excel_lock = _warn_if_open_in_excel(target, bool(ignore_lock))
    dest = master or target

    history_dir = _archive_dir_for(ref_dir, master)
    try:
        history_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise HTTPException(
            status_code=403,
            detail=f"Cannot create the .history/ archive for {upload_name} "
                   f"({e}); refusing to replace a reference file that could not "
                   f"then be rolled back",
        )
    # Spool into the archive directory — already proven writable, and the
    # install below copies bytes rather than renaming, so the spool does not
    # need to share a filesystem with the destination.
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    tmp_path = history_dir / f".{upload_name}.{ts}.tmp"
    bytes_written = 0
    try:
        with tmp_path.open("wb") as out:
            while True:
                chunk = await file.read(1 << 20)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > _T39_MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large (max {_T39_MAX_UPLOAD_BYTES // (1024 * 1024)} MB)",
                    )
                out.write(chunk)
        if bytes_written == 0:
            raise HTTPException(status_code=400, detail="Empty upload")
    except HTTPException:
        try: tmp_path.unlink()
        except OSError: pass
        raise

    # Minimal sanity check that it's actually an xlsx (zip magic bytes).
    with tmp_path.open("rb") as fh:
        magic = fh.read(4)
    if magic[:2] != b"PK":
        try: tmp_path.unlink()
        except OSError: pass
        raise HTTPException(status_code=400, detail="File is not a valid xlsx (missing zip magic)")

    new_sha = _sha256_of_path(tmp_path)
    old_sha = ""
    archived_old_path = ""
    if target.exists():
        old_sha = _sha256_of_path(target)
        # COPY the previous version aside, never move it. copy2 follows a
        # symlink, so the archive holds the master's bytes rather than a
        # pointer that would track the master's next edit — and the original
        # stays where it is, which is what lets the install below write
        # through it.
        archived = history_dir / f"{ts}_{old_sha[:8]}_{upload_name}"
        try:
            shutil.copy2(target, archived)
            archived_old_path = str(archived)
        except OSError as e:
            try: tmp_path.unlink()
            except OSError: pass
            raise HTTPException(status_code=500, detail=f"Failed to archive previous file: {e}")

    # Install the new bytes THROUGH the existing file rather than renaming over
    # it. A rename puts a new inode at the path, and everything about the old
    # file that was not its content goes with the old inode: its owner, its
    # mode, its ACL, and — when the entry was a link — the link itself, leaving
    # this one reference holding a private copy while its siblings still read
    # the master. Writing in place keeps all of it. The trade is atomicity: a
    # reader during the copy sees a short file, which every xlsx reader rejects
    # loudly, and the archive above is one copy command away.
    try:
        if dest.exists():
            shutil.copyfile(tmp_path, dest)
            tmp_path.unlink()
        else:
            tmp_path.replace(dest)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Failed to install new file: {e}")

    # Best-effort user identification (uvicorn runs under one OS user per OOD session).
    try:
        import pwd
        user = pwd.getpwuid(os.getuid()).pw_name
    except Exception:
        user = os.environ.get("USER", "")

    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": "replace",
        "reference": ref_name,
        "filename": upload_name,
        "user": user,
        "rationale": rationale.strip(),
        "old_sha256": old_sha,
        "new_sha256": new_sha,
        "size_bytes": bytes_written,
        "archived_old": archived_old_path,
        "target": str(target),
        # Present when this entry is a link: the file the bytes actually went
        # into, and every other reference that reads it. An edit that reaches
        # a dozen references should say so in the record.
        **_shared_master_fields(ref_dir, master),
        # The workbook looked open in Excel and the warning was overridden.
        # If the row later turns out not to be in the file, this is why.
        **({"edited_over_excel_lock": excel_lock} if excel_lock else {}),
    }
    audit_path = _t39_audit_append(record, history_dir)

    return {
        "ok": True,
        "filename": upload_name,
        "new_sha256": new_sha,
        "old_sha256": old_sha,
        "archived_old": archived_old_path,
        "audit_log": audit_path,
        "size_bytes": bytes_written,
        **_shared_master_fields(ref_dir, master),
    }


def _plain_json(data) -> JSONResponse:
    """A JSON response rendered straight from the data, for the per-sample lists.

    A dict an endpoint returns goes through FastAPI's jsonable_encoder before
    the response class renders it: a pure-Python walk of every value, which on
    an 8,000-sample project cost about 430 ms per project switch across the
    endpoints that use this (300 ms of it the Results rows) against 66 ms for
    json.dumps — all of it holding the GIL while the switch's other requests
    waited. Those endpoints build plain JSON types (str, int, float, bool,
    None, list, dict), which the C encoder renders as they are, and FastAPI
    passes a Response through untouched. Anything the C encoder rejects falls
    back to the encoder, so an unexpected Path or datetime still serialises
    exactly as it always did.

    The functions that build these answers keep returning the data, for the
    code (and tests) that call them in-process; a thin `<name>_route`
    wrapper beside each is what the path is registered on.

    One difference to know about: jsonable_encoder also drops every dict key
    that starts with "_sa" (its sqlalchemy_safe default). None of these
    answers carry such a key except the Results rows' _sample, which
    qc_summary leaves out of its copy, so the bodies are byte for byte what
    they were.
    """
    try:
        return JSONResponse(content=data)
    except (TypeError, ValueError):
        return JSONResponse(content=jsonable_encoder(data))


@app.get("/api/projects")
def projects():
    cfg = load_config()
    return list_projects(_project_roots(cfg))


@app.post("/api/projects")
def project_create(payload: ProjectCreate):
    cfg = load_config()
    scope = getattr(payload, "scope", None) or SCOPE_PERSONAL
    reference = (payload.reference or "").strip()
    try:
        project_dir = create_project(_project_roots(cfg), payload.name, scope=scope, reference=reference)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OSError as e:  # a root this account cannot write: say so, not HTTP 500
        raise HTTPException(status_code=403, detail=f"Project not created: {os_error_text(e)}")
    # Return the actual (normalized) directory name so the frontend can
    # update its state if the name differs from what the user typed.
    return {"path": str(project_dir), "name": project_dir.name, "scope": scope, "reference": reference}


@app.post("/api/projects/{project}/archive")
def project_archive(project: str):
    cfg = load_config()
    try:
        target = archive_project(_project_roots(cfg), project)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"archived_to": str(target)}


# There is deliberately NO route that deletes a project.
#
# It used to be DELETE /api/projects/{project} -> shutil.rmtree(project_dir),
# reachable from a Delete button next to Archive. A project holds every read,
# alignment and result of a run — the 9,000-sample datasets here are months of
# sequencing — and the per-tool OOD cards answer on an unauthenticated port, so
# the entire store was one stray request (or one mis-click past a browser
# confirm) from being gone with no undo and no record of who did it.
#
# Archiving stays in the GUI: POST /api/projects/{project}/archive moves the
# directory into projects_archive/ and is reversible with a move back.
# Permanently removing a project is a shell action, where it is explicit and
# attributable:  rm -rf <projects_root>/<project>
# projects.delete_project() is retained for any future audited CLI use.


class SetReferenceRequest(BaseModel):
    reference: str


@app.post("/api/projects/{project}/set_reference")
def project_set_reference(project: str, payload: SetReferenceRequest):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    reference = (payload.reference or "").strip()
    meta = update_project_meta(project_dir, {"reference": reference} if reference else {})
    if not reference:
        # Explicitly clearing — remove the key
        meta.pop("reference", None)
        with open(project_dir / "project.json", "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, sort_keys=True)
    return {"reference": reference, "name": project}


@app.post("/api/projects/{project}/link-local")
def project_link_local(project: str, payload: LinkLocalRequest):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    ensure_project_dirs(project_dir)
    raw_paths = [str(payload.path or "")] + list(payload.paths or [])
    raw_paths = [r.strip() for r in raw_paths if r and r.strip()]
    if not raw_paths:
        raise HTTPException(status_code=400, detail="No input path given")

    download_dir = project_dir / "download"
    # Accept either a directory of fastqs, or individual FASTQ files (a Kraken
    # parsed-read file pulled in so it can be re-run through Step 1, or a
    # multi-select from the server-side file picker). Files are symlinked to
    # their real target so the link keeps working even if the original is
    # itself a symlink.
    candidates: List[Path] = []
    missing: List[str] = []
    skipped_not_fastq: List[str] = []
    for raw_path in raw_paths:
        src = Path(raw_path).expanduser()
        if not src.exists():
            print(f"Link-local failed. Raw path: {raw_path!r} Resolved: {src}")
            missing.append(str(src))
            continue
        if src.is_file():
            if src.name.lower().endswith(_FASTQ_SUFFIXES):
                candidates.append(src)
            else:
                skipped_not_fastq.append(src.name)
        else:
            candidates.extend(sorted(src.glob("*.fastq.gz")))
            candidates.extend(sorted(src.glob("*.fq.gz")))

    # A single bad path used to abort the whole request. With multi-select that
    # would throw away every good file in the selection, so only fail when
    # nothing at all resolved.
    if missing and not candidates:
        raise HTTPException(
            status_code=400, detail=f"Input path not found: {missing[0]}"
        )

    # What download/ held before this link, so the message can say the new
    # files joined it. A second folder linked after a first one read as if it
    # had replaced it (SciComp, 21 December 2026): the message counted only
    # the files just linked, and the list below it counts samples, not files.
    before = [p.name for p in download_dir.iterdir()
              if p.name.lower().endswith(_FASTQ_SUFFIXES)] if download_dir.is_dir() else []

    count = 0
    already: List[str] = []
    added: List[str] = []
    for f in sorted(set(candidates)):
        target = download_dir / f.name
        # is_symlink() as well as exists(): a dangling symlink (source moved or
        # deleted) reports exists() == False but still occupies the name, so
        # symlink_to would raise FileExistsError and abort the whole batch.
        if target.exists() or target.is_symlink():
            already.append(f.name)
            continue
        target.symlink_to(f.resolve())
        added.append(f.name)
        count += 1
    # Samples, named as Grab will name them, so this count and the Ready to run
    # list agree.
    names = step1_staging.sample_names(
        [n for n in before + added if n.endswith(".fastq.gz")])
    return {
        "linked": count,
        "linked_samples": len({names.get(n, n) for n in added}),
        "fastq_before": len(before),
        "already_present": already,
        "missing": missing,
        "skipped_not_fastq": skipped_not_fastq,
    }


def _ont_run_dir(raw: str) -> Path:
    run_dir = Path((raw or "").strip()).expanduser()
    if not raw or not run_dir.is_dir():
        raise HTTPException(status_code=400, detail=f"Run folder not found: {raw}")
    return run_dir


@app.post("/api/projects/{project}/import_run/preview")
def project_import_run_preview(project: str, payload: OntImportRequest):
    """What importing a MinKNOW run folder would write: one row per barcode
    with its chunk count, size and the sample name the run's sample_sheet.csv
    proposes. Nothing is written."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    run_dir = _ont_run_dir(payload.run_dir)
    result = ont_import.preview(run_dir, project_dir / "download")
    if not result["rows"]:
        raise HTTPException(
            status_code=400,
            detail=(f"No barcode folders or barcode-named FASTQs found under {run_dir}. "
                    "Expected fastq_pass/barcodeNN/*.fastq.gz, barcodeNN/ folders, or files named *barcodeNN*.fastq.gz."),
        )
    return result


@app.post("/api/projects/{project}/import_run")
def project_import_run(project: str, payload: OntImportRequest):
    """Concatenate each chosen barcode's chunks into download/<sample>.fastq.gz
    as a background job. The response carries the job id and the plan."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    ensure_project_dirs(project_dir)
    run_dir = _ont_run_dir(payload.run_dir)
    if not payload.samples and not payload.include_unclassified:
        raise HTTPException(status_code=400, detail="No barcodes selected")
    plan, errors = ont_import.build_plan(
        run_dir, project_dir / "download",
        [{"barcode": s.barcode, "sample": s.sample} for s in payload.samples],
        payload.include_unclassified,
    )
    if errors:
        raise HTTPException(status_code=400, detail="Import refused: " + "; ".join(errors))
    plan_path = _jobs_dir / f"ont_import_{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}_{len(plan)}.json"
    plan_path.write_text(json.dumps(plan, indent=1))
    backend_root = Path(__file__).resolve().parent.parent
    command = " ".join(shlex.quote(part) for part in [
        sys.executable, "-u", "-m", "app.ont_import", "commit", str(plan_path),
    ])
    job_id = job_manager.start_job(name="import_run", command=command, cwd=backend_root)
    return {"job_id": job_id, "run_dir": str(run_dir),
            "samples": [{"barcode": e["barcode"], "sample": e["sample"], "files": len(e["files"])} for e in plan]}


@app.get("/api/ont/sample_sheet_template")
def ont_sample_sheet_template():
    """The two-column sample_sheet.csv a MinKNOW run folder can carry."""
    return Response(ont_import.SAMPLE_SHEET_TEMPLATE, media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="sample_sheet.csv"'})


# ---- FMDV mode: sequences that are not reads (docs/FMDV_SEQ_IMPORT.md) -----
async def _run_blocking(fn, *args):
    """A blocking call (blastn, an NCBI fetch) off the event loop."""
    import asyncio
    return await asyncio.to_thread(fn, *args)


def _genbank_caches(cfg: Dict, project_dir: Path) -> Tuple[Path, List[Path]]:
    """Where fetched GenBank records are kept: (the cache new records are
    written to, caches that are only read).

    An FMDV project uses the reference library's own cache, which a site that
    runs offline ships with the library. Any other project has no library to
    put it in, so the records go to this user's cache directory. So do an FMDV
    project's when this account cannot write the library (a site library built
    by one account: the import used to stop on PermissionError there); the
    library's cache is still read, so records shipped with it are found."""
    base = os.environ.get("XDG_CACHE_HOME", "").strip() or str(Path.home() / ".cache")
    own = Path(base) / "vsnp_gui" / "genbank_cache"
    if _project_mode(project_dir) == "fmdv":
        lib = _fmdv_lib(cfg)
        if lib.is_dir():
            shared = lib / "genbank_cache"
            target = shared if shared.is_dir() else lib
            if os.access(target, os.W_OK | os.X_OK):
                return shared, []
            return own, [shared]
    return own, []



def _seq_import_blastn() -> Optional[str]:
    env = _fmdv_tree_env()
    return shutil.which("blastn", path=env["path"]) or shutil.which("blastn")


def _seq_import_fetch_settings(cfg: Dict) -> Tuple[str, str]:
    """(email, api key) for NCBI: the config's ncbi block, else the environment."""
    ncbi = cfg.get("ncbi") or {}
    email = str(ncbi.get("email") or os.environ.get("NCBI_EMAIL", "")).strip()
    key = str(ncbi.get("api_key") or os.environ.get("NCBI_API_KEY", "")).strip()
    return email, key


@app.post("/api/projects/{project}/import_sequences/preview")
async def project_import_sequences_preview(
    project: str,
    files: List[UploadFile] = File([]),
    accessions: str = Form(""),
    role: str = Form("sample"),
    depth: str = Form(""),
):
    """One editable row per record of the uploaded FASTA or GenBank files and
    of the accessions, with the reads each would make, and the sequences
    stashed for the commit. Nothing lands in step1/ yet. Accessions not
    already on disk are fetched from NCBI; when NCBI cannot be reached the
    response says so per accession and the rows that could be served from
    disk are still returned.

    In an FMDV project the records are also typed: VP1 is located by blastn
    and the metadata read, and a record may be imported as context. In any
    other project a record is a sample and nothing but reads is made from it,
    so neither the FMDV library nor BLAST+ has to be there."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    mode = _project_mode(project_dir) or "stock"
    fmdv = mode == "fmdv"
    lib = _fmdv_lib(cfg)
    want_depth = seq_import.clamp_depth(depth)
    default_role = "context" if fmdv and (role or "").strip().lower() == "context" else "sample"
    records: List[Dict] = []
    problems: List[str] = []
    sidecar: Dict[str, Dict[str, str]] = {}
    texts: List[Tuple[str, str]] = []
    for f in files:
        if not f.filename:
            continue
        raw = await f.read()
        if len(raw) > 200 * 1024 * 1024:
            problems.append(f"{f.filename}: over 200 MB, not read")
            continue
        low = f.filename.lower()
        # A Sanger trace is binary, so it is read before anything decodes the
        # upload as text: .ab1 bytes put through a UTF-8 decode come out as
        # replacement characters and no record at all.
        if low.endswith(seq_import.AB1_SUFFIXES):
            try:
                records.extend(seq_import.records_from_ab1(raw, Path(f.filename).name))
            except ValueError as exc:
                problems.append(f"{f.filename}: {exc}")
            continue
        text = raw.decode("utf-8", "replace")
        if low.endswith((".tsv", ".csv", ".txt")) and not text.lstrip().startswith((">", "LOCUS")):
            side, sp = seq_import.read_sidecar_tsv(text)
            sidecar.update(side)
            problems.extend(f"{f.filename}: {x}" for x in sp)
        else:
            texts.append((Path(f.filename).name, text))
    for fname, text in texts:
        if seq_import.is_genbank_text(text):
            recs = seq_import.records_from_genbank(text, fname)
        else:
            recs = seq_import.records_from_fasta(text, fname, sidecar)
        if not recs:
            problems.append(f"{fname}: no FASTA or GenBank record found")
        records.extend(recs)
    accs, bad = seq_import.parse_accessions(accessions)
    problems.extend(f"not an accession: {b}" for b in bad)
    ncbi: Dict[str, Any] = {}
    if accs:
        lib_acc = seq_import.library_accessions(lib) if fmdv else {}
        proj_acc = seq_import.project_context_accessions(project_dir) if fmdv else {}
        # Context already held is not fetched again; a sample is, since the
        # library's copy is an unnamed comparator and the project wants the
        # record itself, typed and highlighted.
        present = ({a: lib_acc.get(a) or proj_acc.get(a) for a in accs if a in lib_acc or a in proj_acc}
                   if default_role == "context" else {})
        todo = [a for a in accs if a not in present]
        cache, read_only_caches = _genbank_caches(cfg, project_dir)
        cached = {}
        for a in todo:
            hit = next((c / f"{a}.gb" for c in (cache, *read_only_caches) if (c / f"{a}.gb").is_file()), None)
            if hit is not None:
                cached[a] = hit
        need_net = [a for a in todo if a not in cached]
        reachable = True
        if need_net:
            reachable = seq_import.ncbi_reachable()
        results: Dict[str, Dict] = {}
        if reachable:
            email, key = _seq_import_fetch_settings(cfg)
            results = await _run_blocking(
                functools.partial(seq_import.fetch_genbank, todo, cache, email, key,
                                  also_read=read_only_caches))
        else:
            results = {a: {"path": str(hit), "cached": True} for a, hit in cached.items()}
            results.update({a: {"error": "NCBI is unreachable from this server"} for a in need_net})
        fetched = failed = 0
        for a in accs:
            if a in present:
                problems.append(f"{a}: already in the {present[a]}; nothing to add as context "
                                "(import it as a sample to type and highlight it)")
                continue
            r = results.get(a) or {"error": "not fetched"}
            if "path" in r:
                fetched += 1
                recs = seq_import.records_from_genbank(Path(r["path"]).read_text(), a)
                for rec in recs:
                    rec["role"] = default_role
                    rec["raw"] = Path(r["path"]).read_text()
                records.extend(recs)
            else:
                failed += 1
                problems.append(f"{a}: {r['error']}")
        ncbi = {"reachable": reachable, "requested": len(accs), "present": len(present),
                "fetched": fetched, "failed": failed, "cache": str(cache)}
        if not reachable and need_net:
            ncbi["message"] = (
                f"NCBI cannot be reached from this server, so {len(need_net)} accession(s) were not fetched. "
                "Download each GenBank record on a connected machine (Send to > File > GenBank (full)) and import "
                "that file here, or import the sequence as FASTA and fill in the metadata by hand.")
    if not records:
        raise HTTPException(status_code=400, detail="; ".join(problems) or "No sequences or accessions given")
    seq_import.prune_stash(project_dir)
    blastn = _seq_import_blastn() if fmdv else None
    result = await _run_blocking(seq_import.preview, records, project_dir, lib, default_role,
                                 blastn, 4, mode, want_depth)
    result["problems"] = problems
    result["ncbi"] = ncbi
    if result.get("library"):
        # Every place the library was looked for, in order, so a missing one
        # is reported with where it could go and not only where the search
        # ended. A user's own "fmdv_reflib" is the single place looked.
        own = str(cfg.get("fmdv_reflib") or "").strip()
        result["library"]["searched"] = ([str(Path(own).expanduser())] if own
                                         else [str(p) for p in fmdv_reflib_candidates()])
    return result


@app.post("/api/projects/{project}/import_sequences")
def project_import_sequences(project: str, payload: SeqImportCommitRequest):
    """Write the chosen rows as samples (step1/<name>/, with their simulated
    reads in download/) or, in an FMDV project, as context
    (fmdv_context/<SEROTYPE>.*), as a background job."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    mode = _project_mode(project_dir) or "stock"
    ensure_project_dirs(project_dir)
    if not re.fullmatch(r"[0-9]{8}_[0-9]{6}_[0-9a-f]{8}", payload.token or ""):
        raise HTTPException(status_code=400, detail="Invalid preview token")
    plan, errors = seq_import.build_plan(payload.token, [r.dict() for r in payload.rows], project_dir,
                                         _fmdv_lib(cfg), mode, seq_import.clamp_depth(payload.depth))
    if errors:
        raise HTTPException(status_code=400, detail="Import refused: " + "; ".join(errors))
    plan_path = _jobs_dir / f"seq_import_{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}_{len(plan['entries'])}.json"
    plan_path.write_text(json.dumps(plan, indent=1))
    backend_root = Path(__file__).resolve().parent.parent
    command = " ".join(shlex.quote(part) for part in [
        sys.executable, "-u", "-m", "app.seq_import", "commit", str(plan_path),
    ])
    env = _fmdv_tree_env()
    job_id = job_manager.start_job(name=f"import_sequences:{project}", command=command, cwd=backend_root,
                                   env={"PATH": env["path"]})
    return {"job_id": job_id, "depth": plan["depth"], "mode": plan["mode"],
            "entries": [{"name": e["name"], "role": e["role"], "serotype": e["meta"]["serotype"]} for e in plan["entries"]]}


@app.get("/api/fmdv/sequence_sheet_template")
def fmdv_sequence_sheet_template():
    """The sidecar sheet a FASTA import can carry: one row per sample name."""
    return Response(seq_import.SIDECAR_TEMPLATE, media_type="text/tab-separated-values",
                    headers={"Content-Disposition": 'attachment; filename="sequence_sheet.tsv"'})


@app.post("/api/projects/{project}/import-vcfs")
def project_import_vcfs(project: str, payload: ImportVcfRequest):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    ensure_project_dirs(project_dir)

    # An import of a big database is thousands of VCFs, and every one of them
    # used to cost, one after another: two tree walks to be found, four path
    # resolutions (each a walk of the whole path, a stat per directory), a
    # header read in a pass whose answer is discarded whenever a reference is
    # given — the page always gives one — a second header read, a stat to see
    # whether its target exists, and a copy. On shared storage each of those is
    # round trips, so an 8,000-VCF source took minutes. Now: one walk per
    # source, each path resolved once, each header read once, all of them at
    # once, and the copies made concurrently after every decision has been
    # taken in the same order, by the same rules, as before.

    def _zc_vcfs(root: Path) -> List[Path]:
        # One walk for both suffixes. The same order as the two rglobs it
        # replaces: every *_zc.vcf in traversal order, then every *_zc.vcf.gz —
        # order decides which of two same-named files lands first.
        found = list(root.rglob("*_zc.vcf*"))
        return ([p for p in found if fnmatch.fnmatchcase(p.name, "*_zc.vcf")]
                + [p for p in found if fnmatch.fnmatchcase(p.name, "*_zc.vcf.gz")])

    vcfs = []
    source_roots = []
    missing_sources: List[str] = []
    for raw in payload.source_paths or []:
        src = Path((raw or "").strip()).expanduser()
        if not src.exists():
            # Skip a missing source (e.g. a typo'd DB path) instead of aborting
            # the whole import — one bad path must not block the valid databases.
            # Surfaced to the UI as skipped_missing so the user still sees it.
            missing_sources.append(str(src))
            continue
        source_roots.append(src)
        vcfs.extend(_zc_vcfs(src))

    if payload.include_step1:
        step1_dir = project_dir / "step1"
        if step1_dir.exists():
            source_roots.append(step1_dir)
            vcfs.extend(_zc_vcfs(step1_dir))

    step1_dir = project_dir / "step1"
    # Asked once; every VCF used to ask both again.
    step1_exists = step1_dir.exists()
    step1_real = str(step1_dir.resolve()) if step1_exists else ""

    # Path.resolve(), once per path, prefetched concurrently. A failure is
    # remembered and re-raised where the resolve used to happen, so each call
    # site keeps its own handling of it.
    real_paths: Dict[Path, Any] = {}

    def _prefetch_resolve(paths: List[Path]) -> None:
        def one(p: Path):
            try:
                return p.resolve()
            except OSError as exc:
                return exc
        todo = [p for p in dict.fromkeys(paths) if p not in real_paths]
        for p, r in zip(todo, fan_out(one, todo)):
            real_paths[p] = r

    def _resolve(p: Path) -> Path:
        if p not in real_paths:
            _prefetch_resolve([p])
        hit = real_paths[p]
        if isinstance(hit, OSError):
            raise hit
        return hit

    def _under_step1(p: Path) -> bool:
        return step1_exists and str(_resolve(p)).startswith(step1_real)

    _prefetch_resolve(vcfs)
    # _find_patched_vcf answers None without a vcf_edits/, which nearly every
    # sample lacks: learn which do, for all of them at once.
    step1_hits = []
    for vcf in vcfs:
        try:
            if _under_step1(vcf):
                step1_hits.append(vcf)
        except FileNotFoundError:
            pass
    edit_dirs = list(dict.fromkeys(step1_dir / _sample_from_vcf(v) for v in step1_hits))
    has_edits = dict(zip(edit_dirs, fan_out(lambda d: (d / "vcf_edits").exists(), edit_dirs)))

    resolved_vcfs = []
    vcf_sample_override = {}
    for vcf in vcfs:
        try:
            if _under_step1(vcf):
                sample = _sample_from_vcf(vcf)
                sample_dir = step1_dir / sample
                patched = (
                    _find_patched_vcf(sample_dir, sample, vcf) if has_edits.get(sample_dir, True) else None
                )
                if patched:
                    resolved_vcfs.append(patched)
                    vcf_sample_override[patched] = sample
                    continue
        except FileNotFoundError:
            pass
        resolved_vcfs.append(vcf)
    vcfs = resolved_vcfs

    # De-duplicate by the real file each VCF resolves to. The project's
    # step2/vcf_database is now the cumulative collection of the same step1
    # _zc.vcf files (kept as symlinks), so including both step1 and vcf_database
    # as sources would otherwise count and import each shared VCF twice — the
    # "Large import (1981)" surprise. Two *different* files that merely share a
    # sample ID resolve to different paths and are both kept here; collapsing
    # those is what the dedupe / prefix-duplicates options handle downstream.
    _prefetch_resolve(vcfs)
    _seen_targets: set = set()
    _deduped = []
    for v in vcfs:
        try:
            key = _resolve(v)
        except OSError:
            key = v
        if key in _seen_targets:
            continue
        _seen_targets.add(key)
        _deduped.append(v)
    vcfs = _deduped

    if not vcfs:
        raise HTTPException(status_code=400, detail="No *_zc.vcf files found in provided sources")
    if len(vcfs) > 500 and not payload.confirm_large:
        raise HTTPException(status_code=400, detail=f"Large import ({len(vcfs)} VCFs). Confirm to continue.")

    alias_map = _reference_alias_map(cfg)
    # Every header, read once and all at once. The detection pass that used to
    # read them all a first time only matters when no reference was given.
    vcf_refs = dict(zip(vcfs, fan_out(lambda v: _detect_vcf_reference(v, alias_map), vcfs)))
    if not payload.reference:
        detected_refs = {r for r in vcf_refs.values() if r}
        if len(detected_refs) > 1:
            raise HTTPException(status_code=400, detail=f"Mixed references detected: {', '.join(sorted(detected_refs))}")
        detected_ref = next(iter(detected_refs), "")
        if not detected_ref:
            raise HTTPException(status_code=400, detail="Reference is required (could not detect from VCF headers)")
    else:
        detected_ref = payload.reference

    vcf_source_dir = vcf_db_dir(project_dir / "step2")
    vcf_source_dir.mkdir(parents=True, exist_ok=True)
    action = (payload.action or "copy").lower()
    on_conflict = (payload.on_conflict or "skip").lower()

    imported = 0
    already_present = 0  # already in vcf_source, not re-copied (on_conflict=skip)
    ref_skipped = 0      # excluded: reference mismatch or unknown ref
    dedup_skipped = 0    # excluded: older duplicate sample name (dedupe=true)
    renamed = 0
    mismatched = []
    seen_samples = {}
    manifest_path = vcf_source_dir / ".vcf_source_manifest.csv"
    manifest_exists = manifest_path.exists()
    # Where each file already in the set came from, so a name clash can name the
    # copy that is in place instead of reporting an anonymous conflict.
    existing_sources: Dict[str, str] = {}
    if manifest_exists:
        try:
            with manifest_path.open(encoding="utf-8") as _mf:
                for _row in csv.DictReader(_mf):
                    if _row.get("filename"):
                        existing_sources[_row["filename"]] = _row.get("source_path") or ""
        except OSError:
            pass
    # Name clashes where the incoming file calls DIFFERENT variants from the one
    # already in the set (see below). Keyed by filename, because one accession
    # can arrive from several sources at once — SRR10828835 is in both the
    # mtbc0 minimum_tree and representative panels — and the user cares about
    # the sample, not about how many folders offered it. The rejected paths are
    # collected per sample so the report can still name every one of them.
    collisions: Dict[str, Dict[str, Any]] = {}

    # What is in the set, from one listing, kept current as the loop decides:
    # name -> the VCF this import will put there (None for what was already
    # there), and whether the entry on disk is a symlink.
    db_entries_now: Dict[str, bool] = {}
    try:
        with os.scandir(vcf_source_dir) as it:
            for e in it:
                try:
                    db_entries_now[e.name] = e.is_symlink()
                except OSError:
                    db_entries_now[e.name] = False
    except OSError:
        pass
    planned_from: Dict[str, Path] = {}

    def _in_db(name: str) -> bool:
        """target.exists() — as the set will be once earlier decisions are carried out."""
        if name in planned_from:
            return True
        if name not in db_entries_now:
            return False
        return not db_entries_now[name] or os.path.exists(vcf_source_dir / name)

    def _unique(filename: str) -> Path:
        """_unique_target, against the set as it will be."""
        stem = Path(filename).stem
        suffix = "".join(Path(filename).suffixes)
        idx = 1
        while True:
            candidate = vcf_source_dir / f"{stem}_import{idx}{suffix}"
            if not _in_db(candidate.name):
                return candidate
            idx += 1

    digests: Dict[Path, Optional[str]] = {}

    def _digest(p: Path) -> Optional[str]:
        if p not in digests:
            digests[p] = _vcf_variant_digest(p)
        return digests[p]

    same_on_disk: Dict[Tuple[Path, Path], bool] = {}

    def _same_file(target: Path, vcf: Path) -> bool:
        """target.samefile(vcf), False when it cannot be answered."""
        src = planned_from.get(target.name)
        if src is not None:
            # Not on disk yet. A copy is a new file, never the incoming one; a
            # link is its source.
            if action != "link":
                return False
            try:
                return src.samefile(vcf)
            except OSError:
                return False
        key = (target, vcf)
        if key not in same_on_disk:
            try:
                same_on_disk[key] = target.samefile(vcf)
            except OSError:
                same_on_disk[key] = False
        return same_on_disk[key]

    def _content_of(target: Path) -> Path:
        """What a digest of `target` reads: its planned source until it lands."""
        return planned_from.get(target.name, target)

    import_matcher = _contig_matcher(cfg, project_dir, reference=detected_ref)
    import_matcher.prefetch([
        v for v in vcfs
        if vcf_refs[v] and not _refs_match(vcf_refs[v], detected_ref, payload.allow_fuzzy_match)
    ])

    def _passes_reference(vcf: Path) -> bool:
        ref = vcf_refs[vcf]
        return bool(ref) and (
            _refs_match(ref, detected_ref, payload.allow_fuzzy_match) or import_matcher.matches(vcf)
        )

    if on_conflict == "skip":
        # Name clashes with what is already in the set are known up front, and
        # their digests are whole-file reads: take them all at once.
        clashing = [
            v for v in vcfs
            if v.name in db_entries_now and (payload.allow_mismatch or _passes_reference(v))
        ]
        pairs = [(vcf_source_dir / v.name, v) for v in clashing]
        differing = [
            (t, v) for (t, v), same in zip(pairs, fan_out(lambda tv: _same_file(*tv), pairs)) if not same
        ]
        todo = list(dict.fromkeys(p for tv in differing for p in tv))
        for p, d in zip(todo, fan_out(_vcf_variant_digest, todo)):
            digests[p] = d

    # (unlink first?, incoming VCF, target, manifest line) in decision order.
    jobs: List[Tuple[bool, Path, Path, str]] = []
    for vcf in vcfs:
        vcf_ref = vcf_refs[vcf]
        if (vcf_ref and not _refs_match(vcf_ref, detected_ref, payload.allow_fuzzy_match)
                and import_matcher.matches(vcf)):
            # Named for another FASTA, called against this one's contigs: a
            # renamed copy of the same reference (see ref_contigs).
            vcf_ref = detected_ref
        if vcf_ref and not _refs_match(vcf_ref, detected_ref, payload.allow_fuzzy_match):
            mismatched.append({"path": str(vcf), "reference": vcf_ref})
            if not payload.allow_mismatch:
                ref_skipped += 1
                continue
        if not vcf_ref:
            mismatched.append({"path": str(vcf), "reference": "unknown"})
            if not payload.allow_mismatch:
                ref_skipped += 1
                continue
        if payload.dedupe:
            sample = vcf_sample_override.get(vcf, _sample_from_vcf(vcf))
            if sample in seen_samples:
                prev = seen_samples[sample]
                if vcf.stat().st_mtime <= prev.stat().st_mtime:
                    dedup_skipped += 1
                    continue
            seen_samples[sample] = vcf
        target = vcf_source_dir / vcf.name
        unlink_first = False
        if _in_db(target.name):
            if on_conflict == "skip":
                already_present += 1
                # Build never overwrites, so for a name that is already in
                # the set the copy that landed FIRST is the one this project
                # compares. When both copies call the same variants that is
                # invisible and harmless — the usual case, since a panel and
                # a local Step 1 run of the same accession differ only in
                # their headers. When the calls differ it is a silent
                # substitution of somebody else's genotype for this
                # project's own, so record it instead of counting it as one
                # more "already present".
                same_file = _same_file(target, vcf)
                if not same_file:
                    in_place_digest = _digest(_content_of(target))
                    incoming_digest = _digest(vcf)
                    if in_place_digest and incoming_digest and in_place_digest != incoming_digest:
                        sample = vcf_sample_override.get(vcf, _sample_from_vcf(vcf))
                        # WHOSE calls are being compared is the question the
                        # user actually has, and the manifest cannot answer
                        # it: once Collect rebuilds the manifest at the
                        # destination, every source_path reads
                        # ".../vcf_database/<sample>_zc.vcf" — the file's own
                        # address, not where it came from. So identify the
                        # in-place file by its records instead: if they are
                        # this project's Step 1 output, say so; if the
                        # rejected file IS the Step 1 output, then whatever
                        # is in place came from somewhere else.
                        origin = "unknown"
                        try:
                            incoming_path = str(_resolve(vcf))
                        except OSError:
                            incoming_path = str(vcf)
                        incoming_is_step1 = step1_exists and incoming_path.startswith(step1_real)
                        if incoming_is_step1:
                            origin = "reference database"
                        else:
                            own = _find_step1_vcf_for_sample(step1_dir, sample)
                            if own is not None:
                                origin = (
                                    "this project's Step 1"
                                    if _digest(own) == in_place_digest
                                    else "unknown"
                                )
                        row = collisions.setdefault(vcf.name, {
                            "sample": sample,
                            "in_place": str(target),
                            "in_place_origin": origin,
                            "skipped": [],
                        })
                        if row["in_place_origin"] == "unknown" and origin != "unknown":
                            row["in_place_origin"] = origin
                        row["skipped"].append(str(vcf))
                continue
            if on_conflict == "rename":
                if payload.prefix_duplicates:
                    prefix = _source_prefix(vcf, source_roots)
                    target = _unique(f"{prefix}__{vcf.name}")
                else:
                    target = _unique(vcf.name)
                renamed += 1
            else:
                unlink_first = True
        planned_from[target.name] = vcf
        imported += 1
        try:
            vcf_path = _resolve(vcf)
        except FileNotFoundError:
            vcf_path = vcf
        source_type = "step1" if step1_exists and str(vcf_path).startswith(step1_real) else "reference"
        jobs.append((unlink_first, vcf, target, f"{target.name},{source_type},{vcf_path}\n"))

    # Carry the decisions out concurrently. Jobs for the same target name —
    # an overwrite following an earlier copy — stay together, in order.
    by_target: Dict[str, List[int]] = {}
    for i, (_u, _v, t, _l) in enumerate(jobs):
        by_target.setdefault(t.name, []).append(i)

    def _carry_out(indices: List[int]) -> List[Tuple[int, Optional[BaseException]]]:
        out = []
        for i in indices:
            unlink_first, vcf, target, _line = jobs[i]
            try:
                if unlink_first:
                    target.unlink()
                if action == "link":
                    target.symlink_to(vcf)
                else:
                    shutil.copy2(vcf, target)
                out.append((i, None))
            except Exception as exc:
                out.append((i, exc))
        return out

    outcome: Dict[int, Optional[BaseException]] = {}
    if on_conflict == "overwrite":
        # An overwrite deletes before it copies, and a source can sit inside
        # the set itself (vcf_database is a common source): kept in order.
        outcome.update(_carry_out(list(range(len(jobs)))))
    else:
        for results in fan_out(_carry_out, list(by_target.values())):
            outcome.update(results)
    with manifest_path.open("a", encoding="utf-8") as manifest_handle:
        if not manifest_exists:
            manifest_handle.write("filename,source_type,source_path\n")
        for i, (_u, _v, _t, line) in enumerate(jobs):
            if outcome.get(i) is None:
                manifest_handle.write(line)
    failed = [outcome[i] for i in range(len(jobs)) if outcome.get(i) is not None]
    if failed:
        raise failed[0]

    collision_rows = sorted(collisions.values(), key=lambda r: r["sample"])
    collision_report = ""
    if collision_rows:
        report_path = project_dir / "step2" / "collision_report.csv"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            f.write("sample,calls_in_use,in_use_file,not_used\n")
            for row in collision_rows:
                for skipped in row["skipped"]:
                    f.write(
                        f"\"{row['sample']}\",\"{row['in_place_origin']}\","
                        f"\"{row['in_place']}\",\"{skipped}\"\n"
                    )
        collision_report = str(report_path)

    mismatch_report = ""
    if mismatched:
        report_path = project_dir / "step2" / "mismatch_report.csv"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            f.write("path,reference\n")
            for row in mismatched:
                f.write(f"\"{row['path']}\",\"{row['reference']}\"\n")
        mismatch_report = str(report_path)

    edited_in_source = _edited_samples_in_dir(vcf_source_dir)
    _write_step2_edit_summary(vcf_source_dir.parent, edited_in_source)
    if imported:
        _prewarm_sample_groups(project_dir, cfg, "import")

    return {
        "imported": imported,
        "already_present": already_present,
        "ref_skipped": ref_skipped,
        "dedup_skipped": dedup_skipped,
        "skipped": ref_skipped + dedup_skipped,  # backward compat
        "renamed": renamed,
        "detected_reference": detected_ref or payload.reference or "",
        "mismatched": len(mismatched),
        "mismatch_report": mismatch_report,
        "collisions": len(collision_rows),
        "collision_samples": [r["sample"] for r in collision_rows],
        # The subset that matters most: a reference database's calls standing in
        # for this project's own Step 1 result under the same accession.
        "collision_db_wins": [
            r["sample"] for r in collision_rows if r["in_place_origin"] == "reference database"
        ],
        "collision_report": collision_report,
        "total_found": len(vcfs),
        "skipped_missing": missing_sources,
    }


@app.post("/api/projects/{project}/upload")
async def project_upload(project: str, files: List[UploadFile] = File(...)):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    ensure_project_dirs(project_dir)
    download_dir = project_dir / "download"
    saved = 0
    for f in files:
        if not f.filename:
            continue
        target = download_dir / Path(f.filename).name
        with open(target, "wb") as out:
            while True:
                chunk = await f.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        saved += 1
    return {"uploaded": saved}


@app.get("/api/projects/{project}/sra-crosswalk")
def project_sra_crosswalk(project: str):
    """Serve <project>/download/sra_crosswalk.tsv as text/plain so the browser
    renders it in-tab. Generated by the SRA download flow when expanding
    sample/study-level inputs (SRS/DRS/SRX/PRJNA) into run accessions
    (SRR/DRR). 404 if no crosswalk file exists for this project (project
    was created before the auto-write landed, OR no SRA downloads have
    been kicked off in this project yet, OR the user uploaded fastqs
    directly without going through the SRA path)."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    crosswalk = project_dir / "download" / "sra_crosswalk.tsv"
    if not crosswalk.is_file():
        raise HTTPException(status_code=404, detail="No SRA crosswalk for this project")
    return FileResponse(crosswalk, media_type="text/plain")


@app.get("/api/projects/{project}/sra-download-report")
def project_sra_download_report(project: str):
    """Parsed outcome of the most recent SRA download into this project.

    The download script writes download/sra_download_report.tsv (one
    ``outcome<TAB>accession`` row per accession, overwritten each run). We parse
    it into buckets so the UI can persistently show which accessions were
    downloaded, skipped because already aligned in Step 1, or failed — the
    skipped ones leave no other on-screen trace (they were never fetched, so
    they don't appear in download/ or the "Ready to run" list).

    Returns empty buckets (not 404) when no download has run yet, so the caller
    can treat "no report" and "report with nothing skipped" uniformly.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    report = project_dir / "download" / "sra_download_report.tsv"
    buckets = {"downloaded": [], "already_in_step1": [], "failed": []}
    if report.is_file():
        for line in report.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            outcome, _, acc = line.partition("\t")
            acc = acc.strip()
            if acc and outcome in buckets:
                buckets[outcome].append(acc)
    return buckets


@app.get("/api/projects/{project}/inputs")
def project_inputs(project: str):
    """List files currently in <project>/download/.

    Returns name + size + mtime per entry, plus an aggregate. Used by the
    GUI's "Files in this project" panel under the upload dropzone."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    download_dir = project_dir / "download"
    files: List[Dict] = []
    total_bytes = 0
    if download_dir.is_dir():
        for p in sorted(download_dir.iterdir()):
            if not p.is_file() or p.name.startswith("."):
                continue
            try:
                stat = p.stat()
            except OSError:
                continue
            files.append({
                "name": p.name,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
            })
            total_bytes += stat.st_size
    # The sample each FASTQ becomes when Grab stages it, by Grab's own rule.
    # The list groups by this, so it shows the samples Step 1 will get: six
    # pairs that differ only in their run position (<id>_S1_L001 … _S6_L001)
    # are six samples there, and used to be one row of twelve files here.
    names = step1_staging.sample_names(
        [f["name"] for f in files if f["name"].endswith(".fastq.gz")])
    for f in files:
        if f["name"] in names:
            f["sample"] = names[f["name"]]
    return {"files": files, "total_bytes": total_bytes, "count": len(files)}


@app.delete("/api/projects/{project}/inputs/{filename}")
def project_input_delete(project: str, filename: str):
    """Delete a single file from <project>/download/.

    Filename is treated as a basename only — any directory traversal attempt
    (`..`, slashes, leading dots) is rejected. Idempotent: deleting a missing
    file returns 404."""
    if not filename or "/" in filename or "\\" in filename or filename.startswith(".") or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    download_dir = (project_dir / "download").resolve()
    target = download_dir / filename
    # Defense in depth: even if the basename guard above slipped, the name must
    # land directly in the project's download dir. The FILE itself is not
    # resolved: "Browse server files" links reads in as symlinks to wherever
    # they live, so resolving one gave a path outside download/ and every such
    # read answered "Invalid filename" — the × on a linked sample could not
    # delete it at all (21 December 2026). Deleting a symlink removes the link,
    # never the reads it points at.
    if target.parent != download_dir:
        raise HTTPException(status_code=400, detail="Invalid filename")
    # is_symlink() too: a link whose source has moved away is still a name in
    # download/, and still the user's to remove.
    if not (target.is_file() or target.is_symlink()):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        target.unlink()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Delete failed: {e}")
    return {"deleted": filename}


def _require_valid_accessions(accessions) -> None:
    """400 on any accession that is not shaped like one.

    Checked here, before expansion, purely so the MESSAGE is right: the
    generator and the expander both refuse bad values too (defence in depth),
    but SRAExpansionError is reported as a 502 with NCBI rate-limit advice,
    which would be a confusing thing to tell someone who simply typed a stray
    character.
    """
    # A GenBank nucleotide accession (EU448369, PX113531, NC_039210) is not a
    # sequencing run and no SRA mirror will have reads for it. Refused here
    # with the right pointer, before a five-minute job fails on every one.
    genbank = [a for a in (accessions or []) if str(a).strip()
               and re.fullmatch(r"[A-Z]{1,2}_?\d{5,8}(\.\d+)?", str(a).strip().upper())
               and not re.match(r"^(SRR|ERR|DRR|SRX|ERX|DRX|SRS|ERS|DRS|SRP|ERP|DRP|SAM|PRJ|GS[EM])", str(a).strip().upper())]
    if genbank:
        shown = ", ".join(genbank[:5]) + (f" (+{len(genbank) - 5} more)" if len(genbank) > 5 else "")
        raise HTTPException(
            status_code=400,
            detail=(f"{shown}: these look like GenBank nucleotide accessions (sequences), not SRA runs. "
                    "SRA Download fetches reads for run, experiment or sample accessions (SRR, SRX, SRS, PRJNA). "
                    "To bring in published sequences, switch the project to FMDV mode and use the Sequences tab, "
                    "which fetches the GenBank records and imports them as samples or as context."),
        )
    bad = [a for a in (accessions or []) if str(a).strip()
           and not sra_is_valid_accession(str(a))]
    if bad:
        shown = ", ".join(repr(b) for b in bad[:5])
        more = f" (+{len(bad) - 5} more)" if len(bad) > 5 else ""
        raise HTTPException(
            status_code=400,
            detail=(f"Not valid accessions: {shown}{more}. An accession may "
                    "contain only letters, digits, dot, underscore and hyphen."),
        )


@app.post("/api/projects/{project}/sra/expand")
def sra_expand(project: str, payload: SraRequest):
    _ = project
    _require_valid_accessions(payload.accessions)
    try:
        expanded = expand_accessions(payload.accessions, strict=True)
    except SRAExpansionError as e:
        raise HTTPException(status_code=502, detail=f"NCBI eutils unavailable: {e}")
    return {"expanded": expanded}


def _sra_job(project_dir: Path) -> Optional[Dict[str, Any]]:
    """The project's most recent SRA download job record, or None. Its id is
    kept in download/.sra_job_id, as Grab keeps its own in step1/."""
    try:
        job_id = (project_dir / "download" / ".sra_job_id").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return job_manager.get_job(job_id) if job_id else None


@app.get("/api/projects/{project}/sra/progress")
def sra_progress(project: str):
    """Where this project's latest SRA download stands, per accession.

    The Inputs panel polls this while a download runs, and on opening a
    project, so a download started before a page reload is still shown. It
    answers what the job log could not: how many are finished, which are still
    going, and whether a running one is still receiving anything."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    job = _sra_job(project_dir)
    if not job:
        return {"job_id": "", "status": "none"}
    body: Dict[str, Any] = {
        "job_id": job.get("id") or "",
        "status": job.get("status") or "",
        "started_at": job.get("started_at") or job.get("queued_at") or "",
        "now": time.time(),
    }
    if job.get("cwd"):
        body.update(sra_progress_summary(Path(job["cwd"])))
    return body


@app.post("/api/projects/{project}/sra/download")
def sra_download(project: str, payload: SraRequest):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    ensure_project_dirs(project_dir)
    _require_valid_accessions(payload.accessions)
    # One download per project at a time. A second one writes the same
    # <acc>.part and .sra files as the first, and pressing Download again was
    # how a stalled download got "finished" (NCAH, 2026-12-07) while the first
    # job was still alive underneath it.
    running = _sra_job(project_dir)
    if running and running.get("status") in ("running", "queued"):
        raise HTTPException(
            status_code=409,
            detail=("A download is already running in this project. Wait for it to finish, "
                    "or press Stop beside it and then Download again: files already complete "
                    "are kept, and one that was arriving carries on from where it stopped."),
        )
    try:
        expanded, mapping = expand_accessions_with_mapping(payload.accessions, strict=True)
    except SRAExpansionError as e:
        # Fail fast — building a download script with the literal unexpanded
        # accession (e.g. SRX*/SRP*) would just produce a guaranteed-fail job.
        # The 502 status is a hint that the failure is upstream (NCBI), not
        # the user's input.
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not resolve SRA accessions via NCBI eutils: {e}. "
                "This is usually NCBI rate-limiting; wait ~30 s and retry. "
                "If it persists, set NCBI_API_KEY in the backend env to get a "
                "10 req/s allowance instead of 3."
            ),
        )
    download_root = project_dir / "download"
    if payload.folder:
        safe = Path(payload.folder).name
        download_root = download_root / safe
    download_root.mkdir(parents=True, exist_ok=True)
    # Persist the input→runs crosswalk so the user can map any downloaded
    # SRR/DRR back to the SRS/DRS/SRX they originally submitted. Without
    # this the resolution is computed at download time and then discarded,
    # leaving no way to reconcile post-hoc.
    try:
        write_crosswalk_tsv(download_root, mapping)
    except OSError as e:
        logger.warning("Failed to write sra_crosswalk.tsv: %s", e)
    script = build_download_script(
        download_root,
        expanded,
        cfg["sra"]["allow_insecure_https"],
        step1_dir=project_dir / "step1",
        # Always at the top-level download/ (not the optional subfolder) so the
        # report endpoint has one fixed place to read regardless of subfolder.
        report_path=project_dir / "download" / "sra_download_report.tsv",
    )
    script_path = download_root / "download_sra.sh"
    script_path.write_text(script, encoding="utf-8")
    script_path.chmod(0o755)
    job_id = job_manager.start_job(
        name="sra_download",
        command=wrap_cmd(cfg, f"bash {shlex.quote(str(script_path))}"),
        cwd=download_root,
        env=build_env(cfg)
    )
    try:
        (project_dir / "download" / ".sra_job_id").write_text(job_id, encoding="utf-8")
    except OSError as e:
        logger.warning("Failed to record the SRA job id: %s", e)
    return {"job_id": job_id}


# The FASTQ-name helpers and the staging/trimming work itself live in
# app.step1_staging so the same code can run in-process (tests) and as the
# subprocess the Grab job dispatches. Re-exported here because callers — and
# test_step1_sample_name.py — import it from app.main.
_FASTQ_SAMPLE_RE = step1_staging._FASTQ_SAMPLE_RE
_sanitized_sample_and_name = step1_staging._sanitized_sample_and_name

# Bounds on the Run panel's trim size. Deliberately unbounded at the top end (a
# 20 GB ONT run capped at 5 GB is a legitimate ask); the floor just rejects a
# cap so small that no read would survive it.
_MIN_TRIM_MB = 1
_MAX_TRIM_MB = 100000


def _grab_job(step1_dir: Path) -> Optional[Dict[str, Any]]:
    """The project's most recent Grab job record, or None."""
    job_id_path = step1_dir / ".grab_job_id"
    if not job_id_path.exists():
        return None
    try:
        job_id = job_id_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return job_manager.get_job(job_id) if job_id else None


def _grab_running(step1_dir: Path) -> bool:
    job = _grab_job(step1_dir)
    return bool(job and job.get("status") in ("running", "queued"))


@app.post("/api/projects/{project}/step1/setup")
def step1_setup(project: str):
    """Stage download/ into step1/<sample>/ as a background job.

    A job, not an inline copy: staging a few hundred GB is minutes of
    synchronous work, held-open requests of that length don't survive the OOD
    /rnode proxy, and a long silent Grab gives no sign it is working. As a job
    it writes per-sample progress to the log the GUI already polls.

    Grab copies; it does not trim. Trimming is a Run option — see
    _step1_dispatch — where it sits with the other per-run checkboxes."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    ensure_project_dirs(project_dir)
    download_dir = project_dir / "download"
    step1_dir = project_dir / "step1"

    # Grab writes into the same per-sample dirs a batch reads from, and a Grab
    # started mid-batch could swap a sample's reads out from under bwa. Both
    # directions are refused.
    if _grab_running(step1_dir):
        raise HTTPException(
            status_code=409,
            detail="A Grab is already running for this project — wait for it to finish.",
        )
    if _step1_batch_running(step1_dir):
        raise HTTPException(
            status_code=409,
            detail="Step 1 is running — wait for the batch to finish before grabbing.",
        )

    summary_path = step1_dir / ".grab_summary.json"
    if summary_path.exists():
        try:
            summary_path.unlink()
        except OSError:
            pass
    backend_root = Path(__file__).resolve().parent.parent
    command = " ".join(shlex.quote(part) for part in [
        sys.executable, "-u", "-m", "app.step1_staging",
        "--download", str(download_dir),
        "--step1", str(step1_dir),
        "--summary", str(summary_path),
    ])
    job_id = job_manager.start_job(
        name=f"step1_grab:{project}",
        command=command,
        cwd=backend_root,
    )
    step1_dir.mkdir(parents=True, exist_ok=True)
    (step1_dir / ".grab_job_id").write_text(job_id, encoding="utf-8")
    return {"job_id": job_id}


@app.get("/api/projects/{project}/step1/setup")
def step1_setup_status(project: str):
    """State of the project's last Grab, so the GUI can re-attach its log after
    a reload and report the outcome once the job ends."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    step1_dir = project_dir / "step1"
    job = _grab_job(step1_dir)
    summary: Dict[str, Any] = {}
    summary_path = step1_dir / ".grab_summary.json"
    if summary_path.exists():
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            summary = {}
    return {
        "job_id": (job or {}).get("id", ""),
        "status": (job or {}).get("status", ""),
        "message": summary.get("message", ""),
        "summary": summary,
    }


# ---- FMDV mode: what the picker needs -------------------------------------
def _fmdv_lib(cfg: Dict) -> Path:
    return fmdv_reflib(cfg)


@app.get("/api/fmdv/lineages")
def fmdv_lineages():
    """The reference hierarchy (FMDV > serotype > lineage > genome) from the
    library's lineages.json, for the Step 1 scope picker. 404 until
    `fmdv_reflib.py build` has been run."""
    lib = _fmdv_lib(load_config())
    path = lib / "lineages.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"No FMDV reference library at {lib}. "
                            f"Build it once with bin/fmdv_library_build.sh "
                            f"(a bdtools install: bin/bdtools setup-databases fmdv).")
    try:
        idx = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise HTTPException(status_code=500, detail=f"lineages.json unreadable: {e}")
    return {"lib": str(lib), "n_genomes": idx.get("n_genomes"), "tree": idx.get("tree", {}),
            "genomes": [{k: g.get(k) for k in ("safe", "serotype", "lineage", "accession", "year", "isolate")}
                        for g in idx.get("genomes", [])]}


# QC thresholds an FMDV project gets in project.json when the mode is switched
# on (editable there afterwards, like any project's). Rationale, and what the
# 14 November 2026 test set reads as under them, in docs/FMDV_MODE.md: genome
# covered is the first thing to look at for an 8 kb amplicon genome; depth on
# amplicons is normally in the hundreds; a low mapping rate describes a field
# sample (host reads dominate), not the result, so it reviews and never fails.
FMDV_QC_THRESHOLDS: Dict = {
    "genome_coverage": {"pass_min": 90.0, "review_min": 70.0},
    "coverage": {"pass_min": 100.0, "review_min": 20.0},
    "mapping_rate": {"pass_min": 20.0, "review_min": None},
    "contamination_review": True,
}


class FmdvModePayload(BaseModel):
    mode: Optional[str] = None             # "fmdv" to switch on, "" to switch off
    scope: Optional[str] = None            # Step 1 scope, stored as project.json fmdv_scope
    step2_reference: Optional[str] = None  # comparison reference, stored as project.json reference


@app.get("/api/projects/{project}/fmdv")
def fmdv_project_get(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    mode = _project_mode(project_dir)
    chosen: Dict[str, Dict] = {}
    step1 = project_dir / "step1"
    # The page asks this of every project it opens, FMDV or not, so it must
    # cost nothing where there is nothing to find (step1_index.json_records).
    records = step1_index.json_records(step1, ("fmdv_reference.json", "fmdv_vp1_type.json"))
    for sample, docs in sorted(records.items()):
        d = docs.get("fmdv_reference.json")
        if d is None:
            continue
        c = d.get("chosen") or {}
        chosen[sample] = {"safe": c.get("safe"), "serotype": c.get("serotype"),
                          "lineage": c.get("lineage"), "f_match": d.get("f_match"),
                          "distant": bool(d.get("distant")), "scope": d.get("scope"),
                          "identity": d.get("identity"), "mixed": bool(d.get("mixed")),
                          "serotype_share": d.get("serotype_share")}
    # Two different references in an FMDV project: the Step 1 SCOPE that
    # bounds the per-sample choice (fmdv_scope) and the reference a Step 2
    # comparison is made on (vsnp_gui's ordinary `reference`). Both reported.
    typing: Dict[str, Dict] = {}
    for sample, docs in sorted(records.items()):
        tj = docs.get("fmdv_vp1_type.json")
        if tj is None:
            continue
        best = tj.get("best") or {}
        typed_by = tj.get("typed_by") or {}
        typing[sample] = {
            "status": tj.get("status"), "serotype": tj.get("serotype"), "topotype": tj.get("topotype"),
            "lineage": tj.get("lineage"), "identity": tj.get("identity"), "coverage": tj.get("coverage"),
            "lineage_identity": tj.get("lineage_identity"), "agreement": tj.get("agreement"),
            "vp1_called_percent": tj.get("vp1_called_percent"), "note": tj.get("note"),
            "nearest": {k: best.get(k) for k in ("accession", "isolate", "country", "year", "identity", "source")},
            "typed_by": {k: typed_by.get(k) for k in ("accession", "isolate", "country", "year", "identity")} if typed_by else None,
        }
    imports: Dict[str, Dict] = {}
    for sample, (_name, d) in seq_import.import_records(step1).items():
        if not d:  # unreadable
            continue
        imports[sample] = {"kind": d.get("kind"), "source": d.get("source"), "class": d.get("class"),
                           "reads": d.get("reads") or "none",
                           "serotype": (d.get("metadata") or {}).get("serotype"), "imported": d.get("imported")}
    tree_env = _fmdv_tree_env()  # once: it looks for the tools along the whole PATH
    return {"mode": mode,
            "scope": (_project_fmdv_scope(project_dir) or "FMDV") if mode == "fmdv" else "",
            "step2_reference": _project_reference(project_dir) if mode == "fmdv" else "",
            "lib": str(_fmdv_lib(cfg)), "chosen": chosen, "vp1_typing": typing,
            # Sequences imported without reads, and the project's own VP1
            # context records per serotype (app.seq_import).
            "imports": imports, "project_context": seq_import.project_context_counts(project_dir),
            "vp1_typing_ready": bool(shutil.which("blastn") or tree_env["env_bin"] and Path(tree_env["env_bin"], "blastn").exists()),
            # Whether the VP1 tree button has its tools (mafft plus a builder).
            "vp1_tree": {k: v for k, v in tree_env.items() if k in ("ready", "tree_tool", "env_bin")},
            # The thresholds this project's verdicts actually use (defaults <
            # user config < project.json), so the criteria widget can show them.
            "qc_thresholds": _resolve_qc_thresholds(cfg, project_dir)}


def _fmdv_tree_env() -> Dict[str, Any]:
    """Where mafft and a tree builder live for the VP1 tree.

    The fork's own conda env (conda_setup/fmdv_environment.yml, name fmdv_gui)
    carries mafft and iqtree; raxmlHPC ships with the vsnp3 env this backend
    runs in. The job's PATH is that env's bin, then this interpreter's bin,
    then the inherited PATH; bin/fmdv_vp1_tree.py takes raxmlHPC, iqtree or
    FastTree from it in that order. FMDV_GUI_TREE_ENV names the env outright."""
    candidates: List[Path] = []
    want = os.environ.get("FMDV_GUI_TREE_ENV", "").strip()
    if want:
        candidates.append(Path(want))
    bases: List[Path] = []
    conda_exe = os.environ.get("CONDA_EXE", "").strip()
    if conda_exe:
        bases.append(Path(conda_exe).parent.parent)
    bases += [Path.home() / b for b in ("miniforge3", "miniconda3", "anaconda3", "mambaforge")]
    candidates += [b / "envs" / "fmdv_gui" for b in bases]
    env_bin = next((c / "bin" for c in candidates if (c / "bin" / "mafft").exists()), None)
    dirs = ([str(env_bin)] if env_bin else []) + [str(Path(sys.executable).parent)]
    path = os.pathsep.join(dirs + [os.environ.get("PATH", "")])

    def which(*names: str) -> str:
        for n in names:
            w = shutil.which(n, path=path)
            if w:
                return w
        return ""

    mafft = which("mafft")
    tree_tool = which("raxmlHPC-PTHREADS-AVX2", "raxmlHPC-PTHREADS", "raxmlHPC", "iqtree2", "iqtree", "FastTree", "fasttree")
    return {"path": path, "env_bin": str(env_bin) if env_bin else "", "mafft": mafft,
            "tree_tool": Path(tree_tool).name if tree_tool else "", "ready": bool(mafft and tree_tool)}


# How bin/fmdv_vp1_tree.py runs RAxML in each mode, and the bootstrap count a
# mode runs when the request names none. The script holds the same two tables
# (TREE_MODES, DEFAULT_BOOTSTRAPS); test_fmdv_vp1_tree_mode.py keeps them equal.
# "fast" is the rapid bootstrap under the CAT approximation (-f a -m GTRCAT),
# RAxML's own recommended mode for large alignments; "thorough" is the same
# run under GTRGAMMA. On a 230-leaf VP1 alignment on a 128-thread server the
# thorough tree with 100 bootstraps took 151 s against 70 s for the fast tree
# with 50 and 29 s with 20; the slower demonstration site is about 4.6 times
# slower on the same alignments.
_VP1_TREE_MODELS: Dict[str, str] = {"fast": "GTRCAT", "thorough": "GTRGAMMA"}
_VP1_TREE_BOOTSTRAPS: Dict[str, int] = {"fast": 50, "thorough": 100}
_VP1_TREE_MAX_BOOTSTRAPS = 1000
# RAxML threads for one tree: half the machine's cores, two at the least (the
# PTHREADS binary refuses one) and this many at the most. A VP1 alignment is
# about 900 columns, and RAxML's manual asks for one thread per 500 or so
# alignment patterns, so past this more threads add synchronisation and no
# speed: the fast tree of the 230-leaf alignment above took 123 s with 2
# threads, 87 s with 4, 70 s with 8 and 132 s with 16. A tree on a shared
# server also should not take every core. The same rule as the QC scan's
# worker pool (app.qc_scan), which halves the cores.
_VP1_TREE_MAX_THREADS = 8


class FmdvVp1TreeRequest(BaseModel):
    serotype: Optional[str] = None   # one serotype, or empty for every sample with VP1
    mode: Literal["fast", "thorough"] = "fast"   # fast: GTRCAT rapid bootstrap; thorough: GTRGAMMA
    bootstraps: Optional[int] = None  # None: the mode's default (fast 50, thorough 100); 0 for a best tree only
    min_called: float = 50.0         # skip samples with less of VP1 called


def _vp1_tree_threads(cores: Optional[int] = None, budget: Optional[int] = None) -> int:
    """How many threads RAxML gets for a VP1 tree on this machine.

    Half the cores, between 2 and _VP1_TREE_MAX_THREADS. Inside a core budget
    the launcher gave (BDTOOLS_SESSION_CORES) the budget itself is the
    ceiling: os.cpu_count() is the whole node, and eight threads inside a
    four-core allocation make the build slower, not faster."""
    if cores is None:
        cores = os.cpu_count() or 1
    if budget is None:
        try:
            budget = int(os.environ.get("BDTOOLS_SESSION_CORES", "") or 0)
        except ValueError:
            budget = 0
    threads = max(2, min(_VP1_TREE_MAX_THREADS, cores // 2))
    if budget and budget > 0:
        threads = min(threads, max(2, budget))
    return threads


def _vp1_tree_bootstraps(payload: FmdvVp1TreeRequest) -> int:
    """The bootstrap count a request asks for: the mode's default when it
    names none, otherwise its own count between 0 and _VP1_TREE_MAX_BOOTSTRAPS."""
    if payload.bootstraps is None:
        return _VP1_TREE_BOOTSTRAPS[payload.mode]
    return max(0, min(_VP1_TREE_MAX_BOOTSTRAPS, int(payload.bootstraps)))


def _vp1_tree_script_args(payload: FmdvVp1TreeRequest, threads: int, min_called: float) -> List[str]:
    """The arguments after --project and --lib that the request adds to
    bin/fmdv_vp1_tree.py."""
    args = ["--threads", str(threads), "--mode", payload.mode,
            "--bootstraps", str(_vp1_tree_bootstraps(payload)), "--min-called", f"{min_called:g}"]
    sero = (payload.serotype or "").strip().upper()
    if sero:
        args += ["--serotype", sero]
    return args


class FmdvVp1TypeRequest(BaseModel):
    force: bool = True               # retype samples that already have a result


@app.post("/api/projects/{project}/fmdv/vp1_type")
def fmdv_vp1_type(project: str, payload: FmdvVp1TypeRequest):
    """Type every sample's VP1 consensus (bin/fmdv_vp1_type.py --project) as
    a background job: the way to type samples run before typing existed,
    or after the context sets change. Step 1 types each new sample itself."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    if _project_mode(project_dir) != "fmdv":
        raise HTTPException(status_code=400, detail="Not an FMDV project")
    env = _fmdv_tree_env()
    path_parts = [env["env_bin"]] if env.get("env_bin") else []
    path_parts += [str(Path(sys.executable).parent), os.environ.get("PATH", "")]
    script = str(Path(__file__).resolve().parent.parent.parent / "bin" / "fmdv_vp1_type.py")
    command = " ".join(shlex.quote(p) for p in [
        sys.executable, "-u", script, "--project", str(project_dir), "--lib", str(_fmdv_lib(cfg)),
        "--project-context", str(project_dir / "fmdv_context"),
        "--threads", "8"] + (["--force"] if payload.force else []))
    command = "PATH=" + shlex.quote(":".join(p for p in path_parts if p)) + " " + command
    job_id = job_manager.start_job(name=f"fmdv_vp1_type:{project}", command=command,
                                   cwd=Path(__file__).resolve().parent.parent)
    return {"job_id": job_id}


@app.post("/api/projects/{project}/fmdv/vp1_tree")
def fmdv_vp1_tree(project: str, payload: FmdvVp1TreeRequest):
    """Build the VP1 tree (bin/fmdv_vp1_tree.py) as a background job. The
    tree lands under step2/<stamp>_VP1-tree[-SEROTYPE]/ where the Step 2
    Results list and tree viewer pick it up."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    if _project_mode(project_dir) != "fmdv":
        raise HTTPException(status_code=400, detail="Not an FMDV project")
    env = _fmdv_tree_env()
    if not env["ready"]:
        missing = [n for n, v in (("mafft", env["mafft"]), ("a tree builder (raxmlHPC, iqtree or FastTree)", env["tree_tool"])) if not v]
        raise HTTPException(status_code=400, detail=(
            "VP1 tree: " + " and ".join(missing) + " not found. Create the fmdv_gui conda env from "
            "conda_setup/fmdv_environment.yml, or point FMDV_GUI_TREE_ENV at an env that has them."))
    sero = (payload.serotype or "").strip().upper()
    if sero and not re.fullmatch(r"[A-Z0-9]+", sero):
        raise HTTPException(status_code=400, detail="serotype must be letters and digits, e.g. SAT1")
    min_called = max(0.0, min(100.0, float(payload.min_called)))
    usable = 0
    for p in (project_dir / "step1").glob("*/fmdv_consensus.json"):
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        ref = str(d.get("reference") or "")
        # An imported sequence states its serotype; a reads sample's is in
        # its reference name.
        sample_sero = (str(d.get("serotype") or "") or ref.split("-", 1)[0].split("_", 1)[0]).upper()
        if sero and sample_sero != sero:
            continue
        called = float(d.get("vp1_called_percent") or 0.0)
        if called < min_called:
            # The tree falls back to the VP1 that typing built from the reads
            # when the reference-anchored consensus is the thinner of the two
            # (fmdv_vp1_tree.collect_samples), so this check has to as well —
            # otherwise the run is refused for samples the tree would include.
            try:
                typed = json.loads((p.parent / "fmdv_vp1_type.json").read_text())
                if str(typed.get("vp1_source") or "") == "reads":
                    called = float(typed.get("vp1_called_percent") or 0.0)
            except (OSError, ValueError):
                pass
        if called >= min_called:
            usable += 1
    if not usable:
        raise HTTPException(status_code=400, detail=(
            f"No {sero + ' ' if sero else ''}sample has {min_called:g}% or more of VP1 called, "
            "from its consensus or from its own reads. "
            "Run Step 1 first; samples with little VP1 coverage are left out of the tree."))
    script = Path(__file__).resolve().parent.parent.parent / "bin" / "fmdv_vp1_tree.py"
    (project_dir / "step2").mkdir(parents=True, exist_ok=True)
    threads = _vp1_tree_threads()
    parts = [sys.executable, "-u", str(script), "--project", str(project_dir), "--lib", str(_fmdv_lib(cfg))]
    parts += _vp1_tree_script_args(payload, threads, min_called)
    command = " ".join(shlex.quote(part) for part in parts)
    job_id = job_manager.start_job(name="fmdv_vp1_tree", command=command,
                                   cwd=Path(__file__).resolve().parent.parent, env={"PATH": env["path"]})
    return {"job_id": job_id, "serotype": sero, "samples": usable, "tree_tool": env["tree_tool"],
            "mode": payload.mode, "model": _VP1_TREE_MODELS[payload.mode],
            "bootstraps": _vp1_tree_bootstraps(payload), "threads": threads}


@app.get("/api/projects/{project}/fmdv/vp1_tree/progress")
def fmdv_vp1_tree_progress(project: str, run_id: str = ""):
    """Where a VP1 tree build has got to (app.fmdv_tree_progress): aligning,
    bootstrap k of n, the tree search, finishing. For the named run, or the
    newest VP1 tree folder of the project. Read from the files the build
    writes, so it answers after a reload and after a backend restart."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    step2 = project_dir / "step2"
    if run_id:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9-]{8}_VP1-tree(-[A-Za-z0-9]+)?", run_id):
            raise HTTPException(status_code=400, detail="Not a VP1 tree run")
        run_dir = step2 / run_id
    else:
        try:
            found = sorted(p for p in step2.iterdir() if p.is_dir() and "_VP1-tree" in p.name)
        except OSError:
            found = []
        if not found:
            raise HTTPException(status_code=404, detail="No VP1 tree has been started in this project")
        run_dir = found[-1]
    if not run_dir.is_dir():
        raise HTTPException(status_code=404, detail="No such VP1 tree run")
    out = fmdv_tree_progress.progress(run_dir)
    out["state"] = _vp1_tree_run_state(run_dir, run_dir.name) or ("done" if out["stage"] == "done" else "")
    return out


@app.post("/api/projects/{project}/fmdv")
def fmdv_project_set(project: str, payload: FmdvModePayload):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    updates: Dict = {}
    if payload.mode is not None:
        m = (payload.mode or "").strip().lower()
        if m not in ("", "fmdv"):
            raise HTTPException(status_code=400, detail="mode must be 'fmdv' or empty")
        updates["mode"] = m
        if m == "fmdv":
            updates["qc_thresholds"] = FMDV_QC_THRESHOLDS
        elif _project_mode(project_dir) == "fmdv":
            updates["qc_thresholds"] = None   # back to the user's defaults
    if payload.scope is not None:
        # Before the project's scope changes: write down which choice the
        # results already on disk belong to, or they would be labelled with
        # the new one and the next Run would delete them as its own
        # (app.step1_sets.pin_live).
        if _project_mode(project_dir) == "fmdv":
            step1_sets.pin_live(project_dir)
        updates["fmdv_scope"] = _require_fmdv_scope(payload.scope)
    if payload.step2_reference is not None:
        # The comparison reference: one of the lineage references samples were
        # actually mapped to (a safe name in the library). Stored under the
        # ordinary `reference` key so Build filters and Run vetoes on it.
        r = _require_ref_token(payload.step2_reference, "step2_reference") if payload.step2_reference.strip() else ""
        if r and not _fmdv_is_lib_reference(cfg, r):
            raise HTTPException(status_code=400, detail=f"{r} is not a genome in the FMDV reference library")
        updates["reference"] = r
    if updates:
        update_project_meta(project_dir, updates)
    return fmdv_project_get(project)


class Step1SetPayload(BaseModel):
    key: str


def _step1_sets_guard(step1_dir: Path) -> None:
    """Refuse to move results about while Step 1 is working on them."""
    if _grab_running(step1_dir):
        raise HTTPException(status_code=409, detail=(
            "A Grab is still staging FASTQs into Step 1. Wait for it to finish, "
            "then switch."))
    job_id_path = step1_dir / ".step1_job_id"
    if job_id_path.exists():
        try:
            job_id = job_id_path.read_text(encoding="utf-8").strip()
        except OSError:
            job_id = ""
        if job_id:
            job = job_manager.get_job(job_id)
            if job and job.get("status") == "running":
                raise HTTPException(status_code=409, detail=(
                    "Step 1 is running. Wait for it to finish before switching "
                    "to another reference choice."))
    if _wrapper_process_alive(step1_dir / "run_step1.sh"):
        raise HTTPException(status_code=409, detail=(
            "Step 1 is running. Wait for it to finish before switching to "
            "another reference choice."))


def _step1_sets_dirs(project: str) -> tuple:
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    return project_dir, project_dir / "step1"


@app.get("/api/projects/{project}/step1/sets")
def step1_sets_list(project: str):
    """The reference choices this project holds Step 1 results for.

    Only FMDV mode has them: an ordinary vSNP project runs on the one reference
    its project was made with, so it always answers with an empty list and the
    Step 1 Results panel shows no picker at all.
    """
    project_dir, step1_dir = _step1_sets_dirs(project)
    if _project_mode(project_dir) != "fmdv" or not step1_dir.is_dir():
        return {"live": "", "live_scope": "", "sets": []}
    return step1_sets.list_sets(project_dir, step1_dir)


@app.post("/api/projects/{project}/step1/sets/select")
def step1_sets_select(project: str, payload: Step1SetPayload):
    """Show another reference choice's Step 1 results. Nothing is re-run.

    The results of the choice on screen are put away under their own name and
    the chosen one is brought back, which is a rename of finished files. The
    project's scope follows the choice, so the Step 1 panel above agrees with
    the results below.
    """
    project_dir, step1_dir = _step1_sets_dirs(project)
    if _project_mode(project_dir) != "fmdv":
        raise HTTPException(status_code=400, detail=(
            "Reference-choice sets belong to FMDV mode."))
    key = (payload.key or "").strip()
    state = step1_sets.list_sets(project_dir, step1_dir)
    row = next((r for r in state["sets"] if r["key"] == key), None)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No Step 1 results kept under {key!r}")
    _step1_sets_guard(step1_dir)
    scope = _require_fmdv_scope(row.get("scope") or "FMDV")
    with _STEP1_DISPATCH_LOCK:
        step1_sets.switch(project_dir, step1_dir, key, scope)
    update_project_meta(project_dir, {
        "fmdv_scope": scope,
        "display_name": (f"{project}_FMDV" if scope == "FMDV"
                         else f"{project}_{scope.replace('/', '-')}"),
    })
    _forget_step1_caches(step1_dir)
    return step1_sets.list_sets(project_dir, step1_dir)


@app.post("/api/projects/{project}/step1/sets/delete")
def step1_sets_delete(project: str, payload: Step1SetPayload):
    """Throw away one reference choice's kept results (never the one on screen).

    Each set is a full set of alignments, so a project that has tried several
    references carries several copies of every BAM. This is how that space is
    given back.
    """
    project_dir, step1_dir = _step1_sets_dirs(project)
    key = (payload.key or "").strip()
    _step1_sets_guard(step1_dir)
    if not step1_sets.delete_set(project_dir, key):
        raise HTTPException(status_code=400, detail=(
            "That is the reference choice now on screen, or it keeps no results. "
            "Switch to another choice first."))
    return step1_sets.list_sets(project_dir, step1_dir)


@app.post("/api/projects/{project}/step1/run")
def step1_run(project: str, payload: Step1Request):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    step1_dir = project_dir / "step1"
    # Hold the dispatch lock across the whole check→claim so a simultaneous
    # double-click serializes: the first request claims .step1_job_id and starts
    # the job; the second then sees it "running" and gets a 409 (below).
    with _STEP1_DISPATCH_LOCK:
        return _step1_dispatch(project, payload, cfg, project_dir, step1_dir)


def _dispatch_trim_phase(
    project: str, payload: Step1Request, cfg: Dict[str, Any],
    project_dir: Path, step1_dir: Path, samples: List[str], trim_mb: int,
) -> Dict[str, Any]:
    """Start the trim job and hand the batch off to its completion callback.

    Claims .step1_job_id so the concurrency guards treat the trim as the run it
    is the front half of — a second Run click gets the same 409 it would get
    mid-batch, and a Grab is refused for the duration."""
    samples_file = step1_dir / ".step1_trim_samples"
    samples_file.write_text("\n".join(samples) + "\n", encoding="utf-8")
    backend_root = Path(__file__).resolve().parent.parent
    command = " ".join(shlex.quote(part) for part in [
        sys.executable, "-u", "-m", "app.step1_staging",
        "--trim-samples",
        "--step1", str(step1_dir),
        "--samples-file", str(samples_file),
        "--trim-mb", str(trim_mb),
    ])

    def _run_after_trim(jid, exit_code, started_at, finished_at):
        # Fires in the job thread, outside JobManager's lock and inside its
        # try/except, so a failure here is logged and never masks the trim's
        # own result. A cancelled or failed trim does NOT start the batch: the
        # samples are in an unknown half-trimmed state and the user asked for
        # it to stop.
        if exit_code != 0:
            logger.warning(
                "step1 trim job %s exited %s — batch not started", jid, exit_code)
            return
        follow_up = Step1Request(
            reference=payload.reference,
            debug=payload.debug,
            assemble_unmap=payload.assemble_unmap,
            nanopore=payload.nanopore,
            force_rerun=payload.force_rerun,
            trim=False,   # already done; without this it would re-plan forever
        )
        with _STEP1_DISPATCH_LOCK:
            try:
                _step1_dispatch(project, follow_up, cfg, project_dir, step1_dir)
            except HTTPException as exc:
                logger.warning(
                    "step1 batch after trim was refused: %s", exc.detail)

    job_id = job_manager.start_job(
        name=f"step1_trim:{project}",
        command=command,
        cwd=backend_root,
        finalize_callback=_run_after_trim,
    )
    (step1_dir / ".step1_job_id").write_text(job_id, encoding="utf-8")
    return {
        "job_id": job_id,
        # The GUI follows this job's log, then re-points at the batch when
        # /step1/status starts reporting a different job id.
        "phase": "trim",
        "dispatched": len(samples),
        "skipped_samples": [],
        "provenance_warning": "",
    }


def _step1_dispatch(
    project: str, payload: Step1Request, cfg: Dict[str, Any],
    project_dir: Path, step1_dir: Path,
):
    # A Grab in flight is still writing (and, when trimming, still creating)
    # the very sample dirs this batch would align from. Starting now would
    # align a half-written FASTQ, so refuse until staging is done.
    if _grab_running(step1_dir):
        raise HTTPException(
            status_code=409,
            detail=(
                "A Grab is still staging FASTQs into Step 1. Wait for it to "
                "finish before running the batch."
            ),
        )
    # Refuse to spawn a second batch while a prior step1 job is still
    # running — concurrent batches share the same per-sample dirs and race
    # over the SAM / log / .provenance/exit_code files, producing the
    # FileNotFoundError-on-temp_fastq_seqkit_stats.txt class of failures
    # we hit on the M. sciuri panel. 409 is the right shape; the frontend
    # surfaces it via the same setSraStatus-style error handler.
    prior_job_id_path = step1_dir / ".step1_job_id"
    if prior_job_id_path.exists():
        try:
            prior_id = prior_job_id_path.read_text(encoding="utf-8").strip()
        except OSError:
            prior_id = ""
        if prior_id:
            prior_job = job_manager.get_job(prior_id)
            if prior_job and prior_job.get("status") == "running":
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Step 1 is already running (job {prior_id}). "
                        "Wait for it to finish before clicking Run again."
                    ),
                )
    script_path = step1_dir / "run_step1.sh"

    # Concurrency guard: reject duplicate runs so parallel wrappers don't
    # trample each other's output directories (the wrapper's per-sample
    # cleanup deletes alignment_* on entry, which corrupts any in-flight run).
    job_id_path = step1_dir / ".step1_job_id"
    if job_id_path.exists():
        existing_id = job_id_path.read_text(encoding="utf-8").strip()
        if existing_id:
            existing_job = job_manager.get_job(existing_id)
            if existing_job and existing_job.get("status") == "running":
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Step 1 is already running for this project (job {existing_id}). "
                        "Wait for it to finish before starting a new run."
                    ),
                )
    if script_path.exists() and _wrapper_process_alive(script_path):
        raise HTTPException(
            status_code=409,
            detail=(
                "Step 1 is already running for this project "
                "(a previous wrapper process is still active). "
                "Wait for it to finish before starting a new run."
            ),
        )

    trim_mb = 0
    if payload.trim:
        try:
            trim_mb = int(payload.trim_mb or 0)
        except (TypeError, ValueError):
            trim_mb = 0
        if not _MIN_TRIM_MB <= trim_mb <= _MAX_TRIM_MB:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Trim size must be between {_MIN_TRIM_MB} and "
                    f"{_MAX_TRIM_MB} MB (got {payload.trim_mb!r})."
                ),
            )

    debug_flag = "--debug" if payload.debug else ""
    assemble_unmap_flag = "-assemble_unmap" if payload.assemble_unmap else ""
    nanopore_flag = "--nanopore" if payload.nanopore else ""
    fmdv_mode = _project_mode(project_dir) == "fmdv"
    fmdv_choose_lines: List[str] = []
    if fmdv_mode:
        # The project-level reference token becomes a SCOPE that bounds the
        # per-sample choice; the folder itself is decided inside the batch,
        # one sample at a time, and passed as -t there (see fmdv_choose_lines).
        fmdv_scope = _require_fmdv_scope(payload.fmdv_scope or _project_fmdv_scope(project_dir))
        fmdv_lib = str(fmdv_reflib(cfg))
        # Nothing can be aligned without the library: every sample's reference
        # is chosen out of it. Before this the batch started anyway and each
        # sample died inside the chooser on the missing lineages.json, so a run
        # of thirteen samples came back as thirteen red Error rows with a
        # Python traceback behind each one and nothing saying what to do
        # (SciComp, 18 December 2026). Refuse the whole run instead, once, in
        # the words the Sequences import already uses for the same cause.
        if not (Path(fmdv_lib) / "lineages.json").is_file():
            own = str(cfg.get("fmdv_reflib") or "").strip()
            searched = [own] if own else [str(p) for p in fmdv_reflib_candidates()]
            raise HTTPException(status_code=400, detail=(
                "Nothing was run: the FMDV reference library has not been built on this "
                "install, and foot-and-mouth disease mode matches every sample against it. "
                "This is the install, not these samples. Looked in: "
                + "; ".join(searched)
                + ". Build it once (about five minutes, it needs the internet), then press "
                "Run again: `bin/bdtools setup-databases fmdv` on your own computer, or "
                "`bin/bdtools setup-databases fmdv --shared` on a shared install, which a "
                "site administrator runs. If it was already built, run the same command "
                "again — it takes seconds and says whether this program can see it."))
        chooser = str(Path(__file__).resolve().parent.parent.parent / "bin" / "fmdv_choose_reference.py")
        clipper = str(Path(__file__).resolve().parent.parent.parent / "bin" / "fmdv_clip_primers.py")
        # The primer set: project.json fmdv_primers (a file name under
        # <lib>/primers/, or "none"), else the library's default.fasta or
        # its only set, else "" and reads go to vsnp3 unclipped.
        fmdv_primers = _fmdv_primer_set(Path(fmdv_lib), project_dir)
        ref_arg = ""
        payload.reference = None
        # Results belong to the reference choice that made them. If this run
        # uses a different scope from the results now on disk, the old ones are
        # put away under their own name first (app.step1_sets) and whatever was
        # kept for THIS scope is brought back, so the batch's per-sample
        # cleanup deletes only this choice's own earlier run. Nothing is lost,
        # and Step 1 Results can be switched between the two without running
        # anything again.
        _step1_set_change = step1_sets.ensure_scope_live(project_dir, step1_dir, fmdv_scope)
        if _step1_set_change.get("switched"):
            _forget_step1_caches(step1_dir)
        update_project_meta(project_dir, {"fmdv_scope": fmdv_scope,
                                          "display_name": (f"{project}_FMDV" if fmdv_scope == "FMDV"
                                                           else f"{project}_{fmdv_scope.replace('/', '-')}")})
        consensus_py = str(Path(__file__).resolve().parent.parent.parent / "bin" / "fmdv_consensus.py")
        # After vsnp3_step1.py returns 0: the reference-anchored consensus and
        # its VP1 slice, written beside the alignment. Never fails the sample.
        typer_py = str(Path(__file__).resolve().parent.parent.parent / "bin" / "fmdv_vp1_type.py")
        report_py = str(Path(__file__).resolve().parent.parent.parent / "bin" / "fmdv_sample_report.py")
        run_report_py = str(Path(__file__).resolve().parent.parent.parent / "bin" / "fmdv_run_report.py")
        fmdv_run_report_line = (
            "python3 " + shlex.quote(run_report_py) + " --project " + shlex.quote(str(project_dir))
            + " --lib " + shlex.quote(fmdv_lib) + " >>\"$OVERALL_LOG\" 2>&1 || echo \"FMDV: run report failed\" >> \"$OVERALL_LOG\""
        )
        fmdv_consensus_line = (
            "    python3 " + shlex.quote(consensus_py) + " --sample-dir \"$(pwd)\" --lib " + shlex.quote(fmdv_lib)
            + " >>\"$LOG\" 2>&1 || echo \"FMDV: consensus failed for $d\" | tee -a \"$LOG\""
            # VP1 typing (blastn of the VP1 consensus against the GenBank
            # VP1 sets): the serotype, topotype and lineage name. Needs
            # BLAST+; without it the sample is left untyped, not failed.
            + "\n    python3 " + shlex.quote(typer_py) + " --sample-dir \"$(pwd)\" --lib " + shlex.quote(fmdv_lib)
            + " --project-context " + shlex.quote(str(project_dir / "fmdv_context"))
            + " >>\"$LOG\" 2>&1 || echo \"FMDV: VP1 typing failed for $d\" | tee -a \"$LOG\""
            # The sample's report (HTML and PDF): the call, QC, neighbourhood
            # and sequences. Rewritten when a VP1 tree includes the sample.
            + "\n    python3 " + shlex.quote(report_py) + " --sample-dir \"$(pwd)\" --lib " + shlex.quote(fmdv_lib)
            + " >>\"$LOG\" 2>&1 || echo \"FMDV: report failed for $d\" | tee -a \"$LOG\""
        )
        fmdv_choose_lines = [
            "  REF_DIR=$(python3 " + shlex.quote(chooser) + " --reads \"$R1\" ${R2:+\"$R2\"}"
            + " --lib " + shlex.quote(fmdv_lib) + " --scope " + shlex.quote(fmdv_scope)
            + " --sample-dir \"$(pwd)\" 2>>\"$LOG\")",
            "  if [ -z \"$REF_DIR\" ] || [ ! -d \"$REF_DIR\" ]; then",
            "    echo \"FMDV: no reference could be chosen for $d (see fmdv_reference.json)\" | tee -a \"$LOG\"",
            # A terminal sentinel, so the Samples list says what happened
            # instead of "interrupted" (_step1_status_reason reads the
            # chooser's JSON for the figures). The code is the chooser's own
            # exit status for this case, and _step1_no_reference keys on it:
            # the sample is dispatched again by a plain Run, since the retry
            # costs seconds and is what one wants after adding a library genome.
            f"    echo {_STEP1_NO_REFERENCE_EXIT} > .provenance/exit_code",
            "    date -u +%s.%N > .provenance/finished_at",
            "    touch . 2>/dev/null || true",
            "    cd ..",
            "    return 0",
            "  fi",
            "  echo \"FMDV reference: $REF_DIR\" | tee -a \"$LOG\"",
            # Amplicon primers, clipped from the reads before vsnp3 (after
            # NanoFMDV): the BED is found on the chosen reference. Only when
            # the library carries a primer set; unmapped reads drop out here.
            #
            # These lines run BEFORE the vsnp3 command is assembled (see the
            # RUN_ARGS note below), because R1 is replaced here. They used to
            # come after it, so the clipped file was written, recorded in
            # fmdv_clip.json as what the sample ran on, and never read: vsnp3
            # had already been given the unclipped reads.
            #
            # Long single-file reads only. The clipper aligns with minimap2's
            # map-ont preset and takes one file, so a paired sample would come
            # back with a filtered R1 beside an untouched R2, and short reads
            # are not what the scheme's amplicons are. Anything else goes to
            # vsnp3 as it is, the log says so, and a clip record left by an
            # earlier run is removed so no report claims a clip that this run
            # did not use.
            "  FMDV_PRIMERS=" + shlex.quote(fmdv_primers),
            "  if [ -n \"$FMDV_PRIMERS\" ] && [ -f \"$FMDV_PRIMERS\" ] && [ -n \"$NP\" ] && [ -z \"$R2\" ]; then",
            "    CLIPPED=$(python3 " + shlex.quote(clipper) + " --reads \"$R1\" --ref-dir \"$REF_DIR\""
            + " --primers \"$FMDV_PRIMERS\" --sample-dir \"$(pwd)\" 2>>\"$LOG\")",
            "    if [ -n \"$CLIPPED\" ] && [ -s \"$CLIPPED\" ]; then R1=\"$CLIPPED\"; echo \"FMDV primers clipped; vSNP3 reads: $CLIPPED\" | tee -a \"$LOG\";",
            "    else rm -f fmdv_clip.json; echo \"FMDV: primer clipping failed for $d, running on unclipped reads\" | tee -a \"$LOG\"; fi",
            "  elif [ -n \"$FMDV_PRIMERS\" ] && [ -f \"$FMDV_PRIMERS\" ]; then",
            "    rm -f fmdv_clip.json",
            "    echo \"FMDV: primers are clipped from long single-file reads only; these reads go to vSNP3 as they are\" | tee -a \"$LOG\"",
            "  fi",
        ]
    else:
        fmdv_run_report_line = ":"
        # Auto-populate reference from project.json if not supplied in payload
        if not payload.reference:
            payload.reference = _project_reference(project_dir)
        # Validated even when it came from project.json rather than the request: on a
        # shared project that file is writable by every member, so it is untrusted
        # input too. Quoted as well as validated — the value lands inside a bash
        # string that is later re-parsed.
        payload.reference = _require_ref_token(payload.reference, "reference")
        # vsnp3 is handed the reference FOLDER, resolved from this app's reference
        # locations, never a name for it to look up in its own install's list (see
        # _vsnp3_reference_arg). Auto-detect has no folder to hand over; vsnp3
        # does that itself from its install (_auto_detect_preflight).
        ref_arg = (_vsnp3_reference_arg(cfg, payload.reference) if payload.reference
                   else _auto_detect_preflight(cfg))
    if payload.reference:
        update_project_meta(project_dir, {
            "reference": payload.reference,
            "display_name": f"{project}_{payload.reference}"
        })
    max_parallel = cfg.get("step1_max_parallel", 1) or 1
    try:
        max_parallel = max(1, int(max_parallel))
    except (TypeError, ValueError):
        max_parallel = 1

    # Decide which sample dirs to actually run BEFORE writing the batch script,
    # so the script iterates only the valid samples. This keeps a stale dir
    # (e.g. one whose download source was deleted, leaving broken symlinks)
    # from being run and failing the whole batch — those are surfaced to the
    # user as `skipped_samples` instead.
    samples, skipped_samples = _step1_dispatch_plan(
        step1_dir,
        min_bytes=int(cfg.get("step1_min_fastq_bytes", _T46_JUNK_FASTQ_BYTES) or _T46_JUNK_FASTQ_BYTES),
        force_rerun=bool(getattr(payload, "force_rerun", False)),
    )
    # Trim first, in a job of its own, and dispatch the batch from its
    # completion — not as a phase inside the batch wrapper. The run's
    # provenance record has to describe the reads the alignment actually read,
    # and it is written HERE, at dispatch: trimming replaces a sample's FASTQs
    # and renames it, so a record written before the trim would name files that
    # no longer exist at sizes that were never aligned. Doing it first also
    # means everything below sees trimmed samples as plain samples and needs to
    # know nothing about trimming at all.
    if trim_mb:
        plan = step1_staging.plan_trim(step1_dir, samples, trim_mb)
        if any(entry["action"] == "trim" for entry in plan):
            return _dispatch_trim_phase(
                project, payload, cfg, project_dir, step1_dir, samples, trim_mb
            )

    # Trimming, when asked for, has already happened in its own job — the
    # samples reaching here are ordinary samples and the batch knows nothing
    # about it. See _dispatch_trim_phase.
    samples_bash = " ".join(shlex.quote(s) for s in samples)
    # The install Settings chose, by absolute path. A bare "vsnp3_step1.py"
    # is resolved by the job's PATH, which need not be that install, and a
    # user has no way to see or correct the one that won. Step 2 already
    # refuses that fallback.
    step1_exe = shlex.quote(str(_require_vsnp3_script(cfg, "vsnp3_step1.py")))
    script_path.write_text(
        "\n".join([
            "#!/bin/bash",
            "set -uo pipefail",
            "FAIL=0",
            f"MAX_PARALLEL={max_parallel}",
            # Durations in this log are written in days, hours, minutes and
            # seconds; the function is defined here rather than called out to
            # python so the script still runs on its own (app.duration).
            *duration.SHELL_HUMAN_DURATION,
            "OVERALL_START=$(date +%s)",
            "OVERALL_LOG=\"step1_run_summary.log\"",
            "echo \"Start: $(date -u +%Y-%m-%dT%H:%M:%SZ)\" >> \"$OVERALL_LOG\"",
            "run_sample() {",
            "  local d=\"$1\"",
            "  if [ ! -d \"$d\" ]; then",
            "    return 0",
            "  fi",
            "  # Skip writer/janitor scaffolding (T-07 _provenance, .git, etc.).",
            "  case \"$d\" in",
            "    _*/|.*/|_*|.*) return 0 ;;",
            "  esac",
            "  echo \"== Running step1 in $d ==\"",
            "  cd \"$d\"",
            "  LOG=run_step1.log",
            "  echo \"== Running step1 in $d ==\" | tee -a \"$LOG\"",
            "  START_TS=$(date +%s)",
            "  echo \"Start: $(date -u +%Y-%m-%dT%H:%M:%SZ)\" | tee -a \"$LOG\"",
            "  if [ \"" + ("1" if payload.debug else "0") + "\" = \"0\" ]; then",
            "    for dir in alignment_*; do",
            "      if [ -d \"$dir\" ]; then",
            "        rm -rf \"$dir\"",
            "      fi",
            "    done",
            "    if [ -d \"unmapped_reads\" ]; then",
            "      rm -rf \"unmapped_reads\"",
            "    fi",
            "    if [ -d \"sourmash\" ]; then",
            "      rm -rf \"sourmash\"",
            "    fi",
            "  fi",
            "  R1=$(ls *_R1*.fastq.gz 2>/dev/null | head -n1 || true)",
            "  R2=$(ls *_R2*.fastq.gz 2>/dev/null | head -n1 || true)",
            "  if [ -z \"$R1\" ]; then R1=$(ls *_1*.fastq.gz 2>/dev/null | head -n1 || true); fi",
            "  if [ -z \"$R2\" ]; then R2=$(ls *_2*.fastq.gz 2>/dev/null | head -n1 || true); fi",
            # No read-tag naming → single-end / long-read: use the lone fastq as
            # R1. vsnp3 accepts -r1 by itself (see dispatch-plan docstring).
            "  if [ -z \"$R1\" ]; then R1=$(ls *.fastq.gz 2>/dev/null | head -n1 || true); fi",
            "  if [ -z \"$R1\" ]; then",
            "    echo \"Missing R1 in $d\" | tee -a \"$LOG\"",
            "    cd ..",
            "    return 0",
            "  fi",
            # Read-type detection. NP starts from the batch-level nanopore
            # override (checkbox); if that's off, auto-detect long reads by the
            # average length of the first ~400 reads and flip on --nanopore when
            # it exceeds 600 bp. This never forces nanopore OFF, so it composes
            # safely with vsnp3's own internal >701 bp auto-detection.
            "  NP=\"" + nanopore_flag + "\"",
            "  if [ -z \"$NP\" ]; then",
            # gzip -dc, not zcat: macOS's zcat looks for <file>.Z, reads nothing,
            # and every ONT sample on a Mac averaged 0 bp and was aligned as short
            # reads unless the Nanopore box was ticked.
            "    AVG=$(gzip -dc \"$R1\" 2>/dev/null | head -n 1600 | awk 'NR%4==2{n++;s+=length($0)} END{if(n>0)printf \"%d\", s/n; else print 0}')",
            "    if [ \"${AVG:-0}\" -gt 600 ]; then",
            "      NP=\"--nanopore\"",
            "      echo \"Auto-detected long reads (avg ${AVG}bp) — using --nanopore\" | tee -a \"$LOG\"",
            "    fi",
            "  fi",
            "  mkdir -p .provenance",
            # Record the read type for the results table: paired (R2 present),
            # ont (nanopore alignment — auto-detected or forced), else single.
            "  if [ -n \"$R2\" ]; then echo paired > .provenance/read_type; elif [ -n \"$NP\" ]; then echo ont > .provenance/read_type; else echo single > .provenance/read_type; fi",
            "  date -u +%s.%N > .provenance/started_at",
            # Build the command as an ARRAY, not a string, and run the array
            # directly. The predecessor built one string and ran it through
            # `eval`, which re-parsed it — so a FASTQ filename containing
            # $(...) or backticks (a file anyone with write access to a shared
            # project could drop in) executed as this user at Run time.
            # A quoted array expansion passes each filename as exactly one
            # argument and never re-parses it.
            #
            # Arrays and "${arr[@]}" are bash 3.2 features, so this stays
            # portable to macOS /bin/bash (3.2.57) — unlike `mapfile`, which is
            # bash 4+. See the `wait -n` note above for why 3.2 matters here.
            #
            # ref_arg/debug_flag/assemble_unmap_flag/$NP are unquoted on purpose:
            # they are server-built option tokens that must word-split into
            # separate argv entries, and each is now validated or a fixed literal.
        ] + fmdv_choose_lines + [
            # After the FMDV lines, never before: they may point R1 at the
            # primer-clipped reads, and the array below is where R1 is read.
            f"  RUN_ARGS=({step1_exe} -r1 \"$R1\")",
            # The sample name is the folder name, not whatever vsnp3 reads off
            # the file before its first underscore.
            "  RUN_ARGS+=(-n \"$(basename \"$d\")\")",
            "  if [ -n \"$R2\" ]; then RUN_ARGS+=(-r2 \"$R2\"); fi",
            # FMDV mode: -t is the per-sample folder the chooser just printed,
            # passed as two quoted array entries. Otherwise ref_arg is the
            # run-wide token resolved above and this line is a no-op.
            ("  RUN_ARGS+=(-t \"$REF_DIR\")" if fmdv_mode else "  :"),
            f"  RUN_ARGS+=({ref_arg} {debug_flag} {assemble_unmap_flag} $NP)",
            "  PROV_TS=$(date '+%Y-%m-%d %H:%M:%S %z')",
            "  PROV_SAMPLE=$(basename \"$d\")",
            "  PROV_CWD=$(pwd)",
            f"  PROV_VSNP3={step1_exe}",
            "  {",
            "    echo \"# ================================================================\"",
            "    echo \"# vsnp_gui - Step 1 (per-sample alignment)\"",
            "    echo \"# run at:      $PROV_TS\"",
            "    echo \"# sample:      $PROV_SAMPLE\"",
            "    echo \"# working dir: $PROV_CWD\"",
            "    echo \"# tool:        $PROV_VSNP3\"",
            "    echo \"# ----------------------------------------------------------------\"",
            "    echo \"# Command executed (copy/paste to reproduce):\"",
            "    printf '%q ' \"${RUN_ARGS[@]}\"; echo \"\"",
            "    echo \"\"",
            "  } >> .provenance/vsnp_gui_step1_run_cmd.txt 2>/dev/null || true",
            "  \"${RUN_ARGS[@]}\" >> \"$LOG\" 2>&1",
            "  STATUS=$?",
            "  echo $STATUS > .provenance/exit_code",
            "  date -u +%s.%N > .provenance/finished_at",
            # The status caches are keyed on the sample directory's mtime
            # (see _STEP1_STATUS_CACHE). A run that succeeds moves it anyway
            # (a new stats workbook); this makes sure a failed re-run that
            # left nothing new behind is noticed too.
            "  touch . 2>/dev/null || true",
            "  if [ \"$STATUS\" -eq 0 ]; then",
            "    END_TS=$(date +%s)",
            "    DURATION=$((END_TS-START_TS))",
            "    echo \"Complete: $(date -u +%Y-%m-%dT%H:%M:%SZ)\" | tee -a \"$LOG\"",
            # Days, hours, minutes, seconds — a sample that ran for 47283s
            # said so and nothing else (app.duration, human_duration).
            "    echo \"Duration: $(human_duration ${DURATION})  (${DURATION} seconds)\" | tee -a \"$LOG\"",
            (fmdv_consensus_line if fmdv_mode else "    :"),
            "  else",
            "    echo \"Error: exit $STATUS\" | tee -a \"$LOG\"",
            "    FAIL=1",
            "  fi",
            "  cd ..",
            "  return $STATUS",
            "}",
            # Rolling worker pool throttled to MAX_PARALLEL. We MUST NOT use
            # `wait -n` here: it only exists in bash 4.3+, and macOS ships bash
            # 3.2 as /bin/bash (what `bash run_step1.sh` resolves to). Under 3.2
            # `wait -n` fails instantly as an invalid option WITHOUT blocking, so
            # the gate is skipped and every sample launches at once — which
            # exhausts RAM/CPU and hard-locks the machine. Instead poll the
            # running-job count (`jobs -r -p`), which is portable to 3.2, and
            # only launch a new sample once a slot frees. The SRA download path
            # already throttles portably via `xargs -P` (see sra.py).
            "pids=()",
            f"SAMPLES=({samples_bash})",
            # Both loops are guarded on the array's LENGTH because macOS ships
            # bash 3.2, where expanding an empty array under `set -u` is an
            # unbound-variable error, not an empty list. A Run that holds every
            # sample out dispatches none, and the batch then died on
            # `"${pids[@]}"` before writing its End line — reported as a failed
            # job with nothing in the log to say why (18 December 2026). On
            # bash 4.4 and later, which is what a Linux site runs, the same
            # batch exits 0, so this never showed there.
            "if [ ${#SAMPLES[@]} -gt 0 ]; then",
            "  for d in \"${SAMPLES[@]}\"; do",
            "    while [ \"$(jobs -r -p | wc -l | tr -d ' ')\" -ge \"$MAX_PARALLEL\" ]; do",
            "      sleep 1",
            "    done",
            "    run_sample \"$d\" &",
            "    pids+=(\"$!\")",
            "  done",
            "fi",
            "if [ ${#pids[@]} -gt 0 ]; then",
            "  for p in \"${pids[@]}\"; do",
            "    wait \"$p\" || FAIL=1",
            "  done",
            "fi",
            "OVERALL_END=$(date +%s)",
            "OVERALL_DURATION=$((OVERALL_END-OVERALL_START))",
            "echo \"End: $(date -u +%Y-%m-%dT%H:%M:%SZ)\" >> \"$OVERALL_LOG\"",
            "echo \"Duration: $(human_duration ${OVERALL_DURATION})  (${OVERALL_DURATION} seconds)\" >> \"$OVERALL_LOG\"",
            # FMDV mode: the run report for the outbreak team, once every
            # sample has its call. Never changes the batch's exit code.
            (fmdv_run_report_line if fmdv_mode else ":"),
            "exit $FAIL",
        ]),
        encoding="utf-8"
    )
    script_path.chmod(0o755)

    # T-07: provenance dispatch. Pre-create per-sample run_metadata.json with
    # frozen dispatch_state sub-block; bash batch will write sentinel files
    # alongside vsnp3_step1.py invocations; finalize_callback rewrites per-
    # sample metadata as terminal once the batch exits. Skip provenance if
    # no reference is set (legacy/unconfigured runs) — the bash still runs.
    prov_finalize_cb = None
    provenance_warning = ""
    if payload.reference:
        if samples:
            # A capture failure must NOT stop the batch — the record describes
            # the run, it is not a precondition for it (this used to 500 the
            # whole Run click over metadata). Warn loudly and run anyway.
            prov_batch_run_id = None
            try:
                prov_batch_run_id, _sample_run_ids = provenance_writer.dispatch_step1_batch(
                    cfg, project_dir, samples, payload.reference,
                    user=_current_user(),
                    ood_session_id=_ood_session_id(),
                )
            except provenance_writer.DispatchFailed as e:
                provenance_warning = (
                    f"Run-metadata (provenance) was not recorded for this run: {e}"
                )
                logger.warning("Step 1 provenance dispatch failed; batch proceeds "
                               "without run_metadata.json: %s", e)
            except Exception as e:  # noqa: BLE001 — see below
                # Anything else from the capture is the same case, most often
                # an OSError on a shared site file this account can't write or
                # read. SciComp, 2026-11-18: a PermissionError from the
                # admin-only audit/env_snapshots escaped this block and 500ed
                # every ordinary user's Run while the admin's worked.
                provenance_warning = (
                    f"Run-metadata (provenance) was not recorded for this run: {e}"
                )
                logger.exception("Step 1 provenance dispatch raised; batch "
                                 "proceeds without run_metadata.json")

            if prov_batch_run_id is not None:
                def prov_finalize_cb(job_id, exit_code, started_at, finished_at):
                    provenance_writer.finalize_step1_batch(
                        project_dir, prov_batch_run_id, exit_code, started_at, finished_at,
                    )

    job_id = job_manager.start_job(
        name="step1",
        command=wrap_cmd(cfg, f"bash {shlex.quote(str(script_path))}"),
        cwd=step1_dir,
        env=build_env(cfg),
        finalize_callback=prov_finalize_cb,
    )
    (step1_dir / ".step1_job_id").write_text(job_id, encoding="utf-8")
    # T-46 Phase 1: surface samples auto-excluded from the dispatch so the
    # user can see what didn't run and why — but only the NOTEWORTHY ones.
    # "Already completed" skips are expected on any re-run (that's the whole
    # point of skipping finished work), so listing them just spams the dispatch
    # popup with hundreds of lines; drop them. Junk-size / broken-link /
    # errored / no-fastq skips remain — those are the "why didn't my sample
    # run?" cases the popup exists for.
    noteworthy_skips = [
        s for s in skipped_samples
        if not str(s.get("reason", "")).startswith("already completed")
    ]
    # The same list on the rows themselves, for as long as this run is the
    # current one: the notice above the Samples list is dismissable and
    # scrolls away, and a red row that did not run this time looks exactly
    # like one that did.
    _step1_write_held_out(step1_dir, job_id, noteworthy_skips)
    return {
        "job_id": job_id,
        # How many samples the batch will actually align. Zero means it will
        # finish in about a second having done nothing, and the GUI says that
        # rather than "Step 1 started".
        "dispatched": len(samples),
        "skipped_samples": noteworthy_skips,
        # Non-empty when the batch started WITHOUT a provenance record (T-07
        # dispatch failed). The analysis is unaffected; UI shows it as a note.
        "provenance_warning": provenance_warning,
    }


def step1_status(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    if not step1_dir.exists():
        raise HTTPException(status_code=404, detail="Step1 directory not found")

    min_bytes = int(cfg.get("step1_min_fastq_bytes", _T46_JUNK_FASTQ_BYTES) or _T46_JUNK_FASTQ_BYTES)
    job_id_path = step1_dir / ".step1_job_id"
    job_id = job_id_path.read_text(encoding="utf-8").strip() if job_id_path.exists() else ""
    job = job_manager.get_job(job_id) if job_id else None
    job_status = job["status"] if job else "unknown"
    # When this run started, so the GUI's "Running…" button can count up from
    # the real start instead of from whenever the page happened to load. Falls
    # back to the queue time for a job still waiting on a concurrency slot.
    job_started_at = (job.get("started_at") or job.get("queued_at") or "") if job else ""
    # Restart resilience: the batch is one bash job that keeps running (as an
    # orphan) across a backend restart, but the in-memory JobManager state is
    # lost, so `job` is None and job_status would read "unknown" — making live
    # samples render as "unknown" instead of "running". If the wrapper process
    # is still alive on this host, it IS running; report that so the panel keeps
    # showing progress after a reconnect/restart.
    if job_status in ("unknown", ""):
        script_path = step1_dir / "run_step1.sh"
        if script_path.exists() and _wrapper_process_alive(script_path):
            job_status = "running"
            # The JobManager's start time died with the backend. run_step1.sh is
            # written once, at launch, so its mtime is when this batch began.
            if not job_started_at:
                try:
                    job_started_at = _dt.fromtimestamp(
                        script_path.stat().st_mtime, _timezone.utc
                    ).isoformat()
                except OSError:
                    job_started_at = ""

    vcfs_dir = vcf_db_dir(project_dir / "step2")
    in_vcfs_folder: set = set()
    if vcfs_dir.exists():
        for vf in vcfs_dir.glob("*_zc.vcf*"):
            stem = sample_of(vf.name)
            in_vcfs_folder.add(stem)

    # One listing of step1/, shared with every other request of this switch
    # (see step1_index). Writer/janitor scaffolding (_provenance/) and dot-dirs
    # are left out so they don't surface as "Unknown" samples in the GUI.
    lst = step1_index.listing(step1_dir)
    sample_entries = lst.regular()

    disk_cache = _step1_status_disk_load(step1_dir)
    disk_updates: Dict[str, list] = {}
    # Every sample directory's mtime, from the shared listing: the one key of
    # both status caches. Fetched for all samples at once here rather than one
    # at a time from inside the per-sample task (which, running in the pool,
    # could not fan out), and shared with the other requests of this switch.
    dir_mtimes = lst.mtimes()

    def _sample_status(s: step1_index.Sample) -> Optional[Dict[str, Any]]:
        sample_dir = Path(s.path)
        sample = s.name
        log_path = sample_dir / "run_step1.log"
        exit_code_path = sample_dir / ".provenance" / "exit_code"

        # Fast path: a terminal sample whose directory has not changed. Serve it
        # from cache so we skip the per-sample globs below on every poll.
        # in_vcfs_folder is layered on fresh since it tracks the separate VCF
        # collection, which the user can change anytime.
        cache_key = str(sample_dir)
        dir_mtime = dir_mtimes.get(sample)
        if dir_mtime is not None:
            cached = _STEP1_STATUS_CACHE.get(cache_key)
            if cached and cached[0] == dir_mtime:
                entry = dict(cached[1])
                entry["in_vcfs_folder"] = sample in in_vcfs_folder
                return entry
            # Not seen by this process yet: the answer a previous backend
            # left on disk, if the directory has not moved since.
            stored = disk_cache.get(sample)
            fields = _step1_status_from_disk(stored, dir_mtime) if stored is not None else None
            if fields is not None:
                kept = {"sample": sample, "status": fields["status"], "log_path": str(log_path),
                        "has_log": fields["has_log"], "has_outputs": fields["has_outputs"],
                        "has_zc_vcf": fields["has_zc_vcf"], "reason": fields["reason"]}
                _STEP1_STATUS_CACHE[cache_key] = (dir_mtime, kept)
                entry = dict(kept)
                entry["in_vcfs_folder"] = sample in in_vcfs_folder
                return entry

        # One listing of the sample dir and of each alignment dir answers all
        # four patterns below; _align_glob re-listed them for every pattern.
        # Non-recursive: the per-sample zc VCF is always written under
        # alignment_*/ (or the legacy plain alignment/). A recursive **/*_zc.vcf
        # glob walked each sample's entire output subtree (unmapped_reads/,
        # sourmash/, spoligo/, …) on every poll — the dominant cost that made
        # the endpoint time out at ~1000 samples.
        listing = _AlignListing(sample_dir)
        vcf, nodup, zc_vcf = _step1_output_files(listing)
        has_log = listing.exists("run_step1.log")

        # Status logic (in priority order):
        #   1. .provenance/exit_code present  → authoritative per-sample terminal
        #      state (T-07 sentinel written by the bash batch after vsnp3_step1.py
        #      exits). 0 = success, non-zero = real failure.
        #   2. Finished outputs present        → complete (a command-line run, a
        #      project from before the sentinels, or a sentinel write that
        #      raced): the zero-coverage VCF, or the annotated VCF + BAM pair
        #      (_step1_outputs_complete).
        #   3. log_path exists + job running   → still running.
        #   4. log_path exists + job not running → unknown (sample's bash leg died
        #      before writing the sentinel — kill / OOM / batch interrupted).
        #   5. never ran + input unusable      → misfit (see below).
        #   6. else                            → not_started.
        # The previous heuristic grepped the running log for "Error:" / "Exception"
        # / "Traceback", which false-positives on vsnp3's verbose intermediate
        # output (deprecation warnings, etc) and made every sample flicker into
        # "Error" before transitioning to "Complete" once the VCF landed.
        status = "not_started"
        legacy_complete = False
        try:
            exit_code_str = exit_code_path.read_text(encoding="utf-8").strip()
        except OSError:
            exit_code_str = ""
        if exit_code_str:
            status = "complete" if exit_code_str == "0" else "error"
        elif _step1_outputs_complete(vcf, nodup, zc_vcf):
            status = "complete"
            # vSNP2-era run (plain alignment/, no sentinel, different inner file
            # names): the note under the name says so, since nothing about the
            # folder looks like this GUI's vsnp3 wrote it.
            legacy_complete = zc_vcf is not None and zc_vcf.parent.name == "alignment"
        elif has_log:
            status = "running" if job_status == "running" else "unknown"

        # A never-run sample whose INPUT can't be dispatched is not "Not
        # started": that badge reads as pending work, sorts to the TOP of the
        # Samples list, and is counted as something a Run will pick up — none
        # of which is true. These are the folders that were never samples (a
        # misfiled or scratch directory with no fastqs at all), plus reads
        # whose source went away or never finished downloading. They will not
        # become work until someone fixes the folder, so they get their own
        # state: "misfit". The dispatcher already holds them out of every Run
        # (_step1_dispatch_plan rule 1-3); this just stops the list lying about
        # them, and lets the UI sort them to the bottom.
        input_issue = ""
        if status == "not_started":
            input_issue = _step1_input_issue(sample_dir, min_bytes) or ""
            if input_issue.startswith("no fastq") and (listing.exists(seq_import.IMPORT_JSON)
                                                        or listing.exists(seq_import.LEGACY_IMPORT_JSON)):
                # An imported sequence (app.seq_import) with no reads in its
                # folder: sequence-only (typed and placed on the VP1 tree,
                # never aligned), or simulated reads still in download/
                # waiting for Grab. Not a misfit either way.
                status = "sequence"
                reads = seq_import.read_import_json(sample_dir).get("reads")
                input_issue = ("imported sequence: simulated reads in download/, Grab then Run"
                               if reads == "simulated" else "imported sequence, no reads")
            elif input_issue:
                status = "misfit"

        if legacy_complete:
            reason = "aligned before this GUI (legacy alignment/ layout)"
        elif status in ("not_started", "misfit", "sequence"):
            # Already computed above — don't re-glob the sample dir for it.
            reason = input_issue
        else:
            reason = _step1_status_reason(status, sample_dir, min_bytes)

        entry = {
            "sample": sample,
            "status": status,
            "log_path": str(log_path),
            "has_log": has_log,
            "has_outputs": _step1_outputs_complete(vcf, nodup, zc_vcf),
            "has_zc_vcf": bool(zc_vcf),
            "in_vcfs_folder": sample in in_vcfs_folder,
            "reason": reason,
        }
        # Cache terminal samples so later polls take the fast path above —
        # those with a sentinel and those completed from the command line
        # alike. Store everything except in_vcfs_folder, which is re-layered
        # per poll because it tracks the VCF collection.
        if dir_mtime is not None and status in ("complete", "error"):
            _STEP1_STATUS_CACHE[cache_key] = (
                dir_mtime, {k: v for k, v in entry.items() if k != "in_vcfs_folder"}
            )
            # Persisted only once the timestamp is comfortably in the past, the
            # same racy-timestamp guard as the Step 1 index: on a coarse (1 s)
            # filesystem a change landing in the same tick would otherwise
            # leave the key looking unchanged.
            if time.time_ns() - dir_mtime > 2_000_000_000:
                disk_updates[sample] = [dir_mtime, {k: entry[k] for k in _STEP1_STATUS_FIELDS}]
        return entry

    # Every sample at once: on shared storage each check is a round trip, and
    # one after another they were minutes on a 9,000-sample project.
    statuses = [e for e in fan_out(_sample_status, sample_entries) if e is not None]
    _step1_status_disk_save(step1_dir, disk_updates, {s.name for s in sample_entries})
    # Laid on top of the cached rows, from ONE small file, not per sample: a
    # held-out sample's directory never changed, so its cache entry is right
    # and must not be invalidated — but the row still has to say that this run
    # passed it by.
    held_out = _step1_held_out(step1_dir, job_id)
    if held_out:
        for entry in statuses:
            why = held_out.get(entry.get("sample") or "")
            if why:
                entry["held_out"] = why
    # A sample whose run stopped with an error writes no stats workbook, so the
    # Results table makes its row from this entry, and needs a date for it.
    # The folder's last change is when the run ended, and it is already in the
    # listing: nothing more is read.
    for entry in statuses:
        if entry.get("status") == "error":
            mtime_ns = dir_mtimes.get(entry.get("sample") or "")
            if mtime_ns:
                entry["run_date"] = _dt.fromtimestamp(mtime_ns / 1e9).isoformat(timespec="seconds")
    # job_id so the GUI can follow the trim -> batch hand-off: the trim job
    # finishes, this starts reporting the batch's id, and the log pane re-points.
    return {
        "job_status": job_status,
        "job_id": job_id,
        "job_started_at": job_started_at,
        "samples": statuses,
    }


@app.get("/api/projects/{project}/step1/status")
def step1_status_route(project: str):
    """The route: step1_status's answer, rendered without FastAPI's encoder (see _plain_json)."""
    return _plain_json(step1_status(project))


def _safe_child(parent: Path, name: str) -> Path:
    """Resolve `name` as a direct child of `parent`, rejecting separators /
    traversal. Raises HTTPException(400) on anything suspicious."""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid name")
    child = (parent / name).resolve()
    if child.parent != parent.resolve():
        raise HTTPException(status_code=400, detail="Invalid path")
    return child


def _step1_batch_running(step1_dir: Path) -> bool:
    job_id_path = step1_dir / ".step1_job_id"
    job_id = job_id_path.read_text(encoding="utf-8").strip() if job_id_path.exists() else ""
    job = job_manager.get_job(job_id) if job_id else None
    if job and job.get("status") == "running":
        return True
    script_path = step1_dir / "run_step1.sh"
    return script_path.exists() and _wrapper_process_alive(script_path)


@app.delete("/api/projects/{project}/step1/samples/{sample}")
def step1_remove_sample(project: str, sample: str):
    """Move one Step 1 sample to the project's Quarantine — recoverable, not a
    hard delete.

    The sample's reads are moved out of download/ (and any real fastqs in the
    step1 dir) into quarantine/<sample>/, so step1_setup no longer re-creates it
    on the next Setup, but nothing irreplaceable is destroyed — from the
    Quarantine panel the user can Restore (reads back to download/) or Delete
    forever. The step1 output dir (regenerable by re-running) is discarded.
    Refuses while a batch is running. Path-guarded to stay inside step1/."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    if not step1_dir.exists():
        raise HTTPException(status_code=404, detail="Step1 directory not found")
    target = _safe_child(step1_dir, sample)
    if not target.is_dir():
        raise HTTPException(status_code=404, detail=f"Sample not found: {sample}")
    if _step1_batch_running(step1_dir):
        raise HTTPException(status_code=409, detail="Step 1 is running — stop it before removing samples.")

    quarantine_dir = project_dir / "quarantine" / sample
    quarantine_dir.mkdir(parents=True, exist_ok=True)

    # Preserve one copy of each read in quarantine and clear it from download/
    # so a quarantined sample no longer shows under "Files in download". The
    # step1 folder now holds real COPIES, and download/ holds its own copy, so
    # for each read we MOVE the download/ copy into quarantine (preferred — that
    # empties download/); if there's no download copy, fall back to the step1
    # copy. The step1 dir (with any remaining copies + outputs) is removed below.
    download_root = project_dir / "download"
    moved: List[str] = []
    for fq in list(target.glob("*.fastq.gz")) + list(target.glob("*.fastq")):
        name = fq.name
        dest = quarantine_dir / name
        src: Optional[Path] = None
        if download_root.is_dir():
            for cand in download_root.rglob(name):
                if cand.is_file():
                    src = cand
                    break
        if src is None and fq.is_file():
            src = fq  # no download copy left — preserve the step1 copy
        if src is not None:
            try:
                shutil.move(str(src), str(dest))
                moved.append(name)
            except OSError:
                pass

    size_bytes = 0
    for m in moved:
        size_bytes += _safe_stat_size(quarantine_dir / m) or 0
    meta = {
        "sample": sample,
        "removed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": moved,
        "size_bytes": size_bytes,
        "reason": _step1_status_reason(
            "error" if _step1_errored(target) else "not_started",
            target,
            int(cfg.get("step1_min_fastq_bytes", _T46_JUNK_FASTQ_BYTES) or _T46_JUNK_FASTQ_BYTES),
        ),
    }
    (quarantine_dir / ".quarantine.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    try:
        shutil.rmtree(target)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to remove sample: {exc}")
    _STEP1_STATUS_CACHE.pop(str(step1_dir / sample), None)
    step1_index.invalidate(step1_dir)
    return {"quarantined": sample, "files": moved}


@app.get("/api/projects/{project}/quarantine")
def quarantine_list(project: str):
    """List samples currently in the project's Quarantine (removed from Step 1,
    recoverable). Each entry carries when/why it was removed and its read size."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    qroot = project_dir / "quarantine"
    items: List[Dict[str, Any]] = []
    if qroot.is_dir():
        for d in sorted(qroot.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            meta: Dict[str, Any] = {}
            mp = d / ".quarantine.json"
            if mp.exists():
                try:
                    meta = json.loads(mp.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    meta = {}
            fastqs = list(d.glob("*.fastq.gz")) + list(d.glob("*.fastq"))
            items.append({
                "sample": d.name,
                "removed_at": meta.get("removed_at", ""),
                "reason": meta.get("reason", ""),
                "files": [f.name for f in fastqs],
                "size_bytes": meta.get("size_bytes") or sum(_safe_stat_size(f) or 0 for f in fastqs),
                "restorable": bool(fastqs),
            })
    return {"quarantine": items}


@app.post("/api/projects/{project}/quarantine/{sample}/restore")
def quarantine_restore(project: str, sample: str):
    """Restore a quarantined sample: move its reads back to download/ so the next
    Setup re-creates it for Step 1. Skips a read whose name already exists in
    download/ (won't clobber). Removes the quarantine entry when empty."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    qroot = project_dir / "quarantine"
    qdir = _safe_child(qroot, sample)
    if not qdir.is_dir():
        raise HTTPException(status_code=404, detail=f"Not in quarantine: {sample}")
    download_dir = project_dir / "download"
    download_dir.mkdir(parents=True, exist_ok=True)
    restored: List[str] = []
    skipped: List[str] = []
    for fq in list(qdir.glob("*.fastq.gz")) + list(qdir.glob("*.fastq")):
        dest = download_dir / fq.name
        if dest.exists():
            skipped.append(fq.name)
            continue
        try:
            shutil.move(str(fq), str(dest))
            restored.append(fq.name)
        except OSError:
            skipped.append(fq.name)
    # Only tear down the quarantine entry if nothing was left behind.
    if not skipped:
        try:
            shutil.rmtree(qdir)
        except OSError:
            pass
    step1_index.invalidate(project_dir / "step1")
    return {"restored": restored, "skipped": skipped, "sample": sample}


@app.delete("/api/projects/{project}/quarantine/{sample}")
def quarantine_delete(project: str, sample: str):
    """Permanently delete a quarantined sample (its held reads). The only place
    a hard delete happens — Remove just quarantines."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    qroot = project_dir / "quarantine"
    qdir = _safe_child(qroot, sample)
    if not qdir.is_dir():
        raise HTTPException(status_code=404, detail=f"Not in quarantine: {sample}")
    try:
        shutil.rmtree(qdir)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to delete: {exc}")
    return {"deleted": sample}


@app.post("/api/projects/{project}/step1/stop")
def step1_stop(project: str):
    """Stop a running Step 1 batch for a project — restart-resilient.

    The generic /api/jobs/{id}/stop path 404s after a backend reload because
    the in-memory JobManager no longer knows the (orphaned) batch. This
    project-scoped endpoint first tries the normal in-memory stop, then falls
    back to killing the live wrapper's process group directly (see
    _terminate_step1_wrapper). Finished samples keep their outputs; in-flight
    samples are left partial. Returns 409 only if nothing is actually running.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    if not step1_dir.exists():
        raise HTTPException(status_code=404, detail="Step1 directory not found")

    job_id_path = step1_dir / ".step1_job_id"
    job_id = job_id_path.read_text(encoding="utf-8").strip() if job_id_path.exists() else ""

    # Normal path: the JobManager still holds this run (no backend restart since
    # dispatch) and can signal its tracked Popen process group.
    if job_id and job_manager.stop_job(job_id):
        return {"stopped": True, "method": "job_manager", "job_id": job_id}

    # Fallback path: in-memory state was lost (backend reloaded / reconnected
    # from another machine), but an orphaned wrapper may still be running.
    script_path = step1_dir / "run_step1.sh"
    if script_path.exists() and _terminate_step1_wrapper(script_path):
        return {"stopped": True, "method": "wrapper_group", "job_id": job_id}

    raise HTTPException(status_code=409, detail="No running Step 1 batch to stop")


@app.get("/api/projects/{project}/step1/log")
def step1_log(project: str, sample: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    log_path = project_dir / "step1" / sample / "run_step1.log"
    if not log_path.exists():
        raise HTTPException(status_code=404, detail="Log not found")
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-400:]
    except OSError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"sample": sample, "log": "".join(lines)}


def project_vcfs_list(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    vcfs_dir = vcf_db_dir(project_dir / "step2")
    vcfs_dir.mkdir(parents=True, exist_ok=True)
    vcfs = sorted([*vcfs_dir.glob("*_zc.vcf"), *vcfs_dir.glob("*_zc.vcf.gz")], key=lambda p: p.name)
    samples = []
    for v in vcfs:
        stem = sample_of(v.name)
        samples.append({"filename": v.name, "sample": stem})
    return {"count": len(samples), "path": str(vcfs_dir), "folder_name": vcfs_dir.name, "samples": samples}


@app.get("/api/projects/{project}/vcfs")
def project_vcfs_list_route(project: str):
    """The route: project_vcfs_list's answer, rendered without FastAPI's encoder (see _plain_json)."""
    return _plain_json(project_vcfs_list(project))


class VcfsCollectRequest(BaseModel):
    force_samples: List[str] = []


@app.post("/api/projects/{project}/vcfs/collect")
def project_vcfs_collect(project: str, payload: VcfsCollectRequest):
    """Scan step1/ for passing _zc.vcf files and symlink them into the cumulative
    VCF database (step2/vcf_database/). Accumulates — existing entries (including
    imported/historical VCFs with no step1 source) are preserved. Samples in
    force_samples are included even if they did not pass Step 1."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    step1_dir = project_dir / "step1"
    vcfs_dir = vcf_db_dir(project_dir / "step2")
    vcfs_dir.mkdir(parents=True, exist_ok=True)

    force_set = set(payload.force_samples or [])
    # Samples excluded in Step 1 Results must not be auto-collected into the
    # VCF database (they would otherwise feed a Step 2 build the user meant to drop).
    # An explicit force_samples check still overrides, since that is a deliberate
    # per-sample "add this anyway" action.
    excluded_set = set(_read_step1_exclusions(project_dir / "step2"))
    auto_added: List[str] = []
    force_added: List[str] = []
    already_present: List[str] = []
    no_vcf: List[str] = []
    excluded_skipped: List[str] = []
    # Samples whose Step 1 VCF is NOT what the database holds under their name.
    # Collect accumulates and never clobbers, which is right — but when the file
    # already sitting there calls different variants (typically a reference
    # panel's copy of the same public accession, imported by an earlier Build),
    # this project's own result is quietly not the one being compared. Same
    # calls under a different header is the ordinary case and stays silent.
    shadowed: List[str] = []
    edits_applied: List[str] = []
    edits_not_applied: List[Dict[str, str]] = []
    # What is in the set, from ONE listing: name -> is it a (legacy) link.
    in_db: Dict[str, bool] = {}
    try:
        with os.scandir(vcfs_dir) as it:
            for e in it:
                try:
                    in_db[e.name] = e.is_symlink()
                except OSError:
                    in_db[e.name] = False
    except OSError:
        pass

    for sample_dir in sorted(step1_dir.glob("*")):
        if not sample_dir.is_dir() or sample_dir.name.startswith(("_", ".")):
            continue
        sample = sample_dir.name

        if sample in excluded_set and sample not in force_set:
            excluded_skipped.append(sample)
            continue

        # Determine pass/fail from provenance sentinel, fall back to output presence
        exit_code_path = sample_dir / ".provenance" / "exit_code"
        passed = False
        if exit_code_path.exists():
            try:
                passed = exit_code_path.read_text(encoding="utf-8").strip() == "0"
            except OSError:
                pass
        else:
            passed = _step1_outputs_complete(*_step1_output_files(_AlignListing(sample_dir)))

        if not passed and sample not in force_set:
            continue

        # Find the latest _zc.vcf under alignment_*/ (non-recursive to avoid
        # walking the whole sample tree; falls back to the legacy plain
        # alignment/ for pre-GUI runs). Prefer an edited/patched VCF if one
        # exists, and use the same target-name rule as step2_setup so both
        # writers agree on filenames in the shared database.
        all_candidates = sorted(
            _align_glob(sample_dir, "*_zc.vcf*"), key=lambda p: p.stat().st_mtime
        )
        if not all_candidates:
            if sample in force_set:
                no_vcf.append(sample)
            continue

        source_vcf = all_candidates[-1]
        patched_vcf = _find_patched_vcf(sample_dir, sample, source_vcf)
        chosen_vcf = (patched_vcf or source_vcf).resolve()
        target = vcfs_dir / _target_name_for_vcf(source_vcf, chosen_vcf)
        # Either name Build gives this sample means it is already in the set —
        # an edited sample's copy is <s>_zc.vcf.gz beside a plain <s>_zc.vcf,
        # and asking for the one name alone added the edit as a second file.
        have = [n for n in _db_names_for(source_vcf) if n in in_db]

        if have:
            if patched_vcf:
                # An edit not yet in the set goes into the sample's one entry —
                # if that entry is this sample's own Step 1 VCF (see
                # _sync_edit_into_db). One that is not is left, and reported.
                synced = _sync_edit_into_db(project_dir, sample_of(target.name), patched_vcf,
                                            [source_vcf], actor=_current_user(), trigger="collect",
                                            names=have)
                if synced["status"] == "updated":
                    edits_applied.append(sample)
                    for gone in synced["removed"]:
                        in_db.pop(gone, None)
                    in_db[synced["entry"]] = False
                elif synced["status"] == "kept_other":
                    shadowed.append(sample)
                elif synced["status"] == "failed":
                    edits_not_applied.append({"sample": sample, "message": synced["message"]})
            elif target.name in have and in_db[target.name]:
                # A legacy (or broken) symlink: replace it with a durable real
                # copy so the cumulative collection is self-contained and
                # survives a step1 cleanup.
                target.unlink()
                shutil.copy2(chosen_vcf, target)
                in_db[target.name] = False
            else:
                # A real file is left untouched (accumulate, never clobber).
                mine = _vcf_variant_digest(chosen_vcf)
                for name in have:
                    in_place = _vcf_variant_digest(vcfs_dir / name)
                    if in_place and mine and in_place != mine:
                        shadowed.append(sample)
                        break
            already_present.append(sample)
            continue

        # Copy (don't symlink) so vcf_database is a standalone, permanent store.
        shutil.copy2(chosen_vcf, target)
        in_db[target.name] = False
        if sample in force_set and not passed:
            force_added.append(sample)
        else:
            auto_added.append(sample)

    total = len(list(vcfs_dir.glob("*_zc.vcf"))) + len(list(vcfs_dir.glob("*_zc.vcf.gz")))
    if auto_added or force_added or edits_applied:
        # The groups of the VCFs that just arrived (or changed), read now rather
        # than when the pane first asks (see _prewarm_sample_groups).
        _prewarm_sample_groups(project_dir, cfg, "collect")
    return {
        "auto_added": auto_added,
        "force_added": force_added,
        "already_present": already_present,
        "no_vcf": no_vcf,
        "excluded_skipped": excluded_skipped,
        "shadowed": sorted(shadowed),
        "edits_applied": sorted(edits_applied),
        "edits_not_applied": edits_not_applied,
        "total": total,
    }


@app.post("/api/projects/{project}/step2/setup")
def step2_setup(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    step1_dir = project_dir / "step1"
    step2_dir = vcf_db_dir(project_dir / "step2")
    step2_dir.mkdir(parents=True, exist_ok=True)
    # vcf_database is the cumulative, persistent store — do NOT wipe it, and do
    # NOT delete QC-excluded samples from it. We accumulate: add/refresh every
    # step1 VCF and preserve any VCF whose step1 source is gone (imported /
    # historical runs). QC exclusions are applied at RUN time (step2_run's
    # -remove_by_name), so an excluded sample stays in the DB (part of the total)
    # but is left out of the comparison. The response reports total / comparison /
    # excluded so the UI shows the breakdown honestly (total = comparison + excluded).

    # Excluded count for the setup breakdown = tier A (reference blocklist) ∪
    # tier B (Step 1 exclusions). Both are always filtered out of the comparison
    # at run time. Tier C (build-list) is per-run and shown live in the UI.
    project_reference = _project_reference(project_dir)
    ref_aliases = _reference_alias_map(cfg) if project_reference else {}
    # Kept apart so the count can say WHERE an exclusion came from. One number
    # labelled "excluded above" sent the user hunting through Step 1 Results
    # for 27 ticks, 25 of which were not there: tier A is a file in the
    # reference directory, nowhere near "above".
    step1_excluded_names: set = set(_read_step1_exclusions(project_dir / "step2"))
    blocklist_names: set = set(_reference_blocklist_names(cfg, project_reference))
    excluded_names: set = step1_excluded_names | blocklist_names

    count = 0
    ref_skipped_samples: List[str] = []
    edited_samples = []
    step1_samples: set[str] = set()
    # Memoised: thousands of samples, a handful of distinct directory names.
    same_memo: Dict[str, bool] = {}

    def _is_project_ref(dir_name: str) -> bool:
        if dir_name not in same_memo:
            same_memo[dir_name] = _same_reference(dir_name, project_reference, ref_aliases)
        return same_memo[dir_name]

    try:
        with os.scandir(step1_dir) as it:
            step1_entries = sorted(it, key=lambda e: e.name)
    except OSError:
        step1_entries = []

    def _plan(e) -> Optional[Tuple[str, List[Path], bool]]:
        if e.name.startswith(("_", ".")):
            return None
        try:
            if not e.is_dir():
                return None
        except OSError:
            return None
        sample_dir = Path(e.path)
        # Every step1 sample goes into the cumulative DB, including QC-excluded
        # ones — they're filtered out at run time, not deleted here. Legacy
        # plain-alignment/ samples (pre-GUI runs) contribute their VCFs too.
        vcf_candidates = sorted(_align_glob(sample_dir, "*_zc.vcf*"), key=lambda p: p.stat().st_mtime)
        # _find_patched_vcf answers None without a vcf_edits/, and nearly every
        # sample has none; asked here, it is asked for all samples at once.
        has_edits = bool(vcf_candidates) and (sample_dir / "vcf_edits").exists()
        return e.name, vcf_candidates, has_edits

    # The read-only half of Build — every sample's runs, newest last — for all
    # samples at once: several round trips each on shared storage. Copying
    # stays below, one sample at a time and in order, so which copy lands
    # first when two samples share a target name is decided as it always was.
    planned = [x for x in fan_out(_plan, step1_entries) if x is not None]
    step1_samples.update(sample for sample, _c, _e in planned)
    plans: List[Tuple[str, List[Path]]] = [(s, c) for s, c, _e in planned if c]
    has_edits = {s for s, c, e in planned if e}

    # A run whose directory names another FASTA can still be against this
    # reference: a renamed copy leaves the name wrong and the contigs right (see
    # ref_contigs). Those runs are read for their contigs — only those, all at
    # once, and each file's verdict is cached — before anything is decided.
    matcher = _contig_matcher(cfg, project_dir) if project_reference else None
    if matcher is not None and matcher.enabled:
        matcher.prefetch([
            p for _sample, cands in plans
            if not any(
                q.parent.name.startswith("alignment_")
                and _is_project_ref(q.parent.name[len("alignment_"):]) for q in cands
            )
            for p in cands if p.parent.name.startswith("alignment_")
        ])

    # What is already in the set, from ONE listing: whether a target exists,
    # and whether it is a legacy symlink, used to cost two stats per sample.
    try:
        with os.scandir(step2_dir) as it:
            in_db = {}
            for e in it:
                try:
                    in_db[e.name] = e.is_symlink()
                except OSError:
                    in_db[e.name] = False
    except OSError:
        in_db = {}
    edits_applied: List[str] = []
    edits_not_applied: List[Dict[str, str]] = []

    for sample, vcf_candidates in plans:
        sample_dir = step1_dir / sample
        # A sample re-run against a new reference KEEPS its old
        # alignment_<ref>/ dir, and "newest on disk" is not the same question as
        # "called against this project's reference" — the stale reference wins
        # whenever it happened to be written last, putting a VCF in the
        # comparison set that cannot be compared with the rest. Prefer the
        # project's own reference whenever the sample has a run against it;
        # mtime only breaks ties within that reference. Samples with no
        # project-reference run are untouched here: they still collect (the DB
        # is cumulative), and the Step 2 reference audit is what surfaces them.
        if project_reference:
            named = [p for p in vcf_candidates if p.parent.name.startswith("alignment_")]
            # Compared through the alias map, not as strings: vsnp3 truncates a
            # reference whose name ends in .N when it renames the FASTA into the
            # sample dir, so this project's own alignment dirs are called
            # alignment_MTBC0_v1 while the project reference is mtbc0_v1.1. A
            # string comparison here would read every one of those runs as a
            # foreign reference and skip the entire project.
            preferred = [p for p in named if _is_project_ref(p.parent.name[len("alignment_"):])]
            if not preferred and matcher is not None and matcher.enabled:
                # No run is named for this reference; one may still BE it,
                # under another file name, and then it collects like any other.
                preferred = [p for p in named if matcher.matches(p)]
            if preferred:
                vcf_candidates = preferred
            elif len(named) == len(vcf_candidates):
                # Every VCF this sample has is attributable to a reference by
                # directory name, and none of them is this project's. Adding it
                # would put a VCF in the comparison set that cannot be compared
                # with the rest — and because the set is cumulative and never
                # clobbers, it would also undo the reference audit's cleanup on
                # the next Build. Skip it; the audit is what reports it.
                #
                # Guarded on `named` so a pre-GUI plain alignment/ sample, whose
                # reference is not in the directory name, still collects exactly
                # as it always did rather than silently vanishing from the set.
                ref_skipped_samples.append(sample)
                continue
        source_vcf = vcf_candidates[-1]
        patched_vcf = (
            _find_patched_vcf(sample_dir, sample, source_vcf) if sample in has_edits else None
        )
        chosen_vcf = patched_vcf or source_vcf
        target_name = _target_name_for_vcf(source_vcf, chosen_vcf)
        target = step2_dir / target_name
        if patched_vcf:
            edited_samples.append(sample)
        # Either name Build gives this sample — <s>_zc.vcf, or <s>_zc.vcf.gz for
        # an edited copy — means it is already in the set. Asked by the one
        # name alone, an edited sample looked absent and went in a second time.
        have = [n for n in _db_names_for(source_vcf) if n in in_db]
        db_sample = sample_of(target_name)
        if have:
            if patched_vcf:
                # An edit not yet in the set — made before edits went there
                # directly, or one whose update failed. The edit endpoint's own
                # rule: only an entry that is this sample's Step 1 VCF is
                # replaced, archived first; anything else is reported.
                synced = _sync_edit_into_db(project_dir, db_sample, patched_vcf, [source_vcf],
                                            actor=_current_user(), trigger="build", names=have)
                if synced["status"] == "updated":
                    edits_applied.append(db_sample)
                    count += 1
                    for gone in synced["removed"]:
                        in_db.pop(gone, None)
                    in_db[synced["entry"]] = False
                elif synced["status"] in ("kept_other", "failed"):
                    edits_not_applied.append({"sample": db_sample, "message": synced["message"]})
                continue
            # Upgrade a legacy (or broken) symlink entry to a durable real copy;
            # leave an existing real file in place (accumulate, never clobber).
            if target_name in have and in_db.get(target_name):
                target.unlink()
                shutil.copy2(chosen_vcf, target)
                in_db[target_name] = False
                count += 1
            continue
        # Copy (don't symlink) so vcf_database is a standalone, permanent store.
        shutil.copy2(chosen_vcf, target)
        in_db[target_name] = False
        count += 1

    # Record which samples this project's reference makes unusable. Build is
    # the only pass that walks every sample directory, so it is the only place
    # this is knowable cheaply — and the audit needs the list to OUTLIVE the
    # cleanup: once a wrong-reference VCF has been dropped from the set, the
    # sample disappears from the set's own contents, and with it the user's
    # list of what still has to be re-run or deleted at the command line.
    # The ticked reference databases for this reference come in with the same
    # Build. The GUI used to post import-vcfs for them straight after setup;
    # a caller of the API alone then had Run refuse every panel name as "not
    # in the comparison set". Only folders tagged with a reference that
    # matches are copied: an untagged legacy folder is left to the importer,
    # which asks before it mixes references. A name already in the database
    # is kept, so a project sample wins over a panel copy of the same name.
    panel_copied = 0
    if project_reference:
        for folder in _resolved_vcf_db_folders(cfg):
            if not folder.get("enabled"):
                continue
            fref = folder.get("reference", "") or ""
            if not fref or not _refs_match(fref, project_reference, True):
                continue
            folder_path = Path(folder.get("path", ""))
            if not _is_open_dir(folder_path):
                continue
            for src in sorted(list(folder_path.glob("*_zc.vcf")) + list(folder_path.glob("*_zc.vcf.gz"))):
                if src.name in in_db:
                    continue
                try:
                    shutil.copy2(src, step2_dir / src.name)
                except OSError as e:
                    logger.warning("step2/setup: could not copy panel VCF %s: %s", src, e)
                    continue
                in_db[src.name] = False
                panel_copied += 1
    prior_ignored: set = set()
    try:
        prior = json.loads((step2_dir / _REF_SKIPPED_BASENAME).read_text(encoding="utf-8"))
        if prior.get("logic") == _REF_SKIPPED_LOGIC:
            prior_ignored = {str(x) for x in (prior.get("ignored") or [])}
    except Exception:
        pass
    try:
        (step2_dir / _REF_SKIPPED_BASENAME).write_text(
            json.dumps({
                "reference": project_reference,
                "logic": _REF_SKIPPED_LOGIC,
                # A dismissed sample is still skipped — it still cannot be
                # compared — but it does not come back onto the worklist. Before
                # this, Build rewrote the record from scratch and every dismissal
                # was undone by the next press.
                "samples": sorted(set(ref_skipped_samples) - prior_ignored),
                # Only what Build still skips stays dismissed. A dismissed
                # sample that now collects — recognised under a renamed FASTA,
                # or re-run — is in the comparison set, not outstanding work,
                # and listing it as dismissed would say otherwise.
                "ignored": sorted(prior_ignored & set(ref_skipped_samples)),
                "written_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }),
            encoding="utf-8",
        )
    except OSError:
        pass
    if matcher is not None:
        matcher.save()

    # Rebuild the manifest from the FINAL database contents so preserved /
    # imported VCFs (those with no step1 source) are recorded too, not just
    # the freshly linked ones.
    preserved = 0
    excluded = 0
    excluded_blocklist = 0
    excluded_step1 = 0
    manifest_path = step2_dir / ".vcf_source_manifest.csv"
    # resolve() walks every component of the path with its own lstat — eight
    # or so round trips per VCF, for 9,000 VCFs. A real file inside the set
    # resolves to wherever the set's directory resolves, plus its name, so
    # only the symlinked entries need a walk of their own.
    try:
        real_db = step2_dir.resolve()
    except OSError:
        real_db = step2_dir
    try:
        with os.scandir(step2_dir) as it:
            db_links = set()
            for e in it:
                try:
                    if e.is_symlink():
                        db_links.add(e.name)
                except OSError:
                    db_links.add(e.name)
    except OSError:
        db_links = set()
    with manifest_path.open("w", encoding="utf-8") as manifest:
        manifest.write("filename,source_type,source_path\n")
        for entry in db_entries(step2_dir):
            vcf = step2_dir / entry.filename
            stem = entry.sample
            if entry.filename in db_links:
                try:
                    resolved = vcf.resolve()
                except OSError:
                    resolved = vcf
            else:
                resolved = real_db / entry.filename
            if stem in step1_samples:
                source_type = "step1"
            else:
                source_type = "imported"
                preserved += 1
            if stem in excluded_names:
                excluded += 1
                if stem in blocklist_names:
                    excluded_blocklist += 1
                else:
                    excluded_step1 += 1
            manifest.write(f"{vcf.name},{source_type},{resolved}\n")
    _write_step2_edit_summary(step2_dir.parent, edited_samples)
    total = len(db_entries(step2_dir))
    # total = every VCF in the cumulative DB; comparison = what Step 2 actually
    # compares (total minus QC-excluded); excluded = QC-excluded but still in DB.
    return {
        "linked": count,
        "total": total,
        "comparison": total - excluded,
        "excluded": excluded,
        # Which of the two exclusion tiers each one came from. Tier A is the
        # reference's own *_remove_from_analysis.xlsx; tier B is what the user
        # ticked in Step 1 Results.
        "excluded_reference_blocklist": excluded_blocklist,
        "excluded_step1_results": excluded_step1,
        "edited": len(set(edited_samples)),
        # Edits this Build put into the set, and the ones it could not, each
        # with the reason in words (see _sync_edit_into_db).
        "edits_applied": sorted(edits_applied),
        "edits_not_applied": edits_not_applied,
        # Samples left out because every VCF they have was called against a
        # different reference than this project's.
        "ref_skipped": len(ref_skipped_samples),
        # kept for back-compat with older callers:
        "skipped_excluded": excluded,
        "preserved": preserved,
        "panel_copied": panel_copied,
    }


# --- Step 2 concurrency control ---------------------------------------------
# Two layers:
#   1. A per-project lock (restart-proof) so a project can never have two Step 2
#      runs against its shared vcf_database at once — the in-memory JobManager
#      guard alone fails open across a backend restart.
#   2. A global cap + queue across projects (VSNP3_STEP2_MAX_CONCURRENT, default
#      1): excess runs wait in status "queued" and start automatically as slots
#      free, rather than all piling onto the CPU at once.

def _step2_max_concurrent() -> int:
    """Max Step 2 runs allowed to run concurrently across all projects. Excess
    runs queue. Configurable via VSNP3_STEP2_MAX_CONCURRENT (default 1). Note
    each run can spawn a large multiprocessing pool + RAxML -T 4, so raise this
    only alongside a lower VSNP3_MAX_CPUS."""
    try:
        n = int(os.environ.get("VSNP3_STEP2_MAX_CONCURRENT", "1"))
    except ValueError:
        n = 1
    return max(1, n)


def _pgid_alive(pgid: int) -> bool:
    """True if a process group still exists (used to detect a Step 2 run that
    was orphaned by a backend restart but is still running on the box)."""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists but owned by another uid — treat as alive (conservative).
        return True


def _step2_active_job(step2_dir: Path) -> Optional[str]:
    """Return the job id of an active (running or queued) Step 2 run for this
    project, or None. Authoritative when the backend that launched it is still
    up (JobManager knows the job); falls back to an OS process-group liveness
    check via the recorded .step2_pgid so a run orphaned by a backend restart
    still blocks a second dispatch against the same vcf_database."""
    jid_path = step2_dir / ".step2_job_id"
    if not jid_path.exists():
        return None
    try:
        job_id = jid_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not job_id:
        return None
    job = job_manager.get_job(job_id)
    if job and job.get("status") in ("running", "queued"):
        return job_id
    # Backend no longer tracks it (likely restarted). Is the process tree still
    # alive on this host?
    pgid_path = step2_dir / ".step2_pgid"
    if pgid_path.exists():
        try:
            pgid = int(pgid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pgid = 0
        if pgid and _pgid_alive(pgid):
            return job_id
    return None


@app.post("/api/projects/{project}/step2/run")
def step2_run(project: str, payload: Step2Request):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    # Auto-populate reference: project.json first, then reference_lock inference
    if not payload.reference:
        payload.reference = _project_reference(project_dir)
    # NOTE: the mixed-reference veto that used to sit here read
    # reference_lock(project) — Step 1's tally over every run every sample has
    # ever had. That is the wrong population twice over. It is not what this
    # run compares (a 48-sample list run was refused over 9,394 samples it was
    # never going to touch, named in the error), and it is not even what the
    # comparison set holds (Step 1 keeps the row of a sample whose VCF was
    # dropped from the set months ago, so the veto could not be cleared by
    # fixing the set). The check now runs over the VCFs THIS run will compare,
    # below, once the removal set is known. reference_lock is still consulted,
    # but only to fill in a reference nobody supplied.
    lock = reference_lock(project)
    refs = lock["references"]
    if not payload.reference:
        if len(refs) == 1:
            payload.reference = refs[0]
        else:
            raise HTTPException(status_code=400, detail="Reference type is required for Step 2")
    if len(refs) == 1 and payload.reference != refs[0]:
        raise HTTPException(status_code=400, detail=f"Reference mismatch: expected {refs[0]}")
    # The folder vsnp3 will be handed, resolved now so an unknown reference is
    # refused before anything is staged.
    if _project_mode(project_dir) == "fmdv" and _fmdv_is_lib_reference(cfg, payload.reference or ""):
        # FMDV mode: the comparison reference is a lineage genome in the FMDV
        # library, whose folder is made on demand and is not one of the
        # configured reference locations. Same -t <folder> contract as below.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "bin"))
        import fmdv_reflib  # noqa: E402
        folder = fmdv_reflib.materialize(_fmdv_lib(cfg), _require_ref_token(payload.reference, "reference"))
        ref_arg = f"-t {shlex.quote(str(folder))}"
    else:
        ref_arg = _vsnp3_reference_arg(cfg, _require_ref_token(payload.reference, "reference"))
    # Store the resolved reference back into project.json
    update_project_meta(project_dir, {"reference": payload.reference})

    step2_dir = project_dir / "step2"
    step2_dir.mkdir(parents=True, exist_ok=True)

    # Concurrency guard: at most one Step 2 run per project (restart-proof —
    # checks the JobManager and, if the backend was restarted, the OS liveness
    # of any orphaned run). Prevents two runs clobbering the same vcf_database.
    job_id_path = step2_dir / ".step2_job_id"
    active_id = _step2_active_job(step2_dir)
    if active_id:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Step 2 is already running or queued for this project (job {active_id}). "
                "Wait for it to finish, or Stop it, before starting a new run."
            ),
        )

    vcf_source_dir = vcf_db_dir(step2_dir)

    # Timestamped run directory — each run gets its own subdirectory directly
    # under step2/ (e.g. step2/2026-06-05_13-11-21) so multiple comparisons
    # accumulate without overwriting previous outputs.
    #
    # resume_run_id reuses one that already exists: the folder was created and
    # staged by an earlier dispatch whose job never ran, so its VCFs are sitting
    # in place and only the vsnp3 call is missing. Everything past this point is
    # the ordinary dispatch path, unchanged — that is deliberate, so resume can
    # never drift away from a normal run.
    resume = (payload.resume_run_id or "").strip()
    if resume:
        resumable = _step2_run_dirs(step2_dir)
        if resume not in resumable:
            raise HTTPException(status_code=404, detail=f"No comparison folder named {resume}")
        run_ts = resume
        run_dir = resumable[resume]
        resume_shape = _step2_run_shape(run_dir)
        if resume_shape["has_results"]:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Comparison {resume} already has results. Open it from the "
                    "Comparison list instead of re-running it."
                ),
            )
        if not resume_shape["staged_vcfs"]:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Comparison {resume} has no staged VCFs to compare, so there "
                    "is nothing to resume. Start a new Step 2 run instead."
                ),
            )
    else:
        run_ts = _dt.now().strftime("%Y-%m-%d_%H-%M-%S")
        run_dir = step2_dir / run_ts
        run_dir.mkdir(parents=True, exist_ok=True)

    # Effective removal set = Step 1 QC exclusions (remove_from_analysis.xlsx)
    # ∪ Step 2 build-list exclusions (.step2_build_excluded.json) ∪ the
    # authoritative set the UI sends in this request. The payload set is what
    # closes the silent-miss bug: previously the run trusted only the on-disk
    # files, which are written by a debounced best-effort save that Run didn't
    # wait for — so a run could analyze everything while the UI showed N
    # excluded. When the UI sends `exclude`, we also persist it so the on-disk
    # build-exclusions stay consistent for later loads.
    # Tiers (see the exclusion-tiers helpers), unioned with the authoritative
    # sets the UI sends (so a debounced save that hadn't flushed can't cause a
    # silent miss):
    #   A reference blocklist  — always excluded.
    #   B Step 1 exclusions    — EXEMPTED for accessions available from a
    #     reference panel (external reference VCFs, not Step 1 samples).
    #   C build-list exclusions — explicit per-run; never exempted.
    # Computed BEFORE staging so the copy loop can skip what the run drops.
    def _clean(xs):
        return {str(s).strip() for s in (xs or []) if str(s).strip()}
    ref_block = set(_reference_blocklist_names(cfg, payload.reference))
    panel_accessions = _reference_panel_accessions(cfg, payload.reference)
    # The payload REPLACES the store when it is present. Unioning them meant a
    # name could never leave tier B: un-excluding a sample in Step 1 Results
    # removed it from the UI and from the store, but a payload built from a
    # stale copy put it straight back, and the sample stayed out of the run
    # with nothing on screen to say so. An absent field (older client) still
    # falls back to the store.
    step1_payload = _clean(payload.step1_exclude) if payload.step1_exclude is not None else None
    step1_names = (
        step1_payload if step1_payload is not None else set(_read_step1_exclusions(step2_dir))
    ) - panel_accessions
    build_names = (
        set(_read_step2_build_exclusions(step2_dir))
        | _clean(payload.build_exclude)
        | _clean(payload.exclude)  # deprecated merged field -> treat as build (not exempted)
    )
    effective_removals = sorted(ref_block | step1_names | build_names)

    # The mixed-reference veto, over exactly what this run will compare.
    #
    # Comparing VCFs called against different references produces a matrix of
    # positions that do not mean the same thing, so this stays a hard refusal —
    # but it is now scoped to the run's own selection. A list run that names 48
    # single-reference samples is not blocked by a foreign-reference VCF sitting
    # elsewhere in the database, and the samples named in the error are always
    # samples the run would actually have compared.
    audit = _step2_reference_audit(cfg, project_dir)
    if audit["project_reference"]:
        removal_set = set(effective_removals)
        offenders = [
            d for d in [*audit["recoverable"], *audit["removable"], *audit["orphans"]]
            if d["sample"] not in removal_set
        ]
        if offenders:
            by_ref: Dict[str, List[str]] = {}
            for d in offenders:
                by_ref.setdefault(d["reference"], []).append(d["sample"])
            parts = []
            for r in sorted(by_ref):
                names = sorted(by_ref[r])
                shown = ", ".join(names[:4]) + (f", +{len(names) - 4} more" if len(names) > 4 else "")
                parts.append(f"{r} ({shown})")
            raise HTTPException(
                status_code=400,
                detail=(
                    f"This run would compare {len(offenders)} VCF"
                    f"{'' if len(offenders) == 1 else 's'} called against a different reference "
                    f"than the project's {audit['project_reference']}: {'; '.join(parts)}. "
                    "Fix them under Reference check in the Step 2 pane, or leave them out of the run."
                ),
            )
    elif audit["mixed"]:
        # No reference recorded for the project, so there is no way to say which
        # of these is the odd one out — but the set is provably not
        # single-reference, and that is enough to refuse.
        raise HTTPException(
            status_code=400,
            detail=(
                "The comparison set holds VCFs called against more than one reference "
                f"({', '.join(audit['db_references'])}), and this project has no reference "
                "recorded to say which is correct. Set the project's reference, then use "
                "Reference check in the Step 2 pane."
            ),
        )

    def _abandon_new_run_dir() -> None:
        """Take back the folder this request just made, when no run will use it.

        os.rmdir, never a recursive delete: it succeeds only while the folder is
        still empty, so it can never carry data off with it, and it declines by
        design if staging had already copied something in. Left behind, every
        refused run added an empty timestamped comparison to the project — and an
        empty comparison folder is precisely what used to capture the results
        pane by virtue of being the newest name in step2/.
        """
        if resume:
            return  # not ours to remove; it predates this request
        try:
            os.rmdir(run_dir)
        except OSError:
            pass

    # What this run compares, named positively. The frontend sends `include`;
    # when it does not (an older client) fall back to "the whole database minus
    # the removal tiers", which is what the code did before and is still correct
    # for a client that cannot express an allow-list.
    db_list = db_entries(vcf_source_dir)
    db_samples = [e.sample for e in db_list]
    # Ticked samples the reference's remove list holds back through a file-name
    # spelling (X_zc.vcf, X_zc), as vsnp3 reads it: sample -> the entry. The
    # pane reads tier A the same way, so normally none of these is in `include`.
    ref_dropped: Dict[str, str] = {}
    # The names this request itself supplied, kept for the manifest below: it is
    # the only sample list a comparison folder may write down, because it is the
    # only one the person who started the run already had.
    asked: Optional[Set[str]] = None
    if payload.include is None:
        requested_samples = None
        expected_samples = sorted({
            s for s in db_samples
            if not vsnp3_would_remove(f"{s}_zc.vcf", set(effective_removals))
            and s not in set(effective_removals)
        })
    else:
        asked = {str(x).strip() for x in payload.include if str(x).strip()}
        known = set(db_samples)
        unknown = sorted(asked - known)
        if unknown:
            shown = ", ".join(unknown[:10]) + (f", +{len(unknown) - 10} more" if len(unknown) > 10 else "")
            _abandon_new_run_dir()
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{len(unknown)} sample(s) in this run are not in the comparison set: {shown}. "
                    "Rebuild the comparison set and try again."
                ),
            )
        # The removal tiers still apply on top of the allow-list: a sample the
        # reference blocklist forbids is not comparable just because it was
        # named. Tier B's panel exemption has already been applied upstream.
        #
        # Each tier as the pane reads it, so the run compares what the pane
        # counted. Tier A through every spelling vsnp3 gives a listed name (N,
        # N.vcf, N_zc.vcf): a reference list is written by hand, often as file
        # names. Tiers B and C by sample name only: the GUI writes them, one
        # sample per name, and a name there that happens to spell another
        # sample's file (S1_nanopore left out, S1_nanopore_zc.vcf ticked in) is
        # not a request to drop that sample. Ames HPC, 2026-12-15: three such
        # samples were ticked in, counted, and dropped by vsnp3, and the run was
        # refused on every try.
        for e in db_list:
            if e.sample in asked:
                hit = sorted(k for k in removal_keys(e.analyzable_name) if k in ref_block)
                if hit:
                    ref_dropped[e.sample] = hit[0]
        requested_samples = sorted(asked - set(effective_removals) - set(ref_dropped))
        expected_samples = list(requested_samples)

    # Copy the VCFs out of the persistent database into this dated run folder and
    # run vsnp3 against the COPIES, never the database itself. vsnp3_step2.py
    # deletes every VCF out of its -wd after ingesting them (they survive only
    # inside the vcf_starting_files zip it writes). If -wd pointed at
    # step2/vcf_database, each run would empty the cumulative collection. The DB
    # is the ongoing store for the project; only the dated folder is disposable.
    #
    # Only the VCFs this run will analyze are staged: vsnp3 parses every VCF in
    # its -wd BEFORE applying -remove_by_name, so staging the whole database
    # made a 10-sample comparison copy AND parse all 9,372 VCFs of the big
    # Ames project. stage_step2_vcfs skips exactly what vsnp3's removal would
    # drop; -remove_by_name is still passed below, so a skipped-vs-removed
    # disagreement can only cost time, never correctness.
    #
    # On resume the copy has already happened, and re-running it would be worse
    # than wasteful: stage_step2_vcfs skips by TODAY's exclusion set, so a
    # second pass over a folder vsnp3 has not yet read could add or withhold
    # samples the original dispatch did not choose. Take what is on disk as the
    # staged set, which is what vsnp3 will actually read from -wd.
    if resume:
        try:
            staged_vcf_names = sorted(
                p.name for p in run_dir.iterdir()
                if p.name.lower().endswith(_STEP2_STAGED_VCF_SUFFIXES)
            )
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to read the staged VCFs in {run_ts}: {exc}",
            )
        copied_vcfs, skipped_excluded = len(staged_vcf_names), 0
    else:
        try:
            copied_vcfs, skipped_excluded, staged_vcf_names = stage_step2_vcfs(
                vcf_source_dir, run_dir,
                removal_names=effective_removals,
                include_samples=requested_samples,
            )
        except ValueError as exc:
            # One sample, two VCFs in the database: they hold different calls
            # and directory order must not choose between them.
            _abandon_new_run_dir()
            raise HTTPException(status_code=400, detail=str(exc))
        except OSError as exc:
            # Deliberately not cleaned up: staging may have copied part of the
            # set before failing, and a partial folder is evidence, not litter.
            raise HTTPException(
                status_code=500,
                detail=f"Failed to stage VCFs into the run folder: {exc}",
            )
    if not copied_vcfs:
        if skipped_excluded:
            _abandon_new_run_dir()
            raise HTTPException(
                status_code=400,
                detail=(
                    f"All {skipped_excluded} VCFs in step2/vcf_database are excluded "
                    "by the current selection/exclusions — nothing to compare. "
                    "Tick a source or list at least one sample that is in the set."
                ),
            )
        _abandon_new_run_dir()
        raise HTTPException(
            status_code=400,
            detail=(
                "No VCFs in step2/vcf_database to compare. Run Step 1 and collect "
                "VCFs (or import VCFs) before starting Step 2."
            ),
        )

    # -remove_by_name, scoped to the run folder it applies to.
    #
    # effective_removals is a DATABASE-wide set, and on an allow-list run it is
    # dominated by "everything you did not tick" — so writing it out verbatim
    # put a workbook naming every other isolate in the project inside a folder
    # that compares ten. A removal name matching nothing that was staged is a
    # no-op (vsnp3 pops keys out of dataframes built from its own -wd glob), so
    # narrowing to the names that can actually bite changes what vsnp3 does not
    # at all: on an allow-list run the set comes out empty, no workbook is
    # written, and no -remove_by_name is passed. What survives is the case the
    # flag is still here for — the legacy denylist path, where the file lists
    # only names of VCFs sitting in this very folder.
    #
    # On an allow-list run only tier A goes to vsnp3. Tiers B and C have already
    # done their work by sample name — what they exclude was never staged — and
    # handed to vsnp3 they act through its file-name spellings instead, which
    # can drop a sample the run was asked for (see ref_dropped above). Tier A
    # stays as belt and braces; with ref_dropped applied it bites nothing.
    vsnp3_removals = sorted(ref_block) if asked is not None else effective_removals
    staged_removals = removals_that_bite(staged_vcf_names, vsnp3_removals)
    remove_arg = ""
    remove_file = run_dir / "remove_by_name.xlsx"
    if resume and remove_file.exists():
        # The original dispatch's list, matching the VCFs actually staged in this
        # folder. Overwriting it with today's exclusions would hand vsnp3 a
        # removal set that disagrees with the copies it is about to read.
        remove_arg = f" -remove_by_name {shlex.quote(str(remove_file))}"
    elif staged_removals:
        try:
            import pandas as pd  # vsnp3 env
            pd.DataFrame(staged_removals).to_excel(remove_file, header=False, index=False)
            remove_arg = f" -remove_by_name {shlex.quote(str(remove_file))}"
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Failed to build removal list: {exc}")
    # This run's edited samples — not the project's. The scan is over the whole
    # database, so a comparison folder used to carry the name of every sample
    # anyone had ever hand-edited, most of them nothing to do with this run. It
    # also made the pane's "edited samples included in this run" untrue for a
    # subset run. The project-wide summary still lives at step2/, which is where
    # the pane links; this copy answers for its own folder.
    _run_samples = {sample_of(n) for n in staged_vcf_names}
    _write_step2_edit_summary(
        run_dir,
        [s for s in _edited_samples_in_dir(vcf_source_dir) if s in _run_samples],
    )
    # Build Step 2 command with options
    step2_flags = []
    if payload.all_vcf:
        step2_flags.append("-a")
    if payload.no_filters:
        step2_flags.append("-n")
    if payload.find_new_filters:
        step2_flags.append("-i")
    if payload.hash_groups:
        step2_flags.append("-hash")
    if payload.show_groups:
        step2_flags.append("--show_groups")
    if payload.html_tree:
        step2_flags.append("-html_tree")
    if payload.dp:
        step2_flags.append("-dp")
    if payload.qual_threshold is not None and payload.qual_threshold != 150:
        step2_flags.append(f"-w {payload.qual_threshold}")
    if payload.n_threshold is not None and payload.n_threshold != 50:
        step2_flags.append(f"-x {payload.n_threshold}")
    if payload.mq_threshold is not None and payload.mq_threshold != 56:
        step2_flags.append(f"-y {payload.mq_threshold}")
    if payload.density_threshold is not None:
        step2_flags.append(f"--density_threshold {payload.density_threshold}")
    if payload.density_window is not None:
        step2_flags.append(f"--density_window {payload.density_window}")
    flags_str = " ".join(step2_flags)
    # -wd is the dated run folder holding the staged COPIES (see the copy loop
    # above), not step2/vcf_database — vsnp3 removes VCFs from its -wd, so the
    # cumulative database must never be handed to it directly.
    # -t was the one value on this line that was neither validated nor quoted.
    # The guard above only compares against refs when exactly one is inferred,
    # so an import-only project (empty step1/) reached here unchecked.
    # ---- Reconciliation: prove this is the run that was asked for -----------
    #
    # Every defect this gate exists for produced the same symptom — a run that
    # started cleanly, finished cleanly, and analysed the wrong samples. The
    # pane said 25, the folder held 26, vsnp3 reported 26, and nothing compared
    # those three numbers to each other. A tree is not self-evidently wrong the
    # way a crash is, so the disagreement was publishable.
    #
    # Done AFTER remove_by_name.xlsx is written, because what vsnp3 will read is
    # the staged files minus what that workbook drops. A mismatch is a bug in
    # this code, not a state a user can reach on purpose, so it refuses: the run
    # folder stays as evidence and no job is started. On resume the request's
    # own selection says nothing about a folder staged days ago, so the staged
    # files themselves are the requested set.
    recon_requested = (
        {sample_of(n) for n in staged_vcf_names} if resume else set(expected_samples)
    )
    reconciliation = _reconcile_run(run_dir, recon_requested, staged_removals)
    if not reconciliation["ok"]:
        c = reconciliation["counts"]
        raise HTTPException(
            status_code=500,
            detail=(
                "Refusing to start: the staged comparison does not match the samples this run "
                f"asked for (requested {c['requested']}, staged {c['staged']}, "
                f"readable by vsnp3 {c['analyzable']}). "
                + " | ".join(reconciliation["problems"])
                + f" The run folder {run_ts} has been left in place for inspection."
            ),
        )

    # Run the vsnp3 configured in Settings, by absolute path. A bare
    # "vsnp3_step2.py" resolves through PATH, which need not be that install,
    # and when the two differ nothing says so. Step 1 does the same.
    # ref_arg is `-t <folder>`,
    # resolved above from this app's reference locations.
    step2_exe = _require_vsnp3_script(cfg, "vsnp3_step2.py")
    cmd = f"{shlex.quote(str(step2_exe))} -wd {shlex.quote(str(run_dir))} {flags_str} {ref_arg}{remove_arg}"
    label_style = payload.label_style or "short"
    label_script = _build_tree_label_script(run_dir, cfg, label_style)
    if label_script:
        # The tree-tip re-labeling is cosmetic (FigTree labels/colors). It must
        # NOT decide the run's success: vsnp3 has already written the trees and
        # tables (and, per the vsnp3 per-group isolation patch, completes even
        # when individual groups are skipped). Keep vsnp3's own exit code
        # authoritative — run the label step only if vsnp3 succeeded (&&), but
        # swallow a label-step failure (|| echo …) so a cosmetic hiccup can't
        # mark a valid run "failed". The warning still lands in the job log.
        cmd = (
            f"{cmd} && {{ python {shlex.quote(str(label_script))} "
            f"|| echo 'WARN: tree tip re-labeling failed; trees/tables are valid and complete'; }}"
        )
    step2_env = build_env(cfg)
    if payload.bootstrap and payload.bootstrap > 0:
        step2_env["VSNP3_BOOTSTRAP"] = str(int(payload.bootstrap))

    # T-07: provenance dispatch. Writes pipeline_run record (linking step1
    # samples) and step2 run_metadata.json with frozen dispatch_state.
    # On shared projects, refuses to dispatch if any step1 sample is still
    # running (HTTP 409). On personal projects, warn-and-proceed via
    # consumed_step1_run_ids_complete: false in the pipeline_run record.
    #
    # A capture failure (DispatchFailed) must NOT stop the analysis: the
    # record describes the run, it is not a precondition for it. Failing here
    # used to 500 before the job even started — no Live Logs, nothing to
    # debug — over metadata. Warn loudly, tell the frontend, run anyway.
    prov_step2_run_id = None
    provenance_warning = ""
    try:
        prov_step2_run_id, _prov_pipeline_run_id = provenance_writer.dispatch_step2(
            cfg, project_dir, payload.reference,
            cli_command=cmd, cli_flags=step2_flags,
            user=_current_user(),
            ood_session_id=_ood_session_id(),
            is_shared=_is_shared_project(cfg, project_dir),
            resolved_vcf_db_folders=_resolved_vcf_db_folders(cfg),
            step2_run_dir=run_dir,
            staged_vcf_names=staged_vcf_names,
        )
    except provenance_writer.Step2DispatchBlocked as e:
        raise HTTPException(status_code=409, detail=str(e))
    except provenance_writer.DispatchFailed as e:
        provenance_warning = (
            f"Run-metadata (provenance) was not recorded for this run: {e}"
        )
        logger.warning("Step 2 provenance dispatch failed; run proceeds without "
                       "run_metadata.json: %s", e)
    except Exception as e:  # noqa: BLE001 — same case as Step 1's (see there)
        prov_step2_run_id = None
        provenance_warning = (
            f"Run-metadata (provenance) was not recorded for this run: {e}"
        )
        logger.exception("Step 2 provenance dispatch raised; run proceeds "
                         "without run_metadata.json")

    # The reconciliation, on disk beside the run. A tree that gets published and
    # questioned six months later needs a record of which samples went into it
    # that does not depend on re-deriving anything.
    #
    # It records THIS COMPARISON and nothing else. It used to carry
    # removed_by_name — the whole database-wide removal set — which on a
    # ten-sample run meant a file inside the comparison folder listing every
    # other isolate in the project by name. Those samples are not part of this
    # comparison; a folder that can be handed to a collaborator must not be the
    # thing that tells them what else is in the database. The one exclusion
    # worth keeping is the one the request itself named and a removal tier then
    # dropped: it can only contain names the requester already had, and a
    # sample that silently failed to make the run is exactly what a manifest is
    # for.
    excluded_from_request = (
        sorted(asked & (set(effective_removals) | set(ref_dropped))) if asked is not None else []
    )
    try:
        (run_dir / "comparison_manifest.json").write_text(
            json.dumps({
                "run_id": run_ts,
                "reference": payload.reference,
                "requested": reconciliation["requested"],
                "staged": reconciliation["staged"],
                "analyzed_by_vsnp3": reconciliation["analyzable"],
                "counts": reconciliation["counts"],
                "excluded_from_request": excluded_from_request,
            }, indent=2),
            encoding="utf-8",
        )
    except OSError as e:
        logger.warning("could not write comparison_manifest.json for %s: %s", run_ts, e)

    pgid_path = step2_dir / ".step2_pgid"

    def prov_finalize_cb(job_id, exit_code, started_at, finished_at):
        # Release the per-project lock so a finished/cancelled run frees the
        # project for the next dispatch. Best-effort; the .step2_job_id guard
        # (JobManager status) also stops treating it as active once terminal.
        for p in (pgid_path,):
            try:
                p.unlink()
            except OSError:
                pass
        # No dispatch record to finalize when dispatch itself failed (the run
        # was allowed to proceed provenance-less) — the lock release above
        # must still happen either way.
        if prov_step2_run_id is not None:
            job = job_manager.get_job(job_id)
            provenance_writer.finalize_step2(
                project_dir, prov_step2_run_id, exit_code, started_at, finished_at,
                step2_run_dir=run_dir,
                log_path=Path(job["log_path"]) if job else None,
            )

    def on_start_cb(job_id, pid):
        # Record the OS process-group id (== pid, via start_new_session) so the
        # per-project guard can detect a run orphaned by a backend restart.
        try:
            pgid_path.write_text(str(os.getpgid(pid)), encoding="utf-8")
        except OSError:
            pass

    # Provenance: drop a plain-text record of the exact step2 command into the
    # comparison folder (step2/<timestamp>/.provenance/), so the run folder
    # plainly shows what was executed — the companion to step1's per-sample file.
    provenance_writer.append_run_command(
        run_dir, "vsnp_gui_step2_run_cmd.txt",
        title="vsnp_gui - Step 2 (comparison / phylogeny)",
        command=cmd,
        working_dir=str(run_dir),
        tool="vsnp3_step2.py",
        extra_lines=[("reference", payload.reference)],
    )

    job_id = job_manager.start_job(
        name="step2",
        command=wrap_cmd(cfg, cmd),
        cwd=run_dir,
        env=step2_env,
        finalize_callback=prov_finalize_cb,
        category="step2",
        max_concurrent=_step2_max_concurrent(),
        on_start=on_start_cb,
        log_path=_step2_log_path(run_dir),
    )
    # Record the active job and the current run so the frontend can auto-select
    # it (and so the per-project guard survives a page reload / backend restart).
    job_id_path.write_text(job_id, encoding="utf-8")
    (step2_dir / ".current_run").write_text(run_ts, encoding="utf-8")
    # Snapshot the initial status (may already be "queued" if the global cap is
    # full) so the GUI can show Queued vs Running immediately.
    snap = job_manager.get_job(job_id) or {}
    # Report what will actually be excluded/compared so the UI can confirm the
    # run matches intent (and warn if it doesn't) instead of trusting a caption.
    try:
        vcf_total = sum(1 for p in vcf_source_dir.iterdir()
                        if p.name.endswith((".vcf", ".vcf.gz")))
    except OSError:
        vcf_total = 0
    excluded_count = len(effective_removals)
    # How many Step 1 exclusions were overridden because the accession is in a
    # reference panel (so the UI can explain the count).
    panel_exempt_count = len(
        (set(_read_step1_exclusions(step2_dir)) | {str(s).strip() for s in (payload.step1_exclude or []) if str(s).strip()})
        & panel_accessions
    )
    return {
        "job_id": job_id,
        "run_id": run_ts,
        # The folder itself, the job's working directory: what the GUI shows
        # beside Run and copies, so the location someone is sent is exactly the
        # comparison, not the step2/ folder it sits in.
        "run_dir": str(run_dir),
        "status": snap.get("status", "running"),
        "excluded_count": excluded_count,
        "blocklist_count": len(ref_block),
        "panel_exempt_count": panel_exempt_count,
        "vcf_total": vcf_total,
        # Exactly what vsnp3 will analyse — reconciled against the staged
        # folder and vsnp3's own discovery rule, not "how many files we copied"
        # (which counted .vcf.gz entries vsnp3 never opens).
        "comparison_count": reconciliation["counts"]["analyzable"],
        "staged_count": copied_vcfs,
        "comparison_samples": reconciliation["analyzable"],
        # Ticked samples the run left out anyway, each with why. Normally
        # empty: the pane applies the same lists before it sends `include`. A
        # sample here means the pane and the lists disagreed (a list changed
        # after the pane read it), and the GUI names it rather than let a run
        # of 97 pass for the 100 on screen.
        "left_out": _left_out_of_request(
            asked if not resume else None, ref_dropped, ref_block, step1_names, build_names),
        # Non-empty when the run started WITHOUT a provenance record (T-07
        # dispatch failed). The run itself is unaffected; the UI shows this
        # as a warning note, never as a blocking error.
        "provenance_warning": provenance_warning,
    }


def _left_out_of_request(asked, ref_dropped, ref_block, step1_names, build_names) -> List[Dict[str, str]]:
    """The samples a run was asked for and does not compare, each with why,
    in the order a person would look: the reference's remove list, then Step 1
    Results, then the sample list."""
    if not asked:
        return []
    out: List[Dict[str, str]] = []
    for s in sorted(asked):
        if s in ref_dropped:
            why = f"on the reference's remove_from_analysis list as {ref_dropped[s]}"
        elif s in ref_block:
            why = "on the reference's remove_from_analysis list"
        elif s in step1_names:
            why = "excluded in Step 1 Results"
        elif s in build_names:
            why = "left out in the sample list"
        else:
            continue
        out.append({"sample": s, "reason": why})
    return out


@app.get("/api/jobs")
def jobs_list():
    """Suite-management contract: expose active/queued jobs conservatively.

    The consolidated dashboard checks this endpoint before restart, shutdown,
    or tool updates so it never orphans a vSNP analysis.
    """
    return job_manager.list_jobs()


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _step2_slots_report() -> Dict[str, Any]:
    """Who holds the Step 2 run slots, and who waits for one.

    A run showed "Queued… will start when a run slot is free" with no way to
    learn which run held the slot, in which project, or for how long — one
    sat queued for 2 h 45 m on the Ames HPC behind a run nobody could see from
    its project. The holders are named here, with whether each one's process
    group is still alive, so the GUI can say what the run waits for and offer
    to stop it. Holders include a run whose process has exited but whose
    finalize callback is still writing provenance (status terminal): the slot
    is still held, so the queue still waits for it.
    """
    def describe(job: Dict[str, Any]) -> Dict[str, Any]:
        cwd = job.get("cwd") or ""
        p = Path(cwd) if cwd else None
        run_id = p.name if p is not None else ""
        # The run's working directory is <root>/<project>/step2/<run_id>.
        project = p.parent.parent.name if p is not None and p.parent.name == "step2" else ""
        pid = job.get("pid")
        alive = None
        if job.get("status") == "running" and pid:
            try:
                alive = _pgid_alive(int(pid))
            except (TypeError, ValueError):
                alive = None
        return {
            "job_id": job.get("id"),
            "status": job.get("status"),
            "project": project,
            "run_id": run_id,
            "run_dir": cwd,
            "queued_at": job.get("queued_at") or "",
            "started_at": job.get("started_at") or "",
            "alive": alive,
        }
    holders = job_manager.slot_holders("step2")
    queued = [j for j in job_manager.list_jobs()
              if j.get("category") == "step2" and j.get("status") == "queued"]
    queued.sort(key=lambda j: j.get("queued_at") or "")
    return {
        "max_concurrent": job_manager.slot_limit("step2") or _step2_max_concurrent(),
        "holders": [describe(j) for j in holders],
        "queued": [describe(j) for j in queued],
    }


@app.get("/api/step2/slots")
def step2_slots():
    """The Step 2 run slots: the cap, the runs holding one (across every
    project this backend serves) and the runs waiting for one."""
    return _step2_slots_report()


@app.get("/api/projects/{project}/step2/active")
def step2_active(project: str):
    """Return the active (running or queued) Step 2 job for this project, if any.

    The Step 2 job id normally lives only in browser state (set at launch), so a
    page reload mid-run loses the Run/Stop UI. This lets the GUI rehydrate that
    state from the server (the source of truth). `controllable` is true when the
    JobManager still owns the job (so Stop works); false for a run orphaned by a
    backend restart (still alive on the box, but not stoppable via the API).
    Returns {"job_id": None} when nothing is active.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    job_id = _step2_active_job(step2_dir)
    if not job_id:
        return {"job_id": None}
    job = job_manager.get_job(job_id)
    controllable = bool(job and job.get("status") in ("running", "queued"))
    status = job.get("status") if job else "running"
    run_id = ""
    cur = step2_dir / ".current_run"
    if cur.exists():
        try:
            run_id = cur.read_text(encoding="utf-8").strip()
        except OSError:
            run_id = ""
    started_at = (job.get("started_at") or job.get("queued_at") or "") if job else ""
    # The running comparison's folder, so a reload mid-run still shows (and can
    # copy) where it is being written. Two stats, and only while a job is active;
    # the listing only for a resumed pre-2026-06 folder the stats cannot name,
    # the same fallback _resolve_step2_output_dir takes.
    named = _step2_named_run_dir(step2_dir, run_id)
    if named is None and run_id:
        named = _step2_run_dirs(step2_dir).get(run_id)
    return {
        "job_id": job_id,
        "run_id": run_id,
        "run_dir": str(named) if named is not None else "",
        "status": status,
        "controllable": controllable,
        "started_at": started_at,
    }


@app.post("/api/jobs/{job_id}/stop")
def job_stop(job_id: str):
    """Cancel a running job. Signals the whole process group (SIGTERM, then
    SIGKILL after a grace period) so a step1 batch and every vsnp3 worker it
    spawned are torn down together. Samples already finished keep their outputs;
    in-flight samples are left partial and report as unknown/error on the next
    status poll. Returns 404 for an unknown job, 409 if it is not running."""
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if not job_manager.stop_job(job_id):
        raise HTTPException(status_code=409, detail="Job is not running")
    return {"job_id": job_id, "stopped": True}


@app.get("/api/jobs/{job_id}/events")
def job_events(job_id: str):
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    log_path = Path(job["log_path"])
    # T-05: for step1 batch jobs, also tail every per-sample run_step1.log so
    # the GUI shows live bwa/samtools/etc output during the long part of the
    # run, not just the bash-batch coordination noise. Other job types (step2,
    # SRA, genome download) keep the original single-log behavior.
    is_step1 = job.get("name") == "step1"
    step1_dir = Path(job["cwd"]) if is_step1 and job.get("cwd") else None
    batch_prefix = "[batch] " if is_step1 else ""

    def event_stream():
        offsets: Dict[Path, int] = {}
        sample_offsets: Dict[Path, int] = {}

        def discover_step1_samples() -> None:
            if not (is_step1 and step1_dir and step1_dir.is_dir()):
                return
            try:
                children = sorted(step1_dir.iterdir())
            except OSError:
                return
            for child in children:
                if not child.is_dir():
                    continue
                slog = child / "run_step1.log"
                if slog.exists() and slog not in sample_offsets:
                    sample_offsets[slog] = 0

        def emit_new(path: Path, offset_dict: Dict[Path, int], prefix: str):
            try:
                size = path.stat().st_size
            except OSError:
                return
            last = offset_dict.get(path, 0)
            if size <= last:
                return
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(last)
                    chunk = f.read(size - last)
            except OSError:
                return
            offset_dict[path] = size
            for line in chunk.splitlines():
                yield f"data: {prefix}{line}\n\n"

        def drain_all():
            if log_path.exists():
                yield from emit_new(log_path, offsets, batch_prefix)
            if is_step1:
                discover_step1_samples()
                for slog in sorted(sample_offsets.keys()):
                    sample = slog.parent.name
                    yield from emit_new(slog, sample_offsets, f"[{sample}] ")

        while True:
            yield from drain_all()
            j = job_manager.get_job(job_id)
            if j and j["status"] in {"succeeded", "failed", "cancelled"}:
                # Catch anything written between the last poll and process exit.
                yield from drain_all()
                yield f"data: [job:{j['status']}]\n\n"
                break
            time.sleep(0.5)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# Plain (non-streaming) log + status in ONE GET — polled by the UI.
#
# The SSE route above stays for anything still listening, but the UI no longer
# uses it. Behind an Open OnDemand /rnode Apache reverse proxy a held-open SSE
# connection is hazardous: the proxy hands the SSE buffer back as the body of
# concurrent sibling GETs, so a status poll arrives as log text, JSON parsing
# fails, and a run that succeeded is reported "failed". The same proxy truncates
# buffered responses at roughly 43.5 KB. A plain GET returning BOTH the recorded
# status (from the real exit code) and the current log text, tail-truncated well
# under that ceiling, drives status and live-ish logs from one proxy-safe poll
# loop. Pattern from mhc_gui, which polled from the start and never had the bug;
# the 30000-char tail is the value field-tested behind that proxy (ICAR-NIVEDI).
#
# For a Step 1 batch job the payload merges what the SSE route multiplexed: the
# batch log ("[batch] " prefix) followed by every per-sample run_step1.log
# ("[<sample>] " prefix). The SSE interleaved those by arrival time; a snapshot
# cannot, so samples are ordered by LAST WRITE — the tail, which is what the
# pane shows, is then the sample actually running.
# ---------------------------------------------------------------------------
_LOGTEXT_MAX_CHARS = 30000


def _job_logtext_payload(job: Dict[str, Any]) -> Dict[str, Any]:
    """The /logtext body for one job record. Kept apart from the route so the
    offline test (test_job_logtext.py) can drive it without an HTTP stack."""
    def read(path: Path) -> List[str]:
        try:
            return path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []

    is_step1 = job.get("name") == "step1"
    parts: List[str] = []
    lp = job.get("log_path")
    if lp and Path(lp).is_file():
        prefix = "[batch] " if is_step1 else ""
        parts.extend(prefix + line for line in read(Path(lp)))
    step1_dir = Path(job["cwd"]) if is_step1 and job.get("cwd") else None
    if step1_dir is not None and step1_dir.is_dir():
        slogs = []
        try:
            for child in step1_dir.iterdir():
                slog = child / "run_step1.log"
                if child.is_dir() and slog.is_file():
                    try:
                        slogs.append((slog.stat().st_mtime, child.name, slog))
                    except OSError:
                        continue
        except OSError:
            pass
        for _mtime, sample, slog in sorted(slogs):
            parts.extend(f"[{sample}] {line}" for line in read(slog))
    text = "\n".join(parts)
    truncated = len(text) > _LOGTEXT_MAX_CHARS
    if truncated:
        text = "...(earlier log truncated)...\n" + text[-_LOGTEXT_MAX_CHARS:]
    return {
        "status": job.get("status"),
        "exit_code": job.get("exit_code"),
        "log": text,
        "truncated": truncated,
    }


@app.get("/api/jobs/{job_id}/logtext")
def job_logtext(job_id: str):
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return _job_logtext_payload(job)


@app.get("/api/preflight")
def preflight(debug: bool = Query(False)):
    cfg = load_config()
    vsnp3_path = cfg.get("vsnp3_path", "").strip()
    if not vsnp3_path:
        raise HTTPException(status_code=400, detail="vSNP3 path is not set")
    vsnp3_dir = Path(vsnp3_path)
    if not vsnp3_dir.is_dir():
        raise HTTPException(status_code=400, detail=f"vSNP3 path not found: {vsnp3_path}")
    check_code = (
        "import importlib.util, json; "
        "mods=['pandas','Bio']; "
        "missing=[m for m in mods if importlib.util.find_spec(m) is None]; "
        "issues=[]; "
        "print(json.dumps({'missing': missing, 'checked': mods, 'issues': issues}))"
    )
    debug_code = (
        "import importlib.util, json, sys, site; "
        "mods=['pandas','Bio']; "
        "result={m: bool(importlib.util.find_spec(m)) for m in mods}; "
        "print(json.dumps({"
        "'executable': sys.executable, "
        "'site': site.getsitepackages(), "
        "'modules': result"
        "}))"
    )
    code = debug_code if debug else check_code
    cmd_list = conda_python_cmd(cfg, code)
    result = subprocess.run(cmd_list, text=True, capture_output=True)
    if debug:
        return {
            "cmd": " ".join(cmd_list),
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    if result.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Preflight failed: {result.stderr.strip()}")
    try:
        return json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail=f"Preflight output parse failed: {result.stdout.strip()}")


# ---------------------------------------------------------------------------
# Step 1 Results (QC summary) scan orchestration.
#
# The scan itself lives in app/qc_scan.py and runs as a subprocess: it parses
# every <sample>/*_stats.xlsx (openpyxl, in parallel), keeps a per-file cache
# in <step1>/.qc_stats_cache.json so a revisit parses only what changed, and
# streams "P <done> <total>" progress lines. Here one background thread owns
# the scan per step1 dir, and /qc_summary answers instantly with either the
# finished rows (kept in memory per backend process) or a progress snapshot
# the frontend polls. The previous design — one blocking request that
# pd.read_excel'd every workbook, sequentially, on every visit — took 15+
# minutes on an 8000-sample project and died in the OOD proxy's ~60 s read
# timeout, so the pane showed "Loading..." forever with nothing arriving.
_QC_SCANNER = Path(__file__).resolve().parent / "qc_scan.py"
_QC_STATE_LOCK = threading.Lock()
_QC_SCANS: Dict[str, Dict[str, Any]] = {}  # str(step1_dir) -> scan state
# Finished row sets are tens of MB for the biggest projects; keep only the
# most recently used ones in memory. The on-disk cache makes a re-scan of an
# evicted project a matter of seconds, not minutes.
_QC_KEEP_READY = 4


def _qc_run_scanner(scan_dir: Path, direct: bool = False, progress_cb=None,
                    index: Optional[Dict[str, list]] = None) -> List[Dict[str, Any]]:
    """Run one qc_scan.py subprocess to completion and return its rows.
    progress_cb (if given) receives (done, total) as the scan advances.
    `index`, when given, is {workbook path: [mtime_ns, size]} — what the scan
    would otherwise discover by listing every sample dir — handed over in a
    temp file so the subprocess reads nothing the backend already knows."""
    out_fd, out_path = tempfile.mkstemp(prefix="qc_scan_", suffix=".json")
    os.close(out_fd)
    cmd = [sys.executable, str(_QC_SCANNER), str(scan_dir), "--out", out_path]
    if direct:
        cmd.append("--direct")
    index_path = None
    if index is not None:
        idx_fd, index_path = tempfile.mkstemp(prefix="qc_scan_index_", suffix=".json")
        with os.fdopen(idx_fd, "w", encoding="utf-8") as fh:
            json.dump(index, fh)
        cmd += ["--index", index_path]
    err_file = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
    try:
        # stderr goes to a file, not a pipe: we block reading stdout for the
        # progress stream, and a stderr pipe filling up (openpyxl warns per
        # workbook) would deadlock the scan.
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=err_file, text=True
        )
        for line in proc.stdout:
            parts = line.split()
            if len(parts) == 3 and parts[0] == "P" and progress_cb is not None:
                try:
                    progress_cb(int(parts[1]), int(parts[2]))
                except ValueError:
                    pass
        rc = proc.wait()
        if rc != 0:
            err_file.seek(0)
            tail = "\n".join(err_file.read().strip().splitlines()[-8:])
            raise RuntimeError(tail or f"scanner exited {rc}")
        with open(out_path, encoding="utf-8") as fh:
            return json.load(fh).get("rows", [])
    finally:
        err_file.close()
        for stale in (out_path, index_path):
            if stale:
                try:
                    os.unlink(stale)
                except OSError:
                    pass


def _qc_evict_lru() -> None:
    """Drop finished row sets beyond the LRU budget. Call under the lock."""
    ready = [(k, s) for k, s in _QC_SCANS.items() if s.get("status") == "ready"]
    ready.sort(key=lambda kv: kv[1].get("used_at", 0.0))
    for k, _ in ready[: max(0, len(ready) - _QC_KEEP_READY)]:
        _QC_SCANS.pop(k, None)


def _qc_start_scan(step1_dir: Path) -> Dict[str, Any]:
    """Start the background scan for one step1 dir, or join the running one."""
    key = str(step1_dir)
    with _QC_STATE_LOCK:
        state = _QC_SCANS.get(key)
        if state is not None and state["status"] == "scanning":
            return state
        state = {
            "status": "scanning",
            "done": 0,
            "total": None,
            "rows": None,
            "error": "",
            "scanned_at": None,
            "used_at": time.time(),
        }
        _QC_SCANS[key] = state

    def _progress(done: int, total: int) -> None:
        state["done"], state["total"] = done, total

    def _worker() -> None:
        try:
            # Every stats workbook and its signature, from the Step 1 index:
            # the listing this switch's other requests share, and nothing
            # re-read for a sample dir whose mtime has not moved. Without it
            # the scan listed and stat()ed every sample dir on every fresh
            # backend, 16,000 round trips before it could say "nothing to do".
            try:
                index = step1_index.stats_sigs(step1_dir)
            except Exception:
                index = None
            rows = _qc_run_scanner(step1_dir, progress_cb=_progress, index=index)
            # The scan may have rewritten its cache file in step1/.
            step1_index.touched(step1_dir)
        except Exception as exc:
            state["error"] = str(exc)
            state["status"] = "error"
            return
        state["rows"] = rows
        state["scanned_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        state["status"] = "ready"
        with _QC_STATE_LOCK:
            state["used_at"] = time.time()
            _qc_evict_lru()

    threading.Thread(
        target=_worker, daemon=True, name=f"qc-scan:{step1_dir.parent.name}"
    ).start()
    return state


def _qc_rows_blocking(step1_dir: Path) -> List[Dict[str, Any]]:
    """Rows for endpoints that need the finished set within one request
    (reference_lock, CSV/XLSX downloads). Instant when a scan has already
    completed; otherwise waits on one (fast when the on-disk cache is warm)."""
    key = str(step1_dir)
    state = _QC_SCANS.get(key)
    if state is None or state["status"] == "error":
        state = _qc_start_scan(step1_dir)
    while state["status"] == "scanning":
        time.sleep(0.3)
    if state["status"] == "error":
        detail = state["error"]
        with _QC_STATE_LOCK:
            _QC_SCANS.pop(key, None)  # next request retries
        raise HTTPException(status_code=500, detail=f"QC summary failed: {detail}")
    with _QC_STATE_LOCK:
        state["used_at"] = time.time()
    return state["rows"] or []


def _qc_apply_filters(
    rows: List[Dict[str, Any]],
    start: Optional[str],
    end: Optional[str],
    q: Optional[str],
    aliases=None,
) -> List[Dict[str, Any]]:
    """Date-range / name filter for the download endpoints — the same rule the
    old embedded scan applied via the QC_START / QC_END / QC_Q env vars.

    The name test also accepts the other name a sample goes by (``aliases``,
    a name_aliases index): the Step 1 Results table in the browser matches a
    typed metadata name, and an export of "what I am looking at" has to keep
    the same rows.
    """
    start = (start or "").strip()
    end = (end or "").strip()
    q = (q or "").strip().lower()

    def _name_hit(sample: str) -> bool:
        if q in sample.lower():
            return True
        return bool(aliases) and any(q in other.lower() for other in aliases.counterparts(sample))

    def _keep(row: Dict[str, Any]) -> bool:
        rd = str(row.get("_run_date") or "")[:10]
        if start and (not rd or rd < start):
            return False
        if end and (not rd or rd > end):
            return False
        if q and not _name_hit(str(row.get("_sample", ""))):
            return False
        return True

    return [r for r in rows if _keep(r)]


def _qc_rows_for_export(project_dir: Path, step1_dir: Path) -> List[Dict[str, Any]]:
    """The finished rows for the CSV/XLSX exports, with the FMDV columns the
    Results table shows (serotype, lineage, identity, genome and VP1 called)
    added in FMDV mode. A copy: the cached rows stay as the scanner left them."""
    rows = [dict(r) for r in _qc_rows_blocking(step1_dir)]
    mode = _project_mode(project_dir)
    imports = seq_import.import_records(step1_dir)
    rows.extend(_imported_sequence_rows(rows, step1_dir, imports, mode))
    _flag_imported_rows(rows, imports)
    if mode == "fmdv":
        _fmdv_flag_qc_rows(rows, step1_dir)
    return rows


def _qc_table(rows: List[Dict[str, Any]]) -> Tuple[List[str], List[List[Any]]]:
    """Rows as a rectangular table for the CSV/XLSX exports: columns in
    first-seen order (what pandas.DataFrame produced), _file dropped,
    _run_date renamed run_date."""
    cols: List[str] = []
    for row in rows:
        for k in row:
            if k != "_file" and k not in cols:
                cols.append(k)
    header = ["run_date" if c == "_run_date" else c for c in cols]
    data = [[row.get(c) for c in cols] for row in rows]
    return header, data


def qc_summary(project: str, refresh: int = 0):
    """Step 1 Results rows. Non-blocking: while a scan runs this returns
    {"status": "scanning", "done", "total"} for the frontend to poll; when
    finished, {"status": "ready", "rows": [...]}. Pass refresh=1 to rescan a
    project whose rows are already in memory — new/changed stats files are
    parsed, everything unchanged comes from the per-file cache in seconds."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    if not step1_dir.exists():
        raise HTTPException(status_code=404, detail="Step1 directory not found")
    key = str(step1_dir)
    state = _QC_SCANS.get(key)
    if state is None or state["status"] == "error" or (refresh and state["status"] == "ready"):
        if refresh:
            # Refresh means "look again": the shared listing must not answer
            # from a few seconds ago.
            step1_index.invalidate(step1_dir)
        if state is not None and state["status"] == "error":
            with _QC_STATE_LOCK:
                if _QC_SCANS.get(key) is state:
                    _QC_SCANS.pop(key, None)
        state = _qc_start_scan(step1_dir)
    if state["status"] == "scanning":
        return {"status": "scanning", "done": state["done"], "total": state["total"]}
    if state["status"] == "error":
        raise HTTPException(status_code=500, detail=f"QC summary failed: {state['error']}")
    with _QC_STATE_LOCK:
        state["used_at"] = time.time()
    # Annotate a copy: verdicts depend on thresholds the user can edit, and
    # the cached rows must stay pristine for the CSV/XLSX exports. The copy
    # leaves out keys starting with "_sa" (_sample), which FastAPI's encoder
    # has always dropped from the body — see _plain_json. The Results table
    # keys its rows on `sample`.
    rows = [{k: v for k, v in r.items() if not k.startswith("_sa")}
            for r in state["rows"] or []]
    mode = _project_mode(project_dir)
    imports = seq_import.import_records(step1_dir)
    rows.extend(_imported_sequence_rows(rows, step1_dir, imports, mode))
    _flag_imported_rows(rows, imports)
    if mode == "fmdv":
        _fmdv_flag_qc_rows(rows, step1_dir)
    _annotate_qc_rows(rows, _resolve_qc_thresholds(cfg, project_dir))
    return {
        "status": "ready",
        "rows": rows,
        "scanned_at": state["scanned_at"],
        "count": len(rows),
    }


@app.get("/api/projects/{project}/qc_summary")
def qc_summary_route(project: str, refresh: int = 0):
    """The route: qc_summary's answer, rendered without FastAPI's encoder (see _plain_json)."""
    return _plain_json(qc_summary(project, refresh))


@app.get("/api/projects/{project}/qc_summary.csv")
def qc_summary_csv(
    project: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    q: Optional[str] = None,
):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    if not step1_dir.exists():
        raise HTTPException(status_code=404, detail="Step1 directory not found")
    rows = _qc_apply_filters(_qc_rows_for_export(project_dir, step1_dir), start, end, q,
                             aliases=_project_aliases(project_dir, cfg))
    if not rows:
        return Response(content="", media_type="text/csv")
    header, data = _qc_table(rows)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in data:
        writer.writerow(["" if v is None else v for v in row])
    return Response(content=buf.getvalue(), media_type="text/csv")


@app.get("/api/projects/{project}/qc_summary.xlsx")
def qc_summary_xlsx(
    project: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    q: Optional[str] = None,
):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    if not step1_dir.exists():
        raise HTTPException(status_code=404, detail="Step1 directory not found")
    rows = _qc_apply_filters(_qc_rows_for_export(project_dir, step1_dir), start, end, q,
                             aliases=_project_aliases(project_dir, cfg))
    header, data = _qc_table(rows)
    from openpyxl import Workbook  # ships with the env's pandas

    wb = Workbook(write_only=True)
    ws = wb.create_sheet()
    ws.append(header)
    for row in data:
        ws.append(
            [v if v is None or isinstance(v, (int, float, str, bool)) else str(v) for v in row]
        )
    buf = io.BytesIO()
    wb.save(buf)
    content = buf.getvalue()
    # Kept alongside the project like before; best-effort on read-only trees.
    try:
        (step1_dir / "combined_excelworksheets.xlsx").write_bytes(content)
    except OSError:
        pass
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.post("/api/posthoc/step1/scan")
def posthoc_step1_scan(payload: PosthocScanRequest):
    """Scan arbitrary Step-1-style folders for stats rows. Uses the same
    scanner (and per-folder .qc_stats_cache.json) as the Results pane, so
    re-loading a folder parses only new/changed workbooks."""
    cfg = load_config()
    folders = [Path(p).expanduser() for p in payload.folders]
    if not folders:
        return []
    rows: List[Dict[str, Any]] = []
    for folder in folders:
        if not folder.is_dir():
            continue
        try:
            folder_rows = _qc_run_scanner(folder, direct=True)
        except (RuntimeError, OSError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=500, detail=f"Post-hoc scan failed for {folder}: {exc}")
        for row in folder_rows:
            f = str(row.get("_file") or "")
            sample_dir = os.path.dirname(f)
            step1_dir = os.path.dirname(sample_dir)
            row["_sample_dir"] = sample_dir
            row["_step1_dir"] = step1_dir
            row["_project"] = os.path.basename(os.path.dirname(step1_dir))
            sample = row.get("_sample") or ""
            edits_dir = Path(sample_dir) / "vcf_edits"
            patched = ""
            if edits_dir.is_dir():
                candidates = sorted(
                    (c for c in edits_dir.glob("*.vcf*") if not c.name.endswith(".tbi")),
                    key=lambda p: p.stat().st_mtime,
                )
                if candidates:
                    patched = str(candidates[-1])
            edit_log = edits_dir / f"{sample}_patchlog.jsonl"
            row["_patched_vcf"] = patched
            row["_edit_log"] = str(edit_log) if edit_log.exists() else ""
            row["_edited"] = bool(patched) and edit_log.exists()
            rows.append(row)
    # Newest run per (project, sample) across every folder scanned.
    latest: Dict[tuple, Dict[str, Any]] = {}
    for row in rows:
        key = (row.get("_project"), row.get("_sample"))
        rd = row.get("_run_date", "") or ""
        if key not in latest or rd > (latest[key].get("_run_date", "") or ""):
            latest[key] = row
    # Post-hoc rows aggregate across many projects, so per-project overrides
    # don't apply cleanly here — annotate with cfg-resolved thresholds only.
    return _annotate_qc_rows(list(latest.values()), _resolve_qc_thresholds(cfg))


@app.post("/api/posthoc/step1/resolve_samples")
def posthoc_resolve_samples(payload: PosthocResolveRequest):
    cfg = load_config()
    samples = [s.strip() for s in payload.samples if s and s.strip()]
    if not samples:
        raise HTTPException(status_code=400, detail="Samples are required")
    roots = payload.roots or []
    if roots:
        root_dirs = [Path(r).expanduser() for r in roots]
    else:
        projects_root = Path(cfg["projects_root"])
        root_dirs = list(projects_root.glob("*/step1"))
    found = []
    missing = []
    for sample in samples:
        hit = None
        for root in root_dirs:
            candidate = root / sample
            if candidate.is_dir():
                hit = candidate
                break
        if hit:
            step1_dir = hit.parent
            found.append({
                "sample": sample,
                "sample_dir": str(hit),
                "step1_dir": str(step1_dir),
                "project": step1_dir.parent.name
            })
        else:
            missing.append(sample)
    return {"found": found, "missing": missing}


@app.get("/api/posthoc/tools")
def posthoc_tools():
    cfg = load_config()
    tool_bin = str(_tool_bin_dir(cfg) or "")
    tools = []
    for tool in posthoc_list_tools():
        status = posthoc_tool_status(tool, tool_bin)
        tools.append({
            "id": tool.tool_id,
            "label": tool.label,
            "description": tool.description,
            "requires": tool.requires,
            "outputs": tool.outputs,
            "available": status["available"],
            "missing": status["missing"],
            "requirements": status["requirements"],
        })
    return tools


@app.post("/api/projects/{project}/posthoc/run")
def posthoc_run(project: str, payload: PosthocRunRequest):
    cfg = load_config()
    tool = posthoc_get_tool(payload.tool)
    if not tool:
        raise HTTPException(status_code=404, detail="Unknown posthoc tool")
    status = posthoc_tool_status(tool, str(_tool_bin_dir(cfg) or ""))
    if not status["available"]:
        raise HTTPException(status_code=400, detail=f"Missing dependencies: {', '.join(status['missing'])}")
    project_dir = Path(cfg["projects_root"]) / project
    step2_dir = project_dir / "step2"
    # Groups live under a timestamped run dir (step2/<run_id>/<group>), so
    # resolve the run the group belongs to instead of assuming step2/<group>.
    output_dir = _resolve_step2_output_dir(step2_dir, payload.run_id)
    group_dir = output_dir / payload.group
    if not group_dir.exists():
        raise HTTPException(status_code=404, detail=f"Group not found: {payload.group}")
    lock_path = _posthoc_lock_path(group_dir, tool.tool_id)
    _posthoc_clear_stale_lock(lock_path)
    if lock_path.exists():
        raise HTTPException(status_code=409, detail="Posthoc job already running for this group")
    # Results land in the group folder itself, beside the alignment they were
    # computed from. A run that predates this writes into posthoc/; a re-run of
    # that same group writes up here, and the status lookups read both.
    stats_path = group_dir / tool.stats_file
    scope = (payload.scope or "all").lower()
    if tool.tool_id == "snp_analysis":
        cmd = _posthoc_snp_analysis_command(
            group_dir,
            payload.group,
            group_dir,
            str(_tool_bin_dir(cfg) or ""),
            scope,
            metadata_file=_project_metadata_file(project_dir, cfg),
        )
    else:
        cmd = _posthoc_stub_command(cfg, stats_path, payload.group, tool.tool_id)
    backend_root = Path(__file__).resolve().parent.parent
    job_id = job_manager.start_job(
        name=f"posthoc:{tool.tool_id}:{project}:{payload.group}",
        command=cmd,
        cwd=backend_root,
    )
    lock_path.write_text(job_id, encoding="utf-8")
    return {"job_id": job_id, "group": payload.group, "tool": tool.tool_id, "outputs": tool.outputs}


@app.get("/api/projects/{project}/posthoc/status")
def posthoc_status(project: str, group: str, tool: str = "snp_analysis", run_id: Optional[str] = Query(None)):
    cfg = load_config()
    tool_obj = posthoc_get_tool(tool)
    if not tool_obj:
        raise HTTPException(status_code=404, detail="Unknown posthoc tool")
    step2_dir = Path(cfg["projects_root"]) / project / "step2"
    output_dir = _resolve_step2_output_dir(step2_dir, run_id)
    group_dir = output_dir / group
    if not group_dir.exists():
        raise HTTPException(status_code=404, detail=f"Group not found: {group}")
    lock_path = _posthoc_lock_path(group_dir, tool_obj.tool_id)
    _posthoc_clear_stale_lock(lock_path)
    return _posthoc_group_state(group_dir, tool_obj, lock_path)


@app.get("/api/projects/{project}/posthoc/status_all")
def posthoc_status_all(project: str, tool: str = "snp_analysis", run_id: Optional[str] = Query(None)):
    """Every group's posthoc status in ONE response.

    The per-group endpoint above stays for older frontends, but one request per
    group meant a 63-group comparison cost 63 round trips through the OnDemand
    proxy per Step 2 Results load — and again every 3 seconds while a
    SNP-distance job was polled, with each request re-resolving the output dir.
    Here the dir resolves once and one pass over its group folders answers for
    all of them. Purely additive; the response value per group is identical to
    what /posthoc/status returns.
    """
    cfg = load_config()
    tool_obj = posthoc_get_tool(tool)
    if not tool_obj:
        raise HTTPException(status_code=404, detail="Unknown posthoc tool")
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    if not step2_dir.exists():
        return {"groups": {}}
    output_dir = _resolve_step2_output_dir(step2_dir, run_id)
    group_dirs: List[Tuple[str, Path]] = []
    try:
        with os.scandir(output_dir) as it:
            for entry in it:
                name = entry.name
                if (name in _STEP2_NON_GROUP_DIRS or name.startswith(".")
                        or _STEP2_STAMP_ONLY_RE.match(name)):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                group_dirs.append((name, Path(entry.path)))
    except OSError:
        return {"groups": {}}

    def _state(item: Tuple[str, Path]) -> Tuple[str, Dict[str, Any]]:
        name, group_dir = item
        # One listing of the group folder stands in for the twenty-odd
        # existence checks the state used to make against it.
        gd = _GroupFiles(group_dir)
        lock_path = _posthoc_lock_path(group_dir, tool_obj.tool_id)
        _posthoc_clear_stale_lock(lock_path, gd)
        return name, _posthoc_group_state(group_dir, tool_obj, lock_path, gd)

    # Every group at once: a 37-group run was 800 round trips one after another.
    return {"groups": dict(fan_out(_state, group_dirs))}


def reference_lock(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    if not step1_dir.exists():
        raise HTTPException(status_code=404, detail="Step1 directory not found")
    # Same rows the Results pane shows (newest run per sample), served from the
    # shared scan state/cache — this endpoint used to re-read every stats
    # workbook in a second full pass, doubling the pane's load time.
    raw_refs: Dict[str, List[str]] = {}
    for row in _qc_rows_blocking(step1_dir):
        ref = str(row.get("Reference") or "")
        ref = ref.replace(" Forced", "").replace(" by Best Reference", "").strip()
        if ref:
            raw_refs.setdefault(ref, []).append(row.get("_sample"))
    # The stats sheet records whatever `-t` the run was given: the reference
    # NAME for older GUI runs, its FOLDER since the GUI passes one (see
    # _vsnp3_reference_arg), and a command-line run imported into the project
    # may have recorded a full FASTA path from another machine — which then
    # surfaced verbatim in "Mixed references detected" as a path that doesn't
    # exist here. All of them are reduced to the reference they name (see
    # _stats_reference_name); a plain name passes through untouched.
    alias_map = _reference_alias_map(cfg)
    by_ref: Dict[str, List[str]] = {}
    for raw, samples in raw_refs.items():
        name = _stats_reference_name(raw, alias_map)
        by_ref.setdefault(name or raw, []).extend(s for s in samples if s)
    refs = sorted(by_ref)
    if len(refs) == 1:
        update_project_meta(project_dir, {
            "reference": refs[0],
            "display_name": f"{project}_{refs[0]}"
        })
    return {"references": refs, "samples_by_reference": by_ref}


@app.get("/api/projects/{project}/reference_lock")
def reference_lock_route(project: str):
    """The route: reference_lock's answer, rendered without FastAPI's encoder (see _plain_json)."""
    return _plain_json(reference_lock(project))


class ExcludeRequest(BaseModel):
    samples: List[str]


@app.get("/api/projects/{project}/step2/vcf_count")
def step2_vcf_count(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    vcf_source_dir = vcf_db_dir(project_dir / "step2")
    if not vcf_source_dir.exists():
        return {"count": 0}
    # One scandir answers both questions — the names and which are edited —
    # instead of two globs plus a Path.resolve() per file (see _scan_vcf_db).
    vcf_names, edited_samples = _scan_vcf_db(vcf_source_dir)
    # Comparison breakdown, same rule as step2/setup: excluded = tier A (reference
    # blocklist) ∪ tier B (Step 1 Results exclusions); those stay in the DB but
    # are dropped from the Step 2 comparison at run time. comparison = total −
    # excluded. Surfaced so the Build panel shows what will actually be compared,
    # not just the raw stored count.
    reference = _project_reference(project_dir)
    excluded_names = set(_read_step1_exclusions(project_dir / "step2")) | set(
        _reference_blocklist_names(cfg, reference)
    )
    comparison_stems: List[str] = []
    excluded = 0
    for name in vcf_names:
        stem = sample_of(name)
        if stem in excluded_names:
            excluded += 1
        else:
            comparison_stems.append(stem)
    total = len(vcf_names)
    # Composition of the comparison set by source database. Each comparison-set
    # VCF is assigned to the FIRST enabled panel whose accession list contains
    # it; whatever no panel claims is attributed to this project's own
    # vcf_database samples. Priority bucketing keeps the buckets mutually
    # exclusive so the counts always sum to the comparison total, letting the
    # user see how many VCFs each database in use contributes.
    panels = _reference_panels_by_name(cfg, reference)
    panel_counts = {name: 0 for name, _ in panels}
    own = 0
    # Overlap, counted as TWO separate things because they answer two different
    # questions and a single number conflates them. "Across databases" is what
    # explains the arithmetic of the buckets above — the mtbc0 minimum_tree
    # panel is a subset of representative, so 91 panel files are 74 samples, and
    # representative's bucket reads 40 rather than 57. "With this project" is
    # the overlap between the panels and this project's own Step 1 samples,
    # which says nothing about the databases at all: a project sequenced from
    # public accessions can share every one of its samples with a panel. Summing
    # them into one "duplicates across DBs" figure reported the second number
    # under the first one's name.
    step1_dir = project_dir / "step1"
    # Only the panel-overlap figures below read this, and both need a panel
    # hit, so with no panel for this reference it cannot change a number —
    # and costs a listing of every sample dir. An influenza project has none.
    step1_set = (
        set(_step1_sample_names(step1_dir)) if panels and step1_dir.is_dir() else set()
    )
    duplicates_across_dbs = 0
    duplicates_with_project = 0
    duplicates = 0
    for stem in comparison_stems:
        in_panels = sum(1 for _, accs in panels if stem in accs)
        if in_panels >= 2:
            duplicates_across_dbs += 1
        if in_panels and stem in step1_set:
            duplicates_with_project += 1
        if in_panels + (1 if stem in step1_set else 0) >= 2:
            duplicates += 1  # backward compat: the old combined figure
        for name, accs in panels:
            if stem in accs:
                panel_counts[name] += 1
                break
        else:
            own += 1
    composition = [{"name": "vcf_database", "count": own}] + [
        {"name": name, "count": panel_counts[name]} for name, _ in panels
    ]
    return {
        "count": total,
        "path": str(vcf_source_dir),
        "edited_count": len(edited_samples),
        "total": total,
        "excluded": excluded,
        "comparison": total - excluded,
        "reference": reference or "",
        "composition": composition,
        "duplicates": duplicates,
        "duplicates_across_dbs": duplicates_across_dbs,
        "duplicates_with_project": duplicates_with_project,
    }


def step2_vcf_database_samples(project: str):
    """Return all sample names in the VCF database directory.

    The on-disk ``*_zc.vcf(.gz)`` files are the source of truth for what the
    collection contains: command-line / imported projects (and any VCFs copied
    straight into vcf_database/) may not be recorded in the manifest. Older
    versions read only the manifest, so those VCFs were invisible in the Step 2
    build list even though they sat in the database (and matched the card's
    "VCF DB" count). We now enumerate every VCF on disk and enrich it with the
    manifest's source_type/source_path when an entry exists — so the full
    collection lists exactly as if the GUI had produced it, while GUI-imported
    samples keep their provenance badge."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    vcf_source_dir = vcf_db_dir(project_dir / "step2")
    if not vcf_source_dir.exists():
        return []
    # Manifest (when present) carries provenance metadata keyed by filename.
    meta_by_filename: Dict[str, Dict] = {}
    manifest_path = vcf_source_dir / ".vcf_source_manifest.csv"
    if manifest_path.exists():
        with manifest_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                fn = row.get("filename", "").strip()
                if fn and fn not in meta_by_filename:
                    meta_by_filename[fn] = {
                        "source_type": row.get("source_type", ""),
                        "source_path": row.get("source_path", ""),
                    }
    # db_entries is the ONE membership rule (app/step2_inventory.py). This
    # listing used to glob *_zc.vcf(.gz) while staging copied every *.vcf —
    # so a database entry without the _zc marker was unlistable, unexcludable,
    # and analysed by every run. Anything a run would read is listed here,
    # therefore it can be excluded.
    dupes = duplicate_samples(db_entries(vcf_source_dir))
    samples = []
    for entry in db_entries(vcf_source_dir):
        meta = meta_by_filename.get(entry.filename, {})
        samples.append({
            "filename": entry.filename,
            "sample": entry.sample,
            "source_type": meta.get("source_type", ""),
            "source_path": meta.get("source_path", str(vcf_source_dir / entry.filename)),
            # vsnp3 reads only glob('*vcf'); a compressed entry is decompressed
            # at staging so this stays informational, not a warning.
            "compressed": entry.compressed,
            # Two files claiming one sample hold different calls. The run
            # refuses rather than letting directory order pick.
            "ambiguous": entry.sample in dupes,
        })
    samples.sort(key=lambda x: x["sample"].lower())
    return samples


@app.get("/api/projects/{project}/step2/vcf_database/samples")
def step2_vcf_database_samples_route(project: str):
    """The route: step2_vcf_database_samples's answer, rendered without FastAPI's encoder (see _plain_json)."""
    return _plain_json(step2_vcf_database_samples(project))


@app.get("/api/projects/{project}/step2/runs")
def step2_runs_list(project: str):
    """List all timestamped step2 runs newest-first. Falls back to a synthetic
    'legacy' entry when group dirs sit directly under step2/ with no runs."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    if not step2_dir.exists():
        return []
    run_dirs = _step2_run_dirs(step2_dir)
    results = []
    if run_dirs:
        # One liveness lookup for the whole listing, not one per folder.
        live_run_id = _step2_live_run_id(step2_dir)

        def _describe(run_id: str) -> Dict[str, Any]:
            run_entry = run_dirs[run_id]
            # Per-run isolation. One folder must never be able to empty this
            # list: a 500 here is swallowed by the frontend, so the failure
            # showed up as a missing dropdown with no error to chase.
            try:
                meta = _step2_read_run_metadata(run_entry)
                shape = _step2_run_shape(run_entry)
                state = _step2_run_state(shape, run_id == live_run_id)
                parts = _step2_split_run_name(run_id) or {}
                tree_state = _vp1_tree_run_state(run_entry, run_id)
                if tree_state:
                    # A VP1 tree build writes its alignment and RAxML files into
                    # VP1/ while it runs, which the shape reads as results. Until
                    # the Newick exists the folder is a build in progress (or
                    # one that died), not a comparison with one group.
                    state = tree_state
                    shape = {**shape, "groups": 0, "has_results": False}
                    if meta["status"] in ("unknown", "ok", "running"):
                        meta = {**meta, "status": tree_state}
                return {
                    "run_id": run_id,
                    # Where the comparison is, for the results pane to show and
                    # copy. Already known from the listing: no call of its own.
                    "path": str(run_entry),
                    "started_at": meta["started_at"],
                    "status": meta["status"],
                    "reference": meta["reference"],
                    "group_count": shape["groups"],
                    # The stamp and the name someone gave it, split apart so the
                    # dropdown can show the label instead of mangling the
                    # underscores of "..._HPAI_D1-1_AZ-dairy" into spaces.
                    "stamp": parts.get("stamp", run_id),
                    "label": parts.get("label", ""),
                    # Derived from the folder itself, so it is just as true for
                    # a command-line run as for one the GUI launched.
                    "state": state,
                    "live": run_id == live_run_id,
                    "staged_vcfs": shape["staged_vcfs"],
                    "has_results": shape["has_results"],
                    "gui_launched": shape["has_gui_cmd"],
                }
            except Exception:
                logger.exception("step2/runs: could not read run folder %s", run_entry)
                return {
                    "run_id": run_id,
                    "path": str(run_entry),
                    "started_at": None,
                    "status": "unknown",
                    "reference": "",
                    "group_count": 0,
                    "stamp": run_id,
                    "label": "",
                    "state": "unreadable",
                    "live": False,
                    "staged_vcfs": 0,
                    "has_results": False,
                    "gui_launched": False,
                }

        # Every comparison folder at once: each is a listing and a metadata
        # read, and the Ames owl project has 282 of them.
        results = fan_out(_describe, _step2_runs_newest_first(run_dirs.keys()))
    else:
        # Legacy flat layout: group dirs directly under step2/ (no run dirs).
        def _is_group(d):
            return d.is_dir() and d.name not in _STEP2_NON_GROUP_DIRS and not d.name.startswith(".")
        groups = [d for d in step2_dir.iterdir() if _is_group(d)]
        if groups:
            results.append({
                "run_id": "legacy",
                "path": str(step2_dir),
                "started_at": None,
                "status": "ok",
                "reference": "",
                "group_count": len(groups),
                "stamp": "",
                "label": "",
                "state": "results",
                "live": False,
                "staged_vcfs": 0,
                "has_results": True,
                "gui_launched": False,
            })
    return results


@app.post("/api/projects/{project}/qc_exclude")
def qc_exclude(project: str, payload: ExcludeRequest):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    step2_dir.mkdir(parents=True, exist_ok=True)
    # Tier B (Step 1 exclusions). Stored in step2/.step1_excluded.json — NOT
    # remove_from_analysis.xlsx, which is the reference-level blocklist (tier A).
    names = _write_step1_exclusions(step2_dir, payload.samples)
    return {"count": len(names)}


@app.get("/api/projects/{project}/qc_exclude")
def qc_exclude_get(project: str):
    """Return the persisted Step 1 exclusion set (tier B) so the GUI can hydrate
    the QC table / build list on load. Empty list = no exclusions."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    return {"samples": _read_step1_exclusions(project_dir / "step2")}


@app.get("/api/projects/{project}/step2/blocklist")
def step2_blocklist_get(project: str):
    """Tier A: the reference-level permanent blocklist for this project's
    reference. Names here are always excluded and locked in the build list."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    ref = _project_reference(project_dir) or ""
    ref_dir = _project_reference_dir(project_dir, cfg)
    ineffective = _remove_list_entries(ref_dir)["ineffective"] if ref_dir else []
    # {name: [[source index, Excel row], ...]} — what the pane quotes beside a
    # blocked sample, so "why is this left out?" has an answer on screen. A
    # source outside the reference's own folder is the case that needed it:
    # its names are in no list the Reference Editor shows.
    where: Dict[str, List[List[int]]] = {}
    sources: List[Dict[str, Any]] = []
    closed: List[str] = []
    for i, src in enumerate(_reference_blocklist_sources(cfg, ref, closed)):
        for name, row in src["rows"]:
            where.setdefault(name, []).append([i, row])
        sources.append({
            "path": src["path"],
            "file": src["file"],
            "folder": src["folder"],
            "in_reference_dir": src["in_reference_dir"],
            "count": len(src["rows"]),
        })
    return {
        "reference": ref,
        # As written — which is exactly what vsnp3 will act on. The same set
        # _reference_blocklist_names returns, from the same read.
        "samples": sorted(where),
        # Entries written as metadata display names: vsnp3 matches file names,
        # so these remove nothing, and the pane must not show them as blocked.
        "ineffective": ineffective,
        # The folder vsnp3 resolves the reference to — the one whose list the
        # Reference Editor shows.
        "reference_dir": str(ref_dir) if ref_dir else "",
        "sources": sources,
        "where": where,
        # Locations and workbooks this account may not open. A list in one is
        # not applied, which the pane says: the same project can then compare
        # different samples for two people.
        "closed": closed,
    }


def project_name_aliases(project: str):
    """{stored sample name: [every other name it goes by]} for this project.

    For the panes that filter lists already in the browser (Step 1 Results,
    Step 1 status, the Step 2 build list), so typing the name a SNP table shows
    finds the sample. Restricted to samples this project actually has, so the
    payload is bounded by the project, not by the reference's whole metadata
    workbook; and only samples that HAVE another name are listed.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    aliases = _project_aliases(project_dir, cfg)
    meta_file = _project_metadata_file(project_dir, cfg)
    # The metadata name alone, for the label beside each sample in the Step 2
    # build list. That list used to look column A up verbatim, but column A
    # names the VCF FILE (`X_zc.vcf`), so it found nothing and showed no
    # metadata at all; the index knows vsnp3's own matching rules.
    meta = name_aliases.load(meta_file)
    out: Dict[str, List[str]] = {}
    display: Dict[str, str] = {}
    if aliases or meta:
        for n in _project_sample_names(project_dir):
            if aliases:
                others = [c for c in aliases.counterparts(n) if c != n]
                if others:
                    out[n] = others
            shown = meta.display_of(n) if meta else None
            if shown and shown != n:
                display[n] = shown
    # The rows read, so the pane can tell "no metadata file" from "a file that
    # names none of these samples" — two reasons for the same empty column.
    return {"aliases": out, "count": len(out), "display": display,
            "metadata_file": str(meta_file or ""),
            "metadata_rows": meta.n_rows if meta else 0}


@app.get("/api/projects/{project}/name-aliases")
def project_name_aliases_route(project: str):
    """The route: project_name_aliases's answer, rendered without FastAPI's encoder (see _plain_json)."""
    return _plain_json(project_name_aliases(project))


_GROUP_PREWARMS: Dict[str, threading.Thread] = {}
_GROUP_PREWARM_LOCK = threading.Lock()
_GROUP_PREWARM_ROUND_S = 60.0


def _prewarm_sample_groups(project_dir: Path, cfg: Dict, why: str) -> bool:
    """Read the VCFs the defining-SNP group cache lacks, in the background.

    "Show groups" reads every VCF of the database once (sample_groups.py); on
    the Ames projects that is 24,000 files, which the pane had to sit through
    in 20-second requests the first time anyone asked. The app knows the moment
    VCFs arrive — a collect from Step 1, an import — so it reads them then, in
    rounds that each save the cache (a restart loses one round at most), while
    the user does something else. The reads run in worker processes, so this
    thread spends its time waiting on them, not holding the GIL.

    Returns whether a warm-up was started: not when the reference has no
    defining-SNP workbook (the pane would say so too), nor when one is already
    running for this project.
    """
    step2_dir = project_dir / "step2"
    df_path, _why = sample_groups.define_filter_of(_project_reference_dir(project_dir, cfg))
    if df_path is None:
        return False
    try:
        defs = sample_groups.load_definitions(df_path)
    except Exception:
        return False
    db = vcf_db_dir(step2_dir)
    if not db.is_dir():
        return False
    key = str(project_dir)
    with _GROUP_PREWARM_LOCK:
        running = _GROUP_PREWARMS.get(key)
        if running is not None and running.is_alive():
            return False

        def work():
            try:
                for _round in range(10_000):
                    files = [(e.filename, db / e.filename) for e in db_entries(db)]
                    out = sample_groups.sample_groups(
                        files, defs, step2_dir / sample_groups.CACHE_BASENAME,
                        budget_s=_GROUP_PREWARM_ROUND_S)
                    if not out.get("pending"):
                        break
            except Exception:
                logger.exception("group cache warm-up for %s (%s) stopped", project_dir.name, why)

        t = threading.Thread(target=work, name=f"group-prewarm:{project_dir.name}", daemon=True)
        _GROUP_PREWARMS[key] = t
        t.start()
    return True


@app.get("/api/projects/{project}/step2/sample-groups")
def step2_sample_groups(project: str, qual_threshold: int = sample_groups.QUAL_THRESHOLD,
                        mq_threshold: int = sample_groups.MQ_THRESHOLD, no_filters: bool = False,
                        hash_groups: bool = False, budget_s: float = 20.0):
    """The defining-SNP groups each VCF in vcf_database will fall into.

    Read from the VCFs by vsnp3's own rules (see app/sample_groups.py), at the
    thresholds and filter settings the next Run will use, so the build list can
    show a sample's groups and filter on them before anything is run. Only
    asked for when the pane shows groups, so a project switch never pays for
    it. The first request reads every VCF, for at most `budget_s` seconds, and
    reports how many are still `pending`; the pane asks again until none are.
    After that a request is one stat per VCF. VCFs the app itself collected or
    imported are usually read already: see _prewarm_sample_groups.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    empty = {"available": False, "groups": {}, "group_names": [], "total": 0,
             "read": 0, "unreadable": 0, "pending": 0, "define_filter": ""}
    df_path, why = sample_groups.define_filter_of(_project_reference_dir(project_dir, cfg))
    if df_path is None:
        return {**empty, "reason": why}
    try:
        defs = sample_groups.load_definitions(df_path, hash_groups)
    except Exception as exc:
        return {**empty, "reason": f"{df_path.name} could not be read: {exc}",
                "define_filter": str(df_path)}
    db = vcf_db_dir(step2_dir)
    files = [(e.filename, db / e.filename) for e in db_entries(db)] if db.is_dir() else []
    out = sample_groups.sample_groups(
        files, defs, step2_dir / sample_groups.CACHE_BASENAME if step2_dir.is_dir() else None,
        qual_threshold=qual_threshold, mq_threshold=mq_threshold, no_filters=no_filters,
        budget_s=min(max(budget_s, 1.0), 60.0),
    )
    return {**out, "available": True, "reason": "", "define_filter": str(df_path)}


@app.get("/api/projects/{project}/step2/panel-accessions")
def step2_panel_accessions_get(project: str):
    """Accessions available from enabled reference VCF-db panels for this
    project's reference. The build list marks these so the user sees that a
    Step 1 exclusion of the same accession is overridden (the panel keeps it)."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    ref = _project_reference(project_dir) or ""
    return {"reference": ref, "samples": sorted(_reference_panel_accessions(cfg, ref))}


@app.get("/api/projects/{project}/step2/panels")
def step2_panels_get(project: str):
    """Every reference VCF-db panel that applies to this project's reference —
    checked AND unchecked — each with its full sample list.

    The Step 2 setup pane drives the comparison off these checkboxes: a checked
    panel's VCFs are added to the set, and an unchecked panel's samples are left
    OUT of the comparison even when an earlier build already copied them into
    vcf_database (the cumulative store is never pruned). Deciding what to leave
    out needs the sample list of a panel the user just unchecked, so — unlike
    _reference_panel_accessions / _reference_panels_by_name — this deliberately
    does not filter on `enabled`; the flag is returned instead."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    ref = _project_reference(project_dir) or ""
    panels = []
    if ref:
        for folder in _resolved_vcf_db_folders(cfg):
            fref = folder.get("reference", "") or ""
            # A folder tagged for another reference doesn't apply; an untagged
            # (legacy) folder is treated as applicable, same as the run-time
            # helpers above.
            if fref and not _refs_match(fref, ref, True):
                continue
            p = Path(folder.get("path", ""))
            if not _is_open_dir(p):
                continue
            samples = sorted(
                sample_of(f.name)
                for f in list(p.glob("*_zc.vcf")) + list(p.glob("*_zc.vcf.gz"))
            )
            panels.append({
                "name": folder.get("name", p.name),
                "path": str(p),
                "reference": fref,
                "scope": folder.get("scope", ""),
                "enabled": bool(folder.get("enabled")),
                "sample_count": len(samples),
                "samples": samples,
            })
    return {"reference": ref, "panels": panels}


# --- Exclusion tiers --------------------------------------------------------
# Step 2 filters samples out of the comparison at run time via vsnp3
# -remove_by_name (vcf_database stays the cumulative store). Three independent
# tiers, each with its own store, unioned at run time:
#   A. Reference blocklist  — <ref>_remove_from_analysis.xlsx in the reference
#      dir. A permanent, per-reference dependency file: any name in it is NEVER
#      included in an analysis. Read-only here (edited via the reference editor);
#      shown locked in the build list.
#   B. Step 1 exclusions    — step2/.step1_excluded.json, set by the Step 1
#      Results "exclude" checkboxes. (Historically written to the project's
#      remove_from_analysis.xlsx, which collided in name/meaning with tier A —
#      migrated away below.)
#   C. Step 2 build-list    — step2/.step2_build_excluded.json, set by the
#      "Exclude" checkboxes in the Step 2 build list.

def _step1_exclusions_path(step2_dir: Path) -> Path:
    return step2_dir / ".step1_excluded.json"


def _read_step1_exclusions(step2_dir: Path) -> List[str]:
    p = _step1_exclusions_path(step2_dir)
    if not p.exists():
        # One-time migration from the legacy project-level remove_from_analysis
        # .xlsx (tier B used to live there, colliding with the tier-A reference
        # file of the same name). Move it into the JSON store and drop the xlsx.
        legacy = step2_dir / "remove_from_analysis.xlsx"
        if legacy.exists():
            names = sorted(set(_read_remove_xlsx_names(legacy)))
            try:
                if names:
                    p.write_text(json.dumps(names), encoding="utf-8")
                legacy.unlink()
            except OSError:
                pass
            return names
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(s).strip() for s in data if str(s).strip()]
    except (json.JSONDecodeError, OSError):
        pass
    return []


def _write_step1_exclusions(step2_dir: Path, samples) -> List[str]:
    names = sorted({str(s).strip() for s in (samples or []) if str(s).strip()})
    p = _step1_exclusions_path(step2_dir)
    try:
        if names:
            p.write_text(json.dumps(names), encoding="utf-8")
        else:
            p.unlink(missing_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to write Step 1 exclusions: {exc}")
    return names


# Closed locations already in the log: every Step 2 count reads them again.
_CLOSED_LOGGED: Set[str] = set()


def _note_closed(closed: Optional[List[str]], path: Path, why: str) -> None:
    """Name a location the remove-list read passed over, and log it once."""
    if closed is not None:
        closed.append(str(path))
    if str(path) not in _CLOSED_LOGGED:
        _CLOSED_LOGGED.add(str(path))
        logger.warning("remove list: %s passed over: %s", path, why)


def _reference_blocklist_sources(cfg: Dict, reference: Optional[str],
                                 closed: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Every workbook tier A reads, with the rows each one lists.

    One entry per *_remove_from_analysis*.xlsx in a folder named `reference`
    under any registered reference root. Usually that is one file. It can be
    more: a second folder of the same name in another reference location, which
    vsnp3 never reads (its first hit wins) and the Reference Editor never shows,
    still removes samples here. Without the file and row of each name, a sample
    blocked by a workbook nobody opened reads as blocked for no reason.

    Entry shape: {path, file, folder, in_reference_dir, rows: [(name, row), ...]}.
    `in_reference_dir` says whether the workbook is in the folder vsnp3 resolves
    -t to — the first registered root holding the name, which is also the one
    the Reference Editor opens — or None when no registered root holds it. It
    is decided from the resolved roots and folder checks this walk makes
    anyway, so knowing it costs no filesystem call.

    A folder or workbook this account may not open is passed over, as every
    other walk of these locations does, and named in `closed` when the caller
    gives a list. One closed location used to fail the whole read, and with it
    the Step 2 counts and Run, for every user it was closed to (USDA SciComp,
    2026-12-17: fine for the person who set the location up, HTTP 500 for the
    next).
    """
    if not reference:
        return []
    # Search EVERY registered reference root, not just the single configured
    # root: a reference can live in any of them (e.g. a shared /srv set the user
    # registered while the GUI's primary root holds only supplemental refs). The
    # configured root is included first; reference_roots() adds the rest from
    # the site and personal lists (refs.py). De-duped by resolved path.
    roots: List[Tuple[Path, str]] = []
    seen_roots: set = set()
    registered_keys: List[str] = []   # reference_roots(), resolved, in vsnp3's order
    configured = str(cfg.get("vsnp3_reference_options_root", "") or "").strip()
    candidates = ([(Path(configured), False)] if configured else []) + [
        (r, True) for r in reference_roots(cfg)
    ]
    for r, registered in candidates:
        try:
            key = str(r.resolve())
        except OSError:
            key = str(r)
        if registered:
            registered_keys.append(key)
        if key in seen_roots:
            continue
        seen_roots.add(key)
        roots.append((r, key))
    holding: set = set()              # resolved roots with a folder of this name
    found: List[Tuple[str, Dict[str, Any]]] = []
    for root, key in roots:
        ref_dir = root / reference
        try:
            if not ref_dir.is_dir():
                continue
        except OSError as exc:
            _note_closed(closed, root, _failure_reason(exc))
            continue
        holding.add(key)
        workbooks = sorted(ref_dir.glob("*remove_from_analysis*.xlsx"))
        # glob finds nothing in a folder it may not list, and does not say so.
        if not workbooks and not os.access(ref_dir, os.R_OK | os.X_OK):
            _note_closed(closed, ref_dir, "this account may not list it")
        for f in workbooks:
            if f.name.startswith("~$"):
                continue
            rows = _read_remove_xlsx_rows(f)
            # Asked only of a list that gave nothing, so a readable one costs
            # no extra call: empty, or closed to this account?
            if not rows and not os.access(f, os.R_OK):
                _note_closed(closed, f, "this account may not read it")
            found.append((key, {
                "path": str(f),
                "file": f.name,
                "folder": str(ref_dir),
                "rows": rows,
            }))
    # vsnp3's -t rule (and _project_reference_dir's): first registered root
    # that holds the folder wins.
    own_key = next((k for k in registered_keys if k in holding), None)
    for key, src in found:
        src["in_reference_dir"] = (key == own_key) if own_key else None
    return [src for _key, src in found]


def _reference_blocklist_names(cfg: Dict, reference: Optional[str]) -> List[str]:
    """Tier A: names in the reference's *_remove_from_analysis.xlsx — a permanent
    per-reference blocklist, never included in any analysis. Read-only here."""
    names: set = set()
    for src in _reference_blocklist_sources(cfg, reference):
        names.update(name for name, _row in src["rows"])
    return sorted(names)


def _reference_panel_accessions(cfg: Dict, reference: Optional[str]) -> set:
    """Sample names available from ENABLED reference VCF-db panels for this
    reference. These are EXEMPT from Step 1 name exclusions: a curated panel VCF
    is an external reference file, not a Step 1 sample, so a Step 1 QC exclusion
    of the same accession must not drop it from the comparison. Re-derived at run
    time from the enabled db folders, so it survives later Step 1 re-exclusions.
    (Tier A blocklist and explicit build-list exclusions still apply.)"""
    if not reference:
        return set()
    names: set = set()
    for folder in _resolved_vcf_db_folders(cfg):
        if not folder.get("enabled"):
            continue
        fref = folder.get("reference", "") or ""
        # A folder tagged for another reference doesn't apply; an untagged
        # (legacy) folder the user enabled is treated as applicable.
        if fref and not _refs_match(fref, reference, True):
            continue
        p = Path(folder.get("path", ""))
        if not _is_open_dir(p):
            continue
        for f in list(p.glob("*_zc.vcf")) + list(p.glob("*_zc.vcf.gz")):
            names.add(sample_of(f.name))
    return names


def _reference_panels_by_name(cfg: Dict, reference: Optional[str]) -> List[tuple]:
    """Per-panel accession sets for the ENABLED reference VCF-db panels matching
    this reference, as an ordered list of (panel_name, {accession, ...}).

    Unlike _reference_panel_accessions (which merges every panel into one set),
    this keeps each panel separate so the Build panel can report how many of the
    comparison set's VCFs are accounted for by each database being used. The
    accession lists are read live from the panel folders — not from the project
    manifest, which loses origin-DB attribution once Collect copies VCFs into
    vcf_database and rebuilds the manifest from the destination folder."""
    panels: List[tuple] = []
    if not reference:
        return panels
    for folder in _resolved_vcf_db_folders(cfg):
        if not folder.get("enabled"):
            continue
        fref = folder.get("reference", "") or ""
        if fref and not _refs_match(fref, reference, True):
            continue
        p = Path(folder.get("path", ""))
        if not _is_open_dir(p):
            continue
        accs = {
            sample_of(f.name)
            for f in list(p.glob("*_zc.vcf")) + list(p.glob("*_zc.vcf.gz"))
        }
        if accs:
            panels.append((folder.get("name", p.name), accs))
    return panels


# --- Step 2 build-list exclusions (tier C) ----------------------------------

def _step2_build_exclusions_path(step2_dir: Path) -> Path:
    return step2_dir / ".step2_build_excluded.json"


def _read_step2_build_exclusions(step2_dir: Path) -> List[str]:
    p = _step2_build_exclusions_path(step2_dir)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(s).strip() for s in data if str(s).strip()]
    except (json.JSONDecodeError, OSError):
        pass
    return []


# path -> (mtime_ns, size, [(name, row), ...]). A blocklist workbook changes
# only when someone edits the reference, yet pandas.read_excel was re-parsing
# it (~50–300 ms) on every step2/vcf_count call — the hottest request in the
# Step 2 pane. An edit changes mtime and misses the cache.
_REMOVE_XLSX_CACHE: Dict[str, tuple] = {}


def _read_remove_xlsx_rows(path: Path) -> List[Tuple[str, int]]:
    """(name, Excel row) for every entry of a header-less single-column remove
    xlsx.

    The row is the one Excel shows: header=None keeps leading blank rows, so
    position + 1 is where a person scrolls to. The Step 2 pane quotes it, so
    that a blocked sample names the row that blocked it."""
    try:
        st = path.stat()
    except OSError:
        return []
    key = str(path)
    hit = _REMOVE_XLSX_CACHE.get(key)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return list(hit[2])
    try:
        import pandas as pd  # vsnp3 env
        df = pd.read_excel(path, header=None)
        rows = []
        for i, s in enumerate(df.iloc[:, 0].tolist()):
            name = str(s).strip()
            if name and name.lower() != "nan":
                rows.append((name, i + 1))
    except Exception:
        return []
    if len(_REMOVE_XLSX_CACHE) > 512:
        _REMOVE_XLSX_CACHE.clear()
    _REMOVE_XLSX_CACHE[key] = (st.st_mtime_ns, st.st_size, rows)
    return list(rows)


def _read_remove_xlsx_names(path: Path) -> List[str]:
    """Read sample names from a header-less single-column remove xlsx."""
    return [name for name, _row in _read_remove_xlsx_rows(path)]


@app.get("/api/projects/{project}/step2/build-exclusions")
def step2_build_exclusions_get(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    return {"samples": _read_step2_build_exclusions(project_dir / "step2")}


@app.post("/api/projects/{project}/step2/build-exclusions")
def step2_build_exclusions_set(project: str, payload: ExcludeRequest):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    step2_dir.mkdir(parents=True, exist_ok=True)
    samples = sorted({str(s).strip() for s in (payload.samples or []) if str(s).strip()})
    p = _step2_build_exclusions_path(step2_dir)
    if not samples:
        p.unlink(missing_ok=True)
        return {"samples": [], "count": 0}
    p.write_text(json.dumps(samples), encoding="utf-8")
    return {"samples": samples, "count": len(samples)}


# (summary path, mtime_ns, size) -> (groups dict, sample_count). See the cache
# note in step2_groupings for why entries are copied out, never handed over.
_GROUPINGS_CACHE: Dict[tuple, tuple] = {}


def _parse_step2_groupings(html_text: str) -> tuple[Dict[str, List[str]], int]:
    """Parse the 'Groupings with N listed' table from a vSNP3 step2 summary.

    Each data row is `<td>SampleName</td>` followed by one `<td>` per group
    that sample belongs to. Returns ({group_name: [sample names]}, n_samples).
    The sample name is taken verbatim from the HTML — it usually carries
    metadata (e.g. a state code), which is what the Step 2 group search box
    matches against.

    Splits on ``<tr`` rather than matching ``<tr>...</tr>`` because vSNP3's
    summary uses a malformed ``<tr>`` (instead of ``</tr>``) to close its
    header row; splitting tolerates that.
    """
    import html as _html
    idx = html_text.find("Groupings with")
    if idx == -1:
        return {}, 0
    tbl_start = html_text.find("<table", idx)
    tbl_end = html_text.find("</table>", tbl_start) if tbl_start != -1 else -1
    if tbl_start == -1 or tbl_end == -1:
        return {}, 0
    section = html_text[tbl_start:tbl_end]
    groups: Dict[str, List[str]] = {}
    samples_seen: set = set()
    for chunk in re.split(r"<tr\b", section, flags=re.IGNORECASE):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", chunk, re.DOTALL | re.IGNORECASE)
        cells = [_html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in cells]
        cells = [c for c in cells if c]
        if len(cells) < 2:
            continue
        sample = cells[0]
        samples_seen.add(sample)
        for g in cells[1:]:
            groups.setdefault(g, []).append(sample)
    return groups, len(samples_seen)


@app.get("/api/projects/{project}/step2/groupings")
def step2_groupings(project: str, run_id: Optional[str] = Query(None)):
    """Return {group_name: [sample names]} parsed from the run's
    vSNP_step2_summary-*.html. Powers the Step 2 Results group search."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    if not step2_dir.exists():
        return {"groups": {}, "summary_html": None, "sample_count": 0}
    output_dir = _resolve_step2_output_dir(step2_dir, run_id)
    summaries = sorted(output_dir.glob("vSNP_step2_summary-*.html"))
    if not summaries:
        return {"groups": {}, "summary_html": None, "sample_count": 0}
    summary = summaries[-1]
    # The summary HTML of a finished run never changes, so its parse is cached
    # on (path, mtime, size). Groups are DEEP-COPIED out of the cache because
    # the label-token loop below appends into the member lists — handing it the
    # cached lists would grow them again on every request.
    cache_key = None
    try:
        st = summary.stat()
        cache_key = (str(summary), st.st_mtime_ns, st.st_size)
    except OSError:
        cache_key = None
    hit = _GROUPINGS_CACHE.get(cache_key) if cache_key else None
    if hit is not None:
        groups = {k: list(v) for k, v in hit[0].items()}
        sample_count = hit[1]
    else:
        try:
            html_text = summary.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to read summary: {exc}")
        groups, sample_count = _parse_step2_groupings(html_text)
        if cache_key:
            if len(_GROUPINGS_CACHE) > 64:
                _GROUPINGS_CACHE.clear()
            _GROUPINGS_CACHE[cache_key] = ({k: list(v) for k, v in groups.items()}, sample_count)
    # The summary's Groupings table carries RAW accessions (e.g. ERR1462610),
    # but the tree leaves the user sees are lineage-labeled (e.g. Caprae_ERR1462610)
    # via the vcf_refs label map. So a search for "Caprae" found nothing. Append
    # each sample's friendly label (and the "Label_accession" form) to the
    # group's member list as extra SEARCH TOKENS so the search matches what's on
    # the tree. (These lists are used only by the group-search box.)
    label_map = _load_vcf_label_map(cfg, "short")
    if label_map:
        for members in groups.values():
            tokens: List[str] = []
            for s in members:
                for ident, friendly in label_map.items():
                    if ident and friendly and ident in s:
                        tokens.append(friendly)
                        tokens.append(f"{friendly}_{s}")
            for t in tokens:
                if t not in members:
                    members.append(t)
    # Same idea, the other rename: the reference's *_metadata.xlsx is what
    # vSNP3 wrote this summary's names through, so a group can list
    # `GISAID-19152935_…` for a sample the project knows as `EPI-ISL-19152935`.
    # Searching the name you actually have found nothing. Add the other
    # spelling of each member as a search token too.
    aliases = _project_aliases(project_dir, cfg)
    if aliases:
        for members in groups.values():
            extra = []
            for m in members:
                for other in aliases.counterparts(m):
                    if other not in members:
                        extra.append(other)
            members.extend(dict.fromkeys(extra))
    return {"groups": groups, "summary_html": summary.name, "sample_count": sample_count}


@app.post("/api/projects/{project}/step2/clear")
def step2_clear(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    vcf_source_dir = vcf_db_dir(step2_dir)
    if vcf_source_dir.exists():
        shutil.rmtree(vcf_source_dir)
    vcf_source_dir.mkdir(parents=True, exist_ok=True)
    edited_summary = step2_dir / "edited_samples.json"
    if edited_summary.exists():
        edited_summary.unlink()
    return {"cleared": True}


def _resolve_sample_dir(step1_dir: Path, sample: str) -> Optional[Path]:
    """Resolve sample name to its step1 subdirectory.

    Tries exact match first, then falls back to matching directories
    whose name starts with ``sample_`` (e.g. sample ``13-1941-6``
    matches directory ``13-1941-6_S4_L001``).
    """
    def _direct(name: str) -> Optional[Path]:
        exact = step1_dir / name
        if exact.is_dir():
            return exact
        candidates = sorted(
            d for d in step1_dir.iterdir()
            if d.is_dir() and d.name.startswith(f"{name}_")
        )
        return candidates[0] if candidates else None

    exact = step1_dir / sample
    if exact.is_dir():
        return exact
    # A name that is not a Step 1 folder may be what the reference metadata or
    # the tree relabelling CALLS one — the spelling every Step 2 output uses.
    # Everything behind this resolver (Step 1 file lists, the IGV launcher, the
    # VCF editor) failed with "Sample not found" for those. Asked BEFORE the
    # prefix scan below: that scan lists every sample folder (40,000 on the
    # largest project), and the alias answers with two stats. Never allowed to
    # turn a miss into an error.
    try:
        aliases = _project_aliases(step1_dir.parent, load_config())
        stored = aliases.original_of(sample) if aliases else None
    except Exception:
        stored = None
    if stored and stored != sample:
        found = _direct(stored)
        if found is not None:
            return found
    found = _direct(sample)
    if found is None and sample.endswith("_nanopore"):
        # vsnp3 3.37 names an ONT sample's VCF <sample>_nanopore_zc.vcf, and
        # every Step 2 table labels the sample by that stem. The Step 1 folder
        # is <sample>. Without this, a click on an ONT sample in a Step 2
        # table opened IGV with "no Step 1 folder" although Step 1 had run.
        found = _direct(sample[: -len("_nanopore")])
    return found


def _step1_file_stem(sample_dir: Path, sample: str) -> str:
    """The name Step 1's files inside ``sample_dir`` start with.

    That is the sample name, except when the caller holds a Step 2 label
    <sample>_nanopore (see _resolve_sample_dir): the stats, BAM and VCFs are
    named after the folder, so the label would match none of them.
    """
    if sample.endswith("_nanopore") and sample_dir.name == sample[: -len("_nanopore")]:
        return sample_dir.name
    return sample


def _resolve_kraken_sample_dir(kraken_dir: Path, sample: str) -> Optional[Path]:
    """Resolve a step1 sample name to its Kraken output subdirectory.

    Unlike step1, Kraken's dir name can be either LONGER or SHORTER than the
    step1 sample name depending on which read-tag/lane suffix each tool
    stripped (and whether Kraken was run from its own GUI on the raw download
    fastqs, before step1 existed). So match in both directions:

      1. exact: kraken/<sample>
      2. kraken dir longer:  <sample>_*           (e.g. sample 13-1941-6
         matches kraken dir 13-1941-6_S4_L001)
      3. kraken dir shorter: sample == <dir>_*    (e.g. step1 sample
         13-1941-6_S4_L001 matches kraken dir 13-1941-6)

    For the shorter case, prefer the longest-matching dir name so we don't
    match ``S1`` to a sample named ``S10_...``.
    """
    exact = kraken_dir / sample
    if exact.is_dir():
        return exact
    try:
        dirs = [d for d in kraken_dir.iterdir() if d.is_dir() and not d.name.startswith(".")]
    except (OSError, PermissionError):
        return None
    # Kraken dir longer than the sample.
    longer = sorted(d for d in dirs if d.name.startswith(f"{sample}_"))
    if longer:
        return longer[0]
    # Kraken dir shorter than the sample (run on the bare/raw fastq name).
    shorter = [d for d in dirs if sample.startswith(f"{d.name}_")]
    if shorter:
        return max(shorter, key=lambda d: len(d.name))
    return None


def _fmdv_library_alignment(cfg: Dict, project_dir: Path, sample: str) -> Optional[Dict[str, Optional[Path]]]:
    """The FASTA-mode alignment the FMDV library kept for a reference-database
    genome: <lib>/panel_build/<ref>/<sample>/alignment_*/<sample>_nodup.bam
    with its index and the reference copy beside it (fmdv_panel_build.sh and
    fmdv_genome_db.py both leave that layout). The project's reference is
    tried first; a project with none yet is searched across every build.
    None when the project is not in FMDV mode or nothing matches."""
    if _project_mode(project_dir) != "fmdv":
        return None
    build_root = _fmdv_lib(cfg) / "panel_build"
    if not build_root.is_dir():
        return None
    ref = _project_reference(project_dir) or ""
    try:
        refs = [build_root / ref] if ref else sorted(d for d in build_root.iterdir() if d.is_dir())
    except OSError:
        return None
    for ref_dir in refs:
        for bam in sorted((ref_dir / sample).glob(f"alignment_*/{sample}_nodup.bam")):
            if not Path(f"{bam}.bai").is_file():
                continue
            fastas = sorted(bam.parent.glob("*.fasta"))
            if not fastas:
                continue
            gff = _fmdv_lib(cfg) / "reference_options" / ref_dir.name / f"{ref_dir.name}.gff"
            return {"bam": bam, "fasta": fastas[0], "gff": gff if gff.is_file() else None}
    return None


@app.get("/api/projects/{project}/step1/files")
def step1_files(project: str, sample: str = Query(...)):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    sample_dir = _resolve_sample_dir(step1_dir, sample) if step1_dir.is_dir() else None
    if not sample_dir:
        # Imported-VCF case: sample lives only in step2/vcf_database/ (no Step 1
        # alignment, so no BAM). Still useful in IGV as a calls-only track —
        # anchor it to the project's reference so the user can compare the
        # variant positions against the local cohort.
        vcf_source_dir = vcf_db_dir(project_dir / "step2")
        imported_vcf = None
        if vcf_source_dir.is_dir():
            for suffix in ("_zc.vcf", "_zc.vcf.gz", ".vcf", ".vcf.gz"):
                cand = vcf_source_dir / f"{sample}{suffix}"
                if cand.exists():
                    imported_vcf = cand
                    break
        if imported_vcf is not None:
            lib_hit = _fmdv_library_alignment(cfg, project_dir, sample)
            if lib_hit:
                # FMDV mode: the sample is a reference-database genome whose VCF
                # was called by vsnp3 in FASTA mode when the library was built.
                # That build kept the alignment, so the viewer can show it: reads
                # simulated from the genome's own sequence, uniform in depth,
                # which at a variant site shows the genome's base against the
                # reference. reads_window stays off because the windowed path
                # (reads_ticket) looks only under the project's step1/.
                return {
                    "stats": "",
                    "bam": str(lib_hit["bam"]),
                    "reads_window": False,
                    "alignment_dir": str(lib_hit["bam"].parent),
                    "reference_fasta": str(lib_hit["fasta"]),
                    "reference_gff": str(lib_hit["gff"]) if lib_hit["gff"] else "",
                    "annotated_vcf": "",
                    "sample_dir": str(lib_hit["bam"].parent.parent),
                    "source_vcf": str(imported_vcf),
                    "patched_vcf": "",
                    "edit_log": "",
                    "edited": False,
                    "kind": "library_genome",
                }
            ref_fasta, ref_gff = _project_reference_fasta_and_gff(project_dir, cfg)
            if not ref_fasta:
                # No way to anchor the VCF — surface as a clearly-distinct error.
                raise HTTPException(status_code=404, detail="imported_vcf_no_reference")
            return {
                "stats": "",
                "bam": "",
                "alignment_dir": "",
                "reference_fasta": ref_fasta,
                "reference_gff": ref_gff,
                "annotated_vcf": "",  # imports lack the rich ID-column annotation
                "sample_dir": str(vcf_source_dir),
                "source_vcf": str(imported_vcf),
                "patched_vcf": "",
                "edit_log": "",
                "edited": False,
                "kind": "imported_vcf",
            }
        raise HTTPException(status_code=404, detail="no_step1")
    sample = _step1_file_stem(sample_dir, sample)
    stats_files = sorted(sample_dir.glob(f"{sample}_*_stats.xlsx"), key=lambda p: p.stat().st_mtime)
    stats_path = str(stats_files[-1]) if stats_files else ""
    bam = _step1_bam(sample_dir, sample)
    bam_path = str(bam) if bam else ""
    align_dir = str(bam.parent) if bam else ""
    ref_fasta = ""
    ref_gff = ""
    annotated_vcf = ""
    if align_dir:
        fasta_files = sorted(Path(align_dir).glob("*.fasta"))
        if fasta_files:
            ref_fasta = str(fasta_files[0])
            # GFF lives in the reference options dir, not the alignment dir.
            gff_path = find_gff_for_fasta(fasta_files[0], cfg)
            if gff_path:
                ref_gff = str(gff_path)
        # The *_filtered_hapall_annotated.vcf holds per-variant annotation
        # in the ID column (gene/product/codon/AA change/mutation_type).
        # Surface its path so igv.js can render it as a variant track and
        # show the annotation on hover.
        ann_candidates = sorted(
            Path(align_dir).glob(f"{sample}_filtered_hapall_annotated.vcf*"),
            key=lambda p: p.stat().st_mtime,
        )
        if ann_candidates:
            annotated_vcf = str(ann_candidates[-1])
    vcf_candidates = sorted(sample_dir.glob(f"**/{sample}*zc.vcf*"), key=lambda p: p.stat().st_mtime)
    source_vcf = vcf_candidates[-1] if vcf_candidates else None
    patched_vcf = _find_patched_vcf(sample_dir, sample, source_vcf)
    edit_log = _edit_log_path(sample_dir, sample)
    return {
        "stats": stats_path,
        "bam": bam_path,
        # True when the viewer can ask for just the reads in its window
        # (see reads_ticket): samtools is on this backend.
        "reads_window": bool(bam_path) and bool(_resolve_samtools(cfg)),
        "alignment_dir": align_dir,
        "reference_fasta": ref_fasta,
        "reference_gff": ref_gff,
        "annotated_vcf": annotated_vcf,
        "sample_dir": str(sample_dir),
        "source_vcf": str(source_vcf) if source_vcf else "",
        "patched_vcf": str(patched_vcf) if patched_vcf else "",
        "edit_log": str(edit_log) if edit_log.exists() else "",
        "edited": bool(patched_vcf) and edit_log.exists()
    }


def _latest_step1_stats(project: str, sample: str) -> Path:
    """Discover the latest *_stats.xlsx for a sample. Shared by the download
    and preview endpoints so they stay in sync on the resolution rules.
    A sample aligned by vSNP v1 has none, so its own workbook is shown instead
    (stats_workbooks.V1_STATS_GLOB). That second look only happens when the
    first finds nothing."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    sample_dir = _resolve_sample_dir(step1_dir, sample) if step1_dir.is_dir() else None
    if not sample_dir:
        raise HTTPException(status_code=404, detail="Sample not found")
    sample = _step1_file_stem(sample_dir, sample)
    stats_files = sorted(sample_dir.glob(f"{sample}_*_stats.xlsx"), key=lambda p: p.stat().st_mtime)
    if not stats_files:
        stats_files = sorted(
            (p for p in sample_dir.glob(f"{sample}_*.xlsx")
             if fnmatch.fnmatchcase(p.name, stats_workbooks.V1_STATS_GLOB)),
            key=lambda p: p.stat().st_mtime,
        )
    if not stats_files:
        raise HTTPException(status_code=404, detail="Stats file not found")
    return stats_files[-1]


@app.get("/api/projects/{project}/step1/samples/{sample}/stats/download")
def step1_sample_stats_download(project: str, sample: str):
    target = _latest_step1_stats(project, sample)
    return _fresh_file_response(
        target,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=f"{sample}_stats.xlsx",
    )


@app.get("/api/projects/{project}/step1/samples/{sample}/stats/preview", response_class=HTMLResponse)
def step1_sample_stats_preview(project: str, sample: str, download: int = 0):
    """Render the latest stats xlsx for a sample as a formatted HTML preview
    (cell colors + conditional formatting preserved via openpyxl). With
    ?download=1, returns the raw xlsx — used by the "Download xlsx" link
    inside the preview page so users can still grab the file for offline
    spreadsheet work without leaving the preview."""
    target = _latest_step1_stats(project, sample)
    if download:
        return _fresh_file_response(
            target,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=f"{sample}_stats.xlsx",
        )
    from app import xlsx_html
    try:
        # This route's identity is all in the path, so the download link needs
        # no params — "?download=1" resolves against the page's own URL.
        html_page = xlsx_html.xlsx_to_html(target, download_href="?download=1")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"xlsx render failed: {type(e).__name__}: {e}")
    return HTMLResponse(content=html_page)


def step1_samples(project: str):
    """List step1 sample directories for the inline project sample browser.

    Native GUI projects stage reads in download/ and get a step1/<sample>/
    dir when Step 1 runs; command-line / imported projects keep their reads
    inside step1/<sample>/ and never populate download/. Surfacing the step1
    dirs directly makes both layouts list the same samples under the project,
    so a command-line run appears exactly as if the GUI had produced it. The
    frontend merges this with any download-only (not-yet-run) FASTQ groups."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    step1_dir = project_dir / "step1"
    return {"samples": _step1_browser_samples(step1_dir)}


@app.get("/api/projects/{project}/step1/samples")
def step1_samples_route(project: str):
    """The route: step1_samples's answer, rendered without FastAPI's encoder (see _plain_json)."""
    return _plain_json(step1_samples(project))


@app.get("/api/projects/{project}/step1/samples/{sample}/files")
def step1_sample_files(project: str, sample: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    sample_dir = _resolve_sample_dir(step1_dir, sample) if step1_dir.is_dir() else None
    if not sample_dir:
        raise HTTPException(status_code=404, detail="Sample not found")
    base = sample_dir.resolve()
    entries = []
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        if path.name.startswith(".~lock"):
            continue
        try:
            rel = path.relative_to(base).as_posix()
            stat = path.stat()
        except (OSError, ValueError):
            continue
        entries.append({
            "name": path.name,
            "relpath": rel,
            "path": str(path),
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "type": path.suffix.lstrip(".").lower() or "file",
        })
    return {
        "project": project,
        "sample": sample,
        "sample_dir": str(base),
        "files": entries,
    }


@app.get("/api/projects/{project}/kraken/samples/{sample}/files")
def kraken_sample_files(project: str, sample: str):
    """List Kraken ID Parse outputs for a sample (cross-tool visibility).

    Kraken ID Parse GUI writes its per-sample results into
    ``<project>/kraken/<sample>/`` — the same project directory vSNP uses.
    Since both tools share /srv/kapurlab/projects, those files already sit
    on disk next to our step1 output; this endpoint simply surfaces them so
    a user looking at a sample in vSNP can see (and download, via the
    existing /download-file route) whatever Kraken produced for it.

    Returns ``present: false`` (not 404) when no Kraken run exists for the
    sample, so the UI can show a calm "no Kraken run yet" instead of an error.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    kraken_dir = project_dir / "kraken"
    # Kraken strips _R1/_R2 / _1/_2 read tags, so its sample dir name can be
    # longer OR shorter than the step1 sample name (especially when Kraken was
    # run from its own GUI on the raw download fastqs before step1). Match in
    # both directions so those earlier runs still surface here.
    sample_dir = _resolve_kraken_sample_dir(kraken_dir, sample) if kraken_dir.is_dir() else None
    if not sample_dir:
        return {
            "project": project,
            "sample": sample,
            "present": False,
            "sample_dir": "",
            "files": [],
        }
    base = sample_dir.resolve()
    entries = []
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        if path.name.startswith(".~lock"):
            continue
        try:
            rel = path.relative_to(base).as_posix()
            stat = path.stat()
        except (OSError, ValueError):
            continue
        ext = path.suffix.lower()
        entries.append({
            "name": path.name,
            "relpath": rel,
            "path": str(path),
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "type": path.suffix.lstrip(".").lower() or "file",
            # Browser-renderable (open in a tab) vs download-only. Krona/report
            # HTML, coverage PDFs, preview PNGs etc. open inline.
            "openable": ext in (".html", ".htm", ".pdf", ".png", ".jpg", ".jpeg",
                                 ".svg", ".txt", ".log", ".csv", ".json"),
        })
    # Surface the most useful artifacts first: report/krona HTML, then the rest.
    def _rank(e):
        n = e["name"].lower()
        if n.endswith("_krona.html") or n == "report.html":
            return 0
        if n.endswith(".html") or n.endswith(".pdf"):
            return 1
        return 2
    entries.sort(key=lambda e: (_rank(e), e["relpath"]))
    return {
        "project": project,
        "sample": sample,
        "present": True,
        "sample_dir": str(base),
        "files": entries,
    }


@app.get("/api/projects/{project}/kraken/samples/{sample}/charts")
def kraken_sample_charts(project: str, sample: str):
    """A sample's Krona charts, newest first, each with the Kraken database
    that made it (see kraken_charts for how that is known, and when it is not).

    A sample can be run against several databases; the Step 1 Files panel shows
    one Krona button per database from this list. ``present: false`` when the
    sample has no Kraken folder."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    kraken_dir = project_dir / "kraken"
    sample_dir = _resolve_kraken_sample_dir(kraken_dir, sample) if kraken_dir.is_dir() else None
    if not sample_dir:
        return {"project": project, "sample": sample, "present": False, "charts": []}
    return {"project": project, "sample": sample, "present": True,
            "charts": kraken_charts.charts(sample_dir.resolve())}


@app.get("/api/projects/{project}/kraken/samples/{sample}/krona")
def kraken_sample_krona(project: str, sample: str, chart: Optional[str] = None):
    """Open the interactive Krona chart for a sample's Kraken run.

    Resolves the sample's Kraken output dir (same matching rules as
    ``kraken_sample_files``) and serves its ``*_krona.html`` inline so it
    renders in a browser tab. The Krona graph is produced in every Kraken
    mode, so any sample with a Kraken dir has one. Returns 404 when no run
    exists or the run produced no Krona file (e.g. an interrupted run).

    ``chart`` picks one chart by its path in the sample's folder, as
    ``kraken_sample_charts`` lists it (one per database); without it, the
    newest. It is matched against the charts found, never joined to a path.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    kraken_dir = project_dir / "kraken"
    sample_dir = _resolve_kraken_sample_dir(kraken_dir, sample) if kraken_dir.is_dir() else None
    if not sample_dir:
        raise HTTPException(status_code=404, detail="No Kraken run for this sample")
    if chart:
        if chart not in kraken_charts.chart_relpaths(sample_dir):
            raise HTTPException(status_code=404, detail="That Krona chart is not in this sample's Kraken folder")
        return FileResponse(sample_dir / chart, media_type="text/html")
    # The newest: a sample run again (after a stop, or with another database)
    # keeps the earlier run's chart beside it.
    krona = max(
        (p for p in sample_dir.rglob("*_krona.html") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        default=None,
    )
    if krona is None:
        raise HTTPException(status_code=404, detail="No Krona graph found for this sample")
    return FileResponse(krona, media_type="text/html")


@app.get("/api/projects/{project}/kraken/samples")
def kraken_samples(project: str):
    """List the sample names that have a Kraken output dir under
    <project>/kraken/. Lets the UI flag which download samples already have
    Kraken results without a per-sample request each."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    kraken_dir = project_dir / "kraken"
    names: List[str] = []
    if kraken_dir.is_dir():
        try:
            names = sorted(
                d.name for d in kraken_dir.iterdir()
                if d.is_dir() and not d.name.startswith(".")
            )
        except (OSError, PermissionError):
            names = []
    return {"project": project, "samples": names}


# ---------------------------------------------------------------------------
# Run Kraken ID Parse on a sample (cross-tool invocation).
#
# vSNP and Kraken ID Parse share /srv/kapurlab/projects, so we can kick off the
# Kraken pipeline directly from the vSNP Step 1 view and have it write into the
# same <project>/kraken/<sample>/ directory the results panel already reads.
#
# Crucially this uses the SHARED Kraken install — its own conda env and bin/
# scripts in the sibling kraken_id_parse_gui checkout — NOT the vSNP env (the
# vsnp3 env has neither kraken2, krona, nor SPAdes). The Kraken tool itself is
# lab-shared functionality; only the project data lives per-user/shared.
# TOOLS_ROOT (config.py) is the dir containing the sibling checkouts, resolved
# from BDTOOLS_TOOLS_ROOT / SITE_ROOT / this checkout's own parent — never a
# baked-in site path, so a fresh deployment finds its OWN Kraken install.
# ---------------------------------------------------------------------------
_KRAKEN_GUI_ROOT = TOOLS_ROOT / "kraken_id_parse_gui"

# Target names for a Kraken run (the "Target taxon" dropdown), shared with the
# Kraken ID Parse GUI: the list that ships in that tool's config/taxa.yaml plus
# the names users save, which live in ~/.config/kraken_id_parse_gui/
# target_names.yaml — never in either checkout. kraken_target_names.py is a
# byte-identical copy of that tool's backend/app/target_names.py
# (test_kraken_target_names.py compares them).
from app import kraken_target_names as _ktn  # noqa: E402

# The Kraken2 databases both GUIs offer, and the site's shared list of them: a
# byte-identical copy of that tool's backend/app/kraken_databases.py
# (test_kraken_databases.py compares them).
from app import kraken_databases as _kdb  # noqa: E402

try:
    _ktn.migrate_checkout_additions(_KRAKEN_GUI_ROOT)
except Exception as _exc:  # a carry-over must never stop the app starting
    logger.warning("Kraken target-name carry-over skipped: %s", _exc)


def _kraken_gui_config() -> Dict[str, Any]:
    """Read the Kraken ID Parse GUI's own user config so the vSNP GUI inherits
    whatever DB paths the user already set THERE (that GUI has a Settings panel
    with kraken_db / blast_db fields; the vSNP GUI does not). Mirrors that tool's
    config-dir logic — XDG_CONFIG_HOME, else ~/.config/kraken_id_parse_gui.

    Without this, a local `bdtools` install — where VSNP_GUI_SITE_ROOT points at
    the per-user vsnp3-site tree that has no databases/ dir — falls through to a
    non-existent default and Kraken dies with "does not contain ... taxo.k2d",
    even though the Kraken GUI runs fine off its configured /srv DB.
    """
    try:
        data = json.loads(_kraken_gui_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _kraken_gui_config_path() -> Path:
    return _ktn.config_dir() / "config.json"


def _save_kraken_gui_config(cfg: Dict[str, Any]) -> None:
    """Save that tool's config.json the way it writes it itself. The caller read
    it with _kraken_gui_config_for_edit, so every key it holds is kept."""
    path = _kraken_gui_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(cfg, indent=2, sort_keys=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _kraken_gui_config_for_edit() -> Dict[str, Any]:
    """That config, to be changed and saved. A file that is there and cannot be
    read is refused rather than replaced by one holding only the change."""
    path = _kraken_gui_config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a settings file")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=(
            f"Kraken ID Parse's settings, {path}, cannot be read ({exc}), so nothing was saved."))
    return data


# The size the standard build's hash.k2d carries; the umbrella grades it the
# same way (bin/lib/requirements.py min_bytes).
_KRAKEN_MIN_HASH = 4 * 1024 ** 3


def _existing_site_kraken_db() -> str:
    """The reference install's conventional Kraken2 DB — but only when it is
    really there. hash.k2d is what kraken2 itself requires, so its presence is
    the honest test. Everywhere else return "" and let the caller error with
    instructions instead of pointing at a directory this site never had."""
    # Every root, and only a copy fit to run on. NCAH, 2026-12-10: k2_viral had
    # been unpacked into the folder named k2_standard_08gb, so hash.k2d was
    # there, kraken2 ran, and 0.1% of a TB sample classified -- an empty-looking
    # result rather than an error. A copy like that must not be handed back when
    # a good one sits in another root.
    present = ""
    for root in DB_ROOTS:
        cand = root / "kraken2" / "k2_standard_08gb"
        if not (cand / "hash.k2d").is_file():
            continue
        try:
            if (cand / "hash.k2d").stat().st_size >= _KRAKEN_MIN_HASH:
                return str(cand)
        except OSError:
            continue
        present = present or str(cand)
    return present


def _existing_site_blast_db() -> str:
    """Site BLAST DB prefix (files <prefix>.n*), existence-guarded like the
    Kraken default. "" means: let the pipeline fall back to its own default
    ("nt", NCBI-remote) rather than a dead local path."""
    for root in DB_ROOTS:
        cand = root / "blast" / "ref_prok_rep_genomes"
        try:
            if any(cand.parent.glob(cand.name + ".*")):
                return str(cand)
        except OSError:
            continue
    return ""


# Read-tag stripping identical to Kraken ID Parse's own pairing logic, so the
# sample name and R1/R2 selection match what that tool would pick on its own.
_KRAKEN_READ_TAG_RE = re.compile(r'(?:_R([12])(?:_\d+)?|_([12]))\.fastq\.gz$', re.IGNORECASE)


def _kraken_strip_read_tag(filename: str):
    m = _KRAKEN_READ_TAG_RE.search(filename)
    if m:
        return filename[:m.start()], (m.group(1) or m.group(2))
    return filename[:-len(".fastq.gz")], None


def _find_sample_fastqs(download_dir: Path, sample: str):
    """Return (r1, r2) Paths for a sample from <project>/download/.

    Matches the sample's read files by stripping Illumina/SRA read tags, with
    the same prefix fallback used elsewhere (sample ``13-1941-6`` matches
    ``13-1941-6_S4_L001_R1_001.fastq.gz``). r2 is None for single-end.
    """
    if not download_dir.is_dir():
        return None, None
    try:
        all_fq = sorted(download_dir.glob("*.fastq.gz"))
    except OSError:
        return None, None
    r1 = r2 = single = None
    for fq in all_fq:
        base, tag = _kraken_strip_read_tag(fq.name)
        if base != sample and not base.startswith(f"{sample}"):
            continue
        # Require the bare sample name to match the file's base (exact) or be a
        # prefix up to a lane/index separator, to avoid matching "S1" to "S10".
        if base != sample and not base.startswith(f"{sample}_"):
            continue
        if tag == "1":
            r1 = r1 or fq
        elif tag == "2":
            r2 = r2 or fq
        else:
            single = single or fq
    if r1:
        return r1, r2
    if single:
        return single, None
    return None, None


def _resolve_step1_sample_dir(step1_dir: Path, sample: str) -> Optional[Path]:
    """Find a sample's step1 output dir, for sourcing its FASTQs.

    The normal GUI flow keeps the inputs in ``<project>/download/`` and step1
    only holds symlinks back to them. But data run *outside* the GUI (vsnp3 on
    the command line, then dropped into a project) lands as step1 output with
    the real FASTQs inside ``step1/<sample>/`` and an empty ``download/``. This
    locates that folder so Kraken can still find the reads. Dir name usually
    equals the sample; fall back to the same prefix matching used elsewhere.
    """
    if not step1_dir.is_dir():
        return None
    exact = step1_dir / sample
    if exact.is_dir():
        return exact
    for name in _step1_sample_names(step1_dir):
        if name == sample or name.startswith(f"{sample}_") or sample.startswith(f"{name}_"):
            return step1_dir / name
    return None


def _dash_delimited_import_name(filename: str) -> str:
    """Rename a parsed read file so vSNP treats it as a NEW, distinct sample.

    vSNP keys a sample on the text left of the first underscore, so
    ``<sample>_<taxon>_R1.fastq.gz`` would collapse back to ``<sample>`` and
    overwrite the original run. Replacing every underscore in the
    sample-identifying stem with a dash (keeping only the ``_R1``/``_R2``
    read-tag underscore) yields a unique name like
    ``<sample>-<taxon-words>_R1.fastq.gz``.
    """
    m = _KRAKEN_READ_TAG_RE.search(filename)
    if not m:
        if filename.endswith(".fastq.gz"):
            stem = filename[: -len(".fastq.gz")]
            return stem.replace("_", "-") + ".fastq.gz"
        return filename.replace("_", "-")
    stem = filename[: m.start()]
    tag = filename[m.start():]  # keep the read tag (e.g. "_R1.fastq.gz") verbatim
    return stem.replace("_", "-") + tag


def _import_parsed_reads(run_dir: Path, download_dir: Path) -> List[str]:
    """Copy a Kraken run's taxon-parsed reads into the project's inputs.

    parse_reads.py writes ``<token>_<taxon>_R1.fastq.gz`` / ``_R2`` at the top
    level of ``run_dir``. Each is copied into ``<project>/download/`` under a
    dash-delimited name (see _dash_delimited_import_name) so vSNP sees a brand
    new sample and a re-run does not overwrite the original sample's results.
    Returns the destination filenames created.

    Match on the read-tag suffix rather than the taxon string: the canonical
    taxon the tool stamps into the filename can differ from the user-entered
    search taxon (e.g. "Mycobacterium tuberculosis" → "..._complex"), so a
    taxon-prefixed glob silently imports nothing. Every ``*_R1``/``*_R2`` (or
    ``_1``/``_2``) ``.fastq.gz`` at the top level is a parsed output — the
    ``kraken/`` subdir holds reports, not reads, and the glob is non-recursive."""
    imported: List[str] = []
    try:
        download_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return imported
    for src in sorted(run_dir.glob("*.fastq.gz")):
        if not src.is_file() or not _KRAKEN_READ_TAG_RE.search(src.name):
            continue
        dest = download_dir / _dash_delimited_import_name(src.name)
        try:
            shutil.copy2(src, dest)
            imported.append(dest.name)
        except OSError:
            continue
    return imported


def _kraken_taxa_payload(**extra) -> Dict[str, Any]:
    entries = _ktn.entries(_KRAKEN_GUI_ROOT)
    saved = _ktn.saved_path()
    try:
        shown = "~/" + str(saved.relative_to(Path.home()))
    except ValueError:
        shown = str(saved)
    return {"taxa": [e["name"] for e in entries], "entries": entries, "saved_file": shown, **extra}


@app.get("/api/kraken/taxa")
def kraken_taxa():
    """Every Kraken target name: shipped with Kraken ID Parse, then saved by users."""
    return _kraken_taxa_payload()


class KrakenTaxonPayload(BaseModel):
    name: str


@app.post("/api/kraken/taxa")
def kraken_taxa_add(payload: KrakenTaxonPayload):
    """Save a new target name (no duplicates, case-insensitive)."""
    try:
        res = _ktn.add(_KRAKEN_GUI_ROOT, payload.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save to {_ktn.saved_path()}: {exc}")
    return _kraken_taxa_payload(name=res["name"], added=res["added"])


@app.post("/api/kraken/taxa/remove")
def kraken_taxa_remove(payload: KrakenTaxonPayload):
    """Remove a saved target name. Names that ship with Kraken ID Parse stay."""
    try:
        res = _ktn.remove(_KRAKEN_GUI_ROOT, payload.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save to {_ktn.saved_path()}: {exc}")
    return _kraken_taxa_payload(removed=res["removed"])


@app.get("/api/projects/{project}/kraken/report-taxa")
def kraken_report_taxa(project: str, min_percent: float = 0.01):
    """Taxon names Kraken reported in this project's runs, best evidence first,
    so a new target name can be picked with Kraken's own spelling."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    best: Dict[str, Dict[str, Any]] = {}
    kdir = project_dir / "kraken"
    try:
        sample_dirs = [d for d in kdir.iterdir() if d.is_dir() and not d.name.startswith(".")] if kdir.is_dir() else []
    except OSError:
        sample_dirs = []
    for sdir in sample_dirs:
        reports = sorted((sdir / "kraken").glob("*_reportkraken.txt")) if (sdir / "kraken").is_dir() else []
        if not reports:
            continue
        report = max(reports, key=lambda r: r.stat().st_mtime)
        seen_here = set()
        for row in _ktn.report_names(report, max(0.0, min_percent)):
            key = row["name"].lower()
            if key in seen_here:
                continue
            seen_here.add(key)
            cur = best.get(key)
            if cur is None:
                best[key] = {**row, "samples": 1, "best_sample": sdir.name}
            else:
                cur["samples"] += 1
                if row["percent"] > cur["percent"]:
                    cur.update(percent=row["percent"], reads=row["reads"], best_sample=sdir.name)
    rows = sorted(best.values(), key=lambda r: (-r["percent"], r["name"].lower()))
    return {"names": rows[:2000], "total": len(rows)}


def _kraken_db_survey() -> Dict[str, Any]:
    """Every Kraken2 database a vSNP-launched run can use, and the one it uses
    until another is picked: the site's shared list, the ones this user added in
    either GUI, and the ones bdtools installed. Kraken ID Parse shows the same
    list, from the same module (kraken_databases.py)."""
    kgui = _kraken_gui_config()
    return _kdb.survey(kgui, DB_ROOTS,
                       chosen=load_config().get("kraken_db", "") or kgui.get("kraken_db", ""),
                       fallback=_existing_site_kraken_db())


@app.get("/api/kraken/dbs")
def kraken_dbs():
    """The Kraken2 databases the Kraken dialog offers (see _kraken_db_survey)."""
    return _kraken_db_survey()


class KrakenDbAddPayload(BaseModel):
    path: str
    # None: the shared list when this account may change it, else the user's own.
    share: Optional[bool] = None


class KrakenDbRemovePayload(BaseModel):
    path: str
    source: str = _kdb.YOURS


@app.post("/api/kraken/dbs/add")
def kraken_dbs_add(payload: KrakenDbAddPayload):
    """Add a Kraken2 database from the Kraken dialog. The user's own go into the
    Kraken ID Parse config, so both GUIs offer them. A refusal's detail is
    {"message", "fix", "holds"} (kraken_databases.Refused)."""
    try:
        res = _kdb.add(payload.path, _kraken_gui_config_for_edit(), _save_kraken_gui_config,
                       share=payload.share, fallback=_existing_site_kraken_db())
    except _kdb.Refused as exc:
        raise HTTPException(status_code=400, detail=exc.detail())
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save the database list: {exc}")
    return {"result": res, **_kraken_db_survey()}


@app.post("/api/kraken/dbs/remove")
def kraken_dbs_remove(payload: KrakenDbRemovePayload):
    """Take a database off the user's list or the shared one; no files go."""
    try:
        res = _kdb.remove(payload.path, _kraken_gui_config_for_edit(), _save_kraken_gui_config,
                          source=payload.source)
    except _kdb.Refused as exc:
        raise HTTPException(status_code=400, detail=exc.detail())
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save the database list: {exc}")
    return {"result": res, **_kraken_db_survey()}


@app.get("/api/kraken/blast-dbs")
def kraken_blast_dbs():
    """BLAST databases available to a vSNP-launched Kraken run, and which one a
    run would use right now.

    The Kraken ID Parse tool owns BLAST database configuration, and this mirrors
    its saved list so the vSNP Kraken dialog can offer the same choices. Without this the dialog silently used whatever that
    tool last set, with no way to see or change it from here — which is exactly
    what a full identification run BLASTs against."""
    cfg = load_config()
    _kgui = _kraken_gui_config()
    current = (cfg.get("blast_db", "") or "").strip() \
        or str(_kgui.get("blast_db", "") or "").strip() \
        or _existing_site_blast_db()
    options: List[str] = []
    for p in [current,
              str(_kgui.get("blast_db", "") or "").strip(),
              *(_kgui.get("saved_blast_dbs") or []),
              _existing_site_blast_db()]:
        p = str(p or "").strip()
        if p and p not in options:
            options.append(p)
    # NCBI's remote nt is always reachable and is the pipeline's own default, so
    # it stays selectable even when no local database is configured.
    if "nt" not in options:
        options.append("nt")
    return {"current": current or "nt", "databases": options}


def _sibling_arch_pin(env_bin: str) -> str:
    """'/usr/bin/arch -arm64' (or -x86_64) for the env holding env_bin, else ''.

    Reads the platform the env was BUILT for off its conda-meta records —
    majority vote over per-package "subdir", the same rule the suite's
    launchers use — and returns the pin that makes every universal binary in
    that env run its matching slice. Empty when the env records nothing
    (noarch-only, or not a conda env): asserting nothing is the honest default.
    """
    if not env_bin:
        return ""
    meta = Path(env_bin).parent / "conda-meta"
    counts: dict = {}
    try:
        for mj in meta.glob("*.json"):
            try:
                sd = json.loads(mj.read_text(encoding="utf-8")).get("subdir", "")
            except Exception:
                continue
            if sd and sd != "noarch":
                counts[sd] = counts.get(sd, 0) + 1
    except OSError:
        return ""
    top = max(counts, key=counts.get) if counts else ""
    return {"osx-arm64": "/usr/bin/arch -arm64",
            "osx-64": "/usr/bin/arch -x86_64"}.get(top, "")


def _resolve_kraken_runtime() -> Dict[str, str]:
    """Locate the Kraken ID Parse install's python + bin.

    Resolution order:
      1. BDTOOLS_SIBLING_ENV_KRAKEN_ID_PARSE_GUI — the launcher's own answer.
         tool_launch.resolve() walks shared -> own -> personal conda env and
         exports the result, so a dashboard/bdtools launch always hands off to
         the same env `bdtools doctor` graded. This is the only reliable way
         to find a NAMED conda env (<conda base>/envs/kraken_id_parse); path
         guessing cannot.
      2. <kraken checkout>/env — the server/site layout, where each tool's
         env lives (or is symlinked) inside its checkout.
      3. <conda base>/envs/kraken_id_parse across the conda bases this
         process can see (CONDA_EXE first, then the common home-dir bases) —
         covers a personal install launched without the dashboard.
      4. This backend's own interpreter ONLY if its env genuinely carries the
         kraken toolchain (kraken2 sits next to it) — a deliberately bundled
         all-in-one env. Otherwise python is returned EMPTY and the caller
         must refuse to run: silently substituting this interpreter used to
         turn a clear "kraken env not found" into a ModuleNotFoundError three
         imports deep in kraken_id_parse.py.

    Returns {python, gui_root, env_bin, looked}; `looked` lists every
    location tried, for the caller's error message."""
    looked: List[str] = []
    candidates: List[Path] = []
    sib = os.environ.get("BDTOOLS_SIBLING_ENV_KRAKEN_ID_PARSE_GUI", "").strip()
    if sib:
        candidates.append(Path(sib))
    candidates.append(_KRAKEN_GUI_ROOT / "env")
    conda_bases: List[Path] = []
    conda_exe = os.environ.get("CONDA_EXE", "").strip()
    if conda_exe:
        conda_bases.append(Path(conda_exe).parent.parent)
    conda_bases += [Path.home() / b for b in
                    ("miniforge3", "miniconda3", "anaconda3", "mambaforge")]
    for base in conda_bases:
        candidates.append(base / "envs" / "kraken_id_parse")

    env_dir = None
    for cand in candidates:
        if str(cand) in looked:
            continue
        if (cand / "bin" / "python").exists():
            env_dir = cand
            break
        looked.append(str(cand))
    if env_dir is not None:
        return {
            "python": str(env_dir / "bin" / "python"),
            "gui_root": str(_KRAKEN_GUI_ROOT),
            "env_bin": str(env_dir / "bin"),
            "looked": looked,
        }
    own_bin = Path(sys.executable).parent
    if (own_bin / "kraken2").exists():
        return {
            "python": sys.executable,
            "gui_root": str(_KRAKEN_GUI_ROOT),
            "env_bin": str(own_bin),
            "looked": looked,
        }
    return {"python": "", "gui_root": str(_KRAKEN_GUI_ROOT), "env_bin": "",
            "looked": looked}


class KrakenRunRequest(BaseModel):
    sample: str
    # "full": classify + parse reads + assemble + BLAST identification (needs a
    # taxon). "parse_only": classify + parse target reads, then stop — skips
    # assembly/BLAST/coverage (needs a taxon). "kraken_only": Kraken2 + Krona
    # graph only (no taxon needed).
    mode: str = "full"
    taxon: Optional[str] = None
    kraken_db: Optional[str] = None
    blast_db: Optional[str] = None


@app.get("/api/kraken/runs/active")
def kraken_runs_active():
    """Every Kraken run still going, oldest first, in any project.

    The page shows one chip per run. It knows the runs it started; a reloaded
    page knows none, and without this a run in progress could be neither seen
    nor stopped until it ended."""
    runs = [
        {**(job.get("info") or {}), "job_id": job["id"], "started_at": job.get("started_at")}
        for job in job_manager.list_jobs()
        if job.get("name") == "kraken" and job.get("status") == "running"
    ]
    return {"runs": sorted(runs, key=lambda r: r["started_at"] or "")}


def _drop_stopped_kraken_dir(run_dir: Path, job_id: str, pgid: Optional[int]) -> None:
    """Remove the output folder of a Kraken run that was stopped before it had
    a result. Only for a folder that run created.

    A folder under kraken/ is how the GUI knows a sample has Kraken results, so
    a stopped run's folder would put a Krona button on the sample with no chart
    behind it. Once the chart exists the run has a result, and everything stays.
    """
    if any(run_dir.rglob("*_krona.html")):
        return
    # Out of sight first, in one step: the page lists kraken/ again as soon as
    # it sees the run has ended, and dot folders are not listed.
    aside = run_dir.with_name(f".stopped-{job_id}")
    try:
        run_dir.rename(aside)
    except OSError:
        logger.warning("stopped Kraken run: could not set %s aside", run_dir, exc_info=True)
        return
    # A child that is slow to go may still be writing in there.
    for _ in range(50):
        if not pgid or not _pgid_alive(int(pgid)):
            break
        time.sleep(0.2)
    shutil.rmtree(aside, ignore_errors=True)


@app.post("/api/projects/{project}/kraken/run")
def kraken_run(project: str, payload: KrakenRunRequest):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")

    if not _KRAKEN_GUI_ROOT.is_dir():
        raise HTTPException(
            status_code=503,
            detail=f"Kraken ID Parse is not installed at {_KRAKEN_GUI_ROOT}.",
        )
    script = _KRAKEN_GUI_ROOT / "bin" / "kraken_id_parse.py"
    if not script.is_file():
        raise HTTPException(status_code=503, detail=f"Kraken pipeline script missing: {script}")

    mode = (payload.mode or "full").strip()
    kraken_only = mode == "kraken_only"
    parse_only = mode == "parse_only"
    taxon = (payload.taxon or "").strip()
    if not kraken_only and not taxon:
        raise HTTPException(status_code=400, detail="A target taxon is required for this run mode.")

    sample = (payload.sample or "").strip()
    if not sample or "/" in sample or sample.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid sample name")

    r1, r2 = _find_sample_fastqs(project_dir / "download", sample)
    if r1 is None:
        # Data run outside the GUI (command-line vsnp3, then placed in a
        # project) has an empty download/ and keeps its FASTQs inside
        # step1/<sample>/. Fall back to that so Kraken can still run on it.
        step1_sample_dir = _resolve_step1_sample_dir(project_dir / "step1", sample)
        if step1_sample_dir:
            r1, r2 = _find_sample_fastqs(step1_sample_dir, sample)
    if r1 is None:
        raise HTTPException(
            status_code=404,
            detail=f"No FASTQ files found for sample {sample!r} in the project's download/ or step1/{sample}/ folder.",
        )

    # Name the output dir EXACTLY as the Kraken ID Parse tool would when run
    # from its own GUI on these same FASTQs (read-tag stripped from R1). This
    # keeps <project>/kraken/<dir> identical no matter which GUI launched the
    # run, so the Kraken GUI — which lists samples by that stripped name —
    # finds the results instead of showing "No Kraken results yet".
    kraken_sample = _kraken_strip_read_tag(r1.name)[0]

    # Kraken/BLAST DB resolution, in order:
    #   1. request override (payload)
    #   2. vsnp GUI's own config (if a user set one here)
    #   3. the Kraken ID Parse GUI's config — inherit whatever DB that tool is
    #      already using, so a working Kraken GUI means a working vSNP Kraken run
    #   4. Kraken2 only: the first database on the site's shared list that this
    #      account can open (kraken_databases.survey)
    #   5. the site database root — ONLY if that DB actually exists on disk. A
    #      new deployment must resolve to "" (and get a pointed error below),
    #      never to another site's layout.
    _kgui = _kraken_gui_config()
    kraken_db = (payload.kraken_db or "").strip() or _kraken_db_survey()["current"]
    blast_db = (payload.blast_db or "").strip() or cfg.get("blast_db", "") \
        or str(_kgui.get("blast_db", "") or "").strip() \
        or _existing_site_blast_db()
    if not kraken_db:
        raise HTTPException(
            status_code=400,
            detail=(
                "There is no Kraken2 database to run with. Add one under Kraken2 "
                "database in the Run Kraken ID Parse window."
            ),
        )
    unusable = _kdb.why_unusable(kraken_db)
    if unusable:
        raise HTTPException(status_code=400, detail=unusable)

    run_dir = project_dir / "kraken" / kraken_sample
    # Guard against two runs racing on the same output dir (they'd clobber each
    # other's temp/output folders). Track the last job id in a sentinel file,
    # the same pattern step1 uses with .step1_job_id.
    job_id_file = run_dir / ".kraken_job_id"
    if job_id_file.exists():
        prior = job_manager.get_job(job_id_file.read_text(encoding="utf-8").strip())
        if prior and prior.get("status") == "running":
            raise HTTPException(
                status_code=409,
                detail=f"A Kraken run is already in progress for {sample}.",
            )
    made_run_dir = not run_dir.exists()
    run_dir.mkdir(parents=True, exist_ok=True)
    # The charts already here, so the run's end can name the database of the
    # one it adds (a chart's name carries only its time). A database known now
    # only from the kraken log this run will replace is written down first.
    try:
        kraken_charts.keep_known(run_dir)
    except OSError:
        logger.warning("Kraken run: could not record earlier charts' databases in %s", run_dir, exc_info=True)
    charts_before = kraken_charts.chart_relpaths(run_dir)

    rt = _resolve_kraken_runtime()
    if not rt["python"]:
        raise HTTPException(
            status_code=503,
            detail=(
                "The Kraken ID Parse environment was not found, so this run "
                "cannot start. Looked at: " + "; ".join(rt["looked"]) + ". "
                "If Kraken ID Parse lives in a named conda env, link it where "
                "sibling tools can find it: "
                f"ln -sfn <env prefix> {_KRAKEN_GUI_ROOT / 'env'} — or launch "
                "vSNP through the tools dashboard, which passes the resolved "
                "env in BDTOOLS_SIBLING_ENV_KRAKEN_ID_PARSE_GUI."
            ),
        )
    # Pin the hand-off to the KRAKEN env's own architecture, not this backend's.
    # This backend is arch-pinned by its launcher for the VSNP env — but the
    # sibling env may be built for a different platform (real on lab Macs:
    # osx-64 and osx-arm64 envs side by side), and a universal binary in it
    # (the August 2026 incident: kraken's perl) picks its slice from the
    # inherited preference. Enforcing the sibling env's recorded platform here
    # makes the hand-off run the way the Kraken GUI itself runs it. The
    # launcher exports a ready-made prefix; the conda-meta derivation is the
    # self-contained fallback so a backend started outside the suite launcher
    # behaves identically.
    # Derived from the runtime RESOLVED FOR THIS REQUEST, never from
    # BDTOOLS_SIBLING_ARCH_* : that variable is stamped once at backend launch,
    # while _resolve_kraken_runtime re-resolves the kraken env on every request
    # — rebuild that env for the other platform mid-flight and a stamped pin is
    # exactly wrong. The local derivation reads the same conda-meta the
    # launcher's export reads, so when nothing changed they agree; when
    # something changed, the fresh answer wins.
    arch_pin = ""
    if sys.platform == "darwin" and os.path.exists("/usr/bin/arch"):
        arch_pin = _sibling_arch_pin(rt.get("env_bin") or "")
    parts = ([arch_pin] if arch_pin else []) + [shlex.quote(rt["python"]), "-u", shlex.quote(str(script)), "-r1", shlex.quote(str(r1))]
    if r2 is not None:
        parts += ["-r2", shlex.quote(str(r2))]
    if taxon:
        parts += ["-t", shlex.quote(taxon)]
    if kraken_db:
        parts += ["-k", shlex.quote(kraken_db)]
    if kraken_only:
        parts.append("--kraken-only")
    elif parse_only:
        parts.append("--no-blast")
    elif blast_db:
        parts += ["-b", shlex.quote(blast_db)]

    # Prepend the Kraken env bin so kraken2/krona/spades/seqkit resolve, and set
    # PYTHONPATH so the bin/ scripts' local imports work — exactly as the Kraken
    # GUI launches them.
    path_prefix = f"{rt['env_bin']}:" if rt["env_bin"] else ""
    command = (
        f'PYTHONUNBUFFERED=1 PYTHONPATH={shlex.quote(rt["gui_root"] + "/bin")} '
        f'PATH="{path_prefix}$PATH" {" ".join(parts)}'
    )

    if kraken_only:
        label = "Kraken-only (Krona)"
    elif parse_only:
        label = f"{taxon} (parse only)"
    else:
        label = taxon or "identification"

    # When the run extracts target reads (full or parse-only — anything with a
    # taxon), auto-import them into the project's inputs so the user can re-run
    # them through vSNP without manual copying. Renamed to a dash-delimited
    # sample so vSNP treats them as a distinct sample (see _import_parsed_reads).
    download_dir = project_dir / "download"
    output_prefix = taxon.replace(" ", "_") if taxon else ""

    def _on_kraken_done(jid, exit_code, started, finished,
                        _run_dir=run_dir, _dl=download_dir,
                        _prefix=output_prefix, _kraken_only=kraken_only,
                        _made_run_dir=made_run_dir, _before=charts_before,
                        _db=kraken_db, _mode=mode, _taxon=taxon):
        # Whatever the end (a full run that failed at BLAST still made its
        # chart), say which database the chart this run added came from.
        try:
            kraken_charts.record_new_charts(_run_dir, _before, _db, _mode, _taxon)
        except OSError:
            logger.warning("Kraken run: could not record the chart's database in %s", _run_dir, exc_info=True)
        job = job_manager.get_job(jid) or {}
        if job.get("status") == "cancelled":
            if _made_run_dir:
                _drop_stopped_kraken_dir(_run_dir, jid, job.get("pid"))
            return
        if exit_code != 0 or _kraken_only or not _prefix:
            return
        imported = _import_parsed_reads(_run_dir, _dl)
        if imported:
            logger.info(
                "kraken auto-import: copied %d parsed read file(s) into %s: %s",
                len(imported), _dl, ", ".join(imported),
            )

    # The command, and when it started, beside the results: the run's
    # provenance, and how a chart is matched to its database if this backend
    # is gone before the run ends (kraken_charts).
    try:
        kraken_charts.log_run_start(run_dir, project, sample, label, command)
    except OSError:
        logger.warning("Kraken run: could not log the command in %s", run_dir, exc_info=True)
    job_id = job_manager.start_job(
        name="kraken",
        command=command,
        cwd=run_dir,
        env=build_env(cfg),
        finalize_callback=_on_kraken_done,
        # The form as it was sent, for kraken_runs_active.
        info={
            "project": project, "sample": sample, "mode": mode, "taxon": taxon,
            "kraken_db": kraken_db, "blast_db": (payload.blast_db or "").strip(),
        },
    )
    job_id_file.write_text(job_id, encoding="utf-8")
    return {"job_id": job_id, "run_dir": str(run_dir), "sample": kraken_sample, "mode": mode if mode in ("kraken_only", "parse_only", "full") else "full", "label": label}


@app.get("/api/projects/{project}/step1/edits")
def step1_edits(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    if not step1_dir.exists():
        raise HTTPException(status_code=404, detail="Step1 directory not found")
    # Both artifacts of an edit — the patched VCF and its log — live under
    # vcf_edits/, so only a sample dir holding one has anything to report.
    # Which dirs those are is a direct-child question, so the Step 1 index
    # answers it (every dir under step1/, hidden and scaffolding included, as
    # the exists() check before it did) without a stat per sample.
    lst = step1_index.listing(step1_dir)
    fx = step1_index.facts(step1_dir, lst)

    def _sample_edits(s: step1_index.Sample) -> Optional[Tuple[str, Dict[str, Any]]]:
        sample_dir = Path(s.path)
        sample = s.name
        # Non-recursive on purpose: a **/ glob here walked every sample's whole
        # output subtree per request — the same class of cost that made the
        # status endpoint time out at ~1000 samples. The zc VCF only ever
        # lives under alignment_*/ (or the legacy plain alignment/).
        vcf_candidates = sorted(
            _align_glob(sample_dir, f"{sample}*zc.vcf*"), key=lambda p: p.stat().st_mtime
        )
        source_vcf = vcf_candidates[-1] if vcf_candidates else None
        patched_vcf = _find_patched_vcf(sample_dir, sample, source_vcf)
        edit_log = _edit_log_path(sample_dir, sample)
        if patched_vcf or edit_log.exists():
            return sample, {
                "patched_vcf": str(patched_vcf) if patched_vcf else "",
                "edit_log": str(edit_log) if edit_log.exists() else "",
                "edited": bool(patched_vcf) and edit_log.exists()
            }
        return None

    with_edits = [s for s in lst.samples if fx.get(s.name, {}).get("edits")]
    # The few that have one, at once: each check is a round trip on shared storage.
    return dict(e for e in fan_out(_sample_edits, with_edits) if e is not None)




def _step2_named_run_dir(step2_dir: Path, run_id: str) -> Optional[Path]:
    """The comparison folder `run_id` names, in two stats and no listing.

    step2/{run_id}/, else the pre-2026-06 step2/runs/{run_id}/; None when
    neither is a folder. The two name guards reproduce exactly what membership
    of _step2_run_dirs protects against: _STEP2_COMPARISON_RE pins the shape
    (so "vcf_database" or "runs" cannot be addressed), and the basename check
    stops path traversal.
    """
    if not (run_id and _STEP2_COMPARISON_RE.match(run_id) and Path(run_id).name == run_id):
        return None
    for candidate in (step2_dir / run_id, step2_dir / "runs" / run_id):
        if candidate.is_dir():
            return candidate
    return None


def _resolve_step2_output_dir(step2_dir: Path, run_id: Optional[str]) -> Path:
    """Resolve which directory to read step2 outputs from.

    Priority:
    1. Explicit run_id → step2/{run_id}/ (or legacy step2/runs/{run_id}/)
    2. .current_run, but ONLY while a job is alive in it, or if it has output
    3. Newest run by name that actually produced something
    4. Newest run by name, whatever state it is in
    5. Legacy flat layout: step2/ itself

    Steps 2 and 3 are the whole fix for a blank results pane. Picking the newest
    name unconditionally meant the pane defaulted to whatever folder step2/run
    had just created — and for as long as staging takes, that folder holds
    nothing but loose VCFs, so the pane went blank on every large run and stayed
    blank forever on a run whose job never started. Skipping to the newest run
    that has output makes the incident invisible: the user sees their last good
    comparison instead of a false "no outputs" on a project holding 294 of them.

    A live run still wins, because watching a comparison you just launched fill
    in is the point; the pane explains the running state rather than blanking.
    """
    if run_id and run_id != "legacy":
        # An explicit choice is always honoured, even when it has nothing to
        # show. The pane explains that folder's state; silently substituting a
        # different run would be worse than an honest empty one.
        #
        # Fast path first: an explicit id that names a real folder costs two
        # stats instead of listing every run dir — which matters because the
        # run_id-scoped requests are the MANY ones (a comparison selection on
        # the 400-folder Ames project made ~65 of them, each paying a ~400-stat
        # listing just to look up a key it already had).
        named = _step2_named_run_dir(step2_dir, run_id)
        if named is not None:
            return named
        run_dirs = _step2_run_dirs(step2_dir)
        if run_id in run_dirs:
            return run_dirs[run_id]
    else:
        run_dirs = _step2_run_dirs(step2_dir)
    if run_id == "legacy":
        return step2_dir
    if not run_dirs:
        return step2_dir  # legacy flat

    newest_first = _step2_runs_newest_first(run_dirs.keys())
    live_run_id = _step2_live_run_id(step2_dir)

    current_file = step2_dir / ".current_run"
    current_ts = ""
    try:
        if current_file.exists():
            current_ts = current_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        current_ts = ""
    if current_ts in run_dirs:
        if current_ts == live_run_id or _step2_run_shape(run_dirs[current_ts])["has_results"]:
            return run_dirs[current_ts]

    for candidate in newest_first:
        if candidate == live_run_id or _step2_run_shape(run_dirs[candidate])["has_results"]:
            return run_dirs[candidate]
    # Nothing anywhere has output. Return the newest so the pane can say what
    # state it is in rather than falling through to the flat legacy layout.
    return run_dirs[newest_first[0]]


@app.get("/api/projects/{project}/step2_outputs")
def step2_outputs(project: str, run_id: Optional[str] = Query(None)):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    if not step2_dir.exists():
        raise HTTPException(status_code=404, detail="Step2 directory not found")
    output_dir = _resolve_step2_output_dir(step2_dir, run_id)

    def _safe_name(value: str) -> str:
        return "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in value)

    top = []
    html_files = sorted(output_dir.glob("*.html"), key=lambda p: p.stat().st_mtime)
    if html_files:
        latest_html = html_files[-1]
        top.append({
            "label": latest_html.name,
            "path": str(latest_html),
            "type": "html",
            "download_name": f"{_safe_name(project)}__{latest_html.name}",
        })
    for f in output_dir.glob("*.zip"):
        top.append({
            "label": f.name,
            "path": str(f),
            "type": "zip",
            "download_name": f"{_safe_name(project)}__{f.name}",
        })
    mismatch_report = output_dir / "mismatch_report.csv"
    if mismatch_report.exists():
        top.append({
            "label": mismatch_report.name,
            "path": str(mismatch_report),
            "type": "csv",
            "download_name": f"{_safe_name(project)}__{mismatch_report.name}",
        })
    top.sort(key=lambda x: x["label"])

    group_dirs: List[Path] = []
    for d in sorted(output_dir.iterdir()):
        if not d.is_dir():
            continue
        if d.name in _STEP2_NON_GROUP_DIRS or _STEP2_STAMP_ONLY_RE.match(d.name):
            continue
        if d.name.startswith("."):
            continue
        group_dirs.append(d)

    def _is_file(e) -> bool:
        try:
            return e.is_file()
        except OSError:
            return False

    def _group(d: Path) -> Optional[Dict[str, Any]]:
        # One listing of the group folder answers everything below: the fasta
        # lookup (three globs before), the labeled-tree set and the file list
        # (two more listings and a stat per file before) — about sixteen
        # round trips a group down to one, plus the alignment's stat. Same
        # rules as the pathlib calls it replaces: case-sensitive, dotfiles
        # included, symlinks followed.
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            entries = []
        fasta_path = None
        for pattern in ("*.fasta", "*.fa", "*.fna"):
            matches = [e.name for e in entries if fnmatch.fnmatchcase(e.name, pattern)]
            if matches:
                fasta_path = d / matches[-1]
                break
        fasta_count, fasta_columns, fasta_has_outgroup = _fasta_dims(fasta_path)
        # The reference/outgroup is a record in the alignment but not a sample of
        # the group, so it is not counted as one. Only subtracted when it is
        # actually there — a group aligned without an outgroup would otherwise be
        # reported one sample short.
        sample_count = fasta_count - 1 if fasta_has_outgroup else fasta_count
        # If a *_labeled.tre exists for a base group tree, hide the unlabeled
        # sibling — labeled has the lineage prefix prepended to each leaf
        # (e.g. L4_ERR2704709_zc.vcf), which is what makes the tree useful
        # for placing run samples in context. Unlabeled file is still on
        # disk for anyone going via the filesystem.
        labeled_bases = {
            e.name.removesuffix("_labeled.tre")
            for e in entries
            if e.name.endswith("_labeled.tre") and _is_file(e)
        }
        files = []
        for e in entries:
            if _is_file(e):
                if e.name.endswith(".tre") and not e.name.endswith("_labeled.tre"):
                    if e.name.removesuffix(".tre") in labeled_bases:
                        continue
                ext = Path(e.name).suffix.lstrip(".")
                files.append({
                    "label": e.name,
                    "path": e.path,
                    "type": ext or "file",
                    "download_name": f"{_safe_name(project)}__{_safe_name(d.name)}__{e.name}",
                })
            elif e.name == "posthoc":
                try:
                    if not e.is_dir():
                        continue
                    with os.scandir(e.path) as pit:
                        sub = sorted(pit, key=lambda x: x.name)
                except OSError:
                    continue
                for pf in sub:
                    if _is_file(pf):
                        ext = Path(pf.name).suffix.lstrip(".")
                        files.append({
                            "label": f"posthoc/{pf.name}",
                            "path": pf.path,
                            "type": ext or "file",
                            "download_name": f"{_safe_name(project)}__{_safe_name(d.name)}__posthoc__{pf.name}",
                        })
        if not files:
            return None
        return {
            "name": d.name,
            "files": files,
            "posthoc_possible": fasta_count >= 3,
            "posthoc_reason": "" if fasta_count >= 3 else "Requires a FASTA with at least 3 sequences",
            "posthoc_sequence_count": fasta_count,
            # The group's shape, for the results pane to show beside its name.
            # Zero on the degenerate groups vSNP3 marks TOO_FEW_SAMPLES (a
            # header and no sequence); the pane shows nothing rather than
            # "1 x 0".
            "sample_count": sample_count,
            "snp_count": fasta_columns,
        }

    # Every group at once: a 37-group run was 600 round trips one after another.
    groups = [g for g in fan_out(_group, group_dirs) if g is not None]
    resolved_run_id = output_dir.name if output_dir != step2_dir else "legacy"

    # When there is nothing to draw, say WHY. "No Step 2 outputs found yet." was
    # not merely unhelpful here, it was false: the run this pane had landed on
    # held 8,017 staged VCFs and had never been started, so its outputs were not
    # pending — nothing had ever been asked to produce them. Everything below is
    # derived from the folder, so it is as accurate for a command-line run as
    # for one the GUI launched.
    empty_reason = None
    if not top and not groups and output_dir != step2_dir:
        shape = _step2_run_shape(output_dir)
        live_run_id = _step2_live_run_id(step2_dir)
        is_live = resolved_run_id == live_run_id
        state = _step2_run_state(shape, is_live)
        newest_with_results = ""
        sibling_runs = _step2_run_dirs(step2_dir)
        for candidate in _step2_runs_newest_first(sibling_runs.keys()):
            if candidate == resolved_run_id:
                continue
            # sibling_runs, not step2_dir/candidate — pre-2026-06 projects keep
            # their runs under step2/runs/<ts> and the map already knows where.
            if _step2_run_shape(sibling_runs[candidate])["has_results"]:
                newest_with_results = candidate
                break
        empty_reason = {
            "state": state,
            "live": is_live,
            "staged_vcfs": shape["staged_vcfs"],
            "group_dirs": shape["groups"],
            "gui_launched": shape["has_gui_cmd"],
            # Resumable means: VCFs are staged and waiting, and no job is
            # working in the folder. vsnp3 takes the staged copies from -wd, so
            # a stalled run needs dispatching, not re-staging.
            "can_resume": bool(shape["staged_vcfs"]) and not is_live
                          and state in ("staged", "interrupted"),
            "newest_with_results": newest_with_results,
        }

    # Added after the block above on purpose: a log is not a result, and a run
    # that left nothing else must still be reported as having none.
    run_log = output_dir / STEP2_LOG_NAME
    if run_log.is_file():
        top.append({
            "label": run_log.name,
            "path": str(run_log),
            "type": "log",
            "download_name": f"{_safe_name(project)}__{run_log.name}",
        })

    return {
        "top": top,
        "groups": groups,
        "run_id": resolved_run_id,
        "empty_reason": empty_reason,
        # Why this comparison failed, "" when it did not. Separate from
        # empty_reason because a failed run can still hold files: vsnp3 writes
        # its zip of the starting VCFs before the stages that usually fail.
        "failure": _step2_read_run_metadata(output_dir)["failure"],
    }


@app.get("/api/projects/{project}/step2/trees")
def step2_trees(project: str, run_id: Optional[str] = Query(None)):
    """List the latest .tre file per group under step2/."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step2_dir = project_dir / "step2"
    if not step2_dir.exists():
        raise HTTPException(status_code=404, detail="Step2 directory not found")
    output_dir = _resolve_step2_output_dir(step2_dir, run_id)
    trees = []
    for d in sorted(output_dir.iterdir()):
        if not d.is_dir():
            continue
        if d.name in _STEP2_NON_GROUP_DIRS or _STEP2_STAMP_ONLY_RE.match(d.name) or d.name.startswith("."):
            continue
        tre_files = sorted(d.glob("*.tre"), key=lambda p: p.stat().st_mtime)
        if not tre_files:
            continue
        latest = tre_files[-1]
        trees.append({
            "group": d.name,
            "name": latest.name,
            "path": str(latest),
            "size": latest.stat().st_size,
            "mtime": latest.stat().st_mtime,
        })
    return {"trees": trees}


@app.post("/api/bootstrap")
def bootstrap():
    cfg = load_config()
    root_dir = Path(__file__).resolve().parent.parent.parent
    script_path = root_dir / "scripts" / "bootstrap_vsnp3.sh"
    if not script_path.exists():
        raise HTTPException(status_code=404, detail="Bootstrap script not found")
    job_id = job_manager.start_job(
        name="bootstrap",
        command=f"bash {script_path}",
        cwd=root_dir,
        env=build_env(cfg)
    )
    return {"job_id": job_id}


# Bumped whenever the rendered HTML changes, so old cache entries are ignored
# rather than served as a stale preview.
#
# Forgetting this bump is not a cosmetic slip, and it has already cost a
# debugging round. v0.4.52 widened the position-header pattern so that influenza
# tables are recognised as variant tables at all — and left the version at "6".
# The xlsx file itself never changed, so the key did not change, so every
# influenza table previewed before the fix went on being served from cache
# rendered by the OLD pattern: no loci, no sample map, no clickable cells. The
# symptom was "clicking a SNP does nothing, not even a hover", on a build that
# contained the fix. Nothing about the deployment looked wrong, because nothing
# about the deployment was wrong.
#
# So: if a change alters a single byte of rendered preview HTML, bump this.
_XLSX_RENDER_VERSION = "25"  # 25: VP1 site headers are places on an anchor reference, and a cell takes its locus only from the resolver (24: the page bar says what a VP1 site header counts along (23: VP1 table cells carry a per-sample locus (22: VP1 site headers are sites, _nanopore rows resolve to the sample (21: "Download define filter" in the bar (20: "Add defining SNP…" and "Filter samples…" (19: the filter panel takes its rationale inline, no pop-ups (18: "Filter positions…" picks headers for the group's filter (17: column window)
#                                  (the windows themselves did not change — the ETag had to, so a
#                                  browser holding the old page does not keep it on a 304)
#                              16: windows record the rows drawn without reads; sample sets left the key
#                              14: escape cell text in <script>, sanitize font names

# Preview cache budget, in MB. This lives in the user's HOME by default, and a
# home directory on an HPC is usually quota'd — so it is capped, not left to
# grow. It genuinely would grow: one project here holds 2,330 SNP tables (480
# of them over 1 MB), which is ~700 MB of rendered HTML if someone browsed the
# lot, and a site has several such projects. Duplicates accumulate too, because
# the cache key includes which samples have BAMs and that set changes as Step 1
# progresses, re-caching the same table under a new key.
#
# Once the budget is exceeded the least-recently-used entries are dropped. A
# discarded entry costs one re-render, nothing more.
#
#   VSNP_GUI_PREVIEW_CACHE_MB   budget in MB; 0 disables caching entirely
#   VSNP_GUI_PREVIEW_CACHE_DIR  put the cache somewhere other than $HOME
#                               (scratch, node-local storage, a project volume)
_XLSX_CACHE_DEFAULT_MB = 400

# In-process memo of the most recently used PARSED windows, keyed by the disk
# cache entry's hash name (which already encodes every render input, so a
# different render is a different key and invalidation is inherent). Two
# entries: the table being scrolled plus the one it is being compared against.
# Without this, every 200-row scroll batch re-read and re-json.loads'd the
# whole ~34 MB window from disk to serve ~700 KB of rows.
_XLSX_WINDOW_MEMO: Dict[str, Any] = {}
_XLSX_WINDOW_MEMO_MAX = 2
_XLSX_WINDOW_MEMO_LOCK = threading.Lock()


def _etag_matches(if_none_match: str, etag: str) -> bool:
    """RFC 9110 If-None-Match against our entity tag (the cache file name).

    Handles the header as clients actually send it: a comma-separated list,
    each member optionally weak-prefixed (W/) and normally DQUOTE-wrapped,
    plus the '*' form. Weak comparison is correct for a conditional GET.
    """
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    for member in if_none_match.split(","):
        candidate = member.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate.startswith('"') and candidate.endswith('"') and len(candidate) >= 2:
            candidate = candidate[1:-1]
        if candidate == etag:
            return True
    return False


def _xlsx_window_memo_put(name: str, window: Any) -> None:
    # The lock is not optional. preview_xlsx is a sync endpoint, so requests
    # run CONCURRENTLY on FastAPI's threadpool, and the unguarded version of
    # this eviction loop — next(iter(dict)) then pop() — measurably raised
    # KeyError and "dictionary changed size during iteration" under 8 threads
    # on the deployed Python 3.12: two threads pick the same oldest key, the
    # second pop explodes, and a user's scroll batch 500s. The critical
    # section is three dict operations; contention is microseconds.
    with _XLSX_WINDOW_MEMO_LOCK:
        # pop-then-insert so a re-put refreshes recency (plain reassignment
        # would leave the key in its old insertion slot and evict the wrong
        # entry).
        _XLSX_WINDOW_MEMO.pop(name, None)
        _XLSX_WINDOW_MEMO[name] = window
        while len(_XLSX_WINDOW_MEMO) > _XLSX_WINDOW_MEMO_MAX:
            # dicts iterate in insertion order; drop the oldest entry.
            _XLSX_WINDOW_MEMO.pop(next(iter(_XLSX_WINDOW_MEMO)))


def _xlsx_cache_budget_bytes() -> int:
    try:
        mb = float(os.environ.get("VSNP_GUI_PREVIEW_CACHE_MB", "").strip()
                   or _XLSX_CACHE_DEFAULT_MB)
    except ValueError:
        mb = _XLSX_CACHE_DEFAULT_MB
    return max(0, int(mb * 1024 * 1024))


def _xlsx_cache_dir() -> Path:
    explicit = os.environ.get("VSNP_GUI_PREVIEW_CACHE_DIR", "").strip()
    if explicit:
        return Path(explicit)
    base = os.environ.get("XDG_CACHE_HOME", "").strip()
    root = Path(base) if base else Path.home() / ".cache"
    return root / "vsnp_gui" / "xlsx_preview"


def _xlsx_cache_prune(cache_dir: Path, budget: int) -> None:
    """Drop least-recently-used entries until the cache fits its budget.

    Best-effort and never fatal: a preview that cannot tidy up still serves.
    Recency is mtime, which is set on write and refreshed on read (see the
    touch in preview_xlsx) — atime is unreliable on the noatime/relatime
    mounts these filesystems typically use.
    """
    try:
        entries = []
        total = 0
        with os.scandir(cache_dir) as it:
            for e in it:
                if not e.name.endswith(".html"):
                    continue
                try:
                    st = e.stat()
                except OSError:
                    continue
                entries.append((st.st_mtime, st.st_size, e.path))
                total += st.st_size
        if total <= budget:
            return
        entries.sort()                      # oldest first
        for _mtime, size, path in entries:
            if total <= budget:
                break
            try:
                os.unlink(path)
                total -= size
            except OSError:
                pass
    except OSError:
        pass


def _xlsx_cache_path(
    target: Path,
    project: str,
    extra: str = "",
) -> Optional[Path]:
    """Where this file's rendered preview lives, or None if it can't be cached.

    The key covers the spreadsheet's identity (path, size, mtime) and every
    input that changes the OUTPUT that can be known without reading the
    project: the project, the renderer version, and `extra` (a clade
    selection, the metadata that renames rows). Which rows can open in IGV is
    deliberately NOT in it. It used to be — the full set of samples with a
    BAM — and building that set meant looking inside every Step 1 folder for
    every preview, cache hit or not: 24,000 folder reads on the largest
    project, minutes on shared storage, before the cache was even consulted.
    A cached window instead records the rows it drew without reads, and
    _preview_links_stale asks about just those (see preview_xlsx).

    Not stored in the project: a Step 2 run folder is something people zip up
    and share, and a shared project may well be read-only to the person
    previewing it. See _xlsx_cache_dir/_xlsx_cache_budget_bytes for where it
    does go and how big it is allowed to get.
    """
    if _xlsx_cache_budget_bytes() <= 0:
        return None
    try:
        st = target.stat()
        key = hashlib.sha256(
            "\x1e".join([
                _XLSX_RENDER_VERSION,
                str(target.resolve()),
                str(st.st_size),
                str(st.st_mtime_ns),
                project,
                extra,
            ]).encode("utf-8")
        ).hexdigest()
    except OSError:
        return None
    return _xlsx_cache_dir() / f"{key}.html"


# --- Tree-clade selections -> filtered SNP-table previews -------------------
#
# The tree viewer lets a user click a clade and open the group's SNP table
# subset to just that clade's samples (and just the SNP columns those samples
# use). The sample list can be hundreds of names — far too long for a GET
# query string through the OOD proxy — so the viewer POSTs the list first and
# gets back a short token, and the preview URL carries only the token.
#
# The token is a hash of the sorted sample set, so re-clicking the same clade
# yields the same token — and therefore the same preview cache entry — no
# matter how many times the selection is re-posted. Selections are kept in
# memory and mirrored as tiny JSON files under the preview cache dir, so they
# survive a backend restart; when neither has the token (e.g. cache disabled
# and backend restarted), the preview says to re-open from the tree rather
# than guessing.

_SNP_SELECTIONS: Dict[str, Dict[str, Any]] = {}
_SNP_SELECTIONS_MAX_FILES = 500
_SNP_SELECTIONS_MAX_MEMORY = 200


class SnpSelectionRequest(BaseModel):
    samples: List[str]
    source: Optional[str] = None   # tree path, recorded for debugging only


def _snp_selection_dir() -> Path:
    return _xlsx_cache_dir() / "selections"


def _snp_selection_token(samples: List[str]) -> str:
    key = "\n".join(sorted(set(samples)))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]


def _store_snp_selection(token: str, payload: Dict[str, Any]) -> None:
    # Cap the in-memory copy. Each entry can hold 20,000 names (~600 KB) and
    # _load_snp_selection re-populates this dict from the disk mirror on every
    # cache miss, so in a long-lived backend it only grows. This app has been
    # bitten by memory growth in exactly this endpoint's neighbourhood before.
    if len(_SNP_SELECTIONS) >= _SNP_SELECTIONS_MAX_MEMORY:
        for stale in list(_SNP_SELECTIONS)[:len(_SNP_SELECTIONS)
                                           - _SNP_SELECTIONS_MAX_MEMORY + 1]:
            _SNP_SELECTIONS.pop(stale, None)
    _SNP_SELECTIONS[token] = payload
    try:
        d = _snp_selection_dir()
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"{token}.part"
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, d / f"{token}.json")
        # Selections are ~KB each; a count cap keeps the dir tidy without
        # needing the byte-budget machinery the preview entries use.
        entries = sorted(
            (e for e in d.iterdir() if e.suffix == ".json"),
            key=lambda e: e.stat().st_mtime,
        )
        for e in entries[:-_SNP_SELECTIONS_MAX_FILES]:
            try:
                e.unlink()
            except OSError:
                pass
    except OSError:
        pass  # memory copy still serves this process's lifetime


def _load_snp_selection(token: str) -> Optional[Dict[str, Any]]:
    if not re.fullmatch(r"[0-9a-f]{8,64}", token or ""):
        return None
    hit = _SNP_SELECTIONS.get(token)
    if hit is not None:
        return hit
    try:
        f = _snp_selection_dir() / f"{token}.json"
        if f.is_file():
            data = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("samples"), list):
                _SNP_SELECTIONS[token] = data
                return data
    except (OSError, ValueError):
        pass
    return None


@app.post("/api/projects/{project}/snp-selection")
def create_snp_selection(project: str, payload: SnpSelectionRequest):
    """Register a clade's sample list and return the token that names it."""
    cfg = load_config()
    _project_dir_for(cfg, project)   # 404 on unknown project
    samples = sorted({s.strip() for s in payload.samples if s and s.strip()})
    if not samples:
        raise HTTPException(status_code=400, detail="No sample names given")
    if len(samples) > 20000:
        raise HTTPException(status_code=400, detail="Selection is too large")
    token = _snp_selection_token(samples)
    _store_snp_selection(token, {
        "samples": samples,
        "source": (payload.source or "")[:1000],
        "project": project,
    })
    return {"token": token, "count": len(samples)}


def _sibling_tree(target: Path) -> Optional[Path]:
    """The tree file that belongs beside a SNP table, or None.

    Same pairing rule as /tree-tables in reverse: vSNP3 writes each group's
    tree and tables into one directory. The GUI's re-labeled tree is preferred
    when present because its tips carry the descriptive names, which is what
    someone reading a tree wants to see.
    """
    try:
        trees = [p for p in target.parent.glob("*.tre")
                 if p.is_file() and not p.name.startswith("~$")]
    except OSError:
        return None
    if not trees:
        return None
    labeled = sorted(p for p in trees if p.name.endswith("_labeled.tre"))
    plain = sorted(p for p in trees if not p.name.endswith("_labeled.tre"))
    return (labeled or plain)[0]


def _too_large_response(project: str, target: Path, path: str,
                        rows: int, cols: int,
                        clade_samples: Optional[int] = None,
                        filter_ignored: Optional[str] = None) -> HTMLResponse:
    """The page shown in place of a table that cannot be shown in full.

    Both links are built relative to this endpoint so they survive the OOD
    proxy prefix: the preview is served at
    /api/projects/{p}/preview-xlsx, so `?path=...&download=1` re-enters this
    same route, and `../../../` climbs back to the SPA root for the tree
    viewer (the identical climb the variant cells' IGV links use).
    """
    from app import xlsx_html
    tree = _sibling_tree(target)
    tree_url = tree_name = None
    if tree is not None:
        tree_url = (f"../../../?view=tree&project={quote(project, safe='')}"
                    f"&path={quote(str(tree), safe='')}")
        tree_name = tree.name
    return HTMLResponse(
        content=xlsx_html.too_large_page(
            filename=target.name, total_rows=rows, total_cols=cols,
            tree_url=tree_url, tree_name=tree_name,
            clade_samples=clade_samples,
            filter_ignored=filter_ignored,
            download_url=f"?path={quote(path, safe='')}&download=1",
        ),
        # 200, not an error status: nothing failed. The file is intact and the
        # page is a working answer with two routes on it. A 4xx/5xx here would
        # also stop the browser rendering it in some proxy configurations.
        status_code=200,
    )


class NameResolveRequest(BaseModel):
    names: List[str]


# A pasted list is a human action, so it is short by nature; the cap is only
# there so a scripted caller cannot make one request walk a whole database.
_RESOLVE_NAMES_MAX = 50_000


@app.post("/api/projects/{project}/resolve-names")
def resolve_names(project: str, payload: NameResolveRequest):
    """Every other spelling of each name, from the reference's metadata.

    The client matches a pasted list against the project's samples itself, and
    must keep doing so — it is the side that knows which samples are in the
    set, which are ticked, and which panel supplies them. What it cannot know
    is that `GISAID-19152935_FAV-0863-5_Razorbill_2022_CAN-NL` in a SNP table's
    first column IS `EPI-ISL-19152935` on disk. This answers exactly that, for
    the names it is given.

    Deliberately not "here is the whole map": a 40,000-sample reference set
    would be several megabytes of JSON shipped to fill in a paste box. Sending
    the tokens and getting back only their counterparts is a few hundred bytes
    either way, whatever the size of the database.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    meta = _project_metadata_file(project_dir, cfg)
    aliases = _project_aliases(project_dir, cfg)
    counterparts: Dict[str, List[str]] = {}
    for raw in (payload.names or [])[:_RESOLVE_NAMES_MAX]:
        token = str(raw or "").strip()
        if not token or token in counterparts:
            continue
        alts = aliases.counterparts(token)
        if alts:
            counterparts[token] = alts
    return {
        "counterparts": counterparts,
        # So the pane can say WHY nothing cross-referenced, which is otherwise
        # indistinguishable from the names simply not being there.
        "metadata_file": str(meta) if meta else "",
        "metadata_rows": len(aliases),
        "reference": _project_reference(project_dir),
    }


@app.get("/api/projects/{project}/tree-tables")
def tree_tables(project: str, path: str = Query(...)):
    """SNP tables that belong to a tree file — the xlsx siblings in its
    directory. vSNP3 writes each group's tree and tables side by side
    (`<group>/<group>_*.tre` next to `<group>_*_table*.xlsx`), so directory
    siblinghood IS the pairing. Cascade tables are listed before sorted
    ones to make the common choice the default."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    target = Path(path)
    # The same check the /serve endpoint uses, for the same reason: it compares
    # as-given AND resolved forms, so a project root reached through a symlink
    # still matches. A stricter resolve-only check here would refuse to list the
    # tables for a tree that the viewer had just loaded successfully — the
    # feature would go dark with no explanation of why.
    if not _serve_path_allowed(target, [project_dir]):
        raise HTTPException(status_code=400, detail="Path not allowed")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    if target.suffix.lower() not in (".tre", ".tree", ".nwk"):
        raise HTTPException(status_code=400, detail="Not a tree file")
    from app import xlsx_html
    tables = []
    for f in sorted(target.parent.glob("*.xlsx")):
        if f.name.startswith("~$") or not f.is_file():
            continue
        entry: Dict[str, Any] = {"path": str(f), "name": f.name}
        try:
            rows, cols = xlsx_html.sheet_extent(f)
            entry["rows"], entry["cols"] = rows, cols
        except Exception:
            pass
        tables.append(entry)

    def _order(e: Dict[str, Any]) -> tuple:
        n = e["name"].lower()
        if "cascade" in n:
            group = 0
        elif "sorted" in n:
            group = 1
        else:
            group = 2
        return (group, n)

    tables.sort(key=_order)
    return {"tables": tables}


# The most a SNP alignment can plausibly be, in bytes, before we stop reading it
# to answer "how many positions". A 4,600-sample MTBC run's alignment is ~50 MB
# whole, but the FIRST RECORD of even the widest of them is well under a
# megabyte — so a record that runs past this is not a SNP alignment and the
# honest answer is that we do not know.
_ALIGNMENT_FIRST_RECORD_MAX = 8 * 1024 * 1024
_ALIGNMENT_SUFFIXES = (".fasta", ".fas", ".fa", ".fna")


def _sibling_alignment(tree: Path) -> Optional[Path]:
    """The SNP alignment the tree was built from, or None.

    vSNP3 writes each group's alignment, tree and tables into one directory
    (`<group>-<stamp>.fasta` beside `<group>_<stamp>.tre`), so directory
    siblinghood is the pairing here exactly as it is in _sibling_tree. The stems
    differ in their separator, which is why this matches on longest common
    prefix rather than on the name.
    """
    try:
        cands = [f for f in tree.parent.iterdir()
                 if f.is_file() and f.suffix.lower() in _ALIGNMENT_SUFFIXES
                 and not f.name.startswith((".", "~$"))]
    except OSError:
        return None
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    stem = tree.stem
    if stem.endswith("_labeled"):
        stem = stem[: -len("_labeled")]

    def _shared(f: Path) -> int:
        a, b, n = stem, f.stem, 0
        while n < len(a) and n < len(b) and a[n] == b[n]:
            n += 1
        return n

    return max(sorted(cands), key=_shared)


def _alignment_length(fasta: Path) -> tuple[Optional[int], str]:
    """Columns in a FASTA alignment, from its first record — plus why not, if not.

    Only the first record is read. Every record in an alignment is the same
    length by definition, and reading all of them would mean pulling tens of
    megabytes off disk to learn a number the first few kilobytes already carry.
    Line-wrapped records are accumulated, because "vSNP3 writes one long line"
    is true of vSNP3 today and not of the format.
    """
    try:
        length = 0
        seen_header = False
        with fasta.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line.startswith(">"):
                    if seen_header:
                        break          # start of the second record: done
                    seen_header = True
                    continue
                if not seen_header:
                    continue           # junk before the first header
                length += len(line.strip())
                if length > _ALIGNMENT_FIRST_RECORD_MAX:
                    return None, ("the first record in this alignment is "
                                  "implausibly long for a SNP alignment")
        if not seen_header:
            return None, "the alignment file has no FASTA records"
        if length <= 0:
            return None, "the alignment's first record is empty"
        return length, ""
    except OSError as e:
        return None, f"the alignment could not be read ({e})"


@app.get("/api/projects/{project}/tree-scale")
def tree_scale(project: str, path: str = Query(...)):
    """How many SNPs one unit of branch length is worth, for this tree.

    RAxML reports branch lengths as substitutions per site of the alignment it
    was given, and the alignment vSNP3 gives it holds one column per informative
    position — so a branch's SNP count is its length times the number of columns.
    That multiplier is the whole content of this endpoint; the viewer applies it
    to the axis labels and leaves the geometry alone.

    Never an error when the alignment simply isn't there: the tree is still
    perfectly viewable in substitutions/site, so a missing sibling reports
    `alignment_length: null` with a reason the viewer can show, and the scale
    option stays off rather than the page failing to load.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    target = Path(path)
    if not _serve_path_allowed(target, [project_dir]):
        raise HTTPException(status_code=400, detail="Path not allowed")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    if target.suffix.lower() not in (".tre", ".tree", ".nwk"):
        raise HTTPException(status_code=400, detail="Not a tree file")
    fasta = _sibling_alignment(target)
    if fasta is None:
        return {
            "alignment_length": None,
            "alignment": None,
            "reason": ("no SNP alignment (.fasta) sits beside this tree, so the "
                       "number of positions behind its branch lengths is unknown"),
        }
    length, why = _alignment_length(fasta)
    return {
        "alignment_length": length,
        "alignment": fasta.name if length else None,
        "reason": why,
    }


def _igv_bam_stems(step1_dir: Path):
    """The samples a table row can open with reads, confirmed one at a time.

    Every regular Step 1 folder is a candidate under its own name and, when
    the name carries a lane suffix (`13-1941-6_S4_L001`), under its bare
    prefix as well — the spelling a table row uses, mirrored from
    _resolve_sample_dir. A candidate is confirmed by the test the preview has
    always made, `<name>_nodup.bam` under the folder's alignment_*/ (or the
    legacy alignment/), but only when a row's label reaches it. The candidates
    cost one listing, the one every request of a project switch shares.
    A folder without one is asked about vSNP v1's `<name>-nodup.bam` too, which
    _AlignListing answers from the listings it already made (see _step1_bam).
    """
    from app import xlsx_html
    names = [s.name for s in step1_index.listing(step1_dir).regular()] if step1_dir.is_dir() else []
    name_set = set(names)
    by_prefix: Dict[str, List[str]] = {}
    for n in names:
        if "_" in n:
            prefix = n.split("_")[0]
            if prefix:
                by_prefix.setdefault(prefix, []).append(n)

    def has_bam(folder: str, name: str) -> bool:
        listing = _AlignListing(step1_dir / folder)
        return bool(listing.glob(f"{name}_nodup.bam") or listing.glob(f"{name}-nodup.bam"))

    def confirm(name: str) -> bool:
        if name in name_set and has_bam(name, name):
            return True
        return any(has_bam(d, name) for d in by_prefix.get(name, ()))

    return xlsx_html.LazyStems(name_set | set(by_prefix), confirm)


def _igv_vcf_stems(vcf_source_dir: Path) -> set:
    """Samples with an imported VCF in step2/vcf_database/ (calls-only IGV,
    anchored to the project reference), by the standard vSNP3 suffixes."""
    out: set = set()
    try:
        with os.scandir(vcf_source_dir) as it:
            for e in it:
                try:
                    if not e.is_file():
                        continue
                except OSError:
                    continue
                name = e.name
                for suffix in ("_zc.vcf.gz", "_zc.vcf", ".vcf.gz", ".vcf"):
                    if name.endswith(suffix):
                        stem = name[: -len(suffix)]
                        out.add(stem)
                        # vsnp3 names an ONT sample's VCF <sample>_nanopore_zc.vcf;
                        # the table renderer reduces such a row to <sample>, so
                        # the set answers for that spelling too.
                        if stem.endswith("_nanopore"):
                            out.add(stem[: -len("_nanopore")])
                        break
    except OSError:
        pass
    return out


def _preview_links_stale(window: Dict[str, Any], samples_with_bams, samples_with_vcfs) -> bool:
    """Did a row this cached table drew without reads gain them since?

    The window lists the rows it could not link and the ones it linked as
    calls-only; those are the only rows whose answer can improve, and on most
    tables there are none. A row that had reads keeps its link: if the BAM has
    since gone, the viewer says so when the cell is clicked.
    """
    for stem in window.get("unlinked") or ():
        if stem in samples_with_bams or stem in samples_with_vcfs:
            return True
    for stem in window.get("calls_only") or ():
        if stem in samples_with_bams:
            return True
    return False


def _preview_etag(cached: Path, window: Dict[str, Any]) -> str:
    """The cache entry's name plus a digest of the one thing that can change
    under the same name — which rows could open — so a re-render after a
    sample gained reads is a new ETag and the browser fetches it."""
    links = json.dumps([window.get("unlinked") or [], window.get("calls_only") or []])
    return f"{cached.name}-{hashlib.sha256(links.encode('utf-8')).hexdigest()[:12]}"


@app.get("/api/projects/{project}/preview-xlsx", response_class=HTMLResponse)
def preview_xlsx(request: Request, project: str, path: str = Query(...), download: int = 0,
                 rows_from: Optional[int] = None, rows_count: int = 200,
                 cols_from: Optional[int] = None, cols_count: Optional[int] = None,
                 selection: Optional[str] = None):
    """Render an xlsx file as a self-contained HTML page (formatting preserved
    via openpyxl). With ?download=1, returns the raw xlsx (for the "Download
    xlsx" link inside the preview page).

    The page starts as a window of the table and asks for the rest as it is
    scrolled: `rows_from` (+ `rows_count`, and `cols_count` for the columns it
    holds) for a block of rows, or `cols_from` (+ `cols_count`, and
    `rows_count` for the rows it holds) for a block of columns — see
    xlsx_html.rows_batch and cols_batch."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    target = Path(path).resolve()
    if not str(target).startswith(str(project_dir.resolve())):
        raise HTTPException(status_code=400, detail="Path not allowed")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    if target.suffix.lower() not in (".xlsx", ".xlsm"):
        raise HTTPException(status_code=400, detail="Only .xlsx/.xlsm supported")
    # NOTE: `download` is handled in two places. The whole-file case is here,
    # before any rendering; the clade case cannot be, because the subset to
    # download is decided by the same filtering pass that builds the page, so it
    # is served further down once that pass has run. This branch used to catch
    # BOTH — which is why "Download xlsx" from a clade view handed back the entire
    # group's table, all 35 MB and every sample in it.
    if download and not selection:
        return _fresh_file_response(
            target,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=target.name,
        )
    from app import xlsx_html
    # A clade filter (posted by the tree viewer, named by token). Resolved
    # before anything is rendered: a dangling token must say so plainly, not
    # quietly serve the unfiltered table as if the filter had applied.
    selection_samples: Optional[List[str]] = None
    if selection:
        sel_data = _load_snp_selection(selection)
        if sel_data is None:
            # A PAGE, not JSON. This endpoint is navigated to in a fresh tab, so
            # an HTTPException here lands as a bare line of `{"detail": …}` on
            # white with no way back.
            return HTMLResponse(
                content=xlsx_html.message_page(
                    heading="This clade selection has expired",
                    body=("The server no longer holds the sample list for this "
                          "selection. Nothing is wrong with the table or the "
                          "tree — selections are not kept indefinitely."),
                    filename=target.name,
                    back_hint="Re-open the tree and click the branch again to "
                              "make a fresh selection.",
                ),
                status_code=410,
            )
        # A token records the project it was minted for; honour it. Names from
        # another project would simply fail to match and 422, but a wrong-project
        # token is a mistake worth naming rather than a mystery to debug.
        sel_project = sel_data.get("project")
        if sel_project and sel_project != project:
            return HTMLResponse(
                content=xlsx_html.message_page(
                    heading="This clade selection belongs to another project",
                    body=(f"It was made in project '{sel_project}', but this "
                          f"table is in '{project}'."),
                    filename=target.name,
                    back_hint="Open the tree for this project's group and select "
                              "the clade there.",
                ),
                status_code=400,
            )
        selection_samples = list(sel_data.get("samples") or [])
    # Relative links for the page's own bar: query-only URLs re-enter this
    # route through any proxy prefix (OOD /rnode, the dashboard's /t/<tool>).
    # Built server-side and emitted as REAL anchors — the JS-assembled
    # same-tab navigation they replace was silently dropped by Safari in tabs
    # the app had opened with noopener, so the click produced no request at
    # all (nothing in any proxy or uvicorn log). The download opens in a new
    # tab, the mechanism the Step 2 Results buttons already use everywhere.
    _q_path = quote(path, safe="")
    download_href = (f"?path={_q_path}"
                     + (f"&selection={quote(selection, safe='')}" if selection else "")
                     + "&download=1")
    full_table_href = f"?path={_q_path}"
    # Which samples can open in IGV, so the cascade-table render can enable
    # or grey out the "↗ this" affordance per row:
    #   - samples_with_bams: have a Step 1 BAM (full IGV: reads + calls)
    #   - samples_with_vcfs: have an imported VCF in step2/vcf_database/
    #     (calls-only IGV, anchored to the project reference)
    # A sample qualifies for "↗ this" if it's in either set. The BAM set is
    # lazy: the preview used to look inside every Step 1 folder to build it —
    # 24,000 folder reads on the largest project, on EVERY request, scroll
    # batches and cache hits included — when only the table's own rows are
    # ever asked about. Now a row's sample is looked at when a row reaches it.
    samples_with_bams = _igv_bam_stems(project_dir / "step1")
    samples_with_vcfs = _igv_vcf_stems(vcf_db_dir(project_dir / "step2"))

    # Rendered previews are cached on disk. A finished Step 2 table never
    # changes, and the big ones take tens of seconds to parse (openpyxl has to
    # read every cell of the sheet XML even to render the leading columns), so
    # without this every revisit pays the full cost again. Keyed on the file's
    # identity AND the renderer version, so a code change invalidates the lot.
    # The reference's metadata workbook: the authority on which SNP-table row
    # label is which Step 1 sample, for the tables vSNP3 relabelled. Located
    # once (one is_dir per reference root), read once per preview (cached
    # across previews by file identity), and folded into the cache key because
    # it decides which cells become IGV links.
    aliases = _project_aliases(project_dir, cfg)
    # A VP1 tree run's table: its sites are alignment columns, which the
    # resolver takes back to each sample's own reference so a cell can still
    # open IGV (vp1_sites). None for every other table.
    from app import vp1_sites
    vp1_map = vp1_sites.for_table(target, project_dir)
    site_resolver = vp1_map.resolve if vp1_map else None
    # One line for the page bar saying what `nt226` counts along, since such a
    # header is not a genome coordinate and used to be shown without a word.
    site_note = vp1_map.note() if vp1_map else ""
    cached = _xlsx_cache_path(
        target, project,
        extra=("|".join(filter(None, [
            f"sel:{selection}" if selection_samples is not None else "",
            _aliases_fingerprint(project_dir, cfg),
            vp1_map.fingerprint() if vp1_map else "",
        ]))),
    )
    # The cache file's hash NAME encodes every input that can change the
    # rendered output and is known without reading the project (file
    # identity, renderer version, project, selection token, metadata), which
    # makes it two things at once:
    #
    #   * The ETag, with a digest of which rows could open (_preview_etag). A
    #     browser that already holds this exact render sends it back as
    #     If-None-Match and gets an empty 304 instead of a multi-MB page —
    #     re-opening an unchanged table (routine when comparing groups) stops
    #     re-shipping everything.
    #   * The in-process memo key. A disk-cache HIT still cost a full read and
    #     json.loads of a ~34 MB window PER REQUEST — including every 200-row
    #     scroll batch, so paging a big table re-parsed the whole window five
    #     times over. The parsed dict is kept for the most recent windows;
    #     invalidation is inherent because a different render is a different
    #     file name.
    window = None
    if cached is not None and cached.exists():
        window = _XLSX_WINDOW_MEMO.get(cached.name)
        if window is not None:
            _xlsx_window_memo_put(cached.name, window)  # refresh recency
        else:
            try:
                window = json.loads(cached.read_text(encoding="utf-8"))
                _xlsx_window_memo_put(cached.name, window)
            except (OSError, ValueError):
                window = None  # unreadable or stale entry: re-render below
        if window is not None and _preview_links_stale(window, samples_with_bams, samples_with_vcfs):
            # A row this render could not open can open now: draw it again.
            # The new window takes the same name, and a new ETag.
            window = None
        if window is not None:
            # Mark it recently used so pruning drops the tables nobody opens,
            # not the one being read right now.
            try:
                os.utime(cached, None)
            except OSError:
                pass
    etag = _preview_etag(cached, window) if cached is not None and window is not None else None
    if etag and not download \
            and _etag_matches(request.headers.get("if-none-match", ""), etag):
        return Response(status_code=304, headers={
            "ETag": f'"{etag}"',
            "Cache-Control": "no-cache",
            "Vary": "Accept-Encoding",
        })

    if window is None:
        try:
            rows, cols = xlsx_html.sheet_extent(target)
            # Too large to show at all? Taken from the sheet's DECLARED
            # dimensions, so the answer costs 0.34 s on the 35 MB cascade table
            # where rendering a truncated window cost 42 s — and no partial table
            # is built to be mistaken for the whole one. A clade selection is
            # exempt: filtering is precisely how you get into a table this size,
            # and it gets this same page (worded for a clade) if it still cannot
            # fit. Inside the cache branch because a table that is too large
            # never produced a cache entry to hit.
            if (selection_samples is None and rows and cols
                    and not xlsx_html.fits_full_view(rows, cols)):
                return _too_large_response(project, target, path, rows, cols)
            if selection_samples is not None:
                # Filtered previews always take the streaming renderer — the
                # filter is implemented there, and it handles small sheets
                # exactly as well as the 35 MB ones it was built for.
                window = xlsx_html.render_filtered_window(
                    target, rows, cols, None, project,
                    samples_with_bams, samples_with_vcfs, selection_samples,
                    xlsx_html.DEFAULT_MAX_CELLS, xlsx_html.DEFAULT_MAX_ROWS,
                    aliases=aliases, site_resolver=site_resolver,
                    site_note=site_note,
                )
            elif rows * cols <= xlsx_html.STREAM_ABOVE_CELLS:
                # Small sheet: the original full-fidelity renderer, unchanged,
                # and nothing to page through.
                return HTMLResponse(content=xlsx_html.xlsx_to_html(
                    target, project=project,
                    samples_with_bams=samples_with_bams,
                    samples_with_vcfs=samples_with_vcfs,
                    download_href=download_href,
                    aliases=aliases, site_resolver=site_resolver,
                    site_note=site_note,
                ))
            else:
                # It fits, so render ALL of it — every row and every column.
                # max_rows is the sheet's own row count rather than a policy cap:
                # the cap existed to bound the page, and that is what the cell
                # and byte budgets already do. A tall narrow sheet is no longer
                # cut off at row 1,000.
                window = xlsx_html.render_window(
                    target, rows, cols, None, project,
                    samples_with_bams, samples_with_vcfs,
                    xlsx_html.FULL_VIEW_MAX_CELLS, rows,
                    aliases=aliases, site_resolver=site_resolver,
                    site_note=site_note,
                )
        except xlsx_html.FilterMatchError as e:
            # Also a page: this is the one a real name mismatch between the tree
            # and the table produces, so it is the error most likely to be seen.
            return HTMLResponse(
                content=xlsx_html.message_page(
                    heading="None of the selected samples are in this table",
                    body=str(e),
                    filename=target.name,
                    back_hint="Check that the tree and the table belong to the "
                              "same Step 2 group — the tree viewer lists the "
                              "tables that sit beside it.",
                ),
                status_code=422,
            )
        except MemoryError:
            raise HTTPException(
                status_code=507,
                detail=(
                    "This spreadsheet is too large to render in the memory available "
                    "to this session. Use the Download xlsx link and open it in Excel "
                    "or LibreOffice."
                ),
            )
        except Exception as e:
            raise HTTPException(status_code=500,
                                detail=f"xlsx render failed: {type(e).__name__}: {e}")
        if cached is not None:
            _xlsx_window_memo_put(cached.name, window)
            etag = _preview_etag(cached, window)
            try:
                cached.parent.mkdir(parents=True, exist_ok=True)
                tmp = cached.with_suffix(".part")
                tmp.write_text(json.dumps(xlsx_html.persistable(window)), encoding="utf-8")
                os.replace(tmp, cached)
                # Keep the cache inside its budget. Done after the write so the
                # entry just produced is the newest and survives.
                _xlsx_cache_prune(cached.parent, _xlsx_cache_budget_bytes())
            except OSError:
                pass  # read-only cache location: serve it, just don't remember it

    # Anything that came back partial is not served as a table. The extent check
    # above catches the big cases without rendering, but two paths only reveal
    # themselves once the work is done: a dense sheet trimmed by the BYTE budget,
    # and a clade selection too large to filter by position. Evaluated here so it
    # applies to cached windows as well as fresh ones.
    if xlsx_html.window_is_partial(window):
        filt = window.get("filter") or {}
        return _too_large_response(
            project, target, path,
            window["total_rows"], window["total_cols"],
            clade_samples=filt.get("matched") if selection_samples is not None else None,
            # A clade was selected and the filter could not apply: say so, and
            # do NOT offer "open the tree and click a branch" to someone who
            # arrived here by clicking a branch.
            filter_ignored=(filt.get("ignored")
                            if selection_samples is not None else None),
        )

    # The clade download (the second half of the note on the `download` branch
    # above). Deliberately after the partial check: when the subset had to be
    # truncated the page shown is the too-large one, whose own download link
    # asks for the whole file — a truncated subset presented as "the clade" is
    # the one thing worse than a big download.
    if download:
        kept_rows = window.get("kept_rows") or []
        kept_cols = window.get("kept_cols") or []
        if not kept_rows or not kept_cols:
            # No subset was recorded, which happens on the one path where the
            # filter did not apply at all (the sheet has no locus columns, so it
            # is not a SNP table and the page is showing it whole). The page's
            # download link should then hand back what the page is showing.
            return _fresh_file_response(
                target,
                media_type="application/vnd.openxmlformats-officedocument"
                           ".spreadsheetml.sheet",
                filename=target.name,
            )
        n_samples = (window.get("filter") or {}).get("shown_samples") or 0
        # Named for what it is, because it will sit in a downloads folder next to
        # the whole-group table it came from and the two must not be confusable.
        out_name = f"{target.stem}_clade-{n_samples}-samples{target.suffix}"
        tmpdir = Path(tempfile.mkdtemp(prefix="vsnp_clade_xlsx_"))
        try:
            out_path = tmpdir / out_name
            xlsx_html.write_filtered_xlsx(
                target, out_path, kept_rows, kept_cols,
                sheet_title=window.get("sheet"),
            )
        except Exception as e:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise HTTPException(
                status_code=500,
                detail=f"Could not build the clade spreadsheet: {type(e).__name__}: {e}",
            )
        # Removed once the response has been sent — not before, or the browser
        # gets a truncated file, and not never, or every download leaks a temp
        # directory for the life of the process.
        return FileResponse(
            out_path,
            media_type="application/vnd.openxmlformats-officedocument"
                       ".spreadsheetml.sheet",
            filename=out_name,
            background=BackgroundTask(shutil.rmtree, tmpdir, ignore_errors=True),
        )

    # ETag on both response shapes; Cache-Control: no-cache means "revalidate
    # every time" — the browser always asks, and an unchanged render costs a
    # 304 instead of the body. (Never "immutable": the etag changes when a row
    # that could not open can, and the browser must notice.)
    resp_headers = (
        {"ETag": f'"{etag}"', "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
        if etag else None
    )

    # A scroll request: a block of rows (as wide as the page's columns), or a
    # block of columns (as tall as the page's rows). The window is rendered once
    # and cached, so paging through a big table in either direction costs one
    # parse in total rather than one per batch.
    if cols_from is not None:
        return JSONResponse(
            content=xlsx_html.cols_batch(window, int(cols_from), cols_count, rows_count),
            headers=resp_headers)
    if rows_from is not None:
        return HTMLResponse(
            content=xlsx_html.rows_batch(window, int(rows_from), rows_count, cols_count),
            headers=resp_headers)

    return HTMLResponse(content=xlsx_html.compose_page(
        window, download_href=download_href, full_href=full_table_href,
    ), headers=resp_headers)


@app.get("/api/projects/{project}/download-file")
def download_file(project: str, path: str = Query(...), inline: int = 0, download_name: Optional[str] = Query(None)):
    """Serve a file from within a project directory.

    Default (no ?inline) sets `Content-Disposition: attachment` so the browser
    downloads. With ?inline=1, omits the attachment disposition so the browser
    renders the file in-tab when it can (html, fasta, vcf, png, pdf, …) —
    used by the "View" buttons on the step2 results panel. With ?download_name=…,
    overrides the attachment filename (server-side enforcement of the project-
    qualified naming convention).
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    target = Path(path).resolve()
    if not str(target).startswith(str(project_dir.resolve())):
        raise HTTPException(status_code=400, detail="Path not allowed")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    media_type = "application/octet-stream"
    suffix = target.suffix.lower()
    # Map suffix -> MIME so browsers render inline (?inline=1 path) for
    # everything the frontend's fileViewMode() flags as viewable. Without
    # this, e.g. JSON returns octet-stream and browsers force-download.
    if suffix in (".html", ".htm"):
        media_type = "text/html"
    elif suffix == ".csv":
        media_type = "text/csv"
    elif suffix in (".xlsx", ".xls", ".xlsm"):
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif suffix == ".pdf":
        media_type = "application/pdf"
    elif suffix == ".json":
        media_type = "application/json"
    elif suffix in (".jsonl", ".ndjson"):
        # NDJSON / JSON-lines — not valid as a single JSON document, so
        # render as plain text (browser shows the lines; doesn't try to
        # parse a tree). Used by Mg***_patchlog.jsonl from VCF edits.
        media_type = "text/plain"
    elif suffix == ".svg":
        media_type = "image/svg+xml"
    elif suffix == ".png":
        media_type = "image/png"
    elif suffix in (".jpg", ".jpeg"):
        media_type = "image/jpeg"
    elif suffix == ".gif":
        media_type = "image/gif"
    elif suffix == ".webp":
        media_type = "image/webp"
    elif suffix in (
        ".tre", ".nwk", ".nexus", ".nex",
        ".fasta", ".fa", ".fna",
        ".vcf", ".txt", ".tsv", ".log",
        ".yaml", ".yml", ".md",
    ):
        media_type = "text/plain"
    if inline:
        # Defensive: if we didn't recognise the suffix and would otherwise
        # serve application/octet-stream, force text/plain so the browser
        # shows the file in-tab instead of triggering a download. This is
        # the safe default for "View" buttons — research data files often
        # have idiosyncratic extensions (e.g. `.amr.tsv`, `.patchlog.jsonl`)
        # that we don't want to enumerate exhaustively.
        if media_type == "application/octet-stream":
            media_type = "text/plain"
        return _fresh_file_response(target, media_type=media_type)
    filename = target.name
    if download_name:
        safe_name = Path(download_name).name
        if safe_name:
            filename = safe_name
    return _fresh_file_response(target, media_type=media_type, filename=filename)


@app.get("/api/download-file")
def download_file_global(path: str = Query(...)):
    """Download any file from within any configured projects root."""
    cfg = load_config()
    target = Path(path).resolve()
    if not _path_under_any_project_root(cfg, target):
        raise HTTPException(status_code=400, detail="Path not allowed")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return _fresh_file_response(target, media_type="application/octet-stream", filename=target.name)


_IGV_SERVE_MEDIA_TYPES = {
    ".bam": "application/octet-stream",
    ".bai": "application/octet-stream",
    ".cram": "application/octet-stream",
    ".crai": "application/octet-stream",
    ".vcf": "text/plain",
    ".gz": "application/gzip",
    ".tbi": "application/octet-stream",
    ".fasta": "text/plain",
    ".fa": "text/plain",
    ".fai": "text/plain",
    ".gff": "text/plain",
    ".gff3": "text/plain",
    ".bed": "text/plain",
    ".gbk": "text/plain",
}


def _range_response(target: Path, request: Request, media_type: str, file_size: Optional[int] = None):
    if file_size is None:
        file_size = target.stat().st_size
    range_header = request.headers.get("range") or request.headers.get("Range")
    if not range_header:
        def _full():
            with open(target, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
        }
        return StreamingResponse(_full(), media_type=media_type, headers=headers)
    if not range_header.startswith("bytes="):
        raise HTTPException(status_code=400, detail="Invalid Range header")
    try:
        spec = range_header[len("bytes="):].split(",", 1)[0].strip()
        start_s, end_s = spec.split("-", 1)
        start = int(start_s) if start_s else 0
        end = int(end_s) if end_s else file_size - 1
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid Range header")
    if start < 0 or start >= file_size or start > end:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
    # A last byte past the end of the file means "to the end" (RFC 7233 §2.1),
    # not an unsatisfiable range: a reader that asks for one BGZF block's worth
    # beyond the last index entry is asking for the tail of the file.
    end = min(end, file_size - 1)
    length = end - start + 1

    def _slice():
        with open(target, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(length),
    }
    return StreamingResponse(_slice(), status_code=206, media_type=media_type, headers=headers)


def _under(child: Path, parent: Path) -> bool:
    """Is `child` inside `parent`? Compared at path boundaries.

    A bare startswith is wrong twice over: "/data/proj2" startswith "/data/proj",
    so a sibling directory passes; and a root of "" would match everything.
    """
    parent_s = os.path.normpath(str(parent))
    child_s = os.path.normpath(str(child))
    if not parent_s or parent_s in (".", os.sep):
        return False
    return child_s == parent_s or child_s.startswith(parent_s.rstrip(os.sep) + os.sep)


def _serve_root_forms(roots) -> List[set]:
    """Each root in both its as-given (normalized) and fully-resolved form —
    the two spellings _serve_path_allowed compares against. Computed once per
    launch by _serve_roots rather than per request: igv.js makes a dozen
    requests to open one sample, and resolving every root walks its path
    component by component on shared storage."""
    forms: List[set] = []
    for root in roots:
        if not str(root).strip():
            continue
        f = {Path(os.path.normpath(str(root)))}
        try:
            f.add(root.resolve())
        except OSError:
            pass
        forms.append(f)
    return forms


def _serve_path_allowed_forms(requested: Path, root_forms: List[set],
                              resolved: Optional[Path] = None) -> bool:
    """_serve_path_allowed with the roots' forms already computed, and the
    requested path's resolved form too when the caller already has it."""
    candidates = {Path(os.path.normpath(str(requested)))}
    if resolved is not None:
        candidates.add(resolved)
    else:
        try:
            candidates.add(requested.resolve())
        except OSError:
            pass
    for forms in root_forms:
        for cand in candidates:
            for form in forms:
                if _under(cand, form):
                    return True
    return False


def _serve_path_allowed(requested: Path, roots) -> bool:
    """May this path be served? True when it is inside one of `roots`.

    Both sides are compared in BOTH their as-given and fully-resolved forms,
    because a reference root can be a directory of SYMLINKS rather than of files.
    A local install with no shared reference set builds exactly that: each
    reference under <site>/refs/vsnp3/reference_options is a symlink into
    ~/.local/share/bdtools/vsnp3-refs/. Resolving only the target then lands it
    outside every (unresolved) root, and a GFF the UI itself just handed out came
    back 400 "Path not allowed" — which igv.js turns into a dead viewer.

    Not just a laxer check: the as-given path is normalized first, so ".." cannot
    walk out of a root, and every accepted path is still confined to a root the
    operator configured.
    """
    return _serve_path_allowed_forms(requested, _serve_root_forms(roots))


# project -> (monotonic time computed, root forms). See _serve_roots.
_SERVE_ROOTS_MEMO: Dict[str, tuple] = {}
_SERVE_ROOTS_TTL_S = 3.0


def _serve_roots(project: str) -> List[set]:
    """The roots a serve request for this project may read from, in the forms
    _serve_path_allowed_forms compares against, kept for a few seconds.

    Opening one sample in igv.js is a dozen requests — the FASTA index, the
    sequence, the calls, the BAM index, the header, each block of reads, the
    annotation — and every one of them re-read the config file and resolved
    every reference root component by component: 25 round trips a request on
    the latency model, of which the file itself was one. A settings change
    is seen within the TTL; the per-request resolve of the REQUESTED path
    stays, since that is what confines it to a root.
    """
    now = time.monotonic()
    hit = _SERVE_ROOTS_MEMO.get(project)
    if hit is not None and now - hit[0] < _SERVE_ROOTS_TTL_S:
        return hit[1]
    cfg = load_config()
    roots = [_project_dir_for(cfg, project)]
    # An unreadable site list contributes no roots (refs never raises for it),
    # so the project's own files are still served (a BAM in igv.js).
    roots.extend(reference_roots(cfg))
    # The configured reference root is where the UI gets its GFF paths from
    # (find_gff_for_fasta walks it), so this endpoint must be willing to serve
    # from it. It is NOT always one of the reference locations: a local
    # install that finds every reference already available elsewhere deliberately
    # drops its own managed dir from that file.
    configured_refs = str(cfg.get("vsnp3_reference_options_root", "") or "").strip()
    if configured_refs:
        roots.append(Path(configured_refs))
    # FMDV mode: reference folders are made on demand inside the library, and
    # a database genome's alignment lives in its panel_build/, neither of which
    # is a configured reference location.
    fmdv_lib = _fmdv_lib(cfg)
    if fmdv_lib.is_dir():
        roots.append(fmdv_lib)
    forms = _serve_root_forms(roots)
    if len(_SERVE_ROOTS_MEMO) > 64:
        _SERVE_ROOTS_MEMO.clear()
    _SERVE_ROOTS_MEMO[project] = (now, forms)
    return forms


_SAMTOOLS_MEMO: Dict[str, str] = {}


def _resolve_samtools(cfg: Dict) -> str:
    """samtools ships in the vsnp3 env the backend runs in: PATH first, then
    the configured env's bin. Remembered per env path for the process."""
    key = str(cfg.get("vsnp3_path", "") or "")
    hit = _SAMTOOLS_MEMO.get(key)
    if hit is not None:
        return hit
    found = shutil.which("samtools") or ""
    if not found and key:
        cand = Path(key) / "bin" / "samtools"
        if cand.exists():
            found = str(cand)
    _SAMTOOLS_MEMO[key] = found
    return found


def _step1_bam(sample_dir: Path, sample: str) -> Optional[Path]:
    """A Step 1 sample's de-duplicated BAM: vsnp3's newest <sample>_nodup.bam,
    else the <sample>-nodup.bam that vSNP v1 (2017-2019) left in its plain
    alignment/, indexed beside it as <sample>-nodup.bam.bai.

    One walk of the sample folder finds both. It lists the same directories
    the `**/<sample>_nodup.bam` glob always did, at the same cost under the
    shared-storage model, so v1 support costs nothing. A separate look for the
    v1 file was one more stat on every sample with no vsnp3 BAM."""
    sample = _step1_file_stem(sample_dir, sample)
    vsnp3, v1 = f"{sample}_nodup.bam", f"{sample}-nodup.bam"
    found = [p for p in sample_dir.glob("**/*nodup.bam") if p.name in (vsnp3, v1)]
    bams = sorted((p for p in found if p.name == vsnp3), key=lambda p: p.stat().st_mtime)
    if bams:
        return bams[-1]
    legacy = sample_dir / "alignment" / v1
    return legacy if legacy in found else None


def _sample_bam(project_dir: Path, sample: str) -> Optional[Path]:
    """The sample's de-duplicated BAM, the one step1_files hands the viewer."""
    step1_dir = project_dir / "step1"
    sample_dir = _resolve_sample_dir(step1_dir, sample) if step1_dir.is_dir() else None
    if not sample_dir:
        return None
    return _step1_bam(sample_dir, sample)


def _htsget_error(status: int, code: str, message: str):
    return JSONResponse({"htsget": {"error": code, "message": message}}, status_code=status)


@app.get("/api/projects/{project}/reads/{sample}")
def reads_ticket(project: str, sample: str, format: str = "BAM",
                 referenceName: Optional[str] = None, start: Optional[int] = None,
                 end: Optional[int] = None, klass: Optional[str] = Query(None, alias="class")):
    """Reads for the viewer's window, the htsget way: a ticket naming where to
    fetch them (see reads_data), instead of the whole contig's block of reads.

    A BAM index locates reads no finer than 16 kb, so on an influenza segment
    every read of that segment sits in the one block igv.js has to fetch and
    decode before it can draw 51 bp of it — a transfer that grows with the
    depth of sequencing, not with what is on screen, and on a deep amplicon
    run through a remote link that is the wait. igv.js speaks htsget
    natively (sourceType "htsget"): it asks for a header once, then for each
    window it looks at, and accepts an ordinary BAM stream for either. samtools
    on this node reads the same index, keeps only the reads overlapping the
    window and streams those, so what crosses the link is the depth at that
    window and nothing else. The plain byte-range path stays as the fallback
    for a backend without samtools (see step1_files "reads_window").
    """
    if format.upper() != "BAM":
        return _htsget_error(400, "UnsupportedFormat", f"format {format} is not supported; only BAM")
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if _sample_bam(project_dir, sample) is None:
        return _htsget_error(404, "NotFound", f"no BAM for {sample}")
    if not _resolve_samtools(cfg):
        return _htsget_error(503, "Unavailable", "samtools is not available on this backend")
    params: List[str] = []
    if klass:
        params.append(f"class={quote(klass, safe='')}")
    else:
        if not referenceName:
            return _htsget_error(400, "InvalidInput", "referenceName is required")
        params.append(f"referenceName={quote(referenceName, safe='')}")
        if start is not None:
            params.append(f"start={int(start)}")
        if end is not None:
            params.append(f"end={int(end)}")
    # Page-relative, like every URL the viewer is given: the page and the API
    # share one base under whatever proxy prefix (OOD /rnode, the dashboard's
    # /t/<tool>) the browser reached them through, which this side cannot see.
    data_url = (f"./api/projects/{quote(project, safe='')}/reads/{quote(sample, safe='')}/data?"
                + "&".join(params))
    return {"htsget": {"format": "BAM", "urls": [{"url": data_url}]}}


@app.get("/api/projects/{project}/reads/{sample}/data")
def reads_data(project: str, sample: str, referenceName: Optional[str] = None,
               start: Optional[int] = None, end: Optional[int] = None,
               klass: Optional[str] = Query(None, alias="class")):
    """The reads a ticket from reads_ticket points at: a BAM holding the
    header alone (class=header) or the header plus every read overlapping
    the window, as samtools view writes them. Run to completion rather than
    streamed, so a failure is an answer (400 with samtools's words) and not a
    truncated file; a window's worth of reads is small by construction."""
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    bam = _sample_bam(project_dir, sample)
    if bam is None:
        return _htsget_error(404, "NotFound", f"no BAM for {sample}")
    samtools = _resolve_samtools(cfg)
    if not samtools:
        return _htsget_error(503, "Unavailable", "samtools is not available on this backend")
    if klass == "header":
        cmd = [samtools, "view", "-b", "-H", str(bam)]
    else:
        if not referenceName:
            return _htsget_error(400, "InvalidInput", "referenceName is required")
        if (start is not None and start < 0) or (end is not None and end < 0) \
                or (start is not None and end is not None and end < start):
            return _htsget_error(400, "InvalidRange", "start and end must be non-negative, start <= end")
        # htsget positions are 0-based, end exclusive; samtools regions are
        # 1-based, inclusive. Braces let a contig name carry colons or slashes.
        first = (start or 0) + 1
        region = f"{{{referenceName}}}:{first}-{int(end)}" if end is not None else f"{{{referenceName}}}:{first}"
        cmd = [samtools, "view", "-b", "-1", str(bam), region]   # -1: fast compression; -l would mean a library
    try:
        run = subprocess.run(cmd, capture_output=True, timeout=300)
    except subprocess.TimeoutExpired:
        return _htsget_error(504, "Timeout", "samtools took longer than five minutes")
    except OSError as e:
        return _htsget_error(503, "Unavailable", f"samtools could not run: {e}")
    if run.returncode != 0:
        detail = run.stderr.decode("utf-8", "replace").strip().splitlines()
        return _htsget_error(400, "InvalidInput", detail[-1] if detail else f"samtools exit {run.returncode}")
    return Response(content=run.stdout, media_type="application/octet-stream",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/projects/{project}/serve")
def serve_project_file(project: str, request: Request, path: str = Query(...)):
    """Serve a file from within the project directory with HTTP byte-range support.

    Used by igv.js to stream BAM/BAI/FASTA/FAI without forcing a full
    download. Also permits paths under any configured reference options
    root (so igv.js can fetch the reference GFF annotation track — the
    GFF lives next to the source fasta in the reference dir, not in the
    project's alignment dir).
    """
    # Resolved once: the walk of the path's components is most of what a
    # request costs on shared storage, and it used to be made twice.
    requested = Path(path)
    try:
        target = requested.resolve()
    except OSError:
        target = None
    if not _serve_path_allowed_forms(requested, _serve_roots(project), resolved=target):
        raise HTTPException(status_code=400, detail="Path not allowed")
    if target is None:
        raise HTTPException(status_code=404, detail="File not found")
    # One stat answers "is there a regular file here" and its size; the
    # exists / is_file / stat sequence it replaces was three.
    try:
        st = target.stat()
    except OSError:
        raise HTTPException(status_code=404, detail="File not found")
    if not S_ISREG(st.st_mode):
        raise HTTPException(status_code=404, detail="File not found")
    suffix = target.suffix.lower()
    media_type = _IGV_SERVE_MEDIA_TYPES.get(suffix, "application/octet-stream")
    return _range_response(target, request, media_type, file_size=st.st_size)


@app.get("/api/projects/{project}/igv_annotation")
def igv_annotation_file(project: str, path: str = Query(...)):
    """The reference GFF as the IGV window draws it: declared GFF3, each CDS
    folded into its gene, every gene labelled with its name (igv_annotation.py).
    The same paths as /serve may be asked for."""
    requested = Path(path)
    try:
        target = requested.resolve()
    except OSError:
        target = None
    if not _serve_path_allowed_forms(requested, _serve_roots(project), resolved=target):
        raise HTTPException(status_code=400, detail="Path not allowed")
    if target is None:
        raise HTTPException(status_code=404, detail="File not found")
    try:
        body = igv_annotation.igv_gff3_bytes(target)
    except (FileNotFoundError, NotADirectoryError):
        raise HTTPException(status_code=404, detail="File not found")
    return Response(content=body, media_type="text/plain; charset=utf-8")


@app.post("/api/projects/{project}/vcf_edit")
def vcf_edit(project: str, payload: VcfEditRequest):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    step1_dir = project_dir / "step1"
    sample_dir = _resolve_sample_dir(step1_dir, payload.sample) if step1_dir.is_dir() else None
    if not sample_dir:
        raise HTTPException(status_code=404, detail="Sample not found")

    bcftools = _resolve_bcftools(cfg)
    if not bcftools or not Path(bcftools).exists():
        raise HTTPException(status_code=400, detail="bcftools not configured or not found")

    # Find source VCF (prefer *_zc.vcf[.gz])
    source_vcf = _find_source_vcf(sample_dir, payload.sample)
    if not source_vcf:
        raise HTTPException(status_code=404, detail="Source VCF not found")

    edits_dir = sample_dir / "vcf_edits"
    edits_dir.mkdir(parents=True, exist_ok=True)
    expected_patched = _expected_patched_vcf_path(edits_dir, source_vcf)
    legacy_patched = edits_dir / f"{payload.sample}_patched.vcf.gz"
    if legacy_patched.exists() and not expected_patched.exists():
        patched_vcf = legacy_patched
    else:
        patched_vcf = expected_patched
    if ":" not in payload.locus:
        raise HTTPException(status_code=400, detail="Locus must be in contig:pos format")
    contig, pos_str = payload.locus.split(":", 1)
    contig = contig.strip()
    if not contig:
        raise HTTPException(status_code=400, detail="Contig is required")
    try:
        pos = int(pos_str.replace(",", ""))
    except ValueError:
        raise HTTPException(status_code=400, detail="Position must be an integer")
    new_alt = payload.new_alt.strip().upper()
    if not new_alt or not all(c in "ACGTN" for c in new_alt):
        raise HTTPException(status_code=400, detail="ALT must be A/C/G/T/N (no commas)")
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Reason is required")

    base_vcf = patched_vcf if patched_vcf.exists() else (legacy_patched if legacy_patched.exists() else source_vcf)
    if base_vcf and base_vcf != source_vcf:
        if not _scan_vcf_for_locus(base_vcf, contig, pos):
            base_vcf = source_vcf

    tbi_path = patched_vcf.with_suffix(patched_vcf.suffix + ".tbi")
    stamp = int(time.time())
    tmp_vcf = edits_dir / f".{payload.sample}_edit_{stamp}.vcf"
    # Compressed and indexed under staging names, then moved into place as a
    # pair. Written straight to patched_vcf, a failed `bcftools index` left the
    # NEW file in place with no .tbi and no log line: Step 2 would pick it up
    # (it prefers a patched VCF), IGV could not open it, and nothing recorded
    # that an edit had happened. Now a failure leaves the previous patched
    # file, its index and the log exactly as they were.
    stage_gz = edits_dir / f".{payload.sample}_edit_{stamp}.vcf.gz"
    stage_tbi = stage_gz.with_suffix(stage_gz.suffix + ".tbi")
    log_path = _edit_log_path(sample_dir, payload.sample)
    # Read the record before touching it, so the provenance line written into
    # the file can name what the call WAS and which quality fields are being
    # left alone. Advisory only — the rewrite below does its own validation and
    # its result is what the log records.
    before = _scan_vcf_for_locus(base_vcf, contig, pos)
    # Which of Step 2's gates this record fails, and what each is set to so the
    # curated call is accepted — empty when the record already passes, or when
    # the curator asked for the ALT alone.
    plan = _curation_plan(before) if (payload.pass_filters is not False) else {}
    try:
        edit_meta = _rewrite_vcf_with_alt(
            base_vcf, tmp_vcf, contig, pos, new_alt,
            header_lines=[_vcf_edit_header_line(
                contig=contig, pos=pos, new_alt=new_alt, before=before,
                user=payload.user or _current_user(), reason=reason,
                log_name=log_path.name, plan=plan)],
            header_once=[(f"##INFO=<ID={CURATED_INFO_FLAG},", CURATED_INFO_HEADER)],
            plan=plan,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    def _discard_staging():
        for f in (tmp_vcf, stage_gz, stage_tbi):
            try:
                f.unlink()
            except OSError:
                pass

    compress = subprocess.run([bcftools, "view", "-Oz", "-o", str(stage_gz), str(tmp_vcf)], text=True, capture_output=True)
    if compress.returncode != 0:
        _discard_staging()
        raise HTTPException(status_code=500,
                            detail=f"VCF compression failed; the edit was not applied: {compress.stderr.strip()}")
    idx = subprocess.run([bcftools, "index", "-t", str(stage_gz)], text=True, capture_output=True)
    if idx.returncode != 0:
        _discard_staging()
        raise HTTPException(status_code=500,
                            detail=f"Index failed; the edit was not applied: {idx.stderr.strip()}")
    # The edited file as it stands before this edit replaces it: a database
    # entry holding exactly that text is this sample's own, edited earlier.
    pre_edit_shas = {s for s in (_vcf_text_sha(p) for p in {base_vcf, patched_vcf, legacy_patched}
                                 if p.exists()) if s}
    try:
        os.replace(stage_gz, patched_vcf)
        os.replace(stage_tbi, tbi_path)
    except OSError as e:
        _discard_staging()
        raise HTTPException(status_code=500, detail=f"Could not install the patched VCF: {e}")
    try:
        tmp_vcf.unlink()
    except OSError:
        pass

    edit_meta = edit_meta or {}

    # Step 2 compares vcf_database and nothing else, so the edit goes there now,
    # into the sample's one entry — not at the next Build, and never as a second
    # file beside it. Done here rather than left to Build because here the user,
    # the reason and the locus are known, and the user is looking: an entry that
    # is not this sample's own Step 1 VCF is reported in this response, not in a
    # Build summary that may never be read. A failure here does not undo the
    # edit (it is installed and logged below); the next Build retries.
    try:
        db_sync = _sync_edit_into_db(
            project_dir, sample_of(source_vcf.name), patched_vcf, [source_vcf],
            own_shas=pre_edit_shas, actor=payload.user or _current_user(),
            trigger="vcf_edit", locus=f"{contig}:{pos}")
    except Exception as exc:  # the edit is installed; it must still be logged
        logger.exception("vcf_database update after a VCF edit failed")
        db_sync = {"status": "failed", "folder": vcf_db_dir(project_dir / "step2").name,
                   "entry": "", "removed": [], "archived": [],
                   "message": (f"The comparison set was not updated ({exc}). The edit is "
                               f"saved in Step 1; the next Build tries again.")}

    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "user": payload.user or "",
        "project": project,
        "sample": payload.sample,
        "reference": contig,
        "locus": f"{contig}:{pos}",
        "original": {
            "ref": edit_meta.get("old_ref", ""),
            "alt": edit_meta.get("old_alt", ""),
            "dp": edit_meta.get("old_dp", None),
            "ad": edit_meta.get("old_ad", None),
        },
        "updated": {
            "ref": edit_meta.get("old_ref", ""),
            "alt": new_alt,
            "note": payload.note or "",
            "reason": reason
        },
        # The call-quality fields as the caller wrote them — the fields Step 2
        # filters on. Recorded verbatim, because the record itself may now
        # carry curated values in their place (see "set"), and this log is
        # where the measured numbers live on.
        "measured": {
            "qual": (before or {}).get("qual", ""),
            "filter": (before or {}).get("filter", ""),
            "mq": (before or {}).get("mq", None),
            "ac": (before or {}).get("ac", None),
            "an": (before or {}).get("an", None),
            "gt": (before or {}).get("gt", None),
            "dp": (before or {}).get("dp", None),
            "ad": (before or {}).get("ad", None),
        },
        # What this edit set beyond ALT so Step 2 accepts the call: {} when the
        # record already passed every gate, or when pass_filters was off.
        "set": edit_meta.get("set", {}),
        "pass_filters": payload.pass_filters is not False,
        "scope": ("ALT, the CURATED INFO flag, and the fields in \"set\"; DP, AD, "
                  "FILTER and every other field are unchanged"),
        "source_vcf": str(source_vcf),
        "base_vcf": str(base_vcf),
        "patched_vcf": str(patched_vcf),
        # What happened to the comparison set's copy (see _sync_edit_into_db).
        "vcf_database": db_sync,
    }
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    # vcf_edits/ is a direct child the Step 1 index reports on; a listing from
    # a moment ago must not keep saying this sample has none.
    step1_index.invalidate(step1_dir)

    return {
        "patched_vcf": str(patched_vcf),
        "log": str(log_path),
        "entry": entry,
        "vcf_database": db_sync,
    }


@app.post("/api/projects/{project}/vcf_lookup")
def vcf_lookup(project: str, payload: VcfLookupRequest):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    sample = (payload.sample or "").strip()
    if not sample:
        raise HTTPException(status_code=400, detail="Sample is required")
    step1_dir = project_dir / "step1"
    sample_dir = _resolve_sample_dir(step1_dir, sample) if step1_dir.is_dir() else None
    if not sample_dir:
        raise HTTPException(status_code=404, detail="Sample not found")
    if ":" not in payload.locus:
        raise HTTPException(status_code=400, detail="Locus must be in contig:pos format")
    contig, pos_str = payload.locus.split(":", 1)
    contig = contig.strip()
    if not contig:
        raise HTTPException(status_code=400, detail="Contig is required")
    try:
        pos = int(pos_str.replace(",", ""))
    except ValueError:
        raise HTTPException(status_code=400, detail="Position must be an integer")
    source_vcf = _find_source_vcf(sample_dir, sample)
    if not source_vcf:
        raise HTTPException(status_code=404, detail="Source VCF not found")
    edits_dir = sample_dir / "vcf_edits"
    patched_vcf = _find_patched_vcf(sample_dir, sample, source_vcf)
    base_vcf = patched_vcf or source_vcf
    record = _scan_vcf_for_locus(base_vcf, contig, pos)
    if not record and patched_vcf and source_vcf and patched_vcf != source_vcf:
        record = _scan_vcf_for_locus(source_vcf, contig, pos)
    if not record:
        logger.warning(
            "VCF lookup miss contig=%s pos=%s base=%s fallback=%s",
            contig,
            pos,
            base_vcf,
            source_vcf
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"{sample} has no variant at {contig}:{pos} — it matches the reference here. "
                f"Only positions where the sample differs from the reference can be edited."
            ),
        )
    return {
        "ref": record.get("ref", ""),
        "alt": record.get("alt", ""),
        "dp": record.get("dp", None),
        "ad": record.get("ad", None),
        "base_vcf": record.get("path", str(base_vcf))
    }


def _edit_log_path(sample_dir: Path, sample: str) -> Path:
    return sample_dir / "vcf_edits" / f"{sample}_patchlog.jsonl"


def _expected_patched_vcf_path(edits_dir: Path, source_vcf: Path) -> Path:
    suffixes = source_vcf.suffixes
    if suffixes[-2:] == [".vcf", ".gz"]:
        return edits_dir / source_vcf.name
    if suffixes and suffixes[-1] == ".vcf":
        return edits_dir / f"{source_vcf.name}.gz"
    return edits_dir / f"{source_vcf.name}.gz"


def _find_patched_vcf(sample_dir: Path, sample: str, source_vcf: Optional[Path]) -> Optional[Path]:
    edits_dir = sample_dir / "vcf_edits"
    if not edits_dir.exists():
        return None
    legacy = edits_dir / f"{sample}_patched.vcf.gz"
    if source_vcf:
        expected = _expected_patched_vcf_path(edits_dir, source_vcf)
        if expected.exists():
            return expected
    if legacy.exists():
        return legacy
    candidates = sorted(
        [p for p in edits_dir.glob("*.vcf*") if p.suffix != ".tbi"],
        key=lambda p: p.stat().st_mtime
    )
    return candidates[-1] if candidates else None


# --- An edit reaches the comparison set --------------------------------------
# Step 2 compares step2/vcf_database/ and nothing else. An edit used to stay in
# step1/<sample>/vcf_edits/, so it changed no result until a Build — and Build
# then named the edited copy <sample>_zc.vcf.gz, beside the <sample>_zc.vcf
# already there. Two files for one sample, and Run refused the sample. (When the
# entry already had the .gz name, Build left it alone and the edit was silently
# never compared.) Now the edit itself puts the edited calls into the sample's
# ONE entry, and Build applies the same rule to edits it finds not yet there.

def _vcf_text_sha(path: Path) -> Optional[str]:
    """SHA-256 of a VCF's text — read through gzip when compressed, so a plain
    entry and a .gz of the same text compare equal. None if unreadable."""
    h = hashlib.sha256()
    try:
        opener = gzip.open if path.name.endswith(".gz") else open
        with opener(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except (OSError, EOFError):
        return None
    return h.hexdigest()


def _db_history_dir(db_dir: Path) -> Path:
    """Where replaced database VCFs are kept: step2/.history/vcf_database/.

    Outside the database folder on purpose: Clear removes that folder whole,
    and nothing that lists the comparison set may ever count an archived copy.
    """
    return db_dir.parent / ".history" / db_dir.name


def _atomic_write_text(path: Path, text: str) -> None:
    """Replace `path` with `text` in one rename, keeping its mode."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _manifest_after_db_change(db_dir: Path, removed: List[str], relinked: List[str]) -> None:
    """Edit .vcf_source_manifest.csv in place for entries this module changed.

    A removed entry loses its line; an entry that was a link and is now a real
    file gets its own path as its source. Every other line stays as written —
    Build rewrites the whole file from the folder, an edit has no business to.
    """
    path = db_dir / ".vcf_source_manifest.csv"
    gone, relinked_set = set(removed), set(relinked)
    if not (gone or relinked_set):
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return
    try:
        real_db = db_dir.resolve()
    except OSError:
        real_db = db_dir
    out = lines[:1]
    for line in lines[1:]:
        parts = line.rstrip("\r\n").split(",", 2)
        if parts[0] in gone:
            continue
        if parts[0] in relinked_set and len(parts) == 3:
            line = f"{parts[0]},{parts[1]},{real_db / parts[0]}\n"
        out.append(line)
    if out != lines:
        try:
            _atomic_write_text(path, "".join(out))
        except OSError:
            pass


def _forget_db_cache_entries(project_dir: Path, db_dir: Path, names: List[str]) -> None:
    """Drop the step2/ cache rows for these database files.

    The group, contig and reference-audit caches each hold one row per database
    VCF, valid for one (size, mtime). A rewritten file already misses on that
    signature; a removed one would linger as a row for a file that is gone. Both
    are dropped by name so no cache answers for a file as it used to be.
    """
    names = [n for n in names if n]
    if not names:
        return
    step2 = project_dir / "step2"
    rel = set()
    for n in names:
        p = db_dir / n
        rel.add(str(p))
        try:
            rel.add(str(p.relative_to(project_dir)))
        except ValueError:
            pass
    for basename, keys in (
        (sample_groups.CACHE_BASENAME, set(names)),
        (_VCF_REF_CACHE_BASENAME, set(names)),
        (ref_contigs.CACHE_BASENAME, rel),
    ):
        path = step2 / basename
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, dict) or not (keys & files.keys()):
            continue
        for k in keys:
            files.pop(k, None)
        try:
            _atomic_write_text(path, json.dumps(data, separators=(",", ":")))
        except OSError:
            pass


def _sync_edit_into_db(project_dir: Path, sample: str, patched_vcf: Path, own: List[Path],
                       *, actor: str, trigger: str, locus: str = "",
                       own_shas: Optional[set] = None,
                       names: Optional[List[str]] = None) -> Dict[str, Any]:
    """Make `sample`'s one vcf_database entry hold its edited calls.

    An entry is replaced only when it is provably this sample's own Step 1
    output: its text is identical to one of `own` (the Step 1 VCF the edits
    were made on) or to `own_shas` (the edited file as it stood before this
    edit). Anything else — a reference database's copy of the same accession,
    a historical import, a run against another reference — was not produced
    here, and is left exactly as it is; the answer says so, for the user to
    decide. A second entry for the sample that is also its own (the .gz an
    earlier Build added beside the original) is folded into the first.

    The previous bytes go to step2/.history/<db>/ before anything changes,
    and the change is appended to the _audit.jsonl there.

    `names` are the sample's entries when the caller has already listed the
    folder (Build, Collect); otherwise it is listed here.

    status: "updated", "current", "not_in_set", "kept_other" or "failed".
    """
    db_dir = vcf_db_dir(project_dir / "step2")
    folder = db_dir.name
    result: Dict[str, Any] = {"status": "not_in_set", "folder": folder, "entry": "",
                              "removed": [], "archived": [], "message": ""}
    if names is not None:
        entries = [Entry(n, sample_of(n), n.endswith(".gz"), False) for n in names]
    else:
        entries = [e for e in db_entries(db_dir) if e.sample == sample]
    if not entries:
        result["message"] = (f"{sample} is not in {folder} yet; the next Build adds it "
                             f"with this edit.")
        return result
    want = _vcf_text_sha(patched_vcf)
    if want is None:
        result.update(status="failed", message=f"Could not read the edited VCF {patched_vcf}; "
                                               f"{folder} was not changed.")
        return result
    mine_shas = {s for s in (_vcf_text_sha(p) for p in own if p) if s} | set(own_shas or ())
    current, other, unreadable = set(), [], []
    for e in entries:
        p = db_dir / e.filename
        sha = _vcf_text_sha(p)
        if sha == want:
            current.add(e.filename)
        elif sha is not None and sha in mine_shas:
            pass
        elif sha is None and p.is_symlink() and not p.exists():
            pass    # a broken legacy link into step1/: Build always replaced these
        elif sha is None:
            unreadable.append(e.filename)
        else:
            other.append(e.filename)
    if unreadable:
        names = ", ".join(unreadable)
        result.update(status="failed", entry=names, message=(
            f"Could not read {folder}/{names}, so it was not changed and Step 2 does not "
            f"compare this edit yet. The edit is saved in Step 1; the next Build tries again."))
        return result
    if other:
        names = ", ".join(other)
        result.update(status="kept_other", entry=names, message=(
            f"{folder}/{names} was NOT changed: it is not this project's Step 1 VCF for "
            f"{sample} (typically a reference database's copy of the same accession, or an "
            f"earlier import), so Step 2 still compares that file and not this edit. To "
            f"compare the edit, delete {names} from {folder} and Build again."))
        return result

    # The vsnp3-native plain name is kept: it is the entry Step 1 put there, the
    # manifest and caches already know it, and it stages without a decompress.
    keeper = sorted(entries, key=lambda e: (e.compressed, e.filename))[0]
    keeper_path = db_dir / keeper.filename
    keeper_was_link = keeper_path.is_symlink()
    need_write = keeper.filename not in current or keeper_was_link
    drop = [e for e in entries if e.filename != keeper.filename]
    if not need_write and not drop:
        result.update(status="current", entry=keeper.filename,
                      message=f"{folder}/{keeper.filename} already holds this edit.")
        return result

    hist = _db_history_dir(db_dir)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    archived: List[Dict[str, str]] = []
    part = db_dir / f".{keeper.filename}.{os.getpid()}.part"
    try:
        hist.mkdir(parents=True, exist_ok=True)
        for e in ([keeper] if need_write else []) + drop:
            src = db_dir / e.filename
            if not src.exists():
                archived.append({"entry": e.filename, "sha256": "", "archived": "",
                                 "was": f"broken link to {os.readlink(src)}"})
                continue
            sha = _sha256_of_path(src)
            dest = hist / f"{stamp}_{sha[:8]}_{e.filename}"
            shutil.copy2(src, dest)
            archived.append({"entry": e.filename, "sha256": sha, "archived": str(dest)})
        if need_write:
            src_gz = patched_vcf.name.endswith(".gz")
            if src_gz == keeper.compressed:
                shutil.copyfile(patched_vcf, part)
            elif src_gz:
                with gzip.open(patched_vcf, "rb") as fi, open(part, "wb") as fo:
                    shutil.copyfileobj(fi, fo)
            else:
                with open(patched_vcf, "rb") as fi, gzip.open(part, "wb") as fo:
                    shutil.copyfileobj(fi, fo)
            try:
                shutil.copymode(keeper_path, part)
            except OSError:
                pass
            # os.replace swaps the directory entry: a link is replaced, never
            # written through, and a reader sees the old file or the new one.
            os.replace(part, keeper_path)
        for e in drop:
            (db_dir / e.filename).unlink()
    except OSError as exc:
        try:
            part.unlink()
        except OSError:
            pass
        result.update(status="failed", entry=keeper.filename, archived=archived, message=(
            f"Could not update {folder}/{keeper.filename}: {exc}. The edit is saved in "
            f"Step 1; the next Build tries again."))
        return result

    removed = [e.filename for e in drop]
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "user": actor,
        "trigger": trigger,
        "project": project_dir.name,
        "sample": sample,
        "locus": locus,
        "folder": str(db_dir),
        "entry": keeper.filename,
        "removed": removed,
        "from": str(patched_vcf),
        # Of the VCF text (decompressed), the same whatever the entry's format.
        "new_text_sha256": want,
        "archived": archived,
    }
    try:
        with (hist / "_audit.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError:
        pass
    _manifest_after_db_change(db_dir, removed, [keeper.filename] if keeper_was_link else [])
    _forget_db_cache_entries(project_dir, db_dir, [keeper.filename, *removed])
    message = (f"{folder}/{keeper.filename} now holds the edit; the previous copy is in "
               f"step2/.history/{folder}/.")
    if removed:
        message += f" Removed the second copy {', '.join(removed)}, also archived there."
    result.update(status="updated", entry=keeper.filename, removed=removed,
                  archived=archived, message=message)
    return result


def _db_names_for(source_vcf: Path) -> Tuple[str, str]:
    """Both names Build can give a Step 1 VCF in the set: plain and .gz."""
    plain = source_vcf.name[:-len(".gz")] if source_vcf.name.endswith(".gz") else source_vcf.name
    return plain, plain + ".gz"


def _target_name_for_vcf(source_vcf: Path, chosen_vcf: Path) -> str:
    source_name = source_vcf.name
    chosen_suffixes = chosen_vcf.suffixes
    if chosen_suffixes[-2:] == [".vcf", ".gz"]:
        if source_name.endswith(".gz"):
            return source_name
        return f"{source_name}.gz"
    return source_name


def _vcf_is_edited(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except FileNotFoundError:
        return False
    return "vcf_edits" in resolved.parts


def _scan_vcf_db(vcf_source_dir: Path) -> tuple[List[str], set]:
    """One scandir over the VCF database: (sorted vcf basenames, edited samples).

    The predecessor called Path.resolve() on EVERY file to learn whether it
    lives under vcf_edits/ — a full per-component path walk, ~6–8 syscalls per
    file, or ~50–65k filesystem calls per request at the Ames project's 8,017
    VCFs, inside the hottest endpoint in the Step 2 pane (step2/vcf_count).
    But a regular, non-symlink file sitting in this directory cannot resolve
    anywhere else: only SYMLINKED entries (the edited VCFs — typically a
    handful) can point into vcf_edits/, so only they pay a resolve(). The one
    case a per-entry check cannot see — the database directory ITSELF being a
    symlink into vcf_edits/ — is covered by resolving the directory once.
    The (names, edited) answer is identical to the old per-file walk.
    """
    entries = db_entries(vcf_source_dir)
    return [e.filename for e in entries], {e.sample for e in entries if e.edited}


def _edited_samples_in_dir(vcf_source_dir: Path) -> List[str]:
    return sorted(_scan_vcf_db(vcf_source_dir)[1])


def _write_step2_edit_summary(step2_dir: Path, edited_samples: List[str]) -> None:
    payload = {
        "edited_samples": sorted(set(edited_samples)),
        "edited_count": len(set(edited_samples)),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        (step2_dir / "edited_samples.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError:
        pass


def _scan_vcf_for_locus(path: Path, contig: str, pos: int) -> Optional[Dict[str, object]]:
    if not path or not path.exists():
        return None
    opener = gzip.open if str(path).endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if not line or line[0] == "#":
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 8:
                    continue
                if parts[0] != contig:
                    continue
                try:
                    lpos = int(parts[1])
                except ValueError:
                    continue
                if lpos != pos:
                    continue
                ref = parts[3]
                alt = parts[4].split(",")[0] if parts[4] else ""
                dp = None
                ad = None
                # The call-quality fields. An edit changes the ALLELE and
                # nothing else, so these are exactly the numbers that carry on
                # describing the ORIGINAL call — and they are the numbers
                # vsnp3 filters on (QUAL, MQ, AC). Reported so both the patch
                # log and the patched file's own header can say what evidence
                # the edited call still rests on.
                qual = parts[5] if len(parts) > 5 else ""
                filt = parts[6] if len(parts) > 6 else ""
                mq = None
                ac = None
                an = None
                gt = None
                for field in parts[7].split(";"):
                    if field.startswith("DP="):
                        try:
                            dp = int(field.split("=", 1)[1])
                        except ValueError:
                            dp = None
                    elif field.startswith("MQ="):
                        mq = field.split("=", 1)[1]
                    elif field.startswith("AC="):
                        ac = field.split("=", 1)[1]
                    elif field.startswith("AN="):
                        an = field.split("=", 1)[1]
                if len(parts) >= 10:
                    fmt0 = parts[8].split(":")
                    smp0 = parts[9].split(":")
                    if "GT" in fmt0:
                        gi = fmt0.index("GT")
                        gt = smp0[gi] if gi < len(smp0) else None
                if len(parts) >= 10:
                    fmt = parts[8].split(":")
                    sample = parts[9].split(":")
                    if "AD" in fmt:
                        try:
                            idx = fmt.index("AD")
                            ad_val = sample[idx] if idx < len(sample) else ""
                            ad = [int(x) for x in ad_val.split(",") if x != ""] if ad_val else None
                        except Exception:
                            ad = None
                return {
                    "ref": ref,
                    "alt": alt,
                    "dp": dp,
                    "ad": ad,
                    "qual": qual,
                    "filter": filt,
                    "mq": mq,
                    "ac": ac,
                    "an": an,
                    "gt": gt,
                    "path": str(path)
                }
    except OSError:
        return None
    return None


def _vcf_header_escape(value: str) -> str:
    """Make a string safe inside a ``##key=<a="...">`` header value."""
    return (str(value).replace("\\", "/").replace('"', "'")
            .replace("\n", " ").replace("\r", " ").replace("<", "(")
            .replace(">", ")").strip())


# What vsnp3 Step 2 gates a SNP call on, mirrored from the install's
# vsnp3_version.py (test_vcf_edit_provenance reads that file and fails if these
# drift). Nothing else on the record is consulted: FILTER is dropped unread,
# FORMAT/GT/AD are never looked at, DP feeds only the optional depth table.
#   QUAL  > 150  -> called as ALT   (50..150 -> N, < 50 -> reference base)
#   AC   == 2    -> homozygous ALT  (1 -> IUPAC ambiguity code)
#   MQ   >= 56
VSNP3_QUAL_THRESHOLD = 150
VSNP3_MQ_THRESHOLD = 56
VSNP3_AC_HOMOZYGOUS = 2
# The QUAL vsnp3 itself writes for a record that has no measured quality
# (--assume_gt_only_quality), chosen there to be recognisable as asserted rather
# than called. A curated call gets the same number for the same reason.
VSNP3_SYNTHESIZED_QUAL = 999
# BWA's mapping-quality ceiling. Clears >= 56 and > 56 alike.
CURATED_MQ = 60
CURATED_INFO_FLAG = "CURATED"
CURATED_INFO_HEADER = (
    f'##INFO=<ID={CURATED_INFO_FLAG},Number=0,Type=Flag,Description="Record was '
    'hand-edited in the vSNP GUI after review of the alignment; the '
    '##vsnp3_gui_edit header lines record what changed and the original values">'
)


def _curation_plan(before: Optional[Dict[str, object]],
                   qual_threshold: int = VSNP3_QUAL_THRESHOLD,
                   mq_threshold: int = VSNP3_MQ_THRESHOLD) -> Dict[str, str]:
    """The fields a curated call must carry for Step 2 to accept it, and the
    value each gets — only for the gates the record currently FAILS.

    A curator who has looked at the reads in IGV and confirmed the allele is
    overriding the caller's verdict, and the caller's verdict is written into
    QUAL/AC/MQ, not just into ALT. Leaving those as they were means Step 2
    re-applies the verdict: a heterozygous call (AC=1) still comes out as an
    ambiguity code, a QUAL of 46 still comes out as the reference base, and
    the edit silently has no effect. So the gates are raised — to values that
    are documented constants, marked in the record by the CURATED flag and in
    the header by the original numbers, never to invented "plausible" ones.

    A gate the record already passes is left as measured; a record that passes
    all three gets an empty plan and only its ALT changes. AN and GT are set
    along with AC so the record stays self-consistent (IGV's popup shows GT).
    """
    b = before or {}
    plan: Dict[str, str] = {}

    def _num(v):
        try:
            return float(str(v))
        except (TypeError, ValueError):
            return None

    q = _num(b.get("qual"))
    if q is None or q <= qual_threshold:
        plan["QUAL"] = str(VSNP3_SYNTHESIZED_QUAL)
    mq = _num(b.get("mq"))
    if mq is None or mq < mq_threshold:
        plan["MQ"] = str(CURATED_MQ)
    ac = _num(b.get("ac"))
    if ac is None or int(ac) != VSNP3_AC_HOMOZYGOUS:
        plan["AC"] = str(VSNP3_AC_HOMOZYGOUS)
        if b.get("an") is not None and str(b.get("an")) != str(VSNP3_AC_HOMOZYGOUS):
            plan["AN"] = str(VSNP3_AC_HOMOZYGOUS)
        if b.get("gt") and str(b.get("gt")) not in ("1/1", "1|1"):
            plan["GT"] = "1/1"
    return plan


def _vcf_edit_header_line(*, contig: str, pos: int, new_alt: str,
                          before: Optional[Dict[str, object]],
                          user: str, reason: str, log_name: str,
                          plan: Optional[Dict[str, str]] = None) -> str:
    """One ``##vsnp3_gui_edit=<...>`` line describing this edit.

    Written INTO the patched VCF, because the patch log lives beside the Step 1
    sample and the VCF does not stay there: Build copies it into
    `vcf_database/` under the source file's own name, where nothing in the
    bytes or the filename distinguishes an edited call from an original one.
    Anyone who later opens that file — here, in IGV, or in whatever a
    collaborator has — can now see that a call was changed, to what, from
    what, by whom, and that the quality fields beside it still describe the
    ORIGINAL call. Header lines are carried through by bcftools and ignored by
    every VCF reader, and re-editing a sample re-reads the patched file, so the
    lines accumulate in order.
    """
    b = before or {}
    plan = plan or {}

    def _v(key):
        v = b.get(key)
        return _vcf_header_escape("" if v is None else v)

    # The ORIGINAL numbers, whatever happens to them below: this line is the
    # only place they survive once the record itself carries curated values.
    fields = [
        f'Date="{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}"',
        f'Locus="{_vcf_header_escape(contig)}:{pos}"',
        f'REF="{_v("ref")}"',
        f'oldALT="{_v("alt")}"',
        f'newALT="{_vcf_header_escape(new_alt)}"',
        f'origQUAL="{_v("qual")}"',
        f'origMQ="{_v("mq")}"',
        f'origAC="{_v("ac")}"',
        f'origGT="{_v("gt")}"',
        f'origDP="{_v("dp")}"',
        f'origAD="{_vcf_header_escape(",".join(str(x) for x in (b.get("ad") or [])))}"',
        # What this edit SET, field=value, or "none" when only ALT changed.
        'Set="' + (_vcf_header_escape(";".join(f"{k}={v}" for k, v in plan.items()))
                   if plan else "none") + '"',
        f'By="{_vcf_header_escape(user)}"',
        f'Reason="{_vcf_header_escape(reason)[:200]}"',
        f'Log="{_vcf_header_escape(log_name)}"',
        'Scope="ALT, the CURATED flag, and the fields listed in Set; DP, AD, FILTER '
        'and every other field are unchanged"',
    ]
    return "##vsnp3_gui_edit=<" + ",".join(fields) + ">\n"


def _apply_curation(parts: List[str], plan: Dict[str, str]) -> Dict[str, str]:
    """Apply a _curation_plan to one split VCF record, in place.

    Returns {field: old_value} for what actually changed. The CURATED flag is
    added to INFO whether or not the plan is empty: the record was hand-edited
    either way, and a reader of the file (not the log) has to be able to see it.
    INFO keys keep their order; a key the plan names but the record lacks is
    appended.
    """
    changed: Dict[str, str] = {}
    if "QUAL" in plan and len(parts) > 5:
        changed["QUAL"] = parts[5]
        parts[5] = plan["QUAL"]
    if len(parts) > 7:
        items = parts[7].split(";") if parts[7] and parts[7] != "." else []
        keys = [it.split("=", 1)[0] for it in items]
        for key in ("AC", "AN", "MQ"):
            if key not in plan:
                continue
            if key in keys:
                i = keys.index(key)
                changed[key] = items[i].split("=", 1)[1] if "=" in items[i] else ""
                items[i] = f"{key}={plan[key]}"
            else:
                changed[key] = ""
                items.append(f"{key}={plan[key]}")
                keys.append(key)
        if CURATED_INFO_FLAG not in keys:
            items.append(CURATED_INFO_FLAG)
        parts[7] = ";".join(items)
    if "GT" in plan and len(parts) > 9:
        fmt = parts[8].split(":")
        smp = parts[9].split(":")
        if "GT" in fmt:
            gi = fmt.index("GT")
            if gi < len(smp):
                changed["GT"] = smp[gi]
                smp[gi] = plan["GT"]
                parts[9] = ":".join(smp)
    return changed


def _rewrite_vcf_with_alt(base_vcf: Path, out_vcf: Path, contig: str, pos: int,
                          new_alt: str, header_lines=(), header_once=(),
                          plan: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    """Replace one record's ALT (and, per ``plan``, its quality gates), copying
    every other byte through.

    Without a plan only column 5 and the CURATED flag change: QUAL, FILTER,
    INFO and the FORMAT/sample columns are written out exactly as they came
    in. With a plan (see _curation_plan) the named fields are set as well; the
    header line and the patch log both record what those were.

    ``header_lines`` are emitted immediately before ``#CHROM`` (a VCF's header
    must be contiguous and precede the data), or before the first data line if
    the file has no ``#CHROM``. ``header_once`` is a list of (prefix, line):
    each is emitted the same way, but only if no existing header line starts
    with that prefix — so a re-edited file gets one ##INFO definition, not one
    per edit.
    """
    opener = gzip.open if str(base_vcf).endswith(".gz") else open
    found = False
    old_ref = ""
    old_alt = ""
    old_dp = None
    old_ad = None
    applied: Dict[str, str] = {}
    pending_header = list(header_lines)
    once = list(header_once)
    # The meta-information lines seen so far, verbatim. A VCF header is a few
    # hundred short lines at most, so keeping them is cheaper than being clever
    # about which part of each one to remember.
    seen_meta: List[str] = []

    def _flush_header(dst):
        for prefix, line in once:
            if not any(m.startswith(prefix) for m in seen_meta):
                pending_header.insert(0, line)
        once.clear()
        for h in pending_header:
            dst.write(h if h.endswith("\n") else h + "\n")
        pending_header.clear()

    with opener(base_vcf, "rt", encoding="utf-8", errors="ignore") as src, out_vcf.open("w", encoding="utf-8") as dst:
        for line in src:
            if not line or line[0] == "#":
                if line.startswith("##"):
                    seen_meta.append(line)
                if line.startswith("#CHROM"):
                    _flush_header(dst)
                dst.write(line)
                continue
            _flush_header(dst)
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 5:
                dst.write(line)
                continue
            try:
                lpos = int(parts[1])
            except ValueError:
                dst.write(line)
                continue
            if parts[0] == contig and lpos == pos:
                alt_field = parts[4]
                if not alt_field:
                    raise ValueError("Record has no ALT")
                if "," in alt_field:
                    raise ValueError("Record must have exactly one ALT")
                old_ref = parts[3]
                old_alt = alt_field
                if old_alt == new_alt:
                    raise ValueError("ALT is unchanged")
                parts[4] = new_alt
                if len(parts) > 7:
                    for field in parts[7].split(";"):
                        if field.startswith("DP="):
                            try:
                                old_dp = int(field.split("=", 1)[1])
                            except ValueError:
                                old_dp = None
                            break
                if len(parts) > 9:
                    fmt = parts[8].split(":")
                    sample = parts[9].split(":")
                    if "AD" in fmt:
                        try:
                            idx = fmt.index("AD")
                            ad_val = sample[idx] if idx < len(sample) else ""
                            old_ad = [int(x) for x in ad_val.split(",") if x != ""] if ad_val else None
                        except Exception:
                            old_ad = None
                applied = _apply_curation(parts, plan or {})
                found = True
                line = "\t".join(parts) + "\n"
            dst.write(line)
    if not found:
        raise ValueError(
            f"No variant at {contig}:{pos} to edit — the sample matches the reference here. "
            f"Only positions where the sample differs from the reference can be edited."
        )
    return {"old_ref": old_ref, "old_alt": old_alt, "old_dp": old_dp, "old_ad": old_ad,
            "set": dict(plan or {}), "previous": applied}


def _scan_vcf_first_record(path: Optional[Path]) -> Optional[Dict[str, object]]:
    if not path or not Path(path).exists():
        return None
    opener = gzip.open if str(path).endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if not line or line[0] == "#":
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 2:
                    continue
                return {"contig": parts[0], "pos": parts[1]}
    except OSError:
        return None
    return None


def _find_source_vcf(sample_dir: Path, sample: str) -> Optional[Path]:
    sample = _step1_file_stem(sample_dir, sample)
    candidates = []
    for vcf in sample_dir.glob(f"**/{sample}*zc.vcf*"):
        if vcf.suffix == ".tbi":
            continue
        if "vcf_edits" in vcf.parts:
            continue
        candidates.append(vcf)
    if not candidates:
        return None
    return sorted(candidates, key=lambda p: p.stat().st_mtime)[-1]


def _resolve_bcftools(cfg: Dict) -> str:
    # bcftools ships with the vsnp3 conda env the backend runs in, so resolve it
    # from PATH first — no explicit path config needed (or shown in the UI). An
    # explicit bcftools_path in config.json is still honored as an override for
    # unusual installs.
    found = shutil.which("bcftools")
    if found:
        return found
    return cfg.get("bcftools_path", "").strip()
    subprocess.run(["open", str(target)])


def _detect_vcf_references(vcfs: List[Path], alias_map: Dict[str, str]) -> set:
    refs = set()
    for vcf in vcfs:
        ref = _detect_vcf_reference(vcf, alias_map)
        if ref:
            refs.add(ref)
    return {r for r in refs if r}


def _detect_vcf_reference(vcf: Path, alias_map: Dict[str, str]) -> str:
    try:
        opener = gzip.open if vcf.suffix == ".gz" else open
        with opener(vcf, "rt", encoding="utf-8", errors="ignore") as f:
            for _ in range(200):
                line = f.readline()
                if not line:
                    break
                if line.startswith("##reference="):
                    ref = line.split("=", 1)[1].strip()
                    return _normalize_reference(ref, alias_map)
    except Exception as e:
        print(f"[vcf-ref] Failed to read {vcf}: {e}")
        return ""
    return ""


_FASTA_SUFFIXES = (".fasta", ".fa", ".fna", ".fas")


def _stats_reference_name(raw: str, alias_map: Dict[str, str]) -> str:
    """The reference a Step 1 stats Reference cell names, with " Forced" /
    " by Best Reference" already stripped. A folder path (what the GUI hands
    vsnp3 as -t) is its last component: the folder IS the reference, and its
    name may hold dots (mtbc0_v1.1) that a stem would cut. A FASTA path goes
    through the alias machinery the VCF importer uses (NC_006932-NC_006933.fasta
    -> Brucella_abortus1). A plain name is returned as it is."""
    if "/" not in raw and "\\" not in raw and not raw.lower().endswith(_FASTA_SUFFIXES):
        return raw
    if raw.lower().endswith(_FASTA_SUFFIXES):
        return _normalize_reference(raw, alias_map)
    return re.split(r"[\\/]", raw.replace("file://", "").strip().rstrip("/\\"))[-1]


def _normalize_reference(ref: str, alias_map: Dict[str, str]) -> str:
    ref = ref.replace("file://", "").strip()
    lower_ref = ref.lower()
    ref_path = Path(ref)
    candidate = ref_path.stem
    # Every known reference whose name is a folder on the path. Usually one.
    # The FMDV panel builds put one reference genome's VCFs under a folder named
    # for the GENOME that was called, and that genome is itself a reference in
    # the library (panel_build/SAT1-I_KM268899/SAT1-III_AY593843/SAT1-I_KM268899
    # .fasta), so two names match and the first in dict order used to win. The
    # FASTA stem names the file the calls were made against, so when it settles
    # the tie, it decides.
    matches = [name for name in alias_map.values() if f"/{name.lower()}/" in lower_ref]
    if len(matches) == 1:
        return matches[0]
    if matches:
        by_stem = alias_map.get(candidate)
        if by_stem in matches:
            return by_stem
        if candidate in matches:
            return candidate
        return matches[0]
    if candidate in alias_map:
        return alias_map[candidate]
    return candidate.replace("_", " ").strip().replace(" ", "_")


# vsnp3_path -> (built at, roots signature, alias map). See _reference_alias_map.
_ALIAS_MAP_MEMO: Dict[str, Tuple[float, tuple, Dict[str, str]]] = {}
_ALIAS_MAP_TTL_S = 300.0
_ALIAS_EXTS = (".fa", ".fasta", ".fna", ".fas")


def _reference_roots_signature(cfg: Dict) -> tuple:
    """The reference locations and their mtimes: a reference added, removed or
    renamed changes its root's mtime, and a root added or dropped changes the
    list itself."""
    out = []
    for r in reference_roots(cfg):
        try:
            out.append((str(r), r.stat().st_mtime_ns))
        except OSError:
            out.append((str(r), None))
    return tuple(out)


def _reference_alias_map(cfg: Dict) -> Dict[str, str]:
    """_build_reference_alias_map, reused while the reference roots are unchanged.

    Building it walks every reference directory recursively, and a project
    switch asks for it from several endpoints at once (reference_lock, the
    audit, Build). It is rebuilt whenever a root's contents change — a new
    reference, a removed one — and at most five minutes after it was built,
    which bounds how long a FASTA renamed deep inside an existing reference
    directory can go unnoticed.
    """
    sig = _reference_roots_signature(cfg)
    key = str(tuple(root for root, _mtime in sig))
    now = time.monotonic()
    hit = _ALIAS_MAP_MEMO.get(key)
    if hit is not None and hit[1] == sig and now - hit[0] < _ALIAS_MAP_TTL_S:
        return dict(hit[2])
    aliases = _build_reference_alias_map(cfg)
    _ALIAS_MAP_MEMO[key] = (now, sig, aliases)
    return dict(aliases)


def _fasta_like_by_ext(base: Path) -> Dict[str, List[Path]]:
    """What ``base.rglob(f"*{ext}")`` yields for each alias extension, from ONE
    walk of the tree instead of one per extension. Same rules as rglob: names
    matched case-sensitively at every depth, dotfiles included, directory
    symlinks not descended into, and a directory whose name matches counts
    like a file."""
    found: Dict[str, List[Path]] = {ext: [] for ext in _ALIAS_EXTS}
    for dirpath, dirnames, filenames in os.walk(base):
        for name in (*filenames, *dirnames):
            for ext in _ALIAS_EXTS:
                if name.endswith(ext):
                    found[ext].append(Path(dirpath) / name)
    return found


def _build_reference_alias_map(cfg: Dict) -> Dict[str, str]:
    """Map every plausible FASTA stem -> reference directory name.

    vsnp3_step1.py copies the reference FASTA into each sample's alignment
    dir and renames it, stripping NCBI version suffixes — so a reference
    FASTA shipped as `NZ_LS483305.1.fasta` becomes `NZ_LS483305.fasta` in
    the sample dirs, and the resulting VCF's `##reference=` points at the
    renamed file. To survive that rename, index both the original stem
    and the version-stripped form (and a fully-extensionless variant for
    multi-dot filenames like `MTBC0_v1.1.fasta`).
    """
    import re
    aliases: Dict[str, str] = {}

    def _add(key: str, name: str) -> None:
        if not key:
            return
        existing = aliases.get(key)
        if existing is None:
            aliases[key] = name
            return
        # Prefer the more-specific match if a stem collides across refs.
        key_lc = key.lower()
        if key_lc in name.lower() and key_lc not in existing.lower():
            aliases[key] = name

    refs = [
        (ref.get("name"), Path(ref.get("path", "")))
        for ref in list_references(cfg)
        if ref.get("name")
    ]
    # The walks are independent, so they run at once; the rules below depend
    # on order (which reference claims a stem, when to stop looking) and are
    # applied afterwards, one reference at a time, exactly as before.
    walks = fan_out(lambda r: _fasta_like_by_ext(r[1]) if r[1].exists() else None, refs)
    for (name, base), by_ext in zip(refs, walks):
        if by_ext is None:
            continue
        for ext in _ALIAS_EXTS:
            for fasta in by_ext[ext]:
                stem = fasta.stem
                _add(stem, name)
                # NCBI version-suffix variant: `NZ_LS483305.1` -> `NZ_LS483305`.
                stripped = re.sub(r"\.\d+$", "", stem)
                if stripped != stem:
                    _add(stripped, name)
                # Fully extensionless variant for multi-dot stems like
                # `MTBC0_v1.1` -> would still resolve via the previous rule,
                # but covers anything else weird.
                root = fasta.name.split(".", 1)[0]
                if root and root != stem:
                    _add(root, name)
            if name in aliases.values():
                break
    return aliases


def _resolve_reference_name(ref: str, alias_map: Dict[str, str]) -> str:
    """The configured reference a recorded reference name refers to.

    vsnp3_step1.py copies the reference FASTA into each sample's alignment dir
    and strips what looks like an NCBI version suffix while renaming it. That
    rule is right for `NZ_LS483305.1.fasta` and wrong for a reference whose own
    name ends in a number after a dot: `MTBC0_v1.1.fasta` lands as
    `MTBC0_v1.fasta`, the dir becomes `alignment_MTBC0_v1`, and the VCF header
    points at the truncated name. Nothing downstream can tell that apart from a
    genuinely different reference by string comparison alone.

    The alias map can, because it is built from the reference dirs' REAL FASTA
    filenames and indexes both the full stem and the version-stripped form — so
    `MTBC0_v1` resolves back to the `mtbc0_v1.1` it was cut from. Matched
    case-insensitively, and on the truncated form as well as the name as
    recorded, so the project's own spelling and the mangled one land on the
    same answer. An unconfigured reference is returned unchanged rather than
    guessed at.
    """
    if not ref:
        return ref
    # A full path (a ##reference= value) is _normalize_reference's job — it
    # strips file://, matches a reference dir in the path, and falls back to the
    # stem. Callers reading VCF headers already pass through it, but a helper
    # that quietly mishandles a path invites the next caller to get it wrong.
    if "/" in ref or "\\" in ref or ref.lower().endswith((".fasta", ".fa", ".fna", ".fas")):
        return _normalize_reference(ref, alias_map)
    lc = {k.lower(): v for k, v in alias_map.items()}
    for cand in (ref, re.sub(r"\.\d+$", "", ref)):
        if cand in alias_map:
            return alias_map[cand]
        if cand.lower() in lc:
            return lc[cand.lower()]
    return ref


def _same_reference(a: str, b: str, alias_map: Dict[str, str]) -> bool:
    """Whether two recorded reference names are the same reference.

    Exact first, then resolved through the alias map (which is what repairs the
    truncation above), and only then the loose prefix rule the VCF importer
    uses.

    Two names that BOTH resolve to configured references and still differ are
    definitively different, and the loose rule is skipped for them. Without
    that stop, its prefix test merges Brucella_abortus1 with
    Brucella_abortus10 — two real, separately configured references — and a
    genuine reference mismatch between them would go unreported. The loose rule
    is left for the case it was written for: a name that matches no configured
    reference at all, where a near-miss is more likely a spelling than a
    different genome.
    """
    if not a or not b:
        return False
    if _canonical_ref_key(a) == _canonical_ref_key(b):
        return True
    ra = _resolve_reference_name(a, alias_map)
    rb = _resolve_reference_name(b, alias_map)
    ka, kb = _canonical_ref_key(ra), _canonical_ref_key(rb)
    if ka == kb:
        return True
    configured = {_canonical_ref_key(v) for v in alias_map.values()}
    if ka in configured and kb in configured:
        return False
    return _refs_match(ra, rb, True)


def _refs_match(a: str, b: str, allow_fuzzy: bool) -> bool:
    if allow_fuzzy:
        ca = _canonical_ref_key(a)
        cb = _canonical_ref_key(b)
        return ca == cb or ca.startswith(cb) or cb.startswith(ca)
    return a == b


def _canonical_ref_key(ref: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]", "", ref.lower())


def _unique_target(base_dir: Path, filename: str) -> Path:
    stem = Path(filename).stem
    suffix = "".join(Path(filename).suffixes)
    idx = 1
    while True:
        candidate = base_dir / f"{stem}_import{idx}{suffix}"
        if not candidate.exists():
            return candidate
        idx += 1


def _source_prefix(vcf: Path, source_roots: List[Path]) -> str:
    for root in source_roots:
        try:
            vcf.relative_to(root)
            return root.name or "source"
        except ValueError:
            continue
    return "source"


def _vcf_variant_digest(path: Path) -> Optional[str]:
    """SHA-256 of a VCF's variant records — every line except the ## header.

    Two VCFs for the same accession routinely differ byte for byte while
    calling exactly the same variants: the header carries a fileDate, the
    freebayes version and the absolute path of whoever produced it. A
    reference panel built in 2024 on a cluster and a Step 1 run of the same
    accession here in 2026 differ in all three. Hashing the records alone is
    what distinguishes "the same calls, produced elsewhere" (nothing to warn
    about) from "different calls under the same name" (worth stopping for).

    Returns None if the file cannot be read; callers treat that as "unknown",
    never as "they differ".
    """
    h = hashlib.sha256()
    try:
        opener = gzip.open if path.name.endswith(".gz") else open
        with opener(path, "rb") as fh:
            for line in fh:
                if line.startswith(b"##"):
                    continue
                h.update(line)
    except OSError:
        return None
    return h.hexdigest()


def _find_step1_vcf_for_sample(step1_dir: Path, sample: str) -> Optional[Path]:
    """This project's own Step 1 VCF for one sample, or None.

    Only used on a name clash, so a per-sample walk is cheap — and the file can
    sit at step1/<sample>/ or a level below it depending on the vsnp3 layout.
    """
    sample_dir = step1_dir / sample
    if not sample_dir.is_dir():
        return None
    for suffix in ("_zc.vcf", "_zc.vcf.gz"):
        direct = sample_dir / f"{sample}{suffix}"
        if direct.exists():
            return direct
    for pattern in (f"{sample}_zc.vcf", f"{sample}_zc.vcf.gz"):
        for found in sample_dir.rglob(pattern):
            return found
    return None


def _sample_from_vcf(vcf: Path) -> str:
    """Sample name for a VCF path — one derivation, shared with the inventory.

    The private version here knew only the _zc shapes and fell back to
    Path.stem, so "A.vcf.gz" became "A.vcf": a sample name that matches no
    file and no exclusion.
    """
    return sample_of(vcf.name)


# ---------------------------------------------------------------------------
# Serve frontend static files (added for OOD deployment)
# ---------------------------------------------------------------------------
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse as _FileResponse

_frontend_dist = Path(__file__).parent.parent.parent / "frontend" / "dist"

if _frontend_dist.exists():
    @app.get("/", include_in_schema=False)
    async def _serve_root():
        # The entry document points at content-hashed bundles and must be
        # revalidated after an update. In particular, Safari may otherwise keep
        # an already-open GUI tab on the previous bundle indefinitely.
        return _FileResponse(
            _frontend_dist / "index.html",
            headers={"Cache-Control": "no-store"},
        )

    app.mount("/assets", StaticFiles(directory=str(_frontend_dist / "assets")), name="static_assets")

    # Serve other static files at root level (favicon, etc.)
    for _f in _frontend_dist.iterdir():
        if _f.is_file() and _f.name != "index.html":
            _fname = _f.name
            @app.get(f"/{_fname}", include_in_schema=False)
            async def _serve_static(fname=_fname):
                return _FileResponse(_frontend_dist / fname)


class _GroupFiles:
    """The names in a group folder — and, when asked, in its legacy posthoc/
    subfolder — from one listing each, so the dozen existence checks the
    post-hoc state makes per group cost one round trip instead of one apiece.
    Path.exists() follows symlinks, so a symlinked name is asked of the disk."""

    def __init__(self, group_dir: Path):
        self.dir = group_dir
        self.names = self._list(group_dir)
        self._legacy: Optional[Dict[str, bool]] = None

    @staticmethod
    def _list(d: Path) -> Dict[str, bool]:
        try:
            with os.scandir(d) as it:
                return {e.name: e.is_symlink() for e in it}
        except OSError:
            return {}

    def _names_for(self, path: Path) -> Optional[Dict[str, bool]]:
        parent = path.parent
        if parent == self.dir:
            return self.names
        if parent == self.dir / POSTHOC_LEGACY_SUBDIR:
            if self._legacy is None:
                self._legacy = self._list(parent) if POSTHOC_LEGACY_SUBDIR in self.names else {}
            return self._legacy
        return None

    def exists(self, path: Path) -> bool:
        names = self._names_for(path)
        if names is None:
            return path.exists()
        if path.name not in names:
            return False
        return not names[path.name] or path.exists()

    def forget(self, path: Path) -> None:
        """The caller just removed this file; the listing must not keep it."""
        names = self._names_for(path)
        if names is not None:
            names.pop(path.name, None)


def _posthoc_group_state(group_dir: Path, tool, lock_path: Path,
                         gd: Optional[_GroupFiles] = None) -> Dict[str, Any]:
    """One group's post-hoc state: is it running, what came out, and what broke.

    The failure report is the point. A job that dies on its first step still
    writes stats.json — with ``"status": "error"`` and the reason — and
    stats.json used to be listed among the tool's outputs, so "did this produce
    anything?" was answered yes by the very file that says no. The results pane
    hides stats.json, so the group showed a ready chip above an empty file list
    and the run looked like it had worked. Outputs now mean deliverables only,
    and the error travels so the pane can say what happened instead of nothing.

    `gd` is the group folder's listing when the caller has one; every existence
    check then comes from it (see posthoc_output_path for the lookup rule this
    reproduces: current layout first, then the legacy subfolder).
    """
    def _exists(p: Path) -> bool:
        return gd.exists(p) if gd is not None else p.exists()

    def _output(rel: str) -> Path:
        if gd is None:
            return posthoc_output_path(group_dir, rel)
        direct = group_dir / rel
        if _exists(direct):
            return direct
        legacy = group_dir / POSTHOC_LEGACY_SUBDIR / rel
        if _exists(legacy):
            return legacy
        return direct

    outputs = []
    for rel in tool.outputs:
        path = _output(rel)
        outputs.append({"path": str(path), "exists": _exists(path)})
    state: Dict[str, Any] = {
        "running": _exists(lock_path),
        "outputs": outputs,
        "status": "",
        "message": "",
    }
    stats_path = _output(tool.stats_file)
    if gd is not None and not _exists(stats_path):
        return state
    try:
        stats = json.loads(stats_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    if isinstance(stats, dict):
        state["status"] = str(stats.get("status") or "")
        state["message"] = str(stats.get("message") or "")
    return state


def _posthoc_lock_path(group_dir: Path, tool: str) -> Path:
    """The run lock, in the group folder beside the results it guards."""
    return group_dir / f".{tool}.lock"


def _posthoc_clear_stale_lock(lock_path: Path, gd: Optional[_GroupFiles] = None) -> None:
    """Drop the lock when the job it names is over.

    Also sweeps a lock left in the legacy posthoc/ subfolder by a run started
    before the results moved up a level: nothing reads it any more, and left in
    place it is a permanent "running" for anyone who looks at the folder.
    `gd` is the group folder's listing when the caller has one.
    """
    for path in (lock_path, lock_path.parent / POSTHOC_LEGACY_SUBDIR / lock_path.name):
        if not (gd.exists(path) if gd is not None else path.exists()):
            continue
        try:
            job_id = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not job_id:
            path.unlink()
            if gd is not None:
                gd.forget(path)
            continue
        job = job_manager.get_job(job_id)
        if not job or job.get("status") in {"succeeded", "failed", "cancelled"}:
            path.unlink()
            if gd is not None:
                gd.forget(path)


def _posthoc_stub_command(cfg: Dict, stats_path: Path, group: str, tool: str) -> str:
    code = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "out=Path(sys.argv[1])\n"
        "payload={\n"
        "    'tool': sys.argv[2],\n"
        "    'group': sys.argv[3],\n"
        "    'status': 'stub',\n"
        "    'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())\n"
        "}\n"
        "out.write_text(json.dumps(payload, indent=2), encoding='utf-8')\n"
    )
    cmd_list = conda_python_cmd(cfg, code, [str(stats_path), tool, group])
    return " ".join(shlex.quote(part) for part in cmd_list)


def _posthoc_snp_analysis_command(group_dir: Path, group_name: str, out_dir: Path, tool_bin: str, scope: str,
                                  metadata_file: Optional[Path] = None) -> str:
    snp_dists_path = "snp-dists"
    if tool_bin:
        candidate = Path(tool_bin) / "snp-dists"
        if candidate.exists():
            snp_dists_path = str(candidate)
    cmd_parts = [
        sys.executable,
        "-m",
        "app.posthoc.snp_analysis",
        "--group-dir",
        str(group_dir),
        "--group-name",
        group_name,
        "--out-dir",
        str(out_dir),
        "--snp-dists",
        snp_dists_path,
        "--scope",
        scope,
    ]
    if metadata_file:
        # The alignment's headers are vsnp3's SAMPLE names — renamed through
        # this workbook when it has a row for them — while the manifest holds
        # file names. The script needs the same index to connect the two.
        cmd_parts += ["--metadata", str(metadata_file)]
    return " ".join(shlex.quote(part) for part in cmd_parts)


# --- Comparison-set reference audit ------------------------------------------
#
# Step 2 compares whatever sits in vcf_database, so THAT is the set whose
# reference spread decides whether a run means anything — not Step 1's history.
# The two are not the same question, and conflating them is why a mixed-
# reference project could never be cleared: a sample re-run against the right
# reference keeps its old alignment_<ref>/ dir and its old stats row, so the
# Step 1 tally reports both references forever, however clean the comparison
# set becomes.
#
# Reference identity is free to read here: Step 1 writes
# alignment_<reference>/, so the directory name IS the reference. Only a
# pre-GUI suffix-less alignment/ and an imported VCF with no Step 1 source need
# the header read.

_VCF_REF_CACHE_BASENAME = ".vcf_ref_cache.json"
_VCF_REF_CACHE_VERSION = 1
# Written by every Build: the samples whose every run is against some other
# reference, so the audit can keep reporting them after their VCFs are gone.
_REF_SKIPPED_BASENAME = ".reference_skipped.json"
# Generation of the reference-matching logic that produced a worklist. v0.4.87
# compared reference names as strings and so recorded every sample whose
# alignment dir vsnp3 had truncated (alignment_MTBC0_v1 from MTBC0_v1.1.fasta)
# as unusable — 8,882 of 9,393 on the mtbc0 project. Those files are wrong, not
# merely old, and a worklist is a claim about samples the user is asked to act
# on, so an unstamped or older record is ignored rather than shown. The next
# Build rewrites it correctly.
_REF_SKIPPED_LOGIC = 2


def _sample_alignment_vcfs(sample_dir: Path) -> Dict[str, List[Path]]:
    """Zero-coverage VCFs for one Step 1 sample, grouped by reference.

    Keyed by the alignment_<reference>/ suffix. A pre-GUI plain alignment/ has
    no reference in its name and lands under "" for the caller to resolve from
    the VCF header.
    """
    out: Dict[str, List[Path]] = {}
    for d in sorted(sample_dir.glob("alignment_*")):
        if not d.is_dir():
            continue
        vcfs = sorted([*d.glob("*_zc.vcf"), *d.glob("*_zc.vcf.gz")])
        if vcfs:
            out[d.name[len("alignment_"):]] = vcfs
    legacy = sorted(
        [*sample_dir.glob("alignment/*_zc.vcf"), *sample_dir.glob("alignment/*_zc.vcf.gz")]
    )
    if legacy:
        out.setdefault("", []).extend(legacy)
    return out


def _db_copy_reference(
    db_vcf: Path, by_ref: Dict[str, List[Path]], alias_map: Dict[str, str]
) -> str:
    """Which reference the vcf_database copy of a sample was called against.

    step2_setup copies with shutil.copy2, which preserves size and mtime, and
    every alignment dir produces the same target filename — so which run a copy
    came from is recoverable from its stat signature alone, without
    decompressing anything. Falls back to the VCF header when the signature
    matches nothing (a copy predating this scheme, an edited VCF) or matches
    candidates from more than one reference.
    """
    try:
        st = db_vcf.stat()
    except OSError:
        return ""
    sig = (st.st_size, st.st_mtime_ns)
    hits = set()
    for ref, vcfs in by_ref.items():
        for v in vcfs:
            try:
                vst = v.stat()
            except OSError:
                continue
            if (vst.st_size, vst.st_mtime_ns) == sig:
                hits.add(ref)
    if len(hits) == 1:
        only = next(iter(hits))
        if only:
            return only
    return _detect_vcf_reference(db_vcf, alias_map)


def _vcf_ref_cache_load(step2_dir: Path) -> Dict[str, Any]:
    """Resolved reference per vcf_database entry, keyed by name -> {sig, ref}.

    Header reads over a 9,000-VCF set are minutes on a shared filesystem, and
    the audit is consulted every time the Step 2 pane loads. Correctness never
    depends on the cache: a missing or unwritable file just means the scan does
    the work again.
    """
    try:
        data = json.loads((step2_dir / _VCF_REF_CACHE_BASENAME).read_text(encoding="utf-8"))
        if data.get("version") == _VCF_REF_CACHE_VERSION and isinstance(data.get("files"), dict):
            return data["files"]
    except Exception:
        pass
    return {}


def _vcf_ref_cache_save(step2_dir: Path, files: Dict[str, Any]) -> None:
    """Atomic, best-effort — an unwritable project simply stays uncached."""
    path = step2_dir / _VCF_REF_CACHE_BASENAME
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=_VCF_REF_CACHE_BASENAME + ".", dir=str(step2_dir))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": _VCF_REF_CACHE_VERSION, "files": files}, fh)
        os.replace(tmp, path)
        tmp = None
        try:
            os.chmod(path, 0o664)  # share the cache with the project's group
        except OSError:
            pass
    except Exception:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass


def _step2_reference_audit(cfg: Dict, project_dir: Path) -> Dict[str, Any]:
    """Audit the comparison set against the project's declared reference.

    Every vcf_database entry is resolved to the reference it was called
    against, then each offending sample is sorted into one of two outcomes:

      recoverable — the sample ALSO has a run against the project reference, so
                    its stale copy can be swapped for the right one in place.
                    Nothing is lost and nothing has to be re-run.
      removable   — the sample has no run against the project reference at all.
                    Nothing here can fix it: it has to be re-run or dropped,
                    and its VCF must leave the comparison set either way.

    Removing the Step 1 sample is NOT enough on its own, and the panel says so:
    step2_setup preserves a vcf_database entry whose Step 1 source has gone
    (that is how imported and historical VCFs survive), so a wrong-reference
    copy outlives the sample directory unless it is dropped from the set too.
    """
    project_reference = _project_reference(project_dir)
    step1_dir = project_dir / "step1"
    step2_dir = vcf_db_dir(project_dir / "step2")
    if not step2_dir.exists():
        return {
            "project_reference": project_reference,
            "db_references": [], "mixed": False, "total": 0,
            "recoverable": [], "removable": [], "orphans": [],
            "unusable": [], "ignored": [], "unknown": 0, "renamed": [],
        }

    alias_map = _reference_alias_map(cfg)
    # For VCFs whose name says another reference: same contigs, same reference.
    matcher = _contig_matcher(cfg, project_dir)
    same_memo: Dict[Tuple[str, str], bool] = {}

    def _same(a: str, b: str) -> bool:
        """Same reference under a different spelling of its name.

        Covers both a case variant (MTBC0_v1.1 vs mtbc0_v1.1) and the version
        truncation vsnp3 leaves in the alignment dir name (MTBC0_v1) — see
        _resolve_reference_name. Memoised: a 9,000-VCF set holds a handful of
        distinct names, and this is asked once or twice per VCF.
        """
        k = (a, b)
        if k not in same_memo:
            same_memo[k] = _same_reference(a, b, alias_map)
        return same_memo[k]

    def _project_key(by_ref: Dict[str, List[Path]]) -> Optional[str]:
        return _project_run_key(by_ref, project_reference, alias_map, matcher, same=_same)

    cache = _vcf_ref_cache_load(step2_dir)
    # Over the canonical set: the veto used to scan only *_zc.vcf(.gz), i.e. it
    # was blind to exactly the files staging copies regardless of selection —
    # so a VCF called against another reference could join every run without
    # ever being offered to the check that exists to catch it.
    entries = [step2_dir / e.filename for e in db_entries(step2_dir)]

    # FMDV mode: samples are mapped to their own lineage references, so a
    # project's database is mixed by design and a run is a per-reference
    # subset. VCFs the run will not see (excluded in Step 1 Results, or
    # unticked for the build) are not audited; step2_run removes exactly
    # these before vsnp3 is handed the set. Stock projects are audited whole.
    excluded_from_audit = 0
    if _project_mode(project_dir) == "fmdv":
        left_out = (set(_read_step1_exclusions(project_dir / "step2"))
                    | set(_read_step2_build_exclusions(project_dir / "step2")))
        kept = [e for e in entries if sample_of(e.name) not in left_out]
        excluded_from_audit = len(entries) - len(kept)
        entries = kept

    by_ref_cache: Dict[str, Dict[str, List[Path]]] = {}

    def alignment_refs(sample: str) -> Dict[str, List[Path]]:
        if sample not in by_ref_cache:
            sample_dir = step1_dir / sample
            by_ref_cache[sample] = (
                _sample_alignment_vcfs(sample_dir) if sample_dir.is_dir() else {}
            )
        return by_ref_cache[sample]

    # Keyed by canonical form so a spelling variant of one reference cannot
    # read as two — a veto whose offender list is empty is unfixable, which is
    # the whole failure this audit exists to end. The project's own spelling
    # wins when it is one of the variants.
    db_refs: Dict[str, str] = {}

    def _note_ref(ref: str) -> None:
        if _same(ref, project_reference):
            db_refs[_canonical_ref_key(project_reference)] = project_reference
            return
        resolved = _resolve_reference_name(ref, alias_map)
        k = _canonical_ref_key(resolved)
        if k not in db_refs:
            db_refs[k] = resolved

    unknown = 0
    wrong: List[Tuple[str, Path, str]] = []   # (sample, entry, its reference)

    def _resolve(entry: Path) -> Optional[Tuple[str, Path, List[int], str]]:
        sample = sample_of(entry.name)
        try:
            st = entry.stat()
        except OSError:
            return None
        sig = [st.st_size, st.st_mtime_ns]
        hit = cache.get(entry.name)
        if hit and hit.get("sig") == sig and isinstance(hit.get("ref"), str):
            ref = hit["ref"]
        else:
            ref = _db_copy_reference(entry, alignment_refs(sample), alias_map)
        return sample, entry, sig, ref

    # Every VCF's stat (and, on a cache miss, its Step 1 lookup) at once: a
    # warm audit is one stat per VCF, and 9,000 of them one after another was
    # most of the Step 2 pane's wait on shared storage.
    named = [r for r in fan_out(_resolve, entries) if r is not None]
    fresh = {e.name: {"sig": sig, "ref": ref} for _s, e, sig, ref in named}
    # Rewritten only when something changed: it is the size of the set, and a
    # warm audit changes nothing.
    if fresh != cache:
        _vcf_ref_cache_save(step2_dir, fresh)

    # The name is not the last word. A VCF named for another FASTA whose contigs
    # are exactly the project reference's was called against the same
    # coordinate system under another file name — the owl project's 3,204
    # samples called against 25-003495-001.fasta, a renamed copy of
    # owl_25-003495-001.fasta — so it is the project's reference, not a foreign
    # one. Only name mismatches are read, all at once, and each file's verdict
    # is cached, so a warm audit reads nothing it did not read before.
    def _misnamed(ref: str) -> bool:
        return bool(project_reference and ref and not _same(ref, project_reference))

    matcher.prefetch([(e, (sig[0], sig[1])) for _s, e, sig, ref in named if _misnamed(ref)])
    renamed: Dict[str, int] = {}
    fmdv_project = _project_mode(project_dir) == "fmdv"
    for sample, entry, sig, ref in named:
        if _misnamed(ref) and matcher.matches(entry, (sig[0], sig[1])):
            shown = _resolve_reference_name(ref, alias_map)
            # FMDV mode: a VCF whose recorded name is another library genome
            # but whose contigs are this reference's is a panel genome called
            # on this reference (bin/fmdv_panel_build.sh). Expected, not a
            # note: the page said "renamed copy" once per topotype genome.
            if not (fmdv_project and _fmdv_is_lib_reference(cfg, shown)):
                renamed[shown] = renamed.get(shown, 0) + 1
            ref = project_reference
        if ref:
            _note_ref(ref)
        else:
            unknown += 1
        if _misnamed(ref):
            wrong.append((sample, entry, ref))

    recoverable: List[Dict[str, Any]] = []
    removable: List[Dict[str, Any]] = []
    orphans: List[Dict[str, Any]] = []
    fan_out(alignment_refs, sorted({sample for sample, _e, _r in wrong}))
    for sample, entry, ref in wrong:
        by_ref = alignment_refs(sample)
        if not by_ref:
            # No Step 1 source at all: an imported or historical VCF. There is
            # no correct-reference run to swap in, and no sample directory to
            # re-run — the only lever is dropping it from the set.
            orphans.append({"sample": sample, "filename": entry.name, "reference": ref})
        elif _project_key(by_ref) is not None:
            recoverable.append({
                "sample": sample, "filename": entry.name, "reference": ref,
                "correct_reference": project_reference,
            })
        else:
            removable.append({
                "sample": sample, "filename": entry.name, "reference": ref,
                "references": sorted(r for r in by_ref if r),
            })
    key = lambda d: d["sample"]
    # Samples this project's reference cannot use, from the last Build plus
    # anything still sitting in the set. Deliberately NOT limited to what is
    # in the set: this is the "re-run or delete these" worklist, and it has to
    # survive the drop that takes their VCFs out.
    unusable = {d["sample"] for d in removable}
    recorded: List[str] = []
    ignored: set = set()
    try:
        rec = json.loads((step2_dir / _REF_SKIPPED_BASENAME).read_text(encoding="utf-8"))
        if (rec.get("logic") == _REF_SKIPPED_LOGIC
                and _same(rec.get("reference") or "", project_reference)):
            recorded = [str(x) for x in (rec.get("samples") or [])]
            ignored = {str(x) for x in (rec.get("ignored") or [])}
    except Exception:
        pass
    # Re-checked against the project as it stands NOW, because the record is a
    # claim that these samples still need a re-run and any of three things can
    # have made it false since it was written: the sample was removed from the
    # project, it was re-run against the right reference, or its runs are gone.
    # Only Build rewrote this file before, so a user who acted on the list then
    # pressed Re-check was shown the same stale names and had no way to clear
    # them.
    #
    # A run can also turn out to be against this reference under another file
    # name. Read those candidates' contigs together first, so a worklist of
    # thousands (all 3,204 owl samples, before they were recognised) is one
    # parallel pass rather than a serial read per sample.
    fan_out(alignment_refs, [n for n in recorded if n not in unusable])
    pending: List[Path] = []
    for name in recorded:
        by_ref = alignment_refs(name) if name not in unusable else {}
        if by_ref and not any(_same(k, project_reference) for k in by_ref):
            pending.extend(v for k, vcfs in by_ref.items() if k for v in vcfs)
    matcher.prefetch(pending)
    for name in recorded:
        if name in unusable:
            continue
        by_ref = alignment_refs(name)
        if not (step1_dir / name).is_dir() or not by_ref:
            continue
        if _project_key(by_ref) is not None:
            continue
        unusable.add(name)
    matcher.save()
    # A sample the user has dismissed stays dismissed, across Builds. Build
    # still refuses to put its VCF in the comparison set — that is a
    # correctness rule, not a preference — but it stops being reported as
    # outstanding work, because the user has decided it is not. The one thing
    # that overrides a dismissal is a VCF of that sample actually sitting in
    # the set: that blocks Step 2, so it must be visible whatever was decided.
    still_in_set = {d["sample"] for d in removable}
    unusable -= (ignored - still_in_set)
    # Persist the pruning so the file stops carrying names it no longer means.
    if recorded and sorted(unusable) != sorted(recorded):
        try:
            (step2_dir / _REF_SKIPPED_BASENAME).write_text(
                json.dumps({
                    "reference": project_reference,
                    "logic": _REF_SKIPPED_LOGIC,
                    "samples": sorted(unusable),
                    "ignored": sorted(ignored),
                    "written_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }),
                encoding="utf-8",
            )
        except OSError:
            pass
    return {
        "project_reference": project_reference,
        "db_references": sorted(db_refs.values()),
        # The comparison set is the thing that has to be single-reference. A
        # set holding one reference that is not the project's is still wrong,
        # so this is not just "more than one" — and with no project reference
        # set at all, more than one is all we can go on.
        "mixed": bool(wrong) or len(db_refs) > 1,
        "total": len(entries),
        "excluded_from_audit": excluded_from_audit,
        "unknown": unknown,
        "recoverable": sorted(recoverable, key=key),
        "removable": sorted(removable, key=key),
        "unusable": sorted(unusable),
        "ignored": sorted(ignored),
        "orphans": sorted(orphans, key=key),
        # VCFs whose header or run directory names another FASTA but whose
        # contigs are exactly the project reference's — counted as the project
        # reference, and listed so the page can say so instead of doing it
        # silently.
        "renamed": [{"reference": r, "count": n} for r, n in sorted(renamed.items())],
    }


@app.get("/api/projects/{project}/step2/reference_audit")
def step2_reference_audit(project: str):
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    return _step2_reference_audit(cfg, project_dir)


class ReferenceAuditFix(BaseModel):
    action: str                      # "recollect" | "drop"
    samples: List[str] = []


@app.post("/api/projects/{project}/step2/reference_audit/fix")
def step2_reference_audit_fix(project: str, payload: ReferenceAuditFix):
    """Repair the comparison set for the named samples.

    recollect — delete the stale wrong-reference copy and copy the sample's
                project-reference VCF in its place. Only touches vcf_database;
                every alignment_<ref>/ dir in step1 is left exactly as it is,
                so this is reversible by re-running Build.
    drop       — delete the wrong-reference copy and nothing else. For samples
                with no project-reference run, whose VCF cannot be replaced.

    Refuses any sample the audit does not currently list under the requested
    action, so a stale page cannot delete a VCF that is actually correct.
    """
    cfg = load_config()
    project_dir = _project_dir_for(cfg, project)
    if not project_dir.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    if payload.action == "forget":
        # Dismissing is a DECISION, so it is recorded rather than executed by
        # deleting the file: emptying the list only made the next Build write
        # the same names back, which is not what "I have decided I do not want
        # these" means. The names move to `ignored` and stay there.
        #
        # No VCF, sample or run is touched. Build still refuses to put these
        # samples in the comparison set — that is a correctness rule about
        # mixing references, not a preference — they simply stop being reported
        # as outstanding work.
        step2_dir = vcf_db_dir(project_dir / "step2")
        audit = _step2_reference_audit(cfg, project_dir)
        wanted = set(payload.samples) if payload.samples else set(audit["unusable"])
        wanted &= set(audit["unusable"])
        keep_ignored = set(audit.get("ignored") or []) | wanted
        try:
            (step2_dir / _REF_SKIPPED_BASENAME).write_text(
                json.dumps({
                    "reference": audit["project_reference"],
                    "logic": _REF_SKIPPED_LOGIC,
                    "samples": sorted(set(audit["unusable"]) - wanted),
                    "ignored": sorted(keep_ignored),
                    "written_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }),
                encoding="utf-8",
            )
        except OSError:
            pass
        return {"recollected": [], "dropped": [], "ignored": sorted(wanted), "skipped": [],
                "audit": _step2_reference_audit(cfg, project_dir)}
    if payload.action == "unforget":
        # Undo: put the dismissed samples back under consideration.
        step2_dir = vcf_db_dir(project_dir / "step2")
        audit = _step2_reference_audit(cfg, project_dir)
        restore = set(payload.samples) if payload.samples else set(audit.get("ignored") or [])
        remaining = set(audit.get("ignored") or []) - restore
        try:
            (step2_dir / _REF_SKIPPED_BASENAME).write_text(
                json.dumps({
                    "reference": audit["project_reference"],
                    "logic": _REF_SKIPPED_LOGIC,
                    "samples": sorted(set(audit["unusable"]) | (restore - remaining)),
                    "ignored": sorted(remaining),
                    "written_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }),
                encoding="utf-8",
            )
        except OSError:
            pass
        return {"recollected": [], "dropped": [], "skipped": [],
                "audit": _step2_reference_audit(cfg, project_dir)}
    if payload.action not in ("recollect", "drop"):
        raise HTTPException(
            status_code=400,
            detail="action must be 'recollect', 'drop', 'forget' or 'unforget'")
    audit = _step2_reference_audit(cfg, project_dir)
    if payload.action == "recollect":
        allowed = {d["sample"]: d for d in audit["recoverable"]}
    else:
        allowed = {d["sample"]: d for d in [*audit["removable"], *audit["orphans"]]}
    wanted = set(payload.samples) if payload.samples else set(allowed)
    step1_dir = project_dir / "step1"
    step2_dir = vcf_db_dir(project_dir / "step2")
    fix_aliases = _reference_alias_map(cfg)
    fix_matcher = _contig_matcher(cfg, project_dir)

    recollected, dropped, skipped = [], [], []
    for sample in sorted(wanted):
        info = allowed.get(sample)
        if info is None:
            skipped.append(sample)
            continue
        target = step2_dir / info["filename"]
        if payload.action == "drop":
            try:
                target.unlink()
                dropped.append(sample)
            except OSError as e:
                skipped.append(f"{sample} ({e})")
            continue
        by_ref = _sample_alignment_vcfs(step1_dir / sample)
        want = audit["project_reference"]
        # The same choice the audit made when it listed this sample as
        # recoverable, renamed-FASTA runs included.
        key = _project_run_key(by_ref, want, fix_aliases, fix_matcher)
        candidates = (by_ref.get(key) or []) if key is not None else []
        if not candidates:
            skipped.append(sample)
            continue
        source = sorted(candidates, key=lambda p: p.stat().st_mtime)[-1]
        patched = _find_patched_vcf(step1_dir / sample, sample, source)
        chosen = patched or source
        try:
            if target.exists() or target.is_symlink():
                target.unlink()
            shutil.copy2(chosen, step2_dir / _target_name_for_vcf(source, chosen))
            recollected.append(sample)
        except OSError as e:
            skipped.append(f"{sample} ({e})")
    # Record what was dropped for the wrong reference onto the durable
    # worklist. Build writes this file too, but the user can reach the drop
    # button before ever pressing Build — and then the list of samples still
    # needing a re-run would vanish along with the VCFs, which is the one thing
    # it exists to prevent. Orphans are deliberately left off it: they have no
    # Step 1 directory, so the VCF just deleted was all there was to act on.
    if payload.action == "drop":
        worklist = {d["sample"] for d in audit["removable"] if d["sample"] in set(dropped)}
        if worklist:
            path = step2_dir / _REF_SKIPPED_BASENAME
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
                if (rec.get("logic") == _REF_SKIPPED_LOGIC
                        and str(rec.get("reference") or "") == audit["project_reference"]):
                    worklist.update(str(x) for x in (rec.get("samples") or []))
            except Exception:
                pass
            try:
                path.write_text(
                    json.dumps({
                        "reference": audit["project_reference"],
                        "logic": _REF_SKIPPED_LOGIC,
                        "samples": sorted(worklist),
                        "written_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    }),
                    encoding="utf-8",
                )
            except OSError:
                pass
    # The stat signatures the audit caches are now wrong for everything we
    # touched; drop the cache rather than trying to patch it entry by entry.
    try:
        (step2_dir / _VCF_REF_CACHE_BASENAME).unlink()
    except OSError:
        pass
    return {
        "recollected": recollected, "dropped": dropped, "skipped": skipped,
        "audit": _step2_reference_audit(cfg, project_dir),
    }
