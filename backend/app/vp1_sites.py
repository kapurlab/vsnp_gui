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
import re
from pathlib import Path
from typing import Dict, Optional, Tuple

ALIGNED = "VP1_aligned.fasta"
TABLE_RE = re.compile(r"^VP1_(?:sorted|cascade)_table_(nt|aa)\.xlsx$")
HEADER_RE = re.compile(r"\bVP1\s+(\S+?):(\d+)-(\d+)\b")
SITE_RE = re.compile(r"^(nt|aa)(\d+)$")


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

    def __init__(self, aligned: Path, step1_dir: Path, scale_row: str):
        self.aligned = aligned
        self.step1_dir = step1_dir
        self.rows = _read_fasta(aligned)
        self.scale_row = scale_row
        scale = self.rows.get(scale_row, "")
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

    def resolve(self, sample: str, site: str) -> Optional[Tuple[str, str]]:
        """(IGV locus, hover text) for the cell of `sample` at `site`, or None."""
        m = SITE_RE.match(site or "")
        row = self.rows.get(sample)
        span = self.span(sample) if row else None
        if not m or not row or not span:
            return None
        level, k = m.group(1), int(m.group(2))
        if level == "nt":
            cols = [self.col_of_pos.get(k)]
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
        if level == "nt":
            locus = f"{contig}:{pos}"
            what = f"VP1 base {offset} of {sample}"
        else:
            last = cols[-1]
            span_len = sum(1 for ch in row[first:last + 1] if ch != "-")
            locus = f"{contig}:{pos}-{pos + span_len - 1}"
            what = f"VP1 codon {k} of {sample}, bases {offset} to {offset + span_len - 1}"
        where = f"{locus} on its reference {ref}" if ref else f"{locus} on its reference"
        note = (f"{what}: {where}"
                + ("" if exact else " (within a few bases: the sample's VP1 length differs from the span its header gives)"))
        return locus, note

    def note(self) -> str:
        """One line for the table page saying what the site headers count.

        A VP1 table's `nt226` is the 226th base of ONE row's VP1 — the first
        row in tree order, which is usually a library record, not a reference
        any sample's reads were mapped to. Nothing on the page said so, so the
        numbers read like genome coordinates (2026-12-23)."""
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


def for_table(table: Path, project_dir: Path) -> Optional[Vp1Sites]:
    """A site map when `table` is a VP1 tree run's SNP table, else None."""
    if not TABLE_RE.match(table.name):
        return None
    aligned = table.parent / ALIGNED
    step1 = project_dir / "step1"
    if not aligned.is_file() or not step1.is_dir():
        return None
    try:
        scale = scale_row_of(table)
    except Exception:
        return None
    if not scale:
        return None
    return Vp1Sites(aligned, step1, scale)
