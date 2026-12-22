#!/usr/bin/env python3
"""Type a sample's VP1 consensus by blastn against the GenBank VP1 sets.

NanoFMDV's typing step, on the same data: the sample's VP1 consensus is
searched against every record of lib/vp1_context/<SEROTYPE>.fasta (the
NanoFMDV GenBank VP1 set, sliced per serotype by fmdv_vp1_context.py, with
serotype, topotype, lineage, country, year and isolate per record) plus the
79-genome panel VP1s, and the best hit by bitscore names the serotype, the
topotype and the lineage. This is the lineage answer the reads vote cannot
give: the chooser names the nearest of 79 complete genomes (O/ME-SA/Ind-2001
e for an Ind-2001d sample, because the library has no d genome); the typing
hit names the nearest of 9,000 VP1 records, which is the sublineage.

Agreement among the top hits is reported beside the best hit, so a VP1 that
sits between lineages shows as such rather than as a confident call.

Writes <sample_dir>/fmdv_vp1_type.json. Nothing else is changed. Run once
per sample at the end of Step 1 (never fails the sample), or over a whole
project with --project to type samples already run.

Needs blastn and makeblastdb on PATH (BLAST+). The combined database is
built once under lib/vp1_context/_typing/ and rebuilt when a context set is
newer than it.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

MIN_CALLED = 50.0       # percent of VP1 called before typing is attempted
TOP_N = 20              # hits reported, and the window the serotype agreement is read over
NEAR_BEST = 3.0         # an annotated hit this close (percent identity) to the best may name the lineage
# How many hits the lineage is looked for in. It is NOT TOP_N: the record that
# names a lineage is the nearest ANNOTATED one within NEAR_BEST, and the
# annotated records are a minority that grows slowly while unannotated
# deposits arrive in numbers. After the context sets grew from 9,191 to 13,942
# records (22 December 2026) a sample whose nearest published VP1 went from
# 96.7% to 99.4% LOST its lineage: twenty newer, nearer, unannotated deposits
# now sat above the annotated record that had named it, and the search never
# reached it. Widening the search is what keeps a better database from giving
# a worse answer.
NAME_WITHIN = 400
MIN_IDENTITY = 70.0     # below this the best hit names no serotype (VP1 across serotypes is 60 to 70%)


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def read_fasta(path: Path) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    name, buf = None, []
    for line in path.read_text().splitlines():
        if line.startswith(">"):
            if name is not None:
                out.append((name, "".join(buf)))
            name, buf = line[1:].strip(), []
        else:
            buf.append(line.strip())
    if name is not None:
        out.append((name, "".join(buf)))
    return out


def topotype_of_name(safe_name: str) -> str:
    """SAT1-I_KM268899 -> I; O-ME-SA-IND-2001-D_MG893527 -> ME-SA-IND-2001-D."""
    head = safe_name.rsplit("_", 1)[0]
    return head.split("-", 1)[1] if "-" in head else ""


def serotype_of_name(safe_name: str) -> str:
    return safe_name.split("-", 1)[0].split("_", 1)[0]


def split_lineage(topotype_field: str) -> Tuple[str, str]:
    """'ME-SA/IND-2001/D' -> ('ME-SA', 'ME-SA/IND-2001/D'); 'I' -> ('I', 'I')."""
    t = (topotype_field or "").strip()
    if not t:
        return "", ""
    return t.split("/", 1)[0], t


def load_metadata(lib: Path, project_context: Optional[Path] = None) -> Dict[str, Dict[str, str]]:
    """name -> row for every context record, from the per-serotype TSVs of the
    library and, when given, of the project's own context folder."""
    meta: Dict[str, Dict[str, str]] = {}
    dirs = [lib / "vp1_context"] + ([project_context] if project_context and project_context.is_dir() else [])
    for tsv in sorted(t for d in dirs for t in d.glob("*.tsv")):
        with open(tsv) as fh:
            header = fh.readline().rstrip("\n").split("\t")
            for line in fh:
                f = line.rstrip("\n").split("\t")
                if f and f[0]:
                    meta[f[0]] = dict(zip(header, f))
    return meta


def _fresh(out: Path, stem: str, newest: float) -> bool:
    marker = out / f"{stem}.nsq"
    try:
        return marker.stat().st_mtime >= newest and (out / f"{stem}.fasta").is_file()
    except OSError:
        return False


def _build_db(sources: List[Path], out: Path, stem: str, makeblastdb: str) -> Path:
    """A BLAST database of `sources` at <out>/<stem>, rebuilt when a source is
    newer than it. Returns the prefix. Raises OSError when `out` cannot be
    written and holds no current database.

    Step 1 types several samples at once, so two workers can find the database
    stale in the same second. One builds; the others wait on a lock and then
    find it built. The build is made in a folder of its own and moved in file
    by file, the marker last, so no reader ever opens a FASTA that is still
    being written (it used to be written in place)."""
    prefix = out / stem
    newest = max(p.stat().st_mtime for p in sources)
    if _fresh(out, stem, newest):
        return prefix
    out.mkdir(exist_ok=True)
    import fcntl
    import tempfile
    with open(out / f".{stem}.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:
            pass                      # a file system without locks: build anyway
        if _fresh(out, stem, newest):
            return prefix
        with tempfile.TemporaryDirectory(dir=out, prefix=f".{stem}_build_") as tmp:
            tmp_dir = Path(tmp)
            fasta = tmp_dir / f"{stem}.fasta"
            seen: set = set()
            with open(fasta, "w") as fh:
                for src in sources:
                    for name, seq in read_fasta(src):
                        key = name.split()[0]
                        if key in seen or not seq:
                            continue
                        seen.add(key)
                        fh.write(f">{key}\n{seq}\n")
            subprocess.run([makeblastdb, "-in", str(fasta), "-dbtype", "nucl", "-title", stem,
                            "-out", str(tmp_dir / stem)],
                           check=True, capture_output=True, text=True)
            built = sorted(tmp_dir.iterdir(), key=lambda f: f.suffix == ".nsq")   # the marker last
            for f in built:
                os.replace(f, out / f.name)
    return prefix


def _user_typing_dir(lib: Path) -> Path:
    """Where this account keeps a typing database for a library it cannot
    write: its own cache folder, one per library path."""
    import hashlib
    base = os.environ.get("XDG_CACHE_HOME", "").strip() or str(Path.home() / ".cache")
    return Path(base) / "vsnp_gui" / "fmdv_typing" / hashlib.sha256(str(lib).encode()).hexdigest()[:12]


def ensure_db(lib: Path, makeblastdb: str) -> Path:
    """One BLAST database of every context VP1 plus the panel VP1s, rebuilt
    when any source is newer than it. Returns the database prefix.

    It lives in the library (vp1_context/_typing), where the library build
    makes it, so on a site library nobody but the builder writes, everyone
    reads the one copy. If it is missing or stale there and this account
    cannot write the library, the database is built in the account's own
    cache instead: typing a sample must not depend on being allowed to write
    the shared library (it raised PermissionError there, outside the handler,
    and every sample came out untyped)."""
    ctx = lib / "vp1_context"
    sources = sorted(ctx.glob("*.fasta"))
    panel = lib / "panels" / "vp1.fasta"
    if panel.is_file():
        sources.append(panel)
    if not sources:
        raise FileNotFoundError(f"no VP1 sets under {ctx} (run fmdv_vp1_context.py)")
    try:
        return _build_db(sources, ctx / "_typing", "all_vp1", makeblastdb)
    except OSError as exc:
        own = _user_typing_dir(lib)
        _err(f"vp1_type: the library's typing database cannot be written ({exc.strerror or exc}); "
             f"using {own}")
        own.mkdir(parents=True, exist_ok=True)
        return _build_db(sources, own, "all_vp1", makeblastdb)


def ensure_project_db(project_context: Optional[Path], makeblastdb: str) -> Optional[Path]:
    """The project's own context records (<project>/fmdv_context/<SEROTYPE>.fasta,
    written by the sequence import) as a second, small BLAST database under
    <project>/fmdv_context/_typing/, rebuilt when a set is newer. None when
    the project has no context of its own. The library's database is untouched."""
    if not project_context or not project_context.is_dir():
        return None
    sources = sorted(p for p in project_context.glob("*.fasta") if not p.name.startswith((".", "_")))
    if not sources:
        return None
    return _build_db(sources, project_context / "_typing", "project_vp1", makeblastdb)


def _annotated(record: Dict) -> bool:
    """A record that carries a topotype, and so may name a sample's lineage."""
    return bool(record.get("lineage")) and str(record["lineage"]).upper() != "NA"


def name_lineage(hits: List[Dict], top: List[Dict], best: Dict, meta: Dict) -> Dict:
    """Which record names this sample's lineage, and how well its neighbours
    agree.

    The nearest record names the SEROTYPE. The LINEAGE comes from the nearest
    record that carries one, provided it is within NEAR_BEST percent of the
    best hit — a large share of the published records have no topotype against
    them, and a 100% hit on one of those must not be read as "lineage NA".

    The search runs over every hit in that window, not over the twenty that
    are reported. Annotated records are a minority that grows slowly while
    unannotated deposits arrive in numbers, so a bigger database pushes them
    down the list: after the context sets grew from 9,191 to 13,942 records on
    22 December 2026, a sample whose nearest published VP1 improved from 96.7%
    to 99.4% lost its lineage entirely, because twenty newer, nearer,
    unannotated records now sat above the annotated one that had named it.

    Returns typed_by (the naming record, or None), nearest_annotated when
    nothing annotated was close enough, and the agreement figures: the
    serotype's over the reported twenty, the lineage's over the annotated
    records in the naming window — the same records the name came from.
    """
    def described(h: Dict) -> Dict:
        return {**describe(h["name"], meta), "identity": round(h["identity"], 2),
                "coverage": h.get("coverage"), "aligned": h.get("aligned"),
                "bitscore": h.get("bitscore")}

    floor = best["identity"] - NEAR_BEST
    window = [described(h) for h in hits if h["identity"] >= floor]
    typed_by = next((t for t in window if _annotated(t)), None)
    out: Dict = {"typed_by": typed_by, "window": window}
    if typed_by is None:
        for h in hits:
            t = described(h)
            if _annotated(t):
                out["nearest_annotated"] = t
                break
    ann = [t for t in window if _annotated(t)]
    n_ann = len(ann)
    out["agreement"] = {
        "n": len(top), "n_annotated": n_ann, "n_window": len(window),
        "serotype": sum(1 for t in top if t["serotype"] == best["serotype"]) / len(top),
        "topotype": (sum(1 for t in ann if typed_by and t["topotype"] == typed_by["topotype"]) / n_ann) if n_ann else None,
        "lineage": (sum(1 for t in ann if typed_by and t["lineage"] == typed_by["lineage"]) / n_ann) if n_ann else None,
    }
    return out


def blast(blastn: str, dbs: "Path | List[Path]", query: Path, threads: int) -> List[Dict]:
    """Hits against one database or several (the library's, then the
    project's), merged and ranked by bitscore."""
    cols = ["sseqid", "pident", "length", "qlen", "slen", "bitscore", "evalue", "qcovs", "mismatch", "gapopen"]
    out_lines: List[str] = []
    for db in ([dbs] if isinstance(dbs, Path) else dbs):
        p = subprocess.run([blastn, "-task", "blastn", "-query", str(query), "-db", str(db),
                            "-outfmt", "6 " + " ".join(cols), "-max_target_seqs", str(NAME_WITHIN),
                            "-num_threads", str(threads), "-evalue", "1e-20"],
                           check=True, capture_output=True, text=True)
        out_lines.extend(p.stdout.splitlines())
    hits: List[Dict] = []
    seen: set = set()
    for line in out_lines:
        f = line.split("\t")
        if len(f) < len(cols):
            continue
        row = dict(zip(cols, f))
        if row["sseqid"] in seen:       # one HSP per subject: the first is the best
            continue
        seen.add(row["sseqid"])
        hits.append({"name": row["sseqid"], "identity": float(row["pident"]),
                     "aligned": int(row["length"]), "coverage": float(row["qcovs"]),
                     "bitscore": float(row["bitscore"]), "evalue": float(row["evalue"])})
    hits.sort(key=lambda h: -h["bitscore"])
    return hits


def describe(name: str, meta: Dict[str, Dict[str, str]]) -> Dict[str, str]:
    m = meta.get(name)
    if m:
        topo, lineage = split_lineage(m.get("topotype", ""))
        return {"name": name, "serotype": m.get("serotype", "") or serotype_of_name(name),
                "topotype": topo or topotype_of_name(name), "lineage": lineage or topotype_of_name(name),
                "accession": m.get("accession", ""), "isolate": m.get("isolate", ""),
                "country": m.get("country", ""), "year": m.get("year", ""), "host": m.get("host", ""),
                "source": "project" if str(m.get("region_source", "")).startswith("imported") else "genbank"}
    topo = topotype_of_name(name)
    return {"name": name, "serotype": serotype_of_name(name), "topotype": topo.split("-")[0] if topo else "",
            "lineage": topo, "accession": name.rsplit("_", 1)[-1], "isolate": "", "country": "", "year": "",
            "host": "", "source": "panel"}


READS_SUBSAMPLE = 400000   # reads per FASTQ for the read-built VP1
READS_MIN_DEPTH = 10       # a base is called only where this many reads agree to show it


def _sample_reads(sample_dir: Path) -> List[Path]:
    """The sample's own FASTQs, R1 (and R2) first, else a single file."""
    r1 = sorted(sample_dir.glob("*_R1*.fastq.gz")) or sorted(sample_dir.glob("*_1.fastq.gz"))
    r2 = sorted(sample_dir.glob("*_R2*.fastq.gz")) or sorted(sample_dir.glob("*_2.fastq.gz"))
    if r1:
        return [r1[0]] + ([r2[0]] if r2 else [])
    return sorted(sample_dir.glob("*.fastq.gz"))[:1]


def vp1_from_reads(sample_dir: Path, lib: Path, serotype: str, threads: int,
                   subsample: int = READS_SUBSAMPLE) -> Tuple[Optional[Path], Dict]:
    """Build this sample's VP1 from its own reads, against the nearest
    published VP1 record rather than against its lineage reference.

    Why this exists. The VP1 that gets typed is normally sliced out of the
    reference-anchored consensus, so it can only be read where the sample's
    reads mapped to the lineage reference — and VP1 is the most variable gene
    in the genome. Two SAT2 isolates measured 18 December 2026 came back
    "untyped: VP1 5.3% called" and "33.3% called" against the closest genomes
    the library holds, which sit 6% and 19% away. The sequence was not
    missing: mapped instead to a published VP1 record 1% away, the same reads
    gave 99.8% and 99.2% of the gene, and a de novo assembly of each sample
    carried the same VP1 at 3,781x and 1,131x. What the library lacked was a
    genome close enough to call the capsid against, and "untyped" read as "we
    could not see VP1" and sent its reader after more sequencing.

    So when the consensus route fails, the reads are asked directly: map a
    subsample to the published VP1 records of the serotype, take the record
    that collects the most aligned bases, map to that one record, and call
    the consensus at depth >= 10. Every called base is the sample's own — the
    reference supplies nothing, uncovered positions stay N — but the record
    is named in the result, and the call is marked as coming from the reads,
    because a VP1 built this way is a different measurement from one sliced
    out of the sample's own genome consensus.

    Returns (fasta or None, record). The record always says what happened.
    """
    info: Dict = {"attempted": True, "target": "", "reads_mapped": 0,
                  "called_percent": None, "subsample": subsample, "why": ""}
    minimap2, samtools, seqkit = (shutil.which("minimap2"), shutil.which("samtools"),
                                  shutil.which("seqkit"))
    if not (minimap2 and samtools and seqkit):
        info["why"] = "minimap2, samtools and seqkit must be on PATH (all three are in the vsnp3 env)"
        return None, info
    reads = _sample_reads(sample_dir)
    if not reads:
        info["why"] = "no FASTQ in the sample folder"
        return None, info
    sets = []
    if serotype:
        one = lib / "vp1_context" / f"{serotype}.fasta"
        if one.is_file():
            sets = [one]
    if not sets:
        sets = sorted((lib / "vp1_context").glob("*.fasta"))
    if not sets:
        info["why"] = f"no VP1 context sets under {lib / 'vp1_context'}"
        return None, info

    work = sample_dir / "fmdv_vp1_reads"
    work.mkdir(parents=True, exist_ok=True)
    try:
        sub = work / "reads.fastq"
        with open(sub, "w") as fh:
            for r in reads:
                subprocess.run([seqkit, "head", "-n", str(subsample), str(r)],
                               check=True, stdout=fh, stderr=subprocess.DEVNULL)
        stats = subprocess.run([seqkit, "stats", "-T", str(sub)], check=True,
                               capture_output=True, text=True).stdout.strip().splitlines()
        mean_len = float(stats[1].split("\t")[6]) if len(stats) > 1 else 0.0
        # The same sensitive seed the chooser uses on short reads: a VP1 more
        # than about 10% away places almost nothing under the sr preset.
        preset = ["-x", "map-ont", "-k13", "-w5"] if 0 < mean_len < 300 else ["-x", "map-ont"]
        panel = work / "panel.fasta"
        with open(panel, "wb") as fh:
            for s in sets:
                fh.write(s.read_bytes())
        # Pass 1: which published record do these reads sit closest to?
        paf = subprocess.run([minimap2, "-c", "-t", str(threads), *preset, "--secondary=no",
                              str(panel), str(sub)], capture_output=True, text=True, check=True).stdout
        bases: Dict[str, int] = {}
        for line in paf.splitlines():
            f = line.split("\t")
            if len(f) < 12 or int(f[9]) < 50:
                continue
            bases[f[5]] = bases.get(f[5], 0) + int(f[9])
        if not bases:
            info["why"] = "no read reaches any published VP1 of this serotype"
            return None, info
        target = max(bases, key=lambda k: bases[k])
        info["target"] = target
        # Pass 2: that record alone, so near-identical records do not split
        # the reads between them and leave every one of them short.
        one_fa = work / "target.fasta"
        subprocess.run([seqkit, "grep", "-n", "-p", target, str(panel)],
                       check=True, stdout=open(one_fa, "wb"), stderr=subprocess.DEVNULL)
        bam = work / "vp1.bam"
        sam = subprocess.run([minimap2, "-a", "-t", str(threads), *preset, "--secondary=no",
                              str(one_fa), str(sub)], capture_output=True, check=True).stdout
        subprocess.run([samtools, "sort", "-o", str(bam), "-"], input=sam, check=True,
                       stderr=subprocess.DEVNULL)
        subprocess.run([samtools, "index", str(bam)], check=True, stderr=subprocess.DEVNULL)
        counted = subprocess.run([samtools, "view", "-c", "-F", "0x904", str(bam)],
                                 capture_output=True, text=True, check=True).stdout.strip()
        info["reads_mapped"] = int(counted or 0)
        out_fa = sample_dir / f"{sample_dir.name}_VP1_from_reads.fasta"
        subprocess.run([samtools, "consensus", "-a", "-d", str(READS_MIN_DEPTH),
                        "-o", str(out_fa), str(bam)], check=True, stderr=subprocess.DEVNULL)
        seq = "".join(l.strip() for l in out_fa.read_text().splitlines() if not l.startswith(">"))
        if not seq:
            info["why"] = "the reads produced no consensus"
            return None, info
        called = 100.0 * sum(1 for c in seq if c.upper() != "N") / len(seq)
        info["called_percent"] = round(called, 1)
        # Name it for the sample, not for the record it was built against.
        out_fa.write_text(f">{sample_dir.name}_VP1_from_reads\n"
                          + "\n".join(seq[i:i + 60] for i in range(0, len(seq), 60)) + "\n")
        return out_fa, info
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        info["why"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        return None, info
    finally:
        shutil.rmtree(work, ignore_errors=True)


def type_sample(sample_dir: Path, lib: Path, db: "Path | List[Path]", meta: Dict[str, Dict[str, str]],
                blastn: str, threads: int, min_called: float, from_reads: bool = True) -> Dict:
    sample = sample_dir.name
    out: Dict = {"sample": sample, "method": "blastn of the VP1 consensus against the GenBank VP1 sets and the panel",
                 "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "status": "", "serotype": "", "topotype": "",
                 "lineage": "", "best": None, "top": [], "agreement": None}
    cons = sample_dir / "fmdv_consensus.json"
    fa = sample_dir / f"{sample}_VP1.fasta"
    called = None
    if cons.is_file():
        try:
            called = float(json.loads(cons.read_text()).get("vp1_called_percent") or 0.0)
        except (OSError, ValueError):
            called = None
    out["vp1_called_percent"] = called
    out["vp1_source"] = "consensus"
    ref = sample_dir / "fmdv_reference.json"
    chooser_serotype = ""
    if ref.is_file():
        try:
            d = json.loads(ref.read_text())
            c = d.get("chosen") or {}
            out["chooser"] = {"serotype": c.get("serotype"), "lineage": c.get("lineage"), "safe": c.get("safe"),
                              "mixed": bool(d.get("mixed")), "distant": bool(d.get("distant"))}
            # The serotype to search in: what the capsid said, when it said
            # anything. Never the chosen genome's serotype on its own — on a
            # sample with no VP1 reads that is not the sample's serotype (see
            # fmdv_choose_reference.decide_vote).
            share = d.get("serotype_share") or {}
            if d.get("serotype_supported") is not False:
                chooser_serotype = str(c.get("serotype") or "")
            elif share:
                chooser_serotype = max(share, key=lambda k: share[k])
        except (OSError, ValueError):
            pass
    thin = (not fa.is_file()) or (called is not None and called < min_called)
    if thin and from_reads:
        # The consensus could not be read. Ask the reads themselves before
        # giving up: the gene is often there in full, just not against a
        # reference this far away.
        built, how = vp1_from_reads(sample_dir, lib, chooser_serotype, threads)
        out["vp1_from_reads"] = how
        if built is not None and (how.get("called_percent") or 0.0) >= min_called:
            fa = built
            called = how["called_percent"]
            out["vp1_called_percent"] = called
            out["vp1_source"] = "reads"
            out["method"] = ("blastn of a VP1 built from the sample's own reads (the reference-anchored "
                             "consensus was too incomplete to use) against the GenBank VP1 sets and the panel")
            thin = False
    if thin:
        if not fa.is_file():
            out["status"] = "untyped: no VP1 consensus"
        else:
            built_pct = (out.get("vp1_from_reads") or {}).get("called_percent")
            extra = (f"; from the reads it is {built_pct:.1f}%" if isinstance(built_pct, float)
                     else "")
            out["status"] = (f"untyped: VP1 {called:.1f}% called, below {min_called:.0f}%{extra}"
                             if called is not None else "untyped: no VP1 consensus")
        return out
    hits = blast(blastn, db, fa, threads)
    if not hits:
        out["status"] = "untyped: no blastn hit"
        return out
    top = []
    for h in hits[:TOP_N]:
        top.append({**describe(h["name"], meta), "identity": round(h["identity"], 2),
                    "coverage": h["coverage"], "aligned": h["aligned"], "bitscore": h["bitscore"]})
    best = top[0]
    out["top"] = top
    out["best"] = best
    if best["identity"] < MIN_IDENTITY:
        out["status"] = f"untyped: best hit {best['identity']:.1f}% identical, below {MIN_IDENTITY:.0f}%"
        return out
    # The nearest record names the serotype and is reported as the nearest
    # relative. The lineage comes from the nearest ANNOTATED record: a fifth
    # of the O set carries no topotype (whole-genome deposits, often the
    # sample's own study), and three of the first six trial samples hit one
    # of those at 100% and would have been typed "NA". An annotated hit
    # within NEAR_BEST percent identity of the best names the lineage; if
    # none is that close the lineage is left unassigned and the nearest
    # annotated record is still reported.
    named = name_lineage(hits, top, best, meta)
    typed_by = named["typed_by"]
    if named.get("nearest_annotated"):
        out["nearest_annotated"] = named["nearest_annotated"]
    out["typed_by"] = typed_by
    agree = named["agreement"]
    out.update({"status": "typed", "serotype": best["serotype"],
                "topotype": typed_by["topotype"] if typed_by else "",
                "lineage": typed_by["lineage"] if typed_by else "",
                "identity": best["identity"], "coverage": best["coverage"],
                "lineage_identity": typed_by["identity"] if typed_by else None,
                "agreement": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in agree.items()}})
    ch = out.get("chooser") or {}
    if ch.get("serotype") and ch["serotype"] != best["serotype"]:
        out["note"] = (f"VP1 typing says {best['serotype']} but the reads vote put the sample on "
                       f"{ch['serotype']} ({ch.get('safe')}); a mixed sample, or a consensus built on the wrong serotype")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--sample-dir", help="one Step 1 sample folder")
    g.add_argument("--project", help="type every sample folder under <project>/step1")
    g.add_argument("--build-db", action="store_true",
                   help="build the library's typing database and stop (the library build runs this, "
                        "so a library its users cannot write already has it)")
    ap.add_argument("--lib", required=True, help="FMDV reference library")
    ap.add_argument("--project-context", help="the project's own VP1 context folder (<project>/fmdv_context), "
                    "searched beside the library's sets; ignored when absent or empty")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--min-called", type=float, default=MIN_CALLED)
    ap.add_argument("--force", action="store_true", help="retype samples that already have fmdv_vp1_type.json")
    ap.add_argument("--no-reads", action="store_true",
                    help="type only the reference-anchored VP1 consensus; do not fall back to building "
                         "a VP1 from the sample's own reads when that consensus is too incomplete")
    a = ap.parse_args()

    lib = Path(a.lib).expanduser().resolve()
    blastn, makeblastdb = shutil.which("blastn"), shutil.which("makeblastdb")
    if not (blastn and makeblastdb):
        _err("vp1_type: blastn and makeblastdb must be on PATH (BLAST+; conda_setup/fmdv_environment.yml has it)")
        return 2
    project_context = Path(a.project_context).expanduser() if a.project_context else None
    try:
        db: "Path | List[Path]" = ensure_db(lib, makeblastdb)
        if a.build_db:
            print(db)
            return 0
        pdb = ensure_project_db(project_context, makeblastdb)
        if pdb is not None:
            db = [db, pdb]
    except (OSError, subprocess.CalledProcessError) as e:
        _err(f"vp1_type: cannot build the VP1 typing database: {e}")
        return 2
    meta = load_metadata(lib, project_context)

    if a.sample_dir:
        dirs = [Path(a.sample_dir).resolve()]
    else:
        step1 = Path(a.project).expanduser().resolve() / "step1"
        dirs = sorted(d for d in step1.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))
                      and (d / f"{d.name}_VP1.fasta").is_file())
    typed = 0
    for d in dirs:
        target = d / "fmdv_vp1_type.json"
        if target.is_file() and not a.force and a.project:
            continue
        try:
            res = type_sample(d, lib, db, meta, blastn, a.threads, a.min_called,
                              from_reads=not a.no_reads)
        except subprocess.CalledProcessError as e:
            res = {"sample": d.name, "status": f"untyped: blastn failed ({e.stderr.strip()[:200]})"}
        res["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        target.write_text(json.dumps(res, indent=1))
        typed += 1
        if res.get("status") == "typed":
            b = res["best"]; t = res.get("typed_by") or {}
            la = res["agreement"].get("lineage")
            _err(f"vp1_type: {d.name} -> {res['serotype']} {res['lineage'] or 'lineage unassigned'}"
                 + (f" (by {t.get('accession')} {t.get('country')} {t.get('year')} at {t.get('identity')}%)" if t else "")
                 + f"; nearest {b['accession']} {b['isolate'][:40]} {b['country']} {b['year']} at {res['identity']:.1f}% "
                 f"over {res['coverage']:.0f}% of VP1"
                 + (f"; lineage agreement {la:.0%} of {res['agreement']['n_annotated']} annotated" if la is not None else "")
                 + (f"; NOTE {res['note']}" if res.get("note") else ""))
        else:
            _err(f"vp1_type: {d.name}: {res.get('status')}")
    _err(f"vp1_type: {typed} sample(s) typed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
