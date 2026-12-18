"""A sample whose Step 1 run stopped with an error still has a Results row.

Such a sample writes no stats workbook, so the Results scan makes no row for
it, and it used to leave the Results table altogether: the table where a
sample's Kraken buttons are, when Kraken is what an errored sample needs next
(18 December 2026, an FMD run where the chooser found too little virus). The
browser now builds its row from /step1/status, which therefore has to carry a
date for it.

What this pins:
  * an errored sample's status entry carries run_date, the date its folder
    last changed, in the form the Results table's date filter reads;
  * it does so from a fresh status and from the cached one alike;
  * a sample in any other state carries none.

Run directly:  <conda>/bin/python backend/app/test_step1_error_rows.py
"""

from __future__ import annotations

import gzip
import os
import sys
import tempfile
from datetime import datetime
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
        failed = step1 / "FAILED-01"
        (failed / ".provenance").mkdir(parents=True)
        (failed / ".provenance" / "exit_code").write_text("1\n", encoding="utf-8")
        (failed / "run_step1.log").write_text("boom\n", encoding="utf-8")
        write_fastq(failed / "FAILED-01_R1.fastq.gz")
        fresh = step1 / "NEW-01"
        fresh.mkdir(parents=True)
        write_fastq(fresh / "NEW-01_R1.fastq.gz")
        # A fixed, long-past time, so the folder is settled and the date known.
        when = datetime(2026, 12, 1, 9, 30, 0).timestamp()
        os.utime(failed, (when, when))
        want = "2026-12-01T09:30:00"

        cfg: dict = {}
        m.load_config = lambda: cfg
        m._project_dir_for = lambda c, p: project

        print("a fresh status")
        m._STEP1_STATUS_CACHE.clear()
        by_sample = {s["sample"]: s for s in m.step1_status("proj")["samples"]}
        check(by_sample["FAILED-01"]["status"], "error", "the failed sample reads as an error")
        check(by_sample["FAILED-01"].get("run_date"), want,
              "its entry carries the date its folder last changed")
        check("run_date" in by_sample["NEW-01"], False,
              "a sample that has not run carries no date")

        print("\nthe cached status")
        by_sample = {s["sample"]: s for s in m.step1_status("proj")["samples"]}
        check(by_sample["FAILED-01"].get("run_date"), want,
              "a terminal row served from the status cache carries it too")

    if FAILS:
        print("\nFAILED:")
        for f in FAILS:
            print(" -", f)
        return 1
    print("\ntest_step1_error_rows: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
