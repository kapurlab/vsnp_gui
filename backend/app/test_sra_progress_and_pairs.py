"""SRA Download: a paired run's leftover file is not a sample, NCBI's route can
stall without hanging the job, and the panel can say where a download stands.

Three things a first-time user hit on one practice set (NCAH, 2026-12-07):

* SRR6797355 is a paired run that NCBI and ENA both deliver with a third, tiny
  file of reads whose mate is missing (<acc>.fastq.gz, 52 kB, beside two 71 MB
  mates). The Ready to run list showed it as a second, single-end sample, so
  nine accessions read as ten, and Grab copied it into the sample's folder.
* Method 1 fetched NCBI's .sra with `wget -q` and no time limit. One transfer
  went quiet; the job sat at 8 of 9 with nothing in the log, for as long as
  anyone waited. It now goes through fetch_resumable (stall limit, resume,
  progress lines), which has to accept a file that is not gzip.
* The panel said "Downloading 9 accessions…" and a timer, nothing else. The
  script now keeps a per-accession record that progress_summary reads.

Run directly:  python test_sra_progress_and_pairs.py
"""

from __future__ import annotations

import gzip
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import sra, step1_staging
import test_sra_ena_fallback as ena

ACC = ena.ACC
THREE = (
    "run_accession\tfastq_ftp\n"
    f"{ACC}\tftp.sra.ebi.ac.uk/vol1/fastq/SRR338/087/{ACC}/{ACC}.fastq.gz;"
    f"ftp.sra.ebi.ac.uk/vol1/fastq/SRR338/087/{ACC}/{ACC}_1.fastq.gz;"
    f"ftp.sra.ebi.ac.uk/vol1/fastq/SRR338/087/{ACC}/{ACC}_2.fastq.gz\n"
)
check = ena.check


def run_bash(names: list[str], call: str, files: dict[str, bytes]) -> tuple[int, str, list[str]]:
    work = Path(tempfile.mkdtemp(prefix="sra-"))
    try:
        for name, body in files.items():
            (work / name).write_bytes(body)
        harness = "set -u\n" + "".join(ena.function_source(n) for n in names) + "\n" + call + "\n"
        p = subprocess.run(["bash", "-c", harness], cwd=work, capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr, sorted(os.listdir(work))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_ena_skips_the_leftover() -> None:
    print("\n[ENA lists a paired run with a third file: only the pair is fetched]")
    rc, out, files, fetched = ena.run_method3([THREE])
    check(rc == 0, "method3 succeeds")
    check(files == [f"{ACC}_1.fastq.gz", f"{ACC}_2.fastq.gz"], f"the pair alone is written ({files})")
    check(not any(u.endswith(f"/{ACC}.fastq.gz") for u in fetched), "the leftover is never fetched")
    check("reads without a mate" in out, "the log says why")


def test_ena_single_end_untouched() -> None:
    print("\n[a single-end run's one file is still fetched]")
    one = ("run_accession\tfastq_ftp\n"
           f"{ACC}\tftp.sra.ebi.ac.uk/vol1/fastq/SRR338/087/{ACC}/{ACC}.fastq.gz\n")
    rc, out, files, fetched = ena.run_method3([one])
    check(rc == 0 and files == [f"{ACC}.fastq.gz"], f"single-end file kept ({files})")


def test_drop_leftover() -> None:
    print("\n[drop_unpaired_leftover removes the third file of a pair, nothing else]")
    names = ["human", "size_of", "drop_unpaired_leftover"]
    rc, out, files = run_bash(names, f'drop_unpaired_leftover "{ACC}"', {
        f"{ACC}.fastq.gz": b"x" * 52000, f"{ACC}_1.fastq.gz": b"1", f"{ACC}_2.fastq.gz": b"2"})
    check(rc == 0, "runs")
    check(files == [f"{ACC}_1.fastq.gz", f"{ACC}_2.fastq.gz"], f"leftover removed ({files})")
    check("51 kB" in out, f"and its size is named ({out.strip()})")
    rc, out, files = run_bash(names, f'drop_unpaired_leftover "{ACC}"', {f"{ACC}.fastq.gz": b"x"})
    check(files == [f"{ACC}.fastq.gz"], "a single-end run's file is kept")
    rc, out, files = run_bash(names, f'drop_unpaired_leftover "{ACC}"', {
        f"{ACC}.fastq.gz": b"x", f"{ACC}_1.fastq.gz": b"1"})
    check(len(files) == 2, "a lone mate is not a pair: nothing removed")


def test_sra_file_is_not_gzip_checked() -> None:
    print("\n[fetch_resumable with 'none' keeps a file that is not gzip (an .sra)]")
    rc, out, files, seen, _took = run_fetch_none("/damaged")
    check(rc == 0, f"accepted ({out.strip()[-120:]})")
    check("out.fastq.gz" in files and files["out.fastq.gz"].startswith(b"this is not"),
          "written under its real name")


def run_fetch_none(path: str):
    """ena.run_fetch, but calling fetch_resumable with check=none."""
    patched = ena.function_source
    import http.server
    import threading
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ena._Stalling)
    srv.daemon_threads = True
    srv.seen = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    work = Path(tempfile.mkdtemp(prefix="stall-"))
    try:
        harness = (
            "set -u\nsleep() { :; }\n" + ena.stall_setting() + "\n"
            + patched("human") + patched("size_of") + patched("fetch_resumable")
            + f'\nfetch_resumable "http://127.0.0.1:{srv.server_address[1]}{path}" out.fastq.gz none\n'
        )
        env = dict(os.environ, SRA_STALL_SECONDS="2", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
        t0 = time.time()
        p = subprocess.run(["bash", "-c", harness], cwd=work, env=env,
                           capture_output=True, text=True, timeout=120)
        files = {f.name: f.read_bytes() for f in work.iterdir()}
        return p.returncode, p.stdout + p.stderr, files, list(srv.seen), time.time() - t0
    finally:
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(work, ignore_errors=True)


def test_method1_has_no_untimed_wget() -> None:
    print("\n[method 1 never fetches with an untimed wget]")
    src = ena.function_source("method1")
    check('fetch_resumable "$url" "$sra_file" none' in src, "curl route goes through fetch_resumable")
    for line in src.splitlines():
        if re.search(r"\bwget\b", line) and not line.strip().startswith(("#", "echo")):
            check("--timeout=" in line, f"the wget fallback has a time limit: {line.strip()}")
    script = sra.build_download_script(Path("/nonexistent"), [ACC], allow_insecure_https=False)
    check('[ "$HAS_FASTERQ" -eq 1 ] && { [ "$HAS_CURL" -eq 1 ] || [ "$HAS_WGET" -eq 1 ]; }' in script,
          "method 1 needs fasterq-dump plus curl or wget, not wget specifically")
    exported = " ".join(re.findall(r"^export -f (.*)$", script, re.M)).split()
    for fn in ("drop_unpaired_leftover", "finish_one", "fetch_resumable", "human", "size_of"):
        check(fn in exported, f"{fn} is exported to the xargs workers")
    check(re.search(r"^export STEP1_DIR PROGRESS_DIR$", script, re.M) is not None,
          "PROGRESS_DIR is exported to the workers")


def test_progress_summary() -> None:
    print("\n[progress_summary: finished, running (with bytes), waiting]")
    root = Path(tempfile.mkdtemp(prefix="prog-"))
    try:
        p = root / ".sra_progress"
        p.mkdir()
        accs = ["SRR1", "SRR2", "SRR3", "SRR4", "SRR10"]
        (p / "accessions").write_text("\n".join(accs) + "\n")
        (p / "route").write_text("ena\n")
        for a in ("SRR1", "SRR2", "SRR3"):
            (p / f"{a}.start").write_text("0")
        (p / "SRR1.done").write_text("ok\n")
        (p / "SRR2.done").write_text("fail\n")
        (root / "SRR3_1.fastq.gz.part").write_bytes(b"x" * 1000)
        (root / "SRR3_1.fastq.gz").write_bytes(b"x" * 10)  # not a different sample's
        (root / "SRR10_1.fastq.gz").write_bytes(b"y" * 5000)  # SRR1's prefix, but not SRR1
        old = time.time() - 900
        os.utime(root / "SRR3_1.fastq.gz.part", (old, old))
        os.utime(root / "SRR3_1.fastq.gz", (old, old))
        os.utime(p / "SRR3.start", (old - 60, old - 60))  # the worker began before the stall
        s = sra.progress_summary(root)
        check(s["total"] == 5 and s["route"] == "ena", f"total and route ({s['total']}, {s['route']})")
        check(s["finished"]["downloaded"] == ["SRR1"] and s["finished"]["failed"] == ["SRR2"],
              f"finished buckets ({s['finished']})")
        check(len(s["running"]) == 1 and s["running"][0]["accession"] == "SRR3", "SRR3 is running")
        r = s["running"][0]
        check(r["bytes"] == 1010, f"its bytes are its own files only ({r['bytes']})")
        check(r["phase"] == "downloading", f"phase ({r['phase']})")
        check(r["last_change"] >= old - 1 and r["last_change"] < time.time() - 600,
              "last change is when its files last grew, so a stall is visible")
        check(s["waiting"] == 2, f"SRR4 and SRR10 are waiting ({s['waiting']})")
        (root / "SRR3.sra").write_bytes(b"s")
        check(sra.progress_summary(root)["running"][0]["phase"] == "converting",
              "a whole .sra on disk reads as converting")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    empty = Path(tempfile.mkdtemp(prefix="prog-"))
    try:
        s = sra.progress_summary(empty)
        check(s["total"] == 0 and s["running"] == [], "no record: an empty summary, not an error")
    finally:
        shutil.rmtree(empty, ignore_errors=True)


def test_grab_leaves_the_leftover() -> None:
    print("\n[Grab stages the pair and leaves a paired run's leftover in download/]")
    root = Path(tempfile.mkdtemp(prefix="grab-"))
    try:
        dl, s1 = root / "download", root / "step1"
        dl.mkdir()
        s1.mkdir()
        rec = b"@r1\nACGT\n+\nIIII\n"
        for name in (f"{ACC}.fastq.gz", f"{ACC}_1.fastq.gz", f"{ACC}_2.fastq.gz", "SRR9.fastq.gz"):
            (dl / name).write_bytes(gzip.compress(rec))
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            summary = step1_staging.stage(dl, s1)
        staged = sorted(p.name for p in (s1 / ACC).iterdir())
        check(staged == [f"{ACC}_1.fastq.gz", f"{ACC}_2.fastq.gz"], f"pair only ({staged})")
        check((dl / f"{ACC}.fastq.gz").exists(), "the leftover stays in download/")
        check(sorted(p.name for p in (s1 / "SRR9").iterdir()) == ["SRR9.fastq.gz"],
              "a single-end sample still stages")
        check(summary["groups"] == 2, f"two samples, not three ({summary['groups']})")
        check("reads without a mate" in buf.getvalue(), "the Grab log says why")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    if not shutil.which("bash") or not shutil.which("awk") or not shutil.which("curl"):
        print("SKIP: needs bash, awk and curl")
        return 0
    test_ena_skips_the_leftover()
    test_ena_single_end_untouched()
    test_drop_leftover()
    test_sra_file_is_not_gzip_checked()
    test_method1_has_no_untimed_wget()
    test_progress_summary()
    test_grab_leaves_the_leftover()
    print("\nall SRA progress and pair checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
