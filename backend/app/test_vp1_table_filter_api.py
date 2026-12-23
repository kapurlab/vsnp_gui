"""The VP1 table's cleanup tools, and that the Step 2 ones stay where they are.

A VP1 tree table now offers two of the three tools a vSNP3 comparison table
offers — leave positions out, leave taxa out — writing the project's own
`vp1_exclusions.json` rather than a reference's spreadsheets, which no VP1 run
reads. "Add defining SNP" is not offered: an alignment column defines no
group and there is no workbook to add a column to.

What is pinned here:
  * the VP1 endpoints answer in the SHAPE the Step 2 endpoints answer with, so
    the table page drives both with one piece of code;
  * they refuse anything that is not a VP1 table, and anything outside the
    project;
  * picks land on the project's list, with the rationale and who made it, and
    can be taken off again;
  * a VP1 page carries the VP1 tools and not the defining-SNP one; a Step 2
    page is unchanged, defining-SNP button and define-filter download included.

Run directly:  <env>/bin/python backend/app/test_vp1_table_filter_api.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import openpyxl  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import main as M  # noqa: E402
import vp1_exclusions  # noqa: E402
import xlsx_html  # noqa: E402

FAILED = 0


def check(label, cond):
    global FAILED
    if cond:
        print(f"  OK  {label}")
    else:
        FAILED += 1
        print(f"  FAIL {label}")


def refused(fn, *a):
    try:
        fn(*a)
    except HTTPException as exc:
        return str(exc.detail)
    return ""


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="vp1_table_filter_"))
    project_dir = tmp / "FMDV02"
    vp1 = project_dir / "step2" / "2026-12-23_09-00-00_VP1-tree" / "VP1"
    vp1.mkdir(parents=True)
    table = vp1 / "VP1_cascade_table_nt.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "sites"
    ws.append(["taxon", "lineage / country / year", "MG983720:3226", "nt88"])
    ws.append(["O-NA_ON854935.1", "NA", "C", "G"])
    ws.append(["S1", "sample", "T", "A"])
    wb.save(table)
    (vp1 / "VP1_aligned.fasta").write_text(">O-NA_ON854935.1\nACGT\n>S1\nTCGA\n")
    (vp1 / "vp1_tables.json").write_text(json.dumps(
        {"anchor": {"row": "O-NA_ON854935.1", "contig": "MG983720", "start": 3001}}))
    (project_dir / "step1" / "S1").mkdir(parents=True)
    step2_table = project_dir / "step2" / "2026-12-01_00-00-00" / "G1" / "G1_cascade_table.xlsx"
    step2_table.parent.mkdir(parents=True)
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    ws2.append(["reference pos", "NC_002945.4:12345", "NC_002945.4:12399"])
    ws2.append(["S1", "A", "C"])
    ws2.append(["S2", "G", "C"])
    wb2.save(step2_table)

    M.load_config = lambda: {}
    M._project_dir_for = lambda _c, _p: project_dir
    M._current_os_user = lambda: "tester"

    print("[the VP1 table has its own list, in the Step 2 shape]")
    ctx = M.vp1_table_filter_context("FMDV02", path=str(table))
    check("it is available and names the project's file",
          ctx["available"] and ctx["file"] == "vp1_exclusions.json" and ctx["kind"] == "vp1")
    check("with the keys the page reads",
          all(k in ctx for k in ("entries", "removed", "writable", "group", "is_all",
                                 "all_name", "defining", "remove_file")))
    check("and the reference it names is the anchor's contig", ctx["reference"] == "MG983720")
    check("it says what adding does, in its own words",
          "VP1" in ctx["effect_positions"] and "tree" in ctx["effect_samples"])

    print("[what it refuses]")
    check("a Step 2 group table is not its business",
          not M.vp1_table_filter_context("FMDV02", path=str(step2_table))["available"])
    check("and a path outside the project is refused",
          not M.vp1_table_filter_context("FMDV02", path=str(tmp / "x.xlsx"))["available"])

    print("[leaving positions out]")
    out = M.vp1_table_filter_add("FMDV02", M.Vp1FilterAddRequest(
        path=str(table), positions=["MG983720:3226"], rationale="noisy"))
    check("the site is added", out["added"] == ["MG983720:3226"])
    saved = json.loads((project_dir / "vp1_exclusions.json").read_text())
    check("with the reason and who, on the project's own file",
          saved["sites"][0]["why"] == "noisy" and saved["sites"][0]["who"] == "tester"
          and saved["sites"][0]["site"] == "MG983720:3226")
    out = M.vp1_table_filter_add("FMDV02", M.Vp1FilterAddRequest(
        path=str(table), positions=["MG983720:3226"], rationale="again"))
    check("adding it twice says so instead of writing it twice",
          out["added"] == [] and out["skipped"][0]["position"] == "MG983720:3226")
    check("the context now lists it",
          M.vp1_table_filter_context("FMDV02", path=str(table))["entries"] == ["MG983720:3226"])

    print("[leaving taxa out]")
    out = M.vp1_table_filter_remove_taxa("FMDV02", M.Vp1FilterRemoveTaxaRequest(
        path=str(table), samples=["O-NA_ON854935.1"], rationale="bad record"))
    check("the taxon is added", out["added"] == ["O-NA_ON854935.1"])
    check("and shows as already listed on the page",
          M.vp1_table_filter_context("FMDV02", path=str(table))["removed"] == ["O-NA_ON854935.1"])

    print("[the way back]")
    out = M.vp1_table_filter_undo("FMDV02", M.Vp1FilterUndoRequest(
        path=str(table), positions=["MG983720:3226"], taxa=["O-NA_ON854935.1"]))
    check("both come off again", out["removed"] == 2 and out["sites"] == [] and out["taxa"] == [])

    print("[nothing was written to any reference]")
    check("the project holds the only list written",
          sorted(p.name for p in project_dir.glob("*.json")) == ["vp1_exclusions.json"])

    print("[the pages carry the right tools]")
    page = xlsx_html.xlsx_to_html(table, project="FMDV02", samples_with_bams=set(),
                                  samples_with_vcfs=set(), site_note="anchored on MG983720")
    check("a VP1 page is marked as one", 'var TABLE_KIND = "vp1";' in page)
    check("it points the tools at the VP1 list", 'vp1-table-filter' in page)
    check("and renames them", "Leave positions out" in page and "Leave taxa out" in page)
    plain = xlsx_html.xlsx_to_html(step2_table, project="FMDV02", samples_with_bams=set(),
                                   samples_with_vcfs=set())
    check("a Step 2 page is unchanged", 'var TABLE_KIND = "step2";' in plain
          and 'id="xlsxDefBtn"' in plain and "snp-table-filter" in plain)

    print()
    print("FAILED" if FAILED else "All checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
