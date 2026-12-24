"""Step 1 results kept per reference choice (app.step1_sets).

In FMDV mode the reference is a scope, and changing it means every sample has
to be aligned again against a different genome. Before this, the two outcomes
were both wrong: Run skipped every finished sample and did nothing, or Force
re-run deleted the first set of results to make the second. What is pinned
here is that both sets survive, that switching between them moves finished
files rather than running anything, and — the part that must not break — that
an ordinary vSNP project has no sets at all and the layout it always had.

Run directly:  <conda>/bin/python backend/app/test_step1_sets.py
"""

from __future__ import annotations

import gzip
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

FAILS = []


def check(got, want, what):
    if got != want:
        FAILS.append(f"{what}\n    got:  {got!r}\n    want: {want!r}")
    else:
        print(f"  OK  {what}")


def assert_true(cond, what):
    if not cond:
        FAILS.append(what)
    else:
        print(f"  OK  {what}")


def write_fastq(path: Path) -> None:
    with gzip.open(path, "wt") as fh:
        fh.write("@r1\nACGT\n+\nIIII\n")


def make_sample(step1: Path, name: str, ref: str, marker: str) -> Path:
    """A sample folder as a finished Step 1 run leaves it."""
    d = step1 / name
    (d / f"alignment_{ref}").mkdir(parents=True, exist_ok=True)
    write_fastq(d / f"{name}_R1.fastq.gz")
    (d / f"alignment_{ref}" / f"{name}_zc.vcf").write_text(f"##{marker}\n")
    (d / f"alignment_{ref}" / f"{name}_nodup.bam").write_text(marker)
    (d / f"{name}_20261224_stats.xlsx").write_text(marker)
    (d / f"{name}_consensus.fasta").write_text(f">{name}\n")
    (d / f"{name}_VP1.fasta").write_text(f">{name}_VP1\n")
    (d / "fmdv_reference.json").write_text(json.dumps({"chosen": {"safe": ref}}))
    (d / "fmdv_vp1_type.json").write_text(json.dumps({"serotype": marker}))
    (d / "run_step1.log").write_text(marker)
    (d / "run_metadata.json").write_text(json.dumps({"marker": marker}))
    (d / ".provenance").mkdir(exist_ok=True)
    (d / ".provenance" / "exit_code").write_text("0\n")
    (d / f"{name}_FMDV_report.html").write_text(marker)
    # Not a run's: it says what the sample IS, and is shared by every choice.
    (d / "imported_sequence.json").write_text(json.dumps({"reads": "simulated"}))
    return d


def project(tmp: Path, scope: str = "FMDV", mode: str = "fmdv") -> Path:
    proj = tmp / "P"
    (proj / "step1").mkdir(parents=True)
    (proj / "project.json").write_text(json.dumps({"name": "P", "mode": mode,
                                                   "fmdv_scope": scope}))
    return proj


def test_what_belongs_to_a_run():
    print("What moves with a reference choice")
    import app.step1_sets as S
    with tempfile.TemporaryDirectory() as tmp:
        proj = project(Path(tmp))
        d = make_sample(proj / "step1", "S1", "SAT1-I_KM268899", "auto")
        names = sorted(p.name for p in S.result_entries(d))
        assert_true("alignment_SAT1-I_KM268899" in names, "the alignment folder")
        assert_true("S1_20261224_stats.xlsx" in names, "the stats workbook")
        assert_true("fmdv_reference.json" in names, "the chooser's answer")
        assert_true(".provenance" in names, "the provenance of the run")
        assert_true("S1_FMDV_report.html" in names, "the sample's report")
        assert_true("S1_R1.fastq.gz" not in names, "the reads stay with the sample")
        assert_true("imported_sequence.json" not in names,
                    "and so does what the sample is")


def test_two_choices_both_survive():
    print("A second reference choice keeps the first")
    import app.step1_sets as S
    with tempfile.TemporaryDirectory() as tmp:
        proj = project(Path(tmp))
        step1 = proj / "step1"
        make_sample(step1, "S1", "SAT1-I_KM268899", "auto")
        make_sample(step1, "S2", "O-EA-2_MH053318", "auto")
        (proj / "FMDV_run_report.html").write_text("auto")

        out = S.ensure_scope_live(proj, step1, "SAT2")
        assert_true(out["switched"], "changing the scope switches sets")
        check(out["stashed"], 2, "both samples' results were put away")
        assert_true(not (step1 / "S1" / "alignment_SAT1-I_KM268899").exists(),
                    "the sample folder no longer holds the old alignment")
        assert_true((step1 / "S1" / "S1_R1.fastq.gz").is_file(),
                    "the reads are still there, so the sample still runs")
        assert_true((step1 / "S1" / "imported_sequence.json").is_file(),
                    "and what the sample is was not moved")
        stash = proj / S.SETS_DIRNAME / "auto" / "S1"
        assert_true((stash / "alignment_SAT1-I_KM268899" / "S1_zc.vcf").is_file(),
                    "the first choice's VCF is kept under its own name")

        # The SAT2 run finishes, writing its own results.
        make_sample(step1, "S1", "SAT2-III_AY593847", "sat2")
        sets = S.list_sets(proj, step1)
        check(sets["live"], "SAT2", "the live set is the scope just run")
        check(sorted(r["key"] for r in sets["sets"]), ["SAT2", "auto"],
              "both choices are listed")
        check([r["label"] for r in sets["sets"] if r["live"]], ["Serotype SAT2"],
              "named in words, not as a token")

        assert_true((proj / S.SETS_DIRNAME / "auto" / S.PROJECT_SUBDIR
                     / "FMDV_run_report.html").is_file(),
                    "the run's own report went with its choice")
        assert_true(not (proj / "FMDV_run_report.html").exists(),
                    "so the project root does not show another choice's report")

        back = S.switch(proj, step1, "auto", "FMDV")
        check(back["restored"], 2, "switching back restores both samples")
        check((proj / "FMDV_run_report.html").read_text(), "auto",
              "and that choice's run report with them")
        assert_true((step1 / "S1" / "alignment_SAT1-I_KM268899" / "S1_zc.vcf").is_file(),
                    "the first choice's results are where every reader expects them")
        check((step1 / "S1" / "run_metadata.json").read_text(),
              json.dumps({"marker": "auto"}), "with that run's own provenance")
        assert_true((proj / S.SETS_DIRNAME / "SAT2" / "S1"
                     / "alignment_SAT2-III_AY593847").is_dir(),
                    "and the second choice is waiting in its place")
        assert_true(not (step1 / "S1" / "alignment_SAT2-III_AY593847").exists(),
                    "with nothing of it left in the sample folder")


def test_a_choice_can_be_thrown_away():
    print("Throwing a choice away")
    import app.step1_sets as S
    with tempfile.TemporaryDirectory() as tmp:
        proj = project(Path(tmp))
        step1 = proj / "step1"
        make_sample(step1, "S1", "SAT1-I_KM268899", "auto")
        S.ensure_scope_live(proj, step1, "genome:O-ME-SA_AY593823")
        check(S.delete_set(proj, "genome-O-ME-SA_AY593823"), False,
              "the choice on screen is never the one deleted")
        check(S.delete_set(proj, "auto"), True, "another choice is")
        assert_true(not (proj / S.SETS_DIRNAME / "auto").exists(), "and its files are gone")
        assert_true((step1 / "S1" / "S1_R1.fastq.gz").is_file(),
                    "the sample and its reads are untouched")


def test_a_sample_that_left():
    print("A sample removed between runs")
    import app.step1_sets as S
    with tempfile.TemporaryDirectory() as tmp:
        proj = project(Path(tmp))
        step1 = proj / "step1"
        make_sample(step1, "S1", "SAT1-I_KM268899", "auto")
        S.ensure_scope_live(proj, step1, "SAT2")
        import shutil
        shutil.rmtree(step1 / "S1")
        n = S.restore(proj, step1, "auto")
        check(n, 0, "nothing is restored into a sample that is gone")
        assert_true((proj / S.SETS_DIRNAME / "auto" / "S1").is_dir(),
                    "and its results are kept, in case the sample comes back")


def test_the_same_scope_moves_nothing():
    print("Running the same choice again")
    import app.step1_sets as S
    with tempfile.TemporaryDirectory() as tmp:
        proj = project(Path(tmp))
        step1 = proj / "step1"
        make_sample(step1, "S1", "SAT1-I_KM268899", "auto")
        out = S.ensure_scope_live(proj, step1, "FMDV")
        check(out["switched"], False, "the same scope is not a switch")
        assert_true((step1 / "S1" / "alignment_SAT1-I_KM268899").is_dir(),
                    "so the batch's own cleanup still deletes its own last run")


def test_an_ordinary_vsnp_project_has_no_sets():
    print("An ordinary vSNP project")
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp).resolve()
        os.environ["XDG_CONFIG_HOME"] = str(t / "config")
        os.environ["HOME"] = str(t / "home")
        (t / "home").mkdir()
        projects = t / "projects"
        proj = project(projects, scope="", mode="")
        make_sample(proj / "step1", "S1", "MTBC0_v1", "stock")

        for mod in [m for m in list(sys.modules) if m.startswith("app.")]:
            del sys.modules[mod]
        import app.main as m
        cfg = m.load_config()
        cfg["projects_root"] = str(projects)
        m.save_config(cfg)

        out = m.step1_sets_list("P")
        check(out["sets"], [], "no reference choices are offered")
        from fastapi import HTTPException
        refused = ""
        try:
            m.step1_sets_select("P", m.Step1SetPayload(key="auto"))
        except HTTPException as exc:
            refused = str(exc.detail)
        assert_true("FMDV" in refused, "and switching one is refused")
        assert_true((proj / "step1" / "S1" / "alignment_MTBC0_v1").is_dir(),
                    "the sample folder is exactly as vsnp3 left it")
        assert_true(not (proj / ".step1_sets").exists(),
                    "and nothing was created beside it")


def test_a_run_under_a_new_choice_keeps_the_old_one():
    """The wiring: Run itself, not the module, puts the old results away."""
    print("Run under a new reference choice")
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp).resolve()
        os.environ["XDG_CONFIG_HOME"] = str(t / "config")
        os.environ["VSNP_GUI_SITE_ROOT"] = str(t / "site")
        os.environ["BDTOOLS_DB_ROOT"] = str(t / "databases")
        os.environ["HOME"] = str(t / "home")
        (t / "home").mkdir()
        projects = t / "projects"
        proj = project(projects, scope="FMDV")
        step1 = proj / "step1"
        make_sample(step1, "S1", "SAT1-I_KM268899", "auto")

        lib = t / "fmdv_refs"
        lib.mkdir()
        (lib / "lineages.json").write_text(json.dumps({"tree": {}, "genomes": []}))
        fake = t / "vsnp3"
        (fake / "bin").mkdir(parents=True)
        (fake / "bin" / "vsnp3_step1.py").write_text("#!/bin/sh\n")

        for mod in [m for m in list(sys.modules) if m.startswith("app.")]:
            del sys.modules[mod]
        import app.main as m
        import app.step1_sets as S
        cfg = m.load_config()
        cfg["projects_root"] = str(projects)
        cfg["fmdv_reflib"] = str(lib)
        cfg["vsnp3_path"] = str(fake)
        m.save_config(cfg)
        started = []
        m.job_manager.start_job = lambda **kw: (started.append(kw), "job-1")[1]

        m.step1_run("P", m.Step1Request(fmdv_scope="SAT2"))
        assert_true(started, "the batch was dispatched")
        assert_true((proj / S.SETS_DIRNAME / "auto" / "S1"
                     / "alignment_SAT1-I_KM268899").is_dir(),
                    "the Auto results were put away before anything ran")
        assert_true(not (step1 / "S1" / "alignment_SAT1-I_KM268899").exists(),
                    "so the batch's cleanup cannot delete them")
        script = (step1 / "run_step1.sh").read_text() if (step1 / "run_step1.sh").is_file() else ""
        assert_true("S1" in script,
                    "and the sample is in the batch again, not skipped as finished")
        check(json.loads((proj / "project.json").read_text())["fmdv_scope"], "SAT2",
              "the project's scope is the one being run")
        check(S.list_sets(proj, step1)["live"], "SAT2", "and that is the live set")


def test_the_picker_pins_the_results_before_the_scope_moves():
    """The Step 1 picker saves the scope as soon as it is changed, before any
    run. The results on disk must keep the name of the choice that made them."""
    print("Changing the scope in the picker, then running")
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp).resolve()
        os.environ["XDG_CONFIG_HOME"] = str(t / "config")
        os.environ["VSNP_GUI_SITE_ROOT"] = str(t / "site")
        os.environ["BDTOOLS_DB_ROOT"] = str(t / "databases")
        os.environ["HOME"] = str(t / "home")
        (t / "home").mkdir()
        projects = t / "projects"
        proj = project(projects, scope="FMDV")
        step1 = proj / "step1"
        make_sample(step1, "S1", "SAT1-I_KM268899", "auto")

        lib = t / "fmdv_refs"
        lib.mkdir()
        (lib / "lineages.json").write_text(json.dumps({"tree": {}, "genomes": []}))
        fake = t / "vsnp3"
        (fake / "bin").mkdir(parents=True)
        (fake / "bin" / "vsnp3_step1.py").write_text("#!/bin/sh\n")

        for mod in [m for m in list(sys.modules) if m.startswith("app.")]:
            del sys.modules[mod]
        import app.main as m
        import app.step1_sets as S
        cfg = m.load_config()
        cfg["projects_root"] = str(projects)
        cfg["fmdv_reflib"] = str(lib)
        cfg["vsnp3_path"] = str(fake)
        m.save_config(cfg)
        m.job_manager.start_job = lambda **kw: "job-1"

        # What the picker does the moment a serotype is chosen.
        m.fmdv_project_set("P", m.FmdvModePayload(scope="SAT2"))
        check(S.live_state(proj)["scope"], "FMDV",
              "the results on disk still belong to the choice that made them")
        m.step1_run("P", m.Step1Request(fmdv_scope="SAT2"))
        assert_true((proj / S.SETS_DIRNAME / "auto" / "S1"
                     / "alignment_SAT1-I_KM268899").is_dir(),
                    "so Run puts them away instead of deleting them")


def main() -> int:
    test_what_belongs_to_a_run()
    test_two_choices_both_survive()
    test_a_choice_can_be_thrown_away()
    test_a_sample_that_left()
    test_the_same_scope_moves_nothing()
    test_an_ordinary_vsnp_project_has_no_sets()
    test_a_run_under_a_new_choice_keeps_the_old_one()
    test_the_picker_pins_the_results_before_the_scope_moves()
    if FAILS:
        print("\nFAILED:")
        for f in FAILS:
            print(" -", f)
        return 1
    print("test_step1_sets: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
