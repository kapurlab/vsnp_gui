"""A Step 2 run's log is in its comparison folder, under a plain name.

USDA SciComp, 2026-12-16: the log that said why a ~10,000-VCF run failed was
<projects_root>/.jobs/<random id>.log, a hidden folder and a name nobody had
been shown. It is now step2/<run>/run_step2.log, as Step 1's is
step1/<sample>/run_step1.log.

These go through the real step2/run, the real job runner and the real
step2/outputs, with a stand-in vsnp3_step2.py that fails or succeeds.

  cd backend && ../env/bin/python -m app.test_step2_log_in_folder
"""

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import main as m  # noqa: E402

FAILS = []
SAMPLES = [f"TX-{i}" for i in range(1, 5)]
FAILING = "print('parsed 4/4 VCF files')\nraise MemoryError('Unable to allocate 14.3 GiB')\n"
WORKING = ("import os\nos.makedirs('GroupA', exist_ok=True)\n"
           "open('GroupA/GroupA.tre','w').write('(a,b);')\nprint('second attempt worked')\n")


def check(ok, what, got=None):
    print(f"  {'OK  ' if ok else 'FAIL'}  {what}")
    if not ok:
        FAILS.append(f"{what}\n    got: {got!r}")


def run(project, vsnp3, body, **kw):
    """Start Step 2 with this stand-in and wait for its job to end."""
    exe = vsnp3 / "bin" / "vsnp3_step2.py"
    exe.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    exe.chmod(0o755)
    answer = m.step2_run(project.name, m.Step2Request(
        reference="AF2122", include=list(SAMPLES), build_exclude=[], step1_exclude=[], **kw))
    deadline = time.time() + 60
    while time.time() < deadline:
        job = m.job_manager.get_job(answer["job_id"])
        # The slot is released after the record is finalized.
        if job["status"] in ("succeeded", "failed") and not m.job_manager.slot_holders("step2"):
            break
        time.sleep(0.05)
    return answer, job


with tempfile.TemporaryDirectory() as t:
    root = Path(t).resolve()
    vsnp3, refs, project = root / "vsnp3", root / "refs", root / "owl_test"
    (vsnp3 / "bin").mkdir(parents=True)
    (refs / "AF2122").mkdir(parents=True)
    (refs / "AF2122" / "AF2122.fasta").write_text(">c\nACGT\n", encoding="utf-8")
    db = project / "step2" / "vcf_database"
    db.mkdir(parents=True)
    for s in SAMPLES:
        (db / f"{s}_zc.vcf").write_text("##fileformat=VCFv4.2\n")
    base = m.load_config()
    m.load_config = lambda: {**base, "projects_root": str(root), "vsnp3_path": str(vsnp3),
                             "reference_locations": [str(refs)]}
    m.reference_lock = lambda p: {"references": ["AF2122"]}
    m._step2_reference_audit = lambda cfg, pd_: {
        "project_reference": "", "recoverable": [], "removable": [], "orphans": [], "mixed": False}
    m.job_manager.use_jobs_dir(root / ".jobs")

    print("\n[a run that fails]")
    answer, job = run(project, vsnp3, FAILING)
    run_dir = Path(answer["run_dir"])
    log = run_dir / "run_step2.log"
    check(job["status"] == "failed", "the run failed", job["status"])
    check(log.is_file() and "Unable to allocate 14.3 GiB" in log.read_text(),
          "the error is in run_step2.log in the comparison folder")
    check(job["log_path"] == str(log), "the screen is told that path", job["log_path"])
    check(not list((root / ".jobs").glob("*.log")), "nothing is left in the hidden folder",
          list((root / ".jobs").glob("*")))
    check("14.3 GiB" in m._job_logtext_payload(job)["log"], "Live Logs still shows it")
    out = m.step2_outputs(project.name, answer["run_id"])
    check([i["type"] for i in out["top"]] == ["log"], "the results list offers the log", out["top"])
    check("14.3 GiB" in out["failure"], "and says why it failed", out["failure"])
    check((out["empty_reason"] or {}).get("can_resume") is True,
          "a log is not a result: the run can still be run again", out["empty_reason"])
    listed = next(r for r in m.step2_runs_list(project.name) if r["run_id"] == answer["run_id"])
    check(listed["has_results"] is False, "and the list does not call it finished", listed)

    print("\n[the same folder run again]")
    again, job = run(project, vsnp3, WORKING, resume_run_id=answer["run_id"])
    check(again["run_dir"] == str(run_dir) and job["status"] == "succeeded", "it ran", job)
    check("second attempt worked" in log.read_text() and "Unable to allocate" not in log.read_text(),
          "run_step2.log is the newest attempt")
    kept = [p for p in run_dir.glob("run_step2_*.log")]
    check(len(kept) == 1 and "Unable to allocate" in kept[0].read_text(),
          "the failed attempt's log is kept beside it", kept)
    check(m.step2_outputs(project.name, answer["run_id"])["failure"] == "",
          "it is no longer reported as failed")

    print("\n[a folder that cannot be written]")
    if os.geteuid() != 0:
        locked = root / "locked"
        locked.mkdir()
        locked.chmod(0o555)
        check(m._step2_log_path(locked) is None, "falls back to the job runner's folder")
        locked.chmod(0o755)

if FAILS:
    print("\n".join(["", "FAILED:"] + FAILS))
    sys.exit(1)
print("ok — step 2 log in the comparison folder")
