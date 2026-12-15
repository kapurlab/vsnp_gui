"""A sample the pane counts in is a sample the run compares.

vsnp3's -remove_by_name turns each listed name N into the file names N, N.vcf
and N_zc.vcf and drops the staged VCF with one of those names. The pane sends
the run an exact list of samples (`include`), worked out with the reference's
remove list read through those spellings and the Step 1 and sample-list
exclusions read by sample name. The run used to hand vsnp3 every name in all
three lists, so a name from the Step 1 or sample lists that happened to be a
spelling of a ticked sample's FILE dropped that sample inside vsnp3. The
reconciliation then refused the run — "staged but unreadable by vsnp3" — over
samples the pane showed ticked in and counted (Ames HPC, 2026-12-15: requested
100, staged 100, readable by vsnp3 97). Unticking them changed nothing anyone
could see, and the run never started.

What is pinned here:

  * a Step 1 or sample-list name that spells a ticked sample's file does not
    drop that sample: those lists exclude by sample name, as the pane reads
    them;
  * the reference's remove list still applies through every spelling, as the
    pane reads it, and a ticked sample it holds back is left out and named in
    the answer rather than refusing the whole run;
  * the refusal, when there is one, says which removal entry dropped a file
    instead of blaming vsnp3's file-name pattern.

This drives the real endpoint against a real project tree, with only the job
launch stubbed.

  cd backend && ../env/bin/python -m app.test_step2_removal_spellings
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import main as m  # noqa: E402
from app.step2_reconcile import reconcile  # noqa: E402

FAILS = []


def check(got, want, what):
    if got == want:
        print(f"  OK  {what}")
    else:
        FAILS.append(what)
        print(f"  FAIL {what}\n    got:  {got!r}\n    want: {want!r}")


def build_project(root: Path, files) -> Path:
    project = root / "spellings_project"
    db = project / "step2" / "vcf_database"
    db.mkdir(parents=True)
    for f in files:
        (db / f).write_text("##fileformat=VCFv4.2\n")
    return project


def stub_config(root: Path):
    vsnp3 = root / "vsnp3"
    (vsnp3 / "bin").mkdir(parents=True, exist_ok=True)
    (vsnp3 / "bin" / "vsnp3_step2.py").write_text("#!/usr/bin/env python\n", encoding="utf-8")
    refs = root / "refs"
    (refs / "AF2122").mkdir(parents=True, exist_ok=True)
    (refs / "AF2122" / "AF2122.fasta").write_text(">c\nACGT\n", encoding="utf-8")
    m.load_config = lambda: {"projects_root": str(root), "vsnp3_path": str(vsnp3),
                             "reference_locations": [str(refs)]}


def dispatch(project: Path, include, *, blocklist=(), step1_exclude=(), build_exclude=()):
    """The real endpoint, the job launch stubbed. Returns (answer, command) or
    (HTTPException detail, None) when it refuses."""
    started = {}

    def fake_start_job(name, command, cwd=None, **kw):
        started["command"] = command
        return "job-stub"

    names = ("reference_lock", "_step2_reference_audit", "build_env", "_reference_blocklist_names")
    saved = {k: getattr(m, k) for k in names}
    saved_start = m.job_manager.start_job
    saved_dispatch = m.provenance_writer.dispatch_step2
    m.reference_lock = lambda p: {"references": ["AF2122"]}
    m._step2_reference_audit = lambda cfg, pd_: {
        "project_reference": "", "recoverable": [], "removable": [], "orphans": [], "mixed": False}
    m.build_env = lambda cfg: {}
    m._reference_blocklist_names = lambda cfg, ref: sorted(blocklist)
    m.job_manager.start_job = fake_start_job
    m.provenance_writer.dispatch_step2 = lambda *a, **k: (None, None)
    try:
        answer = m.step2_run(project.name, m.Step2Request(
            reference="AF2122", include=list(include),
            build_exclude=list(build_exclude), step1_exclude=list(step1_exclude)))
    except m.HTTPException as exc:
        return {"refused": str(exc.detail)}, None
    finally:
        for k, v in saved.items():
            setattr(m, k, v)
        m.job_manager.start_job = saved_start
        m.provenance_writer.dispatch_step2 = saved_dispatch
    return answer, started.get("command", "")


def test_a_sample_list_name_cannot_drop_a_ticked_sample():
    print("\n[a name left out by the sample list spells a ticked sample's file]")
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        # S1_nanopore_zc.vcf is sample S1; S1_nanopore.vcf is sample S1_nanopore.
        # vsnp3 reads the name S1_nanopore as S1_nanopore_zc.vcf too.
        project = build_project(root, ["S1_nanopore_zc.vcf", "S1_nanopore.vcf", "S2_zc.vcf"])
        stub_config(root)
        answer, command = dispatch(project, ["S1", "S2"], build_exclude=["S1_nanopore"])
        check(answer.get("refused", ""), "", "the run starts")
        check(answer.get("comparison_samples"), ["S1", "S2"], "and compares both ticked samples")
        check("-remove_by_name" in (command or ""), False,
              "vsnp3 is not handed the sample list's names")


def test_a_step1_exclusion_spelled_as_a_file_name():
    print("\n[a Step 1 exclusion written as a file name]")
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        project = build_project(root, ["S1_zc.vcf", "S2_zc.vcf", "S3_zc.vcf"])
        stub_config(root)
        # The pane reads Step 1 exclusions by sample name, so S2 shows ticked
        # in and is counted. The run must compare what the pane counted.
        answer, command = dispatch(project, ["S1", "S2", "S3"], step1_exclude=["S2_zc.vcf"])
        check(answer.get("refused", ""), "", "the run starts")
        check(answer.get("comparison_samples"), ["S1", "S2", "S3"], "and compares what the pane counted")
        check(answer.get("left_out"), [], "and leaves no ticked sample out")


def test_the_reference_remove_list_applies_through_every_spelling():
    print("\n[the reference's remove list names a ticked sample's file]")
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        project = build_project(root, ["S1_zc.vcf", "S2_zc.vcf", "S3_zc.vcf"])
        stub_config(root)
        answer, _ = dispatch(project, ["S1", "S2", "S3"], blocklist=["S2_zc.vcf"])
        check(answer.get("refused", ""), "", "the run starts instead of refusing")
        check(answer.get("comparison_samples"), ["S1", "S3"], "without the sample the list holds back")
        left = answer.get("left_out") or []
        check([x.get("sample") for x in left], ["S2"], "and the answer names the sample left out")
        check("S2_zc.vcf" in (left[0].get("reason", "") if left else ""), True,
              f"with the entry that held it back: {left}")


def test_the_refusal_names_the_removal_entry():
    print("\n[a refusal over a removal names the entry, not vsnp3's file pattern]")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t) / "run"
        d.mkdir()
        for n in ("A_zc.vcf", "B_zc.vcf"):
            (d / n).write_text("##fileformat=VCFv4.2\n")
        r = reconcile(d, ["A", "B"], ["B_zc"])
        joined = " ".join(r["problems"])
        check(r["ok"], False, "still refused")
        check("B_zc" in joined and "remove" in joined, True, f"names the entry: {joined}")
        check("glob" in joined, False, f"and does not blame the file pattern: {joined}")


if __name__ == "__main__":
    test_a_sample_list_name_cannot_drop_a_ticked_sample()
    test_a_step1_exclusion_spelled_as_a_file_name()
    test_the_reference_remove_list_applies_through_every_spelling()
    test_the_refusal_names_the_removal_entry()
    if FAILS:
        print(f"\n{len(FAILS)} FAILED")
        sys.exit(1)
    print("\nall passed")
