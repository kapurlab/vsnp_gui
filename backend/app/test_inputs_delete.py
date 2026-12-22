"""Removing one read file from "Ready to run".

The × beside a sample deletes its read files from <project>/download/. Most of
those files are real — uploaded, or fetched from SRA — but "Browse server
files" links a folder in as SYMLINKS to wherever the reads live. The route
used to resolve the name before checking it was inside download/, so every
linked read resolved to its source, failed the check and answered "Invalid
filename": a linked sample could not be removed at all, and a run folder
delivered twice could not be cut down to one copy of each sample (21 December
2026, an FMD panel's reads).

What this pins:
  * a linked read is removed, and the reads it pointed at are untouched;
  * a real file is removed as before;
  * a link whose source has gone away can still be removed;
  * a name that is not a plain file name in download/ is still refused, and a
    name that is not there is still 404.

Run directly:  python test_inputs_delete.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.main as m  # noqa: E402
from fastapi import HTTPException  # noqa: E402

FAILED = 0


def check(label: str, cond: bool) -> None:
    global FAILED
    if cond:
        print(f"  OK  {label}")
    else:
        FAILED += 1
        print(f"  FAIL {label}")


def refused(filename: str) -> int:
    """The status the route answers with, or 0 when it deletes."""
    try:
        m.project_input_delete("p1", filename)
    except HTTPException as e:
        return e.status_code
    return 0


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="inputs_delete_")).resolve()
    try:
        source = tmp / "run_folder"          # where the reads really are
        source.mkdir()
        proj = tmp / "projects" / "p1"
        download = proj / "download"
        download.mkdir(parents=True)

        reads = source / "S1_R1.fastq.gz"
        reads.write_bytes(b"\x1f\x8b reads")
        (download / "S1_R1.fastq.gz").symlink_to(reads)
        (download / "S2_R1.fastq.gz").write_bytes(b"\x1f\x8b uploaded")
        (download / "S3_R1.fastq.gz").symlink_to(source / "gone.fastq.gz")

        m.load_config = lambda: {"projects_root": str(proj.parent)}
        m._project_dir_for = lambda _cfg, _name: proj

        print("[a linked read]")
        check("it is removed", m.project_input_delete("p1", "S1_R1.fastq.gz")
              == {"deleted": "S1_R1.fastq.gz"})
        check("the name is gone from download/",
              not (download / "S1_R1.fastq.gz").is_symlink())
        check("the reads it pointed at are untouched", reads.is_file())

        print("[a real file]")
        check("it is removed", refused("S2_R1.fastq.gz") == 0)
        check("and it is gone", not (download / "S2_R1.fastq.gz").exists())

        print("[a link whose source has gone away]")
        check("it can still be removed", refused("S3_R1.fastq.gz") == 0)
        check("and the name is free again",
              not (download / "S3_R1.fastq.gz").is_symlink())

        print("[names that are not a file in download/]")
        for bad in ("../project.json", "sub/dir.fastq.gz", r"..\..\etc", ".hidden", ""):
            check(f"{bad!r} is refused", refused(bad) == 400)
        check("a name that is not there is 404", refused("nothing.fastq.gz") == 404)

        print("PASS" if not FAILED else f"{FAILED} FAILURE(S)")
        return 1 if FAILED else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
