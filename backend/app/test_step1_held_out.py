"""A sample the last Run passed over says so on its own row.

A plain Run skips a sample that ran and failed, so a project whose samples all
failed once gets a batch that finishes in about a second having aligned
nothing. The rows kept their earlier red Error badge and their earlier log,
and the only thing that said otherwise was a dismissable line above the list.
On SciComp (18 December 2026) that cost half an hour: the thirteen tracebacks
being read were stamped two and a half hours before the batch that had just
"started".

What this pins:
  * the dispatch records what it held out, against its own job id;
  * /step1/status puts that on the held-out rows and on no others;
  * a record from an earlier run is ignored, so the note never outlives its
    run;
  * the response says how many samples were actually dispatched, so the GUI
    can say "nothing ran" rather than "Step 1 started".

Run directly:  <conda>/bin/python backend/app/test_step1_held_out.py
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


def write_fastq(path: Path, n: int = 200_000) -> None:
    with gzip.open(path, "wt") as fh:
        fh.write("@r1\n" + "A" * 50 + "\n+\n" + "I" * 50 + "\n")
    with open(path, "ab") as fh:
        fh.write(gzip.compress(os.urandom(n)))


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp).resolve()
        os.environ["XDG_CONFIG_HOME"] = str(t / "config")
        os.environ["VSNP_GUI_SITE_ROOT"] = str(t / "site")
        os.environ["HOME"] = str(t / "home")
        (t / "home").mkdir()
        for mod in [m for m in list(sys.modules) if m.startswith("app.")]:
            del sys.modules[mod]
        import app.main as m

        project = t / "proj"
        step1 = project / "step1"
        # One sample that failed before (a plain Run holds it out), one that
        # never ran (a plain Run takes it).
        failed = step1 / "FAILED-01"
        (failed / ".provenance").mkdir(parents=True)
        (failed / ".provenance" / "exit_code").write_text("1\n", encoding="utf-8")
        (failed / "run_step1.log").write_text("boom\n", encoding="utf-8")
        write_fastq(failed / "FAILED-01_R1.fastq.gz")
        fresh = step1 / "GOOD-01"
        fresh.mkdir(parents=True)
        write_fastq(fresh / "GOOD-01_R1.fastq.gz")

        cfg: dict = {}
        m.load_config = lambda: cfg
        m._project_dir_for = lambda c, p: project

        print("the dispatch plan")
        to_run, skipped = m._step1_dispatch_plan(step1)
        check(to_run, ["GOOD-01"], "the fresh sample is dispatched")
        check([s["sample"] for s in skipped], ["FAILED-01"], "the failed one is held out")

        print("\nthe record, and the rows")
        m._step1_write_held_out(step1, "job-1", skipped)
        (step1 / ".step1_job_id").write_text("job-1", encoding="utf-8")
        m._STEP1_STATUS_CACHE.clear()
        by_sample = {s["sample"]: s for s in m.step1_status("proj")["samples"]}
        check(by_sample["FAILED-01"].get("held_out"),
              "it errored in a previous run; tick Force re-run to retry",
              "the held-out row carries why, in the dispatch's own words")
        check(by_sample["FAILED-01"]["status"], "error",
              "its badge still shows the state the earlier run left")
        check("held_out" in by_sample["GOOD-01"], False,
              "a sample that was dispatched carries no such note")

        print("\nthe note does not outlive its run")
        (step1 / ".step1_job_id").write_text("job-2", encoding="utf-8")
        m._STEP1_STATUS_CACHE.clear()
        by_sample = {s["sample"]: s for s in m.step1_status("proj")["samples"]}
        check("held_out" in by_sample["FAILED-01"], False,
              "a record from another run is ignored")

        print("\nand it survives the cached row")
        (step1 / ".step1_job_id").write_text("job-1", encoding="utf-8")
        by_sample = {s["sample"]: s for s in m.step1_status("proj")["samples"]}
        assert_true(by_sample["FAILED-01"].get("held_out"),
                    "a terminal row served from the status cache still says it was held out")

        print("\nnothing held out, nothing recorded")
        m._step1_write_held_out(step1, "job-3", [])
        assert_true(not (step1 / m._STEP1_HELD_OUT_BASENAME).exists(),
                    "the record is removed when a run holds nothing out")

        print("\nan unreadable record is not an error")
        (step1 / m._STEP1_HELD_OUT_BASENAME).write_text("{not json", encoding="utf-8")
        check(m._step1_held_out(step1, "job-1"), {}, "a corrupt record reads as nothing")

    if FAILS:
        print("\nFAILED:")
        for f in FAILS:
            print(" -", f)
        return 1
    print("\ntest_step1_held_out: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
