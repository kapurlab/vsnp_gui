#!/usr/bin/env python3
"""The RVFV reference library: one three-segment coordinate reference, the
whole-genome comparators, and a versioned Gn marker panel for lineage calling.

RVFV is a segmented bunyavirus (L, M and S), and the broad lineage signal sits
in a 490-nt portion of Gn on the M segment. So this library is not built like
the FMDV one. FMDV needs a reference per sample because topotypes of one
serotype differ by up to 21% and the capsid does not align across serotypes,
so one reference loses the typing region. RVFV samples are mapped to ONE
three-segment reference and the lineage question is answered afterwards from
the Gn slice (bin/rvfv_consensus.py, then bin/rvfv_gn_type.py).

Layout of a library directory:
    lineages.json                 RVFV > lineage > isolate > segment
    marker.json                   the Gn marker interval on the M reference
    genomes/<safe>.fasta          one record per segment, header = bare accession
    reference_options/<safe>/     vsnp3 reference folder, the three records in one FASTA
    annotations/<safe>.gbk/.gff   fetched GenBank records (fmdv_reflib)
    panels/gn.fasta               the 490-nt marker per panel member
    panels/gn.tsv                 the manifest: accession, lineage, scheme, label source
    panels/gn.json                panel version: sources, digests, counts, build time

The marker interval. The published Gn typing region is 490 nt. The pinned
public representative file is an alignment of 51 records in M-segment
coordinates (3885 columns, 490 called bases each), and its called columns are
contiguous at 816 to 1305. Those positions of NC_014396.1 are identical to the
ZH-548 record of that alignment, so the interval is NC_014396.1:816-1305,
written to marker.json with how it was derived rather than hard-coded as a
claim. `panel` re-derives it from the alignment on every build and refuses a
build whose alignment disagrees with marker.json.

Lineage labels. The scheme is Grobbelaar A to O. A label belongs to a scheme:
the same isolate is E under one published scheme and K under another, so every
manifest row carries the label, the scheme, and where the label came from.
Labels are only ever read from a published source, never inferred from a
neighbour: `panel --add-accessions` refuses an accession the pinned lineage
table does not label, unless --lineage is given with --label-source, which
records who assigned it.

Nothing from the public classifier repository is vendored into this one: it is
GPL-3.0 and this repository is not. Both files are fetched at build time by
content digest (the git blob hash, verified after download) so a build is
reproducible without copying them.

Usage:
    rvfv_reflib.py build  --lib <dir> [--email you@example.org] [--no-annotations]
    rvfv_reflib.py panel  --lib <dir> [--alignment <file>] [--lineage-table <file>]
    rvfv_reflib.py panel  --lib <dir> --add-accessions MG953418 [...] [--lineage C --label-source "..."]
    rvfv_reflib.py list   --lib <dir>
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fmdv_reflib                                      # noqa: E402  (reused helpers)

SCHEME = "Grobbelaar A-O"
SEGMENTS = ("L", "M", "S")

# The three isolates the review settles on. One row per isolate, accessions
# per segment, as published. Nothing here is derived or guessed.
ISOLATES: Tuple[Dict, ...] = (
    {"isolate": "ZH-548", "lineage": "A", "country": "Egypt", "year": "1977", "host": "human",
     "role": "coordinate reference", "safe": "RVFV_A_ZH-548",
     "segments": {"L": "NC_014397", "M": "NC_014396", "S": "NC_014395"},
     "note": "RefSeq; NCBI marks the M record provisional"},
    {"isolate": "9800523", "lineage": "C", "country": "Kenya", "year": "1998", "host": "human",
     "role": "East African epidemic comparator", "safe": "RVFV_C_9800523",
     "segments": {"L": "DQ375400", "M": "DQ380196", "S": "DQ380169"},
     "note": "published complete-genome GenBank records"},
    {"isolate": "Entebbe-44", "lineage": "K", "country": "Uganda", "year": "1944", "host": "mosquito pool",
     "role": "historical comparator for the second lineage in recent surveillance",
     "safe": "RVFV_K_Entebbe-44",
     "segments": {"L": "DQ375429", "M": "DQ380191", "S": "DQ380156"},
     "note": "K under this scheme, E under Bird et al.; published complete-genome records"},
)
REFERENCE = ISOLATES[0]["safe"]

# The Gn marker, re-derived from the pinned alignment on every panel build.
MARKER_CHROM = "NC_014396"
MARKER_START = 816
MARKER_END = 1305
MARKER_LENGTH = MARKER_END - MARKER_START + 1

# Pinned public sources, by git blob digest. Content-addressed, so the fetch
# is verifiable and a changed upstream file is refused rather than used.
GITHUB_REPO = "ajodeh-juma/rvfvtyping"
PANEL_ALIGNMENT = {"path": "segments/Gn/partial-M.representative.fasta",
                   "blob": "ee6cd59bb6768bb1fe782be97394ef6bc8e4ce00",
                   "records": 51, "columns": 3885}
LINEAGE_TABLE = {"path": "data/lineages/RVFV_Lineages.csv",
                 "blob": "fbc982174e32ef9797e1813b7f51dd3e061fb23c", "rows": 213}


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def git_blob_digest(data: bytes) -> str:
    """The git blob hash of these bytes, which is how both public sources are
    pinned: a plain content check that needs no clone and no trust in a
    branch name."""
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\x00" + data).hexdigest()


def fetch_blob(spec: Dict, local: Optional[Path] = None, repo: str = GITHUB_REPO) -> bytes:
    """The pinned file, from `local` when given, else from the repository by
    its blob digest. The digest is checked either way, so a local copy and a
    download are the same input."""
    if local is not None:
        data = Path(local).expanduser().read_bytes()
        where = str(local)
    else:
        url = f"https://api.github.com/repos/{repo}/git/blobs/{spec['blob']}"
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github.raw",
                                                   "User-Agent": "rvfv reference library"})
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read()
        # Raw media type when the server honours it, the JSON blob otherwise.
        if body[:1] == b"{":
            doc = json.loads(body.decode("utf-8", "replace"))
            body = base64.b64decode(doc.get("content", "")) if doc.get("encoding") == "base64" else b""
        data, where = body, url
    got = git_blob_digest(data)
    if got != spec["blob"]:
        raise SystemExit(f"{where}: content digest {got} is not the pinned {spec['blob']}; "
                         "the upstream file changed, so this build is refused")
    return data


def efetch(accession: str, rettype: str, email: str, attempts: int = 4, backoff: float = 2.0) -> str:
    """fmdv_reflib's EUtils fetch, retried on a throttle or a transient error.

    NCBI answers 429 when several fetches run at once, and a library build is
    several hundred of them. Without a retry the build dies part way through
    and, worse, a benchmark reports the accessions it could not fetch as though
    GenBank had no record for them. Each attempt waits longer than the last."""
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            return fmdv_reflib._efetch(accession, rettype, email)
        except OSError as exc:            # HTTPError and URLError are both OSError
            code = getattr(exc, "code", None)
            if code is not None and code not in (429, 500, 502, 503, 504):
                raise
            last = exc
            if attempt + 1 < attempts:
                wait = backoff * (2 ** attempt)
                _err(f"reflib: {accession}: {exc}; retrying in {wait:.0f}s")
                time.sleep(wait)
    raise last if last else OSError(f"{accession}: no answer from NCBI")


def read_fasta_text(text: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    name, buf = None, []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(">"):
            if name is not None:
                out.append((name, "".join(buf)))
            name, buf = line[1:].strip(), []
        elif line:
            buf.append(line)
    if name is not None:
        out.append((name, "".join(buf)))
    return out


def marker_from_alignment(records: Sequence[Tuple[str, str]]) -> Dict:
    """The marker interval the alignment itself defines: the columns where any
    record has a base. Refuses an alignment that is ragged, that has gaps
    inside the interval, or whose called span is not one block."""
    if not records:
        raise SystemExit("panel: the alignment holds no records")
    widths = {len(s) for _, s in records}
    if len(widths) != 1:
        raise SystemExit(f"panel: the alignment is ragged (widths {sorted(widths)})")
    width = widths.pop()
    called = [i for i in range(width) if any(s[i] != "-" for _, s in records)]
    if not called:
        raise SystemExit("panel: every column of the alignment is a gap")
    start, end = called[0] + 1, called[-1] + 1
    if called != list(range(called[0], called[-1] + 1)):
        raise SystemExit(f"panel: the called columns {start}-{end} are not one block")
    lengths = {len(s.replace("-", "")) for _, s in records}
    if lengths != {end - start + 1}:
        raise SystemExit(f"panel: records carry {sorted(lengths)} bases over a {end - start + 1}-column interval, "
                         "so some record has a gap inside the marker")
    return {"chrom": MARKER_CHROM, "start": start, "end": end, "length": end - start + 1,
            "alignment_columns": width, "scheme": SCHEME,
            "derived_from": f"{GITHUB_REPO} {PANEL_ALIGNMENT['path']} blob {PANEL_ALIGNMENT['blob']}",
            "derivation": ("the called columns of the pinned representative alignment, which is in M-segment "
                           "coordinates; these positions of the coordinate reference's M record are identical "
                           "to that alignment's record for the same accession"),
            "segment": "M", "region": "Gn"}


def _segment_label(acc: str) -> str:
    for iso in ISOLATES:
        for seg, a in iso["segments"].items():
            if a == acc:
                return seg
    return ""


def write_marker(lib: Path, marker: Dict) -> None:
    (lib / "marker.json").write_text(json.dumps(marker, indent=1))


def load_marker(lib: Path) -> Dict:
    p = lib / "marker.json"
    if not p.is_file():
        raise SystemExit(f"no marker.json in {lib}; run rvfv_reflib.py build")
    return json.loads(p.read_text())


def fetch_segments(lib: Path, email: str, delay: float = 0.4) -> Dict[str, int]:
    """One FASTA per isolate under genomes/, three records, headers = bare
    accessions, so the VCF CHROM, the IGV track and the reference folder all
    carry the same token. Already-fetched isolates are left alone."""
    out = {"fetched": 0, "kept": 0}
    (lib / "genomes").mkdir(parents=True, exist_ok=True)
    for iso in ISOLATES:
        target = lib / "genomes" / f"{iso['safe']}.fasta"
        if target.is_file():
            out["kept"] += 1
            continue
        parts: List[Tuple[str, str]] = []
        for seg in SEGMENTS:
            acc = iso["segments"][seg]
            text = efetch(acc, "fasta", email)
            recs = read_fasta_text(text)
            if not recs or not recs[0][1]:
                raise SystemExit(f"{acc}: no sequence came back from NCBI")
            parts.append((acc, recs[0][1].upper()))
            time.sleep(delay)
        with open(target, "w") as fh:
            for acc, seq in parts:
                fh.write(f">{acc}\n")
                for i in range(0, len(seq), 70):
                    fh.write(seq[i:i + 70] + "\n")
        out["fetched"] += 1
        _err("reflib: " + iso["safe"] + " " + ", ".join(seg + " " + iso["segments"][seg] for seg in SEGMENTS))
    return out


def materialize(lib: Path, safe: str = REFERENCE) -> Path:
    """reference_options/<safe>/ in vsnp3's format: the three segment records
    in one FASTA, a catch-all define_filter.xlsx and an empty
    remove_from_analysis.xlsx, as fmdv_reflib.materialize makes for a
    single-record genome. Idempotent."""
    iso = next((i for i in ISOLATES if i["safe"] == safe), None)
    if iso is None:
        raise SystemExit(f"unknown isolate {safe!r}")
    src = lib / "genomes" / f"{safe}.fasta"
    if not src.is_file():
        raise SystemExit(f"{src} is missing; run rvfv_reflib.py build")
    folder = lib / "reference_options" / safe
    fasta = folder / f"{safe}.fasta"
    if fasta.is_file() and (folder / f"{safe}_define_filter.xlsx").is_file():
        fmdv_reflib._copy_annotations(lib, safe, folder)
        return folder
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, fasta)
    import openpyxl                                      # in the vsnp3 env
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "all"; ws["A2"] = "name-All"
    wb.save(folder / f"{safe}_define_filter.xlsx")
    wb2 = openpyxl.Workbook(); wb2.active.title = "Sheet1"
    wb2.save(folder / f"{safe}_remove_from_analysis.xlsx")
    (folder / "SOURCE.txt").write_text(
        f"RVFV {iso['isolate']} lineage {iso['lineage']} ({iso['country']} {iso['year']}, {iso['host']})\n"
        + ", ".join(f"{s} {iso['segments'][s]}" for s in SEGMENTS) + "\n"
        + f"{iso['role']}; {iso['note']}\nfolder generated by rvfv_reflib.py\n")
    fmdv_reflib._copy_annotations(lib, safe, folder)
    return folder


def write_lineages(lib: Path) -> None:
    idx = {"organism": "RVFV", "scheme": SCHEME, "segments": list(SEGMENTS),
           "reference": REFERENCE, "written": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "isolates": [dict(i) for i in ISOLATES]}
    (lib / "lineages.json").write_text(json.dumps(idx, indent=1))


def fetch_annotations(lib: Path, email: str, proteins: bool = False) -> None:
    """The GenBank record and GFF3 of each segment, identifiers rewritten to
    the bare accession, as fmdv_reflib does for its genomes. The files are
    named after the isolate's safe name so vsnp3 and IGV find them beside the
    FASTA; one file per isolate holds its three segments."""
    (lib / "annotations").mkdir(parents=True, exist_ok=True)
    for iso in ISOLATES:
        for ext, rettype in ((".gbk", "gbwithparts"), (".gff", "gff3")):
            target = lib / "annotations" / f"{iso['safe']}{ext}"
            if target.is_file():
                continue
            chunks: List[str] = []
            for seg in SEGMENTS:
                acc = iso["segments"][seg]
                text = efetch(acc, rettype, email)
                chunks.append(fmdv_reflib._bare_gbk(text, acc) if ext == ".gbk"
                              else fmdv_reflib._bare_gff(text, acc))
                time.sleep(0.4)
            target.write_text("".join(chunks) if ext == ".gbk" else "\n".join(chunks))
            _err(f"reflib: {target.name}")


# ---------------------------------------------------------------- the panel

def lineage_table(data: bytes) -> Dict[str, Dict[str, str]]:
    """accession -> published row, from the pinned lineage table."""
    rows: Dict[str, Dict[str, str]] = {}
    for row in csv.DictReader(io.StringIO(data.decode("utf-8", "replace"))):
        acc = (row.get("accession") or "").strip()
        if acc:
            rows[acc] = {k: (v or "").strip() for k, v in row.items()}
    return rows


def panel_name(accession: str, lineage: str) -> str:
    """The FASTA header of a panel member. The lineage leads, so a hit names
    its lineage even when the manifest is not at hand."""
    return f"{lineage}_{accession}"


def lineage_of_name(name: str) -> str:
    return name.split("_", 1)[0] if "_" in name else ""


def accession_of_name(name: str) -> str:
    return name.split("_", 1)[1] if "_" in name else name


def read_manifest(lib: Path) -> List[Dict[str, str]]:
    p = lib / "panels" / "gn.tsv"
    if not p.is_file():
        return []
    with open(p) as fh:
        return [dict(r) for r in csv.DictReader(fh, delimiter="\t")]


MANIFEST_COLUMNS = ("name", "accession", "lineage", "scheme", "isolate", "year", "country", "source",
                    "marker_length", "label_source", "sequence_source")


def write_manifest(lib: Path, rows: Sequence[Dict[str, str]]) -> None:
    out = lib / "panels" / "gn.tsv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(MANIFEST_COLUMNS), delimiter="\t",
                           extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def write_panel_fasta(lib: Path, members: Sequence[Tuple[str, str]]) -> None:
    out = lib / "panels" / "gn.fasta"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w") as fh:
        for name, seq in members:
            fh.write(f">{name}\n")
            for i in range(0, len(seq), 70):
                fh.write(seq[i:i + 70] + "\n")


def panel_version(lib: Path, rows: Sequence[Dict[str, str]], marker: Dict, added: Sequence[str] = ()) -> Dict:
    lineages: Dict[str, int] = {}
    for r in rows:
        lineages[r["lineage"]] = lineages.get(r["lineage"], 0) + 1
    body = (lib / "panels" / "gn.fasta").read_bytes()
    doc = {"scheme": SCHEME, "records": len(rows), "lineages": dict(sorted(lineages.items())),
           "distinct_sequences": len({s for _, s in read_fasta_text(body.decode())}),
           "marker": {k: marker[k] for k in ("chrom", "start", "end", "length", "segment", "region")},
           "digest": git_blob_digest(body),
           "sources": [{"repository": GITHUB_REPO, "path": PANEL_ALIGNMENT["path"],
                        "blob": PANEL_ALIGNMENT["blob"], "role": "marker sequences and lineage labels"},
                       {"repository": GITHUB_REPO, "path": LINEAGE_TABLE["path"],
                        "blob": LINEAGE_TABLE["blob"], "role": "isolate metadata and labels for added accessions"}],
           "built": time.strftime("%Y-%m-%dT%H:%M:%S")}
    if added:
        doc["added_accessions"] = list(added)
    (lib / "panels" / "gn.json").write_text(json.dumps(doc, indent=1))
    return doc


def build_panel(lib: Path, alignment: Optional[Path] = None, table: Optional[Path] = None) -> Dict:
    """panels/gn.fasta and its manifest from the pinned representative
    alignment: gaps stripped, the header's lineage kept, metadata filled from
    the pinned lineage table. Replaces any earlier panel, so a rebuild is the
    way back to a clean, versioned state."""
    records = read_fasta_text(fetch_blob(PANEL_ALIGNMENT, alignment).decode("utf-8", "replace"))
    marker = marker_from_alignment(records)
    if marker["chrom"] != MARKER_CHROM or (marker["start"], marker["end"]) != (MARKER_START, MARKER_END):
        raise SystemExit(f"panel: the alignment puts the marker at {marker['start']}-{marker['end']}, "
                         f"not the expected {MARKER_START}-{MARKER_END}; check the source before going on")
    meta = lineage_table(fetch_blob(LINEAGE_TABLE, table))
    members: List[Tuple[str, str]] = []
    rows: List[Dict[str, str]] = []
    label_source = f"{GITHUB_REPO} {PANEL_ALIGNMENT['path']} blob {PANEL_ALIGNMENT['blob']}"
    seen: set = set()
    for header, aligned in records:
        acc, _, lineage = header.partition("|")
        acc, lineage = acc.strip(), lineage.strip()
        if not acc or not lineage:
            raise SystemExit(f"panel: {header!r} is not ACCESSION|LINEAGE")
        if acc in seen:
            raise SystemExit(f"panel: {acc} appears twice in the alignment")
        seen.add(acc)
        seq = aligned.replace("-", "").upper()
        name = panel_name(acc, lineage)
        members.append((name, seq))
        m = meta.get(acc, {})
        if m.get("lineage") and m["lineage"] != lineage:
            raise SystemExit(f"panel: {acc} is {lineage} in the alignment and {m['lineage']} in the table")
        rows.append({"name": name, "accession": acc, "lineage": lineage, "scheme": SCHEME,
                     "isolate": m.get("isolate", ""), "year": m.get("year", ""),
                     "country": m.get("country", ""), "source": m.get("source", ""),
                     "marker_length": str(len(seq)), "label_source": label_source,
                     "sequence_source": label_source})
    write_panel_fasta(lib, members)
    write_manifest(lib, rows)
    write_marker(lib, marker)
    return panel_version(lib, rows, marker)


_REVCOMP = str.maketrans("ACGTRYKMBDHVNacgtrykmbdhvn", "TGCAYRMKVHDBNtgcayrmkvhdbn")


def cut_marker(seq: str, marker_seq: str, blastn: str) -> Optional[Tuple[str, Dict]]:
    """The marker cut out of one M-segment record by blastn against the
    coordinate reference's marker. Returns (slice, hit) or None.

    The window is the best alignment EXTENDED to the whole marker by its query
    offsets. blastn trims an alignment at a mismatch, so a record whose last
    two marker bases differ from the reference's reports a 488-column
    alignment; cutting what blastn reported would hand back a slice two bases
    short of the marker and it would be refused downstream. The query offsets
    say how much to put back at each end.

    An alignment carrying gaps is refused: the panel is column-aligned, so a
    record with an indel inside the marker cannot be placed by coordinates
    alone, and silently cutting a window of the right length would shift its
    columns."""
    with tempfile.TemporaryDirectory() as tmp:
        q, s = Path(tmp) / "q.fasta", Path(tmp) / "s.fasta"
        q.write_text(f">marker\n{marker_seq}\n")
        s.write_text(f">record\n{seq}\n")
        p = subprocess.run([blastn, "-task", "blastn", "-query", str(q), "-subject", str(s),
                            "-outfmt", "6 sstart send qstart qend pident length bitscore sstrand gaps"],
                           capture_output=True, text=True)
    rows = [ln.split("\t") for ln in p.stdout.splitlines() if ln.strip()]
    if not rows:
        return None
    best = max(rows, key=lambda f: float(f[6]))
    sstart, send, qstart, qend = (int(best[0]), int(best[1]), int(best[2]), int(best[3]))
    identity, aligned, gaps = float(best[4]), int(best[5]), int(best[8])
    strand = best[7]
    qlen = len(marker_seq)
    if gaps:
        return None
    if strand == "minus":
        lo, hi = send - (qlen - qend), sstart + (qstart - 1)
    else:
        lo, hi = sstart - (qstart - 1), send + (qlen - qend)
    if lo < 1 or hi > len(seq):
        return None                    # the record stops inside the marker
    piece = seq[lo - 1:hi]
    if strand == "minus":
        piece = piece.translate(_REVCOMP)[::-1]
    return piece.upper(), {"start": lo, "end": hi, "identity": identity, "aligned": aligned,
                           "strand": strand, "extended": qlen - aligned}


def add_accessions(lib: Path, accessions: Sequence[str], email: str, lineage: str = "",
                   label_source: str = "", table: Optional[Path] = None) -> Dict:
    """Extend the panel with GenBank M records. The marker is cut by blastn
    against the coordinate reference's own marker, so a partial record is
    placed by sequence rather than by assumed coordinates. The label comes
    from the pinned lineage table; an unlabelled accession is refused unless
    --lineage is given with --label-source."""
    rows = read_manifest(lib)
    if not rows:
        raise SystemExit("no panel to extend; run rvfv_reflib.py panel first")
    marker = load_marker(lib)
    panel = {name: seq for name, seq in read_fasta_text((lib / "panels" / "gn.fasta").read_text())}
    ref_name = next((r["name"] for r in rows if r["accession"] == marker["chrom"]), "")
    marker_seq = panel.get(ref_name, "")
    if not marker_seq:
        raise SystemExit(f"the panel holds no {marker['chrom']} record to cut against")
    blastn = shutil.which("blastn")
    if not blastn:
        raise SystemExit("blastn must be on PATH (BLAST+) to cut the marker out of a GenBank record")
    meta = lineage_table(fetch_blob(LINEAGE_TABLE, table))
    table_source = f"{GITHUB_REPO} {LINEAGE_TABLE['path']} blob {LINEAGE_TABLE['blob']}"
    have = {r["accession"] for r in rows}
    added: List[str] = []
    for acc in accessions:
        acc = acc.strip()
        if acc in have:
            _err(f"reflib: {acc} is already in the panel")
            continue
        m = meta.get(acc, {})
        label, source = m.get("lineage", ""), table_source
        if not label:
            if not (lineage and label_source):
                _err(f"reflib: {acc} carries no published label in the pinned table; "
                     "pass --lineage with --label-source to enter it, or leave it out")
                continue
            label, source = lineage, label_source
        recs = read_fasta_text(efetch(acc, "fasta", email))
        if not recs or not recs[0][1]:
            _err(f"reflib: {acc}: no sequence came back from NCBI")
            continue
        cut = cut_marker(recs[0][1].upper(), marker_seq, blastn)
        if cut is None:
            _err(f"reflib: {acc}: the marker does not align to this record, so it is left out")
            continue
        piece, hit = cut
        if len(piece) != marker["length"]:
            _err(f"reflib: {acc}: the marker cut is {len(piece)} nt, not {marker['length']}; left out")
            continue
        name = panel_name(acc, label)
        panel[name] = piece
        rows.append({"name": name, "accession": acc, "lineage": label, "scheme": SCHEME,
                     "isolate": m.get("isolate", ""), "year": m.get("year", ""),
                     "country": m.get("country", ""), "source": m.get("source", ""),
                     "marker_length": str(len(piece)), "label_source": source,
                     "sequence_source": f"GenBank {acc}, marker cut by blastn at {hit['start']}-{hit['end']} "
                                        f"({hit['strand']} strand, {hit['identity']}% identity)"})
        added.append(acc)
        _err(f"reflib: {acc} -> lineage {label}, marker {hit['start']}-{hit['end']} {hit['strand']}")
        time.sleep(0.4)
    order = {r["name"]: i for i, r in enumerate(rows)}
    write_panel_fasta(lib, sorted(panel.items(), key=lambda kv: order.get(kv[0], 0)))
    write_manifest(lib, rows)
    return panel_version(lib, rows, marker, added)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("build", "panel", "list"))
    ap.add_argument("--lib", required=True, help="RVFV reference library directory")
    ap.add_argument("--email", default=os.environ.get("NCBI_EMAIL", ""),
                    help="contact address for NCBI's scripted requests")
    ap.add_argument("--alignment", help="a local copy of the pinned representative alignment")
    ap.add_argument("--lineage-table", help="a local copy of the pinned lineage table")
    ap.add_argument("--add-accessions", nargs="+", default=[], metavar="ACC",
                    help="GenBank M accessions to add to an existing panel")
    ap.add_argument("--lineage", default="", help="with --add-accessions: the label for accessions the "
                                                 "pinned table does not carry")
    ap.add_argument("--label-source", default="", help="with --lineage: who assigned that label")
    ap.add_argument("--no-annotations", action="store_true", help="skip the GenBank and GFF fetch")
    a = ap.parse_args()

    lib = Path(a.lib).expanduser().resolve()
    alignment = Path(a.alignment).expanduser() if a.alignment else None
    table = Path(a.lineage_table).expanduser() if a.lineage_table else None

    if a.action == "build":
        lib.mkdir(parents=True, exist_ok=True)
        counts = fetch_segments(lib, a.email)
        write_lineages(lib)
        if not (lib / "marker.json").is_file():
            write_marker(lib, {"chrom": MARKER_CHROM, "start": MARKER_START, "end": MARKER_END,
                               "length": MARKER_LENGTH, "segment": "M", "region": "Gn", "scheme": SCHEME,
                               "derived_from": "rvfv_reflib defaults; confirmed when the panel is built",
                               "derivation": "re-derived from the pinned alignment by `panel`"})
        if not a.no_annotations:
            try:
                fetch_annotations(lib, a.email)
            except (OSError, SystemExit) as exc:
                _err(f"reflib: annotations skipped ({exc})")
        folder = materialize(lib)
        _err(f"reflib: {counts['fetched']} isolate(s) fetched, {counts['kept']} already there; "
             f"reference folder {folder}")
        return 0

    if a.action == "panel":
        if a.add_accessions:
            doc = add_accessions(lib, a.add_accessions, a.email, a.lineage, a.label_source, table)
        else:
            doc = build_panel(lib, alignment, table)
        _err(f"reflib: panel {doc['records']} records, {doc['distinct_sequences']} distinct, "
             f"{len(doc['lineages'])} lineages, marker {doc['marker']['chrom']}:"
             f"{doc['marker']['start']}-{doc['marker']['end']}, digest {doc['digest'][:12]}")
        return 0

    idx = json.loads((lib / "lineages.json").read_text()) if (lib / "lineages.json").is_file() else {}
    for iso in idx.get("isolates", []):
        print(f"{iso['safe']:24s} lineage {iso['lineage']:2s} "
              + " ".join(f"{s} {iso['segments'][s]}" for s in SEGMENTS) + f"  {iso['role']}")
    rows = read_manifest(lib)
    if rows:
        counts: Dict[str, int] = {}
        for r in rows:
            counts[r["lineage"]] = counts.get(r["lineage"], 0) + 1
        print(f"panel: {len(rows)} records, " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
