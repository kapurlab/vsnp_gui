"""What a project's VP1 analysis leaves out: taxa and alignment sites.

A vSNP3 Step 2 table is cleaned up through the reference's own spreadsheets —
``*_define_filter.xlsx`` for positions, ``*_remove_from_analysis.xlsx`` for
samples — and the next Step 2 run reads them. A VP1 tree run reads neither:
it is not a vSNP3 run, its rows span several lineage references and GenBank
records, and there is no one reference whose spreadsheets could speak for it.

So the VP1 analysis gets its own list, and it belongs to the PROJECT rather
than to a reference, because that is the scope of a VP1 tree run:

    <project>/vp1_exclusions.json
    {"version": 1,
     "taxa":  [{"name": "O-NA_ON854935.1", "why": "...", "when": "...", "who": "..."}],
     "sites": [{"site": "MG983720:3226",   "why": "...", "when": "...", "who": "..."}]}

A taxon is dropped before the alignment, so it leaves the tree and the tables
together (bin/fmdv_vp1_tree.py). A site is dropped from the tables' columns
(bin/fmdv_vp1_tables.py); it stays in the alignment, because removing a
column would change every distance in the tree, which is not what "this
position does not look good" asks for.

A site is written the way the table's header spells it: ``<contig>:<pos>`` on
the run's anchor reference, or ``nt<pos>`` / ``aa<k>`` for a column the anchor
has no position for (and for a run made before anchors). Both spellings are
matched exactly, so a list survives a rebuild that keeps the same anchor and
is simply not matched by one that does not — it is never applied to the wrong
place.

Nothing here writes outside the project folder, and the file is a plain JSON
document a user can read, keep in a note, or hand to someone else.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

FILENAME = "vp1_exclusions.json"
VERSION = 1
MAX_ENTRIES = 20000      # a guard, not a policy: VP1 is ~640 bases


def path_for(project_dir: Path) -> Path:
    return Path(project_dir) / FILENAME


def _blank() -> Dict[str, Any]:
    return {"version": VERSION, "taxa": [], "sites": []}


def read(project_dir: Path) -> Dict[str, Any]:
    """The project's list, or an empty one. Never raises: an unreadable or
    malformed file answers empty, and the caller says so rather than failing
    a page over it."""
    p = path_for(project_dir)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _blank()
    if not isinstance(data, dict):
        return _blank()
    out = _blank()
    for key in ("taxa", "sites"):
        items = data.get(key)
        if isinstance(items, list):
            out[key] = [e for e in items if isinstance(e, dict) and e.get(_field(key))]
    return out


def _field(key: str) -> str:
    return "name" if key == "taxa" else "site"


def names(project_dir: Path, key: str) -> List[str]:
    """Just the values, in file order: what the pipeline and the page need."""
    f = _field(key)
    return [str(e[f]) for e in read(project_dir).get(key, []) if e.get(f)]


def _write(project_dir: Path, data: Dict[str, Any]) -> Path:
    """Replace the file atomically, so a reader never sees half a list."""
    target = path_for(project_dir)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".vp1_exclusions-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
            fh.write("\n")
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def add(project_dir: Path, key: str, values: List[str], rationale: str,
        who: str) -> Dict[str, Any]:
    """Add values to one list, skipping those already on it.

    Answers the same shape the SNP table's own filter tools answer with
    (`added`, `skipped`, `filename`), so the table page handles both with one
    piece of code."""
    if key not in ("taxa", "sites"):
        raise ValueError(f"unknown list: {key}")
    field = _field(key)
    data = read(project_dir)
    have = {str(e[field]).strip() for e in data[key] if e.get(field)}
    added: List[str] = []
    skipped: List[str] = []
    when = time.strftime("%Y-%m-%dT%H:%M:%S")
    for raw in values:
        v = str(raw or "").strip()
        if not v:
            continue
        if v in have or v in added:
            skipped.append(v)
            continue
        added.append(v)
    if len(data[key]) + len(added) > MAX_ENTRIES:
        raise ValueError(f"that would put more than {MAX_ENTRIES} entries on the {key} list")
    for v in added:
        data[key].append({field: v, "why": rationale.strip(), "when": when, "who": who})
    if added:
        data["version"] = VERSION
        _write(project_dir, data)
    return {"added": added, "skipped": skipped, "filename": FILENAME,
            "total": len(data[key])}


def remove(project_dir: Path, key: str, values: List[str]) -> Dict[str, Any]:
    """Take values off a list again — the way back, which a cleanup tool
    without one is a trap."""
    if key not in ("taxa", "sites"):
        raise ValueError(f"unknown list: {key}")
    field = _field(key)
    data = read(project_dir)
    drop = {str(v).strip() for v in values if str(v or "").strip()}
    kept = [e for e in data[key] if str(e.get(field, "")).strip() not in drop]
    removed = len(data[key]) - len(kept)
    data[key] = kept
    if removed:
        _write(project_dir, data)
    return {"removed": removed, "filename": FILENAME, "total": len(kept)}


def summary(project_dir: Path) -> Tuple[List[str], List[str]]:
    """(taxa, sites) currently left out."""
    data = read(project_dir)
    return ([str(e["name"]) for e in data["taxa"] if e.get("name")],
            [str(e["site"]) for e in data["sites"] if e.get("site")])
