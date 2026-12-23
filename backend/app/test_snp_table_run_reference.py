"""A SNP table's filter tools write to the reference THAT RUN compared on.

The three buttons on a SNP table page (Filter positions, Add defining SNP,
Filter samples) all resolve what to write through _snp_table_filter_target,
which used to take the project's current reference from project.json.

That is right for a one-reference project and wrong for FMDV mode, where a
project's samples sit on several lineage references and the comparison
reference is chosen per run. Compare on SAT2-IX, then switch the project to
O-ME-SA, then open the older SAT2-IX table: it reached for O-ME-SA's
spreadsheets. The position tools usually failed loudly ("has no group named
SAT2-IX-group", which reads like the workbook had changed); "Filter samples"
needs only the reference, so it succeeded — and put the sample on the OTHER
lineage's remove_from_analysis list, where nothing on screen would ever show
it (2026-12-23).

Pinned here:
  * the reference comes from the run's own run_metadata.json;
  * a run with no record (a command-line run, or one made before that file was
    written) falls back to the project's reference;
  * a run whose recorded reference cannot be found says so, naming it, instead
    of silently using the project's;
  * the "Download define filter" link follows the table it was clicked on.

Run directly:  <env>/bin/python backend/app/test_snp_table_run_reference.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import openpyxl  # noqa: E402

import main as M  # noqa: E402

FAILED = 0


def check(label, cond):
    global FAILED
    if cond:
        print(f"  OK  {label}")
    else:
        FAILED += 1
        print(f"  FAIL {label}")


def build_reference(root: Path, name: str, group: str) -> Path:
    """A reference folder with a define_filter workbook holding one group."""
    ref_dir = root / name
    ref_dir.mkdir(parents=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "All"
    ws["A2"] = f"{name}-All"
    ws["B1"] = "chr1:1"
    ws["B2"] = group
    wb.save(ref_dir / f"{name}_define_filter.xlsx")
    (ref_dir / f"{name}.fasta").write_text(">chr1\n" + "A" * 100 + "\n")
    return ref_dir


def make_run(project_dir: Path, run: str, group: str, reference: str | None) -> Path:
    """A Step 2 run folder with one group's table; `reference` None writes no
    run_metadata.json at all (a command-line run)."""
    run_dir = project_dir / "step2" / run
    (run_dir / group).mkdir(parents=True)
    table = run_dir / group / f"{group}_cascade_table.xlsx"
    openpyxl.Workbook().save(table)
    if reference is not None:
        (run_dir / "run_metadata.json").write_text(json.dumps(
            {"started_at": "2026-12-20T09:00:00", "status": "complete",
             "dispatch_state": {"reference": {"name": reference}}}))
    return table


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="snp_table_run_reference_"))
    refs = tmp / "references"
    build_reference(refs, "SAT2-IX_AY593849", "SAT2-IX-group")
    build_reference(refs, "O-ME-SA-Ind-2001-e_MG983720", "O-group")

    project_dir = tmp / "projects" / "FMDV02"
    project_dir.mkdir(parents=True)
    # The project is currently set to compare on the O lineage.
    (project_dir / "project.json").write_text(json.dumps(
        {"reference": "O-ME-SA-Ind-2001-e_MG983720"}))

    sat2_table = make_run(project_dir, "2026-12-17_09-55-37", "SAT2-IX-group",
                          "SAT2-IX_AY593849")
    o_table = make_run(project_dir, "2026-12-19_14-02-11", "O-group",
                       "O-ME-SA-Ind-2001-e_MG983720")
    legacy_table = make_run(project_dir, "2026-11-02_08-00-00", "O-group", None)
    gone_table = make_run(project_dir, "2026-12-01_10-10-10", "O-group",
                          "SAT1-does-not-exist")

    M.load_config = lambda: {}
    M.reference_roots = lambda _cfg: [refs]
    M._project_dir_for = lambda _cfg, _p: project_dir

    def ctx(table: Path):
        return M._snp_table_filter_target("FMDV02", str(table))

    print("[the run's own reference, not the project's]")
    c = ctx(sat2_table)
    check("an older SAT2-IX run resolves to SAT2-IX, while the project is on O",
          c.get("reference") == "SAT2-IX_AY593849")
    check("and to that reference's own define_filter workbook",
          c.get("file") == "SAT2-IX_AY593849_define_filter.xlsx")
    check("the tools are offered", c.get("available") is True and c.get("group") == "SAT2-IX-group")

    c = ctx(o_table)
    check("the current lineage's run still resolves to it",
          c.get("reference") == "O-ME-SA-Ind-2001-e_MG983720" and c.get("available") is True)

    print("[a run with no record]")
    c = ctx(legacy_table)
    check("falls back to the project's reference",
          c.get("reference") == "O-ME-SA-Ind-2001-e_MG983720" and c.get("available") is True)

    print("[a run whose reference is gone]")
    c = ctx(gone_table)
    check("is refused, naming it, rather than writing to the project's",
          c.get("available") is False and "SAT1-does-not-exist" in (c.get("reason") or ""))

    print("[the Download define filter link follows the table]")
    r = M.snp_table_filter_download("FMDV02", path=str(sat2_table))
    check("the SAT2-IX table hands back SAT2-IX's workbook",
          getattr(r, "filename", "") == "SAT2-IX_AY593849_define_filter.xlsx"
          or Path(getattr(r, "path", "")).name == "SAT2-IX_AY593849_define_filter.xlsx")
    r = M.snp_table_filter_download("FMDV02", path="")
    check("no path (an older page) still gives the project's",
          Path(getattr(r, "path", "")).name == "O-ME-SA-Ind-2001-e_MG983720_define_filter.xlsx")

    print()
    print("FAILED" if FAILED else "All checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
