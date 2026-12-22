"""Which VP1 of a sample goes into the VP1 tree.

A sample's VP1 can exist twice. `<sample>_VP1.fasta` is cut from the
reference-anchored consensus, so it is only as complete as the chosen lineage
reference was close; `<sample>_VP1_from_reads.fasta` is built from the sample's
own reads, which fmdv_vp1_type does whenever the first one is too thin to type
from, and then types the sample from it.

The tree read only the first. On an FMD panel measured 18 December 2026 the two
SAT2 isolates — the samples that most needed placing, both on 1960s and 1970s
library genomes — had 5% and 33% of VP1 called from their consensus and 90% and
99% from their reads. They were typed from the reads and then left out of the
tree for having too little VP1.

What this pins:
  * the reads-built VP1 is used when it is the fuller of the two, and the
    report says which was used;
  * a sample whose consensus VP1 is good keeps it, even when a reads-built one
    exists;
  * a sample with neither above the floor is still left out, with the reason;
  * the called percentage is measured the same way for both.

Run directly:  python test_vp1_tree_sample_source.py
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

BIN = Path(__file__).resolve().parents[2] / "bin" / "fmdv_vp1_tree.py"
spec = importlib.util.spec_from_file_location("fmdv_vp1_tree", BIN)
T = importlib.util.module_from_spec(spec)
spec.loader.exec_module(T)  # type: ignore[union-attr]

FAILED = 0


def check(label: str, cond: bool) -> None:
    global FAILED
    if cond:
        print(f"  OK  {label}")
    else:
        FAILED += 1
        print(f"  FAIL {label}")


def sample(step1: Path, name: str, reference: str, consensus_vp1: str,
           reads_vp1: str | None = None) -> None:
    d = step1 / name
    d.mkdir(parents=True)
    called = T._called_percent([(name, consensus_vp1)])
    (d / "fmdv_consensus.json").write_text(json.dumps({
        "reference": reference, "vp1_called_percent": called,
    }))
    (d / f"{name}_VP1.fasta").write_text(f">{name}_VP1\n{consensus_vp1}\n")
    if reads_vp1 is not None:
        (d / f"{name}_VP1_from_reads.fasta").write_text(
            f">{name}_VP1_from_reads\n{reads_vp1}\n")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="vp1_tree_src_")).resolve()
    try:
        project = tmp / "p1"
        step1 = project / "step1"
        full = "ACGT" * 25          # 100 bases, all called
        thin = "ACGT" + "N" * 96    # 4% called
        half = "ACGT" * 13 + "N" * 48   # 52% called

        sample(step1, "distant_ref", "SAT2-X_MH053336", thin, full)
        sample(step1, "good_consensus", "SAT2-X_MH053336", full, half)
        sample(step1, "nothing_either_way", "SAT2-X_MH053336", thin, thin)
        sample(step1, "no_reads_file", "SAT2-X_MH053336", thin)

        seqs, report = T.collect_samples(project, "SAT2", 50.0)
        by = {e["sample"]: e for e in report}
        got = dict(seqs)

        print("[a thin consensus and a full reads VP1]")
        e = by["distant_ref"]
        check("the sample is in the tree", e["included"] and "distant_ref" in got)
        check("from its reads", e["vp1_source"] == "reads")
        check("with the reads figure", e["vp1_called_percent"] == 100.0)
        check("and it is the reads sequence", got["distant_ref"] == full)

        print("[a good consensus]")
        e = by["good_consensus"]
        check("keeps the consensus", e["vp1_source"] == "consensus" and got["good_consensus"] == full)

        print("[neither is good enough]")
        e = by["nothing_either_way"]
        check("still left out", not e["included"])
        check("and the reason names the floor", "below 50" in e["reason"])

        print("[no reads-built VP1 at all]")
        e = by["no_reads_file"]
        check("left out as before", not e["included"] and e["vp1_source"] == "consensus")

        print("[called percentage]")
        check("all bases called is 100%", T._called_percent([("x", "ACGT")]) == 100.0)
        check("half N is 50%", T._called_percent([("x", "ACGTNNNN")]) == 50.0)
        check("no record is 0%", T._called_percent([]) == 0.0)

        print("PASS" if not FAILED else f"{FAILED} FAILURE(S)")
        return 1 if FAILED else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
