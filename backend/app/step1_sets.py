"""Step 1 results kept per reference choice, so one choice does not erase another.

In FMDV mode the reference is not a project-wide setting but a *scope*: Auto
(the closest lineage genome in the library, chosen per sample), a serotype, a
topotype, or one pinned genome. Change the scope and every sample has to be
aligned again, because the answers are answers about a different reference.
Until this module, that meant one of two bad things: Run skipped every finished
sample (nothing happened), or Force re-run deleted the first set of results to
make the second (nothing was left to compare).

A **reference-choice set** is the whole of a Step 1 run's output for one scope.
The set being looked at is the live one: it sits in the sample folders exactly
where vsnp3 wrote it, so every reader in the program — status, QC, IGV, Step 2
collection, the report scripts — works as it always has and knows nothing about
sets. The other sets wait in ``<project>/.step1_sets/<key>/<sample>/``, outside
step1/ so that no walk of a sample folder can reach them, and switching is a
rename of the finished files in and out, not a re-run.

What moves with a set is only what a Step 1 run wrote (the alignment folders,
the stats workbook, the FMDV consensus/VP1/typing files, the per-sample report,
the log and the provenance record). The reads themselves, and anything saying
what the sample IS rather than how it ran, stay in the sample folder and are
shared by every set — the list of samples never changes when the set does.

Ordinary vSNP projects have no sets: nothing here is called unless the project
is in FMDV mode, and a project that has only ever used one scope has exactly
the layout it had before (its live set, no ``.step1_sets`` folder at all).
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SETS_DIRNAME = ".step1_sets"
LIVE_BASENAME = "live.json"
SET_META_BASENAME = "set.json"

# Everything a Step 1 run writes into a sample folder. An include list, not an
# exclude list: a file nobody has thought about stays with the sample, where it
# is merely shared between sets, instead of being moved away from readers that
# expect it.
RESULT_DIR_GLOBS = (
    "alignment_*",      # the alignment itself (the dir name IS the reference)
    "alignment",        # a vSNP2-era run
    "unmapped_reads",
    "sourmash",
    "fmdv_choose",      # the chooser's working files
    "fmdv_clip",        # primer clipping
    "fmdv_vp1_reads",   # VP1 built from the reads
    ".provenance",      # exit_code, started_at, read_type: this run's
    "_provenance",
    "vcf_edits",        # an edit belongs to the VCF it was made against
)
RESULT_FILE_GLOBS = (
    "*_stats.xlsx",
    "*_consensus.fasta",
    "*_VP1.fasta",
    "fmdv_reference.json",
    "fmdv_consensus.json",
    "fmdv_vp1_type.json",
    "fmdv_clip.json",
    "run_step1.log",
    "*_run_log.txt",        # vsnp3's own log for this run
    "*_clipped.fastq.gz",   # reads clipped against THIS run's reference
    "run_metadata.json",
    "*_report.html",
    "*_report.pdf",
)

# Written for the run as a whole, at the project root, and rewritten by every
# run: the report of the choice that made it, so it travels with that choice.
PROJECT_RESULT_FILES = ("FMDV_run_report.html", "FMDV_run_report.pdf")
PROJECT_SUBDIR = "_project"

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(token: str) -> str:
    return _SAFE_RE.sub("-", (token or "").strip()).strip("-") or "set"


def key_for_scope(scope: Optional[str]) -> str:
    """The folder name a scope's set is kept under. "FMDV" (Auto) is "auto"."""
    s = (scope or "FMDV").strip()
    if not s or s.upper() == "FMDV":
        return "auto"
    if s.startswith("genome:"):
        return "genome-" + _safe(s[len("genome:"):])
    return _safe(s.replace("/", "-"))


def label_for_scope(scope: Optional[str]) -> str:
    """What the dropdown says. The scope string itself is a token, not words."""
    s = (scope or "FMDV").strip()
    if not s or s.upper() == "FMDV":
        return "Auto (any serotype)"
    if s.startswith("genome:"):
        return f"Genome {s[len('genome:'):]}"
    if "/" in s:
        sero, lin = s.split("/", 1)
        return f"Serotype {sero}, topotype {lin}"
    return f"Serotype {s}"


def sets_root(project_dir: Path) -> Path:
    return project_dir / SETS_DIRNAME


def _project_scope(project_dir: Path) -> str:
    try:
        return str(json.loads((project_dir / "project.json").read_text())
                   .get("fmdv_scope", "") or "").strip() or "FMDV"
    except (OSError, ValueError, AttributeError):
        return "FMDV"


def live_state(project_dir: Path) -> Dict[str, str]:
    """Which reference choice the results in the sample folders belong to.

    Recorded in .step1_sets/live.json once a project has more than one set. A
    project that has never switched has no file, and the answer is simply the
    scope it last ran — which is what project.json has carried all along.
    """
    path = sets_root(project_dir) / LIVE_BASENAME
    try:
        rec = json.loads(path.read_text())
        scope = str(rec.get("scope") or "").strip() or "FMDV"
        key = str(rec.get("key") or "").strip() or key_for_scope(scope)
        return {"key": key, "scope": scope}
    except (OSError, ValueError, AttributeError):
        scope = _project_scope(project_dir)
        return {"key": key_for_scope(scope), "scope": scope}


def write_live(project_dir: Path, key: str, scope: str) -> None:
    root = sets_root(project_dir)
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / (LIVE_BASENAME + ".tmp")
    tmp.write_text(json.dumps({"key": key, "scope": scope,
                               "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=2))
    os.replace(tmp, root / LIVE_BASENAME)


def pin_live(project_dir: Path) -> Dict[str, str]:
    """Write down which choice the results on disk belong to, if nobody has.

    Until a project has switched sets there is no live.json, and the answer is
    taken from project.json's scope — which the Step 1 picker rewrites the
    moment the user changes it, BEFORE anything is run. Without this the
    results of the choice they are leaving would be labelled with the choice
    they are moving to, and the next Run would delete them as its own. So the
    scope picker pins the truth first: it is called with the project as it
    still is.
    """
    state = live_state(project_dir)
    if not (sets_root(project_dir) / LIVE_BASENAME).is_file():
        write_live(project_dir, state["key"], state["scope"])
    return state


def _is_result(entry: os.DirEntry) -> bool:
    globs = RESULT_DIR_GLOBS if entry.is_dir() else RESULT_FILE_GLOBS
    return any(fnmatch.fnmatchcase(entry.name, g) for g in globs)


def result_entries(sample_dir: Path) -> List[Path]:
    """The paths in one sample folder that belong to the run, not the sample."""
    out: List[Path] = []
    try:
        with os.scandir(sample_dir) as it:
            for entry in it:
                if _is_result(entry):
                    out.append(Path(entry.path))
    except OSError:
        return []
    return sorted(out)


def _move(src: Path, dst: Path) -> None:
    """Move one file or folder, replacing whatever is at dst."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst, ignore_errors=True)
        else:
            try:
                dst.unlink()
            except OSError:
                pass
    try:
        os.replace(src, dst)
    except OSError:
        # Another filesystem (a project whose sets live on a different mount).
        shutil.move(str(src), str(dst))


def _sample_dirs(step1_dir: Path) -> List[Path]:
    try:
        return sorted(p for p in step1_dir.iterdir()
                      if p.is_dir() and not p.name.startswith(("_", ".")))
    except OSError:
        return []


def has_results(sample_dir: Path) -> bool:
    """Whether this folder holds a Step 1 run (not merely reads)."""
    try:
        with os.scandir(sample_dir) as it:
            for entry in it:
                if entry.is_dir() and fnmatch.fnmatchcase(entry.name, "alignment*"):
                    return True
                if not entry.is_dir() and fnmatch.fnmatchcase(entry.name, "*_stats.xlsx"):
                    return True
                if not entry.is_dir() and entry.name == "fmdv_reference.json":
                    return True
    except OSError:
        return False
    return False


def stash_live(project_dir: Path, step1_dir: Path,
               key: Optional[str] = None, scope: Optional[str] = None) -> int:
    """Put the live results away under their own key. Returns samples stashed."""
    state = live_state(project_dir)
    key = key or state["key"]
    scope = scope or state["scope"]
    dest_root = sets_root(project_dir) / key
    dest_root.mkdir(parents=True, exist_ok=True)
    n = 0
    for sample_dir in _sample_dirs(step1_dir):
        entries = result_entries(sample_dir)
        if not entries:
            continue
        for src in entries:
            _move(src, dest_root / sample_dir.name / src.name)
        n += 1
    for name in PROJECT_RESULT_FILES:
        src = project_dir / name
        if src.is_file():
            _move(src, dest_root / PROJECT_SUBDIR / name)
    (dest_root / SET_META_BASENAME).write_text(json.dumps({
        "key": key, "scope": scope, "label": label_for_scope(scope),
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }, indent=2))
    return n


def restore(project_dir: Path, step1_dir: Path, key: str) -> int:
    """Bring a stashed set back into the sample folders. Returns samples restored.

    A sample that is no longer in step1 (its folder was removed) keeps its
    results where they are: they are not thrown away, and they come back if the
    sample does.
    """
    src_root = sets_root(project_dir) / key
    if not src_root.is_dir():
        return 0
    n = 0
    proj_src = src_root / PROJECT_SUBDIR
    if proj_src.is_dir():
        for src in sorted(proj_src.iterdir()):
            _move(src, project_dir / src.name)
    for sample_src in sorted(p for p in src_root.iterdir()
                             if p.is_dir() and p.name != PROJECT_SUBDIR):
        sample_dir = step1_dir / sample_src.name
        if not sample_dir.is_dir():
            continue
        for src in sorted(sample_src.iterdir()):
            _move(src, sample_dir / src.name)
        n += 1
        try:
            if not any(sample_src.iterdir()):
                sample_src.rmdir()
        except OSError:
            pass
    return n


def switch(project_dir: Path, step1_dir: Path, key: str, scope: str) -> Dict[str, Any]:
    """Make `key` the live set: the current one is stashed, this one restored.

    Switching to a set that does not exist yet leaves the sample folders empty
    of results, which is the truth — that reference choice has not been run.
    """
    state = live_state(project_dir)
    if state["key"] == key:
        write_live(project_dir, key, scope or state["scope"])
        return {"key": key, "scope": scope or state["scope"], "stashed": 0, "restored": 0}
    stashed = stash_live(project_dir, step1_dir)
    restored = restore(project_dir, step1_dir, key)
    write_live(project_dir, key, scope)
    # The set now live keeps its folder (and its set.json) so that its scope is
    # remembered even while it holds nothing.
    dest = sets_root(project_dir) / key
    dest.mkdir(parents=True, exist_ok=True)
    (dest / SET_META_BASENAME).write_text(json.dumps({
        "key": key, "scope": scope, "label": label_for_scope(scope),
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }, indent=2))
    return {"key": key, "scope": scope, "stashed": stashed, "restored": restored}


def ensure_scope_live(project_dir: Path, step1_dir: Path, scope: str) -> Dict[str, Any]:
    """Called before a Step 1 run: make the results on disk belong to `scope`.

    This is what keeps a re-run under a new reference choice from destroying
    the old one. The batch's own per-sample cleanup then deletes only what is
    in front of it, which by this point is that scope's own earlier run.
    """
    key = key_for_scope(scope)
    state = live_state(project_dir)
    if state["key"] == key:
        write_live(project_dir, key, scope)
        return {"key": key, "scope": scope, "switched": False, "stashed": 0, "restored": 0}
    out = switch(project_dir, step1_dir, key, scope)
    out["switched"] = True
    return out


def _newest(paths: List[Path]) -> float:
    newest = 0.0
    for p in paths:
        try:
            newest = max(newest, p.stat().st_mtime)
        except OSError:
            continue
    return newest


def list_sets(project_dir: Path, step1_dir: Path) -> Dict[str, Any]:
    """Every reference choice this project holds results for, newest first.

    The live one is read from the sample folders; the rest from their stash.
    A set with no samples left is still listed while its folder is there, so a
    choice that is being run right now does not vanish from the list.

    This is asked on every project switch, so it costs nothing per sample: the
    live set's samples come from the listing every other panel of that switch
    shares (app.step1_index), not from a walk of its own. A stashed set costs
    one listing and one mtime, whatever it holds. On shared storage a question
    asked per sample is a round trip per sample — the thing this program is
    measured on (backend/perf).
    """
    state = live_state(project_dir)
    rows: Dict[str, Dict[str, Any]] = {}

    n_live, when_live = 0, 0.0
    try:
        from app import step1_index
        lst = step1_index.listing(step1_dir)
        fx = step1_index.facts(step1_dir, lst)
        mtimes = lst.mtimes()
        for sample in lst.samples:
            if getattr(sample, "hidden", False):
                continue
            f = fx.get(sample.name) or {}
            if not (f.get("stats") or "fmdv_reference.json" in (f.get("json") or [])):
                continue
            n_live += 1
            mt = mtimes.get(sample.name)
            if mt:
                when_live = max(when_live, mt / 1e9)
    except Exception:
        # No index (a unit test, or a folder it cannot write beside): ask the
        # disk directly. Same answer, one listing per sample.
        live_samples = [d for d in _sample_dirs(step1_dir) if has_results(d)]
        n_live, when_live = len(live_samples), _newest(live_samples)

    rows[state["key"]] = {
        "key": state["key"], "scope": state["scope"],
        "label": label_for_scope(state["scope"]),
        "samples": n_live, "live": True, "when": when_live,
    }

    root = sets_root(project_dir)
    if root.is_dir():
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            if d.name == state["key"]:
                continue
            try:
                meta = json.loads((d / SET_META_BASENAME).read_text())
            except (OSError, ValueError):
                meta = {}
            scope = str(meta.get("scope") or "").strip() or d.name
            try:
                n = sum(1 for e in os.scandir(d)
                        if e.is_dir() and e.name != PROJECT_SUBDIR)
            except OSError:
                n = 0
            rows[d.name] = {
                "key": d.name, "scope": scope, "label": label_for_scope(scope),
                "samples": n, "live": False, "when": _newest([d]),
            }

    out = sorted(rows.values(), key=lambda r: (not r["live"], -(r["when"] or 0)))
    return {"live": state["key"], "live_scope": state["scope"], "sets": out}


def delete_set(project_dir: Path, key: str) -> bool:
    """Throw away a stashed set. The live set is never deletable from here."""
    state = live_state(project_dir)
    if key == state["key"]:
        return False
    target = sets_root(project_dir) / key
    if not target.is_dir():
        return False
    shutil.rmtree(target, ignore_errors=True)
    return True
