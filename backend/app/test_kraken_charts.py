"""One Krona button per Kraken database: each chart knows its database.

A sample can be run against several Kraken2 databases, and each run adds a
Krona chart named only by its time. The Step 1 Files panel shows one Krona
button per database (2026-12-18), so the server has to say, for every chart,
which database made it, or that it does not know. This checks:

  * a run started from vSNP logs its command as it starts and, when it ends,
    records the database of the chart it added;
  * two runs with two databases give two charts, each named for its own;
  * with the end record gone (the server stopped mid-run), the start log alone
    still names them; with a run that left no log in between, it names neither
    of the two charts in that span rather than guess;
  * the Kraken app's own run log is read the same way;
  * the kraken log names only the newest chart, and only when it was written
    during that chart's run; a new run writes that name down before it
    replaces the log;
  * the Krona route opens the chart asked for, and nothing outside the folder.

The pipeline is a stand-in that writes a chart the way the real one names it.
Run directly:  python test_kraken_charts.py   (needs fastapi importable)
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
TMP = Path(_TMP.name).resolve()
os.environ["XDG_CONFIG_HOME"] = str(TMP / "config")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402

from app import kraken_charts  # noqa: E402
from app import main  # noqa: E402
from app.jobs import JobManager  # noqa: E402

STAND_IN = """
import pathlib, sys, datetime
sample = pathlib.Path(sys.argv[sys.argv.index("-r1") + 1]).name.split("_R1")[0]
stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
db = sys.argv[sys.argv.index("-k") + 1]
pathlib.Path("kraken").mkdir(exist_ok=True)
pathlib.Path("kraken/kraken_log.txt").write_text("DB used: " + db)
pathlib.Path(f"kraken/{sample}_{stamp}_krona.html").write_text("chart from " + db)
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


def make_db(name):
    db = TMP / "dbs" / name
    db.mkdir(parents=True)
    for f in ("hash.k2d", "opts.k2d", "taxo.k2d"):
        (db / f).write_bytes(b"x")
    return db


def chart(folder, sample, when, text="chart"):
    p = folder / "kraken" / f"{sample}_{when.strftime('%Y-%m-%d_%H-%M-%S')}_krona.html"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    t = time.mktime(when.timetuple()) + 5
    os.utime(p, (t, t))
    return p


def app_log(folder, blocks):
    """The Kraken app's run log, as it writes it."""
    prov = folder / ".provenance"
    prov.mkdir(parents=True, exist_ok=True)
    text = ""
    for when, db in blocks:
        text += ("# ================================================================\n"
                 "# kraken_id_parse_gui - run command\n"
                 f"# run at:      {when.strftime('%Y-%m-%d %H:%M:%S')} -0600\n"
                 "# job:         p/s — Kraken-only (Krona)\n"
                 "# ----------------------------------------------------------------\n"
                 "# Command executed (copy/paste to reproduce):\n"
                 f"/env/bin/python -u /x/bin/kraken_id_parse.py -r1 /d/s_1.fastq.gz -k {db} --kraken-only\n\n")
    (prov / kraken_charts.KRAKEN_APP_RUN_LOG).write_text(text)


def by_db(charts):
    return [(c["database"], c["basis"]) for c in charts]


def through_vsnp() -> None:
    print("Runs started from vSNP")
    tool = TMP / "kraken_id_parse_gui"
    (tool / "bin").mkdir(parents=True)
    (tool / "bin" / "kraken_id_parse.py").write_text(STAND_IN)
    standard, viral = make_db("k2_standard_08gb"), make_db("k2_viral")
    project = TMP / "projects" / "p1"
    reads = project / "download"
    reads.mkdir(parents=True)
    for s in ("s1", "s2"):
        for r in ("R1", "R2"):
            (reads / f"{s}_{r}.fastq.gz").write_bytes(b"x")

    main._KRAKEN_GUI_ROOT = tool
    main.load_config = lambda: {"projects_root": str(TMP / "projects")}
    main._project_dir_for = lambda cfg, name: TMP / "projects" / name
    main._kdb.why_unusable = lambda path: ""
    main._resolve_kraken_runtime = lambda: {
        "python": sys.executable, "gui_root": str(tool), "env_bin": "", "looked": []}
    main.job_manager = JobManager(TMP / "jobs")

    def run(db, sample="s1"):
        req = main.KrakenRunRequest(sample=sample, kraken_db=str(db), mode="kraken_only")
        jid = main.kraken_run("p1", req)["job_id"]
        wait_for(lambda: main.job_manager.get_job(jid)["status"] in ("succeeded", "failed"), "the run to end")
        check(main.job_manager.get_job(jid)["status"] == "succeeded", f"the run with {db.name} ran")
        time.sleep(1.1)  # real runs take minutes; the chart names are to the second

    check(main.kraken_sample_charts("p1", "s1") == {"project": "p1", "sample": "s1", "present": False, "charts": []},
          "no Kraken folder: present is false, no charts")
    run(standard)
    run(viral)
    folder = project / "kraken" / "s1"
    charts = main.kraken_sample_charts("p1", "s1")["charts"]
    check(by_db(charts) == [("k2_viral", "recorded"), ("k2_standard_08gb", "recorded")],
          "two databases, two charts, newest first, each recorded with its own database")
    check(charts[0]["database_path"] == str(viral), "the chart carries the database's full path too")
    log = (folder / ".provenance" / kraken_charts.VSNP_RUN_LOG).read_text()
    check(log.count("# run at:") == 2 and f"-k {viral}" in log and "# job:         p1/s1 — Kraken-only (Krona)" in log,
          "each run's command is logged beside the results as it starts")

    opened = main.kraken_sample_krona("p1", "s1", chart=charts[1]["relpath"])
    check(Path(opened.path).read_text() == f"chart from {standard}", "the Krona route opens the chart asked for")
    check(Path(main.kraken_sample_krona("p1", "s1").path).read_text() == f"chart from {viral}",
          "without a chart named, it opens the newest, as before")
    for bad in ("../../../etc/passwd", "kraken/kraken_log.txt", "kraken/nope_krona.html"):
        try:
            main.kraken_sample_krona("p1", "s1", chart=bad)
            raise AssertionError(f"served {bad}")
        except HTTPException as e:
            check(e.status_code == 404, f"refuses {bad!r}")

    (folder / ".provenance" / kraken_charts.RECORD).unlink()
    check(by_db(main.kraken_sample_charts("p1", "s1")["charts"])
          == [("k2_viral", "run log"), ("k2_standard_08gb", "run log")],
          "with the end record gone, the start log names both charts")

    # A chart from before runs were recorded, known only from the kraken log.
    earlier = project / "kraken" / "s2"
    stamp = datetime(2026, 7, 23, 7, 6, 24)
    chart(earlier, "s2", stamp)
    log = earlier / "kraken" / "kraken_log.txt"
    log.write_text(f"DB used: {standard}")
    during = time.mktime(stamp.timetuple()) + 2
    os.utime(log, (during, during))
    check(by_db(main.kraken_sample_charts("p1", "s2")["charts"]) == [("k2_standard_08gb", "kraken log")],
          "an earlier chart is named from the kraken log")
    run(viral, "s2")
    check(by_db(main.kraken_sample_charts("p1", "s2")["charts"])
          == [("k2_viral", "recorded"), ("k2_standard_08gb", "kraken log")],
          "a run with another database replaces that log, and the earlier chart keeps its name")


def from_the_records() -> None:
    print("Charts the record does not cover")
    t = datetime(2026, 8, 21, 11, 0, 0)

    def at(minutes):
        return datetime.fromtimestamp(time.mktime(t.timetuple()) + minutes * 60)

    one = TMP / "older" / "s"
    chart(one, "s", at(0.1))
    chart(one, "s", at(10.1))
    app_log(one, [(at(0), "/dbs/k2_standard_08gb"), (at(10), "/dbs/k2_pluspf/")])
    check(by_db(kraken_charts.charts(one)) == [("k2_pluspf", "run log"), ("k2_standard_08gb", "run log")],
          "the Kraken app's run log names each chart by the run whose span holds it")

    two = TMP / "unlogged" / "s"
    chart(two, "s", at(0.1))
    chart(two, "s", at(5.1))  # a run between, from before runs were logged
    chart(two, "s", at(10.1))
    app_log(two, [(at(0), "/dbs/k2_standard_08gb"), (at(10), "/dbs/k2_viral")])
    check(by_db(kraken_charts.charts(two)) == [("k2_viral", "run log"), (None, None), (None, None)],
          "two charts in one run's span: neither is named, rather than guess")

    three = TMP / "logonly" / "s"
    old, new = chart(three, "s", at(0.1)), chart(three, "s", at(10.1))
    log = three / "kraken" / "kraken_log.txt"
    log.write_text("DB used: /dbs/k2_viral")
    during = time.mktime(at(10.1).timetuple()) + 2  # after the chart's stamp, before the chart file
    os.utime(log, (during, during))
    check(by_db(kraken_charts.charts(three)) == [("k2_viral", "kraken log"), (None, None)],
          "the kraken log names the newest chart only")
    later = time.mktime(at(30).timetuple())
    os.utime(log, (later, later))  # a later run that failed before its chart
    check(by_db(kraken_charts.charts(three)) == [(None, None), (None, None)],
          "a kraken log written after the newest chart was made names nothing")
    check([c["run_at"] for c in kraken_charts.charts(three)] == ["2026-08-21 11:10", "2026-08-21 11:00"],
          "every chart still says when it ran")
    check(old.is_file() and new.is_file(), "reading never changes the folder")


if __name__ == "__main__":
    through_vsnp()
    from_the_records()
    print("\nAll Krona chart database tests passed.")
