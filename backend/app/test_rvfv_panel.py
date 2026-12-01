"""The RVFV Gn panel builder, offline.

bin/rvfv_reflib.py builds the panel from two pinned public files, by content
digest, and re-derives the marker interval from the alignment rather than
trusting a constant. These tests run on a fixture alignment of the same shape,
with the pinned digests patched to the fixture's own, so nothing here touches
the network.

What they pin:
  * the marker interval comes out of the alignment's called columns;
  * an alignment that is ragged, gapped inside the marker, or called in two
    blocks is refused rather than averaged over;
  * a file whose digest is not the pinned one is refused;
  * the manifest carries the label, the scheme and where the label came from,
    for every record;
  * the panel's version document counts records, distinct sequences and
    lineages, and digests the panel itself;
  * a label that disagrees between the alignment and the lineage table stops
    the build, since one of the two is wrong.

    <conda>/bin/python backend/app/test_rvfv_panel.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "bin"))

import rvfv_reflib as reflib                              # noqa: E402

FAILS = []

MARKER_COLUMNS = 3885
START, END = 816, 1305
LENGTH = END - START + 1


def check(got, want, what):
    if got != want:
        FAILS.append(f"{what}\n    got:  {got!r}\n    want: {want!r}")


def fails_with(fn, fragment, what):
    try:
        fn()
    except SystemExit as exc:
        if fragment not in str(exc):
            FAILS.append(f"{what}\n    got:  {exc}\n    want it to mention: {fragment!r}")
        return
    FAILS.append(f"{what}\n    got:  no refusal\n    want: a refusal mentioning {fragment!r}")


def marker(seq: str, start: int = START, columns: int = MARKER_COLUMNS) -> str:
    """One record of the fixture alignment: the marker at its columns, gaps
    everywhere else, as the public file is shaped."""
    return "-" * (start - 1) + seq + "-" * (columns - start + 1 - len(seq))


def body(tag: str, length: int = LENGTH) -> str:
    """A marker-length sequence whose bases differ by tag, so records are
    distinct without being random."""
    pattern = ("ACGT" + tag) * length
    return pattern[:length].upper().replace(" ", "A")


FIXTURE = (("NC_014396", "A", body("AA")), ("HM587040", "A", body("AC")),
           ("DQ380196", "C", body("CA")), ("JF311378", "C", body("CC")),
           ("DQ380191", "K", body("KA")))


def alignment_text(records=FIXTURE, **kw) -> str:
    return "".join(f">{acc}|{lin}\n{marker(seq, **kw)}\n" for acc, lin, seq in records)


TABLE = ("isolate,year,country,source,lineage,accession\n"
         "ZH-548,1977,Egypt,Human,A,NC_014396\n"
         "MgH824,1979,Madagascar,Human,A,HM587040\n"
         "9800523,1998,Kenya,Human,C,DQ380196\n"
         "Entebbe 44,1944,Uganda,Mosquito,K,DQ380191\n")


def with_fixture(alignment: str, table: str = TABLE):
    """A temp library, the two fixture files, and the module's pinned digests
    replaced by the fixtures' own. Returns (lib, alignment path, table path,
    restore callable)."""
    tmp = Path(tempfile.mkdtemp(prefix="rvfv_panel_"))
    apath, tpath = tmp / "alignment.fasta", tmp / "lineages.csv"
    apath.write_text(alignment)
    tpath.write_text(table)
    old = dict(reflib.PANEL_ALIGNMENT), dict(reflib.LINEAGE_TABLE)
    reflib.PANEL_ALIGNMENT["blob"] = reflib.git_blob_digest(apath.read_bytes())
    reflib.LINEAGE_TABLE["blob"] = reflib.git_blob_digest(tpath.read_bytes())

    def restore():
        reflib.PANEL_ALIGNMENT.clear(); reflib.PANEL_ALIGNMENT.update(old[0])
        reflib.LINEAGE_TABLE.clear(); reflib.LINEAGE_TABLE.update(old[1])
    return tmp / "lib", apath, tpath, restore


def test_the_marker_interval_comes_out_of_the_alignment():
    recs = reflib.read_fasta_text(alignment_text())
    got = reflib.marker_from_alignment(recs)
    check((got["start"], got["end"], got["length"]), (START, END, LENGTH),
          "the called columns are the marker")
    check(got["alignment_columns"], MARKER_COLUMNS, "the alignment's width is recorded")
    check(got["chrom"], "NC_014396", "on the M segment of the coordinate reference")
    check(got["segment"], "M", "the segment is named")
    check(reflib.PANEL_ALIGNMENT["blob"] in got["derived_from"], True,
          "and the file it was derived from is pinned in the record")


def test_a_malformed_alignment_is_refused():
    ragged = alignment_text()[:-20]
    fails_with(lambda: reflib.marker_from_alignment(reflib.read_fasta_text(ragged)),
               "ragged", "a short record is a ragged alignment")
    # A gap inside the marker: one record 489 bases long over a 490 interval.
    holed = [(acc, lin, seq if i else seq[:10] + "-" + seq[11:]) for i, (acc, lin, seq) in enumerate(FIXTURE)]
    fails_with(lambda: reflib.marker_from_alignment(reflib.read_fasta_text(alignment_text(holed))),
               "gap inside the marker", "a gap inside the marker is refused")
    two_blocks = [(acc, lin, marker(seq) if i else marker(seq)[:3000] + "ACGT" + marker(seq)[3004:])
                  for i, (acc, lin, seq) in enumerate(FIXTURE)]
    text = "".join(f">{acc}|{lin}\n{seq}\n" for acc, lin, seq in two_blocks)
    fails_with(lambda: reflib.marker_from_alignment(reflib.read_fasta_text(text)),
               "not one block", "two called blocks are refused")
    fails_with(lambda: reflib.marker_from_alignment([]), "no records", "an empty alignment is refused")


def test_a_file_that_is_not_the_pinned_one_is_refused():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "x.fasta"
        p.write_text(">a|A\nACGT\n")
        fails_with(lambda: reflib.fetch_blob({"blob": "0" * 40}, p), "is not the pinned",
                   "a digest mismatch refuses the build")
        spec = {"blob": reflib.git_blob_digest(p.read_bytes())}
        check(reflib.fetch_blob(spec, p), b">a|A\nACGT\n", "the matching file is read")


def test_the_panel_and_its_manifest():
    lib, apath, tpath, restore = with_fixture(alignment_text())
    try:
        doc = reflib.build_panel(lib, apath, tpath)
        panel = reflib.read_fasta_text((lib / "panels" / "gn.fasta").read_text())
        check([n for n, _ in panel],
              ["A_NC_014396", "A_HM587040", "C_DQ380196", "C_JF311378", "K_DQ380191"],
              "the panel header is lineage then accession, in the alignment's order")
        check({len(s) for _, s in panel}, {LENGTH}, "every record is the marker's length, gaps stripped")
        rows = reflib.read_manifest(lib)
        check([r["lineage"] for r in rows], ["A", "A", "C", "C", "K"], "the labels come from the headers")
        check({r["scheme"] for r in rows}, {"Grobbelaar A-O"}, "every row names the scheme")
        check(list(rows[0].keys()), list(reflib.MANIFEST_COLUMNS), "the manifest's columns")
        check(rows[0]["isolate"], "ZH-548", "metadata is filled from the lineage table")
        check(rows[2]["country"], "Kenya", "for every accession the table knows")
        check(rows[3]["isolate"], "", "and left empty for one it does not")
        check(reflib.PANEL_ALIGNMENT["blob"] in rows[0]["label_source"], True,
              "each label records the file it came from")
        check((doc["records"], doc["distinct_sequences"], doc["lineages"]),
              (5, 5, {"A": 2, "C": 2, "K": 1}), "the version document counts the panel")
        check(doc["digest"], reflib.git_blob_digest((lib / "panels" / "gn.fasta").read_bytes()),
              "and digests the panel file itself")
        check(doc["marker"]["start"], START, "the marker interval is in the version document")
        check(len(doc["sources"]), 2, "both pinned sources are recorded")
        saved = json.loads((lib / "marker.json").read_text())
        check((saved["start"], saved["end"]), (START, END), "marker.json is written for the consensus step")
        check("called columns" in saved["derivation"], True, "with how the interval was derived")
    finally:
        restore()


def test_identical_records_are_counted_as_such():
    twins = list(FIXTURE) + [("HM587041", "A", FIXTURE[0][2])]
    lib, apath, tpath, restore = with_fixture(alignment_text(twins))
    try:
        doc = reflib.build_panel(lib, apath, tpath)
        check((doc["records"], doc["distinct_sequences"]), (6, 5),
              "six records, five distinct sequences, so the benchmark can withhold copies together")
    finally:
        restore()


def test_a_label_that_disagrees_stops_the_build():
    bad_table = TABLE.replace("9800523,1998,Kenya,Human,C,DQ380196", "9800523,1998,Kenya,Human,E,DQ380196")
    lib, apath, tpath, restore = with_fixture(alignment_text(), bad_table)
    try:
        fails_with(lambda: reflib.build_panel(lib, apath, tpath), "is C in the alignment and E in the table",
                   "two published labels for one accession stop the build")
    finally:
        restore()


def test_a_header_without_a_lineage_stops_the_build():
    text = alignment_text().replace(">NC_014396|A", ">NC_014396")
    lib, apath, tpath, restore = with_fixture(text)
    try:
        fails_with(lambda: reflib.build_panel(lib, apath, tpath), "ACCESSION|LINEAGE",
                   "an unlabelled header is refused")
    finally:
        restore()


def test_an_accession_twice_stops_the_build():
    text = alignment_text(list(FIXTURE) + [("NC_014396", "A", body("ZZ"))])
    lib, apath, tpath, restore = with_fixture(text)
    try:
        fails_with(lambda: reflib.build_panel(lib, apath, tpath), "appears twice",
                   "one accession with two sequences is refused")
    finally:
        restore()


def test_names_round_trip():
    check(reflib.panel_name("DQ380196", "C"), "C_DQ380196", "the panel name")
    check(reflib.lineage_of_name("C_DQ380196"), "C", "the lineage reads back")
    check(reflib.accession_of_name("C_DQ380196"), "DQ380196", "and so does the accession")
    check(reflib.lineage_of_name("DQ380196"), "", "a name with no lineage has none")
    check(reflib.accession_of_name("DQ380196"), "DQ380196", "and is all accession")


def test_the_lineage_table_is_read_by_accession():
    rows = reflib.lineage_table(TABLE.encode())
    check(sorted(rows), ["DQ380191", "DQ380196", "HM587040", "NC_014396"], "keyed by accession")
    check(rows["DQ380191"]["isolate"], "Entebbe 44", "with the isolate")
    check(rows["DQ380191"]["lineage"], "K",
          "and the label of this scheme, which for this isolate differs from the other published scheme")


def test_the_three_isolates_and_the_reference():
    check([i["safe"] for i in reflib.ISOLATES],
          ["RVFV_A_ZH-548", "RVFV_C_9800523", "RVFV_K_Entebbe-44"], "the isolates the review settles on")
    check(reflib.REFERENCE, "RVFV_A_ZH-548", "the coordinate reference is the first")
    check([i["segments"]["M"] for i in reflib.ISOLATES], ["NC_014396", "DQ380196", "DQ380191"],
          "each row's M accession")
    check({tuple(sorted(i["segments"])) for i in reflib.ISOLATES}, {("L", "M", "S")},
          "every isolate carries all three segments")


def test_the_marker_cut_puts_back_what_blastn_trimmed():
    """blastn ends an alignment at a mismatch, so a record whose last marker
    bases differ from the reference's reports a short alignment. The cut has to
    be extended by the query offsets or every such record is refused as "not
    the marker's length" (which is what happened to the first 218 published
    accessions tried). Needs BLAST+; skipped without it."""
    import shutil
    blastn = shutil.which("blastn")
    if not blastn:
        return
    # A non-repetitive marker, fixed but not patterned: blastn splits a
    # repeating sequence into several short alignments, which would test the
    # fixture rather than the cut.
    import random
    rnd = random.Random(20261201)
    ref = "".join(rnd.choice("ACGT") for _ in range(LENGTH))
    # A record carrying the marker at an offset, with both end bases changed.
    flank_left, flank_right = "".join(rnd.choice("ACGT") for _ in range(120)), \
        "".join(rnd.choice("ACGT") for _ in range(60))
    swap = {"A": "C", "C": "A", "G": "T", "T": "G"}
    inner = swap[ref[0]] + ref[1:-1] + swap[ref[-1]]
    record = flank_left + inner + flank_right
    cut = reflib.cut_marker(record, ref, blastn)
    check(cut is not None, True, "a record whose marker ends differ is still cut")
    if cut:
        piece, hit = cut
        check(len(piece), len(ref), "the cut is the marker's full length, not the aligned length")
        check(piece, inner, "and it is the record's own marker, end bases included")
        check((hit["start"], hit["end"]), (121, 120 + len(ref)), "at the interval it occupies")
        check(hit["aligned"] < len(ref), True, "while the alignment itself was shorter")
        check(hit["extended"], len(ref) - hit["aligned"], "and the shortfall is recorded")
    # The reverse complement of the same record must give the same marker back.
    rc = record.translate(reflib._REVCOMP)[::-1]
    cut_rc = reflib.cut_marker(rc, ref, blastn)
    check(cut_rc is not None and cut_rc[0] == inner, True,
          "a record deposited on the other strand yields the same marker")
    if cut_rc:
        check(cut_rc[1]["strand"], "minus", "and says which strand it came from")
    # A record that stops inside the marker cannot be cut.
    check(reflib.cut_marker(flank_left + inner[:200], ref, blastn), None,
          "a record that ends inside the marker is refused")
    check(reflib.cut_marker("ACGT" * 50, ref, blastn), None, "and so is one the marker does not hit")


def test_zz_no_failures():
    assert not FAILS, "\n".join(FAILS)


if __name__ == "__main__":
    for fn in sorted([v for k, v in list(globals().items())
                      if k.startswith("test_") and k != "test_zz_no_failures"],
                     key=lambda f: f.__code__.co_firstlineno):
        fn()
    if FAILS:
        print(f"FAIL — {len(FAILS)} assertion(s)")
        for f in FAILS:
            print("  " + f)
        sys.exit(1)
    print("ok — RVFV panel builder")
