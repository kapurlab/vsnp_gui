"""Groups a project defines on its VP1 analysis, each by one defining SNP.

A defining SNP is what sets vSNP apart: a position and the base there name a
group, and from then on every run writes that group its own table, of the
samples that carry it (Tod, 2026-12-23: "adding a defining SNP is one of the
things of vSNP that sets it apart from everything else"). On a vSNP3 genome
comparison the definition lives in the reference's defining-SNP workbook. A
VP1 tree run has no one reference to put it in — its rows span several lineage
genomes and GenBank records — so, like the project's exclusion list, the
definition belongs to the PROJECT:

    <project>/vp1_groups.json
    {"version": 1,
     "groups": [{"name": "O-NA-2023", "site": "MG983720:3395", "state": "C",
                 "why": "...", "when": "...", "who": "..."}]}

bin/fmdv_vp1_tables.py reads it and, for each group, writes
``VP1_<name>_sorted_table_<level>.xlsx`` and
``VP1_<name>_cascade_table_<level>.xlsx`` beside the run's own tables: the
rows carrying that base at that site, and the sites that vary WITHIN them.
A big lineage splits into the subgroups a reader asked the data for, and the
split is a written rule anyone can check, not a clade somebody clicked once.

The site is spelled as the table's header spells it (`<contig>:<pos>`, or
`<contig>:aa<residue>` on an amino-acid table), so a group means the same
thing to a reader of the file as it does to the run. A rebuild whose anchor
moved simply does not match it, and says so, rather than grouping on the
wrong place.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

FILENAME = "vp1_groups.json"
VERSION = 1
MAX_GROUPS = 200
# A group's name goes into a file name and into a sheet name, so it is kept to
# what both take everywhere: no spaces, no separators, nothing exotic.
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def path_for(project_dir: Path) -> Path:
    return Path(project_dir) / FILENAME


def _blank() -> Dict[str, Any]:
    return {"version": VERSION, "groups": []}


def read(project_dir: Path) -> Dict[str, Any]:
    """The project's groups, or an empty list. Never raises: an unreadable or
    malformed file answers empty and the caller says so."""
    try:
        data = json.loads(path_for(project_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _blank()
    if not isinstance(data, dict):
        return _blank()
    out = _blank()
    items = data.get("groups")
    if isinstance(items, list):
        out["groups"] = [g for g in items if isinstance(g, dict)
                         and g.get("name") and g.get("site") and g.get("state")]
    return out


def groups(project_dir: Path) -> List[Dict[str, Any]]:
    return read(project_dir)["groups"]


def defining(project_dir: Path) -> Dict[str, str]:
    """site -> group name, for the table page: a header that already defines a
    group is marked, and cannot be made to define a second one."""
    return {str(g["site"]): str(g["name"]) for g in groups(project_dir)}


def _write(project_dir: Path, data: Dict[str, Any]) -> Path:
    target = path_for(project_dir)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".vp1_groups-", suffix=".json")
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


def add(project_dir: Path, name: str, site: str, state: str,
        rationale: str, who: str) -> Dict[str, Any]:
    """Define a group. One position defines one group, as in vSNP3."""
    name = str(name or "").strip()
    site = str(site or "").strip()
    state = str(state or "").strip().upper()
    if not NAME_RE.match(name):
        raise ValueError("A group name is 1 to 40 characters: letters, digits, "
                         ". _ or -, starting with a letter or digit.")
    if not site:
        raise ValueError("No position was picked.")
    if len(state) != 1 or not state.isalpha():
        raise ValueError("A defining SNP is one base (or one amino acid).")
    data = read(project_dir)
    for g in data["groups"]:
        if str(g["name"]).lower() == name.lower():
            raise ValueError(f"This project already has a group named {g['name']}.")
        if str(g["site"]) == site:
            raise ValueError(f"{site} already defines {g['name']}; "
                             "a position defines one group.")
    if len(data["groups"]) >= MAX_GROUPS:
        raise ValueError(f"A project holds at most {MAX_GROUPS} VP1 groups.")
    data["groups"].append({"name": name, "site": site, "state": state,
                           "why": str(rationale or "").strip(),
                           "when": time.strftime("%Y-%m-%dT%H:%M:%S"), "who": who})
    data["version"] = VERSION
    _write(project_dir, data)
    return {"group": name, "site": site, "state": state,
            "filename": FILENAME, "total": len(data["groups"])}


def remove(project_dir: Path, names: List[str]) -> Dict[str, Any]:
    """Undefine groups again: the way back from a definition made in error."""
    drop = {str(n).strip().lower() for n in names if str(n or "").strip()}
    data = read(project_dir)
    kept = [g for g in data["groups"] if str(g["name"]).lower() not in drop]
    removed = len(data["groups"]) - len(kept)
    data["groups"] = kept
    if removed:
        _write(project_dir, data)
    return {"removed": removed, "filename": FILENAME, "total": len(kept)}
