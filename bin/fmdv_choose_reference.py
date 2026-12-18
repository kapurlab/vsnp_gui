#!/usr/bin/env python3
"""Choose the lineage reference for ONE sample, and make its vsnp3 folder.

Called by the Step 1 batch, once per sample directory, in FMDV mode. Prints
exactly one line to stdout: the reference folder to hand vsnp3 as -t. All
other output goes to stderr and to <sample_dir>/fmdv_reference.json.

Why per sample: within a serotype, FMDV topotypes differ by up to 21%, and
reads stop mapping somewhere past 10 to 15%; measured 14 November 2026, a
topotype 15 to 20% from the reference lost a third to half of the genome to
zero coverage. So the closest available lineage is chosen for each sample,
inside whatever scope the user set (FMDV, a serotype, a lineage, or one
genome). A poor best match is flagged, not refused: a sample from a lineage
with no genome in the library has no close genome anywhere and must still run.

How: competitive minimap2, after Shaw et al. 2025 (NanoFMDV, BMC Genomics
26:770). A subsample of reads is mapped to the 79 VP1 sequences; the genome
whose VP1 collects the most aligned bases, primary alignments only, is the
reference. VP1 is the serotype- and topotype-determining region, so only reads
that carry discriminating sequence vote; the conserved 3' half of the genome,
which splits almost at random between serotypes, does not. If too few reads
reach any VP1 the vote falls back to the complete genomes. The same reads
mapped to the 79 complete genomes give the serotype composition, a mixture
flag, and the identity of the reads to the chosen genome ("distant").

Why not k-mers: the sourmash version of this chooser (k=21, scaled=10, rank
by f_match) was right on SAT1 but sent two serotype A samples and one O
sample to Asia1 on 14 November 2026. Their true lineages were 15% or more
from the nearest library genome, where exact 21-mers mostly fail, and a
1 to 2% trace of Asia1 barcode crosstalk with a near-identical library genome
out-scored them on breadth. Alignment tolerates the divergence and the vote
is weighted by reads, so crosstalk stays a minority.

Why the VP1 vote counts ambiguous reads: minimap2's mapping quality says how
much better a read's best placement is than its second best. On a sample
whose lineage sits 14 to 15% from every panel VP1 the best and second best
are near-equidistant panel genomes of the same serotype, and almost every
read comes back with MAPQ 0 even though it aligns perfectly well. Measured
22 November 2026 on 14 Ethiopian O and A VP1 records: all 256 reads of one
sample aligned to the VP1 panel at the same 85% identity as a sample that
chose its reference without trouble, but 255 of them had MAPQ under 10, so a
MAPQ floor of 10 left the chooser with no vote and the sample with no
reference. The vote therefore counts every primary alignment and reports
beside it how many were unambiguous (MAPQ 10 or more); when fewer than
MIN_VOTES are, the result is flagged ambiguous_vote, which means the sample
belongs to a lineage with no genome in the library and the chosen genome is
merely the least distant. The genome panel keeps the MAPQ floor: there the
conserved 3' half of the genome splits at random between serotypes and
counting those reads would make the composition figures meaningless.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fmdv_reflib  # noqa: E402

SUBSAMPLE = 20000       # reads used for the vote; a few seconds of minimap2
MIN_MAPQ = 10           # an unambiguous placement (genome panel floor; VP1 panel reports it)
MIN_ALN = 100           # aligned bases for a read to count
MIN_VOTES = 20          # reads on the winning VP1 before the vote is trusted
MIN_FMDV_EVIDENCE = 10  # below this on BOTH panels the sample has no virus, not a missing lineage
DISTANT_BELOW = 0.90    # mean identity of reads to the chosen genome
MIXED_ABOVE = 0.05      # share of FMDV reads from a second serotype
MIXED_MIN_READS = 50


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _run(cmd: List[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def _subsample(seqkit: str, reads: List[Path], work: Path, n: int) -> Tuple[Path, float, int]:
    """First n reads of each input file into one FASTQ, their mean length, and
    how many reads that actually came to — fewer than n per file means the
    files are exhausted and there is nothing more to read."""
    work.mkdir(parents=True, exist_ok=True)
    out = work / "reads.fastq"
    with open(out, "w") as fh:
        for r in reads:
            subprocess.run([seqkit, "head", "-n", str(n), str(r)], check=True, stdout=fh,
                           stderr=subprocess.DEVNULL)
    st = _run([seqkit, "stats", "-T", str(out)]).stdout.strip().splitlines()
    fields = st[1].split("\t") if len(st) > 1 else []
    mean_len = float(fields[6]) if len(fields) > 6 else 0.0
    got = int(fields[3].replace(",", "")) if len(fields) > 3 else 0
    return out, mean_len, got


def _map(minimap2: str, preset: str, threads: int, panel: Path, reads: Path,
         min_mapq: int = MIN_MAPQ) -> Dict[str, Dict]:
    """Primary alignments per target: distinct reads, matching bases, aligned
    block, from PAF. Secondary alignments are suppressed; supplementary ones
    count their own bases but not a second read. Alignments under min_mapq
    are dropped; with min_mapq 0 every primary alignment counts and
    "unambiguous" says how many reads per target reached MIN_MAPQ."""
    # -c: base-level alignment, so column 10 is true matches and the de tag
    # is gap-compressed divergence. Without it both are chaining estimates
    # (identities of 0.2 to 0.4 on correct references, measured 14 Nov 2026).
    p = subprocess.run([minimap2, "-c", "-t", str(threads), *preset.split(), "--secondary=no",
                        str(panel), str(reads)], capture_output=True, text=True, check=True)
    per: Dict[str, Dict] = defaultdict(lambda: {"reads": set(), "unambiguous": set(),
                                                "match": 0, "block": 0, "div": 0.0})
    for line in p.stdout.splitlines():
        f = line.split("\t")
        if len(f) < 12:
            continue
        mapq = int(f[11])
        if mapq < min_mapq or int(f[10]) < MIN_ALN:
            continue
        de = next((float(x[5:]) for x in f[12:] if x.startswith("de:f:")), None)
        block = int(f[10])
        t = per[f[5]]
        t["reads"].add(f[0]); t["match"] += int(f[9]); t["block"] += block
        if mapq >= MIN_MAPQ:
            t["unambiguous"].add(f[0])
        t["div"] += (de if de is not None else 1 - int(f[9]) / block) * block
    return {k: {"reads": len(v["reads"]), "unambiguous": len(v["unambiguous"]),
                "match": v["match"], "block": v["block"],
                "identity": (1 - v["div"] / v["block"]) if v["block"] else 0.0}
            for k, v in per.items()}


def _top(table: Dict[str, Dict], allowed: Optional[set] = None, n: int = 5) -> List[Dict]:
    rows = [{"safe": k, **v} for k, v in table.items() if allowed is None or k in allowed]
    rows.sort(key=lambda r: (-r["match"], -r["reads"]))
    return [{"safe": r["safe"], "reads": r["reads"], "unambiguous": r["unambiguous"],
             "bases": r["match"], "identity": round(r["identity"], 4)} for r in rows[:n]]


def decide_vote(vp1_in: List[Dict], gen_in: List[Dict], serotype_of, sample: str = ""):
    """Which rows the reference is chosen from, and whether a serotype follows.

    Returns (vote, rows, serotype_supported, notes). vote None means no genome
    collected MIN_VOTES reads on either panel and the caller must refuse.

    The genome panel does not know the serotype. Its vote exists only so that
    a sample with too little capsid sequence still gets a reference to align
    to — and on a sample whose reads come almost entirely from the conserved
    3' end of the genome it will happily hand back another serotype, because
    that end splits between serotypes at random. On an FMD panel measured
    18 December 2026 a SAT2 isolate whose capsid had no coverage, and whose
    single VP1 read was SAT2, was sent to a SAT1 reference by 4,702 reads of
    polymerase; the Results row then read "SAT1" beside a VP1 composition of
    "SAT2 100%".

    So the serotype is VP1's to give, however thin the VP1 evidence is, and
    the genome panel only picks WHICH genome within it. With no VP1 read at
    all the genome vote still chooses — the sample has to run — but nothing
    claims a serotype: serotype_supported is False, and the Results row, the
    sample report and the run report all say it was not determined.
    """
    if vp1_in and vp1_in[0]["reads"] >= MIN_VOTES:
        return "vp1", vp1_in, True, []
    if not (gen_in and gen_in[0]["reads"] >= MIN_VOTES):
        return None, [], False, []
    who = f"{sample}: " if sample else ""
    vp1_sero = serotype_of(vp1_in[0]["safe"]) if vp1_in else ""
    if not vp1_sero:
        return "genome", gen_in, False, [
            f"fmdv: WARNING {who}not one read reached the serotyping region (VP1), so the "
            f"serotype cannot be determined from this sequencing. Voting on complete genomes "
            f"to get a reference to align to: {gen_in[0]['safe']}, whose serotype is NOT the "
            f"sample's serotype unless the capsid says so."]
    within = [r for r in gen_in if serotype_of(r["safe"]) == vp1_sero]
    if not within:
        return "genome", gen_in, False, [
            f"fmdv: WARNING {who}no {vp1_sero} genome in scope collects reads, though the VP1 "
            f"reads are {vp1_sero}; voting on complete genomes, whose answer "
            f"({gen_in[0]['safe']}) does not establish the serotype."]
    return "genome within VP1 serotype", within, True, [
        f"fmdv: {who}fewer than {MIN_VOTES} reads reached any VP1 in scope; the "
        f"{vp1_in[0]['reads']} that did are {vp1_sero}, so the complete-genome vote is taken "
        f"within {vp1_sero} ({within[0]['safe']}). The whole-genome vote on its own ranked "
        f"{gen_in[0]['safe']} first, and the conserved 3' half of the genome carries no serotype."]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reads", required=True, nargs="+", help="FASTQ file(s) for the sample")
    ap.add_argument("--lib", required=True, help="FMDV reference library directory")
    ap.add_argument("--scope", default="FMDV",
                    help="FMDV | <SEROTYPE> | <SEROTYPE>/<lineage> | genome:<safe>")
    ap.add_argument("--sample-dir", required=True)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--subsample", type=int, default=SUBSAMPLE)
    ap.add_argument("--no-escalate", action="store_true",
                    help="look at --subsample reads only; do not read further when FMDV is too "
                         "sparse in them to choose a reference")
    ap.add_argument("--preset", default="auto", help="minimap2 preset for the genome panel: auto | map-ont | sr")
    ap.add_argument("--vp1-preset", default="", help="minimap2 options for the VP1 panel, e.g. '-x map-ont -k13 -w5' "
                    "(default: that for short reads, -x <preset> for long reads)")
    ap.add_argument("--distant-below", type=float, default=DISTANT_BELOW)
    ap.add_argument("--mixed-above", type=float, default=MIXED_ABOVE)
    a = ap.parse_args()

    lib = Path(a.lib).expanduser().resolve()
    sample_dir = Path(a.sample_dir).resolve()
    idx = fmdv_reflib.load(lib)
    candidates = fmdv_reflib.genomes_in_scope(idx, a.scope)
    if not candidates:
        _err(f"fmdv: scope {a.scope!r} matches no genome in {lib}")
        return 2
    allowed = {c["safe"]: c for c in candidates}
    by_safe = {g["safe"]: g for g in idx["genomes"]}

    def serotype_of(safe: str) -> str:
        return by_safe.get(safe, {}).get("serotype") or safe.split("-")[0]

    minimap2, seqkit = shutil.which("minimap2"), shutil.which("seqkit")
    if not (minimap2 and seqkit):
        _err("fmdv: minimap2 and seqkit must be on PATH (both are in the vsnp3 env)"); return 2
    vp1_panel, gen_panel = lib / "panels" / "vp1.fasta", lib / "panels" / "genomes.fasta"
    if not gen_panel.is_file():
        _err(f"fmdv: {gen_panel} missing; run fmdv_reflib.py panels"); return 2

    result: Dict = {"scope": a.scope, "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "method": "minimap2 VP1 panel vote, genome panel composition (after NanoFMDV)"}

    work = sample_dir / "fmdv_choose"
    inputs = [Path(r) for r in a.reads]
    # How many reads to look at. The first pass is the historic 20,000 per
    # file, which decides any sample where FMDV is a decent share of the reads
    # — an amplicon run, or a culture isolate — in a few seconds. A direct
    # clinical sample sequenced whole-genome is not that: on a panel measured
    # 18 December 2026 three such samples carried about one FMDV read in
    # 20,000, and 20,000 reads is not enough material to choose from. So when
    # the first pass cannot decide, read ten times as many before giving up.
    #
    # Ten times, once, and no further: mapping is linear in reads, and on that
    # panel a full pass over one sample's 3.8 million reads took ten minutes
    # and found 37 FMDV reads in all — not enough to vote with either, so the
    # half hour per sample would have bought nothing but a better-measured
    # refusal. 200,000 costs about a minute and rescues the sample that is
    # merely dilute rather than empty. A site that wants the deeper look can
    # raise --subsample, which this multiplies. A sample that decides on the
    # first pass pays nothing.
    steps = [a.subsample] if a.no_escalate else [a.subsample, a.subsample * 10]
    gen: Dict[str, Dict] = {}
    vp1: Dict[str, Dict] = {}
    vp1_in: List[Dict] = []
    gen_in: List[Dict] = []
    allowed_set = set(allowed)
    mean_len = 0.0
    used = 0
    passes: List[Dict] = []
    for step_i, n in enumerate(steps):
        reads, mean_len, got = _subsample(seqkit, inputs, work, n)
        used = n
        short = 0 < mean_len < 300
        preset = a.preset if a.preset != "auto" else ("sr" if short else "map-ont")
        # Short reads against the VP1 panel need a more sensitive seed than the
        # sr preset gives: on a lineage 12% from the nearest panel VP1 (O/Cathay,
        # Illumina 2x150, measured 15 November 2026) sr placed one read in 20,000
        # and map-ont none, while map-ont with k=13 and w=5 placed 523, all on the
        # right genome. The genome panel keeps the platform preset: it gives the
        # identity figure and the sample's overall FMDV read count, and sr maps
        # the same divergent reads to whole genomes well enough for both.
        vp1_preset = a.vp1_preset or ("-x map-ont -k13 -w5" if short else f"-x {preset}")
        gen = _map(minimap2, f"-x {preset}", a.threads, gen_panel, reads)
        # Every primary alignment votes on VP1 (see the module docstring: a
        # lineage equidistant from several panel VP1s has MAPQ 0 on nearly every
        # read); the unambiguous count is kept beside it.
        vp1 = _map(minimap2, vp1_preset, a.threads, vp1_panel, reads, min_mapq=0) if vp1_panel.is_file() else {}
        vp1_in, gen_in = _top(vp1, allowed_set, n=10), _top(gen, allowed_set, n=10)
        passes.append({"reads_per_file": n, "reads_read": got,
                       "fmdv_reads": sum(v["reads"] for v in gen.values()),
                       "best_vp1_votes": vp1_in[0]["reads"] if vp1_in else 0,
                       "best_genome_votes": gen_in[0]["reads"] if gen_in else 0})
        decided = ((vp1_in and vp1_in[0]["reads"] >= MIN_VOTES)
                   or (gen_in and gen_in[0]["reads"] >= MIN_VOTES)
                   or (a.scope.startswith("genome:") and len(candidates) == 1))
        exhausted = got < n * len(inputs)
        if decided or exhausted or step_i == len(steps) - 1:
            if not decided and not exhausted:
                _err(f"fmdv: {sample_dir.name}: still too few FMDV reads after {n} reads per file; "
                     f"stopping there")
            break
        _err(f"fmdv: {sample_dir.name}: too few FMDV reads in the first {n} per file to choose a "
             f"reference; reading {steps[step_i + 1]} per file")
    result.update({"preset": preset, "vp1_preset": vp1_preset,
                   "reads_used": used, "reads_passes": passes,
                   "mean_read_length": round(mean_len)})

    # Composition over ALL genomes (not just the scope): a sample whose reads
    # are mostly another serotype must be visible even under a serotype scope.
    # Serotype is read off VP1, not the whole genome: FMDV recombines in the
    # non-structural region, and a serotype A strain's 3' half can sit closer
    # to an O genome than to the library's A genome. On whole genomes the
    # Pirbright A samples read as 21% "O"; on VP1 they do not.
    def composition(table: Dict[str, Dict], key: str = "reads"):
        n_all = sum(v[key] for v in table.values())
        by_sero: Dict[str, int] = defaultdict(int)
        for k, v in table.items():
            by_sero[serotype_of(k)] += v[key]
        ranked = sorted(by_sero.items(), key=lambda x: -x[1])
        return n_all, ranked, ({s: round(n / n_all, 4) for s, n in ranked} if n_all else {})

    fmdv_reads, _, share_genome = composition(gen)
    vp1_reads, ranked, share = composition(vp1)
    share_table = vp1
    # The mixture call comes from VP1 or not at all. The whole-genome
    # composition is not a serotype composition: the non-structural half
    # recombines across serotypes, and on it a clean SAT1 sample reads as
    # SAT1 49%, SAT2 38%, SAT3 12%, and an O/PanAsia-2 sample puts more reads
    # on an Asia1 genome than on any O genome (both measured 15 November
    # 2026). It used to stand in when VP1 had under 50 reads, and then
    # declared an O/Cathay sample 19% "A". Now too few capsid reads means the
    # composition is reported as undetermined, with the genome figure kept
    # beside it for information.
    composition_basis = "vp1" if vp1_reads >= MIXED_MIN_READS else "undetermined"
    second = ranked[1] if len(ranked) > 1 else None
    mixed = bool(composition_basis == "vp1" and second and second[1] >= MIXED_MIN_READS
                 and second[1] / vp1_reads >= a.mixed_above)
    # The same composition weighted by matching bases, which is what the vote
    # below counts. The two can rank serotypes differently on a mixture: a
    # serotype can bring more reads but fewer aligned bases, and then the
    # read-weighted share names one serotype while f_match names another.
    # Reporting both is what makes that readable instead of contradictory.
    _, _, share_bases = composition(share_table, "match")
    result.update({"fmdv_reads": fmdv_reads, "vp1_reads": vp1_reads, "serotype_share": share,
                   "composition_basis": composition_basis,
                   "serotype_share_bases": share_bases,
                   "serotype_share_genome": share_genome, "mixed": mixed,
                   "top_vp1": _top(vp1), "top_genome": _top(gen)})
    if composition_basis == "undetermined":
        _err(f"fmdv: {sample_dir.name}: only {vp1_reads} reads reached any VP1, so the serotype "
             f"composition and the mixture flag are undetermined (whole-genome shares are kept "
             f"for information only)")
    if mixed:
        _err(f"fmdv: WARNING {sample_dir.name} looks mixed: "
             + ", ".join(f"{s} {share[s]:.0%}" for s in list(share)[:3])
             + ". Barcode crosstalk sits at 1 to 2%; this is more.")

    if a.scope.startswith("genome:") and len(candidates) == 1:
        chosen = candidates[0]
        result.update({"chosen": chosen, "pinned": True, "vote": None, "f_match": None,
                       "serotype_supported": True, "runner_up": None})
    else:
        vote, rows, serotype_supported, notes = decide_vote(vp1_in, gen_in, serotype_of,
                                                            sample_dir.name)
        for note in notes:
            _err(note)
        if vote is None:
            best = (vp1_in or gen_in or [{"reads": 0}])[0]["reads"]
            # Two causes, and a reader acts on them differently: a sample with
            # hardly any FMDV read in it needs better sequencing, not a bigger
            # library. Say both (one run cannot rule either out) and lead with
            # the one the numbers favour, as the Samples list does
            # (_step1_no_reference_reason in backend/app/main.py).
            # The evidence is the panel that found MORE reads: a lineage far
            # from every library genome places its reads on VP1 (sensitive
            # preset, no MAPQ floor) and nowhere else, so the genome count
            # alone would call it empty when it is merely distant.
            evidence = max(fmdv_reads, vp1_reads, best)
            looked = passes[-1]["reads_read"] if passes else 0
            scarce = evidence < looked / 1000 if looked else evidence < MIN_FMDV_EVIDENCE
            _err(f"fmdv: {sample_dir.name}: no genome in scope {a.scope!r} collects {MIN_VOTES} "
                 f"reads (best {best}; {evidence} of the {looked:,} reads looked at map to FMDV at "
                 f"all); cannot choose a reference. "
                 + ("Almost no FMDV in this sample: a run that enriches for the virus, such as the "
                    "P1 amplicon, would give far more to work with. If the virus is in fact "
                    "abundant here, its lineage may have no genome in the library."
                    if scarce else
                    "The sample's lineage may have no genome in the library yet."))
            result.update({"chosen": None,
                           "error": "almost no FMDV reads" if scarce else "no in-scope match"})
            (sample_dir / "fmdv_reference.json").write_text(json.dumps(result, indent=1))
            return 3
        best, runner = rows[0], (rows[1] if len(rows) > 1 else None)
        total = sum(r["bases"] for r in rows) or 1
        chosen = allowed[best["safe"]]
        # f_match keeps its slot for the GUI: now the chosen genome's share of
        # the in-scope vote (aligned bases), 0 to 1.
        ambiguous = vote == "vp1" and best["unambiguous"] < MIN_VOTES
        result.update({"chosen": chosen, "pinned": False, "vote": vote,
                       "serotype_supported": serotype_supported,
                       "f_match": round(best["bases"] / total, 4), "vote_reads": best["reads"],
                       "vote_reads_unambiguous": best["unambiguous"], "ambiguous_vote": ambiguous,
                       "runner_up": ({"safe": runner["safe"], "share": round(runner["bases"] / total, 4),
                                      "reads": runner["reads"]} if runner else None)})
        if ambiguous:
            _err(f"fmdv: WARNING {sample_dir.name}: {best['reads']} reads vote for {best['safe']} but only "
                 f"{best['unambiguous']} place there unambiguously (MAPQ {MIN_MAPQ}+); the sample is about "
                 f"equally far from several library genomes"
                 + (f" ({runner['safe']} is the runner-up with {runner['reads']} reads)" if runner else "")
                 + ". Its lineage probably has no genome in the library; this is the least distant one.")

    # Identity of the reads to the chosen genome, from the genome panel when it
    # placed any there, else from its VP1 (a VP1-only sample, or one whose
    # whole-genome alignments were all ambiguous).
    ident = gen.get(chosen["safe"], {}).get("identity")
    result["identity_basis"] = "genome" if ident is not None else "vp1"
    if ident is None:
        ident = vp1.get(chosen["safe"], {}).get("identity")
    result["identity"] = round(ident, 4) if ident is not None else None
    result["distant"] = bool(ident is not None and ident < a.distant_below)
    if result["distant"]:
        _err(f"fmdv: WARNING reads are only {ident:.1%} identical to the closest available "
             f"lineage {chosen['safe']}; expect reduced coverage in the capsid. "
             f"The sample may belong to a lineage with no genome in the library.")

    folder = fmdv_reflib.materialize(lib, chosen["safe"])
    result["reference_folder"] = str(folder)
    result["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    (sample_dir / "fmdv_reference.json").write_text(json.dumps(result, indent=1))
    try:
        reads.unlink()
    except OSError:
        pass
    _err(f"fmdv: {sample_dir.name} -> {chosen['serotype']}/{chosen['lineage'] or 'NA'} "
         f"{chosen['isolate']} ({chosen['accession']})"
         + (f", {result['vote']} vote share {result['f_match']:.2f}, identity {result['identity']}"
            if not result.get("pinned") else ", pinned")
         + (", composition " + " ".join(f"{s}={v:.0%}" for s, v in list(share.items())[:3]) if share else ""))
    print(str(folder))
    return 0


if __name__ == "__main__":
    sys.exit(main())
