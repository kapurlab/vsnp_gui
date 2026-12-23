"""Where a VP1 table's site sits on a sample's own reference.

A VP1 tree run (bin/fmdv_vp1_tree.py, then bin/fmdv_vp1_tables.py) writes
SNP tables whose columns are sites of the VP1 alignment: `nt<pos>` numbers
the first row's VP1, 1-based with gaps removed, and `aa<k>` is codon k on the
alignment frame. Neither is a place IGV can go to. Each sample's reads were
mapped to its own lineage genome, and its VP1 is the slice of that consensus
between the coordinates fmdv_consensus.py wrote into the header of
`step1/<sample>/<sample>_VP1.fasta`:

    ><sample> VP1 <contig>:<start>-<end>

The consensus carries substitutions only, so base j of the sample's VP1 is
base start + j - 1 of its reference. A table column is first taken back to
an alignment column through the first row, then to the sample's own VP1
position by counting the bases the sample has up to that column, then to the
reference. Rows that are not samples of the project (library genomes, typing
set records) have no reads here and are left alone.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Dict, Optional, Tuple

ALIGNED = "VP1_aligned.fasta"
# The run's own tables, and a defined group's (`VP1_<group>_cascade_table_nt`,
# written by fmdv_vp1_tables.py for each group in the project's vp1_groups.json).
# A group's table is the same table over fewer rows: the same sites, the same
# anchor, so the same site map and the same cleanup tools.
TABLE_RE = re.compile(r"^VP1_(?:[A-Za-z0-9][A-Za-z0-9._-]{0,39}_)?"
                      r"(?:sorted|cascade)_table_(nt|aa)\.xlsx$")
HEADER_RE = re.compile(r"\bVP1\s+(\S+?):(\d+)-(\d+)\b")
SITE_RE = re.compile(r"^(nt|aa)(\d+)$")
# A site column named on the anchor reference: `<contig>:<position>`, which is
# what fmdv_vp1_tables.py writes once it can anchor a run (see its
# choose_anchor). The contig may be anything but whitespace, as in a VCF.
ANCHOR_SITE_RE = re.compile(r"^(\S+):(\d+)$")
# The same for an amino-acid table: `<contig>:aa<residue>`, residue r of VP1 on
# the anchor, counted on the anchor's own frame (fmdv_vp1_tables.py).
ANCHOR_AA_RE = re.compile(r"^(\S+):aa(\d+)$")
# `<contig>:<position>+<k>`: the k-th base another row inserts after that
# position of the anchor, which the anchor itself has no base for. It is still
# named on the anchor — there is no position to give it, only the position it
# follows — and it is a column of the alignment like any other, so a sample's
# cell there has a locus of its own and must resolve.
ANCHOR_INS_RE = re.compile(r"^(\S+):(\d+)\+(\d+)$")
# The same column on a run with no anchor: `nt633+1`.
SITE_INS_RE = re.compile(r"^nt(\d+)\+(\d+)$")
TABLES_JSON = "vp1_tables.json"


def _read_fasta(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    name = None
    parts: list = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            if line.startswith(">"):
                if name is not None:
                    out[name] = "".join(parts).upper()
                name = line[1:].split()[0]
                parts = []
            else:
                parts.append(line)
    if name is not None:
        out[name] = "".join(parts).upper()
    return out


class Vp1Sites:
    """The site-to-reference map of one VP1 table."""

    def __init__(self, aligned: Path, step1_dir: Path, scale_row: str,
                 anchor: Optional[Dict] = None):
        self.aligned = aligned
        self.step1_dir = step1_dir
        self.rows = _read_fasta(aligned)
        # The anchor the table's headers are named on, when it has one:
        # {"row", "contig", "start", ...} from vp1_tables.json. Its row is the
        # scale, so a header's position maps straight back to an alignment
        # column. Without one the headers are `nt<pos>` on the first row.
        self.anchor = anchor if (anchor and anchor.get("row") in self.rows) else None
        if self.anchor:
            scale_row = self.anchor["row"]
        self.scale_row = scale_row
        scale = self.rows.get(scale_row, "")
        self.scale = scale
        # Alignment column (0-based) of each 1-based VP1 position of the row
        # whose numbering the nt headers use.
        self.col_of_pos: Dict[int, int] = {}
        p = 0
        for ci, ch in enumerate(scale):
            if ch != "-":
                p += 1
                self.col_of_pos[p] = ci
        self._span: Dict[str, Optional[Tuple[str, int, int, str]]] = {}

    def span(self, sample: str) -> Optional[Tuple[str, int, int, str]]:
        """(contig, start, end, reference folder name) of the sample's VP1
        on its own reference, read once from its VP1 FASTA header; None for
        a row that is not a sample of this project or has no span."""
        if sample in self._span:
            return self._span[sample]
        hit = None
        d = self.step1_dir / sample
        fa = d / f"{sample}_VP1.fasta"
        try:
            if fa.is_file():
                with open(fa, encoding="utf-8", errors="replace") as fh:
                    head = fh.readline()
                m = HEADER_RE.search(head)
                if m:
                    ref = ""
                    for a in sorted(d.glob("alignment_*")):
                        if a.is_dir():
                            ref = a.name[len("alignment_"):]
                            break
                    hit = (m.group(1), int(m.group(2)), int(m.group(3)), ref)
        except OSError:
            hit = None
        self._span[sample] = hit
        return hit

    def _inserted(self, after: int, k: int) -> Optional[Tuple[str, int]]:
        """The alignment column of the k-th base inserted after position
        `after` of the scale row (0 = before its first base), as ("col", ci).

        An inserted column has no position on the scale row, so unlike every
        other site it cannot come back as one: it comes back as the column
        itself."""
        if k < 1 or after < 0:
            return None
        if after == 0:
            base_col = -1
        else:
            base_col = self.col_of_pos.get(after, -1)
            if base_col < 0:
                return None
        n = 0
        for ci in range(base_col + 1, len(self.scale)):
            if self.scale[ci] != "-":
                return None
            n += 1
            if n == k:
                return "col", ci
        return None

    def site(self, site: str) -> Optional[Tuple[str, int]]:
        """A column header as (level, position on the scale row), or None.

        Two spellings: the anchored `<contig>:<position>`, which is a place on
        the anchor reference and comes back as an `nt` position of the scale
        row; and the older `nt<pos>` / `aa<k>`, already scale-row positions."""
        s = (site or "").strip()
        m = SITE_RE.match(s)
        if m:
            return m.group(1), int(m.group(2))
        i = ANCHOR_INS_RE.match(s)
        if i and self.anchor and i.group(1) == self.anchor["contig"]:
            return self._inserted(int(i.group(2)) - int(self.anchor["start"]) + 1,
                                  int(i.group(3)))
        i = SITE_INS_RE.match(s)
        if i:
            return self._inserted(int(i.group(1)), int(i.group(2)))
        r = ANCHOR_AA_RE.match(s)
        if r and self.anchor and r.group(1) == self.anchor["contig"]:
            # Residue r of the anchor's VP1: its codon is the anchor's own
            # bases 3r-2, 3r-1, 3r, wherever the alignment put them.
            k = int(r.group(2))
            return ("aa_ref", k) if k > 0 else None
        a = ANCHOR_SITE_RE.match(s)
        if a and self.anchor and a.group(1) == self.anchor["contig"]:
            pos = int(a.group(2)) - int(self.anchor["start"]) + 1
            return ("nt", pos) if pos > 0 else None
        return None

    def resolve(self, sample: str, site: str) -> Optional[Tuple[str, str]]:
        """(IGV locus, hover text) for the cell of `sample` at `site`, or None."""
        m = self.site(site)
        row = self.rows.get(sample)
        span = self.span(sample) if row else None
        if not m or not row or not span:
            return None
        level, k = m
        if level == "col":
            cols = [k]
        elif level == "nt":
            cols = [self.col_of_pos.get(k)]
        elif level == "aa_ref":
            cols = [self.col_of_pos.get(3 * k - 2), self.col_of_pos.get(3 * k - 1),
                    self.col_of_pos.get(3 * k)]
        else:
            cols = [3 * (k - 1), 3 * (k - 1) + 1, 3 * (k - 1) + 2]
        cols = [c for c in cols if c is not None and 0 <= c < len(row) and row[c] != "-"]
        if not cols:
            return None
        contig, start, end, ref = span
        first = cols[0]
        offset = sum(1 for ch in row[:first + 1] if ch != "-")   # 1-based VP1 position
        pos = start + offset - 1
        exact = (end - start + 1) == sum(1 for ch in row if ch != "-")
        if level in ("nt", "col"):
            locus = f"{contig}:{pos}"
            what = (f"VP1 base {offset} of {sample}"
                    + (", a base the anchor does not have" if level == "col" else ""))
        else:
            last = cols[-1]
            span_len = sum(1 for ch in row[first:last + 1] if ch != "-")
            locus = f"{contig}:{pos}-{pos + span_len - 1}"
            if level == "aa_ref":
                # The residue is numbered on the anchor; this cell is the
                # codon that lines up with it in THIS row, whose own residue
                # number can differ where the rows carry indels.
                what = (f"VP1 residue {k} of {self.anchor['contig']}: "
                        f"bases {offset} to {offset + span_len - 1} of {sample}")
            else:
                what = f"VP1 codon {k} of {sample}, bases {offset} to {offset + span_len - 1}"
        where = f"{locus} on its reference {ref}" if ref else f"{locus} on its reference"
        note = (f"{what}: {where}"
                + ("" if exact else " (within a few bases: the sample's VP1 length differs from the span its header gives)"))
        return locus, note

    def note(self) -> str:
        """One line for the table page saying what the site headers count.

        Anchored, the headers are real places on a real GenBank genome and the
        line says which; unanchored (a run made before anchors), `nt226` is the
        226th base of one row's VP1 and reads like a coordinate without being
        one, so the line says that outright (2026-12-23)."""
        if self.anchor:
            return (f"Site columns are places on {self.anchor['contig']} "
                    f"\u2014 {self.anchor.get('why') or 'the anchor reference'} "
                    f"\u2014 so a site can be quoted and looked up on that "
                    f"GenBank genome: a base position on the nucleotide "
                    f"tables, and <contig>:aa<residue>, a residue of VP1 on "
                    f"that genome, on the amino acid ones. A column named "
                    f"<contig>:<position>+<k> is the k-th base another row "
                    f"inserts after that position, which this genome has no "
                    f"base of its own for. Hover a "
                    f"sample's coloured cell for the same site on that "
                    f"sample's own reference, which differs for a sample on "
                    f"another lineage.")
        who = self.scale_row or "the first row"
        return (f"Site columns count along {who}'s VP1 \u2014 nt is its base "
                "(1-based, gaps removed) and aa the codon on that frame. They "
                "are not coordinates on a reference genome: the rows sit on "
                "different references. Hover a sample's coloured cell for the "
                "same site on that sample's own reference.")

    def fingerprint(self) -> str:
        """What the map depends on besides the table: the alignment file and
        every project sample's VP1 span. Folded into the preview cache key so
        a sample re-run against another reference re-renders its links."""
        h = hashlib.sha256()
        if self.anchor:
            h.update(f"anchor={self.anchor['row']}:{self.anchor['contig']}:"
                     f"{self.anchor['start']}".encode())
        try:
            st = self.aligned.stat()
            h.update(f"{st.st_size}:{st.st_mtime_ns}".encode())
        except OSError:
            pass
        for name in sorted(self.rows):
            sp = self.span(name) if (self.step1_dir / name).is_dir() else None
            if sp:
                h.update(f"{name}={sp[0]}:{sp[1]}-{sp[2]}:{sp[3]}".encode())
        return "vp1:" + h.hexdigest()[:16]


def scale_row_of(table: Path) -> str:
    """The first data row's taxon: the row whose VP1 numbers the nt headers."""
    import openpyxl
    wb = openpyxl.load_workbook(table, read_only=True)
    try:
        ws = wb.active
        for i, row in enumerate(ws.iter_rows(min_row=1, max_row=2, max_col=1, values_only=True)):
            if i == 1 and row and row[0] is not None:
                return str(row[0]).strip()
    finally:
        wb.close()
    return ""


def anchor_of(run_vp1: Path) -> Optional[Dict]:
    """The anchor fmdv_vp1_tables.py recorded for this run, or None for a run
    made before anchors existed (its headers are `nt<pos>`)."""
    try:
        summary = json.loads((run_vp1 / TABLES_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    a = summary.get("anchor") if isinstance(summary, dict) else None
    if (isinstance(a, dict) and a.get("row") and a.get("contig")
            and isinstance(a.get("start"), int)):
        return a
    return None


def for_table(table: Path, project_dir: Path) -> Optional[Vp1Sites]:
    """A site map when `table` is a VP1 tree run's SNP table, else None."""
    if not TABLE_RE.match(table.name):
        return None
    aligned = table.parent / ALIGNED
    step1 = project_dir / "step1"
    if not aligned.is_file() or not step1.is_dir():
        return None
    anchor = anchor_of(table.parent)
    try:
        scale = scale_row_of(table)
    except Exception:
        scale = ""
    if not scale and not anchor:
        return None
    return Vp1Sites(aligned, step1, scale, anchor)
