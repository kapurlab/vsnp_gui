"""Editing and removing reference-workbook entries from the browser.

The Reference Editor lists the metadata, the remove list and one group's
filter positions, and lets a person change or take out an entry, as an
alternative to editing the workbook in Excel. What is pinned here:

  - an edit names the Excel row it was shown AND what that row held, and
    lands there; if the file moved, it finds the entry elsewhere, and refuses
    when it cannot be sure (missing, or there twice);
  - it writes only the cells it owns: a lab's own columns, other rows, other
    columns and other sheets come through value for value;
  - removing a list row closes the gap (vsnp3 reads a blank remove-list row as
    "nan"), unless the row holds notes, which stay; a sheet openpyxl cannot
    shift rows in safely is cleared, never shifted;
  - removing a filter position closes up that column only;
  - every change is archived and audited, a duplicate or a blank is refused,
    and a mutator whose result differs from the edit is refused and the
    original put back.

Run directly:  <conda>/bin/python backend/app/test_ref_edit_in_browser.py
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import openpyxl  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import main as M  # noqa: E402

FAILED = 0


def check(label, cond):
    global FAILED
    if cond:
        print(f"  OK  {label}")
    else:
        FAILED += 1
        print(f"  FAIL {label}")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cells(path: Path, sheet=0):
    ws = openpyxl.load_workbook(path).worksheets[sheet]
    return {(c.row, c.column): c.value
            for row in ws.iter_rows() for c in row if c.value is not None}


def refused(fn, *words):
    try:
        fn()
    except HTTPException as exc:
        return all(w in str(exc.detail) for w in words)
    return False


def write_book(path: Path, rows, extra_sheet=True):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r, row in enumerate(rows, start=1):
        for c, v in enumerate(row, start=1):
            if v is not None:
                ws.cell(row=r, column=c, value=v)
    if extra_sheet:
        wb.create_sheet("lab notes")["A1"] = "primer lot 44"
    wb.save(path)


def last_audit(out):
    return json.loads(Path(out["audit_log"]).read_text().splitlines()[-1])


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ref_edit_browser_"))
    ref_dir = tmp / "references" / "REF1"
    ref_dir.mkdir(parents=True)
    M.load_config = lambda: {"vsnp3_path": str(tmp / "vsnp3")}
    M.list_references = lambda _p=None: [{"name": "REF1", "path": str(ref_dir)}]
    M._ref_dir_or_404 = lambda _name: ref_dir
    M._current_os_user = lambda: "tester"
    M._T39_SHARED_AUDIT_PATH = tmp / "audit" / "reference-changes.jsonl"

    # ================================================================ metadata
    meta = ref_dir / "REF1_metadata.xlsx"
    write_book(meta, [
        ["SAMPLE-001", "Label-1", "note one"],
        ["SAMPLE-002", "Label-2", None],
        ["SAMPLE-003", "Label-3", "note three"],
        ["SAMPLE-004", "Label-4", None],
        [None, None, "trailing note"],
    ])
    print("[metadata: the list carries each row]")
    got = M.ref_get_metadata("REF1")
    rows = {r["original"]: r for r in got["rows"]}
    check("rows are numbered as Excel numbers them",
          [r["row"] for r in got["rows"]] == [1, 2, 3, 4])
    check("a row with notes past column B says so",
          rows["SAMPLE-001"]["more"] and not rows["SAMPLE-002"]["more"])

    print("[metadata: edit a label and a name in place]")
    before = sha(meta)
    out = M.ref_metadata_edit_row("REF1", M.MetadataEditRowRequest(
        row=2, original="SAMPLE-002", display_name="Label-2",
        new_original="SAMPLE-002b", new_display_name="Label-2 corrected"))
    after = cells(meta)
    check("both cells changed", after[(2, 1)] == "SAMPLE-002b"
          and after[(2, 2)] == "Label-2 corrected")
    check("the notes and other rows are untouched",
          after[(1, 3)] == "note one" and after[(3, 3)] == "note three"
          and after[(5, 3)] == "trailing note")
    check("the other sheet survived",
          openpyxl.load_workbook(meta)["lab notes"]["A1"].value == "primer lot 44")
    check("archived and audited",
          sha(Path(out["archived_old"])) == before
          and last_audit(out)["action"] == "metadata_edit_row"
          and last_audit(out)["now"] == ["SAMPLE-002b", "Label-2 corrected"])

    print("[metadata: an edit finds its row when the file moved, and refuses when unsure]")
    out = M.ref_metadata_edit_row("REF1", M.MetadataEditRowRequest(
        row=9, original="SAMPLE-003", display_name="Label-3",
        new_original="SAMPLE-003", new_display_name="Label-3x"))
    check("a stale row number still reaches the one row holding that entry",
          cells(meta)[(3, 2)] == "Label-3x" and out["row"] == 3)
    gone_sha = sha(meta)
    check("an entry that is no longer there is refused",
          refused(lambda: M.ref_metadata_edit_row("REF1", M.MetadataEditRowRequest(
              row=3, original="SAMPLE-003", display_name="Label-3",
              new_original="SAMPLE-003", new_display_name="other")), "changed since"))
    check("a name another row already has is refused",
          refused(lambda: M.ref_metadata_edit_row("REF1", M.MetadataEditRowRequest(
              row=3, original="SAMPLE-003", display_name="Label-3x",
              new_original="SAMPLE-001", new_display_name="dup")), "already in"))
    check("a blank label is refused, pointing at Remove",
          refused(lambda: M.ref_metadata_edit_row("REF1", M.MetadataEditRowRequest(
              row=3, original="SAMPLE-003", display_name="Label-3x",
              new_original="SAMPLE-003", new_display_name=" ")), "Remove"))
    check("...and none of the refusals wrote anything", sha(meta) == gone_sha)
    hist = sorted((ref_dir / ".history").iterdir())
    check("...nor left an archive copy behind for an edit that never happened",
          len(hist) == 2)

    print("[metadata: removing rows]")
    out = M.ref_metadata_remove_rows("REF1", M.MetadataRemoveRowsRequest(
        rows=[{"row": 2, "original": "SAMPLE-002b", "display_name": "Label-2 corrected"},
              {"row": 1, "original": "SAMPLE-001", "display_name": "Label-1"}],
        rationale="duplicates"))
    after = cells(meta)
    check("a row holding nothing else is deleted and the rest move up with their notes",
          after[(2, 1)] == "SAMPLE-003" and after[(2, 3)] == "note three"
          and after[(3, 1)] == "SAMPLE-004" and after[(4, 3)] == "trailing note")
    check("a row holding the lab's note keeps the note; only A and B are emptied",
          (1, 1) not in after and (1, 2) not in after and after[(1, 3)] == "note one")
    check("the summary says which was which",
          out["deleted_rows"] == [2] and out["cleared_rows"] == [1])
    check("a removal needs a rationale",
          refused(lambda: M.ref_metadata_remove_rows("REF1", M.MetadataRemoveRowsRequest(
              rows=[{"row": 2, "original": "SAMPLE-003", "display_name": "Label-3x"}],
              rationale=" ")), "rationale"))

    # ====================================================== remove_from_analysis
    rm = ref_dir / "REF1_remove_from_analysis.xlsx"
    write_book(rm, [["SAMPLE-010", "contaminated"], ["SAMPLE-011"], ["Label-4"],
                    ["SAMPLE-013"]])
    print("[remove list: entries carry their row and their metadata label]")
    ent = M.ref_remove_entries("REF1")
    by = {e["name"]: e for e in ent["entries"]}
    check("rows as Excel numbers them", [e["row"] for e in ent["entries"]] == [1, 2, 3, 4])
    check("a metadata display name is flagged as removing nothing",
          not by["Label-4"]["effective"] and by["Label-4"]["stored"] == "SAMPLE-004")

    print("[remove list: renaming an entry]")
    out = M.ref_remove_edit_entry("REF1", M.RemoveEntryEditRequest(
        row=3, name="Label-4", new_name="Label-3x", rationale="wrong sample"))
    check("a display name typed in is written as the file name vsnp3 matches",
          cells(rm)[(3, 1)] == "SAMPLE-003" and out["translated"] == {"Label-3x": "SAMPLE-003"})
    check("a rename needs a rationale",
          refused(lambda: M.ref_remove_edit_entry("REF1", M.RemoveEntryEditRequest(
              row=2, name="SAMPLE-011", new_name="SAMPLE-099", rationale="")), "rationale"))
    check("a name already on the list is refused",
          refused(lambda: M.ref_remove_edit_entry("REF1", M.RemoveEntryEditRequest(
              row=2, name="SAMPLE-011", new_name="SAMPLE-013", rationale="x")), "already in"))

    print("[remove list: taking entries off]")
    out = M.ref_remove_remove_entries("REF1", M.RemoveEntriesRemoveRequest(
        entries=[{"row": 2, "name": "SAMPLE-011"}, {"row": 1, "name": "SAMPLE-010"}],
        rationale="sequenced again"))
    after = cells(rm)
    check("a bare entry is deleted; the next moves up",
          after.get((2, 1)) == "SAMPLE-003" and after.get((3, 1)) == "SAMPLE-013")
    check("an entry with a reason beside it keeps the reason, emptied in A only",
          (1, 1) not in after and after[(1, 2)] == "contaminated")
    names = [e["name"] for e in M.ref_remove_entries("REF1")["entries"]]
    check("no blank row is left for vsnp3 to read as 'nan'", names == ["SAMPLE-003", "SAMPLE-013"])
    check("audited", last_audit(out)["action"] == "remove_from_analysis_remove_entries")

    print("[remove list: a sheet with merged cells is cleared, never shifted]")
    wb = openpyxl.load_workbook(rm)
    wb.worksheets[0]["D1"] = "merged"
    wb.worksheets[0].merge_cells("D1:E1")
    wb.save(rm)
    out = M.ref_remove_remove_entries("REF1", M.RemoveEntriesRemoveRequest(
        entries=[{"row": 2, "name": "SAMPLE-003"}], rationale="x"))
    after = cells(rm)
    check("the entry is emptied in place", (2, 1) not in after and after[(3, 1)] == "SAMPLE-013"
          and out["cleared_rows"] == [2] and out["deleted_rows"] == [])

    # ================================================================ define filter
    df = ref_dir / "REF1_define_filter.xlsx"
    write_book(df, [
        [None, "CHR1:100", "CHR1:200", "CHR1:300"],
        ["REF1-All", "Group-A", "Group-B", "Group-A"],
        ["CHR1:1-50", "CHR1:500", "CHR1:900", "CHR1:777"],
        ["CHR1:60", "CHR1:510", None, None],
        [None, "CHR1:520-530", "CHR1:910", None],
        [None, "CHR1:540", None, None],
    ], extra_sheet=False)
    print("[define filter: one group's column, with rows]")
    g = M.ref_define_filter_group_entries("REF1", group="Group-A", all_groups=0)
    check("the group's FIRST column is listed (the one vsnp3 applies)",
          g["column"] == "B" and g["columns"] == 2
          and [(e["row"], e["text"]) for e in g["entries"]]
          == [(3, "CHR1:500"), (4, "CHR1:510"), (5, "CHR1:520-530"), (6, "CHR1:540")])
    check("its defining SNPs come along", g["defining"] == ["CHR1:100", "CHR1:300"])
    a = M.ref_define_filter_group_entries("REF1", group="", all_groups=1)
    check("the All column lists too", a["column"] == "A" and len(a["entries"]) == 2)

    print("[define filter: editing a position]")
    out = M.ref_define_filter_edit_position("REF1", M.DefineFilterEditPositionRequest(
        group="Group-A", row=5, old="CHR1:520-530", new="CHR1:520-525", rationale="narrower"))
    check("narrowing a range is not refused as 'already listed'",
          cells(df)[(5, 2)] == "CHR1:520-525" and out["written"] == "CHR1:520-525")
    out = M.ref_define_filter_edit_position("REF1", M.DefineFilterEditPositionRequest(
        group="Group-A", row=4, old="CHR1:510", new="CHR1:0,511", rationale="typo"))
    check("the new text is written the way the SNP tables spell it",
          cells(df)[(4, 2)] == "CHR1:511")
    check("a position the All column already filters is refused",
          refused(lambda: M.ref_define_filter_edit_position("REF1", M.DefineFilterEditPositionRequest(
              group="Group-A", row=4, old="CHR1:511", new="CHR1:20", rationale="x")),
              "every table"))
    check("a position that is not one is refused",
          refused(lambda: M.ref_define_filter_edit_position("REF1", M.DefineFilterEditPositionRequest(
              group="Group-A", row=4, old="CHR1:511", new="CHR1:abc", rationale="x")),
              "not a position"))

    print("[define filter: removing positions closes up that column only]")
    before_cells = cells(df)
    out = M.ref_define_filter_remove_positions("REF1", M.DefineFilterRemovePositionsRequest(
        group="Group-A", entries=[{"row": 3, "text": "CHR1:500"},
                                  {"row": 5, "text": "CHR1:520-525"}],
        rationale="sequencing artefact resolved"))
    after = cells(df)
    check("the column closes up, keeping its order",
          after.get((3, 2)) == "CHR1:511" and after.get((4, 2)) == "CHR1:540"
          and (5, 2) not in after and (6, 2) not in after)
    check("every other cell is as it was",
          all(after.get(k) == v for k, v in before_cells.items() if k[1] != 2)
          and all(k[1] == 2 or k in before_cells for k in after))
    check("row 1 and the group name in column B are untouched",
          after[(1, 2)] == "CHR1:100" and after[(2, 2)] == "Group-A")
    check("audited with the group and column",
          last_audit(out)["group"] == "Group-A" and last_audit(out)["column"] == "B")
    check("the layout re-reads", [e["text"] for e in M.ref_define_filter_group_entries(
        "REF1", group="Group-A")["entries"]] == ["CHR1:511", "CHR1:540"])

    print("[the result check: a mutator that changes more than its edit is undone]")
    keep = M._REF_CELL_EDIT_CODE
    # Write the edit AND an unrelated cell, then let the check run.
    M._REF_CELL_EDIT_CODE = keep.replace(
        "if out['changed']:\n    guarded_save(",
        "if out['changed']:\n    ws.cell(row=1, column=4).value = 'stray'\n    guarded_save(")
    held = sha(df)
    try:
        bad = refused(lambda: M.ref_define_filter_edit_position(
            "REF1", M.DefineFilterEditPositionRequest(
                group="Group-B", row=3, old="CHR1:900", new="CHR1:901", rationale="x")),
            "put back")
    finally:
        M._REF_CELL_EDIT_CODE = keep
    check("the edit is refused", bad)
    check("...and the workbook is byte-for-byte what it was", sha(df) == held)

    print("PASS" if not FAILED else f"{FAILED} FAILURE(S)")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
