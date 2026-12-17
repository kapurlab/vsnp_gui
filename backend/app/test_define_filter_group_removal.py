"""Finding one position across every group, and deleting a defining-SNP group.

The request: everything else about the defining-SNP workbook can be done in
the Reference Editor, but a group could only ever be added, never taken out,
and a position could only be looked for inside the one group already chosen.

What is pinned here:
  * Find looks in every group's list AND column A at once, says which entries
    are the position itself and which are ranges that happen to cover it, and
    says when the position is a group's defining SNP (row 1), which no filter
    list holds;
  * Remove everywhere takes the position out of every column named in one
    edit — one archived copy, one audit record, one check — closing each
    column up and leaving every other column where it was;
  * Removing a group deletes its whole column: the defining SNP, the group
    name and the positions it filtered. A group written across several
    columns goes whole, or one of its columns goes when a defining SNP names
    it; the columns to its right shift left and still read as themselves;
  * column A (the every-group list) is not a group and is refused;
  * other sheets and the rest of the grid survive, and both edits are
    archived and audited like every other reference edit.

Run directly:  PYTHONPATH=backend <env>/bin/python backend/app/test_define_filter_group_removal.py
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import openpyxl  # noqa: E402
import pandas as pd  # noqa: E402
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


def grid(path: Path):
    ws = openpyxl.load_workbook(path).worksheets[0]
    return [[ws.cell(row=r, column=c).value for c in range(1, ws.max_column + 1)]
            for r in range(1, ws.max_row + 1)]


def vsnp3_reads(path: Path):
    """Group.__init__'s reads, verbatim in effect."""
    df = pd.read_excel(path)
    filter_all = [x for x in df.iloc[:, 0].to_list()[1:] if str(x) != "nan"]
    by_group = pd.read_excel(path, header=1).iloc[:, 1:].to_dict(orient="list")
    by_group = {k: [e for e in v if not pd.isna(e)] for k, v in by_group.items()}
    return filter_all, by_group


def refused(fn, *a) -> str:
    try:
        fn(*a)
    except HTTPException as exc:
        return str(exc.detail)
    return ""


# G1 is written across two columns, as a subgroup split often is; vsnp3 reads
# the filter list of the first and renames the second, so both must go when
# the group goes.
GRID = [
    [None,       "chr1:100", "chr1:200", "chr1:300", "chr1:400"],
    ["Ref-All",  "G1",       "G2",       "G1",       "G3"],
    ["chr1:50",  "chr1:50",  "chr1:50",  "chr1:5",   "chr1:40-60"],
    ["chr1:70",  "chr1:9",   None,       None,       "chr1:70"],
]


def fresh():
    tmp = Path(tempfile.mkdtemp(prefix="define_filter_group_removal_"))
    ref_dir = tmp / "references" / "Ref"
    ref_dir.mkdir(parents=True)
    book = ref_dir / "Ref_define_filter.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "all"
    for r, row in enumerate(GRID, start=1):
        for c, v in enumerate(row, start=1):
            if v is not None:
                ws.cell(row=r, column=c, value=v)
    wb.create_sheet("curation notes")["A1"] = "G1 reviewed 2026-10"
    wb.save(book)
    (ref_dir / "Ref.fasta").write_text(">chr1 only sequence\n" + "A" * 1000 + "\n")
    M.load_config = lambda: {"vsnp3_path": str(tmp / "vsnp3")}
    M._ref_dir_or_404 = lambda _name: ref_dir
    M._current_os_user = lambda: "tester"
    M._T39_SHARED_AUDIT_PATH = tmp / "audit" / "reference-changes.jsonl"
    return tmp, ref_dir, book


def main() -> int:
    print("[find one position across every group]")
    tmp, ref_dir, book = fresh()
    found = M.ref_define_filter_find_position("Ref", "50")
    check("a bare number takes the only sequence's name",
          found["position"] == "chr1:50")
    check("every column that leaves it out is named, column A first",
          [(h["group"], h["column"], h["kind"]) for h in found["hits"]]
          == [("Ref-All", "A", "exact"), ("G1", "B", "exact"),
              ("G2", "C", "exact"), ("G3", "E", "range")])
    check("the range that covers it is named as the range it is",
          [h["text"] for h in found["hits"] if h["kind"] == "range"] == ["chr1:40-60"])
    check("each hit carries the row and column the edit needs",
          found["hits"][1] == {"group": "G1", "all_groups": False, "column": "B",
                               "column_number": 2, "name": "G1", "row": 3,
                               "text": "chr1:50", "kind": "exact"})
    check("it says how many groups were looked in", found["groups_total"] == 3)
    check("a position no list holds comes back with no hits",
          M.ref_define_filter_find_position("Ref", "chr1:999")["hits"] == [])
    check("a position that defines a group says which group",
          M.ref_define_filter_find_position("Ref", "chr1:300")["defines"] == "G1")
    check("and a filtered position that defines nothing says so",
          found["defines"] == "")
    check("a range is refused: look for one position",
          "is a range" in refused(M.ref_define_filter_find_position, "Ref", "chr1:1-9"))
    check("a position past the end of its sequence is refused",
          "past the end" in refused(M.ref_define_filter_find_position, "Ref", "chr1:5000"))
    check("an unknown sequence is refused",
          "not a sequence" in refused(M.ref_define_filter_find_position, "Ref", "chrX:50"))

    print("[remove it from every group at once]")
    exact = [h for h in found["hits"] if h["kind"] == "exact"]
    before_sha = sha(book)
    out = M.ref_define_filter_remove_position_everywhere(
        "Ref", M.DefineFilterRemoveEverywhereRequest(
            position="chr1:50", entries=exact, rationale="Sanger says this call is wrong"))
    after = grid(book)
    check("the position is out of column A and of both groups that listed it",
          [r[0] for r in after[2:]] == ["chr1:70", None]
          and [r[1] for r in after[2:]] == ["chr1:9", None]
          and [r[2] for r in after[2:]] == [None, None])
    check("each column closed up: nothing left floating below a gap",
          after[2][0] == "chr1:70" and after[3][0] is None)
    check("the column not named is untouched, range and all",
          [r[4] for r in after] == ["chr1:400", "G3", "chr1:40-60", "chr1:70"])
    check("G1's second column is untouched: it never held the position",
          [r[3] for r in after] == ["chr1:300", "G1", "chr1:5", None])
    check("the defining SNPs and group names are where they were",
          after[0] == ["chr1:100", "chr1:200", "chr1:300", "chr1:400"][:0] + [None] +
          ["chr1:100", "chr1:200", "chr1:300", "chr1:400"]
          and after[1] == ["Ref-All", "G1", "G2", "G1", "G3"])
    check("it reports what came out of which group",
          [(c["name"], c["removed"]) for c in out["columns"]]
          == [("Ref-All", ["chr1:50"]), ("G1", ["chr1:50"]), ("G2", ["chr1:50"])])
    check("one archived copy for the whole edit, not one per group",
          bool(out.get("archived_old")) and sha(Path(out["archived_old"])) == before_sha)
    log = [json.loads(l) for l in Path(out["audit_log"]).read_text().splitlines()]
    check("one audit record, naming the position and every group it left",
          len(log) == 1 and log[0]["action"] == "define_filter_remove_position_everywhere"
          and log[0]["position"] == "chr1:50"
          and [g["name"] for g in log[0]["groups"]] == ["Ref-All", "G1", "G2"])
    check("the rationale is kept", log[0]["rationale"] == "Sanger says this call is wrong")
    check("the other sheet survives",
          openpyxl.load_workbook(book)["curation notes"]["A1"].value == "G1 reviewed 2026-10")
    filter_all, by_group = vsnp3_reads(book)
    check("vsnp3 now reads the shorter lists",
          filter_all == ["chr1:70"] and by_group["G1"] == ["chr1:9"] and by_group["G2"] == [])
    check("a second run of the same removal finds nothing where it was",
          "is not where it was" in refused(
              M.ref_define_filter_remove_position_everywhere, "Ref",
              M.DefineFilterRemoveEverywhereRequest(
                  position="chr1:50", entries=exact, rationale="again")))
    check("a rationale is required",
          "rationale" in refused(
              M.ref_define_filter_remove_position_everywhere, "Ref",
              M.DefineFilterRemoveEverywhereRequest(
                  position="chr1:70", entries=[exact[0] | {"row": 4, "text": "chr1:70"}],
                  rationale="  ")).lower())

    print("[remove a defining-SNP group]")
    tmp, ref_dir, book = fresh()
    before_sha = sha(book)
    out = M.ref_define_filter_remove_group("Ref", M.DefineFilterRemoveGroupRequest(
        group="G1", rationale="lineage retired"))
    after = grid(book)
    check("both of G1's columns are gone, the rest shifted left",
          after[0] == [None, "chr1:200", "chr1:400"]
          and after[1] == ["Ref-All", "G2", "G3"])
    check("every surviving column keeps its own list",
          [r[0] for r in after[2:]] == ["chr1:50", "chr1:70"]
          and [r[1] for r in after[2:]] == ["chr1:50", None]
          and [r[2] for r in after[2:]] == ["chr1:40-60", "chr1:70"])
    check("it reports each column it deleted, with its defining SNP and list length",
          [(c["column"], c["defining"], c["filters"]) for c in out["removed"]]
          == [("B", "chr1:100", 2), ("D", "chr1:300", 1)])
    check("it says the whole group went", out["whole_group"] is True)
    check("the previous file is archived",
          bool(out.get("archived_old")) and sha(Path(out["archived_old"])) == before_sha)
    log = [json.loads(l) for l in Path(out["audit_log"]).read_text().splitlines()]
    check("the audit record names the group and the columns",
          log[-1]["action"] == "define_filter_remove_group" and log[-1]["group"] == "G1"
          and [c["column"] for c in log[-1]["removed_columns"]] == ["B", "D"])
    check("the other sheet survives",
          openpyxl.load_workbook(book)["curation notes"]["A1"].value == "G1 reviewed 2026-10")
    filter_all, by_group = vsnp3_reads(book)
    check("vsnp3 reads only the groups that are left, each with its own list",
          list(by_group) == ["G2", "G3"] and by_group["G2"] == ["chr1:50"]
          and by_group["G3"] == ["chr1:40-60", "chr1:70"])
    check("and no renamed leftover of the deleted group",
          not any(k.startswith("G1") for k in by_group))
    check("the group picker no longer offers it",
          [g["name"] for g in M.ref_define_filter_groups("Ref")["groups"]] == ["G2", "G3"])
    check("removing it again says there is no such group",
          "no group named" in refused(
              M.ref_define_filter_remove_group, "Ref",
              M.DefineFilterRemoveGroupRequest(group="G1", rationale="x")))

    print("[one column of a group written across two]")
    tmp, ref_dir, book = fresh()
    out = M.ref_define_filter_remove_group("Ref", M.DefineFilterRemoveGroupRequest(
        group="G1", defining="chr1:300", rationale="duplicate column"))
    after = grid(book)
    check("only the column with that defining SNP went",
          after[0] == [None, "chr1:100", "chr1:200", "chr1:400"]
          and after[1] == ["Ref-All", "G1", "G2", "G3"])
    check("the group's own list is untouched",
          [r[1] for r in after[2:]] == ["chr1:50", "chr1:9"])
    check("it says the group did not go whole", out["whole_group"] is False)
    check("a defining SNP the group does not carry is refused",
          "no column of" in refused(
              M.ref_define_filter_remove_group, "Ref",
              M.DefineFilterRemoveGroupRequest(group="G1", defining="chr1:999",
                                               rationale="x")))

    print("[column A is not a group]")
    tmp, ref_dir, book = fresh()
    before_sha = sha(book)
    msg = refused(M.ref_define_filter_remove_group, "Ref",
                  M.DefineFilterRemoveGroupRequest(group="Ref-All", rationale="x"))
    check("it is refused, and says what to do instead",
          "column A" in msg and "every group" in msg)
    check("nothing was written", sha(book) == before_sha)
    check("a rationale is required",
          "rationale" in refused(
              M.ref_define_filter_remove_group, "Ref",
              M.DefineFilterRemoveGroupRequest(group="G2", rationale=" ")).lower())
    check("nothing was written for the one without a rationale", sha(book) == before_sha)

    print()
    if FAILED:
        print(f"{FAILED} FAILED")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
