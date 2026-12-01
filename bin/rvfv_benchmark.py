#!/usr/bin/env python3
"""Score the RVFV Gn caller against published lineage labels, leave one out.

The caller is only worth running if it reproduces assignments somebody else
published. This is that check, on public data, with no sample of our own
involved: every marker sequence in the panel is withheld in turn, together with
its identical copies, the panel is rebuilt from what is left, and the withheld
sequence is called by exactly the rule bin/rvfv_gn_type.py uses. The call is
compared with the label the panel carries for it.

Two things are counted apart, because they cost different things:

  * a WRONG CALL names the wrong lineage and would mislead a reader;
  * a NO CALL (a cross-lineage tie, or no hit close enough) says so, and costs
    only the work of sequencing more.

Three groups of queries are also kept apart:

  * those whose lineage still has another member after the withholding, which
    are the ones an accuracy figure can be computed on;
  * those whose lineage has no other member left, where the only right answer
    is a no call, so they measure false assignment under incomplete reference
    coverage;
  * truncated copies of both, first half and last half of the marker, which
    show that where the missing sequence sits changes the answer.

Writes <out>/benchmark.tsv (one row per query and variant) and
<out>/benchmark.md (the one-page summary). Needs blastn and makeblastdb.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fmdv_vp1_type as vp1                              # noqa: E402
import rvfv_gn_type as caller                            # noqa: E402
import rvfv_reflib as reflib                             # noqa: E402

VARIANTS = ("full", "first half", "last half")


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def make_db(sequences: Sequence[Tuple[str, str]], folder: Path, makeblastdb: str) -> Path:
    """A BLAST database of these records in a folder of its own. Written
    directly rather than through fmdv_vp1_type._build_db, because every fold
    needs a database nobody else shares, so there is nothing to lock and
    nothing to keep fresh."""
    fasta = folder / "fold.fasta"
    with open(fasta, "w") as fh:
        for name, seq in sequences:
            fh.write(f">{name}\n{seq}\n")
    subprocess.run([makeblastdb, "-in", str(fasta), "-dbtype", "nucl", "-out", str(folder / "fold")],
                   check=True, capture_output=True, text=True)
    return folder / "fold"


def variant(seq: str, which: str) -> str:
    """A truncated copy with the missing part masked, not deleted, so the slice
    stays in marker coordinates exactly as a real low-coverage slice does."""
    half = len(seq) // 2
    if which == "first half":
        return seq[:half] + "N" * (len(seq) - half)
    if which == "last half":
        return "N" * half + seq[half:]
    return seq


def classify(expected: str, decision: Dict, lineage_left: bool) -> str:
    status = decision.get("status") or ""
    called = decision.get("lineage") or ""
    if status == "typed":
        if not lineage_left:
            return "false assignment"
        return "correct" if called == expected else "wrong call"
    if status.startswith("unresolved: cross-lineage tie"):
        return "cross-lineage tie"
    if status.startswith("unresolved"):
        return "no close match"
    return "not attempted"


def run(lib: Path, out: Path, min_called: float, min_identity: float, variants: Sequence[str],
        threads: int, truncated_min_called: float = 0.0) -> Dict:
    blastn, makeblastdb = shutil.which("blastn"), shutil.which("makeblastdb")
    if not (blastn and makeblastdb):
        raise SystemExit("blastn and makeblastdb must be on PATH (BLAST+)")
    rows_by_name = {r["name"]: r for r in reflib.read_manifest(lib)}
    panel = reflib.read_fasta_text((lib / "panels" / "gn.fasta").read_text())
    if not panel or not rows_by_name:
        raise SystemExit(f"no panel in {lib}; run rvfv_reflib.py panel first")
    version = json.loads((lib / "panels" / "gn.json").read_text())

    # Identical copies share a fold: a query whose own sequence is still in the
    # database would score itself and prove nothing.
    groups: Dict[str, List[str]] = {}
    for name, seq in panel:
        groups.setdefault(seq, []).append(name)
    by_name = dict(panel)

    results: List[Dict] = []
    out.mkdir(parents=True, exist_ok=True)
    for seq, names in sorted(groups.items(), key=lambda kv: kv[1][0]):
        query_name = names[0]
        expected = rows_by_name.get(query_name, {}).get("lineage", "")
        rest = [(n, s) for n, s in panel if n not in set(names)]
        rest_rows = {n: rows_by_name[n] for n, _ in rest if n in rows_by_name}
        lineage_left = any(r.get("lineage") == expected for r in rest_rows.values())
        with tempfile.TemporaryDirectory(prefix="rvfv_fold_") as tmp:
            folder = Path(tmp)
            db = make_db(rest, folder, makeblastdb)
            for which in variants:
                q = variant(seq, which)
                qfa = folder / "query.fasta"
                qfa.write_text(f">{query_name}\n{q}\n")
                called_percent = round(100.0 * sum(1 for c in q if c in "ACGT") / len(q), 2)
                # The production floor would refuse a half-length slice before
                # searching, which is the point of having it. To show what the
                # floor is protecting against, the truncated variants are
                # searched with the floor lowered and the summary says so.
                floor = min_called if which == "full" else truncated_min_called
                hits = vp1.blast(blastn, db, qfa, threads)
                decision = caller.call_lineage(hits, rest_rows, called_percent, floor, min_identity)
                best = decision.get("best") or {}
                runner = decision.get("runner_up") or {}
                results.append({
                    "query": query_name, "accession": rows_by_name.get(query_name, {}).get("accession", ""),
                    "published_lineage": expected, "identical_copies": len(names),
                    "lineage_in_panel_after_withholding": "yes" if lineage_left else "no",
                    "variant": which, "called_percent": called_percent,
                    "status": decision.get("status"), "call": decision.get("lineage") or "",
                    "outcome": classify(expected, decision, lineage_left),
                    "best_lineage": best.get("lineage", ""), "best_accession": best.get("accession", ""),
                    "best_identity": best.get("identity"), "runner_up_lineage": runner.get("lineage", ""),
                    "margin_bits": decision.get("margin"),
                    "tied_lineages": " ".join(decision.get("tied_lineages") or []),
                })
        _err(f"benchmark: {query_name} done")

    tsv = out / "benchmark.tsv"
    cols = list(results[0].keys())
    with open(tsv, "w") as fh:
        fh.write("\t".join(cols) + "\n")
        for r in results:
            fh.write("\t".join("" if r[c] is None else str(r[c]) for c in cols) + "\n")

    summary = summarize(results, version, lib, min_called, min_identity, variants)
    (out / "benchmark.md").write_text(summary)
    (out / "benchmark.json").write_text(json.dumps(
        {"panel": version, "thresholds": {"min_called": min_called, "min_identity": min_identity},
         "rows": results, "written": time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=1))
    return {"rows": len(results), "tsv": str(tsv), "summary": str(out / "benchmark.md")}


def _counts(rows: Sequence[Dict], which: str, lineage_left: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        if r["variant"] != which or r["lineage_in_panel_after_withholding"] != lineage_left:
            continue
        out[r["outcome"]] = out.get(r["outcome"], 0) + 1
    return out


def summarize(rows: Sequence[Dict], version: Dict, lib: Path, min_called: float, min_identity: float,
              variants: Sequence[str]) -> str:
    def table(lineage_left: str, title: str) -> List[str]:
        keys = ["correct", "wrong call", "false assignment", "cross-lineage tie", "no close match",
                "not attempted"]
        present = [k for k in keys if any(_counts(rows, v, lineage_left).get(k) for v in variants)]
        lines = [f"### {title}", "", "| sequence available | " + " | ".join(present) + " | total |",
                 "|---|" + "---|" * (len(present) + 1)]
        for v in variants:
            c = _counts(rows, v, lineage_left)
            total = sum(c.values())
            lines.append(f"| {v} | " + " | ".join(str(c.get(k, 0)) for k in present) + f" | {total} |")
        lines.append("")
        return lines

    per_lineage: Dict[str, Dict[str, int]] = {}
    for r in rows:
        if r["variant"] != "full" or r["lineage_in_panel_after_withholding"] != "yes":
            continue
        d = per_lineage.setdefault(r["published_lineage"], {})
        d[r["outcome"]] = d.get(r["outcome"], 0) + 1

    lines = [
        "# RVFV Gn lineage caller: leave-one-out benchmark",
        "",
        f"Run {time.strftime('%Y-%m-%d %H:%M')} against panel digest {str(version.get('digest'))[:12]}, "
        f"{version.get('records')} records, {version.get('distinct_sequences')} distinct sequences, "
        f"{len(version.get('lineages') or {})} lineages.",
        "",
        f"Marker {version.get('marker', {}).get('chrom')}:{version.get('marker', {}).get('start')}-"
        f"{version.get('marker', {}).get('end')}, scheme {version.get('scheme')}. Thresholds: "
        f"at least {min_called:.0f}% of the marker called, best hit at least {min_identity:.0f}% identical.",
        "",
        "Each distinct marker sequence is withheld with its identical copies, the panel is rebuilt "
        "from the rest, and the withheld sequence is called by the production rule. A wrong call names "
        "the wrong lineage; a no call says so.",
        "",
        f"The half-length rows are searched with the called-bases floor lowered, since the production "
        f"floor of {min_called:.0f}% refuses a 50% slice before any search. They show what that floor "
        "prevents, not what the caller does to a half-length sample.",
        "",
    ]
    lines += table("yes", "Queries whose lineage still has another member")
    lines += table("no", "Queries whose lineage is absent after withholding")
    lines += ["### Full-length queries by lineage, lineage still represented", "",
              "| lineage | " + " | ".join(["correct", "wrong call", "cross-lineage tie", "no close match"])
              + " |", "|---|---|---|---|---|"]
    for lin in sorted(per_lineage):
        c = per_lineage[lin]
        lines.append(f"| {lin} | {c.get('correct', 0)} | {c.get('wrong call', 0)} | "
                     f"{c.get('cross-lineage tie', 0)} | {c.get('no close match', 0)} |")
    lines += ["",
              "A lineage with one representative cannot be scored here: withholding it removes the "
              "only example, so its row appears in the second table instead.",
              "",
              f"Panel library: {lib.name}. Row-level results are in benchmark.tsv.", ""]
    return "\n".join(lines)


def fetch_m_record(accession: str, cache: Path, email: str, delay: float = 0.4) -> Optional[str]:
    """One GenBank record, cached so a rerun needs no network."""
    cache.mkdir(parents=True, exist_ok=True)
    local = cache / f"{accession}.fasta"
    if local.is_file():
        text = local.read_text()
    else:
        try:
            text = reflib.efetch(accession, "fasta", email)
        except OSError as exc:
            _err(f"published: {accession}: NCBI said {exc}")
            return None
        local.write_text(text)
        time.sleep(delay)
    recs = reflib.read_fasta_text(text)
    return recs[0][1].upper() if recs and recs[0][1] else None


def run_published(lib: Path, out: Path, labels: Path, cache: Path, email: str, min_called: float,
                  min_identity: float, threads: int, accession_column: str, lineage_column: str,
                  note_column: str, limit: int = 0) -> Dict:
    """Score the caller against a published label table that was NOT derived
    from this panel's own marker file.

    The panel's own leave-one-out shows that the rule is consistent with the
    labels it was built from. This shows something else: whether the call
    agrees with an assignment somebody published by another method, on
    sequences the panel does not hold. Each query's own accession is withheld
    from the panel, so a record that is in both cannot score itself.

    The table is read, not trusted blindly: a row the published method itself
    left unassigned is reported apart from the scored rows."""
    blastn, makeblastdb = shutil.which("blastn"), shutil.which("makeblastdb")
    if not (blastn and makeblastdb):
        raise SystemExit("blastn and makeblastdb must be on PATH (BLAST+)")
    rows_by_name = {r["name"]: r for r in reflib.read_manifest(lib)}
    panel = reflib.read_fasta_text((lib / "panels" / "gn.fasta").read_text())
    if not panel:
        raise SystemExit(f"no panel in {lib}; run rvfv_reflib.py panel first")
    version = json.loads((lib / "panels" / "gn.json").read_text())
    marker = reflib.load_marker(lib)
    ref_name = next((r["name"] for r in rows_by_name.values()
                     if r["accession"] == marker["chrom"]), "")
    marker_seq = dict(panel).get(ref_name, "")
    if not marker_seq:
        raise SystemExit(f"the panel holds no {marker['chrom']} record to cut against")

    with open(labels) as fh:
        table = [r for r in csv.DictReader(fh)]
    want = [r for r in table if (r.get(accession_column) or "").strip()]
    if limit:
        want = want[:limit]
    _err(f"published: {len(want)} labelled accession(s) from {labels.name}")

    results: List[Dict] = []
    out.mkdir(parents=True, exist_ok=True)
    for i, row in enumerate(want, 1):
        acc = row[accession_column].strip()
        published = (row.get(lineage_column) or "").strip()
        note = (row.get(note_column) or "").strip() if note_column else ""
        seq = fetch_m_record(acc, cache, email)
        if seq is None:
            results.append({"accession": acc, "published_lineage": published, "published_note": note,
                            "status": "untyped: no GenBank record", "call": "", "outcome": "not attempted",
                            "marker_called_percent": None, "best_lineage": "", "best_accession": "",
                            "best_identity": None, "runner_up_lineage": "", "margin_bits": None,
                            "tied_lineages": "", "in_panel": "", "marker_span": ""})
            continue
        cut = reflib.cut_marker(seq, marker_seq, blastn)
        if cut is None or len(cut[0]) != marker["length"]:
            results.append({"accession": acc, "published_lineage": published, "published_note": note,
                            "status": "untyped: the marker does not align to this record", "call": "",
                            "outcome": "not attempted", "marker_called_percent": None,
                            "best_lineage": "", "best_accession": "", "best_identity": None,
                            "runner_up_lineage": "", "margin_bits": None, "tied_lineages": "",
                            "in_panel": "", "marker_span": ""})
            continue
        piece, hit = cut
        called = round(100.0 * sum(1 for c in piece if c in "ACGT") / len(piece), 2)
        # Withhold every panel record of this accession, so a record that is in
        # both the panel and the table cannot be its own best hit.
        rest = [(n, s) for n, s in panel if rows_by_name.get(n, {}).get("accession") != acc]
        in_panel = "yes" if len(rest) != len(panel) else "no"
        rest_rows = {n: rows_by_name[n] for n, _ in rest if n in rows_by_name}
        with tempfile.TemporaryDirectory(prefix="rvfv_pub_") as tmp:
            folder = Path(tmp)
            db = make_db(rest, folder, makeblastdb)
            qfa = folder / "query.fasta"
            qfa.write_text(f">{acc}\n{piece}\n")
            hits = vp1.blast(blastn, db, qfa, threads)
            decision = caller.call_lineage(hits, rest_rows, called, min_called, min_identity)
        best = decision.get("best") or {}
        runner = decision.get("runner_up") or {}
        lineage_left = any(r.get("lineage") == published for r in rest_rows.values())
        results.append({
            "accession": acc, "published_lineage": published, "published_note": note,
            "status": decision.get("status"), "call": decision.get("lineage") or "",
            "outcome": classify(published, decision, lineage_left),
            "marker_called_percent": called, "best_lineage": best.get("lineage", ""),
            "best_accession": best.get("accession", ""), "best_identity": best.get("identity"),
            "runner_up_lineage": runner.get("lineage", ""), "margin_bits": decision.get("margin"),
            "tied_lineages": " ".join(decision.get("tied_lineages") or []),
            "in_panel": in_panel, "marker_span": f"{hit['start']}-{hit['end']} {hit['strand']}",
        })
        if i % 25 == 0:
            _err(f"published: {i} of {len(want)} done")

    tsv = out / "published_labels.tsv"
    cols = list(results[0].keys())
    with open(tsv, "w") as fh:
        fh.write("\t".join(cols) + "\n")
        for r in results:
            fh.write("\t".join("" if r[c] is None else str(r[c]) for c in cols) + "\n")
    (out / "published_labels.md").write_text(
        summarize_published(results, version, labels, min_called, min_identity))
    (out / "published_labels.json").write_text(json.dumps(
        {"panel": version, "labels": str(labels),
         "thresholds": {"min_called": min_called, "min_identity": min_identity},
         "rows": results, "written": time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=1))
    return {"rows": len(results), "tsv": str(tsv), "summary": str(out / "published_labels.md")}


def summarize_published(rows: Sequence[Dict], version: Dict, labels: Path, min_called: float,
                        min_identity: float) -> str:
    scored = [r for r in rows if not str(r["published_note"]).startswith("unassigned")]
    unassigned = [r for r in rows if str(r["published_note"]).startswith("unassigned")]
    counts: Dict[str, int] = {}
    for r in scored:
        counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
    per_lineage: Dict[str, Dict[str, int]] = {}
    for r in scored:
        d = per_lineage.setdefault(r["published_lineage"], {})
        d[r["outcome"]] = d.get(r["outcome"], 0) + 1
    agree = counts.get("correct", 0)
    lines = [
        "# RVFV Gn lineage caller against published assignments",
        "",
        f"Run {time.strftime('%Y-%m-%d %H:%M')}. Labels from {labels.name}, "
        f"{len(rows)} accessions, {len(unassigned)} of them left unassigned by the published method "
        "and therefore not scored.",
        "",
        f"Panel digest {str(version.get('digest'))[:12]}, {version.get('records')} records. Each "
        "query's own accession is withheld from the panel, so a record in both cannot score itself. "
        "The published labels come from a phylogenetic classifier on near-complete M sequences, not "
        "from this panel's marker file, so this measures agreement between two methods and not "
        "self-consistency.",
        "",
        f"Thresholds: at least {min_called:.0f}% of the marker called, best hit at least "
        f"{min_identity:.0f}% identical.",
        "",
        f"**{agree} of {len(scored)} scored accessions agree** "
        f"({(100.0 * agree / len(scored)):.1f}%)." if scored else "No scored accessions.",
        "",
        "| outcome | accessions |",
        "|---|---|",
    ]
    for k in ("correct", "wrong call", "false assignment", "cross-lineage tie", "no close match",
              "not attempted"):
        if counts.get(k):
            lines.append(f"| {k} | {counts[k]} |")
    lines += ["", "### By published lineage", "",
              "| lineage | scored | agree | disagree | no call |", "|---|---|---|---|---|"]
    for lin in sorted(per_lineage):
        c = per_lineage[lin]
        total = sum(c.values())
        disagree = c.get("wrong call", 0) + c.get("false assignment", 0)
        no_call = c.get("cross-lineage tie", 0) + c.get("no close match", 0) + c.get("not attempted", 0)
        lines.append(f"| {lin} | {total} | {c.get('correct', 0)} | {disagree} | {no_call} |")
    disagreements = [r for r in scored if r["outcome"] in ("wrong call", "false assignment")]
    lines += ["", "### Every disagreement, in full", ""]
    if disagreements:
        lines += ["| accession | published | called | best hit | identity | margin, bits | lineage in panel |",
                  "|---|---|---|---|---|---|---|"]
        for r in disagreements:
            lines.append(f"| {r['accession']} | {r['published_lineage']} | {r['call']} | "
                         f"{r['best_accession']} | {r['best_identity']} | {r['margin_bits']} | "
                         f"{'yes' if r['outcome'] == 'wrong call' else 'no'} |")
    else:
        lines.append("None.")
    if unassigned:
        lines += ["", "### Accessions the published method left unassigned", "",
                  "| accession | this caller says |", "|---|---|"]
        for r in unassigned:
            lines.append(f"| {r['accession']} | {r['status']}"
                         + (f", lineage {r['call']}" if r["call"] else "") + " |")
    lines += ["", "Row-level results are in published_labels.tsv.", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lib", required=True, help="RVFV reference library with a built panel")
    ap.add_argument("--out", required=True, help="where to write benchmark.tsv and benchmark.md")
    ap.add_argument("--min-called", type=float, default=caller.MIN_CALLED)
    ap.add_argument("--min-identity", type=float, default=caller.MIN_IDENTITY)
    ap.add_argument("--truncated-min-called", type=float, default=0.0,
                    help="called-bases floor for the half-length variants (default 0: search them, so the "
                         "production floor's effect is visible)")
    ap.add_argument("--variants", nargs="+", default=list(VARIANTS), choices=list(VARIANTS))
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--published-labels", help="a CSV of published lineage assignments to score against "
                                              "instead of running the panel's own leave-one-out")
    ap.add_argument("--accession-column", default="Accession")
    ap.add_argument("--lineage-column", default="Lineage")
    ap.add_argument("--note-column", default="Note",
                    help="a column marking rows the published method left unassigned; those are "
                         "reported apart rather than scored")
    ap.add_argument("--cache", help="where fetched GenBank records are kept (default <out>/genbank)")
    ap.add_argument("--email", default=os.environ.get("NCBI_EMAIL", ""),
                    help="contact address for NCBI's scripted requests")
    ap.add_argument("--limit", type=int, default=0, help="score only the first N rows (a dry run)")
    a = ap.parse_args()
    lib, out = Path(a.lib).expanduser().resolve(), Path(a.out).expanduser().resolve()
    if a.published_labels:
        res = run_published(lib, out, Path(a.published_labels).expanduser().resolve(),
                            Path(a.cache).expanduser() if a.cache else out / "genbank", a.email,
                            a.min_called, a.min_identity, a.threads, a.accession_column,
                            a.lineage_column, a.note_column, a.limit)
        _err(f"benchmark: {res['rows']} rows -> {res['summary']}")
        return 0
    res = run(lib, out, a.min_called, a.min_identity, a.variants, a.threads, a.truncated_min_called)
    _err(f"benchmark: {res['rows']} rows -> {res['summary']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
