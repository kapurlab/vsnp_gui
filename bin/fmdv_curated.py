#!/usr/bin/env python3
"""Add a curated list of GenBank accessions to the FMDV VP1 context sets.

The library's context sets come from NanoFMDV's own GenBank collection
(fmdv_vp1_context.py), and that collection is a snapshot: measured
18 December 2026 it held 557 SAT2 VP1 records of which TWO were from 2020 or
later, and 4,930 serotype O records with 122. A field sample from a recent
outbreak therefore gets its nearest published relative from the 1990s, and the
line a report prints — "closest published sequence: KEN/11/60, Kenya, 1960" —
is true and useless.

A reference laboratory keeps better lists than a snapshot does. This takes one
of those lists, as a spreadsheet or a TSV of accessions with whatever metadata
the laboratory has for them, fetches each record from GenBank, cuts its VP1 out
and adds it to the context set for its serotype, carrying that metadata
through. From then on the record is in the typing database, in the neighbour
tables and in the VP1 trees, under its own accession and with the laboratory's
own country, year and isolate beside it.

**Public records only.** A row whose first column is not a GenBank accession is
left out and named in the summary: curated lists arrive with laboratory
identifiers in them, and those belong to the laboratory, not in a reference
database that ships to other sites.

**Nothing is inferred.** A list that carries no topotype produces records with
no topotype, which means they can be the nearest relative but cannot name a
lineage (fmdv_vp1_type.py takes the lineage from the nearest ANNOTATED record
within NEAR_BEST of the best hit, and reports the unannotated one beside it).
Supply a topotype column and the records name lineages too.

The list format, as a TSV with a header line or a spreadsheet with the same
columns, accession first:

    accession  serotype  topotype  country  year  host  isolate

A spreadsheet in the shape some laboratories send — accession in the first
column, a descriptive name in the second, as
`<accession>_FMDV_<serotype>_<country>_<year>_<isolate>` — is read too.

Idempotent: an accession already in the library (in a context set or in the
79-genome panel) is skipped, so a list can be re-applied after it grows and
only the new records are fetched. Fetched records are cached under the
library's genbank_cache/, so a rebuild costs nothing.

Usage:
  fmdv_curated.py --lib ~/fmdv_refs --list deploy/fmdv_curated/summit_2027_O.tsv
  fmdv_curated.py --lib ~/fmdv_refs --list <dir>          # every list in a folder
  fmdv_curated.py --lib ~/fmdv_refs --list sheet.xlsx --serotype SAT2
  fmdv_curated.py --lib ~/fmdv_refs --list ... --dry-run  # say what would change
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fmdv_vp1_context as C  # noqa: E402  (safe_name, read_records, TSV_COLUMNS, revcomp)

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
BATCH = 50               # accessions per efetch request
MIN_VP1, MAX_VP1 = 600, 700
MIN_TEMPLATE_COVER = 0.80
ACCESSION = re.compile(r"^[A-Z]{1,2}_?\d{5,8}(\.\d+)?$")
NAME_COLUMN = re.compile(r"^([A-Za-z0-9_.]+)_FMDV_([A-Za-z0-9]+)_(.*)$")
BLANKS = {"", "-", "na", "n/a", "none", "unknown", "no-date", "no-location", "nodate", "nolocation"}


def _say(msg: str = "") -> None:
    print(msg, flush=True)


def _clean(value: object) -> str:
    text = str(value if value is not None else "").strip()
    return "" if text.lower() in BLANKS else text


def _from_name_column(accession: str, name: str) -> Dict[str, str]:
    """`PV524765_FMDV_SAT2_Namibia_2020_NMB/1/2020` -> its fields."""
    m = NAME_COLUMN.match(name)
    if not m:
        return {}
    rest = m.group(3).split("_")
    return {"serotype": m.group(2).upper(),
            "country": _clean(rest[0] if rest else ""),
            "year": _clean(rest[1] if len(rest) > 1 else ""),
            "isolate": "_".join(rest[2:]) if len(rest) > 2 else ""}


def read_list(path: Path, serotype: str = "") -> Tuple[List[Dict[str, str]], List[str]]:
    """(rows, rejected). A row needs an accession and a serotype; everything
    else is whatever the laboratory had."""
    rows: List[List[str]] = []
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        import openpyxl  # in the vsnp3 env
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        for raw in wb.worksheets[0].iter_rows(values_only=True):
            rows.append([_clean(c) for c in raw])
        wb.close()
    else:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for raw in csv.reader(fh, delimiter="\t"):
                if raw and raw[0].lstrip().startswith("#"):
                    continue
                rows.append([_clean(c) for c in raw])
    header: List[str] = []
    if rows and rows[0] and rows[0][0].lower() in ("accession", "acc"):
        header = [c.lower() for c in rows[0]]
        rows = rows[1:]
    out: List[Dict[str, str]] = []
    rejected: List[str] = []
    unserotyped: List[str] = []
    for raw in rows:
        if not raw or not raw[0]:
            continue
        acc = raw[0].upper()
        if not ACCESSION.match(acc):
            rejected.append(raw[0])
            continue
        rec = {"accession": acc, "serotype": serotype.upper(), "topotype": "",
               "country": "", "year": "", "host": "", "isolate": ""}
        if header:
            for i, col in enumerate(header):
                if col in rec and i < len(raw):
                    rec[col] = raw[i]
            rec["serotype"] = (rec["serotype"] or serotype).upper()
        elif len(raw) > 1:
            rec.update({k: v for k, v in _from_name_column(acc, raw[1]).items() if v})
        if not rec["serotype"]:
            unserotyped.append(acc)
            continue
        if rec["year"] and not rec["year"].isdigit():
            rec["year"] = ""
        out.append(rec)
    if unserotyped:
        rejected.extend(f"{a} (no serotype in the list, and none given)" for a in unserotyped)
    return out, rejected


def library_accessions(lib: Path) -> Dict[str, str]:
    """accession -> where it already is, for every record the library holds."""
    seen: Dict[str, str] = {}
    for tsv in sorted((lib / "vp1_context").glob("*.tsv")):
        try:
            with open(tsv, newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh, delimiter="\t"):
                    acc = (row.get("accession") or "").split(".")[0].upper()
                    if acc:
                        seen.setdefault(acc, tsv.stem)
        except OSError:
            continue
    for header, _ in C.read_records(lib / "panels" / "vp1.fasta"):
        acc = header.split()[0].rsplit("_", 1)[-1].split(".")[0].upper()
        if acc:
            seen.setdefault(acc, "panel")
    return seen


def fetch(accessions: List[str], cache: Path, email: str = "") -> Dict[str, str]:
    """accession -> sequence, from the cache first and GenBank for the rest."""
    cache.mkdir(parents=True, exist_ok=True)
    out: Dict[str, str] = {}
    missing: List[str] = []
    for acc in accessions:
        hit = cache / f"{acc}.fasta"
        if hit.is_file():
            # read_records yields; take the first record rather than indexing
            # a generator (which is how the SECOND run of a build failed, the
            # first having filled the cache).
            first = next(iter(C.read_records(hit)), None)
            if first and first[1]:
                out[acc] = first[1]
                continue
        missing.append(acc)
    for i in range(0, len(missing), BATCH):
        batch = missing[i:i + BATCH]
        params = {"db": "nuccore", "id": ",".join(batch), "rettype": "fasta", "retmode": "text"}
        if email:
            params["email"] = email
        req = urllib.request.Request(EUTILS + "?" + urllib.parse.urlencode(params),
                                     headers={"User-Agent": "vsnp-gui-fmdv-curated/1.0"})
        with urllib.request.urlopen(req, timeout=180) as resp:
            text = resp.read().decode("utf-8", "replace")
        name, seq = None, []
        def flush():
            if name is None:
                return
            acc = name.split()[0].split(".")[0].upper()
            body = "".join(seq)
            if body:
                out[acc] = body
                (cache / f"{acc}.fasta").write_text(f">{name}\n{body}\n", encoding="utf-8")
        for line in text.splitlines():
            if line.startswith(">"):
                flush()
                name, seq = line[1:].strip(), []
            elif name is not None:
                seq.append(line.strip())
        flush()
        _say(f"    fetched {min(i + len(batch), len(missing))}/{len(missing)}")
        time.sleep(0.4)
    return out


def slice_vp1(seqs: Dict[str, str], panel: Path, work: Path, blastn: str,
              threads: int) -> Dict[str, Dict[str, object]]:
    """VP1 cut out of each record by blastn against the 79-genome VP1 panel,
    extended to the template's ends — the same rule fmdv_vp1_context.py uses
    for a long record, so a curated record is sliced no differently."""
    work.mkdir(parents=True, exist_ok=True)
    query = work / "curated.fasta"
    query.write_text("".join(f">{a}\n{s}\n" for a, s in seqs.items()), encoding="utf-8")
    templates = {h.split()[0]: s for h, s in C.read_records(panel)}
    run = subprocess.run(
        [blastn, "-query", str(query), "-subject", str(panel), "-num_threads", str(threads),
         "-outfmt", "6 qseqid sseqid pident length qstart qend sstart send slen bitscore"],
        capture_output=True, text=True, check=True)
    best: Dict[str, Tuple[float, List[str]]] = {}
    for line in run.stdout.splitlines():
        f = line.split("\t")
        if len(f) < 10:
            continue
        score = float(f[9])
        if int(f[3]) < 300:
            continue
        if f[0] not in best or score > best[f[0]][0]:
            best[f[0]] = (score, f)
    out: Dict[str, Dict[str, object]] = {}
    for acc, (_, f) in best.items():
        seq = seqs[acc]
        qs, qe, ss, se, slen = int(f[4]), int(f[5]), int(f[6]), int(f[7]), int(f[8])
        flip = se < ss
        if flip:
            ss, se = se, ss
        # Extend by however much of the template sits outside the alignment,
        # so a hit that stops short of VP1's ends still yields the whole gene.
        left, right = ss - 1, slen - se
        if flip:
            left, right = right, left
        start, end = max(0, min(qs, qe) - 1 - left), min(len(seq), max(qs, qe) + right)
        piece = seq[start:end]
        if flip:
            piece = C.revcomp(piece)
        if not (MIN_VP1 <= len(piece) <= MAX_VP1):
            continue
        if (se - ss + 1) < MIN_TEMPLATE_COVER * slen:
            continue
        out[acc] = {"seq": piece, "template": f[1], "identity": round(float(f[2]), 2),
                    "slice": f"{start + 1}-{end}({'-' if flip else '+'})",
                    "source_length": len(seq)}
    return out


def add(lib: Path, rows: List[Dict[str, str]], sliced: Dict[str, Dict[str, object]],
        list_name: str, dry_run: bool, region_source=None) -> Dict[str, int]:
    """Append the sliced records to their serotype's context set and TSV.

    `region_source` is a function of the row for callers that record where a
    record came from in more detail than "a curated list" — fmdv_genbank_sync
    marks a GenBank fetch, a genome the VP1 was sliced out of, a serotype that
    came from the VP1 check rather than the record, and an UNVERIFIED deposit.
    Left out, every row reads `curated:<list name>` as before."""
    by_sero: Dict[str, List[Tuple[Dict[str, str], Dict[str, object]]]] = {}
    for row in rows:
        cut = sliced.get(row["accession"])
        if cut:
            by_sero.setdefault(row["serotype"], []).append((row, cut))
    added = 0
    for sero, items in sorted(by_sero.items()):
        fasta = lib / "vp1_context" / f"{sero}.fasta"
        tsv = lib / "vp1_context" / f"{sero}.tsv"
        if not fasta.is_file():
            _say(f"    [skip] {sero}: no context set at {fasta}")
            continue
        existing = {h.split()[0] for h, _ in C.read_records(fasta)}
        fa_lines, tsv_lines = [], []
        for row, cut in items:
            meta = {"name": "", "serotype": sero, "topotype": row["topotype"],
                    "country": row["country"], "year": row["year"], "host": row["host"],
                    "accession": row["accession"], "length": str(len(cut["seq"])),
                    "isolate": row["isolate"],
                    "region_source": (region_source(row) if region_source
                                      else f"curated:{list_name}"),
                    "source_length": str(cut["source_length"]), "slice": cut["slice"],
                    "slice_identity": str(cut["identity"]), "slice_template": cut["template"],
                    "vp1_check_panel": cut["template"], "vp1_check_identity": str(cut["identity"]),
                    "vp1_check_coverage": ""}
            meta["name"] = C.safe_name(meta)
            if meta["name"] in existing:
                continue
            existing.add(meta["name"])
            seq = str(cut["seq"])
            fa_lines.append(f">{meta['name']}\n"
                            + "\n".join(seq[i:i + 60] for i in range(0, len(seq), 60)))
            tsv_lines.append("\t".join(meta.get(c, "") for c in C.TSV_COLUMNS))
            added += 1
        if not fa_lines:
            continue
        _say(f"    {sero}: +{len(fa_lines)} records")
        if dry_run:
            continue
        with open(fasta, "a", encoding="utf-8") as fh:
            fh.write("\n".join(fa_lines) + "\n")
        with open(tsv, "a", encoding="utf-8") as fh:
            fh.write("\n".join(tsv_lines) + "\n")
    return {"added": added}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lib", required=True, help="FMDV reference library")
    ap.add_argument("--list", action="append", required=True,
                    help="a curated list (TSV or spreadsheet), or a folder of them; repeatable")
    ap.add_argument("--serotype", default="", help="serotype for a list that does not say")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--email", default="", help="contact address for NCBI, if your site uses one")
    ap.add_argument("--dry-run", action="store_true", help="say what would change and stop")
    a = ap.parse_args()

    lib = Path(a.lib).expanduser().resolve()
    if not (lib / "vp1_context").is_dir():
        _say(f"fmdv_curated: no VP1 context sets at {lib / 'vp1_context'} — build the library first")
        return 2
    blastn = shutil.which("blastn")
    if not blastn:
        _say("fmdv_curated: blastn must be on PATH (BLAST+)")
        return 2

    paths: List[Path] = []
    for item in a.list:
        p = Path(item).expanduser()
        paths.extend(sorted(q for q in p.iterdir() if q.suffix.lower() in (".tsv", ".xlsx", ".xlsm"))
                     if p.is_dir() else [p])
    if not paths:
        _say("fmdv_curated: no lists to read")
        return 2

    known = library_accessions(lib)
    total_added = 0
    applied: List[Dict[str, object]] = []
    for path in paths:
        _say(f"\n{path.name}")
        rows, rejected = read_list(path, a.serotype)
        if rejected:
            bad = [r for r in rejected if "no serotype" not in r]
            if bad:
                _say(f"    {len(bad)} row(s) left out, not a GenBank accession "
                     f"(a laboratory identifier belongs to the laboratory, not in a shared database)")
            for r in rejected:
                if "no serotype" in r:
                    _say(f"    left out: {r}")
        fresh = [r for r in rows if r["accession"].split(".")[0] not in known]
        _say(f"    {len(rows)} accession(s); {len(rows) - len(fresh)} already in the library, "
             f"{len(fresh)} to add")
        if not fresh:
            continue
        seqs = fetch([r["accession"].split(".")[0] for r in fresh],
                     lib / "genbank_cache", a.email) if not a.dry_run else {}
        if a.dry_run:
            _say("    (dry run: nothing fetched or written)")
            continue
        got = {r["accession"].split(".")[0] for r in fresh} & set(seqs)
        if len(got) < len(fresh):
            for r in fresh:
                if r["accession"].split(".")[0] not in seqs:
                    _say(f"    [WARN] GenBank returned nothing for {r['accession']}")
        work = lib / "vp1_context" / "_curated_work"
        try:
            sliced = slice_vp1(seqs, lib / "panels" / "vp1.fasta", work, blastn, a.threads)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        no_vp1 = sorted(set(seqs) - set(sliced))
        if no_vp1:
            _say(f"    {len(no_vp1)} record(s) carried no usable VP1: {', '.join(no_vp1[:6])}"
                 + ("…" if len(no_vp1) > 6 else ""))
        for r in fresh:
            r["accession"] = r["accession"].split(".")[0]
        result = add(lib, fresh, sliced, path.stem, a.dry_run)
        total_added += result["added"]
        known.update({r["accession"]: "curated" for r in fresh if r["accession"] in sliced})
        applied.append({"list": path.name, "added": result["added"], "at": time.strftime("%Y-%m-%dT%H:%M:%S")})

    if total_added and not a.dry_run:
        # The typing database is built from the context sets and keyed on their
        # mtimes; drop it so the next run rebuilds it with these records in.
        shutil.rmtree(lib / "vp1_context" / "_typing", ignore_errors=True)
        source = lib / "vp1_context" / "SOURCE.json"
        try:
            doc = json.loads(source.read_text()) if source.is_file() else {}
        except (OSError, ValueError):
            doc = {}
        doc.setdefault("curated_lists", []).extend(applied)
        source.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    _say(f"\nfmdv_curated: {total_added} record(s) added to {lib}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
