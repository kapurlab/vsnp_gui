"""Reading a Sanger .ab1 trace as an importable sequence.

A capillary run gives one ABIF file per reaction: basecalls, a Phred value
per base and the trace. The first two are all the import needs, and once
they are out a Sanger read is a sequence like any other, so it goes through
the same path as a FASTA record instead of getting a tab of its own.

What has to be right is the trimming. A Sanger read opens and closes with
tens of unreliable bases, and the file carries them: of five real FMDV and
host traces measured 23 November 2026, one held 755 basecalls of which 311
were worth keeping, and the worst held 440 of which 42 were. Importing them
untrimmed would put miscalls into every alignment made from the trace.

The other thing that has to be right is what the trace becomes. Outside
FMDV mode a trimmed trace is simulated into paired reads like any record,
and those reads carry the sequencer's Phred value at every base instead of
the flat 40: a base the sequencer was unsure of must stay unsure in the
reads, or the consensus asserts it.

Run directly:  python test_seq_import_ab1.py
"""

from __future__ import annotations

import gzip
import json
import random
import struct
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import seq_import  # noqa: E402

_ENTRY = struct.Struct(">4sihhiiii")


def build_abif(tags: dict) -> bytes:
    """A minimal ABIF file holding `tags`, as {(name, number): (etype, data)}.

    The real format: the magic, a directory entry at offset 6 describing the
    directory, then one 28-byte entry per tag. Data of four bytes or fewer
    sits in the entry's offset field; anything longer is pointed at."""
    items = sorted(tags.items())
    first_entry = 34
    blob_at = first_entry + _ENTRY.size * len(items)
    entries, blobs = b"", b""
    for (name, number), (etype, data) in items:
        if len(data) <= 4:
            tail = data + b"\x00" * (4 - len(data))
            entries += _ENTRY.pack(name.encode(), number, etype, 1, len(data), len(data), 0, 0)[:20] + tail + b"\x00" * 4
        else:
            entries += _ENTRY.pack(name.encode(), number, etype, 1, len(data), len(data),
                                   blob_at + len(blobs), 0)
            blobs += data
    root = _ENTRY.pack(b"tdir", 1, 1023, _ENTRY.size, len(items),
                       _ENTRY.size * len(items), first_entry, 0)
    return b"ABIF" + struct.pack(">H", 101) + root + entries + blobs


def assert_eq(actual, expected, label):
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {actual!r}")
    print(f"  OK  {label} = {actual!r}")


def assert_true(cond, label):
    if not cond:
        raise AssertionError(label)
    print(f"  OK  {label}")


def main() -> int:
    # A trace shaped like a real one: a junk run in, a good middle, junk out.
    good = "ACGTTGCAAGGCTTACCGATGCATTACGGATCCGTAAGCTTAGGCCATGATCGGATCCTA"
    seq = "NNNNNACGTN" + good + "NTTNNNNNNN"
    qual = [2, 3, 4, 2, 5, 8, 6, 7, 4, 3] + [55] * len(good) + [6, 5, 4, 3, 2, 4, 3, 5, 2, 3]
    raw = build_abif({
        ("PBAS", 2): (2, seq.encode()),
        ("PCON", 2): (2, bytes(qual)),
        ("SMPL", 1): (18, bytes([len("plate-H12")]) + b"plate-H12"),
    })

    print("[the trace is read and trimmed to its good span]")
    trace = seq_import.read_ab1(raw)
    assert_eq(trace["sequence"], good, "the junk ends are gone")
    assert_eq(trace["untrimmed"], seq, "the untrimmed basecalls are kept too")
    assert_eq(trace["sample"], "plate-H12", "the sequencer's own sample name")
    assert_eq(round(trace["mean_quality"]), 55, "the mean Phred of what was kept")
    assert_true(trace["trim_start"] == 10 and trace["trim_end"] == 10 + len(good),
                "the span is reported")

    print("\n[one import record, named from the file]")
    rec = seq_import.records_from_ab1(raw, "ETH_1_2019_VP1-F.ab1")[0]
    assert_eq(rec["kind"], "ab1", "the record says where it came from")
    assert_eq(rec["name"], "ETH-1-2019-VP1-F", "the name comes from the file, not from SMPL")
    assert_eq(rec["sequence"], good, "the sequence is the trimmed read")
    assert_true("60 of 80 bases kept" in rec["header"], "the header says how much was dropped")
    assert_true("mean Q55" in rec["header"], "and the quality of what is left")
    assert_true("plate-H12" in rec["header"], "with the sequencer's name alongside")

    print("\n[a trace the sequencer wrote without the edited basecalls]")
    only1 = build_abif({("PBAS", 1): (2, seq.encode()), ("PCON", 1): (2, bytes(qual))})
    assert_eq(seq_import.read_ab1(only1)["sequence"], good, "PBAS1 is read when PBAS2 is absent")

    print("\n[a trace with no quality values at all]")
    noq = build_abif({("PBAS", 2): (2, good.encode())})
    t = seq_import.read_ab1(noq)
    assert_eq(t["sequence"], good, "every base is kept")
    assert_eq(t["mean_quality"], 0.0, "and no quality is claimed")

    print("\n[what is refused]")
    for raw_bad, label in ((b"> not a trace\nACGT\n", "a FASTA renamed .ab1"),
                           (b"ABIF", "a truncated ABIF")):
        try:
            seq_import.records_from_ab1(raw_bad, "x.ab1")
        except ValueError as exc:
            print(f"  OK  refused: {label} ({exc})")
        else:
            raise AssertionError(f"not refused: {label}")

    allN = build_abif({("PBAS", 2): (2, b"N" * 40), ("PCON", 2): (2, bytes([2] * 40))})
    try:
        seq_import.records_from_ab1(allN, "y.ab1")
    except ValueError as exc:
        print(f"  OK  refused: a trace that trims away to nothing ({exc})")
    else:
        raise AssertionError("not refused: an all-junk trace")

    print("\n[the trace's quality travels into the simulated reads]")
    # A trace long enough to make reads from outside FMDV mode: junk calls at
    # both ends, a good body, and one base in the body the sequencer doubted.
    rng = random.Random(11)
    body = "".join(rng.choice("ACGT") for _ in range(400))
    calls = "GTCAGGTCAGTC" + body + "ACGTACGTACGTACG"
    scores = [3] * 12 + [50] * 400 + [4] * 15
    scores[12 + 200] = 8                      # the doubtful base
    long_raw = build_abif({("PBAS", 2): (2, calls.encode()), ("PCON", 2): (2, bytes(scores))})
    rec = seq_import.records_from_ab1(long_raw, "SYN-1_F.ab1")[0]
    assert_eq(rec["sequence"], body, "the junk ends are trimmed off a long trace too")
    assert_true(rec["trace"]["quality"] == [50] * 200 + [8] + [50] * 199, "the kept Phred values ride with the record")

    comp = str.maketrans("ACGT", "TGCA")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        project = root / "proj"
        (project / "step1").mkdir(parents=True)
        lib = root / "no-such-library"      # never read outside FMDV mode

        pv = seq_import.preview([rec], project, lib, blastn=None, mode="stock", depth=20)
        row = pv["rows"][0]
        assert_eq((row["kind"], row["class"], row["reads"]), ("ab1", "sequence", "simulated"),
                  "a trimmed trace is a record reads are made from")
        assert_eq((row["trace"]["untrimmed_length"], row["trace"]["trim_start"], row["trace"]["trim_end"]),
                  (427, 12, 412), "the row says how the trace was trimmed")
        assert_true("quality" not in row["trace"], "but does not carry the per-base values")

        plan, errors = seq_import.build_plan(pv["token"], [{"id": row["id"], "name": "syn-1"}], project, lib,
                                             mode="stock", depth=20)
        assert_eq(errors, [], "the plan builds")
        plan_path = root / "plan.json"
        plan_path.write_text(json.dumps(plan))
        assert_eq(seq_import.run_commit(plan_path), 0, "the commit succeeds")

        imp = seq_import.read_import_json(project / "step1" / "syn-1")
        assert_eq(imp["kind"], "ab1", "the sample says it came from a trace")
        assert_eq(imp["simulated_reads"]["quality"], "from the trace", "and that its reads carry the trace quality")
        assert_eq((imp["trace"]["trim_start"], imp["trace"]["trim_end"], imp["trace"]["untrimmed_length"]),
                  (12, 412, 427), "the trim is recorded")
        assert_true("quality" not in imp["trace"], "without the per-base values, which are in the reads")

        phred = "".join(chr(33 + q) for q in rec["trace"]["quality"])
        r1 = list(gzip.open(project / "download" / "syn-1_R1.fastq.gz", "rt").read().splitlines())
        r2 = list(gzip.open(project / "download" / "syn-1_R2.fastq.gz", "rt").read().splitlines())
        pairs = len(r1) // 4
        assert_true(pairs > 0, f"{pairs} pairs were written")
        doubted = 0
        for i in range(pairs):
            head, a, qa = r1[4 * i], r1[4 * i + 1], r1[4 * i + 3]
            b, qb = r2[4 * i + 1], r2[4 * i + 3]
            at = int(head.split(":")[2]) - 1
            if qa != phred[at:at + len(a)]:
                raise AssertionError(f"R1 pair {i}: quality does not follow the trace at {at}")
            # R2 is the reverse complement of the fragment's last read_len
            # bases; find where those bases sit in the record and the
            # reversed quality must be the trace's at that span.
            fwd = b.translate(comp)[::-1]
            x = body.find(fwd)
            if x < 0 or qb[::-1] != phred[x:x + len(fwd)]:
                raise AssertionError(f"R2 pair {i}: quality does not follow the trace")
            doubted += (at <= 200 < at + len(a)) or (x <= 200 < x + len(fwd))
        print(f"  OK  every base of all {pairs} pairs carries the trace's Phred value")
        assert_true(doubted > 0, f"the doubtful base is Q8 in each of the {doubted} reads covering it")

    print("\ntest_seq_import_ab1: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
