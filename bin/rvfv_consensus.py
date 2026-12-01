#!/usr/bin/env python3
"""Build a reference-anchored consensus for one RVFV sample, segment by
segment, and cut out the Gn marker the lineage call is made on.

The same consensus rule as the FMDV mode, and the same reasons for it
(bin/fmdv_consensus.py): vsnp3's substitutions are applied, indels are not,
and anything without enough reads becomes N, so the consensus, the VCF, the
tree and the matrix cannot disagree, and ONT indel errors are never inherited.
As there, this is right for phylogenetics and wrong for submission.

What is different is the genome. RVFV has three segments, so the reference is
one FASTA with three records and every position exists three times over. The
per-position work is therefore done one segment at a time, with the
chromosome-aware form of fmdv_consensus's own functions, and the marker is cut
from the M segment at the interval the library's marker.json names
(NC_014396.1:816-1305, the published 490-nt Gn typing region as the pinned
panel alignment places it).

Writes, beside the alignment:
    <sample>_consensus.fasta   one record per segment, in reference coordinates
    <sample>_Gn.fasta          the 490-nt marker slice
and <sample_dir>/rvfv_consensus.json with the per-segment numbers and the
marker's called fraction, which bin/rvfv_gn_type.py reads before it calls.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fmdv_consensus as fc                              # noqa: E402  (consensus rule reused)
import rvfv_reflib as reflib                             # noqa: E402


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def bare(accession: str) -> str:
    return accession.split(".")[0]


def marker_slice(sequence: str, marker: Dict) -> Optional[Dict]:
    """The marker cut out of one segment's consensus, with its called count.
    None when the segment is shorter than the marker's end, so a short
    reference leaves no slice rather than a slice that is not the marker."""
    end, start = int(marker["end"]), int(marker["start"])
    if len(sequence) < end or start < 1 or start > end:
        return None
    piece = sequence[start - 1:end]
    called = sum(1 for c in piece if c in "ACGT")
    return {"sequence": piece, "start": start, "end": end, "length": len(piece), "called": called,
            "called_percent": round(100.0 * called / len(piece), 2) if piece else 0.0}


def segment_consensus(samtools: str, chrom: str, ref_seq: str, ref_fa: Path, vcf: Path, bam: Path,
                      min_depth: int, alt_qual: float, pileup_min_depth: int, pileup_min_frac: float,
                      no_pileup_check: bool) -> Dict:
    """One segment's masked consensus and its numbers."""
    bases = list(ref_seq.upper())
    subs, zero, ambiguous = fc.vcf_calls(vcf, alt_qual, chrom=chrom)
    masked = fc.low_depth(samtools, bam, ref_fa, len(bases), min_depth, chrom=chrom)
    for pos, b in subs.items():
        if 1 <= pos <= len(bases):
            bases[pos - 1] = b
    for pos in set(masked) | set(zero):
        if 1 <= pos <= len(bases):
            bases[pos - 1] = "N"
    overrides: List[Dict] = []
    if not no_pileup_check:
        for pos, (b, cnt, depth) in fc.pileup_majority(samtools, bam, ref_fa, pileup_min_depth, 0.5,
                                                       chrom=chrom).items():
            if 1 <= pos <= len(bases) and bases[pos - 1] not in ("N", b):
                new = b if cnt / depth >= pileup_min_frac else "N"
                overrides.append({"pos": pos, "from": bases[pos - 1], "to": new, "count": cnt,
                                  "depth": depth, "in_vcf": pos in subs})
                bases[pos - 1] = new
    seq = "".join(bases)
    n = seq.count("N")
    return {"chrom": chrom, "length": len(seq), "n_count": n,
            "called_percent": round(100.0 * (len(seq) - n) / len(seq), 2) if seq else 0.0,
            "substitutions": len([v for v in subs.values() if v != "N"]),
            "ambiguous_to_n": ambiguous, "pileup_overrides": overrides, "sequence": seq}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sample-dir", required=True, help="step1/<sample>")
    ap.add_argument("--lib", required=True, help="RVFV reference library, for marker.json")
    ap.add_argument("--min-depth", type=int, default=fc.MIN_DEPTH)
    ap.add_argument("--alt-qual", type=float, default=fc.ALT_QUAL)
    ap.add_argument("--pileup-min-depth", type=int, default=20)
    ap.add_argument("--pileup-min-frac", type=float, default=0.75)
    ap.add_argument("--no-pileup-check", action="store_true")
    a = ap.parse_args()

    sample_dir = Path(a.sample_dir).resolve()
    sample = sample_dir.name
    aln = next((d for d in sorted(sample_dir.glob("alignment_*")) if d.is_dir()), None)
    if aln is None:
        _err(f"consensus: no alignment_* folder in {sample_dir}")
        return 2
    ref_fa = next(iter(aln.glob("*.fasta")), None)
    vcf = next(iter(aln.glob("*_zc.vcf")), None)
    bam = next((b for b in aln.glob("*.bam") if "unmapped" not in b.name), None)
    if not (ref_fa and vcf and bam):
        _err(f"consensus: need a FASTA, a *_zc.vcf and a BAM in {aln}")
        return 2
    samtools = shutil.which("samtools")
    if not samtools:
        _err("consensus: samtools not on PATH (it is in the vsnp3 env)")
        return 2

    marker = reflib.load_marker(Path(a.lib).expanduser())
    records = fc.read_fasta_records(ref_fa)
    if not records:
        _err(f"consensus: no records in {ref_fa}")
        return 2

    segments: List[Dict] = []
    for chrom, ref_seq in records:
        segments.append(segment_consensus(samtools, chrom, ref_seq, ref_fa, vcf, bam, a.min_depth,
                                          a.alt_qual, a.pileup_min_depth, a.pileup_min_frac,
                                          a.no_pileup_check))

    out_fa = aln.parent / f"{sample}_consensus.fasta"
    with open(out_fa, "w") as fh:
        for s in segments:
            fh.write(f">{sample}_{s['chrom']} ref={aln.name.replace('alignment_', '')} "
                     f"{s['called_percent']}% called\n")
            for i in range(0, len(s["sequence"]), 70):
                fh.write(s["sequence"][i:i + 70] + "\n")

    # The marker, cut from the segment marker.json names. A reference whose
    # M record is missing or too short leaves the slice unwritten and says so,
    # rather than cutting something shorter and calling it the marker.
    want = bare(str(marker.get("chrom") or ""))
    seg = next((s for s in segments if bare(s["chrom"]) == want), None)
    marker_out: Dict = {}
    cut = marker_slice(seg["sequence"], marker) if seg else None
    if seg is None:
        _err(f"consensus: no {want} record in {ref_fa.name}, so no Gn slice was cut")
    elif cut is None:
        _err(f"consensus: {seg['chrom']} is {seg['length']} nt, shorter than the marker's "
             f"{marker['end']}; no Gn slice was cut")
    else:
        gn_fa = aln.parent / f"{sample}_Gn.fasta"
        fc.write_fasta(gn_fa, f"{sample} Gn {seg['chrom']}:{cut['start']}-{cut['end']}", cut["sequence"])
        marker_out = {"marker_chrom": seg["chrom"], "marker_start": cut["start"],
                      "marker_end": cut["end"], "marker_length": cut["length"],
                      "marker_called": cut["called"],
                      "marker_called_percent": cut["called_percent"],
                      "marker_fasta": str(gn_fa), "marker_region": marker.get("region"),
                      "marker_segment": marker.get("segment")}

    result = {
        "sample": sample,
        "reference": aln.name.replace("alignment_", ""),
        "method": "reference-anchored per segment: vsnp3 substitutions, N below min_depth, no indels",
        "min_depth": a.min_depth,
        "alt_qual": a.alt_qual,
        "segments": [{k: v for k, v in s.items() if k != "sequence"} for s in segments],
        "length": sum(s["length"] for s in segments),
        "called_percent": (round(100.0 * sum(s["length"] - s["n_count"] for s in segments)
                                 / sum(s["length"] for s in segments), 2) if segments else 0.0),
        "consensus": str(out_fa),
        "written": time.strftime("%Y-%m-%dT%H:%M:%S"),
        **marker_out,
    }
    (sample_dir / "rvfv_consensus.json").write_text(json.dumps(result, indent=1))
    _err(f"consensus: {sample} " + ", ".join(f"{s['chrom']} {s['called_percent']}% called" for s in segments)
         + (f", Gn {marker_out['marker_called_percent']}% called" if marker_out else ", no Gn slice"))
    print(str(out_fa))
    return 0


if __name__ == "__main__":
    sys.exit(main())
