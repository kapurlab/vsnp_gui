"""What FMDV mode refuses to claim, and what it refuses to start.

Three things went wrong on real runs, two of them on one morning (SciComp and
an FMD panel, 18 December 2026), and each is pinned here:

  * With no reference library built, Run started the batch anyway and every
    sample died inside the chooser on the missing lineages.json. Thirteen
    samples came back as thirteen red Error rows with a Python traceback
    behind each. Nothing may start without the library, and the refusal says
    where it looked and which command builds it — including the one for a
    shared install, which is not the one for a laptop.

  * A SAT2 isolate whose capsid had no coverage was sent to a SAT1 reference
    by 4,702 reads of polymerase, because the complete-genome vote decides
    when VP1 is too thin and the 3' end of the genome splits between
    serotypes at random. The serotype is VP1's to give; the genome panel may
    only pick which genome within it, and with no VP1 read at all nothing
    claims a serotype.

  * Three directly sequenced clinical samples had nought to two FMDV reads in
    the 40,000 the chooser looks at. They were told their lineage might have
    no genome in the library — which sends their owner after the wrong thing.
    A sample with almost no FMDV in it is told that instead.

Run directly:  <conda>/bin/python backend/app/test_fmdv_run_guards.py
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
sys.path.insert(0, str(HERE.parent.parent / "bin"))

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


def write_fastq(path: Path, n: int = 4, length: int = 50) -> None:
    with gzip.open(path, "wt") as fh:
        for i in range(n):
            fh.write(f"@r{i}\n{'A' * length}\n+\n{'I' * length}\n")
    with open(path, "ab") as fh:   # past the junk-size floor
        fh.write(gzip.compress(os.urandom(70 * 1024)))


def test_run_is_refused_without_a_library():
    print("Run with no FMDV library")
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp).resolve()
        os.environ["XDG_CONFIG_HOME"] = str(t / "config")
        os.environ["VSNP_GUI_SITE_ROOT"] = str(t / "site")
        os.environ["BDTOOLS_DB_ROOT"] = str(t / "databases")
        os.environ["HOME"] = str(t / "home")
        (t / "home").mkdir()
        projects = t / "projects"
        proj = projects / "P"
        (proj / "step1" / "S1").mkdir(parents=True)
        write_fastq(proj / "step1" / "S1" / "S1_R1.fastq.gz")
        write_fastq(proj / "step1" / "S1" / "S1_R2.fastq.gz")
        (proj / "project.json").write_text(json.dumps({"name": "P", "mode": "fmdv",
                                                       "fmdv_scope": "FMDV"}))

        for mod in [m for m in list(sys.modules) if m.startswith("app.")]:
            del sys.modules[mod]
        import app.main as m
        from fastapi import HTTPException
        cfg = m.load_config()
        cfg["projects_root"] = str(projects)
        m.save_config(cfg)
        started = []
        m.job_manager.start_job = lambda **kw: (started.append(kw), "job-1")[1]

        detail = ""
        try:
            m.step1_run("P", m.Step1Request(fmdv_scope="FMDV", force_rerun=True))
        except HTTPException as exc:
            detail = str(exc.detail)
        assert_true("library has not been built" in detail,
                    "Run is refused, in words that name the cause")
        assert_true("Nothing was run" in detail, "and says nothing was run")
        assert_true("setup-databases fmdv --shared" in detail,
                    "the shared-install command is given, not only the personal one")
        assert_true(str(t / "databases" / "fmdv" / "fmdv_refs") in detail
                    or str(t / "site" / "refs" / "fmdv") in detail,
                    "and every place it looked")
        assert_true(started == [], "no job was started")
        assert_true(not (proj / "step1" / "run_step1.sh").is_file(),
                    "and no batch script was written")

        # With a library there, the guard is out of the way: the dispatch may
        # still stop for want of vsnp3 on this machine, but not for this.
        lib = t / "databases" / "fmdv" / "fmdv_refs"
        (lib / "reference_options").mkdir(parents=True)
        (lib / "lineages.json").write_text(json.dumps({"genomes": [], "tree": {}}))
        detail = ""
        try:
            m.step1_run("P", m.Step1Request(fmdv_scope="FMDV", force_rerun=True))
        except HTTPException as exc:
            detail = str(exc.detail)
        assert_true("library has not been built" not in detail,
                    "a built library is found where setup-databases puts it")


def test_the_serotype_is_vp1s_to_give():
    print("the vote when VP1 is too thin")
    import fmdv_choose_reference as C

    def serotype_of(safe):
        return safe.split("-")[0]

    def row(safe, reads, bases=1000, unambiguous=None):
        return {"safe": safe, "reads": reads, "unambiguous": reads if unambiguous is None
                else unambiguous, "bases": bases, "identity": 0.95}

    # The measured case: one VP1 read, SAT2; thousands of genome reads, SAT1.
    vote, rows, supported, notes = C.decide_vote(
        [row("SAT2-II_AF540910", 1, bases=195)],
        [row("SAT1-VII_MH053324", 4702, bases=1594007), row("SAT2-X_MH053336", 300, bases=90000)],
        serotype_of, "S")
    check(rows[0]["safe"], "SAT2-X_MH053336", "the reference is the best genome of VP1's serotype")
    check(vote, "genome within VP1 serotype", "and the vote says so")
    check(supported, True, "the serotype stands: the capsid gave it")
    assert_true(any("carries no serotype" in n for n in notes), "and the log explains the switch")

    # No VP1 read at all: a reference, but no serotype claimed.
    vote, rows, supported, notes = C.decide_vote(
        [], [row("SAT1-VII_MH053324", 4702)], serotype_of, "S")
    check(vote, "genome", "with no VP1 read the genome vote still chooses a reference")
    check(rows[0]["safe"], "SAT1-VII_MH053324", "the best genome")
    check(supported, False, "but no serotype is claimed")
    assert_true(any("not one read reached the serotyping region" in n for n in notes),
                "and the log says why")

    # Enough VP1 reads: unchanged behaviour.
    vote, rows, supported, _ = C.decide_vote(
        [row("O-ME-SA_AY593823", 48)], [row("SAT1-VII_MH053324", 4702)], serotype_of, "S")
    check(vote, "vp1", "a VP1 vote with enough reads decides as it always did")
    check(rows[0]["safe"], "O-ME-SA_AY593823", "on VP1's own ranking")
    check(supported, True, "and the serotype stands")

    # Nothing anywhere: the caller must refuse.
    vote, rows, supported, _ = C.decide_vote([row("O-ME-SA_AY593823", 2)],
                                             [row("SAT1-VII_MH053324", 3)], serotype_of, "S")
    check(vote, None, "too few reads on both panels is no vote at all")


def test_an_empty_sample_is_told_so():
    print("the reason an unchosen sample shows")
    for mod in [m for m in list(sys.modules) if m.startswith("app.")]:
        del sys.modules[mod]
    from app.main import _step1_no_reference_reason
    empty = _step1_no_reference_reason({
        "scope": "FMDV", "chosen": None, "fmdv_reads": 9,
        "reads_passes": [{"reads_per_file": 20000, "reads_read": 40000},
                         {"reads_per_file": 200000, "reads_read": 400000}],
        "top_genome": [{"safe": "O-ME-SA-Ind-2001-e_MG983720", "reads": 2}]})
    assert_true(empty.startswith("No FMDV reference could be chosen"),
                "an unchosen sample says so first, as it always did")
    assert_true("9 reads of the 400,000 reads looked at" in empty,
                "with the figures it was measured on, and how deep the look went")
    assert_true("Almost no FMDV" in empty and "P1 amplicon" in empty,
                "a sample with 9 FMDV reads in 400,000 is told the sequencing is the problem")
    assert_true(empty.index("Almost no FMDV") < empty.index("lineage may have no genome"),
                "and that cause leads; the library is named second, not first")

    unplaced = _step1_no_reference_reason({
        "scope": "FMDV", "chosen": None, "fmdv_reads": 900,
        "reads_passes": [{"reads_per_file": 20000, "reads_read": 40000}],
        "top_genome": [{"safe": "SAT1-VII_MH053324", "reads": 12}]})
    assert_true("Almost no FMDV" not in unplaced,
                "a sample with plenty of FMDV is not told it has none")
    assert_true("no genome in the library" in unplaced and "lineage may have no genome" in unplaced,
                "it may be a lineage the library lacks")
    assert_true("900 reads" in unplaced, "and its figures are given too")


def main() -> int:
    test_run_is_refused_without_a_library()
    test_the_serotype_is_vp1s_to_give()
    test_an_empty_sample_is_told_so()
    if FAILS:
        print("\nFAILED:")
        for f in FAILS:
            print(" -", f)
        return 1
    print("test_fmdv_run_guards: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
