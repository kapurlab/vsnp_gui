#!/usr/bin/env python3
"""Call a sample's RVFV M/Gn lineage from its Gn marker slice.

One question per sample: which broad lineage of the Grobbelaar A to O scheme
does the M segment support, or is the sample unresolved. Within-lineage
outbreak relationships and reassortment are separate analyses and this script
does not attempt them.

The sample's 490-nt Gn slice (bin/rvfv_consensus.py) is searched with blastn
against the versioned Gn panel (bin/rvfv_reflib.py panel), and the answer is
the lineage of the best hit only when nothing contradicts it:

  1. The slice must have at least --min-called percent of the marker called.
     Below that the sample is untyped: the published pilot showed that the
     location of missing sequence, not only its amount, changes the answer.
  2. Every hit that ties the best hit's bitscore must carry the same lineage.
     A cross-lineage tie is reported as unresolved, never broken: ties were
     the dominant failure mode on truncated input, and a tie-break would turn
     a visible no-call into an invisible wrong call.
  3. The best hit must be at least --min-identity percent identical. The floor
     is there so a lineage absent from the panel cannot be assigned to its
     nearest neighbour.

The thresholds are this scheme's own. They are deliberately not the FMDV VP1
figures: VP1 typing reads a sublineage off 9,000 records across serotypes that
differ by 30 percent, and the two problems do not share a scale.

Reported either way: the call or the reason there is none, the best and the
runner-up from another lineage with the bitscore margin between them, identity,
aligned span, callable bases, how many panel-variable sites the slice actually
covers, and the panel version and digest. That is what the benchmark scores and
what a reviewer needs to disagree with a call.

Writes <sample_dir>/rvfv_gn_type.json. Nothing else is changed, and a sample is
never failed because typing could not run.

Needs blastn and makeblastdb on PATH (BLAST+).
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fmdv_vp1_type as vp1                              # noqa: E402  (BLAST machinery reused)
import rvfv_reflib as reflib                             # noqa: E402

MIN_CALLED = 80.0        # percent of the 490-nt marker called before a call is attempted
MIN_IDENTITY = 90.0      # below this the best hit names no lineage
TOP_N = 20               # hits kept in the report


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def ensure_db(lib: Path, makeblastdb: str) -> Path:
    """A BLAST database of the Gn panel, rebuilt when the panel is newer.

    fmdv_vp1_type._build_db does the work: it locks, builds in a folder of its
    own and moves the marker in last, so several samples typing at once cannot
    read a half-written database. When the library cannot be written the
    database goes to this account's own cache, as it does there."""
    panel = lib / "panels" / "gn.fasta"
    if not panel.is_file():
        raise FileNotFoundError(f"no Gn panel at {panel} (run rvfv_reflib.py panel)")
    try:
        return vp1._build_db([panel], lib / "panels" / "_typing", "gn_panel", makeblastdb)
    except OSError as exc:
        own = vp1._user_typing_dir(lib) / "rvfv"
        _err(f"gn_type: the library's typing database cannot be written ({exc.strerror or exc}); using {own}")
        own.mkdir(parents=True, exist_ok=True)
        return vp1._build_db([panel], own, "gn_panel", makeblastdb)


def panel_sequences(lib: Path) -> Dict[str, str]:
    return dict(reflib.read_fasta_text((lib / "panels" / "gn.fasta").read_text()))


def panel_meta(lib: Path) -> Tuple[Dict[str, Dict[str, str]], Dict]:
    """(manifest row by panel name, panel version document)."""
    rows = {r["name"]: r for r in reflib.read_manifest(lib)}
    version_file = lib / "panels" / "gn.json"
    version = json.loads(version_file.read_text()) if version_file.is_file() else {}
    return rows, version


def variable_columns(seqs: Sequence[str]) -> List[int]:
    """0-based columns where the panel is not unanimous. The panel members are
    the same marker interval with no internal gaps, so they are column-aligned
    with each other and with a reference-anchored slice."""
    if not seqs:
        return []
    width = min(len(s) for s in seqs)
    out = []
    for i in range(width):
        bases = {s[i] for s in seqs if s[i] in "ACGT"}
        if len(bases) > 1:
            out.append(i)
    return out


def informative_sites(query: str, columns: Sequence[int]) -> int:
    """How many panel-variable sites the slice actually carries a base at.
    A slice can be 80 percent called and still miss the sites that separate
    two lineages, which is the failure the pilot's half-length queries showed."""
    return sum(1 for i in columns if i < len(query) and query[i] in "ACGT")


def describe(name: str, rows: Dict[str, Dict[str, str]]) -> Dict[str, str]:
    r = rows.get(name, {})
    return {"name": name,
            "accession": r.get("accession") or reflib.accession_of_name(name),
            "lineage": r.get("lineage") or reflib.lineage_of_name(name),
            "isolate": r.get("isolate", ""), "country": r.get("country", ""),
            "year": r.get("year", ""), "source": r.get("source", ""),
            "label_source": r.get("label_source", "")}


def call_lineage(hits: Sequence[Dict], rows: Dict[str, Dict[str, str]], called_percent: Optional[float],
                 min_called: float = MIN_CALLED, min_identity: float = MIN_IDENTITY) -> Dict:
    """The decision rule, as a function of the hit list alone so it can be
    read and tested without BLAST. `hits` are bitscore-ranked, as
    fmdv_vp1_type.blast returns them.

    Status is one of: typed, unresolved: <reason> (the slice was searched and
    no lineage follows), untyped: <reason> (no search was possible)."""
    out: Dict = {"status": "", "lineage": "", "reason": "", "best": None, "runner_up": None,
                 "margin": None, "tied_lineages": [], "top": []}
    if called_percent is not None and called_percent < min_called:
        out["status"] = f"untyped: Gn {called_percent:.1f}% called, below {min_called:.0f}%"
        out["reason"] = "too little of the marker is called to search on"
        return out
    if not hits:
        out["status"] = "unresolved: no match in the panel"
        out["reason"] = "blastn returned no hit against the Gn panel"
        return out
    top = [{**describe(h["name"], rows), "identity": round(float(h["identity"]), 2),
            "coverage": h.get("coverage"), "aligned": h.get("aligned"),
            "bitscore": float(h["bitscore"])} for h in hits[:TOP_N]]
    out["top"] = top
    best = top[0]
    out["best"] = best
    tied = [t for t in top if t["bitscore"] == best["bitscore"]]
    tied_lineages = sorted({t["lineage"] for t in tied})
    out["tied_lineages"] = tied_lineages
    other = next((t for t in top if t["lineage"] != best["lineage"]), None)
    out["runner_up"] = other
    if other is not None:
        out["margin"] = round(best["bitscore"] - other["bitscore"], 2)
    if best["identity"] < min_identity:
        out["status"] = f"unresolved: best match {best['identity']:.1f}% identical, below {min_identity:.0f}%"
        out["reason"] = ("no panel member is close enough to name a lineage; the sample's lineage may not be "
                         "in this panel version")
        return out
    if len(tied_lineages) > 1:
        out["status"] = "unresolved: cross-lineage tie"
        out["reason"] = ("equally best hits carry lineages " + ", ".join(tied_lineages)
                         + "; a tie is reported, not broken")
        return out
    out["status"] = "typed"
    out["lineage"] = best["lineage"]
    return out


def type_sample(sample_dir: Path, lib: Path, db: Path, blastn: str, threads: int,
                min_called: float, min_identity: float) -> Dict:
    sample = sample_dir.name
    rows, version = panel_meta(lib)
    marker = reflib.load_marker(lib)
    out: Dict = {"sample": sample, "scheme": reflib.SCHEME,
                 "method": "blastn of the Gn marker slice against the versioned RVFV Gn panel",
                 "marker": {k: marker.get(k) for k in ("chrom", "start", "end", "length", "segment", "region")},
                 "panel": {"records": version.get("records"), "digest": version.get("digest"),
                           "lineages": version.get("lineages"), "built": version.get("built")},
                 "thresholds": {"min_called": min_called, "min_identity": min_identity},
                 "started": time.strftime("%Y-%m-%dT%H:%M:%S")}
    fa = sample_dir / f"{sample}_Gn.fasta"
    cons = sample_dir / "rvfv_consensus.json"
    called = None
    if cons.is_file():
        try:
            called = float(json.loads(cons.read_text()).get("marker_called_percent") or 0.0)
        except (OSError, ValueError):
            called = None
    out["called_percent"] = called
    if not fa.is_file():
        out.update({"status": "untyped: no Gn slice", "lineage": "",
                    "reason": f"{fa.name} is missing; the consensus step did not cut the marker"})
        return out
    query = "".join(seq for _, seq in reflib.read_fasta_text(fa.read_text())).upper()
    out["slice_length"] = len(query)
    if called is None and query:
        called = round(100.0 * sum(1 for c in query if c in "ACGT") / len(query), 2)
        out["called_percent"] = called
    hits: List[Dict] = []
    if called is None or called >= min_called:
        hits = vp1.blast(blastn, db, fa, threads)
    decision = call_lineage(hits, rows, called, min_called, min_identity)
    out.update(decision)
    cols = variable_columns(list(panel_sequences(lib).values()))
    out["panel_variable_sites"] = len(cols)
    out["informative_sites"] = informative_sites(query, cols)
    # Measured, not assumed: in the leave-one-out benchmark a query whose own
    # lineage had been removed from the panel was still called, at identities
    # and bitscore margins inside the range of the correct calls. So a call is
    # a statement about this panel version, and the nearest hit and the margin
    # are reported beside it for exactly that reason.
    out["caveat"] = ("a lineage absent from this panel version is assigned to its nearest neighbour, "
                     "and the margin does not reveal it; read the call against the panel's coverage")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--sample-dir", help="one Step 1 sample folder")
    g.add_argument("--project", help="call every sample folder under <project>/step1")
    g.add_argument("--build-db", action="store_true", help="build the panel's BLAST database and stop")
    ap.add_argument("--lib", required=True, help="RVFV reference library")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--min-called", type=float, default=MIN_CALLED)
    ap.add_argument("--min-identity", type=float, default=MIN_IDENTITY)
    ap.add_argument("--force", action="store_true", help="recall samples that already have a result")
    a = ap.parse_args()

    lib = Path(a.lib).expanduser().resolve()
    blastn, makeblastdb = shutil.which("blastn"), shutil.which("makeblastdb")
    if not (blastn and makeblastdb):
        _err("gn_type: blastn and makeblastdb must be on PATH (BLAST+)")
        return 2
    try:
        db = ensure_db(lib, makeblastdb)
    except (OSError, FileNotFoundError, subprocess.CalledProcessError) as exc:
        _err(f"gn_type: cannot build the Gn typing database: {exc}")
        return 2
    if a.build_db:
        print(db)
        return 0

    if a.sample_dir:
        dirs = [Path(a.sample_dir).resolve()]
    else:
        step1 = Path(a.project).expanduser().resolve() / "step1"
        dirs = sorted(d for d in step1.iterdir() if d.is_dir() and not d.name.startswith((".", "_")))
    done = 0
    for d in dirs:
        target = d / "rvfv_gn_type.json"
        if target.is_file() and not a.force and a.project:
            continue
        try:
            res = type_sample(d, lib, db, blastn, a.threads, a.min_called, a.min_identity)
        except subprocess.CalledProcessError as exc:
            res = {"sample": d.name, "status": f"untyped: blastn failed ({(exc.stderr or '').strip()[:200]})",
                   "lineage": ""}
        res["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        target.write_text(json.dumps(res, indent=1))
        done += 1
        if res.get("status") == "typed":
            b = res["best"]
            margin = res.get("margin")
            _err(f"gn_type: {d.name} -> M/Gn lineage {res['lineage']} "
                 f"(nearest {b['accession']} {b['isolate']} {b['country']} {b['year']} at {b['identity']}%"
                 + (f", {margin} bits ahead of lineage {res['runner_up']['lineage']}" if margin is not None else "")
                 + f"; {res.get('informative_sites')} of {res.get('panel_variable_sites')} variable sites covered)")
        else:
            _err(f"gn_type: {d.name}: {res.get('status')}"
                 + (f" ({res.get('reason')})" if res.get("reason") else ""))
    _err(f"gn_type: {done} sample(s) processed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
