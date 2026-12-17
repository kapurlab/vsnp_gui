"""A failed Step 2 says why in run_metadata.json.

USDA SciComp, 2026-12-16: a ~10,000-VCF comparison failed after 1 h 49 min. The
record held `exit_code: 1`, two inputs and no error, so it could not say what
went wrong or even how big the run was.

Each case here is a real process started by the real JobManager, so the log
being read is laid out as a real one is.

  cd backend/app && ../../env/bin/python test_step2_failure_reason.py
"""

import shlex
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.jobs import JobManager  # noqa: E402
from app.provenance_writer import describe_failure  # noqa: E402

FAILS = []


def check(ok, what, got=None):
    print(f"  {'OK  ' if ok else 'FAIL'}  {what}")
    if not ok:
        FAILS.append(f"{what}\n    got: {got!r}")


def run(tmp, name, body, expect_exit):
    """Run `body` as a script through the job runner; describe its failure."""
    script = Path(tmp) / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    seen = {}
    jm = JobManager(Path(tmp) / "jobs")

    def finalize(job_id, exit_code, started_at, finished_at):
        log = Path(jm.get_job(job_id)["log_path"])
        seen.update(exit=exit_code, log=log, out=describe_failure(exit_code, log))

    jm.start_job(name, f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}",
                 cwd=Path(tmp), finalize_callback=finalize)
    deadline = time.time() + 60
    while "out" not in seen and time.time() < deadline:
        time.sleep(0.05)
    check(seen.get("exit") == expect_exit, f"{name}: exit code {expect_exit}", seen.get("exit"))
    return seen["out"], seen["log"]


WORKER = '''
import os, signal
from concurrent import futures
def f(i):
    if i == 5:
        os.kill(os.getpid(), signal.SIGKILL)
    return i
if __name__ == "__main__":
    print("Processing: Pool processing with 4 cpus...")
    with futures.ProcessPoolExecutor(4) as p:
        list(p.map(f, range(50)))
'''

with tempfile.TemporaryDirectory() as tmp:
    out, log = run(tmp, "late_output", '''
import atexit
atexit.register(lambda: print("closing line\\n" * 100))
for i in range(100):
    print(f"progress line {i}")
raise RuntimeError("group X is not an alignment")
''', 1)
    text = log.read_text()
    check(text.index("Traceback") < text.index("closing line"),
          "this log has output after the traceback", text[-400:])
    check(out["reason"] == "RuntimeError: group X is not an alignment",
          "the error is found above the trailing output", out["reason"])
    check(out["log_excerpt"][0].startswith("Traceback")
          and out["log_excerpt"][-1].startswith("RuntimeError"),
          "the excerpt is the traceback", out["log_excerpt"])
    check(out["log_path"] == str(log), "the log is named", out["log_path"])

    out, _ = run(tmp, "worker_killed", WORKER, 1)
    check("worker process was killed" in out["reason"] and "memory" in out["reason"],
          "a killed worker is explained", out["reason"])

    out, _ = run(tmp, "memory", "raise MemoryError('Unable to allocate 14.3 GiB for an array')", 1)
    check(out["reason"].startswith("The run ran out of memory:") and "14.3 GiB" in out["reason"],
          "a refused allocation is explained", out["reason"])

    out, _ = run(tmp, "quota", "raise OSError(122, 'Disk quota exceeded')", 1)
    check(out["reason"].startswith("The disk is full or over quota:"),
          "a full disk is explained", out["reason"])

    out, _ = run(tmp, "killed", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)", -9)
    check("signal 9" in out["reason"], "a killed run is explained", out["reason"])

    out, _ = run(tmp, "said", '''
print("###   groupA: ExternalToolError: raxml failed")
print()
print("### No group produced a table or tree. See the 1 failure(s) reported above.")
raise SystemExit(1)
''', 1)
    check(out["reason"].startswith("### No group produced"), "vsnp3's own message is used", out["reason"])
    check(any("raxml failed" in ln for ln in out["log_excerpt"]),
          "and the lines above it are kept", out["log_excerpt"])
    check(not any("finished_at_utc" in ln for ln in out["log_excerpt"]),
          "the job runner's closing lines are left out", out["log_excerpt"])

    out = describe_failure(1, Path(tmp) / "absent.log")
    check("exit code 1" in out["reason"] and out["log_excerpt"] == [],
          "a missing log does not raise", out)
    out = describe_failure(137, None)
    check("signal 9" in out["reason"] and out["log_path"] is None, "no log at all", out)

if FAILS:
    print("\n".join(["", "FAILED:"] + FAILS))
    sys.exit(1)
print("ok — step 2 failure reason")
