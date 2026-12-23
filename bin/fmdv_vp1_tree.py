#!/usr/bin/env python3
"""Place a project's samples among the FMDV lineages on a VP1 tree.

VP1 is the unit of FMDV epidemiology: serotypes, topotypes and lineages are
defined on it (Samuel and Knowles 2001, J Gen Virol 82:609; Knowles et al.
2016, Rev Sci Tech 35:741), and recombination, which is almost entirely in
the non-structural half of the genome (Ferretti et al. 2020, PLoS Pathog
16:e1008235), does not reach it. A whole-genome tree on one reference puts
samples of several serotypes in no clade at all; a VP1 tree puts them where
the reference laboratories would.

Input: step1/<sample>/<sample>_VP1.fasta (written by fmdv_consensus.py) for
every sample with enough of VP1 called, plus the library's VP1 panel
(lib/panels/vp1.fasta, 79 lineage genomes) and, when present, a context set
lib/vp1_context/<SEROTYPE>.fasta of GenBank VP1 sequences for that
serotype (fmdv_vp1_context.py). The context set is not used whole: identical
sequences collapse to one, a backbone keeps up to --per-topotype per
topotype chosen to span the topotype's genetic range (farthest-point on
k-mer distance, no geography), and each sample's --neighbours nearest
sequences by k-mer Jaccard are added from the full set.
The backbone shows the lineages, the neighbours the fine structure around
the sample, and an O tree stays at hundreds of taxa rather than thousands.
VP1_context_selection.tsv in the output says why each context sequence is
there. With --serotype the samples and panel are restricted to one
serotype, which is the tree a report wants; without it everything goes in.

Output, under <project>/step2/<stamp>_VP1-tree[-SEROTYPE]/VP1/: the input sequences,
the mafft alignment, VP1.tre (Newick) and vp1_tree.json. The folder sits
where the Step 2 tree viewer looks for .tre files.

Tools: mafft (the fork's own env, conda_setup/fmdv_environment.yml); the tree
from raxmlHPC (vsnp3 env) when on PATH, else iqtree2 or iqtree, else
FastTree. Nothing in a shared environment is changed.

RAxML runs in one of two modes (--mode). "fast", the default, is RAxML's
rapid bootstrap under the CAT approximation of rate heterogeneity
(-f a -m GTRCAT), the mode its manual recommends for large alignments: the
bootstrap replicates and the search for the best tree run under CAT, and
the final tree is scored under GAMMA. "thorough" runs the search under
GTRGAMMA (-f a -m GTRGAMMA), several times slower on a tree of a few
hundred VP1 sequences for a best tree that agrees with the fast one in all
but the branches no bootstrap supports. Each mode has its own default
bootstrap count (DEFAULT_BOOTSTRAPS); --bootstraps overrides it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def read_fasta(path: Path) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    name, seq = None, []
    with open(path) as fh:
        for line in fh:
            if line.startswith(">"):
                if name is not None:
                    out.append((name, "".join(seq)))
                name, seq = line[1:].strip(), []
            else:
                seq.append(line.strip())
    if name is not None:
        out.append((name, "".join(seq)))
    return out


def alignment_stats(aligned: Path) -> Dict:
    """How much of the alignment each sequence actually covers.

    A VP1 tree can carry hundreds of leaves, and the fair question about one
    that size is not how many taxa it has but how much sequence they share
    (Tod, 2026-12-23: "are you getting to a point where the VP1 is only going
    to have like 40% alignment?"). So the run measures it: the columns, how
    much of them the typical sequence has, and how many columns only a handful
    of sequences occupy — the ragged ends and odd slices that stretch an
    alignment without adding comparable sequence. The numbers go on the record
    and onto the screen; nothing is dropped on their account.
    """
    try:
        recs = list(read_fasta(aligned))
    except OSError:
        return {}
    seqs = [s for _n, s in recs]
    if not seqs:
        return {}
    L = max(len(s) for s in seqs)
    cov = sorted(sum(1 for c in s if c != "-") / L for s in seqs)
    mid = cov[len(cov) // 2]
    occ = [sum(1 for s in seqs if i < len(s) and s[i] != "-") / len(seqs) for i in range(L)]
    core = sum(1 for o in occ if o >= 0.95)
    sparse = sum(1 for o in occ if o < 0.05)
    # The sequences that carry less than half of what the rest share. A count
    # on its own is a worry with nothing to do about it; these are the records
    # to look at, and the ones Filter samples would take out, so they are named
    # (Tod, 2026-12-23: "just as long as it's clear, period").
    thin = []
    shared_frac = []
    if core:
        shared_cols = [i for i, o in enumerate(occ) if o >= 0.95]
        for n, s in recs:
            held = sum(1 for i in shared_cols if i < len(s) and s[i] != "-")
            shared_frac.append(held / core)
            if held / core < 0.5:
                thin.append({"name": n, "shared_held": held,
                             "percent": round(held / core * 100, 1)})
    thin.sort(key=lambda t: t["percent"])
    shared_frac.sort()
    return {"taxa": len(seqs), "columns": L,
            "shared_columns": core,          # held by 95% of the sequences
            "sparse_columns": sparse,        # held by fewer than 5%
            "median_coverage": round(mid * 100, 1),
            "lowest_coverage": round(cov[0] * 100, 1),
            # Of the shared columns, what the typical sequence actually holds:
            # the figure to judge a tree of this size by.
            "median_shared": (round(shared_frac[len(shared_frac) // 2] * 100, 1)
                              if shared_frac else 0.0),
            "thin_count": len(thin), "thin": thin[:25]}


def serotype_of(safe_name: str) -> str:
    """SAT1-I_KM268899 -> SAT1; ASIA1-ASIA-Sindh-08_KM268898 -> ASIA1."""
    return safe_name.split("-", 1)[0].split("_", 1)[0].upper()


def tree_label(name: str) -> str:
    """Newick-safe: letters, digits, dot, dash, underscore."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name.split()[0])


KMER = 11

EXCLUSIONS = "vp1_exclusions.json"


def excluded_taxa(project: Path) -> List[str]:
    """Taxa this project leaves out of its VP1 analysis.

    The list is the project's own (<project>/vp1_exclusions.json, written by
    the GUI's VP1 table page; see backend/app/vp1_exclusions.py). A taxon is
    dropped BEFORE the alignment, so it leaves the alignment, the tree and the
    tables together — a record removed from one of those and not the others
    would be worse than leaving it in.

    A name matches whether it is written as the sequence is named or as the
    tree labels it (tree_label), because the table the user picks on shows the
    label."""
    try:
        data = json.loads((project / EXCLUSIONS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("taxa") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [str(e["name"]).strip() for e in items
            if isinstance(e, dict) and str(e.get("name") or "").strip()]


def drop_excluded(seqs: List[Tuple[str, str]], excluded: List[str]) -> Tuple[List[Tuple[str, str]], List[str]]:
    """(kept, dropped names) — matched on the name and on its tree label."""
    if not excluded:
        return seqs, []
    want = set(excluded) | {tree_label(x) for x in excluded}
    kept, dropped = [], []
    for name, seq in seqs:
        if name in want or tree_label(name) in want:
            dropped.append(name)
        else:
            kept.append((name, seq))
    return kept, dropped


def read_context_tsv(path: Path) -> Dict[str, Dict[str, str]]:
    """name -> row of the context TSV written by fmdv_vp1_context.py; empty when absent."""
    if not path.is_file():
        return {}
    rows: Dict[str, Dict[str, str]] = {}
    with open(path) as fh:
        header = fh.readline().rstrip("\n").split("\t")
        for line in fh:
            f = line.rstrip("\n").split("\t")
            if f and f[0]:
                rows[f[0]] = dict(zip(header, f))
    return rows


def topotype_of(safe_name: str) -> str:
    """SAT1-I_KM268899 -> I; ASIA1-ASIA-Sindh-08_KM268898 -> ASIA-Sindh-08; SAT1-NA_X -> NA."""
    head = safe_name.rsplit("_", 1)[0]
    return head.split("-", 1)[1] if "-" in head else "NA"


def kmers(seq: str, k: int = KMER) -> set:
    s = re.sub(r"[^ACGT]", "", seq.upper())
    return {s[i:i + k] for i in range(len(s) - k + 1)}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if (a or b) else 0.0


def pick_diverse(names: List[str], kmer_of: Dict[str, set], seq_len: Dict[str, int], n: int) -> List[str]:
    """Up to n names spread over the group's genetic range: the longest first,
    then repeatedly the sequence farthest (k-mer distance) from everything
    chosen so far. Geography and year play no part; the TSV keeps them for
    the reader."""
    if not n or len(names) <= n:
        return list(names)
    first = max(names, key=lambda x: (seq_len[x], x))
    chosen = [first]
    nearest = {x: 1.0 - jaccard(kmer_of[x], kmer_of[first]) for x in names if x != first}
    while nearest and len(chosen) < n:
        nxt = max(nearest, key=lambda x: (nearest[x], x))
        chosen.append(nxt)
        del nearest[nxt]
        for x in nearest:
            d = 1.0 - jaccard(kmer_of[x], kmer_of[nxt])
            if d < nearest[x]:
                nearest[x] = d
    return chosen


def select_context(sero: str, records: List[Tuple[str, str]], meta: Dict[str, Dict[str, str]],
                   sample_seqs: List[Tuple[str, str]], per_topotype: int, neighbours: int,
                   collapse: bool, focus: Optional[set] = None, other_cap: int = 2,
                   pinned: Optional[set] = None
                   ) -> Tuple[List[Tuple[str, str]], List[Dict], Dict]:
    """Backbone plus neighbourhood from one serotype's context set.

    Backbone: identical sequences collapsed to one, then up to per_topotype
    per topotype chosen for spread (farthest-point on k-mer distance), so the
    cap keeps the genetic range of each topotype rather than its most
    sequenced corner. Then the `neighbours` nearest context sequences to
    each sample by k-mer Jaccard, from the whole (collapsed) set, so fine
    structure near the sample is kept whatever the cap removed. Returns the
    chosen records, one row per chosen record saying why, and counts.
    """
    # Collapse identical sequences.
    by_seq: Dict[str, List[str]] = {}
    seq_of: Dict[str, str] = {}
    for name, seq in records:
        key = seq.upper() if collapse else name
        by_seq.setdefault(key, []).append(name)
        seq_of[name] = seq
    reps: List[str] = []
    collapsed_into: Dict[str, List[str]] = {}
    for key, names in by_seq.items():
        names.sort()
        reps.append(names[0])
        if len(names) > 1:
            collapsed_into[names[0]] = names[1:]

    def country(n: str) -> str:
        return meta.get(n, {}).get("country", "").upper().replace(" ", "_")

    rep_kmers = {n: kmers(seq_of[n]) for n in reps}
    seq_len = {n: len(seq_of[n]) for n in reps}
    chosen: Dict[str, List[str]] = {}
    per: Dict[str, List[str]] = {}
    for n in reps:
        per.setdefault(meta.get(n, {}).get("topotype") or topotype_of(n), []).append(n)
    # With a focus (the topotypes the samples were typed to), topotypes
    # outside it keep only other_cap sequences each, enough to orient the
    # tree; the samples' own topotypes keep the full backbone. The O set has
    # about thirty topotype and lineage buckets, and twenty of each made a
    # 631-taxon tree that took eight minutes of RAxML for three samples.
    def in_focus(topo: str) -> bool:
        if not focus:
            return True
        t = topo.upper()
        return any(t == f or t.startswith(f + "/") or f.startswith(t + "/") for f in focus)

    for topo, names in per.items():
        cap = per_topotype if in_focus(topo) else min(per_topotype or other_cap, other_cap)
        for n in pick_diverse(sorted(names), rep_kmers, seq_len, cap):
            chosen.setdefault(n, []).append("backbone" if in_focus(topo) else "backbone:outgroup")

    if neighbours and sample_seqs:
        for sname, sseq in sample_seqs:
            sk = kmers(sseq)
            if not sk:
                continue
            scored = sorted(((len(sk & rk) / len(sk | rk), n) for n, rk in rep_kmers.items()), reverse=True)
            for score, n in scored[:neighbours]:
                chosen.setdefault(n, []).append(f"neighbour:{sname}:{score:.3f}")
    # The project's own context records (the sequence import) are always in:
    # whoever added them wants them in the tree. A pinned record that
    # collapsed into a library record is represented by that record.
    for n in reps:
        if pinned and (n in pinned or any(x in pinned for x in collapsed_into.get(n, []))):
            chosen.setdefault(n, []).append("project")

    out = [(n, seq_of[n]) for n in reps if n in chosen]
    rows = [{"name": n, "serotype": sero, "topotype": meta.get(n, {}).get("topotype") or topotype_of(n),
             "country": country(n), "region_source": meta.get(n, {}).get("region_source", ""),
             "why": ";".join(chosen[n]), "identical_to": ",".join(collapsed_into.get(n, []))} for n, _ in out]
    counts = {"context_total": len(records), "after_collapse": len(reps), "topotypes": len(per),
              "focus": sorted(focus) if focus else [], "project": len(pinned or ()),
              "backbone": sum(1 for n in chosen if "backbone" in chosen[n]),
              "neighbours": sum(1 for n in chosen if any(w.startswith("neighbour") for w in chosen[n])),
              "selected": len(out)}
    return out, rows, counts


def collect_samples(project: Path, serotype: Optional[str], min_called: float) -> Tuple[List[Tuple[str, str]], List[Dict]]:
    seqs: List[Tuple[str, str]] = []
    report: List[Dict] = []
    for d in sorted((project / "step1").iterdir()) if (project / "step1").is_dir() else []:
        if not d.is_dir():
            continue
        js = d / "fmdv_consensus.json"
        fa = d / f"{d.name}_VP1.fasta"
        if not (js.is_file() and fa.is_file()):
            continue
        try:
            meta = json.loads(js.read_text())
        except (OSError, ValueError):
            continue
        # An imported sequence (app.seq_import) has no reference; its
        # serotype is stated in the record instead.
        sero = (meta.get("serotype") or "").upper() or serotype_of(meta.get("reference", ""))
        called = float(meta.get("vp1_called_percent") or 0.0)
        source = "consensus"
        # A VP1 cut from the reference-anchored consensus is only as complete as
        # the reference was close: a sample on a distant lineage genome can come
        # back with a few per cent of VP1 called while its reads hold nearly all
        # of it. fmdv_vp1_type already falls back to a VP1 built from the reads
        # and types the sample from it, so the tree does the same rather than
        # leave out the samples that most need placing (the two SAT2 isolates of
        # an FMD panel measured 18 December 2026: 5% and 33% called from the
        # consensus, 90% and 99% from their own reads).
        built = d / f"{d.name}_VP1_from_reads.fasta"
        if called < min_called and built.is_file():
            built_called = _called_percent(read_fasta(built))
            if built_called > called:
                fa, called, source = built, built_called, "reads"
        entry = {"sample": d.name, "reference": meta.get("reference", ""), "serotype": sero,
                 "vp1_called_percent": called, "vp1_source": source,
                 "included": True, "reason": ""}
        if serotype and sero != serotype:
            entry.update(included=False, reason=f"serotype {sero}")
        elif called < min_called:
            entry.update(included=False, reason=f"VP1 {called}% called, below {min_called}%")
        report.append(entry)
        if entry["included"]:
            recs = read_fasta(fa)
            if recs:
                seqs.append((d.name, recs[0][1]))
    return seqs, report


def _called_percent(records: List[Tuple[str, str]]) -> float:
    """The share of a VP1 that is an unambiguous base, as fmdv_consensus
    reports it for the consensus slice."""
    if not records:
        return 0.0
    seq = records[0][1]
    if not seq:
        return 0.0
    called = sum(1 for b in seq.upper() if b in "ACGT")
    return round(100.0 * called / len(seq), 2)


def collect_panel(lib: Path, serotype: Optional[str], samples_by_sero: Dict[str, List[Tuple[str, str]]],
                  per_topotype: int, neighbours: int, collapse: bool,
                  focus_by_sero: Optional[Dict[str, set]] = None,
                  project_context: Optional[Path] = None
                  ) -> Tuple[List[Tuple[str, str]], List[str], List[Dict], Dict[str, Dict]]:
    seqs: List[Tuple[str, str]] = []
    sources: List[str] = []
    panel = lib / "panels" / "vp1.fasta"
    if panel.is_file():
        sources.append(str(panel))
        for name, seq in read_fasta(panel):
            safe = name.split()[0]
            if serotype and serotype_of(safe) != serotype:
                continue
            seqs.append((safe, seq))
    # The GenBank comparator set per serotype (fmdv_vp1_context.py): a backbone
    # subset plus each sample's nearest neighbours, so the tree shows the
    # lineages and the fine structure around the sample without every record.
    ctx_dir = lib / "vp1_context"
    # Context for the serotypes the samples landed on, not for every serotype
    # in the panel: with no --serotype the old rule pulled all seven context
    # sets (1,900 sequences, 35 minutes of RAxML) into a tree whose samples
    # sat in two of them.
    wanted = [serotype] if serotype else sorted(s for s, v in samples_by_sero.items() if v)
    rows: List[Dict] = []
    selection: Dict[str, Dict] = {}
    for s in wanted:
        ctx = ctx_dir / f"{s}.fasta"
        records: List[Tuple[str, str]] = []
        meta: Dict[str, Dict[str, str]] = {}
        if ctx.is_file():
            sources.append(str(ctx))
            records = [(name.split()[0], seq) for name, seq in read_fasta(ctx)]
            meta = read_context_tsv(ctx_dir / f"{s}.tsv")
        # The project's own context (app.seq_import): read beside the
        # library's set and never pruned from the tree.
        pinned: set = set()
        pctx = project_context / f"{s}.fasta" if project_context else None
        if pctx and pctx.is_file():
            sources.append(str(pctx))
            have = {n for n, _ in records}
            for name, seq in read_fasta(pctx):
                n = name.split()[0]
                if n not in have:
                    records.append((n, seq))
                    pinned.add(n)
            meta.update(read_context_tsv(project_context / f"{s}.tsv"))
        if not records:
            continue
        chosen, why, counts = select_context(s, records, meta, samples_by_sero.get(s, []),
                                             per_topotype, neighbours, collapse,
                                             (focus_by_sero or {}).get(s), pinned=pinned)
        seqs.extend(chosen)
        rows.extend(why)
        selection[s] = counts
    return seqs, sources, rows, selection


# The RAxML substitution model behind each mode, and the bootstrap count each
# mode runs when none is asked for. The GUI (backend/app/main.py) carries the
# same two tables; test_fmdv_vp1_tree_mode.py keeps them equal.
TREE_MODES: Dict[str, str] = {"fast": "GTRCAT", "thorough": "GTRGAMMA"}
DEFAULT_BOOTSTRAPS: Dict[str, int] = {"fast": 50, "thorough": 100}
RAXML_SEED = "12345"


def raxml_command(raxml: str, aln: Path, out_dir: Path, threads: int, bootstraps: int,
                  model: str = "GTRCAT") -> List[str]:
    """The RAxML command line for one tree: rapid bootstrap plus best-tree
    search (-f a) when bootstraps > 0, a single search otherwise. The
    PTHREADS binaries take -T; RAxML refuses -T 1, so two is the floor."""
    cmd = [raxml, "-s", str(aln), "-n", "VP1", "-m", model, "-p", RAXML_SEED, "-w", str(out_dir)]
    if "PTHREADS" in raxml:
        cmd += ["-T", str(max(2, threads))]
    if bootstraps > 0:
        cmd += ["-f", "a", "-x", RAXML_SEED, "-#", str(bootstraps)]
    return cmd


def run(cmd: List[str], log: Path, cwd: Optional[Path] = None) -> int:
    with open(log, "a") as fh:
        fh.write("$ " + " ".join(cmd) + "\n")
        fh.flush()
        return subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, cwd=cwd).returncode


def build_tree(aln: Path, out_dir: Path, log: Path, threads: int, bootstraps: int,
               model: str = "GTRCAT") -> Tuple[str, str, Optional[Path]]:
    """(builder, model, Newick path) from whichever tree builder is on PATH,
    in order of preference. `model` is RAxML's; the fallbacks have one
    model each and report it."""
    raxml = shutil.which("raxmlHPC-PTHREADS-AVX2") or shutil.which("raxmlHPC-PTHREADS") or shutil.which("raxmlHPC")
    if raxml:
        cmd = raxml_command(raxml, aln, out_dir, threads, bootstraps, model)
        if run(cmd, log, out_dir) == 0:
            best = out_dir / ("RAxML_bipartitions.VP1" if bootstraps > 0 else "RAxML_bestTree.VP1")
            if best.is_file():
                return "raxmlHPC", model, best
    iqtree = shutil.which("iqtree2") or shutil.which("iqtree")
    if iqtree:
        cmd = [iqtree, "-s", str(aln), "-m", "GTR+G", "-T", str(threads), "-pre", str(out_dir / "VP1"), "-quiet"]
        if bootstraps > 0:
            cmd += ["-B", str(max(1000, bootstraps))]
        if run(cmd, log, out_dir) == 0 and (out_dir / "VP1.treefile").is_file():
            return "iqtree", "GTR+G", out_dir / "VP1.treefile"
    fasttree = shutil.which("FastTree") or shutil.which("fasttree")
    if fasttree:
        nwk = out_dir / "VP1.fasttree"
        with open(nwk, "w") as fh, open(log, "a") as lg:
            if subprocess.run([fasttree, "-nt", "-gtr", str(aln)], stdout=fh, stderr=lg).returncode == 0:
                return "FastTree", "GTR", nwk
    return "", "", None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True, help="project folder (holds step1/ and step2/)")
    ap.add_argument("--lib", required=True, help="FMDV reference library")
    ap.add_argument("--serotype", help="restrict samples and panel to one serotype, e.g. SAT1")
    ap.add_argument("--min-called", type=float, default=50.0, help="skip samples with less of VP1 called (%%)")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--mode", choices=sorted(TREE_MODES), default="fast",
                    help="fast: RAxML rapid bootstrap under GTRCAT (default); thorough: under GTRGAMMA")
    ap.add_argument("--bootstraps", type=int, default=None,
                    help="bootstrap replicates (default: fast %d, thorough %d); 0 for a best tree only"
                         % (DEFAULT_BOOTSTRAPS["fast"], DEFAULT_BOOTSTRAPS["thorough"]))
    ap.add_argument("--per-topotype", type=int, default=20,
                    help="context backbone: at most this many sequences per topotype, chosen to span its "
                         "genetic range (0 = all)")
    ap.add_argument("--neighbours", type=int, default=20,
                    help="context sequences nearest each sample (k-mer Jaccard) added whatever the cap (0 = none)")
    ap.add_argument("--no-collapse", action="store_true", help="keep identical context sequences as separate taxa")
    ap.add_argument("--context", choices=["typed", "all"], default="typed",
                    help="typed: the full backbone only for the topotypes the samples were typed to "
                         "(fmdv_vp1_type.json), two sequences for each other topotype; all: the full backbone everywhere")
    ap.add_argument("--out", help="output folder (default step2/<stamp>_VP1-tree[-SEROTYPE])")
    a = ap.parse_args()

    project, lib = Path(a.project).expanduser().resolve(), Path(a.lib).expanduser().resolve()
    serotype = a.serotype.upper() if a.serotype else None
    model = TREE_MODES[a.mode]
    bootstraps = DEFAULT_BOOTSTRAPS[a.mode] if a.bootstraps is None else max(0, a.bootstraps)
    mafft = shutil.which("mafft")
    if not mafft:
        _err("vp1_tree: mafft is not on PATH. It is in the fork's own env: "
             "mamba env create -f conda_setup/fmdv_environment.yml, then add that env's bin to PATH.")
        return 2

    samples, report = collect_samples(project, serotype, a.min_called)
    sero_of_sample = {e["sample"]: e["serotype"] for e in report}
    samples_by_sero: Dict[str, List[Tuple[str, str]]] = {}
    for name, seq in samples:
        samples_by_sero.setdefault(sero_of_sample.get(name, ""), []).append((name, seq))
    focus_by_sero: Dict[str, set] = {}
    if a.context == "typed":
        for name, _ in samples:
            tj = project / "step1" / name / "fmdv_vp1_type.json"
            try:
                t = json.loads(tj.read_text()) if tj.is_file() else {}
            except (OSError, ValueError):
                t = {}
            topo = (t.get("topotype") or "").upper()
            if t.get("status") == "typed" and topo and topo != "NA":
                focus_by_sero.setdefault(sero_of_sample.get(name, ""), set()).add(topo)
        # A serotype whose samples are all untyped keeps the full backbone.
    panel, sources, context_rows, selection = collect_panel(
        lib, serotype, samples_by_sero, a.per_topotype, a.neighbours, not a.no_collapse, focus_by_sero,
        project_context=project / "fmdv_context")
    for s_, c in selection.items():
        _err(f"vp1_tree: {s_} context {c['context_total']} records, {c['after_collapse']} distinct, "
             f"{c['backbone']} backbone + {c['neighbours']} neighbours = {c['selected']} used"
             + (f" (focus {', '.join(c['focus'])})" if c.get("focus") else "")
             + (f" ({c['project']} from the project's own context)" if c.get("project") else ""))
    # What this project leaves out of its VP1 analysis, applied before the
    # guards below so "fewer than four sequences" counts what will be aligned.
    excluded = excluded_taxa(project)
    samples, dropped_samples = drop_excluded(samples, excluded)
    panel, dropped_panel = drop_excluded(panel, excluded)
    dropped = dropped_samples + dropped_panel
    if dropped:
        _err(f"vp1_tree: {len(dropped)} taxa left out by {EXCLUSIONS}: " + ", ".join(sorted(dropped)))
    if not samples:
        _err("vp1_tree: no sample has a VP1 consensus to place (run fmdv_consensus.py first, or lower --min-called)"
             + (f" ({len(dropped_samples)} were left out by {EXCLUSIONS})" if dropped_samples else ""))
        return 2
    if len(samples) + len(panel) < 4:
        _err("vp1_tree: fewer than four sequences, no tree to build")
        return 2

    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    # Stamp first: the Step 2 run list accepts <stamp><label> folders only.
    out_root = Path(a.out).expanduser() if a.out else project / "step2" / (f"{stamp}_VP1-tree" + (f"-{serotype}" if serotype else ""))
    out_dir = out_root / "VP1"
    out_dir.mkdir(parents=True, exist_ok=True)
    log = out_dir / "vp1_tree.log"

    def write_run_metadata(status: str, **extra) -> None:
        # Written at the start with "running", so the Step 2 run list shows a
        # build in progress even after a backend restart has forgotten the job,
        # and again at the end with the outcome.
        # The reference label is what the Step 2 run list shows for the
        # run, so the mode, model and bootstrap count ride in it.
        (out_root / "run_metadata.json").write_text(json.dumps({
            "kind": "vp1_tree", "status": status, "started_at": started_at,
            "dispatch_state": {"reference": f"VP1 panel ({serotype or 'all serotypes'}), {a.mode} tree: "
                                            f"{model}, {bootstraps} bootstraps"},
            "stamp": stamp, "serotype": serotype or "all",
            "tree_mode": a.mode, "tree_model": model, "bootstraps": bootstraps,
            "comparison_samples": [s for s, _ in samples], "panel_sequences": len(panel),
            **extra,
        }, indent=1))

    write_run_metadata("running")

    labels: Dict[str, str] = {}
    unaligned = out_dir / "VP1_input.fasta"
    with open(unaligned, "w") as fh:
        for name, seq in samples + panel:
            lab = tree_label(name)
            if lab in labels:
                continue
            labels[lab] = name
            fh.write(f">{lab}\n{seq}\n")

    if context_rows:
        with open(out_dir / "VP1_context_selection.tsv", "w") as fh:
            cols = ["name", "serotype", "topotype", "country", "region_source", "why", "identical_to"]
            fh.write("\t".join(cols) + "\n")
            for r in context_rows:
                fh.write("\t".join(r[c] for c in cols) + "\n")

    aligned = out_dir / "VP1_aligned.fasta"
    with open(aligned, "w") as fh, open(log, "a") as lg:
        lg.write(f"$ {mafft} --auto --thread {a.threads} {unaligned}\n")
        rc = subprocess.run([mafft, "--auto", "--thread", str(a.threads), str(unaligned)], stdout=fh, stderr=lg).returncode
    if rc != 0:
        write_run_metadata("failed", error="mafft failed")
        _err(f"vp1_tree: mafft failed, see {log}")
        return 1

    stats = alignment_stats(aligned)
    method, model_used, nwk = build_tree(aligned, out_dir, log, a.threads, bootstraps, model)
    if nwk is None:
        write_run_metadata("failed", error="no tree builder succeeded")
        _err(f"vp1_tree: no tree builder succeeded (raxmlHPC, iqtree2, FastTree), see {log}")
        return 1
    tre = out_dir / f"VP1_{stamp}.tre"
    shutil.copyfile(nwk, tre)

    summary = {
        "project": str(project), "serotype": serotype or "all", "stamp": stamp,
        "samples_included": [s for s, _ in samples], "samples": report,
        "panel_sequences": len(panel), "panel_sources": sources,
        "context_selection": selection,
        "context_rules": {"per_topotype": a.per_topotype, "backbone_pick": "farthest-point on k-mer distance",
                          "neighbours": a.neighbours, "collapse_identical": not a.no_collapse, "kmer": KMER},
        "aligner": "mafft --auto", "tree": method, "tree_mode": a.mode, "tree_model": model_used,
        "bootstraps": bootstraps, "threads": a.threads,
        "alignment": str(aligned), "alignment_stats": stats, "newick": str(tre),
        "excluded_taxa": sorted(dropped), "exclusions_file": EXCLUSIONS if excluded else "",
    }
    (out_dir / "vp1_tree.json").write_text(json.dumps(summary, indent=1))
    # The neighbourhoods and the VP1 site tables (nt and aa, sorted and
    # cascade) from the alignment and the tree, for the Step 2 VP1 view and
    # the sample reports. A failure there is written to vp1_tables.json and
    # never undoes the tree.
    tables_py = Path(__file__).resolve().parent / "fmdv_vp1_tables.py"
    if tables_py.is_file():
        with open(log, "a") as lg:
            subprocess.run([sys.executable, str(tables_py), "--run", str(out_root), "--lib", str(lib)],
                           stdout=lg, stderr=lg)
    # Each included sample's report, rewritten now that it has a
    # neighbourhood, a tree and its VP1 differences.
    report_py = Path(__file__).resolve().parent / "fmdv_sample_report.py"
    run_report_py = Path(__file__).resolve().parent / "fmdv_run_report.py"
    if report_py.is_file() and not a.out:
        with open(log, "a") as lg:
            subprocess.run([sys.executable, str(report_py), "--project", str(project), "--lib", str(lib),
                            "--samples", *[s for s, _ in samples]], stdout=lg, stderr=lg)
            if run_report_py.is_file():
                subprocess.run([sys.executable, str(run_report_py), "--project", str(project), "--lib", str(lib)],
                               stdout=lg, stderr=lg)
    # The keys the Step 2 run list reads (status, started_at, reference), so
    # the folder shows as a finished run and not as one still running.
    write_run_metadata("ok", tree=method, tree_model=model_used)
    _err(f"vp1_tree: {len(samples)} samples + {len(panel)} panel sequences, {method} {model_used}, "
         f"{bootstraps} bootstraps, {tre}")
    print(str(tre))
    return 0


if __name__ == "__main__":
    sys.exit(main())
