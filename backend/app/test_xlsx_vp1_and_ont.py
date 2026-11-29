"""Two FMDV table shapes the preview has to read correctly.

  * A VP1 tree run's SNP table (`taxon`, `lineage / country / year`, then
    `nt460`-style site columns) is a SNP table for the clade filter, so a
    clade picked on the VP1 tree trims it; but its sites are alignment
    columns, not genome coordinates, so no cell is an IGV target and the
    page's locus map is empty.
  * An ONT sample's row is labelled `<sample>_nanopore_zc.vcf`. The row
    belongs to the Step 1 folder `<sample>`, which holds the BAM, so it is a
    full IGV target, not calls-only, and the clade filter matches it from a
    tree tip spelled either way.

Run directly:  python test_xlsx_vp1_and_ont.py
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import openpyxl
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import PatternFill

import xlsx_html

FAILS: list[str] = []


def check(actual, expected, label):
    ok = actual == expected
    print(f"  {'OK  ' if ok else 'FAIL'} {label}" + ("" if ok else f"\n        got:  {actual!r}\n        want: {expected!r}"))
    if not ok:
        FAILS.append(label)


def _fill(argb):
    return PatternFill(start_color=argb, end_color=argb, fill_type="solid")


def make_vp1_table(path: Path, taxa: list[str], sites: list[str]) -> None:
    """The shape bin/fmdv_vp1_tree.py writes: no root row, a text column
    beside the names, site headers `nt<pos>`, calls coloured by rule."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.cell(row=1, column=1, value="taxon")
    ws.cell(row=1, column=2, value="lineage / country / year")
    for c, site in enumerate(sites, start=3):
        ws.cell(row=1, column=c, value=site)
    for r, taxon in enumerate(taxa, start=2):
        ws.cell(row=r, column=1, value=taxon)
        ws.cell(row=r, column=2, value="sample" if r == 2 else "I")
        for c in range(3, 3 + len(sites)):
            ws.cell(row=r, column=c, value="A" if (r + c) % 2 else "G")
    rng = f"C2:{openpyxl.utils.get_column_letter(2 + len(sites))}{1 + len(taxa)}"
    for base, argb in (("A", "FF58FA82"), ("G", "FFF7FE2E")):
        ws.conditional_formatting.add(rng, CellIsRule(operator="equal", formula=[f'"{base}"'], fill=_fill(argb)))
    wb.save(path)
    wb.close()


def make_genome_table(path: Path, labels: list[str], cols: int) -> None:
    """A vsnp3 group table: `contig:pos` headers, a root row, sample rows."""
    wb = openpyxl.Workbook()
    ws = wb.active
    for c in range(2, cols + 1):
        ws.cell(row=1, column=c, value=f"KM268899:{1000 + c}")
    ws.cell(row=2, column=1, value="root")
    for c in range(2, cols + 1):
        ws.cell(row=2, column=c, value="C")
    for i, label in enumerate(labels, start=3):
        ws.cell(row=i, column=1, value=label)
        for c in range(2, cols + 1):
            ws.cell(row=i, column=c, value="A")
    rng = f"B3:{openpyxl.utils.get_column_letter(cols)}{2 + len(labels)}"
    ws.conditional_formatting.add(rng, CellIsRule(operator="equal", formula=['"A"'], fill=_fill("FF58FA82")))
    wb.save(path)
    wb.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="xlsx_vp1_ont_"))
    try:
        print("\n[the stem of an ONT row is the sample]")
        check(xlsx_html._strip_vcf_suffix("ETH-SAT1-002_nanopore_zc.vcf"), "ETH-SAT1-002", "label with vsnp3's suffixes")
        check(xlsx_html._strip_vcf_suffix("ETH-SAT1-002_nanopore"), "ETH-SAT1-002", "a tree tip the viewer already stripped")
        check(xlsx_html._strip_vcf_suffix("SAT1-NA_MT602086.1_zc.vcf"), "SAT1-NA_MT602086.1", "a library genome is untouched")

        print("\n[a VP1 table is a SNP table for the clade filter, with no IGV targets]")
        vp1 = tmp / "VP1_cascade_table_nt.xlsx"
        taxa = ["ETH-SAT1-002", "SAT1-I_KM268899", "SAT1-I_MN116689", "SAT1-X_MN275121"]
        sites = ["nt460", "nt51", "nt54", "nt148", "nt312"]
        make_vp1_table(vp1, taxa, sites)
        det = xlsx_html._detect_variant_table(openpyxl.load_workbook(vp1, read_only=True).active)
        check(det is not None and sorted(det["positions"].values()) == sorted(sites), True, "site columns detected")
        check(xlsx_html._igv_locus("nt460"), None, "a VP1 site is not an IGV locus")
        check(xlsx_html._igv_locus("KM268899:2847"), "KM268899:2847", "a genome site is")
        bams = {"ETH-SAT1-002"}
        w = xlsx_html.render_filtered_window(
            vp1, 1 + len(taxa), 2 + len(sites), None, "p", bams, set(),
            ["ETH-SAT1-002", "SAT1-I_KM268899"],
            xlsx_html.DEFAULT_MAX_CELLS, xlsx_html.DEFAULT_MAX_ROWS)
        f = w["filter"]
        check(f.get("ignored"), None, "the filter is applied, not ignored")
        check(f.get("matched"), 2, "both tips matched rows")
        check(w["shown_rows"], 3, "header + the two selected taxa")
        check(w["loci"], {}, "no locus for the page's IGV launcher")
        check(sum(r.count("xlsx-variant") for r in w["rows"]), 0, "no cell is an IGV target")
        page = xlsx_html.compose_page(w)
        check("Filtered to a tree clade" in page, True, "the page says it is filtered")
        full = xlsx_html.xlsx_to_html(vp1, project="p", samples_with_bams=bams, samples_with_vcfs=set())
        check('<a class="xlsx-igv-cell"' in full, False, "the full renderer draws no IGV anchors either")
        win = xlsx_html.render_window(
            vp1, 1 + len(taxa), 2 + len(sites), None, "p", bams, set(),
            xlsx_html.DEFAULT_MAX_CELLS, xlsx_html.DEFAULT_MAX_ROWS)
        check(sum(r.count("xlsx-variant") for r in win["rows"]), 0, "nor the streamed one")

        print("\n[an ONT row with a BAM is a full IGV target]")
        gen = tmp / "name-All_cascade1_table.xlsx"
        make_genome_table(gen, ["ETH-SAT1-002_nanopore_zc.vcf", "SAT1-NA_MT602086.1_zc.vcf"], 6)
        bams, vcfs = {"ETH-SAT1-002"}, {"ETH-SAT1-002_nanopore", "ETH-SAT1-002", "SAT1-NA_MT602086.1"}
        win = xlsx_html.render_window(gen, 4, 6, None, "p", bams, vcfs,
                                      xlsx_html.DEFAULT_MAX_CELLS, xlsx_html.DEFAULT_MAX_ROWS)
        check(win["row_samples"], ["", "", "ETH-SAT1-002", "SAT1-NA_MT602086.1"], "rows resolve to the sample and the genome")
        check(win["calls_only"], ["SAT1-NA_MT602086.1"], "only the VCF-only genome is calls-only")
        check(win["unlinked"], [], "nothing is unlinked")
        check(win["rows"][2].count("xlsx-igv-calls-only"), 0, "the ONT row's cells are plain IGV targets")
        check(win["rows"][2].count("xlsx-variant"), 5, "all five calls of the ONT row are targets")
        w = xlsx_html.render_filtered_window(
            gen, 4, 6, None, "p", bams, vcfs, ["ETH-SAT1-002_nanopore"],
            xlsx_html.DEFAULT_MAX_CELLS, xlsx_html.DEFAULT_MAX_ROWS)
        check(w["filter"]["matched"], 1, "a tip spelled with _nanopore matches the row")
        check(w["row_samples"], ["", "", "ETH-SAT1-002"], "and the row carries the sample's stem")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILS:
        print(f"\n{len(FAILS)} failure(s)")
        return 1
    print("\ntest_xlsx_vp1_and_ont: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
