#!/usr/bin/env python3
"""Bring the FMDV library's context sets up to date with GenBank.

The library ships with NanoFMDV's GenBank-derived collection: about 9,000 VP1
records, and it is a SNAPSHOT. GenBank holds roughly 17,000 foot-and-mouth
disease virus records, 7,800 of them deposited since 2020, and the gap is not
spread evenly: on the 18 December 2026 build the SAT2 set held two records
from this decade, so a sample from a current outbreak was told its nearest
published relative was from the 1990s.

This asks GenBank directly, takes what the library does not already hold, and
puts it through the same checks the collection went through:

  * every record's VP1 is confirmed by blastn against the library's own 79
    panel VP1s, and sliced to the panel's extent; a record whose best hit does
    not cover it is not a VP1 record and is left out;
  * the SEROTYPE is read from the record (/serotype, /note, /strain, the
    organism name). Where the record does not say, it is taken from the VP1
    check's best hit and the row says so, because a sequence that matches an O
    panel VP1 at 97% is an O sequence whatever the deposit forgot to mention;
  * the TOPOTYPE is read from the record or left empty. It is never inferred
    from a neighbour. A record with no topotype can be a sample's nearest
    relative but cannot name its lineage, which is the rule the typing already
    follows, and quietly filling the column in would break it;
  * patents and synthetic constructs are left out, and a record GenBank marks
    UNVERIFIED is kept but carries that word in its row;
  * records already in the library, in the panel, or rejected by an earlier
    run are not fetched again. Re-running costs one search.

With --genomes the complete genomes it fetched are written out as well, as the
source file fmdv_genome_db.py takes, so the Step 2 within-serotype context can
be rebuilt from the same fetch (see "GenBank context", below).

Usage:
  fmdv_genbank_sync.py --lib ~/fmdv_refs                      # everything new
  fmdv_genbank_sync.py --lib ~/fmdv_refs --serotype SAT2      # one serotype
  fmdv_genbank_sync.py --lib ~/fmdv_refs --since 2015         # recent deposits
  fmdv_genbank_sync.py --lib ~/fmdv_refs --genomes --email you@lab.org
  fmdv_genbank_sync.py --lib ~/fmdv_refs --dry-run            # counts only

NCBI asks for a contact address on scripted requests (--email, or NCBI_EMAIL)
and allows more of them with an API key (--api-key, or NCBI_API_KEY).

GenBank context for Step 2: this writes the complete genomes to
<lib>/genbank_sync/genomes.fasta, which is what to pass as --source to
fmdv_genome_db.py:

  fmdv_genome_db.py --lib <lib> --source <lib>/genbank_sync/genomes.fasta \\
                    --ref <reference safe name> --register
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fmdv_vp1_context as C          # noqa: E402  safe_name, TSV_COLUMNS, read_records
import fmdv_curated as K              # noqa: E402  library_accessions, slice_vp1, add

ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
TAXON = "txid12110[Organism:exp]"     # Foot-and-mouth disease virus and below
ACC_PAGE = 500                        # accessions per efetch of the search result
GB_BATCH = 150                        # records per GenBank flat-file fetch
MIN_LEN, MAX_LEN = 600, 9500          # a VP1 record at one end, a genome at the other
GENOME_MIN = 7000
PAUSE, PAUSE_KEY = 0.36, 0.11         # NCBI: 3 requests a second, 10 with a key

SEROTYPES = ("O", "A", "C", "ASIA1", "SAT1", "SAT2", "SAT3")
# How a record writes its serotype, in the places records write it.
SERO_PATTERNS = [
    re.compile(r"\bserotype[:= ]+\s*(SAT ?[123]|ASIA ?-?1|[OAC])\b", re.I),
    re.compile(r"\btype[:= ]+\s*(SAT ?[123]|ASIA ?-?1|[OAC])\b", re.I),
    re.compile(r"\bFMDV[/ _-](SAT ?[123]|ASIA ?-?1|[OAC])\b", re.I),
    re.compile(r"\b(SAT ?[123]|ASIA ?-?1)\b", re.I),
]
# A topotype, only where a record names it as one. Deliberately narrow: the
# column stays empty rather than guessing, and the typing reads an empty one
# correctly ("unassigned") while a wrong one would be quoted as fact.
TOPO_PATTERNS = [
    re.compile(r"\btopotype[:= ]+\s*([A-Za-z0-9/\-]+)", re.I),
    re.compile(r"\blineage[:= ]+\s*([A-Za-z0-9/\-]+)", re.I),
    re.compile(r"\bgenotype[:= ]+\s*([A-Za-z0-9/\-]+)", re.I),
]
YEAR = re.compile(r"\b(19|20)\d{2}\b")


def _say(msg: str = "") -> None:
    print(msg, flush=True)


def _norm_serotype(value: str) -> str:
    v = re.sub(r"[\s_-]+", "", (value or "").upper())
    if v in ("ASIA1", "ASIA"):
        return "ASIA1"
    if v in SEROTYPES:
        return v
    return ""


# ---------------------------------------------------------------- NCBI --------
class Entrez:
    def __init__(self, email: str = "", api_key: str = "") -> None:
        self.email = email or os.environ.get("NCBI_EMAIL", "")
        self.api_key = api_key or os.environ.get("NCBI_API_KEY", "")
        self.pause = PAUSE_KEY if self.api_key else PAUSE

    def _get(self, url: str, params: Dict[str, str]) -> str:
        if self.email:
            params["email"] = self.email
        if self.api_key:
            params["api_key"] = self.api_key
        req = urllib.request.Request(
            url + "?" + urllib.parse.urlencode(params),
            headers={"User-Agent": "vsnp-gui-fmdv-genbank-sync/1.0"})
        last = None
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    text = resp.read().decode("utf-8", "replace")
                time.sleep(self.pause)
                return text
            except Exception as exc:          # a rate limit or a dropped connection
                last = exc
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"NCBI request failed after 4 tries: {last}")

    def search(self, term: str) -> Tuple[int, str, str]:
        """(count, WebEnv, QueryKey) for a term, kept on NCBI's history server."""
        out = self._get(ESEARCH, {"db": "nuccore", "term": term, "usehistory": "y",
                                  "retmax": "0", "retmode": "json"})
        data = json.loads(out)["esearchresult"]
        return int(data["count"]), data["webenv"], data["querykey"]

    def accessions(self, webenv: str, key: str, count: int) -> List[str]:
        found: List[str] = []
        for start in range(0, count, ACC_PAGE):
            text = self._get(EFETCH, {"db": "nuccore", "WebEnv": webenv, "query_key": key,
                                      "rettype": "acc", "retmode": "text",
                                      "retstart": str(start), "retmax": str(ACC_PAGE)})
            found += [line.strip() for line in text.splitlines() if line.strip()]
            _say(f"    listed {min(start + ACC_PAGE, count)}/{count}")
        return found

    def genbank(self, accessions: List[str]) -> str:
        return self._get(EFETCH, {"db": "nuccore", "id": ",".join(accessions),
                                  "rettype": "gb", "retmode": "text"})


# ------------------------------------------------------- GenBank parsing ------
def split_records(text: str) -> Iterable[str]:
    current: List[str] = []
    for line in text.splitlines():
        if line.startswith("LOCUS") and current:
            yield "\n".join(current)
            current = []
        current.append(line)
    if current:
        yield "\n".join(current)


def parse_record(text: str) -> Optional[Dict[str, str]]:
    """The fields this tool needs out of one GenBank flat file, or None when
    the record carries no sequence."""
    rec: Dict[str, str] = {"unverified": "", "patent": "", "synthetic": ""}
    seq: List[str] = []
    in_origin = False
    in_source = False
    qualifiers: List[str] = []
    definition: List[str] = []
    in_definition = False
    for line in text.splitlines():
        if in_origin:
            if line.startswith("//"):
                in_origin = False
                continue
            seq.append(re.sub(r"[^A-Za-z]", "", line))
            continue
        if line.startswith("ORIGIN"):
            in_origin = True
            continue
        if line.startswith("VERSION"):
            rec["version"] = line.split()[1] if len(line.split()) > 1 else ""
            rec["accession"] = rec["version"].split(".")[0].upper()
        elif line.startswith("DEFINITION"):
            definition = [line[12:].strip()]
            in_definition = True
            continue
        elif line.startswith("KEYWORDS"):
            if "patent" in line.lower():
                rec["patent"] = "KEYWORDS"
        elif line.startswith("  ORGANISM"):
            rec["organism"] = line[12:].strip()
        elif re.match(r"^ {5}source ", line):
            in_source = True
            continue
        elif re.match(r"^ {5}\S", line):
            in_source = False
        if in_definition:
            if line.startswith(" " * 12):
                definition.append(line.strip())
                continue
            in_definition = False
        if in_source and line.strip().startswith("/"):
            qualifiers.append(line.strip())
        elif in_source and qualifiers:
            qualifiers[-1] += " " + line.strip()
    if not seq:
        return None
    rec["definition"] = " ".join(definition)
    rec["sequence"] = "".join(seq).upper()
    rec["length"] = str(len(rec["sequence"]))
    quals: Dict[str, str] = {}
    for q in qualifiers:
        m = re.match(r'^/([A-Za-z_]+)=?"?(.*?)"?$', q)
        if m:
            quals.setdefault(m.group(1).lower(), m.group(2).strip())
    rec["strain"] = quals.get("strain", "")
    rec["isolate"] = quals.get("isolate", "") or rec["strain"]
    rec["host"] = quals.get("host", "")
    rec["note"] = quals.get("note", "")
    rec["serotype_qual"] = quals.get("serotype", "")
    country = quals.get("geo_loc_name") or quals.get("country") or ""
    rec["country"] = country.split(":")[0].strip().upper()
    collected = quals.get("collection_date", "")
    m = YEAR.search(collected)
    rec["year"] = m.group(0) if m else ""
    low = (rec["definition"] + " " + rec.get("organism", "")).lower()
    if low.startswith("unverified") or "unverified:" in low:
        rec["unverified"] = "UNVERIFIED"
    if "patent" in low or "sequence 1 from patent" in low:
        rec["patent"] = rec["patent"] or "DEFINITION"
    if "synthetic construct" in low or quals.get("organism", "").lower() == "synthetic construct":
        rec["synthetic"] = "synthetic construct"
    return rec


def serotype_from_record(rec: Dict[str, str]) -> str:
    """The serotype the RECORD states, or empty. Never from a neighbour."""
    direct = _norm_serotype(rec.get("serotype_qual", ""))
    if direct:
        return direct
    for field in ("organism", "definition", "note", "strain", "isolate"):
        text = rec.get(field, "") or ""
        for pat in SERO_PATTERNS:
            m = pat.search(text)
            if m:
                got = _norm_serotype(m.group(1))
                if got:
                    return got
    return ""


def topotype_from_record(rec: Dict[str, str]) -> str:
    """The topotype the RECORD names, or empty. Left empty on purpose when the
    record does not say: see the module docstring."""
    for field in ("note", "strain", "isolate", "definition"):
        text = rec.get(field, "") or ""
        for pat in TOPO_PATTERNS:
            m = pat.search(text)
            if m:
                value = m.group(1).strip(" .,;/-")
                if value and value.lower() not in ("unknown", "na", "none", "undetermined"):
                    return value.upper()
    return ""


# ----------------------------------------------------------------- state ------
def load_seen(lib: Path) -> Dict[str, str]:
    """Accessions an earlier run looked at and did not add, and why. Keeps a
    re-run from fetching the same thousands of records to reject them again."""
    path = lib / "genbank_sync" / "rejected.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save_seen(lib: Path, seen: Dict[str, str]) -> None:
    out = lib / "genbank_sync"
    out.mkdir(parents=True, exist_ok=True)
    (out / "rejected.json").write_text(json.dumps(seen, indent=0, sort_keys=True))


def build_term(serotype: str, since: str) -> str:
    parts = [TAXON, f"{MIN_LEN}:{MAX_LEN}[SLEN]"]
    if since:
        parts.append(f"{since}:3000[PDAT]")
    if serotype:
        # The organism tree has a node per serotype; the plain term also
        # catches records that only say it in the strain or the definition.
        parts.append(f'("{serotype}"[All Fields] OR "serotype {serotype}"[All Fields])')
    return " AND ".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lib", required=True, help="FMDV reference library")
    ap.add_argument("--serotype", default="", help="only this serotype (default: every one)")
    ap.add_argument("--since", default="", help="only records published this year or later")
    ap.add_argument("--max", type=int, default=0, help="stop after this many NEW records (0: no cap)")
    ap.add_argument("--genomes", action="store_true",
                    help="also write the complete genomes for fmdv_genome_db.py")
    ap.add_argument("--min-genome", type=int, default=GENOME_MIN, help="shortest genome kept")
    ap.add_argument("--email", default="", help="contact address for NCBI")
    ap.add_argument("--api-key", default="", help="NCBI API key, for a higher request rate")
    ap.add_argument("--blastn", default="blastn", help="blastn executable")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true", help="say what would change and stop")
    a = ap.parse_args()

    lib = Path(a.lib).expanduser().resolve()
    panel = lib / "panels" / "vp1.fasta"
    if not panel.is_file():
        _say(f"No VP1 panel at {panel} — is {lib} an FMDV library?")
        return 2
    sero_filter = _norm_serotype(a.serotype) if a.serotype else ""
    if a.serotype and not sero_filter:
        _say(f"{a.serotype!r} is not an FMDV serotype ({', '.join(SEROTYPES)})")
        return 2

    entrez = Entrez(a.email, a.api_key)
    term = build_term(sero_filter, a.since)
    _say(f"GenBank: {term}")
    count, webenv, key = entrez.search(term)
    _say(f"    {count} record(s) match")
    if not count:
        return 0

    held = K.library_accessions(lib)
    rejected = load_seen(lib)
    _say(f"    the library holds {len(held)}; {len(rejected)} were looked at and left out before")
    listed = entrez.accessions(webenv, key, count)
    fresh = [acc for acc in listed
             if acc.split(".")[0].upper() not in held
             and acc.split(".")[0].upper() not in rejected]
    _say(f"    {len(fresh)} record(s) are new to this library")
    if a.max and len(fresh) > a.max:
        fresh = fresh[:a.max]
        _say(f"    stopping at --max {a.max}")
    if not fresh:
        return 0
    if a.dry_run:
        _say("    (dry run: nothing fetched or written)")
        return 0

    cache = lib / "genbank_cache"
    cache.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, str]] = []
    seqs: Dict[str, str] = {}
    genomes: Dict[str, Dict[str, str]] = {}
    counts = {"fetched": 0, "no sequence": 0, "patent": 0, "synthetic": 0,
              "no serotype anywhere": 0, "too short or long": 0}
    for i in range(0, len(fresh), GB_BATCH):
        batch = fresh[i:i + GB_BATCH]
        text = entrez.genbank(batch)
        for block in split_records(text):
            rec = parse_record(block)
            if not rec or not rec.get("accession"):
                counts["no sequence"] += 1
                continue
            acc = rec["accession"]
            (cache / f"{acc}.gb").write_text(block, encoding="utf-8")
            counts["fetched"] += 1
            if rec["patent"]:
                rejected[acc] = "patent"
                counts["patent"] += 1
                continue
            if rec["synthetic"]:
                rejected[acc] = "synthetic construct"
                counts["synthetic"] += 1
                continue
            if not (MIN_LEN <= len(rec["sequence"]) <= MAX_LEN):
                rejected[acc] = f"length {len(rec['sequence'])}"
                counts["too short or long"] += 1
                continue
            sero = serotype_from_record(rec)
            if sero_filter and sero and sero != sero_filter:
                rejected[acc] = f"serotype {sero}"
                continue
            rows.append({
                "accession": acc,
                "serotype": sero,                      # may be empty: filled from the VP1 hit
                "serotype_stated": "yes" if sero else "no",
                "topotype": topotype_from_record(rec),
                "country": rec["country"],
                "year": rec["year"],
                "host": rec["host"].split(";")[0].strip().upper(),
                "isolate": rec["isolate"],
                "unverified": rec["unverified"],
                "length": rec["length"],
            })
            seqs[acc] = rec["sequence"]
            if a.genomes and len(rec["sequence"]) >= a.min_genome:
                genomes[acc] = rec
        _say(f"    fetched {min(i + GB_BATCH, len(fresh))}/{len(fresh)}")

    if not rows:
        save_seen(lib, rejected)
        _say("Nothing to add.")
        return 0

    _say(f"    checking {len(rows)} record(s) against the library's VP1 panel")
    work = lib / "genbank_sync" / "work"
    work.mkdir(parents=True, exist_ok=True)
    sliced = K.slice_vp1(seqs, panel, work, a.blastn, a.threads)

    kept: List[Dict[str, str]] = []
    for row in rows:
        cut = sliced.get(row["accession"])
        if not cut:
            rejected[row["accession"]] = "no VP1 the panel recognises"
            continue
        if not row["serotype"]:
            # The record did not say. The VP1 check's own best hit does, and
            # the row records that this is where it came from.
            row["serotype"] = C.serotype_of(str(cut["template"]))
            if sero_filter and row["serotype"] != sero_filter:
                rejected[row["accession"]] = f"VP1 says {row['serotype']}"
                continue
            counts["no serotype anywhere"] += 1
        kept.append(row)

    stamp = date.today().isoformat()
    for row in kept:
        marks = [f"genbank:{stamp}"]
        if int(row["length"]) >= a.min_genome:
            marks.append("sliced_from_genome")
        if row["serotype_stated"] == "no":
            marks.append("serotype_from_vp1")
        if row["unverified"]:
            marks.append("unverified")
        row["region_source"] = " ".join(marks)

    added = K.add(lib, kept, sliced, f"genbank:{stamp}", False,
                  region_source=lambda r: r.get("region_source", f"genbank:{stamp}"))

    if a.genomes and genomes:
        out = lib / "genbank_sync" / "genomes.fasta"
        names = {r["accession"]: r for r in kept}
        lines = []
        for acc, rec in sorted(genomes.items()):
            row = names.get(acc)
            if not row:
                continue
            safe = C.safe_name({"serotype": row["serotype"], "topotype": row["topotype"],
                                "accession": acc, "year": row["year"], "isolate": row["isolate"]})
            seq = rec["sequence"]
            # fmdv_genome_db reads the accession out of a `name|accession` header.
            lines.append(f">{safe}|{acc}\n" + "\n".join(seq[i:i + 60] for i in range(0, len(seq), 60)))
        with open(out, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        _say(f"    {len(lines)} complete genome(s) -> {out}")
        _say(f"    Step 2 context: fmdv_genome_db.py --lib {lib} --source {out} --ref <reference> --register")

    save_seen(lib, rejected)
    source = lib / "genbank_sync" / "SOURCE.json"
    try:
        history = json.loads(source.read_text())
    except (OSError, ValueError):
        history = {"runs": []}
    history.setdefault("runs", []).append({
        "when": stamp, "term": term, "matched": count, "new_to_library": len(fresh),
        "added": added.get("added", 0), "genomes_written": len(genomes) if a.genomes else 0,
        "left_out": counts,
        "rules": "VP1 confirmed against the library panel; serotype from the record, else from "
                 "the VP1 best hit and marked; topotype only where the record names one; "
                 "patents and synthetic constructs left out; UNVERIFIED kept and marked",
    })
    source.write_text(json.dumps(history, indent=1))
    _say("")
    _say(f"fmdv_genbank_sync: {added.get('added', 0)} record(s) added to {lib}")
    for reason, n in counts.items():
        if n and reason != "fetched":
            _say(f"    left out, {reason}: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
