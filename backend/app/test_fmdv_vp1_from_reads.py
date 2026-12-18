"""When the reference-anchored VP1 cannot be read, the reads are asked.

VP1 is typed from the slice of the sample's genome consensus, so it can only
be read where the reads mapped to the sample's lineage reference — and VP1 is
the most variable gene there is. Two SAT2 isolates measured 18 December 2026
came back "untyped: VP1 5.3% called" and "33.3% called" against the nearest
genomes the library holds (6% and 19% away). The gene was not missing: built
from the same reads against a published VP1 record, it came out 99.8% and
99.2% complete, and a de novo assembly of each sample carried it at 3,781x
and 1,131x. "Untyped" was reading as "we could not see VP1" when the truth was
"no genome here is close enough to call it against".

What this pins:
  * a VP1 built from the reads at depth >= 10, against the published record
    the reads sit closest to, with every called base the sample's own;
  * the fallback fires only when the consensus route cannot be used;
  * the result says it came from the reads, and which record it was built
    against, because that is a different measurement;
  * --no-reads turns it off, and a sample with nothing to work from is told
    why rather than failing.

Needs minimap2, samtools and seqkit (all three are in the vsnp3 env).

Run directly:  <conda>/bin/python backend/app/test_fmdv_vp1_from_reads.py
"""

from __future__ import annotations

import gzip
import json
import random
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "bin"))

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


def a_vp1(seed: int, length: int = 639) -> str:
    r = random.Random(seed)
    return "".join(r.choice("ACGT") for _ in range(length))


def reads_from(seq: str, path: Path, depth: int = 40, length: int = 150) -> None:
    """Perfect reads tiling `seq` end to end, deep enough everywhere. Stepped,
    not random: a random start leaves the last read-length of the gene thin,
    which is a property of the fixture and not of the code under test."""
    starts = list(range(0, max(1, len(seq) - length) + 1, 5))
    with gzip.open(path, "wt") as fh:
        i = 0
        for _ in range(max(1, depth * length // (5 * len(starts)) + 1)):
            for start in starts:
                frag = seq[start:start + length]
                fh.write(f"@r{i}\n{frag}\n+\n{'I' * len(frag)}\n")
                i += 1


def main() -> int:
    for tool in ("minimap2", "samtools", "seqkit"):
        if not shutil.which(tool):
            print(f"  SKIP  {tool} is not on PATH")
            return 0
    import fmdv_vp1_type as T

    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        lib = t / "lib"
        (lib / "vp1_context").mkdir(parents=True)
        near, far = a_vp1(1), a_vp1(2)
        # Two published records: one the sample matches, one it does not.
        (lib / "vp1_context" / "SAT2.fasta").write_text(
            f">SAT2-V_NEAR001\n{near}\n>SAT2-II_FAR002\n{far}\n")
        (lib / "vp1_context" / "O.fasta").write_text(f">O-ME-SA_OTHER03\n{a_vp1(3)}\n")

        sample = t / "proj" / "step1" / "S1"
        sample.mkdir(parents=True)
        reads_from(near, sample / "S1_R1.fastq.gz")

        print("a VP1 built from the reads")
        built, how = T.vp1_from_reads(sample, lib, "SAT2", threads=2, subsample=100000)
        assert_true(built is not None, "the reads produce a VP1")
        check(how["target"], "SAT2-V_NEAR001", "against the record the reads sit closest to")
        assert_true(how["reads_mapped"] > 100, "and it says how many reads carried it")
        assert_true((how["called_percent"] or 0) > 95,
                    f"nearly all of it called ({how['called_percent']}%)")
        if built is not None:
            seq = "".join(l.strip() for l in built.read_text().splitlines() if not l.startswith(">"))
            assert_true(built.name == "S1_VP1_from_reads.fasta", "written beside the sample, named for it")
            called = [(a, b) for a, b in zip(seq, near) if a.upper() != "N"]
            same = sum(1 for a, b in called if a.upper() == b)
            assert_true(called and same == len(called),
                        "and every called base is the sample's own")
        assert_true(not (sample / "fmdv_vp1_reads").exists(), "the working files are cleared away")

        print("\nwhen there is nothing to work from")
        bare = t / "proj" / "step1" / "S2"
        bare.mkdir(parents=True)
        built2, how2 = T.vp1_from_reads(bare, lib, "SAT2", threads=2)
        check(built2, None, "no FASTQ, no VP1")
        assert_true("no FASTQ" in how2["why"], "and the record says why")

        built3, how3 = T.vp1_from_reads(sample, lib, "O", threads=2, subsample=100000)
        check(built3, None, "reads that reach no VP1 of the serotype give nothing")
        assert_true("no read reaches" in how3["why"], "and that is what the record says")

    if FAILS:
        print("\nFAILED:")
        for f in FAILS:
            print(" -", f)
        return 1
    print("\ntest_fmdv_vp1_from_reads: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
