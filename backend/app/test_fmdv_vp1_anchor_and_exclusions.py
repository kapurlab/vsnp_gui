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
  * a column the anchor has a gap at is named for the position it follows,
    `<contig>:<position>+<k>` — an insertion has no position on the anchor,
    and claiming one would be a wrong coordinate — and it still resolves to
    the sample's own base;
  * VP1 is placed on a reference four ways, ending in mapping it onto the
    genome then and there, so a reference the library gained yesterday is
    numbered like one that has been there for years; a run that can anchor
    nothing keeps `nt<pos>` and says on the page that these are not
    coordinates;
  * a tree's leaf count is reported beside how much sequence those leaves
    share, and the records holding less than half of it are named;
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


def _raises(fn) -> bool:
    """True when the call is refused — a refusal is behaviour, so it is pinned
    like any other."""
    try:
        fn()
    except ValueError:
        return True
    return False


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
    # The second substitution changes the residue as well as the base: the
    # amino-acid table needs a residue that varies, and in a repeating body
    # most single changes come out synonymous.
    "S2":           "ACG" + "A" + _BODY[:80] + "TT" + _BODY[82:],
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
    # An inserted column is the one column with no position of its own. It is
    # still named on the anchor, and a sample's cell there is still a base of
    # that sample's reference, so it must resolve like any other.
    ins = m.resolve("S1", f"{CONTIG}:{VP1_START + 2}+1")
    check("an inserted column resolves to the sample's own base",
          ins is not None and ins[0] == f"{CONTIG}:{VP1_START + 3}"
          and "does not have" in ins[1])
    check("an insertion the anchor has no gap for does not resolve",
          m.resolve("S1", f"{CONTIG}:{VP1_START}+1") is None)

    print("[no VP1_coords.json: the GFF's VP1 CDS answers]")
    lib2 = tmp / "lib_gff"
    build_library(lib2, coords=False, gff=True)
    project2, run2, vp12 = build_run(tmp / "b")
    s2 = run_tables(run2, lib2)
    check("same anchor, same start", (s2.get("anchor") or {}).get("start") == VP1_START)

    print("[a reference the library has no record of VP1 for is still anchored]")
    # "This will be the way for all new references that get used, correct? It
    # should be, period." (Tod, 2026-12-23). A reference added to the library
    # has no VP1_coords.json until a consensus is made against it, so two more
    # ways of placing VP1 answer before the numbering is allowed to fall back.
    lib4 = tmp / "lib_cached"
    build_library(lib4, coords=False)
    project4, run4, vp14 = build_run(tmp / "d")
    (project4 / "step1" / "S1" / f"alignment_{REF}" / "VP1_coords.json").write_text(
        json.dumps({"reference": REF, "start": VP1_START, "end": VP1_START + 641}))
    s4 = run_tables(run4, lib4)
    check("the copy left beside this project's own alignment answers",
          (s4.get("anchor") or {}).get("start") == VP1_START)

    import shutil as _sh
    if _sh.which("minimap2"):
        # Nothing written down anywhere: VP1 is placed on the genome now, by
        # the same call fmdv_consensus.py makes, and cached for next time.
        lib5 = tmp / "lib_map"
        opts5 = lib5 / "reference_options" / REF
        opts5.mkdir(parents=True)
        (lib5 / "vp1_context").mkdir(parents=True, exist_ok=True)
        import random
        rnd = random.Random(20261223)
        genome = "".join(rnd.choice("ACGT") for _ in range(9000))
        (opts5 / f"{REF}.fasta").write_text(f">{CONTIG} FMDV\n{genome}\n")
        (lib5 / "panels").mkdir(parents=True, exist_ok=True)
        (lib5 / "panels" / "vp1.fasta").write_text(
            f">{REF}\n{genome[VP1_START - 1:VP1_START + 638]}\n")
        hit5 = T.reference_vp1_start(lib5, REF)
        check("failing all of those, VP1 is mapped onto the genome and placed there",
              hit5 is not None and hit5[0] == CONTIG and abs(hit5[1] - VP1_START) <= 1)
        check("and the answer is cached in the library, so it is mapped once",
              (opts5 / "VP1_coords.json").is_file())
    else:
        print("  ..  minimap2 not on PATH: the mapping fallback is not exercised here")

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
    # A number that is not a coordinate must never pass for one in silence.
    check("the run says outright that these are not genome coordinates",
          "not coordinates" in (s3.get("anchor_note") or ""))
    check("and an anchored run has nothing to say there",
          not summary.get("anchor_note"))

    print("[how much sequence the leaves of a tree actually share]")
    # "are you getting to a point where the VP1 is only going to have like 40%
    # alignment?" (Tod, 2026-12-23). The run measures it, names the records
    # that carry it, and drops nothing on its own.
    # "Held by 95%" is a figure for a tree of this size, so the fixture is one:
    # twenty full-length records and one ragged fragment.
    ragged = tmp / "ragged.fasta"
    full = ALN[REF].replace("-", "")
    ragged.write_text(
        "".join(f">rec{i}\n{full}\n" for i in range(20))
        + ">short_one\n" + "A" * 40 + "-" * (len(full) - 40) + "\n")
    st = TREE.alignment_stats(ragged)
    check("the columns the sequences share are counted",
          st["taxa"] == 21 and st["shared_columns"] > 300)
    check("the typical sequence's share of them is reported",
          st["median_shared"] > 90)
    check("a record holding less than half of them is counted",
          st["thin_count"] == 1)
    check("and named, so it can be looked at or filtered out",
          [t["name"] for t in st["thin"]] == ["short_one"])
    check("a tidy alignment flags nothing",
          TREE.alignment_stats(vp1 / "VP1_aligned.fasta")["thin_count"] == 0)

    print("[an amino-acid column is a residue of VP1 on the same reference]")
    # "when you see the amino acid equivalent of that, it just shows AA...
    # they need to know what that actual GenBank number is" (Tod, 2026-12-23).
    aa_head = header_of(vp1 / "VP1_sorted_table_aa.xlsx")[2:]
    check("every residue column names the anchor",
          aa_head and all(str(h).startswith(f"{CONTIG}:aa") for h in aa_head))
    check("and no two share a name", len(set(aa_head)) == len(aa_head))
    # The anchor carries a gap at alignment column 4, so framing on the
    # alignment (or on the first row) would put every codon after it out of
    # step with the protein this reference actually encodes.
    anchor_seq = ALN[REF].replace("-", "")

    def codon(res):
        return anchor_seq[3 * (res - 1):3 * res]

    wsx = openpyxl.load_workbook(vp1 / "VP1_sorted_table_aa.xlsx", read_only=True).active
    rows_x = list(wsx.iter_rows(values_only=True))
    anchor_row = next(r for r in rows_x[1:] if r[0] == REF)
    frame_ok = True
    for ci, h in enumerate(rows_x[0][2:], start=2):
        res = int(str(h).split(":aa")[1])
        want = T.CODON.get(codon(res), "X")
        if anchor_row[ci] != want:
            frame_ok = False
    check("the anchor's own row reads as a straight translation of its VP1, "
          "so the frame is the anchor's and not the alignment's", frame_ok)
    aa_site = aa_head[0]
    m_aa = vp1_sites.for_table(vp1 / "VP1_sorted_table_aa.xlsx", project)
    hit_aa = m_aa.resolve("S1", aa_site)
    res_n = int(str(aa_site).split(":aa")[1])
    check("a residue column resolves to that codon on the sample's own reference",
          hit_aa is not None and hit_aa[0].startswith(f"{CONTIG}:")
          and "-" in hit_aa[0] and f"residue {res_n}" in hit_aa[1])
    check("the page's note says a residue is a place on the genome too",
          "aa<residue>" in m_aa.note())

    print("[a project defines a group by one defining SNP]")
    import vp1_groups  # noqa: E402
    gsite = f"{CONTIG}:{VP1_START + 2}"
    state = str(openpyxl.load_workbook(vp1 / "VP1_sorted_table_nt.xlsx",
                                       read_only=True).active.cell(
        row=2, column=3 + header_of(vp1 / "VP1_sorted_table_nt.xlsx")[2:].index(gsite)).value)
    added = vp1_groups.add(project, "GroupA", gsite, state, "splitting the lineage", "tester")
    check("the definition goes in the project's own file",
          added["filename"] == "vp1_groups.json" and (project / "vp1_groups.json").is_file())
    check("one position defines one group",
          _raises(lambda: vp1_groups.add(project, "GroupB", gsite, state, "", "tester")))
    check("and a name is used once",
          _raises(lambda: vp1_groups.add(project, "groupa", f"{CONTIG}:{VP1_START}", state, "", "tester")))
    check("a defining SNP is one base",
          _raises(lambda: vp1_groups.add(project, "GroupC", f"{CONTIG}:{VP1_START}", "AC", "", "tester")))
    check("the table page is told which site defines what",
          vp1_groups.defining(project) == {gsite: "GroupA"})
    summary = run_tables(run, lib)
    g = summary["groups"][0]
    check("the run matches the group and says who is in it",
          g["matched"] and g["members"] and all(
              str(openpyxl.load_workbook(vp1 / "VP1_sorted_table_nt.xlsx", read_only=True).active.cell(
                  row=2 + summary["rows"].index(n),
                  column=3 + header_of(vp1 / "VP1_sorted_table_nt.xlsx")[2:].index(gsite)).value) == state
              for n in g["members"]))
    check("the group gets its own tables, at both levels",
          all((vp1 / f"VP1_GroupA_{k}_table_{lv}.xlsx").is_file()
              for k in ("sorted", "cascade") for lv in ("nt", "aa")))
    ghead = header_of(vp1 / "VP1_GroupA_cascade_table_nt.xlsx")
    grows = list(openpyxl.load_workbook(vp1 / "VP1_GroupA_cascade_table_nt.xlsx",
                                        read_only=True).active.iter_rows(values_only=True))
    check("of its rows alone, and of the sites that vary WITHIN them",
          len(grows) - 1 == len(g["members"])
          and gsite not in ghead[2:])
    check("the run's own tables are untouched by the group",
          len(header_of(vp1 / "VP1_cascade_table_nt.xlsx")) > len(ghead))
    check("a group's table is still a VP1 table to the page",
          vp1_sites.TABLE_RE.match("VP1_GroupA_cascade_table_nt.xlsx") is not None)
    vp1_groups.add(project, "Nowhere", f"{CONTIG}:999999", "A", "", "tester")
    summary = run_tables(run, lib)
    missed = [x for x in summary["groups"] if x["name"] == "Nowhere"][0]
    check("a group whose site this run has no column for is reported, not passed over",
          missed["matched"] is False and not missed["members"])
    vp1_groups.remove(project, ["GroupA", "Nowhere"])
    summary = run_tables(run, lib)
    check("undefining the groups leaves the run as it was", summary["groups"] == [])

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
