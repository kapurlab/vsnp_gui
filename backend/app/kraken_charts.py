"""Which Kraken database made each Krona chart of a sample.

A sample's Kraken folder (<project>/kraken/<sample>/) gains one Krona chart per
run. The pipeline names it <sample>_<YYYY-MM-DD_HH-MM-SS>_krona.html: the time
of the run, never the database. A sample run against two databases therefore
holds two charts that look alike, and the database is found from what the runs
left behind, most certain first:

1. ``.provenance/krona_databases.json``, written by vSNP when a run it started
   ends. It names the charts that run added. Certain.
2. The run-command logs: vSNP's own (``vsnp_gui_kraken_run_cmd.txt``, written as
   a run starts) and the Kraken app's (``kraken_id_parse_gui_run_cmd.txt``).
   Each block gives the time a run started and its ``-k`` database. A run makes
   one chart, after it starts, so a chart is credited to a run only when it is
   the ONE chart between that run's start and the next run's start. Two charts
   in that span mean a run that left no record, and then neither is credited.
3. ``kraken/kraken_log.txt`` ("DB used: <path>"). Every run replaces it, so it
   can only belong to the newest chart, and only when it was written while that
   chart's run was going: after the chart's time stamp and before the chart
   file itself (the pipeline writes the log, then the chart). So that the
   next run does not take it away, vSNP writes such a database into the record
   as a run starts (``keep_known``).

A chart none of these explains has ``database: None``. A wrong database on a
chart is worse than none: a reader would trust it.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

VSNP_RUN_LOG = "vsnp_gui_kraken_run_cmd.txt"
KRAKEN_APP_RUN_LOG = "kraken_id_parse_gui_run_cmd.txt"
RECORD = "krona_databases.json"

_STAMP = re.compile(r"_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_krona\.html$")
_RUN_AT = re.compile(r"^#\s*run at:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_DB_USED = re.compile(r"DB used:\s*(\S.*?)\s*$", re.M)


def database_name(path: Optional[str]) -> Optional[str]:
    """The name a database is known by: its folder's name, as the Kraken2
    database list and the Kraken report both show it."""
    p = str(path or "").strip().rstrip("/")
    return (Path(p).name or None) if p else None


def chart_relpaths(run_dir: Path) -> Set[str]:
    """Every Krona chart under a sample's Kraken folder, relative to it."""
    out: Set[str] = set()
    try:
        for p in run_dir.rglob("*_krona.html"):
            if p.is_file():
                out.add(p.relative_to(run_dir).as_posix())
    except OSError:
        pass
    return out


def _stamp(name: str) -> Optional[datetime]:
    m = _STAMP.search(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d_%H-%M-%S")
    except ValueError:
        return None


def _db_from_command(line: str) -> Optional[str]:
    try:
        words = shlex.split(line)
    except ValueError:
        words = line.split()
    for i, w in enumerate(words):
        if w in ("-k", "--kraken_db") and i + 1 < len(words):
            return words[i + 1]
        if w.startswith("--kraken_db="):
            return w.split("=", 1)[1]
    return None


def run_starts(run_dir: Path) -> List[Tuple[datetime, Optional[str]]]:
    """(start time, database path) for every run either app logged, oldest first.

    Times are the wall clock of the machine that ran it, without the offset,
    which is how the pipeline stamps its charts."""
    out: List[Tuple[datetime, Optional[str]]] = []
    for fname in (VSNP_RUN_LOG, KRAKEN_APP_RUN_LOG):
        try:
            text = (run_dir / ".provenance" / fname).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        when: Optional[datetime] = None
        for raw in text.splitlines():
            line = raw.strip()
            m = _RUN_AT.match(line)
            if m:
                try:
                    when = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    when = None
                continue
            if not line or line.startswith("#"):
                continue
            if when is not None:
                out.append((when, _db_from_command(line)))
                when = None
    return sorted(out, key=lambda r: r[0])


def _read_record(run_dir: Path) -> Dict[str, Dict]:
    try:
        data = json.loads((run_dir / ".provenance" / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def log_run_start(run_dir: Path, project: str, sample: str, label: str, command: str) -> None:
    """Append this run's block to vSNP's Kraken run-command log, in the layout
    the Kraken app uses for its own, so one reader takes both."""
    now = datetime.now().astimezone()
    block = (
        "# " + "=" * 64 + "\n"
        "# vsnp_gui - Kraken run command\n"
        f"# run at:      {now.strftime('%Y-%m-%d %H:%M:%S %z')}\n"
        f"# job:         {project}/{sample} — {label}\n"
        f"# working dir: {run_dir}\n"
        "# " + "-" * 64 + "\n"
        "# Command executed (copy/paste to reproduce):\n"
        f"{command}\n\n"
    )
    prov = run_dir / ".provenance"
    prov.mkdir(parents=True, exist_ok=True)
    with open(prov / VSNP_RUN_LOG, "a", encoding="utf-8") as fh:
        fh.write(block)


def record_new_charts(run_dir: Path, before: Iterable[str], kraken_db: str,
                      mode: str = "", taxon: str = "") -> List[str]:
    """Name the database of the charts a run added (those not in ``before``).

    Called when a run ends. Returns the charts it recorded."""
    new = sorted(chart_relpaths(run_dir) - set(before))
    if not new:
        return []
    data = _read_record(run_dir)
    for rel in new:
        data[rel] = {
            "database": database_name(kraken_db),
            "database_path": kraken_db,
            "mode": mode,
            "taxon": taxon,
        }
    _write_record(run_dir, data)
    return new


def keep_known(run_dir: Path) -> List[str]:
    """Write down the databases that are known now only from what a new run is
    about to replace, so its charts keep them.

    Called as a run starts. The kraken log names the newest chart until the
    next run writes its own; a chart credited that way would lose its database
    the moment another database is run. Returns the charts it wrote down."""
    found = [c for c in charts(run_dir) if c["basis"] in ("run log", "kraken log")]
    if not found:
        return []
    data = _read_record(run_dir)
    for c in found:
        data.setdefault(c["relpath"], {
            "database": c["database"],
            "database_path": c["database_path"],
            "basis": c["basis"],
        })
    _write_record(run_dir, data)
    return [c["relpath"] for c in found]


def _write_record(run_dir: Path, data: Dict[str, Dict]) -> None:
    prov = run_dir / ".provenance"
    prov.mkdir(parents=True, exist_ok=True)
    tmp = prov / f".{RECORD}.tmp"
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, prov / RECORD)


def charts(run_dir: Path) -> List[Dict]:
    """Every Krona chart of a sample, newest first, each with its database.

    ``basis`` says how the database is known: "recorded", "run log",
    "kraken log", or None when it is not."""
    rows: List[Dict] = []
    for rel in chart_relpaths(run_dir):
        p = run_dir / rel
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        rows.append({"relpath": rel, "name": p.name, "stamp": _stamp(p.name), "mtime": mtime,
                     "database": None, "database_path": None, "basis": None})

    def when(r: Dict) -> float:
        return time.mktime(r["stamp"].timetuple()) if r["stamp"] else r["mtime"]

    rows.sort(key=when)

    # 1. vSNP's own record of what each run it started made.
    record = _read_record(run_dir)
    for r in rows:
        rec = record.get(r["relpath"])
        if isinstance(rec, dict) and (rec.get("database_path") or rec.get("database")):
            r["database_path"] = rec.get("database_path") or None
            r["database"] = rec.get("database") or database_name(rec.get("database_path"))
            # A database written down by keep_known keeps the basis it was found on.
            r["basis"] = rec.get("basis") or "recorded"

    # 2. The run-command logs: credit the one chart a run's span holds.
    starts = run_starts(run_dir)
    for i, (t0, db) in enumerate(starts):
        t1 = starts[i + 1][0] if i + 1 < len(starts) else None
        inside = [r for r in rows
                  if r["stamp"] is not None and r["stamp"] >= t0 and (t1 is None or r["stamp"] < t1)]
        if len(inside) == 1 and inside[0]["basis"] is None and db:
            inside[0]["database_path"] = db
            inside[0]["database"] = database_name(db)
            inside[0]["basis"] = "run log"

    # 3. The newest run's kraken log, for the newest chart only.
    if rows and rows[-1]["basis"] is None and rows[-1]["stamp"] is not None:
        newest = rows[-1]
        log = run_dir / "kraken" / "kraken_log.txt"
        try:
            log_mtime = log.stat().st_mtime
            m = _DB_USED.findall(log.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            m, log_mtime = [], 0.0
        if m and when(newest) <= log_mtime <= newest["mtime"] + 1.0:
            newest["database_path"] = m[-1]
            newest["database"] = database_name(m[-1])
            newest["basis"] = "kraken log"

    out = []
    for r in reversed(rows):
        out.append({
            "relpath": r["relpath"],
            "name": r["name"],
            "run_at": r["stamp"].strftime("%Y-%m-%d %H:%M") if r["stamp"] else
                      datetime.fromtimestamp(r["mtime"]).strftime("%Y-%m-%d %H:%M"),
            "database": r["database"],
            "database_path": r["database_path"],
            "basis": r["basis"],
        })
    return out
