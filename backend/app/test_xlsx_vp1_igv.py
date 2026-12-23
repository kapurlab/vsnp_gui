"""A VP1 table cell opens IGV on the sample's own reference (vp1_sites).

The table's `nt<pos>` numbers the first row's VP1 with gaps removed; a
sample's VP1 is the slice of its reference-length consensus named in its
VP1 FASTA header. So a cell of a sample row maps through the alignment to
one base of that sample's reference, and the three renderers mark it as an
IGV target carrying that locus. Rows that are not project samples stay
plain.

Run directly:  python test_xlsx_vp1_igv.py
"""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import openpyxl
from openpyxl.styles import PatternFill

import vp1_sites
import xlsx_html

FAILS: list[str] = []


def check(actual, expected, label):
    ok = actual == expected
    print(f"  {'OK  ' if ok else 'FAIL'} {label}" + ("" if ok else f"\n        got:  {actual!r}\n        want: {expected!r}"))
    if not ok:
        FAILS.append(label)


def write_table(path: Path, header: list[str], rows: list[list[str]]) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(header)
    for r in rows:
        ws.append(r)
    fill = PatternFill(start_color="FF58FA82", end_color="FF58FA82", fill_type="solid")
    for ri in range(2, len(rows) + 2):
        for ci in range(3, len(header) + 1):
            ws.cell(row=ri, column=ci).fill = fill
    wb.save(path)
    wb.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="xlsx_vp1_igv_"))
    try:
        proj = tmp / "proj"
        s1 = proj / "step1" / "S1"
        (s1 / "alignment_SAT2-XIV_ACC1").mkdir(parents=True)
        (s1 / "S1_VP1.fasta").write_text(">S1 VP1 ACC1:3001-3012\nACGTACGTACGT\n")
        run = proj / "step2" / "2026-01-01_00-00-00_VP1-tree-SAT2" / "VP1"
        run.mkdir(parents=True)
        # S1 has 12 bases over 14 columns, with gaps at columns 9 and 10.
        (run / "VP1_aligned.fasta").write_text(
            ">S1\nACGTACGT--ACGT\n>L1 lineage record\nACGAACGTTTACGT\n>L2\nACGTACGTTTACGA\n")
        nt = run / "VP1_cascade_table_nt.xlsx"
        write_table(nt, ["taxon", "lineage / country / year", "nt4", "nt12"],
                    [["S1", "sample", "T", "T"], ["L1", "I EGYPT 2018", "A", "T"], ["L2", "I", "T", "A"]])
        aa = run / "VP1_sorted_table_aa.xlsx"
        write_table(aa, ["taxon", "lineage / country / year", "aa2", "aa4"],
                    [["S1", "sample", "Y", "T"], ["L1", "I", "N", "L"], ["L2", "I", "Y", "L"]])

        print("\n[the resolver maps a sample's cell and leaves other rows alone]")
        m = vp1_sites.for_table(nt, proj)
        check(m is not None, True, "a VP1 table beside its alignment gets a map")
        check(vp1_sites.for_table(proj / "step2" / "name-All_cascade1_table.xlsx", proj), None, "any other table does not")
        check(m.resolve("S1", "nt4"), ("ACC1:3004", "VP1 base 4 of S1: ACC1:3004 on its reference SAT2-XIV_ACC1"), "nt4 of S1")
        check(m.resolve("S1", "nt12")[0], "ACC1:3012", "nt12 of S1, past the gap columns")
        check(m.resolve("L1", "nt4"), None, "a library row has no reads here")
        check(m.resolve("S1", "nt99"), None, "a position S1 does not have")
        check(m.resolve("S1", "KM268899:2847"), None, "a genome site is not this map's to answer")
        am = vp1_sites.for_table(aa, proj)
        check(am.resolve("S1", "aa2"), ("ACC1:3004-3006", "VP1 codon 2 of S1, bases 4 to 6: ACC1:3004-3006 on its reference SAT2-XIV_ACC1"), "codon 2 spans bases 4 to 6")
        check(am.resolve("S1", "aa4")[0], "ACC1:3009-3010", "codon 4 starts on a gap column and keeps the two bases S1 has there")
        fp = m.fingerprint()
        check(fp.startswith("vp1:") and len(fp) > 8, True, "the map has a cache fingerprint")

        bams = {"S1"}
        print("\n[the full renderer links the sample's cells to its own reference]")
        full = xlsx_html.xlsx_to_html(nt, project="p", samples_with_bams=bams, samples_with_vcfs=set(),
                                      site_resolver=m.resolve)
        check(full.count('<a class="xlsx-igv-cell"'), 2, "two anchors: S1's two cells")
        check("tracks=p:S1&amp;locus=ACC1%3A3004" in full, True, "the first opens S1 at ACC1:3004")
        check("VP1 base 12 of S1" in full, True, "the hover text names the VP1 base")
        check('<span class="xlsx-igv-disabled"' in full, False, "library rows are plain, not greyed out as missing data")

        print("\n[the page bar says what the site headers count along]")
        note = m.note()
        check("S1's VP1" in note and "not coordinates on a reference genome" in note, True,
              "the note names the row the numbering follows and denies it is a genome coordinate")
        noted = xlsx_html.xlsx_to_html(nt, project="p", samples_with_bams=bams, samples_with_vcfs=set(),
                                       site_resolver=m.resolve, site_note=note)
        check("S1&#x27;s VP1" in noted or "S1's VP1" in noted, True, "and it reaches the page")
        check("S1" in xlsx_html.view_controls({}, [], note), True,
              "a VP1 table has no loci, and the note still goes out")

        print("\n[the streamed renderer puts the locus on the cell]")
        win = xlsx_html.render_window(nt, 4, 4, None, "p", bams, set(),
                                      xlsx_html.DEFAULT_MAX_CELLS, xlsx_html.DEFAULT_MAX_ROWS,
                                      site_resolver=m.resolve)
        s1_row = win["rows"][1]
        check(s1_row.count("xlsx-variant"), 2, "S1's two cells are IGV targets")
        check('data-locus="ACC1:3004"' in s1_row and 'data-locus="ACC1:3012"' in s1_row, True, "each carries its own locus")
        check("title=\"VP1 base 4 of S1" in s1_row, True, "and its hover text")
        check(win["rows"][2].count("xlsx-variant") + win["rows"][3].count("xlsx-variant"), 0, "library rows are not targets")
        check(win["loci"], {}, "the column map stays empty: the locus is per cell")
        page = xlsx_html.compose_page(win)
        check('td.getAttribute("data-locus")' in page, True, "the click handler reads the cell's locus")

        print("\n[the clade-filtered renderer does the same]")
        w = xlsx_html.render_filtered_window(nt, 4, 4, None, "p", bams, set(), ["S1", "L2"],
                                             xlsx_html.DEFAULT_MAX_CELLS, xlsx_html.DEFAULT_MAX_ROWS,
                                             site_resolver=m.resolve)
        check(w["filter"]["matched"], 2, "both rows kept")
        kept = "".join(w["rows"])
        check(kept.count('data-locus="ACC1:'), 2, "S1's cells carry loci, L2's do not")

        print("\n[without a resolver a VP1 table has no IGV targets, as before]")
        plain = xlsx_html.xlsx_to_html(nt, project="p", samples_with_bams=bams, samples_with_vcfs=set())
        check('<a class="xlsx-igv-cell"' in plain, False, "no anchors")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILS:
        print(f"\n{len(FAILS)} failure(s)")
        return 1
    print("\ntest_xlsx_vp1_igv: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
