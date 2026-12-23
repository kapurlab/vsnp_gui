#!/usr/bin/env python3
"""Tables for a VP1 tree run: each sample's neighbourhood, and the variable
sites of VP1 at the nucleotide and amino acid level, sorted and in cascade.

Reads a run folder written by fmdv_vp1_tree.py (VP1/VP1_aligned.fasta, the
Newick, vp1_tree.json, VP1_context_selection.tsv) and the library's context
TSVs, and writes beside them:

  VP1/VP1_neighbours.json, VP1_neighbours.tsv
      per sample, the records within NEAR_PCT identity of its nearest, at
      most CAP and at least FLOOR, sorted by identity, with lineage,
      country, year and host. The nearest is the call a report quotes
      (NanoFMDV reports exactly that one line); the list is the sample's
      relatives, as a GenBank hit list reads.
  VP1/VP1_sorted_table_nt.xlsx, VP1_cascade_table_nt.xlsx
  VP1/VP1_sorted_table_aa.xlsx, VP1_cascade_table_aa.xlsx
      rows: the samples and the union of their neighbourhoods, in tree
      order; columns: the sites that vary among those rows. Sorted: columns
      in VP1 order. Cascade: columns ordered by how many rows carry the
      minority state, most first, so shared differences read as blocks and
      private ones trail, which is how vsnp3's cascade tables read.
      Amino acids from the VP1 frame (the panel VP1s are whole ORFs; the
      alignment keeps that frame per row once gaps are removed).
  VP1/vp1_tables.json
      what was written, with the counts.

Site columns are named `<contig>:<position>` on an ANCHOR reference — the
lineage reference most of the run's samples were mapped to — so a site reads
the way it does in a whole-genome table and can be quoted to another
laboratory. See choose_anchor. A column the anchor has a gap at is an
insertion relative to it, with no position of its own, and is named for the
position it follows: `<contig>:<position>+<k>`. Amino-acid columns are
`<contig>:aa<residue>`, a residue of VP1 on the same anchor, counted on the
anchor's own reading frame. So every column of an anchored run names a real
GenBank genome, and an anchor is found for every reference the library holds
(reference_vp1_start). The bare `nt<pos>` / `aa<k>` alignment numbering
survives only for a run made before anchors existed, or one whose library is
not to hand; such a run says so on the table page and in vp1_tables.json
("anchor_note"), rather than printing a number that looks like a coordinate.
Never fails the tree run: errors are written to vp1_tables.json.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

NEAR_PCT = 3.0
CAP = 20
FLOOR = 5

CODON = {}
_bases = "TCAG"
_aa = "FFLLSSSSYY**CC*WLLLLPPPPHHQQRRRRIIIMTTTTNNKKSSRRVVVVAAAADDEEGGGG"
for _i, _a in enumerate(_aa):
    CODON[_bases[_i // 16] + _bases[(_i // 4) % 4] + _bases[_i % 4]] = _a


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def read_fasta(path: Path) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    name, buf = None, []
    for line in path.read_text().splitlines():
        if line.startswith(">"):
            if name is not None:
                out.append((name, "".join(buf)))
            name, buf = line[1:].strip().split()[0], []
        else:
            buf.append(line.strip().upper())
    if name is not None:
        out.append((name, "".join(buf)))
    return out


# ---------------------------------------------------------------------------
# The anchor: the reference the site columns are numbered on.
#
# The columns used to be named `nt226` — the 226th base of whatever row the
# tree happened to put first, usually a context record. That is a position in
# an alignment and nothing else: it cannot be looked up, quoted to another
# laboratory, or compared with a whole-genome table, where a site is
# `NC_002945.4:12345` and means one place on one GenBank genome.
#
# So one row of the alignment is chosen as the ANCHOR and the columns are
# named `<contig>:<position>` on it — the same spelling vSNP3 and IGV use, on
# the reference the project's reads were actually mapped to. Preference:
#
#   1. the lineage reference most of this run's samples sit on, when its own
#      panel VP1 is in the alignment and VP1 can be placed on it. Four ways
#      of placing it are tried, ending in mapping the panel VP1 onto the
#      genome then and there, so a reference added to the library last week
#      anchors as well as one that has been there for years
#      (reference_vp1_start);
#   2. failing that, the first sample in tree order, on its own reference,
#      whose VP1 FASTA header carries the span;
#   3. failing that, no anchor: `nt<pos>` as before, on the first row — only
#      for a run with no library to hand, and the page says so outright.
#
# A column where the anchor itself has a gap is an insertion relative to the
# anchor and has no position on it, so it is named for the position it
# follows: `<contig>:<position>+<k>`, still a place on a real genome. Rows on
# another lineage reference are NOT re-numbered: a cell's own locus differs
# from row to row and the table page resolves it per cell (app/vp1_sites.py).
# ---------------------------------------------------------------------------

SAMPLE_VP1_HEADER_RE = re.compile(r"\bVP1\s+(\S+?):(\d+)-(\d+)\b")


def sample_vp1_span(step1: Path, sample: str) -> Optional[Tuple[str, int, int, str]]:
    """(contig, start, end, reference folder) of a sample's VP1 on its own
    reference, from the header fmdv_consensus.py wrote. None when unknown."""
    d = step1 / sample
    fa = d / f"{sample}_VP1.fasta"
    try:
        if not fa.is_file():
            return None
        with open(fa, encoding="utf-8", errors="replace") as fh:
            m = SAMPLE_VP1_HEADER_RE.search(fh.readline())
        if not m:
            return None
        ref = ""
        for a in sorted(d.glob("alignment_*")):
            if a.is_dir():
                ref = a.name[len("alignment_"):]
                break
        return m.group(1), int(m.group(2)), int(m.group(3)), ref
    except OSError:
        return None


def _coords_start(path: Path) -> Optional[int]:
    """The VP1 start in a VP1_coords.json, or None."""
    try:
        c = json.loads(path.read_text())
        if isinstance(c.get("start"), int) and c["start"] > 0:
            return int(c["start"])
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _map_vp1_onto(lib: Path, ref: str) -> Optional[int]:
    """Work out where VP1 starts on a reference that has no record of it yet,
    by mapping the panel's VP1 for that reference onto its genome.

    This is the step that makes `<contig>:<position>` the numbering for EVERY
    reference rather than only the ones a consensus has already been made
    against (Tod, 2026-12-23: "This will be the way for all new references
    that get used... It should be, period."). It is the same call, from the
    same panel, with the same arithmetic as the consensus slice — the one
    definition lives in fmdv_consensus.py and is imported, never copied — and
    it caches its answer in reference_options/<ref>/ exactly as a consensus
    run would, so it costs one minimap2 call per reference, once."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import fmdv_consensus
    except Exception:                                   # pragma: no cover
        return None
    opts = lib / "reference_options" / ref
    ref_fa = opts / f"{ref}.fasta"
    if not ref_fa.is_file():
        return None
    try:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            c = fmdv_consensus.vp1_coords(lib, ref, ref_fa, Path(tmp))
    except Exception as exc:                            # pragma: no cover
        _err(f"vp1_tables: could not place VP1 on {ref}: {exc}")
        return None
    if isinstance(c, dict) and isinstance(c.get("start"), int) and c["start"] > 0:
        return int(c["start"])
    return None


def reference_vp1_start(lib: Path, ref: str,
                        project: Optional[Path] = None) -> Optional[Tuple[str, int]]:
    """(contig, 1-based start of VP1) on a lineage reference, or None.

    VP1_coords.json is the authority: fmdv_consensus.py writes it by mapping
    the panel VP1 onto that reference, which is the same arithmetic the
    consensus slice uses. Four places are tried, in this order, so that a
    reference added to the library yesterday is numbered like one that has
    been there for years:

      1. reference_options/<ref>/VP1_coords.json, the library's own record;
      2. the copy fmdv_consensus.py leaves beside an alignment in this
         project, for a library folder it could not write to;
      3. the VP1 CDS of the reference's GFF, for a reference annotated but
         never consensus-called;
      4. failing all of those, map the panel VP1 onto the genome now and
         cache it (see _map_vp1_onto).
    """
    opts = lib / "reference_options" / ref
    contig = ""
    try:
        fa = opts / f"{ref}.fasta"
        if fa.is_file():
            with open(fa, encoding="utf-8", errors="replace") as fh:
                first = fh.readline()
            if first.startswith(">"):
                contig = first[1:].strip().split()[0]
    except OSError:
        contig = ""
    if not contig:
        contig = ref.rsplit("_", 1)[-1]
    start = _coords_start(opts / "VP1_coords.json")
    if start:
        return contig, start
    if project is not None:
        try:
            for cached in sorted((project / "step1").glob(f"*/alignment_{ref}/VP1_coords.json")):
                start = _coords_start(cached)
                if start:
                    return contig, start
        except OSError:
            pass
    for gff in (opts / f"{ref}.gff", lib / "annotations" / f"{ref}.gff"):
        try:
            for line in gff.read_text().splitlines():
                f = line.split("\t")
                if len(f) > 8 and f[2] == "CDS" and "Name=VP1" in f[8]:
                    return contig, int(f[3])
        except (OSError, ValueError, IndexError):
            continue
    start = _map_vp1_onto(lib, ref)
    if start:
        return contig, start
    return None


def previous_anchor(vp1: Path) -> Optional[Dict]:
    """The anchor the last build of this run folder used, if any."""
    try:
        s = json.loads((vp1 / "vp1_tables.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    a = s.get("anchor") if isinstance(s, dict) else None
    if (isinstance(a, dict) and a.get("row") and a.get("contig")
            and isinstance(a.get("start"), int)):
        return a
    return None


def choose_anchor(rows_names: List[str], samples: List[str], lib: Path,
                  project: Path, available: Optional[set] = None,
                  previous: Optional[Dict] = None) -> Optional[Dict]:
    """The row the columns are numbered on, with its contig and VP1 start.

    `available` is every row of the ALIGNMENT, which is wider than the rows the
    table shows: a lineage reference that no sample is a near neighbour of is
    still in the alignment, and it is the better anchor — it is the genome the
    reads were mapped to, it does not move between runs, and its coordinates
    are the ones a laboratory quotes. Its own row need not be on screen for
    its positions to name the columns."""
    step1 = project / "step1"
    spans = {s: sample_vp1_span(step1, s) for s in samples}
    counts: Dict[str, int] = {}
    for s in samples:
        sp = spans.get(s)
        if sp and sp[3]:
            counts[sp[3]] = counts.get(sp[3], 0) + 1
    have = set(available) if available is not None else set(rows_names)
    # Rebuilding must not move the numbering: the columns a user has already
    # left out are stored as the headers spelled them, and an anchor that
    # changed under them would quietly stop matching. So the anchor this run
    # folder already used wins while it is still in the alignment.
    if previous and previous.get("row") in have:
        return {**previous, "why": previous.get("why") or "the anchor this run already used",
                "kept": True}
    # Otherwise: most samples first, then the reference's own name. NOT tree
    # order — which row the tree happens to put first changes when a single
    # neighbour comes or goes, and with it, on a tie, the whole numbering.
    for ref in sorted(counts, key=lambda r: (-counts[r], r)):
        if ref not in have:
            continue
        hit = reference_vp1_start(lib, ref, project)
        if hit:
            contig, start = hit
            return {"row": ref, "contig": contig, "start": start,
                    "kind": "lineage reference",
                    "samples_on_it": counts[ref],
                    "why": (f"the lineage reference {counts[ref]} of this run's "
                            f"{len(samples)} samples were mapped to")}
    for n in sorted(spans, key=lambda x: (rows_names.index(x) if x in rows_names else len(rows_names), x)):
        sp = spans.get(n)
        if sp:
            contig, start, _end, ref = sp
            return {"row": n, "contig": contig, "start": start, "kind": "sample",
                    "samples_on_it": 1,
                    "why": (f"the first sample in tree order, on its own reference"
                            + (f" {ref}" if ref else ""))}
    return None


EXCLUSIONS = "vp1_exclusions.json"


def read_exclusions(project: Path) -> Tuple[List[str], List[str]]:
    """(taxa, sites) this project leaves out of its VP1 analysis.

    The project's own list (backend/app/vp1_exclusions.py). A site is written
    the way a table header spells it, so it is matched as text against the
    header this run produces: a rebuild that keeps the same anchor applies the
    list, and one that does not simply fails to match it, which is better than
    applying it to a position it was never about."""
    try:
        data = json.loads((project / EXCLUSIONS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    if not isinstance(data, dict):
        return [], []

    def vals(key: str, field: str) -> List[str]:
        items = data.get(key)
        if not isinstance(items, list):
            return []
        return [str(e[field]).strip() for e in items
                if isinstance(e, dict) and str(e.get(field) or "").strip()]

    return vals("taxa", "name"), vals("sites", "site")


GROUPS = "vp1_groups.json"


def read_groups(project: Path) -> List[Dict]:
    """The groups this project defines on its VP1 analysis, each by one
    defining SNP (backend/app/vp1_groups.py). Same matching rule as the
    exclusion list: the site is matched as the header spells it, so a run
    whose anchor moved reports the group unmatched rather than grouping on
    some other position."""
    try:
        data = json.loads((project / GROUPS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        return []
    out = []
    for g in data["groups"]:
        if not isinstance(g, dict):
            continue
        name = str(g.get("name") or "").strip()
        site = str(g.get("site") or "").strip()
        state = str(g.get("state") or "").strip().upper()
        if name and site and len(state) == 1:
            out.append({"name": name, "site": site, "state": state,
                        "why": str(g.get("why") or "")})
    return out


def newick_leaves(text: str) -> List[str]:
    """Leaf names in the order the Newick lists them, which is the order a
    viewer draws them (top to bottom), quotes and branch lengths dropped."""
    names = []
    for tok in re.findall(r"[(,]\s*'?([^'(),:;]+)'?\s*(?=[:,)])", text):
        tok = tok.strip()
        if tok and not re.fullmatch(r"[-0-9.eE]+", tok):
            names.append(tok)
    return names


class Node:
    __slots__ = ("name", "length", "label", "kids")

    def __init__(self, name: str = "", length: Optional[float] = None, label: str = ""):
        self.name, self.length, self.label, self.kids = name, length, label, []


def parse_newick(text: str) -> Node:
    """Enough Newick for RAxML output: nested parentheses, optional quoted
    names, branch lengths, internal labels (bootstraps) and [comments]."""
    s = re.sub(r"\[[^\]]*\]", "", text.strip())
    pos = 0

    def read_label() -> str:
        nonlocal pos
        if pos < len(s) and s[pos] == "'":
            end = s.index("'", pos + 1)
            while end + 1 < len(s) and s[end + 1] == "'":
                end = s.index("'", end + 2)
            lab = s[pos + 1:end].replace("''", "'")
            pos = end + 1
            return lab
        m = re.match(r"[^,:;()\[\]]*", s[pos:])
        pos += m.end()
        return m.group(0).strip()

    def read_length() -> Optional[float]:
        nonlocal pos
        if pos < len(s) and s[pos] == ":":
            m = re.match(r":\s*([-+0-9.eE]+)", s[pos:])
            pos += m.end()
            return float(m.group(1))
        return None

    def node() -> Node:
        nonlocal pos
        n = Node()
        if s[pos] == "(":
            pos += 1
            while True:
                n.kids.append(node())
                if s[pos] == ",":
                    pos += 1
                    continue
                if s[pos] == ")":
                    pos += 1
                    break
            n.label = read_label()
        else:
            n.name = read_label()
        n.length = read_length()
        return n

    return node()


def leaves(n: Node) -> List[Node]:
    return [n] if not n.kids else [x for k in n.kids for x in leaves(k)]


def prune(n: Node, keep: set) -> Optional[Node]:
    """The subtree over `keep`: dropped leaves vanish, a node left with one
    child is merged into it with the branch lengths added, so distances
    between the kept leaves are unchanged."""
    if not n.kids:
        return n if n.name in keep else None
    kids = [k for k in (prune(k, keep) for k in n.kids) if k is not None]
    if not kids:
        return None
    if len(kids) == 1:
        child = kids[0]
        if n.length is not None or child.length is not None:
            child.length = (n.length or 0.0) + (child.length or 0.0)
        return child
    n.kids = kids
    return n


def write_newick(n: Node, rename: Optional[Dict[str, str]] = None) -> str:
    def q(label: str) -> str:
        return "'" + label.replace("'", "''") + "'" if re.search(r"[\s,:;()\[\]']", label) else label

    def rec(x: Node) -> str:
        if x.kids:
            inner = "(" + ",".join(rec(k) for k in x.kids) + ")" + (q(x.label) if x.label else "")
        else:
            inner = q((rename or {}).get(x.name, x.name))
        return inner + (f":{x.length:g}" if x.length is not None else "")
    return rec(n) + ";"


def identity(a: str, b: str) -> Tuple[float, int]:
    """Percent identity over columns where both have a base (gaps and N skipped)."""
    same = n = 0
    for x, y in zip(a, b):
        if x in "ACGT" and y in "ACGT":
            n += 1
            if x == y:
                same += 1
    return (100.0 * same / n if n else 0.0), n


def load_meta(lib: Path, project: Optional[Path] = None) -> Dict[str, Dict[str, str]]:
    """Context metadata from the library's TSVs and, when the run sits in a
    project, from <project>/fmdv_context/*.tsv (the sequence import)."""
    meta: Dict[str, Dict[str, str]] = {}
    tsvs = sorted((lib / "vp1_context").glob("*.tsv"))
    if project and (project / "fmdv_context").is_dir():
        tsvs += sorted((project / "fmdv_context").glob("*.tsv"))
    for tsv in tsvs:
        with open(tsv) as fh:
            header = fh.readline().rstrip("\n").split("\t")
            for line in fh:
                f = line.rstrip("\n").split("\t")
                if f and f[0]:
                    meta[f[0]] = dict(zip(header, f))
    return meta


def describe(name: str, meta: Dict[str, Dict[str, str]]) -> Dict[str, str]:
    m = meta.get(name, {})
    head = name.rsplit("_", 1)[0]
    topo_from_name = head.split("-", 1)[1] if "-" in head else ""
    lineage = m.get("topotype") or topo_from_name
    return {"name": name, "serotype": m.get("serotype") or head.split("-")[0],
            "lineage": lineage, "topotype": lineage.split("/")[0] if lineage else "",
            "country": m.get("country", ""), "year": m.get("year", ""), "host": m.get("host", ""),
            "isolate": m.get("isolate", ""), "accession": m.get("accession") or name.rsplit("_", 1)[-1]}


def translate(seq_nogap: str) -> str:
    aa = []
    for i in range(0, len(seq_nogap) - 2, 3):
        aa.append(CODON.get(seq_nogap[i:i + 3], "X"))
    return "".join(aa)


# vsnp3's cascade-table scheme, kept so the two tabs read alike: a cell that
# matches the first row is near-white and only differences carry colour; A
# green, G yellow, C blue, T red; ambiguity codes, N and gaps a pale mauve.
# Amino acids colour by class. Fills are written opaque ("FF" alpha): openpyxl
# stores a bare six-digit colour with alpha 00, which the GUI's renderer, like
# Excel, treats as transparent.
NT_FILL = {"A": "FF58FA82", "G": "FFF7FE2E", "C": "FF0000FF", "T": "FFFF0000"}
AA_CLASS = {**{a: "FFFFE26B" for a in "AVLIMFWY"},    # hydrophobic
            **{a: "FF7FE3A1" for a in "STNQ"},        # polar
            **{a: "FF8FB4FF" for a in "KRH"},         # positive
            **{a: "FFFF8A80" for a in "DE"},          # negative
            **{a: "FFD9B3FF" for a in "GPC"}}         # special
OTHER_FILL = "FFE2CFDD"
MATCH_FILL = "FFFDFEFE"
WHITE_TEXT = {"C", "T"}


def write_xlsx(path: Path, header: List[str], rows: List[List[str]], note: str, level: str) -> None:
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "sites"
    ws.append(header)
    for r in rows:
        ws.append(r)
    bold = Font(bold=True)
    for c in ws[1]:
        c.font = bold
        c.alignment = Alignment(textRotation=90, horizontal="center")
    palette = NT_FILL if level == "nt" else AA_CLASS
    fills = {k: PatternFill("solid", fgColor=v) for k, v in palette.items()}
    other = PatternFill("solid", fgColor=OTHER_FILL)
    match = PatternFill("solid", fgColor=MATCH_FILL)
    white = Font(color="FFFFFFFF", bold=True)
    centre = Alignment(horizontal="center")
    if rows:
        # Differences are read against the first SAMPLE in tree order, not the
        # top row, which is usually a context record; the sample rows are bold
        # so the eye finds them among the records.
        ref_i = next((i for i, r in enumerate(rows) if r[1] == "sample"), 0)
        ref = rows[ref_i]
        for ri, r in enumerate(rows, start=2):
            if r[1] == "sample":
                ws.cell(row=ri, column=1).font = bold
                ws.cell(row=ri, column=2).font = bold
            for ci, v in enumerate(r[2:], start=3):
                cell = ws.cell(row=ri, column=ci)
                cell.alignment = centre
                if v in ("", "-", "N", "X"):
                    cell.fill = other
                elif ri - 2 != ref_i and v == ref[ci - 1]:
                    cell.fill = match
                else:
                    cell.fill = fills.get(v, other)
                    if level == "nt" and v in WHITE_TEXT:
                        cell.font = white
    ws.freeze_panes = "C2"
    ws.column_dimensions["A"].width = 20
    ws.column_dimensions["B"].width = 14
    for ci in range(3, len(header) + 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(ci)].width = 3.2
    ws2 = wb.create_sheet("about")
    for line in note.splitlines():
        ws2.append([line])
    wb.save(path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", required=True, help="the VP1 tree run folder (holds VP1/)")
    ap.add_argument("--lib", required=True)
    ap.add_argument("--near", type=float, default=NEAR_PCT)
    ap.add_argument("--cap", type=int, default=CAP)
    ap.add_argument("--floor", type=int, default=FLOOR)
    a = ap.parse_args()
    run = Path(a.run).expanduser().resolve()
    vp1 = run / "VP1"
    lib = Path(a.lib).expanduser().resolve()
    summary: Dict = {"started": time.strftime("%Y-%m-%dT%H:%M:%S"), "files": {}, "near_pct": a.near, "cap": a.cap}
    try:
        aln_path = vp1 / "VP1_aligned.fasta"
        # The full tree only: the neighbourhood tree this script writes sits
        # beside it and must never be the one pruned.
        tre = sorted(p for p in vp1.glob("VP1_*.tre") if "neighbourhood" not in p.name)
        info = json.loads((vp1 / "vp1_tree.json").read_text()) if (vp1 / "vp1_tree.json").is_file() else {}
        aln = dict(read_fasta(aln_path))
        samples = [s for s in info.get("samples_included", []) if s in aln]
        if not samples:
            samples = [n for n in aln if not re.match(r"^[A-Z0-9]+-", n)]
        order = newick_leaves(tre[-1].read_text()) if tre else list(aln)
        order = [n for n in order if n in aln] + [n for n in aln if n not in order]
        # The run folder is <project>/step2/<stamp>_VP1-tree..., so the
        # project is two levels up; vp1_tree.json says so when it differs.
        project = Path(info["project"]) if info.get("project") else run.parent.parent
        # What this project leaves out of its VP1 analysis. The tree run drops
        # excluded taxa before aligning, so normally none of them is in the
        # alignment at all; a tables-only rerun after an exclusion was added
        # still honours it, and both paths then agree.
        excluded_taxa, excluded_sites = read_exclusions(project)
        if excluded_taxa:
            drop = set(excluded_taxa)
            samples = [s for s in samples if s not in drop]
            order = [n for n in order if n not in drop]
        meta = load_meta(lib, project)
        others = [n for n in aln if n not in samples and n not in set(excluded_taxa)]

        # Neighbourhoods
        neigh: Dict[str, Dict] = {}
        keep: set = set(samples)
        for s in samples:
            scored = []
            for o in others:
                pid, n = identity(aln[s], aln[o])
                if n >= 300:
                    scored.append((pid, n, o))
            scored.sort(key=lambda x: (-x[0], x[2]))
            if not scored:
                neigh[s] = {"nearest": None, "records": []}
                continue
            best = scored[0][0]
            within = [x for x in scored if x[0] >= best - a.near]
            chosen = within[:a.cap] if len(within) >= a.floor else scored[:a.floor]
            recs = [{**describe(o, meta), "identity": round(pid, 2), "compared_bases": n} for pid, n, o in chosen]
            neigh[s] = {"nearest": recs[0], "records": recs, "within_pct": a.near,
                        "n_within": len(within), "shown": len(recs)}
            keep.update(r["name"] for r in recs)
        (vp1 / "VP1_neighbours.json").write_text(json.dumps({"samples": samples, "neighbourhoods": neigh}, indent=1))
        with open(vp1 / "VP1_neighbours.tsv", "w") as fh:
            fh.write("sample\trank\trecord\tidentity\tserotype\tlineage\tcountry\tyear\thost\taccession\tisolate\n")
            for s in samples:
                for i, r in enumerate(neigh[s]["records"], 1):
                    fh.write("\t".join(str(x) for x in (s, i, r["name"], r["identity"], r["serotype"], r["lineage"],
                                                        r["country"], r["year"], r["host"], r["accession"], r["isolate"])) + "\n")
        summary["files"]["neighbours"] = str(vp1 / "VP1_neighbours.json")

        # The neighbourhood tree: the samples, their neighbourhoods, and one
        # representative of every other lineage in the run, pruned from the
        # full tree so branch lengths and topology are the full tree's own.
        # A viewer draws fifteen to sixty leaves with every label readable;
        # the full tree stays beside it for the reader who wants it all.
        if tre:
            root = parse_newick(tre[-1].read_text())
            present = [x.name for x in leaves(root)]
            # One representative per TOPOTYPE outside the neighbourhoods. The
            # context TSVs name topotypes as the first field of the lineage
            # string (ME-SA/PANASIA-2/ANT-10); a panel genome's name carries
            # the same words joined by hyphens (ME-SA-PanAsia-2-FAR-09), so it
            # is matched to the longest known topotype it starts with.
            topotypes_by_sero: Dict[str, set] = {}
            for m in meta.values():
                t = (m.get("topotype") or "").split("/")[0].upper()
                if t:
                    topotypes_by_sero.setdefault(m.get("serotype", "").upper(), set()).add(t)

            def topotype_key(name: str) -> str:
                d = describe(name, meta)
                lin = (d["lineage"] or "").upper()
                if name in meta:
                    return f"{d['serotype']}:{lin.split('/')[0]}"
                cands = [t for t in topotypes_by_sero.get(d["serotype"].upper(), set())
                         if lin == t or lin.startswith(t + "-") or lin.startswith(t + "/")]
                return f"{d['serotype']}:{max(cands, key=len) if cands else lin.split('-')[0]}"

            by_topo: Dict[str, List[str]] = {}
            for name in present:
                if name in keep or name in samples:
                    continue
                by_topo.setdefault(topotype_key(name), []).append(name)
            kept_topos = {topotype_key(n) for n in keep if n not in samples}
            reps: List[str] = []
            for topo, names in sorted(by_topo.items()):
                if topo in kept_topos:
                    continue
                # alphabetical first: deterministic, and the reader only needs one of each
                reps.append(sorted(names)[0])
            def context_label(name: str) -> str:
                d = describe(name, meta)
                parts = [d["lineage"] or d["serotype"], d["country"], d["year"] if str(d["year"]) not in ("", "0") else "", d["accession"]]
                return "|".join(x for x in parts if x).replace(" ", "_")

            def write_pruned(path: Path, tree_keep: set) -> Optional[Dict]:
                # The pruner edits nodes in place, so each tree comes from a fresh parse.
                pruned = prune(parse_newick(tre[-1].read_text()), tree_keep)
                if pruned is None:
                    return None
                rename = {n: context_label(n) for n in tree_keep if n not in samples}
                path.write_text(write_newick(pruned, rename) + "\n")
                return {"leaves": len(tree_keep), "labels": rename}

            # The run's tree: every sample with its relatives, which answers
            # whether the samples cluster with each other.
            tree_keep = set(keep) | set(reps)
            run_tree = write_pruned(vp1 / "VP1_neighbourhood.tre", tree_keep)
            if run_tree:
                (vp1 / "VP1_neighbourhood_labels.json").write_text(json.dumps(
                    {"samples": samples, "neighbourhood": sorted(keep - set(samples)),
                     "lineage_representatives": reps, "labels": run_tree["labels"]}, indent=1))
                summary["files"]["neighbourhood_tree"] = str(vp1 / "VP1_neighbourhood.tre")
                summary["neighbourhood_tree"] = {"leaves": len(tree_keep), "samples": len(samples),
                                                 "neighbourhood": len(keep) - len(samples), "lineage_representatives": len(reps),
                                                 "full_tree_leaves": len(present)}
            # One tree per sample: that sample, its relatives, and one record
            # per other topotype. The figure a sample's report prints.
            per_sample: Dict[str, Dict] = {}
            for s_ in samples:
                own = {s_} | {r["name"] for r in neigh.get(s_, {}).get("records", [])}
                own_topos = {topotype_key(n) for n in own if n != s_}
                s_reps = [sorted(names)[0] for topo, names in sorted(by_topo.items()) if topo not in own_topos]
                safe = re.sub(r"[^A-Za-z0-9._-]", "_", s_)
                t = write_pruned(vp1 / f"VP1_neighbourhood_{safe}.tre", own | set(s_reps))
                if t:
                    per_sample[s_] = {"file": str(vp1 / f"VP1_neighbourhood_{safe}.tre"), "leaves": t["leaves"],
                                      "neighbourhood": len(own) - 1, "lineage_representatives": len(s_reps)}
            summary["sample_trees"] = per_sample

        # Site tables over samples + neighbourhoods, in tree order, minus
        # whatever this project leaves out. The tree run drops excluded taxa
        # before aligning, so normally none is here; a tables-only rerun after
        # an exclusion was added still honours it.
        rows_names = [n for n in order if n in keep]
        if not rows_names:
            raise RuntimeError(f"every row is on the {EXCLUSIONS} taxa list")
        first = rows_names[0]
        # The row the columns are numbered on (see choose_anchor). Its own VP1
        # is the scale, and with it a real position on a real GenBank genome.
        anchor = choose_anchor(rows_names, samples, lib, project, available=set(aln),
                               previous=previous_anchor(vp1))
        scale_row = anchor["row"] if anchor else first
        # column index in the alignment -> position in the scale row's VP1
        # (gaps removed), and whether the scale row has a base there at all
        # Every column the scale row has a gap at is an insertion relative to
        # it, and SHARES the position before it. Naming them all `nt633` made
        # several columns one name, which pandas renames and a filter list
        # cannot tell apart, so each carries which insertion it is: `nt633+1`,
        # `nt633+2`. A name is a name for exactly one column.
        pos_of_col: Dict[int, int] = {}
        on_scale: Dict[int, bool] = {}
        ins_of_col: Dict[int, int] = {}
        p, ins = 0, 0
        for ci, ch in enumerate(aln[scale_row]):
            if ch != "-":
                p += 1
                ins = 0
            else:
                ins += 1
            pos_of_col[ci] = p
            on_scale[ci] = ch != "-"
            ins_of_col[ci] = ins
        L = len(aln[first])

        def label(n: str) -> str:
            if n in samples:
                return "sample"
            d = describe(n, meta)
            return " ".join(x for x in (d["lineage"], d["country"], d["year"]) if x)

        matched_sites: set = set()

        def build(level: str):
            if level == "nt":
                seqs = {n: aln[n] for n in rows_names}
                ncol = L
                def site_name(ci):
                    # `<contig>:<position>` on the anchor — the spelling vSNP3
                    # and IGV use — except where the anchor has a gap, which
                    # is an insertion relative to it and has no position there:
                    # that column is named for the position it follows.
                    if anchor:
                        base = f"{anchor['contig']}:{anchor['start'] + pos_of_col[ci] - 1}"
                    else:
                        base = f"nt{pos_of_col[ci]}"
                    return base if on_scale.get(ci) else f"{base}+{ins_of_col[ci]}"
            elif anchor:
                # Residues of the ANCHOR's VP1 protein, so a column can be
                # quoted the way the FMDV literature quotes one ("VP1 residue
                # 140 of MG983720") and looked up on that GenBank genome, just
                # as the nt columns can. Two things follow from counting on the
                # anchor rather than on the alignment:
                #   * the reading frame is the anchor's own. Framing on the
                #     first row in tree order, as this did, put every codon out
                #     of step whenever that row carried an indel that is not a
                #     multiple of three — and which row comes first changes
                #     when one neighbour comes or goes.
                #   * a column another row inserts INSIDE one of the anchor's
                #     codons belongs to that codon; it is not a residue of its
                #     own, because the anchor has none there.
                # A row with other than three bases in a codon's columns reads
                # X (part called) or "-" (nothing there), never a guess.
                srow = aln[scale_row]
                groups: List[Tuple[int, List[int]]] = []
                cur: List[int] = []
                nb = res = 0
                for ci in range(L):
                    cur.append(ci)
                    if srow[ci] != "-":
                        nb += 1
                        if nb == 3:
                            res += 1
                            groups.append((res, cur))
                            cur, nb = [], 0
                if cur and any(srow[c] != "-" for c in cur):
                    res += 1                      # a trailing partial codon
                    groups.append((res, cur))
                seqs = {}
                for n in rows_names:
                    s_ = aln[n]
                    aa = []
                    for _r, cols in groups:
                        cod = "".join(s_[c] for c in cols if s_[c] != "-")
                        aa.append("-" if not cod else
                                  ("X" if len(cod) != 3 or "N" in cod else CODON.get(cod, "X")))
                    seqs[n] = "".join(aa)
                ncol = len(groups)
                def site_name(ci): return f"{anchor['contig']}:aa{groups[ci][0]}"
            else:
                # No anchor (a run whose reference could not be found): codons
                # on the alignment frame of the first row, as before.
                seqs = {}
                for n in rows_names:
                    s_ = aln[n]
                    aa = []
                    for i in range(0, L - 2, 3):
                        cod = s_[i:i + 3]
                        aa.append("-" if cod == "---" else ("X" if "-" in cod or "N" in cod else CODON.get(cod, "X")))
                    seqs[n] = "".join(aa)
                ncol = len(seqs[first])
                def site_name(ci): return f"aa{ci + 1}"
            variable = []
            for ci in range(ncol):
                states = {seqs[n][ci] for n in rows_names if seqs[n][ci] not in "-NX"}
                if len(states) > 1:
                    variable.append(ci)
            # cascade: minority-state count, descending
            def minority(ci):
                col = [seqs[n][ci] for n in rows_names if seqs[n][ci] not in "-NX"]
                if not col:
                    return 0
                top = max(set(col), key=col.count)
                return len(col) - col.count(top)
            cascade = sorted(variable, key=lambda ci: (-minority(ci), ci))
            def table(cols):
                # Sites on the project's list are left out of the table and
                # nothing else: the alignment and the tree keep the column, so
                # removing a position that looks wrong does not silently move
                # every branch of the tree the user is reading beside it.
                for ci in cols:
                    matched_sites.add(site_name(ci))
                cols = [ci for ci in cols if site_name(ci) not in excluded_sites]
                header = ["taxon", "lineage / country / year"] + [site_name(ci) for ci in cols]
                rows = [[n, label(n)] + [seqs[n][ci] for ci in cols] for n in rows_names]
                return header, rows
            def group_table(members: List[str], order: str):
                """One defined group's table: its rows, and the sites that vary
                WITHIN them. A group of one still gets a table — of no varying
                sites — rather than nothing, so a definition that caught a
                single sample says so."""
                cols = [ci for ci in range(ncol)
                        if len({seqs[n][ci] for n in members
                                if seqs[n][ci] not in "-NX"}) > 1]
                if order == "cascade":
                    def mino(ci):
                        col = [seqs[n][ci] for n in members if seqs[n][ci] not in "-NX"]
                        if not col:
                            return 0
                        top = max(set(col), key=col.count)
                        return len(col) - col.count(top)
                    cols = sorted(cols, key=lambda ci: (-mino(ci), ci))
                cols = [ci for ci in cols if site_name(ci) not in excluded_sites]
                header = ["taxon", "lineage / country / year"] + [site_name(ci) for ci in cols]
                rows = [[n, label(n)] + [seqs[n][ci] for ci in cols] for n in members]
                return header, rows

            return variable, cascade, table, seqs, site_name, ncol, group_table

        def numbering_for(level: str) -> str:
            if not anchor:
                return numbering
            if level == "nt":
                return numbering
            return (f"Site columns are residues of VP1 on {anchor['contig']} — "
                    f"{anchor['why']} — written <contig>:aa<residue>, so a "
                    f"residue can be quoted to anyone and looked up on that "
                    f"GenBank genome. Residue 1 is the first residue of VP1, "
                    f"whose codon starts at {anchor['start']}; residue r is "
                    f"the bases {anchor['start']}+3(r-1) onward. The reading "
                    f"frame is {anchor['contig']}'s own, and a base another "
                    f"row inserts inside one of its codons belongs to that "
                    f"codon rather than making a residue of its own. A row "
                    f"with only part of a codon called reads X. Rows mapped "
                    f"to another lineage reference keep their own "
                    f"coordinates: the table page gives each cell's own "
                    f"codon on its own reference.")

        if anchor:
            numbering = (f"Site columns are positions on {anchor['contig']} — "
                         f"{anchor['why']} — written as vSNP3 writes them, "
                         f"<contig>:<position>, so a site can be quoted to "
                         f"anyone and looked up on that GenBank genome. VP1 "
                         f"starts at {anchor['start']} on it. A column named "
                         f"<contig>:<position>+<k> is the k-th base another "
                         f"row inserts after that position, which "
                         f"{anchor['contig']} itself does not have. "
                         f"Rows mapped to another lineage reference keep their "
                         f"own coordinates: the table page gives each cell's "
                         f"own locus on its own reference.")
        else:
            numbering = (f"Numbering is {scale_row}'s VP1, 1-based, gaps removed: "
                         f"no reference could be anchored for this run, so the "
                         f"columns are alignment positions, not genome coordinates.")
        def note_for(level: str) -> str:
            return (f"VP1 sites that vary among the samples and their neighbourhoods (records within {a.near}% of each "
                    f"sample's nearest, at most {a.cap}). Rows in tree order. {numbering_for(level)} "
                    f"A cell that matches the first sample (in tree order) is near-white; only differences carry colour (vsnp3's scheme). Sample rows are bold. Written by fmdv_vp1_tables.py.")
        counts = {}
        built = {lv: build(lv) for lv in ("nt", "aa")}
        for level in ("nt", "aa"):
            note = note_for(level)
            variable, cascade, table, _seqs, _name, _ncol, _gt = built[level]
            h, r = table(variable)
            write_xlsx(vp1 / f"VP1_sorted_table_{level}.xlsx", h, r, note + f" Sorted: {level} sites in VP1 order.", level)
            h, r = table(cascade)
            write_xlsx(vp1 / f"VP1_cascade_table_{level}.xlsx", h, r,
                       note + f" Cascade: {level} sites ordered by how many rows carry the minority state.", level)
            counts[level] = {"rows": len(rows_names), "variable_sites": len(variable)}
            summary["files"][f"sorted_{level}"] = str(vp1 / f"VP1_sorted_table_{level}.xlsx")
            summary["files"][f"cascade_{level}"] = str(vp1 / f"VP1_cascade_table_{level}.xlsx")
        # Groups this project defines, each by one defining SNP: the rows
        # carrying that base at that site get their own tables, of the sites
        # that vary within them. This is vSNP3's defining-SNP idea on the VP1
        # analysis, which has no reference workbook to hold it, so the
        # definition is the project's (backend/app/vp1_groups.py). It adds
        # tables and changes none: the run's own tables, the alignment and the
        # tree are exactly what they would be without any group.
        group_recs = []
        for g in read_groups(project):
            rec = {"name": g["name"], "site": g["site"], "state": g["state"],
                   "why": g["why"], "members": [], "samples": [], "files": {},
                   "matched": False, "level": ""}
            for lv in ("nt", "aa"):
                _v, _c, _t, seqs_l, name_l, ncol_l, _g = built[lv]
                hit = next((ci for ci in range(ncol_l) if name_l(ci) == g["site"]), None)
                if hit is None:
                    continue
                rec["matched"] = True
                rec["level"] = lv
                rec["members"] = [n for n in rows_names if seqs_l[n][hit] == g["state"]]
                break
            rec["samples"] = [n for n in rec["members"] if n in samples]
            if rec["matched"] and rec["members"]:
                for lv in ("nt", "aa"):
                    _v, _c, _t, _s, _n, _nc, gtab = built[lv]
                    gnote = (f"Group {g['name']} of this project's VP1 analysis: the "
                             f"{len(rec['members'])} rows with {g['state']} at "
                             f"{g['site']}, and the {lv} sites that vary among them. "
                             f"Defined in {GROUPS}"
                             + (f": {g['why']}. " if g['why'] else ". ")
                             + note_for(lv))
                    for kind in ("sorted", "cascade"):
                        h, r = gtab(rec["members"], kind)
                        out = vp1 / f"VP1_{g['name']}_{kind}_table_{lv}.xlsx"
                        write_xlsx(out, h, r, gnote, lv)
                        rec["files"][f"{kind}_{lv}"] = str(out)
                        summary["files"][f"group_{g['name']}_{kind}_{lv}"] = str(out)
            group_recs.append(rec)
        summary["groups"] = group_recs
        summary["groups_file"] = GROUPS if group_recs else ""
        # The anchor goes on the record: the table page reads it to take a
        # column back to each row's own reference (app/vp1_sites.py), and a
        # reader needs to know what the headers count on.
        summary.update({"status": "ok", "samples": samples, "rows": rows_names,
                        "counts": counts, "anchor": anchor, "scale_row": scale_row,
                        # A run that could not be anchored says so here, and
                        # the VP1 panel prints it. Every reference the library
                        # holds can be anchored (reference_vp1_start), so this
                        # means the library was not to hand — not that these
                        # columns are places anyone can look up.
                        "anchor_note": ("" if anchor else
                                        f"No reference could be anchored for this run, so its "
                                        f"columns are positions in the alignment of "
                                        f"{scale_row}'s VP1, not coordinates on a GenBank "
                                        f"genome. Build the tree again with the FMDV library "
                                        f"to hand and the columns will name the genome."),
                        "excluded_taxa": sorted(set(excluded_taxa) & set(aln)),
                        "excluded_sites": excluded_sites,
                        # Sites on the list that no column of this run is named
                        # after: the anchor moved, or the position stopped
                        # varying. Silence here would read as "applied".
                        "excluded_sites_unmatched": [x for x in excluded_sites
                                                     if x not in matched_sites],
                        "exclusions_file": EXCLUSIONS if (excluded_taxa or excluded_sites) else ""})
        nt_ = summary.get("neighbourhood_tree") or {}
        _err(f"vp1_tables: {len(samples)} samples, {len(rows_names)} rows; nt sites {counts['nt']['variable_sites']}, "
             f"aa sites {counts['aa']['variable_sites']}"
             + (f"; neighbourhood tree {nt_['leaves']} of {nt_['full_tree_leaves']} leaves" if nt_ else ""))
    except Exception as e:  # never fail the tree run
        summary.update({"status": "failed", "error": f"{type(e).__name__}: {e}"})
        _err(f"vp1_tables: failed: {e}")
    summary["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    (vp1 / "vp1_tables.json").write_text(json.dumps(summary, indent=1))
    return 0 if summary.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
