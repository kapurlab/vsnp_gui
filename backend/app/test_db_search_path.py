"""Databases are looked for in every root, and a broken copy never wins.

A site keeps the shared databases and a user may hold one of their own. Until
now whichever root answered DB_ROOT was the only copy this tool could see, so a
user who had run `setup-databases` stopped seeing the site's.

The half that matters: nearest-first cannot mean nearest-whatever-its-state.
NCAH, 2026-12-10, k2_viral had been unpacked into the folder named
k2_standard_08gb -- hash.k2d present at 0.65 GB, kraken2 ran, 0.1% of a TB
sample classified. That reads as an empty sample, and a copy like it sitting in
a home folder would hide a good shared one the same way.

Run directly:  <conda>/bin/python backend/app/test_db_search_path.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import main as M  # noqa: E402
from app import config as C  # noqa: E402

FAILED = []
GB = 1024 ** 3


def check(label, ok):
    print(("  OK  " if ok else "  FAIL") + "  " + label)
    if not ok:
        FAILED.append(label)


def _kdb(d: Path, gb: float) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "hash.k2d", "wb") as f:
        f.truncate(int(gb * GB))
    return d


def _blast(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "ref_prok_rep_genomes.nin").write_bytes(b"x")
    return d


def test_kraken_across_roots():
    print("Kraken2: the first copy fit to run on, in root order")
    saved = M.DB_ROOTS
    try:
        with tempfile.TemporaryDirectory() as tmp:
            mine, site = Path(tmp) / "mine", Path(tmp) / "site"
            bad = _kdb(mine / "kraken2" / "k2_standard_08gb", 0.65)
            good = _kdb(site / "kraken2" / "k2_standard_08gb", 7)

            M.DB_ROOTS = [mine, site]
            check("my 0.65 GB copy is passed over",
                  M._existing_site_kraken_db() == str(good))
            M.DB_ROOTS = [site, mine]
            check("and the whole one answers whichever order they are in",
                  M._existing_site_kraken_db() == str(good))

            M.DB_ROOTS = [mine]
            check("with only a broken copy it is still named, so the checks "
                  "can say what is wrong with it", M._existing_site_kraken_db() == str(bad))

            M.DB_ROOTS = [Path(tmp) / "empty"]
            check("and nowhere at all is \"\", not a path that cannot exist",
                  M._existing_site_kraken_db() == "")
    finally:
        M.DB_ROOTS = saved


def test_blast_across_roots():
    print("BLAST: the first root whose prefix has files")
    saved = M.DB_ROOTS
    try:
        with tempfile.TemporaryDirectory() as tmp:
            mine, site = Path(tmp) / "mine", Path(tmp) / "site"
            (mine / "blast").mkdir(parents=True)
            _blast(site / "blast")
            M.DB_ROOTS = [mine, site]
            check("a root without the files is skipped for one that has them",
                  M._existing_site_blast_db() == str(site / "blast" / "ref_prok_rep_genomes"))
            M.DB_ROOTS = [mine]
            check("none anywhere is \"\", so the pipeline keeps its own default",
                  M._existing_site_blast_db() == "")
    finally:
        M.DB_ROOTS = saved


def test_roots_include_the_write_root():
    print("the roots always include the one downloads are written to")
    check("DB_ROOT is among DB_ROOTS", any(
        str(r) == str(C.DB_ROOT) for r in C.DB_ROOTS))
    check("and each root appears once",
          len({str(r) for r in C.DB_ROOTS}) == len(C.DB_ROOTS))


if __name__ == "__main__":
    test_kraken_across_roots()
    test_blast_across_roots()
    test_roots_include_the_write_root()
    print(("\nFAILED: " + ", ".join(FAILED)) if FAILED else "\nAll vSNP database search-path checks passed.")
    sys.exit(1 if FAILED else 0)
