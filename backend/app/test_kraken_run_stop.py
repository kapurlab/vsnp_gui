"""Several Kraken runs at once: each can be listed, and one can be stopped.

Two runs sent to the background left only the last one reachable (2026-12-17),
and no Kraken run could be stopped at all. The page's half is
KrakenRunStack.jsx; this checks what it relies on from the server:

  * /api/kraken/runs/active names every run still going, oldest first, with
    the settings it was started with, so a reloaded page can show it again;
  * stopping one ends that run and every process under it, and no other;
  * a run stopped before it has a Krona chart takes its output folder with it
    (a folder there means "this sample has Kraken results" to the page), while
    a run with a chart, or a folder from an earlier run, keeps everything.

The pipeline is a stand-in that starts a child process and waits.
Run directly:  python test_kraken_run_stop.py   (needs fastapi importable)
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
TMP = Path(_TMP.name).resolve()
os.environ["XDG_CONFIG_HOME"] = str(TMP / "config")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import main  # noqa: E402
from app.jobs import JobManager  # noqa: E402

STAND_IN = """
import pathlib, subprocess, sys, time
if "with_chart" in sys.argv[sys.argv.index("-r1") + 1]:
    pathlib.Path("kraken").mkdir(exist_ok=True)
    pathlib.Path("kraken/x_krona.html").write_text("chart")
child = subprocess.Popen(["sleep", "120"])
pathlib.Path("child.pid").write_text(str(child.pid))
child.wait()
"""


def check(condition, label):
    if not condition:
        raise AssertionError(label)
    print(f"  OK  {label}")


def wait_for(pred, what, timeout=15.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def main_test() -> int:
    tool = TMP / "kraken_id_parse_gui"
    (tool / "bin").mkdir(parents=True)
    (tool / "bin" / "kraken_id_parse.py").write_text(STAND_IN)
    db = TMP / "db"
    db.mkdir()
    for name in ("hash.k2d", "opts.k2d", "taxo.k2d"):
        (db / name).write_bytes(b"x")
    project = TMP / "projects" / "p1"
    reads = project / "download"
    reads.mkdir(parents=True)
    for s in ("early", "other", "with_chart", "rerun"):
        (reads / f"{s}_R1.fastq.gz").write_bytes(b"x")
        (reads / f"{s}_R2.fastq.gz").write_bytes(b"x")

    main._KRAKEN_GUI_ROOT = tool
    main.load_config = lambda: {"projects_root": str(TMP / "projects")}
    main._project_dir_for = lambda cfg, name: TMP / "projects" / name
    main._kdb.why_unusable = lambda path: ""
    main._resolve_kraken_runtime = lambda: {
        "python": sys.executable, "gui_root": str(tool), "env_bin": "", "looked": []}
    main.job_manager = JobManager(TMP / "jobs")

    def run(sample, **kw):
        req = main.KrakenRunRequest(sample=sample, kraken_db=str(db), **kw)
        jid = main.kraken_run("p1", req)["job_id"]
        pid_file = project / "kraken" / sample / "child.pid"
        wait_for(lambda: pid_file.is_file() and pid_file.read_text(), f"{sample} to start")
        return jid, int(pid_file.read_text())

    def stop(jid):
        main.job_stop(jid)
        wait_for(lambda: main.job_manager.get_job(jid)["status"] == "cancelled", "the run to stop")

    def active():
        return main.kraken_runs_active()["runs"]

    check(active() == [], "nothing is listed before a run starts")
    early, early_child = run("early", mode="parse_only", taxon="Mycobacterium")
    other, other_child = run("other", mode="kraken_only")
    runs = active()
    check([r["job_id"] for r in runs] == [early, other], "both runs are listed, oldest first")
    check((runs[0]["project"], runs[0]["sample"], runs[0]["mode"], runs[0]["taxon"], runs[0]["kraken_db"])
          == ("p1", "early", "parse_only", "Mycobacterium", str(db)),
          "a listed run says what it was started with")
    check(bool(runs[0]["started_at"]), "and when")

    kraken = project / "kraken"
    stop(early)
    wait_for(lambda: not alive(early_child), "the stopped run's child to end")
    check([r["job_id"] for r in active()] == [other] and alive(other_child),
          "stopping one ends its child process and leaves the other running")
    wait_for(lambda: sorted(p.name for p in kraken.iterdir()) == ["other"], "the folder to go")
    check(main.kraken_samples("p1")["samples"] == ["other"],
          "stopped before its chart, the run leaves no folder behind")

    again, _ = run("early", mode="kraken_only")
    check(again in [r["job_id"] for r in active()], "the same sample can be run again")
    stop(again)

    charted, _ = run("with_chart", mode="full", taxon="Mycobacterium")
    stop(charted)
    time.sleep(0.5)
    check((kraken / "with_chart" / "kraken" / "x_krona.html").is_file(),
          "stopped after its chart, the run keeps it")

    newer = kraken / "with_chart" / "kraken" / "a_second_run_krona.html"
    newer.write_text("the second run's chart")
    os.utime(kraken / "with_chart" / "kraken" / "x_krona.html", (1, 1))
    check(Path(main.kraken_sample_krona("p1", "with_chart").path) == newer,
          "run again, the Krona button opens the newer chart")

    (kraken / "rerun").mkdir()
    (kraken / "rerun" / "report.html").write_text("an earlier run's report")
    redo, _ = run("rerun", mode="kraken_only")
    stop(redo)
    time.sleep(0.5)
    check((kraken / "rerun" / "report.html").is_file(),
          "a folder that was there before the stopped run is never removed")

    stop(other)
    check(active() == [], "nothing is listed once every run has ended")
    print("\nAll Kraken run/stop tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main_test())
