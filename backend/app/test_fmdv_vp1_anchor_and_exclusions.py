"""VP1 table columns name a real reference, and a project can leave things out.

Two requests from the same look at an FMD project's VP1 cascade table
(2026-12-23):

  * *"it just says NT and then a number. It doesn't actually reference like
    the real chromosome name... so I can say, okay, against this GenBank
    genome, the SNP is being called against like 226."* The columns are now
    `<contig>:<position>` on an ANCHOR reference — the lineage reference most
    of the run's samples were mapped to — the same spelling a whole-genome
    vSNP3 table uses, so a site can be quoted to another laboratory.
  * *"you can't do things remove positions that don't look good, or you want
    to move samples or something from that analysis."* The project keeps its
    own list (`vp1_exclusions.json`): taxa leave before the alignment, sites
    leave the tables.

What is pinned here:
  * the anchor is the lineage reference carrying the most samples, its contig
    read from the reference FASTA and VP1's start from VP1_coords.json;
  * a column the anchor has a gap at keeps `nt<pos>` — an insertion has no
    position on the anchor, and claiming one would be a wrong coordinate;
  * the GFF's VP1 CDS is the fallback when there is no VP1_coords.json, and a
    run that can anchor nothing keeps the old `nt<pos>` numbering;
  * the anchor is recorded in vp1_tables.json, and app/vp1_sites.py reads it
    to take a column back to each row's own reference;
  * excluded sites leave the tables and excluded taxa leave every row;
  * the tree script drops excluded taxa by name or by tree label.

Run directly:  <env>/bin/python backend/app/test_fmdv_vp1_anchor_and_exclusions.py
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
BIN = HERE.parent.parent / "bin"

import openpyxl  # noqa: E402

import vp1_exclusions  # noqa: E402
import vp1_sites  # noqa: E402

FAILED = 0


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, BIN / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


T = load("fmdv_vp1_tables")
TREE = load("fmdv_vp1_tree")


def check(label, cond):
    global FAILED
    if cond:
        print(f"  OK  {label}")
    else:
        FAILED += 1
        print(f"  FAIL {label}")


REF = "SAT2-IX_AY593849"
CONTIG = "AY593849"
VP1_START = 3246

# Long enough for the neighbourhood pass (it compares 300 bases or more), so
# the panel row is in the table and can be the anchor. The anchor has a GAP at
# column 4, which is an insertion the samples carry; the rows differ at a
# handful of places so there is something to tabulate.
_BODY = "ACGTACGTAC" * 36          # 360 columns
ALN = {
    REF:            "ACG" + "-" + _BODY,
    "S1":           "ACA" + "T" + _BODY[:50] + "G" + _BODY[51:],
    "S2":           "ACG" + "A" + _BODY[:80] + "T" + _BODY[81:],
    "L2_MH053336":  "ACG" + "T" + _BODY[:50] + "G" + _BODY[51:80] + "T" + _BODY[81:],
}


def build_library(lib: Path, *, coords=True, gff=False) -> None:
    opts = lib / "reference_options" / REF
    opts.mkdir(parents=True)
    (opts / f"{REF}.fasta").write_text(f">{CONTIG} Foot-and-mouth disease virus\n" + "A" * 9000 + "\n")
    if coords:
        (opts / "VP1_coords.json").write_text(json.dumps(
            {"reference": REF, "start": VP1_START, "end": VP1_START + 641}))
    if gff:
        (lib / "annotations").mkdir(parents=True, exist_ok=True)
        (lib / "annotations" / f"{REF}.gff").write_text(
            f"{CONTIG}\tGenbank\tCDS\t{VP1_START}\t{VP1_START + 641}\t.\t+\t0\t"
            "ID=cds-VP1;Name=VP1;gene=VP1\n")
    (lib / "vp1_context").mkdir(parents=True, exist_ok=True)


def build_run(tmp: Path, *, samples=("S1", "S2")) -> tuple:
    """A project with a VP1 tree run already written, ready for the tables."""
    project = tmp / "proj"
    run = project / "step2" / "2026-12-23_09-00-00_VP1-tree"
    vp1 = run / "VP1"
    vp1.mkdir(parents=True)
    for s in samples:
        d = project / "step1" / s
        (d / f"alignment_{REF}").mkdir(parents=True)
        (d / f"{s}_VP1.fasta").write_text(
            f">{s} VP1 {CONTIG}:{VP1_START}-{VP1_START + 641}\n{ALN[s].replace('-', '')}\n")
    (vp1 / "VP1_aligned.fasta").write_text(
        "".join(f">{n}\n{s}\n" for n, s in ALN.items()))
    (vp1 / "vp1_tree.json").write_text(json.dumps(
        {"project": str(project), "samples_included": list(samples)}))
    # Tree order: the panel row first, so "first row" and "anchor" can differ.
    (vp1 / "VP1_2026.tre").write_text(
        "(" + ",".join(f"{n}:0.1" for n in ALN) + ");\n")
    return project, run, vp1


def run_tables(run: Path, lib: Path) -> dict:
    rc = T.main_argv(["--run", str(run), "--lib", str(lib)]) if hasattr(T, "main_argv") else None
    if rc is None:
        argv = sys.argv
        sys.argv = ["fmdv_vp1_tables.py", "--run", str(run), "--lib", str(lib)]
        try:
            T.main()
        finally:
            sys.argv = argv
    return json.loads((run / "VP1" / "vp1_tables.json").read_text())


def header_of(table: Path) -> list:
    ws = openpyxl.load_workbook(table, read_only=True).active
    return [c for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="vp1_anchor_"))

    print("[the columns name the reference the samples were mapped to]")
    lib = tmp / "lib"
    build_library(lib)
    project, run, vp1 = build_run(tmp)
    summary = run_tables(run, lib)
    check("the run reports its anchor", (summary.get("anchor") or {}).get("row") == REF)
    a = summary["anchor"]
    check("with the contig from the reference FASTA and VP1's start",
          a["contig"] == CONTIG and a["start"] == VP1_START and a["samples_on_it"] == 2)
    check("the anchor is not simply the first row in tree order",
          summary["rows"][0] == REF and a["why"].startswith("the lineage reference"))
    head = header_of(vp1 / "VP1_sorted_table_nt.xlsx")
    sites = head[2:]
    check("every variable site the anchor has a base at is <contig>:<position>",
          f"{CONTIG}:{VP1_START + 2}" in sites)
    check("a column the anchor has a gap at is named for the position it follows, "
          "not given a coordinate the anchor does not have",
          f"{CONTIG}:{VP1_START + 2}+1" in sites)
    check("so no two columns share a name",
          len(set(sites)) == len(sites))
    check("the about sheet says what the numbering is",
          CONTIG in "\n".join(str(r[0]) for r in
                              openpyxl.load_workbook(vp1 / "VP1_sorted_table_nt.xlsx")["about"].values))

    print("[the table page takes a column back to each row's own reference]")
    m = vp1_sites.for_table(vp1 / "VP1_cascade_table_nt.xlsx", project)
    check("the map picks the anchor up from vp1_tables.json",
          m is not None and m.anchor and m.anchor["row"] == REF)
    hit = m.resolve("S1", f"{CONTIG}:{VP1_START + 2}")
    check("an anchored site resolves to the sample's own reference",
          hit is not None and hit[0] == f"{CONTIG}:{VP1_START + 2}")
    check("a site on a contig the anchor is not does not resolve",
          m.resolve("S1", "SOMETHING_ELSE:99") is None)
    check("the note names the anchor instead of denying it is a coordinate",
          CONTIG in m.note() and "not coordinates" not in m.note())

    print("[no VP1_coords.json: the GFF's VP1 CDS answers]")
    lib2 = tmp / "lib_gff"
    build_library(lib2, coords=False, gff=True)
    project2, run2, vp12 = build_run(tmp / "b")
    s2 = run_tables(run2, lib2)
    check("same anchor, same start", (s2.get("anchor") or {}).get("start") == VP1_START)

    print("[nothing to anchor: the old numbering, and it says so]")
    lib3 = tmp / "lib_bare"
    (lib3 / "vp1_context").mkdir(parents=True)
    project3, run3, vp13 = build_run(tmp / "c")
    for s in ("S1", "S2"):   # no span in the header, so no sample anchor either
        (project3 / "step1" / s / f"{s}_VP1.fasta").write_text(f">{s}\n{ALN[s].replace('-', '')}\n")
    s3 = run_tables(run3, lib3)
    check("no anchor recorded", s3.get("anchor") is None)
    bare = header_of(vp13 / "VP1_sorted_table_nt.xlsx")[2:]
    check("and the headers are nt<pos> as before",
          all(str(h).startswith("nt") for h in bare) and len(set(bare)) == len(bare))

    print("[the project leaves a site out]")
    site = f"{CONTIG}:{VP1_START + 2}"
    out = vp1_exclusions.add(project, "sites", [site], "noisy column", "tester")
    check("it goes on the project's own list, not a reference's",
          out["added"] == [site] and out["filename"] == "vp1_exclusions.json"
          and (project / "vp1_exclusions.json").is_file())
    check("adding it twice adds nothing",
          vp1_exclusions.add(project, "sites", [site], "again", "tester")["skipped"] == [site])
    run_tables(run, lib)
    check("the rebuilt tables no longer carry the column",
          site not in header_of(vp1 / "VP1_sorted_table_nt.xlsx")[2:]
          and site not in header_of(vp1 / "VP1_cascade_table_nt.xlsx")[2:])
    check("the run says what it left out",
          json.loads((vp1 / "vp1_tables.json").read_text())["excluded_sites"] == [site])
    vp1_exclusions.remove(project, "sites", [site])
    run_tables(run, lib)
    check("taking it off the list brings the column back",
          site in header_of(vp1 / "VP1_sorted_table_nt.xlsx")[2:])

    print("[the project leaves a taxon out]")
    vp1_exclusions.add(project, "taxa", ["L2_MH053336"], "contaminated record", "tester")
    summary = run_tables(run, lib)
    check("it is gone from every row of the tables",
          "L2_MH053336" not in summary["rows"]
          and all(r[0] != "L2_MH053336" for r in
                  openpyxl.load_workbook(vp1 / "VP1_cascade_table_nt.xlsx").active.iter_rows(
                      min_row=2, max_col=1, values_only=True)))
    check("and the run says so", summary["excluded_taxa"] == ["L2_MH053336"])

    print("[the tree script drops the same taxa before aligning]")
    check("it reads the project's list", TREE.excluded_taxa(project) == ["L2_MH053336"])
    kept, dropped = TREE.drop_excluded([("L2_MH053336", "ACGT"), ("S1", "ACGT")], ["L2_MH053336"])
    check("by name", [n for n, _ in kept] == ["S1"] and dropped == ["L2_MH053336"])
    # The tree and the tables show tree_label(name), so that is the spelling a
    # user picks on; the sequence may still be named with characters it rewrote.
    kept, dropped = TREE.drop_excluded([("O|NA|ON854935.1", "ACGT")], ["O_NA_ON854935.1"])
    check("and by the label the tree and the table show", dropped and not kept)
    check("an empty list drops nothing",
          TREE.drop_excluded([("S1", "A")], [])[0] == [("S1", "A")])
    check("a project with no list is not an error", TREE.excluded_taxa(tmp / "nope") == [])

    print()
    print("FAILED" if FAILED else "All checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
