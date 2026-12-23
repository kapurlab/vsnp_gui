"""xlsx → self-contained HTML page preserving vSNP3 cascade-table formatting.

Pure function: takes a `Path` to an xlsx file, returns an HTML string
ready to serve as `text/html`. Uses openpyxl (already in the vsnp3 env
as pandas' xlsx engine) — no new dependencies.

When the optional `project` argument is provided AND the rendered sheet
looks like a vSNP3 variant-alignment table (row 1 has `contig:pos`
headers, column 1 has sample names — i.e. `name-All_cascade*` and
`name-All_sorted_*` outputs, or any future table with the same shape),
variant cells (those with a colored fill) gain a hover-revealed pair of
IGV launch links: "this" (single sample) and "all" (every sample in the
table). The cell itself stays non-clickable to prevent gratuitous IGV
launches while scanning.

Preserved formatting:
  - cell fill color
  - font: bold, italic, color, size, family
  - text alignment (h + v)
  - cell borders (collapsed; single 1px outline if any side has a style)
  - merged cells (rowspan / colspan)
  - column widths
  - frozen panes (top row / left columns become `position: sticky`)
  - number formats (basic — ints, floats, percents, dates render as
    displayed value when possible; fallback to raw value)

What we don't try to preserve:
  - rich text within a single cell (the rendered text uses the cell value;
    inline color runs are lost — vSNP3 doesn't use them)
  - charts, images, conditional formatting rules (we read the *resolved*
    fill colors from openpyxl's `data_only=True` workbook load — that
    gets the cached final colors for most spreadsheets we'll see, but
    purely-rule-based conditional formatting without a cached result
    will appear plain)
  - hyperlinks (could be added; not needed for cascade tables)
"""
from __future__ import annotations

import html
import json
import os
import re
import threading
from copy import copy
from pathlib import Path
from urllib.parse import quote

import openpyxl
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter, column_index_from_string
from openpyxl.worksheet.cell_range import CellRange


_DEFAULT_FONT_SIZE = 11
_DEFAULT_FONT_COLOR = "FF000000"

# A position header in a vSNP3 table. vsnp3 builds these as
# `abs_pos = CHROM + ':' + POS` (vsnp3_group_on_defining_snps.py), so the part
# before the colon is whatever the reference FASTA calls the contig — and the
# VCF spec is the only constraint on it: no whitespace.
#
# This used to be `[A-Za-z0-9_.\-]+`, which fits a bacterial accession
# (`NC_002945.4:12345`) and NOTHING ELSE. An influenza reference names each
# segment after the isolate it came from — `A/mallard/.../2024(H5N1)_PB2:1234`
# — so not one column of an HPAI table was recognised as a locus, the sheet was
# classified "not a variant table", and the clade filter silently handed back
# the whole table. On a big one it came back as "too large to display — open
# the tree and click a branch", which is what the user had just done.
_LOCUS_RE = re.compile(r"^\S+:\d+$")
# A VP1 tree run writes its own SNP tables (VP1_cascade_table_nt.xlsx and the
# aa one): the first column is `taxon`, the second the lineage, country and
# year, and the site columns are `nt460` or `aa154`, positions in the VP1
# alignment rather than on a genome.
_VP1_SITE_RE = re.compile(r"^(?:nt|aa)\d+(?:\+\d+)?$")
# A VP1 column the run's anchor reference has a gap at: an insertion, named for
# the anchor position it follows (`AY593849:3300+2`). A site, but no place on
# the anchor, so never an IGV target and never a locus.
_VP1_INSERTION_RE = re.compile(r"^\S+:\d+\+\d+$")
# A VP1 amino-acid column: residue <n> of VP1 on the anchor reference
# (`MG983720:aa54`). A site and a place on a real genome, but a residue, so
# never an IGV locus on its own — the resolver gives the codon per row.
_VP1_AA_REF_RE = re.compile(r"^\S+:aa\d+$")


def _site_header(value) -> str | None:
    """The header of a site column, or None for any other column.

    A genome SNP table names its sites `contig:pos`; a VP1 table names them
    `nt<pos>` or `aa<pos>`. Both shapes are SNP tables for the clade filter,
    which only needs to know which columns hold calls."""
    s = str(value).strip() if value is not None else ""
    return s if s and (_LOCUS_RE.match(s) or _VP1_SITE_RE.match(s)
                       or _VP1_INSERTION_RE.match(s)
                       or _VP1_AA_REF_RE.match(s)) else None


def _igv_locus(site: str) -> str | None:
    """The site as a place IGV can go to, or None.

    Only a genome coordinate qualifies. A VP1 alignment column is a position
    in an alignment of many sequences, not on the reference any sample's reads
    were mapped to, so on its own it names no place; a site resolver
    (vp1_sites) can still map it per sample, see _cell_locus."""
    return site if site and _LOCUS_RE.match(site) else None


def _cell_locus(row_stem: str, site: str, site_resolver) -> tuple[str | None, str]:
    """(locus, extra cell attributes) for a coloured cell of `row_stem` at `site`.

    A genome site is its own locus and needs no attributes: the page's click
    handler reads the locus off the column. A site a resolver maps, such as a
    VP1 column taken back to the sample's own reference, differs from row to
    row, so the cell carries it as ``data-locus`` with the mapping as its
    hover text, and the handler prefers that to the column's entry.

    Where there is a resolver the column's own locus is NEVER used, even when
    the header looks like one. A VP1 table's headers are places on the anchor
    reference (fmdv_vp1_tables.choose_anchor), and a row mapped to another
    lineage reference does not sit at that place: falling back to the column
    would hand IGV a confident, wrong coordinate on the wrong genome. No
    resolver (every vSNP3 table) keeps the column locus, unchanged."""
    if not site_resolver:
        return _igv_locus(site), ""
    hit = site_resolver(row_stem, site)
    if not hit:
        return None, ""
    locus, note = hit
    return locus, (f' data-locus="{html.escape(locus, quote=True)}"'
                   f' title="{html.escape(note, quote=True)}"')

# --- Very large sheets -------------------------------------------------------
#
# vSNP3 cascade tables on a big group are enormous: a real one here is 1,047
# samples x 10,001 positions = 10.4 MILLION populated cells in a 35 MB file.
# openpyxl's normal (read_write) load builds a full object graph with per-cell
# style objects, which for that file took 47 seconds and 3.6 GB of RAM before a
# single row was rendered — on a memory-capped HPC session that is the
# "Internal Server Error after ten minutes" users were hitting.
#
# Above STREAM_ABOVE_CELLS we switch to openpyxl's read-only streaming mode
# (the same file opens in 0.09 s), and we render a bounded window of the sheet.
# The window is not a preference — no browser can lay out ten million table
# cells, and each variant cell additionally carries an IGV launch anchor of
# ~450 bytes, so the full grid would be a multi-gigabyte page. The page says
# plainly how much it is showing and links the xlsx for the rest.
# The streaming renderer now reproduces the full renderer's output exactly on
# these files (same colours, same IGV links — verified cell-for-cell), so the
# threshold is set low: the full path's only remaining advantages are merged
# cells and CF rules that reference other cells, neither of which vSNP3 emits,
# and it is the path with no size bound at all.
STREAM_ABOVE_CELLS = 20_000
# The window held on the server. Cells are cheap enough now (~25 bytes, see the
# style palette and delegated IGV handler) that a 1,000 x 1,000 window is a
# ~25 MB document — held server-side and streamed to the page in row and
# column batches, never sent in one piece.
DEFAULT_MAX_CELLS = 1_000_000
DEFAULT_MAX_ROWS = 1_000
# Rows in the first response. The rest arrive as the user scrolls.
DEFAULT_INITIAL_ROWS = 200
# …and columns in the first response: as many leading columns as keep the
# inlined cells near INITIAL_CELLS, within [MIN_INITIAL_COLS, MAX_INITIAL_COLS];
# the rest arrive as the user scrolls right (see initial_cols_for). A cascade
# table is wide, not tall — 72 samples by 10,001 positions on a real run — and
# inlining every column cost the browser about 20 s of parsing and layout
# (720,000 cells, 1.45 M DOM nodes) for a page the server had answered in
# 0.1 s. The same table in a 400-column window opens in about a second, and the
# positions off to the right come as they are scrolled to.
INITIAL_CELLS = 40_000
MIN_INITIAL_COLS = 60
MAX_INITIAL_COLS = 400
# …and a cap on the RENDERED BYTES, which is what actually decides whether a
# page opens and how much disk a cached preview costs. A cell budget alone
# bounds neither: bytes per cell range from ~30 (a plain cell) to ~450 (a
# variant cell carrying an IGV launch anchor), so a 480 KB sheet of mostly
# variant cells rendered to 48 MB while a 35 MB sheet rendered to 1.4 MB.
DEFAULT_MAX_TABLE_BYTES = 64 * 1024 * 1024
# The largest sheet that is shown AT ALL.
#
# Above this the preview does not render a slice of the table — it says the table
# is too large and offers the two routes that work (the file in a spreadsheet
# application, or the group's tree with a clade selected). Showing the leading
# corner of a SNP table behind a "showing the first ..." banner produces
# something that reads as complete and is not: a table missing 90% of its
# positions, unannounced in every way that matters to the person reading the
# calls. A slow answer is recoverable; a plausible wrong one is not.
#
# Measured here (2026-08-13): ~34 bytes of HTML per rendered cell, so a
# 1,000,000-cell sheet is a ~34 MB document — the outer edge of what is worth
# handing a browser, and about 10% of the 2,316 real tables on this machine are
# above it. Note this is a CELL budget with no row cap: a tall narrow sheet
# (5,000 x 12) is not "too large" and renders in full.
FULL_VIEW_MAX_CELLS = 1_000_000
# Clade-filtered previews (render_filtered_window) must see every column of a
# kept row before they can decide which SNP columns the clade actually uses,
# so kept rows are buffered at full sheet width during the single streaming
# pass. This caps that buffer: above it (selection rows x total columns) the
# per-column SNP filter is skipped and only rows are filtered — a selection
# that big is the too-big table again, and buffering it would recreate the
# memory blow-up the streaming renderer exists to avoid. 2M cells of small
# fragment strings is roughly 150-200 MB transient, measured tolerable here.
FILTER_BUFFER_MAX_CELLS = 2_000_000
_NON_SAMPLE_LABELS = {
    "root", "mq", "annotation", "position not annotated",
    # vsnp3 names the annotation row "no annotations" when the group has no GBK
    # (vsnp3_fasta_to_snps_table.py). Without this it was read as a SAMPLE:
    # dropped from every filtered view — losing the gene / amino-acid annotation
    # for the very positions being inspected — and counted in the denominator.
    "no annotations",
    "n:p207l, orf1ab",  # vSNP3 sometimes carries annotation hints into col 1; skip
}


class FilterMatchError(ValueError):
    """A clade selection matched no sample row of the table at all.

    Raised instead of rendering a table of nothing-but-header-rows: when the
    tree tips and the table labels disagree this loudly, the user needs the
    message, not an empty grid."""


def _json_for_script(value) -> str:
    """json.dumps, safe to embed inside a <script> element."""
    return (json.dumps(value)
            .replace("</", "<\\/")
            .replace("<!--", "<\\u0021--")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"))


def _strip_vcf_suffix(s: str) -> str:
    """Reduce a variant-table sample label to the stem used by Step 1.

    vSNP3 variant-alignment tables put names like
    `hCoV-19-deer-USA-IA-201788-2020-EPI_zc.vcf` in column 1. Step 1 sample
    directories are named after the bare stem.

    An ONT sample's VCF is `<sample>_nanopore_zc.vcf`: vsnp3 adds the
    `_nanopore` itself, and the Step 1 folder is still `<sample>`. Left in
    place, the label matched the VCF database entry of the same spelling
    before it ever reached the folder with the BAM, and every cell of the row
    was drawn as calls-only.
    """
    out = s.strip()
    for suffix in (".vcf.gz", ".vcf", "_zc", "_nanopore"):
        if out.lower().endswith(suffix):
            out = out[: -len(suffix)]
    return out


class LazyStems:
    """Sample stems confirmed one at a time, on first ask.

    The renderers need two things from the set of samples that can open in
    IGV: every name it might hold, to test a row label against, and whether a
    name a rule matched really is in it. Building the real set meant looking
    inside every sample folder of the project — 24,000 folder reads per table
    on the largest, before a cell was rendered, and again for every scroll
    batch and every cache hit — when only a table's own rows are ever asked
    about.

    So the candidates come from one listing and each is confirmed only when a
    rule reaches it: iterating yields the candidates, ``in`` confirms one,
    asking the filesystem once and remembering the answer. A name that is not
    a candidate is refused without a lookup. Every rule that iterates a set of
    stems confirms the names it would pick, which for a plain set is the
    membership it always had.
    """

    def __init__(self, candidates, confirm):
        self._candidates = set(candidates)
        self._confirm = confirm
        self._known: dict = {}

    def __iter__(self):
        return iter(self._candidates)

    def __len__(self) -> int:
        return len(self._candidates)

    def __contains__(self, name) -> bool:
        if name not in self._candidates:
            return False
        hit = self._known.get(name)
        if hit is None:
            hit = bool(self._confirm(name))
            self._known[name] = hit
        return hit


def _union_stems(*stem_sets):
    """The known on-disk stems, unioned ONCE per render rather than per row.

    `_canonical_stem` accepts several sets and unions them itself, which is a
    full copy of every known sample name for every label it is asked about. On
    a 40,000-sample database that is 40,000 set inserts per table row —
    measured at ~0.5 ms a row, so a 2,000-row table spent a second building
    the same set two thousand times before comparing anything. The renderers
    now build it once and pass the result.

    The single-set case is returned as-is, not copied: callers only read it.
    A union that includes a LazyStems stays lazy: its candidates are pooled,
    and a name is confirmed by whichever set holds it.
    """
    non_empty = [s for s in stem_sets if s]
    if not non_empty:
        return set()
    if len(non_empty) == 1:
        return non_empty[0]
    if any(isinstance(s, LazyStems) for s in non_empty):
        pooled: set = set()
        for s in non_empty:
            pooled |= set(s)
        return LazyStems(pooled, lambda name: any(name in s for s in non_empty))
    out: set = set()
    for s in non_empty:
        out |= s
    return out


def _canonical_stem(label: str, *stem_sets, aliases=None) -> str:
    """Map a variant-table label back to the bare sample stem used on disk.

    vSNP3 step2 relabels samples with descriptive metadata
    (`ERR930304_Sterne_A_Br_75_..._Denmark`), while step1 dirs and
    `vcf_database/` files are named after the bare id (`ERR930304`). Imported
    projects therefore show long labels in the cascade table that never match
    the on-disk stems — blanking "this" and tripping a false "no Step 1
    outputs". Resolve the label to the longest known stem ``S`` such that
    ``label == S`` or ``label`` starts with ``S + "_"``; fall back to the label
    unchanged when nothing matches (or when no stem sets were supplied).

    Underscores and dashes are treated as the same character in the LAST
    resort, and that clause is the difference between influenza tables having
    IGV links and not having them. Step 1 deliberately dashes a sample prefix
    when it stages reads (`_sanitized_sample_and_name`) — without that, vSNP3
    splits the sample name at the first underscore and silently merges every
    `Mg_280`, `Mg_281`, … into one sample called `Mg`. So a specimen submitted
    as `26G02488-004_DUCK_2026-02-11_Elkhart-20-p11_IN` is on disk as
    `26G02488-004-DUCK-2026-02-11-Elkhart-20-p11-IN`, all dashes, while a table
    or tree label that came from anywhere else — an imported VCF, an older
    run — still carries the underscores. Neither the equality test nor the
    prefix test can bridge that, so the label resolved to itself, matched no
    BAM and no VCF, and every cell in the row was rendered unclickable with no
    hover and no explanation.

    M. bovis and Brucella sample names (`SRR33643035`, `19-1234`) contain no
    underscores at all, so the dashing is a no-op and label == folder. That,
    and not the multi-segment reference, is why those tables always worked.

    The normalised comparison is tried only after the exact and prefix rules
    have both failed, so it can never change an answer that was already
    right. It also cannot alias two genuinely distinct samples: a pair
    differing only in `_` versus `-` cannot both exist as Step 1 samples,
    because staging would have collapsed them to the same folder.

    ``aliases`` (a name_aliases.NameAliases) short-circuits all of it. Every
    rule below works on the two strings alone, so all of them fail the moment
    the reference's metadata REPLACES a sample's id rather than decorating it
    — `EPI-ISL-19152935` reported as `GISAID-19152935_FAV-0863-5_…`. No
    inspection of those two names can connect them; the metadata workbook
    vSNP3 renamed from can, and does, in one dict lookup. Consulted first
    because it is the authority and the heuristics are approximations of it,
    and because a hit here skips the scans below — on a table whose samples
    are all in the metadata this is the difference between a lookup per row
    and a pass over every known sample per row."""
    known = _union_stems(*stem_sets)
    if not known or label in known:
        return label
    if aliases:
        original = aliases.original_of(label)
        if original:
            if original in known:
                return original
            # The stored name may itself be spelled differently on disk —
            # Step 1 stages with a dashed prefix and adds lane suffixes — so
            # resolve the metadata's answer the ordinary way rather than
            # discarding it. No aliases on the way in: one hop, cannot loop.
            via = _canonical_stem(original, known)
            if via in known:
                return via
            # ...including the case the rules above skip: the metadata names
            # the bare id (`24-029315-007`) and the folder extends it
            # (`24-029315-007-original`). Safe to try here where it is not in
            # general, because the metadata has already told us WHICH sample
            # this row is; all that is left is how Step 1 spelled it.
            extended = _unique_extension(original, known)
            if extended:
                return extended
    # Each rule tests the strings first and confirms a stem only when it
    # would win (`s in known`): on a LazyStems that is the one lookup that
    # touches the filesystem, so it is made for the handful of names a label
    # resembles rather than for every sample in the project.
    best: str | None = None
    for s in known:
        if label.startswith(s + "_") and (best is None or len(s) > len(best)):
            if s in known:
                best = s
    if best is not None:
        return best
    flat = _flatten_sep(label)
    for s in known:
        fs = _flatten_sep(s)
        if flat == fs or flat.startswith(fs + "-"):
            if (best is None or len(s) > len(best)) and s in known:
                best = s
    if best is not None:
        return best

    # Last rule, and the reverse of every rule above: the on-disk name EXTENDS
    # the label's leading id rather than being extended by it.
    #
    # Step 2 relabels a sample with metadata after its id
    # (`24-029315-007_GWTE_2024-09-26_AH0238161_AK`) while Step 1 staged it
    # under a name carrying a suffix of its own
    # (`24-029315-007-original`). Neither string is a prefix of the other, so
    # nothing above can match them, and every row of such a table rendered
    # unclickable — no link, no hover, and no banner either, because nothing
    # resolved far enough to be called ambiguous. Measured on a real HPAI
    # cascade table: 0 of 8 sample rows matched.
    #
    # A separator after the id is required, so `24-029315-007` cannot claim
    # `24-029315-0071-original`. More than one candidate means the id does not
    # identify a sample, and no link is better than the wrong one.
    head = label.split("_", 1)[0]
    if head and head != label:
        extended = _unique_extension(head, known)
        if extended:
            return extended
    return label


def _unique_extension(head: str, known) -> str | None:
    """The one known stem that `head` names, when the stem EXTENDS it.

    A separator after the id is required, so `24-029315-007` cannot claim
    `24-029315-0071-original`. More than one candidate means the id does not
    identify a sample, and no link is better than the wrong one.
    """
    cands = [s for s in known
             if (s == head or s.startswith(head + "-") or s.startswith(head + "_"))
             and s in known]
    return cands[0] if len(cands) == 1 else None


def _flatten_sep(s: str) -> str:
    """Underscores and dashes as one character, for stem comparison only."""
    return s.replace("_", "-")


def _selection_key(label: str, *stem_sets, aliases=None) -> str:
    """Normalise a tree tip / table row label for clade-selection matching.

    Tree tips and table rows both come out of the same vSNP3 step 2 run, but
    they are not always spelled identically: either side may carry a
    `_zc.vcf` suffix, and either side may be decorated with metadata
    (`DRR184883_Vietnam_Asia_L4`) — the GUI's re-labeled trees decorate from
    a different source than vsnp3 decorates its tables. Reducing both sides
    to the canonical on-disk stem (when the stem is known from step1 BAMs or
    the imported VCF database) makes differently-decorated spellings of the
    same sample compare equal; unknown stems fall back to the suffix-stripped
    label itself."""
    stem = _strip_vcf_suffix(str(label).strip())
    return _canonical_stem(stem, *stem_sets, aliases=aliases)


def fits_full_view(total_rows: int, total_cols: int,
                   max_cells: int = FULL_VIEW_MAX_CELLS) -> bool:
    """Can this sheet be shown in its entirety?

    Answered from the declared dimensions alone, so the caller can decide
    before paying to open anything — on the 35 MB cascade table the verdict
    costs 0.13 s where rendering the old truncated window cost 42.

    A zero/unknown extent returns False: nothing is claimed to fit on the
    strength of an extent that could not be read.
    """
    if total_rows < 1 or total_cols < 1:
        return False
    return total_rows * total_cols <= max_cells


def too_large_page(filename: str, total_rows: int, total_cols: int,
                   tree_url: str | None = None, tree_name: str | None = None,
                   clade_samples: int | None = None,
                   download_url: str | None = None,
                   clade_positions: int | None = None,
                   filter_ignored: str | None = None) -> str:
    """The page shown instead of a table that cannot be shown in full.

    Two routes, because both are real: the file itself in a spreadsheet
    application, and the group's tree with one clade selected (which is what
    makes a table this size legible in the browser at all).

    ``clade_samples`` set means this was ALREADY filtered to a clade and is
    still too large — the advice becomes "select a smaller clade", not "select
    a clade".

    ``filter_ignored`` set means a clade WAS selected and the filter could not
    be applied to this sheet at all. The tree route is then removed rather than
    reworded: it is the page's job not to send someone back to do the thing
    they have just done. That loop is exactly what an unrecognised position
    header produced — click a branch, get "open the tree and click a branch".
    """
    cells = total_rows * total_cols
    positions = max(0, total_cols - 1)      # column 1 holds the sample names
    if cells >= 1_000_000:
        size_words = f"{cells / 1_000_000:.1f} million cells"
    else:
        size_words = f"{cells:,} cells"

    if filter_ignored:
        heading = "This table is too large to display"
        lede = (
            f"<strong>{total_rows:,} rows × {total_cols:,} columns</strong> — "
            f"{size_words}, more than a browser can lay out. A clade was selected, "
            f"but the filter could not be applied to this sheet: "
            f"{html.escape(filter_ignored)}. What you are being told the size of is "
            "therefore the whole table, not your clade."
        )
        tree_lead = "Selecting a clade cannot narrow this sheet"
        tree_body = (
            "The clade filter works by keeping only the position columns a clade "
            "uses, and this sheet has none it can recognise. Open the file in a "
            "spreadsheet application instead."
        )
    elif clade_samples is not None:
        # The clade's OWN matching positions when the filter got far enough to
        # count them; the sheet's position count otherwise (which is the case
        # where the selection was too large to filter by position at all).
        shown_positions = clade_positions if clade_positions else positions
        cells = max(1, clade_samples) * max(1, shown_positions)
        size_words = (f"{cells / 1_000_000:.1f} million cells" if cells >= 1_000_000
                      else f"{cells:,} cells")
        heading = "This clade is still too large to display"
        lede = (
            f"The selected clade has <strong>{clade_samples:,} samples</strong> across "
            f"<strong>{shown_positions:,} positions</strong> — {size_words} once laid "
            "out, more than a browser can render."
        )
        tree_lead = "Select a smaller clade"
        tree_body = (
            "Go back to the tree and click a branch further out. A clade of a few "
            "dozen samples typically opens in under a second, showing only the "
            "positions where those samples differ."
        )
    else:
        heading = "This table is too large to display"
        lede = (
            f"<strong>{total_rows:,} rows × {total_cols:,} columns</strong> — "
            f"{size_words}, and {cells:,} exactly. A browser cannot lay out a table "
            "of that size, and showing only its first corner would read as the whole "
            "table while leaving most of the positions out of view."
        )
        tree_lead = "View one clade at a time"
        tree_body = (
            "Open the group's tree and click a branch. The table then opens showing "
            "only that clade's samples and only the positions where they differ — "
            "which is usually the comparison you were after."
        )

    dl = html.escape(download_url or "?download=1", quote=True)
    tree_block = ""
    if filter_ignored:
        # No "Open the tree" button: the tree is where this request came from.
        tree_block = ""
    elif tree_url:
        tree_block = (
            f'<a class="tl-btn" href="{html.escape(tree_url, quote=True)}" '
            f'target="_blank" rel="noopener">Open the tree</a>'
            + (f'<div class="tl-note">{html.escape(tree_name)}</div>' if tree_name else "")
        )
    else:
        tree_block = ('<div class="tl-note">The group\'s tree files (<code>.tre</code>) '
                      'are listed beside this table in Step 2 Results.</div>')

    return _TOO_LARGE_TEMPLATE.format(
        title=html.escape(filename),
        filename=html.escape(filename),
        heading=html.escape(heading),
        lede=lede,
        dims=f"{total_rows:,} × {total_cols:,}",
        download_url=dl,
        tree_lead=html.escape(tree_lead),
        tree_body=html.escape(tree_body),
        tree_block=tree_block,
    )


def window_is_partial(window: dict) -> bool:
    """Does this rendered window show less than it set out to show?

    For a clade-filtered window, showing fewer rows than the sheet has is the
    whole point — so what counts as partial there is the filter having had to
    give something up: columns or rows dropped for budget, or the per-position
    filter skipped entirely because the selection was too large to buffer.

    Callers use this to replace a partial table with the too-large page, so it
    has to be evaluated on cached windows too, not just freshly rendered ones.
    """
    filt = window.get("filter")
    if filt and not filt.get("ignored"):
        return bool(filt.get("truncated_cols") or filt.get("truncated_rows")
                    or not filt.get("column_filter"))
    return (window["shown_rows"] < window["total_rows"]
            or window["shown_cols"] < window["total_cols"])


def message_page(heading: str, body: str, filename: str = "",
                 back_hint: str = "") -> str:
    """A plain, styled page for a preview that cannot be produced.

    These endpoints are opened as PAGES — a user clicks a button and a tab
    navigates to them — so an error has to arrive as something a person can
    read. FastAPI's default handler answers HTTPException with JSON, which in a
    fresh tab is a line of raw `{"detail": …}` on white with no way back; the
    two cases that reach it (an expired clade selection, and a selection that
    matches no row in this table) are precisely the ones needing an explanation.
    """
    return _MESSAGE_TEMPLATE.format(
        title=html.escape(filename or heading),
        bar=(f'<div class="tl-bar">{html.escape(filename)}</div>' if filename else ""),
        heading=html.escape(heading),
        body=html.escape(body),
        hint=(f'<div class="tl-note">{html.escape(back_hint)}</div>'
              if back_hint else ""),
    )


_EXTENT_MEMO: dict = {}          # path -> ((size, mtime_ns), (rows, cols))
_EXTENT_MEMO_MAX = 4096
_EXTENT_LOCK = threading.Lock()


def sheet_extent(xlsx_path: Path) -> tuple[int, int]:
    """(rows, cols) of the active sheet, without loading its cells.

    Read-only mode reads only the sheet's declared dimension, so this is
    cheap even on a 35 MB workbook — it is what lets the caller decide between
    the full-fidelity and streaming renderers before paying for either. Cheap
    is still a zip open and an XML parse (about 60 ms a table), and the tree
    viewer asks it of every table beside a tree each time the tree opens —
    0.4 s on a group with nine tables — so the answer is kept per file
    identity: one stat says whether it still stands.
    """
    try:
        st = os.stat(xlsx_path)
        sig = (st.st_size, st.st_mtime_ns)
    except OSError:
        sig = None
    key = str(xlsx_path)
    if sig is not None:
        with _EXTENT_LOCK:
            hit = _EXTENT_MEMO.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
    wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        ws = wb.active
        extent = (int(ws.max_row or 0), int(ws.max_column or 0))
    finally:
        wb.close()
    if sig is not None:
        with _EXTENT_LOCK:
            if len(_EXTENT_MEMO) >= _EXTENT_MEMO_MAX:
                for stale in list(_EXTENT_MEMO)[: _EXTENT_MEMO_MAX // 4]:
                    _EXTENT_MEMO.pop(stale, None)
            _EXTENT_MEMO[key] = (sig, extent)
    return extent


def _sheet_layout(xlsx_path: Path) -> dict:
    """Column widths and frozen panes, straight from the sheet XML.

    Read-only worksheets expose neither `column_dimensions` nor
    `freeze_panes`, but both live in the sheet XML's header — before
    `<sheetData>` — so they can be read from the first few KB of the entry
    without touching the millions of cells that follow. Returns
    {"widths": {col_index: width_units}, "default_width": float|None,
     "freeze_row": int, "freeze_col": int}; empty/zero values on any problem,
    since layout is cosmetic and must never break a preview.
    """
    out = {"widths": {}, "default_width": None, "freeze_row": 0, "freeze_col": 0}
    try:
        import zipfile
        from xml.etree import ElementTree as ET

        with zipfile.ZipFile(xlsx_path) as zf:
            name = next((n for n in zf.namelist()
                         if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
                        None)
            if not name:
                return out
            with zf.open(name) as fh:
                for event, el in ET.iterparse(fh, events=("start", "end")):
                    tag = el.tag.split("}")[-1]
                    if event == "start" and tag == "sheetData":
                        break                      # everything we want precedes the cells
                    if event != "end":
                        continue
                    if tag == "sheetFormatPr":
                        w = el.get("defaultColWidth")
                        if w:
                            out["default_width"] = float(w)
                    elif tag == "col":
                        w = el.get("width")
                        if w:
                            lo = int(el.get("min", 1))
                            hi = int(el.get("max", lo))
                            # Guard against the "col span to 16384" idiom that
                            # would otherwise build a dict of every column.
                            for ci in range(lo, min(hi, lo + 20_000) + 1):
                                out["widths"][ci] = float(w)
                    elif tag == "pane":
                        out["freeze_row"] = int(float(el.get("ySplit") or 0))
                        out["freeze_col"] = int(float(el.get("xSplit") or 0))
                    el.clear()
    except Exception:
        return {"widths": {}, "default_width": None, "freeze_row": 0, "freeze_col": 0}
    return out


class _XmlCfRule:
    """A conditional-formatting rule parsed straight from the sheet XML.

    Deliberately not an openpyxl Rule: it only carries the attributes
    _cf_rule_matches() reads, so the streaming renderer can evaluate rules
    without the full (read-write) workbook load that exposes them normally.
    """
    __slots__ = ("type", "operator", "text", "formula", "dxfId", "priority")

    def __init__(self, el):
        self.type = el.get("type")
        self.operator = el.get("operator")
        self.text = el.get("text")
        try:
            self.dxfId = int(el.get("dxfId")) if el.get("dxfId") is not None else None
        except ValueError:
            self.dxfId = None
        try:
            self.priority = int(el.get("priority") or 0)
        except ValueError:
            self.priority = 0
        self.formula = [
            (child.text or "") for child in el
            if child.tag.split("}")[-1] == "formula"
        ]


class _NoRefSheet:
    """Stand-in worksheet for CF evaluation while streaming.

    _resolve_cf_value() falls back to reading another cell for rules whose
    comparison value is a cell reference. Read-only sheets have no random
    access, so those rules simply don't resolve here.
    """
    def cell(self, *_args, **_kwargs):
        raise LookupError("no random access while streaming")


class _ValueCell:
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


class _CapturedRowsSheet:
    """A worksheet shim that answers cell refs from rows captured in passing.

    The colour-deciding rule in a real vSNP3 table is `cellIs equal B$2` —
    "this call matches the reference row" — an ANCHOR-ROW reference, not a
    literal. A read-only pass cannot look back at row 2 on demand, but it
    doesn't have to: row 2 streams past before any row whose rule needs it,
    so the renderer hands the rows that CF formulas name (by absolute row)
    to this shim as they go by. Refs into rows that were not captured raise,
    which _resolve_cf_value already treats as "rule doesn't resolve" — the
    behaviour all streamed CF evaluation had before this shim existed.
    """
    def __init__(self):
        self._rows: dict[int, dict[int, object]] = {}

    def capture(self, row_idx: int, row) -> None:
        vals: dict[int, object] = {}
        for col_idx, cell in enumerate(row, start=1):
            v = getattr(cell, "value", None)
            if v is not None:
                vals[col_idx] = v
        self._rows[row_idx] = vals

    def cell(self, row: int, column: int):
        vals = self._rows.get(row)
        if vals is None:
            raise LookupError("row not captured while streaming")
        return _ValueCell(vals.get(column))


def _cf_absolute_ref_rows(cf_ranges: list) -> set[int]:
    """Row numbers that CF formulas pin with an absolute row (e.g. B$2).

    These are the rows worth capturing during a streaming pass; relative-row
    references can point anywhere and stay unresolvable, as before."""
    rows: set[int] = set()
    for _cr, rules in cf_ranges:
        for rule in rules:
            if rule.type != "cellIs" or not rule.formula:
                continue
            parsed = _parse_single_ref(str(rule.formula[0]).strip())
            if parsed is None:
                continue
            _col_abs, _col_letter, row_abs, row_num = parsed
            if row_abs and row_num >= 1:
                rows.add(row_num)
    return rows


def _cf_from_sheet_xml(xlsx_path: Path) -> list[tuple[object, list]]:
    """Conditional-formatting ranges + rules, read from the sheet XML.

    This exists because EVERY colour in a vSNP3 SNP table comes from
    conditional formatting — the cells carry no direct fill at all — and
    openpyxl's read-only worksheets do not expose `conditional_formatting`.
    Without this the streaming renderer produced a perfectly laid out,
    completely colourless table, and no IGV links (which are gated on a cell
    having a background).

    In the OOXML schema `conditionalFormatting` elements follow `sheetData`,
    so they sit near the END of the sheet part. The stream is decompressed
    once, keeping only a rolling tail, and the blocks are parsed out of that —
    no cell objects are built.

    Returns [(CellRange, [rules]), ...]; empty on any problem, because a
    preview without colour is bad but a preview that raises is worse.
    """
    TAIL = 8 * 1024 * 1024
    try:
        import zipfile
        from xml.etree import ElementTree as ET

        with zipfile.ZipFile(xlsx_path) as zf:
            name = next((n for n in zf.namelist()
                         if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
                        None)
            if not name:
                return []
            tail = b""
            with zf.open(name) as fh:
                while True:
                    chunk = fh.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    tail = (tail + chunk)[-TAIL:]
        text = tail.decode("utf-8", errors="replace")
        out: list[tuple[object, list]] = []
        for m in re.finditer(r"<conditionalFormatting\b.*?</conditionalFormatting>",
                             text, re.S):
            block = m.group(0)
            try:
                el = ET.fromstring(block)
            except ET.ParseError:
                continue
            sqref = el.get("sqref") or ""
            rules = [_XmlCfRule(child) for child in el
                     if child.tag.split("}")[-1] == "cfRule"]
            if not rules:
                continue
            for part in str(sqref).split():
                try:
                    out.append((CellRange(part), rules))
                except Exception:
                    continue
        return out
    except Exception:
        return []


def _detect_variant_table(ws) -> dict | None:
    """Return variant-alignment-table metadata if `ws` matches the shape.

    Matches vSNP3 `name-All_cascade*_table-*.xlsx` and
    `name-All_sorted_table-*.xlsx` outputs (and any future table with the
    same shape — detection is pattern-based, not filename-based).

    Heuristic: row 1 has ≥2 cells matching `<contig>:<pos>`, and column 1
    (rows 2+) has sample-like labels. Returns:

        {
          "positions": {col_idx: "contig:pos", ...},
          "samples":   {row_idx: sample_stem, ...},  # in row order
        }

    or None when the sheet doesn't look like a variant-alignment table — in which
    case the renderer skips the IGV-link injection entirely.
    """
    if ws.max_row < 2 or ws.max_column < 2:
        return None
    positions: dict[int, str] = {}
    for cell in ws[1]:
        v = cell.value
        if v is None:
            continue
        site = _site_header(v)
        if site:
            positions[cell.column] = site
    if len(positions) < 2:
        return None
    samples: dict[int, str] = {}
    for row_idx in range(2, ws.max_row + 1):
        v = ws.cell(row=row_idx, column=1).value
        if v is None:
            continue
        raw = str(v).strip()
        if not raw or raw.lower() in _NON_SAMPLE_LABELS:
            continue
        stem = _strip_vcf_suffix(raw)
        if not stem:
            continue
        samples[row_idx] = stem
    if not samples:
        return None
    return {"positions": positions, "samples": samples}


def _igv_cell_html(
    value: str,
    project: str,
    this_stem: str,
    locus: str,
    this_loadable: bool = True,
    this_calls_only: bool = False,
    note: str = "",
) -> str:
    """Wrap a variant cell's value in a full-cell IGV-launch anchor.

    ``note``, when given, is the hover text instead of the plain "Open … at
    locus": a VP1 table cell says which VP1 base of the sample the locus is.

    The whole cell is clickable — clicking anywhere in a colored variant
    cell opens the row's sample in IGV at this locus. (Previously a small
    "↗ this" text link in the corner was the only target; selecting the
    SNP cell itself is more direct.) The anchor fills the cell via
    ``display:block`` and inherits the cell's color/alignment so the
    nucleotide letter still reads normally.

    Same additive single-window behavior as before: the anchor uses
    ``target="vsnp_igv"`` (a named window) and an onclick that posts to the
    existing IGV tab when one is open, so variant-after-variant clicks build
    up the cohort in one IGV view rather than spawning N tabs. Modifier-click
    (cmd / ctrl / shift / middle button) bypasses the handler so users can
    still force a fresh tab.

    The URL is constructed relative to the current preview path so it
    survives the OOD proxy prefix: the preview is served at
    ``/api/projects/{p}/preview-xlsx``, so ``../../../`` climbs back out
    to the SPA root regardless of the OOD rnode prefix in front of it
    (``/rnode/host/port/api/projects/p/...``).

    ``this_loadable``: false only when the sample has NEITHER a BAM nor an
    imported VCF — the cell renders plain (not clickable) with an
    explanatory tooltip, since clicking would land in an empty IGV.
    ``this_calls_only``: true when the sample has an imported VCF but no
    BAM; the cell stays clickable (calls-only IGV anchored to the project
    reference) and is italicized with a tooltip noting the limitation.
    """
    if not this_loadable:
        return (
            '<span class="xlsx-igv-disabled" '
            f'title="No data for {html.escape(this_stem)} — neither Step 1 BAM '
            f'nor imported VCF in step2/vcf_database/.">{value}</span>'
        )
    enc_proj = quote(project, safe="")
    enc_locus = quote(locus, safe="")
    onclick = (
        "if(event.metaKey||event.ctrlKey||event.shiftKey||event.button===1)return true;"
        "window.__vsnpLaunchIgv(this.href);return false;"
    )
    this_track = f"{enc_proj}:{quote(this_stem, safe='')}"
    this_href = f"../../../?view=igv&tracks={this_track}&locus={enc_locus}"
    if this_calls_only:
        cls = "xlsx-igv-cell xlsx-igv-calls-only"
        title = (
            f"Open {html.escape(this_stem)} in IGV at {html.escape(locus)} "
            "(calls only — imported VCF, no BAM to load)"
        )
    else:
        cls = "xlsx-igv-cell"
        title = f"Open {html.escape(this_stem)} in IGV at {html.escape(locus)}"
    if note:
        title = html.escape(note, quote=True)
    return (
        f'<a class="{cls}" href="{html.escape(this_href, quote=True)}" '
        f'target="vsnp_igv" rel="noopener" onclick="{onclick}" '
        f'title="{title}">{value}</a>'
    )


def _rgb_hex(color) -> str | None:
    """Extract a `#rrggbb` string from openpyxl Color, or None if absent/transparent."""
    if color is None:
        return None
    rgb = getattr(color, "rgb", None)
    if not rgb or not isinstance(rgb, str):
        return None
    # ARGB form like 'FFRRGGBB' → take last 6 chars
    if len(rgb) == 8:
        if rgb[:2] == "00":  # fully transparent
            return None
        return f"#{rgb[-6:].lower()}"
    if len(rgb) == 6:
        return f"#{rgb.lower()}"
    return None


def _cell_rotation_class(cell) -> str:
    """Map openpyxl's text_rotation (Excel encoding) to one of our CSS classes.

    Excel OOXML stores rotation as:
      - 0          → horizontal
      - 1..90      → that many degrees counter-clockwise from horizontal
                     (90 = reads bottom-to-top)
      - 91..180    → (rotation - 90) degrees clockwise from horizontal
                     (180 = reads top-to-bottom)
      - 255        → vertically stacked characters
    vSNP3 cascade tables use 90 on the variant-position header row and 180
    on the annotation row. We map both to vertical writing-mode + transform
    so the cell becomes a narrow tall column.
    """
    rot = (cell.alignment.text_rotation or 0) if cell.alignment else 0
    if rot == 0:
        return ""
    if 1 <= rot <= 90:
        return "xlsx-rot-up"
    if 91 <= rot <= 180:
        return "xlsx-rot-down"
    if rot == 255:
        return "xlsx-rot-stacked"
    return ""


def _cell_inline_style(cell) -> str:
    parts: list[str] = []

    # Fill (background)
    fill = cell.fill
    if fill and getattr(fill, "patternType", None) in ("solid", "darkVertical", "darkHorizontal"):
        bg = _rgb_hex(fill.fgColor)
        if bg:
            parts.append(f"background-color: {bg}")

    # Font
    font = cell.font
    if font:
        if font.bold:
            parts.append("font-weight: 600")
        if font.italic:
            parts.append("font-style: italic")
        fc = _rgb_hex(font.color)
        if fc and fc != "#000000":
            parts.append(f"color: {fc}")
        if font.size and font.size != _DEFAULT_FONT_SIZE:
            parts.append(f"font-size: {float(font.size):.1f}px")
        if font.name and font.name not in ("Calibri", "Arial"):
            # A font name is attacker-controlled: it comes out of the workbook,
            # and workbooks arrive from imports and from shared projects. This
            # one string is interpolated BOTH into a style="..." attribute and
            # into a <style> block, so a name containing a quote or "</style>"
            # broke out of the page in two different ways. Sanitizing at the
            # source fixes both. Real font names are words, digits and spaces;
            # anything else is dropped rather than escaped, because a font-family
            # value has no legitimate use for punctuation here.
            safe_font = re.sub(r"[^A-Za-z0-9 _-]", "", font.name).strip()[:64]
            if safe_font:
                parts.append(f"font-family: '{safe_font}', sans-serif")

    # Alignment
    align = cell.alignment
    if align:
        if align.horizontal:
            parts.append(f"text-align: {align.horizontal}")
        if align.vertical:
            vmap = {"center": "middle", "top": "top", "bottom": "bottom"}
            parts.append(f"vertical-align: {vmap.get(align.vertical, align.vertical)}")
        if align.wrap_text:
            parts.append("white-space: pre-wrap")

    # Borders — collapse to a single hint when any side has a style
    border = cell.border
    if border:
        for side in ("top", "right", "bottom", "left"):
            b = getattr(border, side, None)
            if b and b.style:
                bc = _rgb_hex(b.color) or "#888"
                parts.append(f"border-{side}: 1px solid {bc}")

    return "; ".join(parts)


def _format_cell_value(cell) -> str:
    """Render a cell value as HTML-safe text, honoring the number format when straightforward."""
    v = cell.value
    if v is None:
        return ""
    nf = (cell.number_format or "General")
    # Percent
    if isinstance(v, (int, float)) and "%" in nf:
        # heuristic: '0.00%' style means multiply by 100; vSNP3 usually stores
        # the displayed value already, so be conservative — only multiply
        # when value is in [0, 1].
        try:
            if 0 <= float(v) <= 1:
                return html.escape(f"{float(v) * 100:.1f}%")
        except (TypeError, ValueError):
            pass
    # Integer-like
    if isinstance(v, float) and v.is_integer():
        return html.escape(str(int(v)))
    # Non-integer float with no specific number format → vsnp3's cascade-table
    # MQ row produces values like 59.5833333333 / 59.9090909091 because it's
    # averaging integer-bounded scores across samples. Python's `str()` gives
    # full precision repr which is unreadable in the preview AND produces
    # variable-width cells (59.58 vs 60 vs 59.5) that look ragged. If the
    # cell author didn't specify a format, round to a whole number — the
    # MQ-average use case is what produces these values and 1-point
    # differences (60 vs 59) aren't biologically meaningful.
    if isinstance(v, float) and nf in ("General", "@"):
        return html.escape(str(int(round(v))))
    return html.escape(str(v))


def _parse_single_ref(formula: str) -> tuple[bool, str, bool, int] | None:
    """Parse a single-cell ref like B$2 / $A2 / A1 / $C$5.

    Returns (col_absolute, col_letter, row_absolute, row_num) or None if not a single ref."""
    s = formula.strip()
    m = re.fullmatch(r"(\$?)([A-Z]+)(\$?)(\d+)", s)
    if not m:
        return None
    col_abs_marker, col_letter, row_abs_marker, row_num = m.groups()
    return (col_abs_marker == "$", col_letter, row_abs_marker == "$", int(row_num))


def _resolve_cf_value(formula: str, ws, anchor_row: int, anchor_col: int, cell_row: int, cell_col: int):
    """Resolve a CF rule's formula to a Python literal for comparison.

    Handles: number literal, quoted string, single cell ref (relative or absolute
    parts honoured). Returns the resolved value or None when we can't evaluate."""
    s = formula.strip()
    # Number
    try:
        if "." in s or "e" in s.lower():
            return float(s)
        return int(s)
    except ValueError:
        pass
    # Quoted string
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    # Single cell ref
    parsed = _parse_single_ref(s)
    if parsed is None:
        return None
    col_abs, col_letter, row_abs, row_num = parsed
    ref_col = column_index_from_string(col_letter)
    ref_row = row_num
    if not col_abs:
        ref_col += (cell_col - anchor_col)
    if not row_abs:
        ref_row += (cell_row - anchor_row)
    if ref_row < 1 or ref_col < 1:
        return None
    try:
        return ws.cell(row=ref_row, column=ref_col).value
    except Exception:
        return None


def _cf_rule_matches(rule, cell, ws, anchor_row: int, anchor_col: int) -> bool:
    """Return True if a conditional-formatting rule applies to a cell."""
    cv = cell.value
    if rule.type == "containsText":
        target = rule.text
        if target is None or cv is None:
            return False
        return str(target) in str(cv)
    if rule.type == "notContainsText":
        target = rule.text
        if target is None:
            return False
        return str(target) not in str(cv or "")
    if rule.type == "cellIs":
        if not rule.formula:
            return False
        rhs = _resolve_cf_value(rule.formula[0], ws, anchor_row, anchor_col, cell.row, cell.column)
        if rhs is None:
            return False
        op = rule.operator
        try:
            if op == "equal":
                return cv == rhs or str(cv) == str(rhs)
            if op == "notEqual":
                return cv != rhs and str(cv) != str(rhs)
            lhs_f = float(cv) if cv is not None else None
            rhs_f = float(rhs)
            if lhs_f is None:
                return False
            return {
                "lessThan": lhs_f < rhs_f,
                "lessThanOrEqual": lhs_f <= rhs_f,
                "greaterThan": lhs_f > rhs_f,
                "greaterThanOrEqual": lhs_f >= rhs_f,
            }.get(op, False)
        except (TypeError, ValueError):
            return False
    return False


def _dxf_style_fragments(dxf) -> list[str]:
    """Translate an openpyxl differential format (dxf) into CSS fragments."""
    out: list[str] = []
    if dxf is None:
        return out
    fill = getattr(dxf, "fill", None)
    if fill:
        # CF dxf fills typically expose the color via bgColor; fall back to fgColor.
        for color_attr in ("bgColor", "fgColor"):
            color = getattr(fill, color_attr, None)
            hexc = _rgb_hex(color)
            if hexc:
                out.append(f"background-color: {hexc}")
                break
    font = getattr(dxf, "font", None)
    if font:
        fc = _rgb_hex(getattr(font, "color", None))
        if fc and fc != "#000000":
            out.append(f"color: {fc}")
        # openpyxl's dxf font uses .b for bold (not .bold)
        if getattr(font, "b", None) is True:
            out.append("font-weight: 600")
        if getattr(font, "i", None) is True:
            out.append("font-style: italic")
    return out


def _build_cf_extras(ws, dxfs) -> dict[str, list[str]]:
    """Walk every conditional-formatting range × cell, applying first-match rule.

    Returns a dict mapping cell coordinate → list of CSS style fragments to
    append to that cell's inline style.
    """
    extras: dict[str, list[str]] = {}
    try:
        cf_rules = ws.conditional_formatting._cf_rules
    except Exception:
        return extras
    for cf_range, rules in cf_rules.items():
        sqref = cf_range.sqref if hasattr(cf_range, "sqref") else str(cf_range)
        # sqref may be space-separated multi-range ("A1:A5 B1:B5"). Split.
        for r_str in str(sqref).split():
            try:
                cr = CellRange(r_str)
            except Exception:
                continue
            anchor_row, anchor_col = cr.min_row, cr.min_col
            for r in range(cr.min_row, cr.max_row + 1):
                for c in range(cr.min_col, cr.max_col + 1):
                    cell = ws.cell(row=r, column=c)
                    if cell.value is None or cell.value == "":
                        continue
                    # First-match-wins (Excel's default with priority-ordered rules).
                    for rule in rules:
                        if _cf_rule_matches(rule, cell, ws, anchor_row, anchor_col):
                            dxf_id = getattr(rule, "dxfId", None)
                            if dxf_id is None or dxf_id < 0 or dxf_id >= len(dxfs):
                                break
                            frags = _dxf_style_fragments(dxfs[dxf_id])
                            if frags:
                                extras.setdefault(cell.coordinate, []).extend(frags)
                            break
    return extras


def _cf_dxf_for(cell, row_idx: int, col_idx: int,
                cf_ranges: list, dxfs: list, cf_sheet):
    """The differential format a cell picks up from conditional formatting.

    First match wins, mirroring _build_cf_extras — but evaluated per cell as the
    sheet streams past rather than by walking every CF range up front, because
    the ranges in these files span the whole table and materialising them would
    defeat the point of streaming. The streaming renderers reach it through
    _CfMemo, which asks once per distinct (ranges, value, referenced value).

    Returns the dxf itself rather than styling for one output format. In a real
    vSNP3 table NOTHING is coloured by a static fill: every colour on screen
    comes from these rules, so both the HTML preview and the xlsx export of a
    clade have to resolve them, and they must resolve them identically.
    """
    if not cf_ranges:
        return None
    for cr, rules in cf_ranges:
        if not (cr.min_row <= row_idx <= cr.max_row
                and cr.min_col <= col_idx <= cr.max_col):
            continue
        for rule in sorted(rules, key=lambda r: r.priority or 0):
            try:
                if not _cf_rule_matches(rule, cell, cf_sheet, cr.min_row, cr.min_col):
                    continue
            except Exception:
                continue
            if rule.dxfId is None or rule.dxfId >= len(dxfs):
                continue
            dxf = dxfs[rule.dxfId]
            if dxf is not None:
                return dxf
    return None


def _cf_fragments_for(cell, row_idx: int, col_idx: int,
                      cf_ranges: list, dxfs: list, cf_sheet) -> list[str]:
    """CSS fragments a cell picks up from conditional formatting."""
    dxf = _cf_dxf_for(cell, row_idx, col_idx, cf_ranges, dxfs, cf_sheet)
    return _dxf_style_fragments(dxf) if dxf is not None else []


class _CellStyleMemo:
    """Per-render memo for what a cell shows that depends only on its style.

    openpyxl's read-only cells point at one of the workbook's few style
    records (a cascade table has four), so the inline CSS and the rotation
    class are the same for every cell sharing a record, and the formatted
    text is the same for every cell sharing a record and a value. Computing
    them per cell was a third of a cold render: on a 72 x 10,001 table the
    style and value helpers walked openpyxl's style descriptors and formatted
    the same handful of calls 720,000 times. Keyed on the _style_id a
    ReadOnlyCell carries; a cell without one is computed directly, as before.
    """
    __slots__ = ("_inline", "_rotation", "_values")

    def __init__(self):
        self._inline: dict = {}
        self._rotation: dict = {}
        self._values: dict = {}

    def inline_style(self, cell) -> str:
        sid = getattr(cell, "_style_id", None)
        if sid is None:
            return _cell_inline_style(cell)
        try:
            return self._inline[sid]
        except KeyError:
            out = self._inline[sid] = _cell_inline_style(cell)
            return out

    def rotation_class(self, cell) -> str:
        sid = getattr(cell, "_style_id", None)
        if sid is None:
            return _cell_rotation_class(cell)
        try:
            return self._rotation[sid]
        except KeyError:
            out = self._rotation[sid] = _cell_rotation_class(cell)
            return out

    def value_html(self, cell) -> str:
        sid = getattr(cell, "_style_id", None)
        if sid is None:
            return _format_cell_value(cell)
        v = cell.value
        # The type is part of the key: 1, 1.0 and True are one dict key to
        # Python and three different strings here.
        key = (sid, type(v), v)
        try:
            return self._values[key]
        except KeyError:
            out = self._values[key] = _format_cell_value(cell)
            return out
        except TypeError:                   # an unhashable value: format it directly
            return _format_cell_value(cell)


class _CfMemo:
    """Per-render memo for conditional formatting, exact by construction.

    _cf_dxf_for's answer for a cell is a function of three things: which CF
    ranges contain the cell's position, the cell's value, and — for a rule
    whose formula is a cell reference, like vSNP3's `equal B$2` — the value
    that reference resolves to for this cell. Everything else it reads is the
    rules themselves, fixed for the render. So a cell whose three inputs match
    an earlier cell's gets that cell's answer, and only a new combination
    runs _cf_dxf_for, which stays the one evaluator. On a cascade table the
    combinations number in the dozens (one range set, about twenty distinct
    calls, four reference bases) where the cells number in the hundreds of
    thousands, and evaluating every cell — sorting the rules, re-parsing each
    formula, comparing — was half of a cold render.

    Range membership is worked out once per distinct band of rows (the rows
    the same ranges span) as a column -> ranges table, so a cell costs one
    list index rather than a comparison against every range. The reference
    lookups mirror _resolve_cf_value exactly — the same anchor offsets, the
    same sheet shim, the same "unresolvable is None" — because a key that
    differed from what the evaluator reads could hand a cell another cell's
    colour. Values are keyed with their type, since 1, 1.0 and True compare
    equal in Python but not as the text the rules compare.
    """

    def __init__(self, cf_ranges: list, dxfs: list, cf_sheet, ncols: int):
        self._cf_ranges = cf_ranges
        self._dxfs = dxfs
        self._sheet = cf_sheet
        self._ncols = max(0, int(ncols))
        self._dxf_memo: dict = {}
        self._frag_memo: dict = {}
        self._cols_by_band: dict = {}
        self._band_row = None
        self._band_cols: list = []
        # Per range, the cell references its cellIs rules name, parsed once
        # the way _resolve_cf_value parses them for every cell:
        # (anchor_row, anchor_col, col_abs, col_index, row_abs, row_num).
        self._refs: list = []
        for cr, rules in cf_ranges:
            refs = []
            for rule in rules:
                if rule.type != "cellIs" or not rule.formula:
                    continue
                text = str(rule.formula[0]).strip()
                try:
                    float(text) if ("." in text or "e" in text.lower()) else int(text)
                    continue                            # a number: nothing to look up
                except ValueError:
                    pass
                if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
                    continue                            # a quoted string
                parsed = _parse_single_ref(text)
                if parsed is None:
                    continue                            # resolves to None for every cell
                col_abs, col_letter, row_abs, row_num = parsed
                refs.append((cr.min_row, cr.min_col, col_abs,
                             column_index_from_string(col_letter), row_abs, row_num))
            self._refs.append(refs)

    def _columns_for_row(self, row_idx: int) -> list:
        band = tuple(i for i, (cr, _rules) in enumerate(self._cf_ranges)
                     if cr.min_row <= row_idx <= cr.max_row)
        cols = self._cols_by_band.get(band)
        if cols is None:
            cols = [()] * (self._ncols + 1)
            for c in range(1, self._ncols + 1):
                cols[c] = tuple(
                    i for i in band
                    if self._cf_ranges[i][0].min_col <= c <= self._cf_ranges[i][0].max_col)
            self._cols_by_band[band] = cols
        return cols

    def dxf_for(self, cell, row_idx: int, col_idx: int):
        """What _cf_dxf_for returns for this cell."""
        if not self._cf_ranges:
            return None
        if row_idx != self._band_row:
            self._band_cols = self._columns_for_row(row_idx)
            self._band_row = row_idx
        if col_idx >= len(self._band_cols):             # past the width the memo was sized for
            return _cf_dxf_for(cell, row_idx, col_idx, self._cf_ranges, self._dxfs, self._sheet)
        applicable = self._band_cols[col_idx]
        if not applicable:
            return None
        value = cell.value
        key = [applicable, type(value), value]
        for i in applicable:
            for anchor_row, anchor_col, col_abs, col_index, row_abs, row_num in self._refs[i]:
                ref_col = col_index if col_abs else col_index + (cell.column - anchor_col)
                ref_row = row_num if row_abs else row_num + (cell.row - anchor_row)
                if ref_row < 1 or ref_col < 1:
                    referenced = None
                else:
                    try:
                        referenced = self._sheet.cell(row=ref_row, column=ref_col).value
                    except Exception:
                        referenced = None
                key.append(type(referenced))
                key.append(referenced)
        key = tuple(key)
        try:
            return self._dxf_memo[key]
        except KeyError:
            dxf = _cf_dxf_for(cell, row_idx, col_idx, self._cf_ranges, self._dxfs, self._sheet)
            self._dxf_memo[key] = dxf
            return dxf
        except TypeError:                               # an unhashable value: evaluate directly
            return _cf_dxf_for(cell, row_idx, col_idx, self._cf_ranges, self._dxfs, self._sheet)

    def fragments_for(self, cell, row_idx: int, col_idx: int) -> list:
        """What _cf_fragments_for returns for this cell. Cells that resolve to
        the same dxf share one list; callers only read it."""
        dxf = self.dxf_for(cell, row_idx, col_idx)
        if dxf is None:
            return []
        frags = self._frag_memo.get(id(dxf))
        if frags is None:
            frags = self._frag_memo[id(dxf)] = _dxf_style_fragments(dxf)
        return frags


def ambiguous_stems(row_labels) -> dict:
    """Stems that more than one distinct row label resolves to.

    A row whose label is not itself an on-disk sample name was matched by
    canonicalisation — its label merely STARTS WITH a known stem. When two
    labels reach the same stem that way, neither cell can be given an IGV link:
    a click would open one specimen's alignment while claiming to be the
    other's. Influenza labels make this common, because they are underscore
    joins led by a submission id, so `26G02776-002_DUCK_2026-02-17_Elkhart-21_IN`
    and `26G02776-007_DUCK_2026-02-17_Elkhart-21_IN` both extend `26G02776`.

    A row that IS the stem exactly is unaffected: it is that sample, and it
    keeps its link.

    @param row_labels iterable of (raw_label, resolved_stem)
    @returns {stem: sorted labels that collide on it}
    """
    reached: dict = {}
    for raw, stem in row_labels:
        if not stem:
            continue
        if _strip_vcf_suffix(str(raw).strip()) == stem:
            continue                      # exact: this row really is that sample
        reached.setdefault(stem, set()).add(str(raw).strip())
    return {k: sorted(v) for k, v in reached.items() if len(v) > 1}


def withheld_note(ambiguous: dict, rows: int) -> str:
    """Why IGV links were withheld, in the user's terms.

    Withholding them SILENTLY is the failure this exists to prevent. A table
    where clicking a SNP does nothing and nothing even hovers is
    indistinguishable from a broken build, and was reported as one.
    """
    if not ambiguous or not rows:
        return ""
    stems = sorted(ambiguous)
    shown = ", ".join(f"<code>{html.escape(s)}</code>" for s in stems[:3])
    if len(stems) > 3:
        shown += f", and {len(stems) - 3} more"
    return (
        f'<strong>IGV links are off for {rows:,} row(s).</strong> Their names '
        f'each extend the same Step 1 sample folder ({shown}), so a click could '
        'not tell which specimen you meant and would risk opening the wrong '
        'alignment. Open those samples from the Step 1 results pane instead.'
    )


def _delink(cells):
    """Strip the IGV affordance from a rendered row's cells."""
    return [
        c.replace("xlsx-variant xlsx-igv-calls-only", "xlsx-igv-none")
         .replace("xlsx-variant", "xlsx-igv-none")
        for c in cells
    ]


def render_window(
    xlsx_path: Path,
    total_rows: int,
    total_cols: int,
    title: str | None,
    project: str | None,
    samples_with_bams: set[str] | None,
    samples_with_vcfs: set[str] | None,
    max_cells: int,
    max_rows: int,
    max_table_bytes: int = None,
    aliases=None,
    site_resolver=None,
    site_note: str = "",
) -> str:
    """Render a bounded window of a very large sheet in one streaming pass.

    ``site_note``, when given, is one line for the page bar saying what the
    site headers count along (see vp1_sites.Vp1Sites.note).

    ``site_resolver``, when given, is called as ``(row_stem, site)`` for a
    coloured cell whose site is not a genome locus (a VP1 table's `nt460`)
    and answers ``(locus, hover text)`` or None: see vp1_sites. A hit makes
    the cell an IGV target carrying its own locus, since on such a table the
    locus differs from row to row.

    Same per-cell appearance and same IGV behaviour as the full renderer — it
    reuses the identical style/value/link helpers, which all work on
    read-only cells. What it cannot do is random access, so the
    variant-table detection (row 1 = loci, column 1 = samples) is built up
    during the pass instead of probed up front.

    Conditional-formatting overlays are skipped: the rules are not readable
    in read-only mode. vSNP3 cascade tables colour their variant cells with
    direct fills, which ARE read, so what a user actually looks at survives.
    """
    if max_table_bytes is None:
        max_table_bytes = DEFAULT_MAX_TABLE_BYTES
    known_stems = _union_stems(samples_with_bams, samples_with_vcfs)
    # Rows drawn without reads, kept on the window so a cached render can be
    # asked whether those samples can open now (see main._preview_links_stale).
    unlinked: set[str] = set()
    calls_only: set[str] = set()
    render_rows = min(total_rows, max_rows)
    render_cols = max(1, min(total_cols, max_cells // max(1, render_rows)))

    layout = _sheet_layout(xlsx_path)
    default_width_units = layout["default_width"] or 8.43
    colgroup_parts = [
        f'<col style="width: '
        f'{max(int(round(layout["widths"].get(ci, default_width_units) * 7)), 16)}px">'
        for ci in range(1, render_cols + 1)
    ]
    freeze_row, freeze_col = layout["freeze_row"], layout["freeze_col"]

    wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        ws = wb.active
        sheet_title = ws.title or "Sheet1"
        # Conditional formatting is where ALL of a vSNP3 table's colour lives,
        # and read-only sheets don't expose it — so it comes from the XML.
        dxfs = []
        try:
            dxfs = list(wb._differential_styles.styles)
        except Exception:
            dxfs = []
        cf_ranges = _cf_from_sheet_xml(xlsx_path) if dxfs else []
        # vSNP3's top-priority rule compares each call against the reference
        # row (`equal B$2`). Capture the rows such rules pin so the rule
        # resolves here the way it does in Excel — without it, reference-
        # matching calls fell through to the per-base colour rules and the
        # streamed table painted every cell bright instead of near-white.
        cf_sheet = _CapturedRowsSheet()
        cf_capture_rows = _cf_absolute_ref_rows(cf_ranges)
        style_memo = _CellStyleMemo()
        cf_memo = _CfMemo(cf_ranges, dxfs, cf_sheet, render_cols)
        positions: dict[int, str] = {}
        # Rows are buffered as per-cell lists rather than one flat string, so
        # the column count can be trimmed after the fact — see the byte budget
        # below, which is only measurable once real cells have been rendered.
        rows_cells: list[list[str]] = []
        effective_cols = render_cols
        bytes_so_far = 0
        # Style palette: identical inline styles repeat across tens of
        # thousands of cells in these tables, so each distinct one becomes a
        # class emitted once in a <style> block. Together with dropping the
        # per-cell IGV anchor (see below) this takes a cell from ~450 bytes to
        # ~25, which is the difference between showing 24 columns and 1,000.
        style_classes: dict[str, str] = {}
        row_samples: list[str] = []
        # (label, stem) per rendered row, kept so look-alike names can be found
        # once the whole window is known — see ambiguous_stems().
        row_labels: list[tuple[str, str]] = []

        # Row/column indices are tracked by position, not read off the cell:
        # a read-only sheet yields `EmptyCell` for gaps, and those carry no
        # coordinates at all (nor styles) — reading cell.row on one is an
        # AttributeError, not a missing value.
        for row_idx, row in enumerate(
                ws.iter_rows(min_row=1, max_row=render_rows,
                             min_col=1, max_col=render_cols), start=1):
            if not row:
                continue
            if row_idx in cf_capture_rows:
                cf_sheet.capture(row_idx, row)
            # Row 1 carries the locus headers; capture them before any data row
            # needs them (they arrive first, so a single pass is enough).
            if row_idx == 1 and project:
                for col_idx, cell in enumerate(row, start=1):
                    site = _site_header(getattr(cell, "value", None))
                    if site:
                        positions[col_idx] = site

            # Column 1 of a data row is the sample label.
            row_stem = ""
            row_label = ""
            if project and positions and row_idx > 1:
                first = getattr(row[0], "value", None)
                raw = str(first).strip() if first is not None else ""
                if raw and raw.lower() not in _NON_SAMPLE_LABELS:
                    row_label = raw
                    stem = _strip_vcf_suffix(raw)
                    if stem:
                        row_stem = _canonical_stem(
                            stem, known_stems, aliases=aliases)

            row_labels.append((row_label, row_stem))
            row_samples.append(row_stem)
            cells: list[str] = []
            for col_idx, cell in enumerate(row, start=1):
                if col_idx > effective_cols:
                    break
                if not hasattr(cell, "column"):     # EmptyCell: no value, no style
                    cells.append("<td></td>")
                    continue
                inline = style_memo.inline_style(cell)
                # CF wins over direct cell styles for the properties it sets,
                # so its fragments go last (later declarations override).
                cf_frags = cf_memo.fragments_for(cell, row_idx, col_idx)
                if cf_frags:
                    inline = "; ".join([p for p in (inline,) if p] + cf_frags)
                classes = []
                if inline:
                    cls = style_classes.get(inline)
                    if cls is None:
                        cls = f"k{len(style_classes)}"
                        style_classes[inline] = cls
                    classes.append(cls)
                if row_idx <= freeze_row:
                    classes.append("xlsx-sticky-top")
                if col_idx <= freeze_col:
                    classes.append("xlsx-sticky-left")
                rot_class = style_memo.rotation_class(cell)
                if rot_class:
                    classes.append(rot_class)
                value = style_memo.value_html(cell)
                # A variant cell is marked with a class and NOTHING else. The
                # sample is already in the row's first cell and the locus in
                # the header row, so a delegated click handler can work both
                # out from the cell's position — which removes an anchor
                # carrying a duplicated href, onclick, title and target from
                # every one of tens of thousands of cells.
                site_attrs = ""
                locus = None
                if row_stem and col_idx in positions and "background-color" in inline:
                    locus, site_attrs = _cell_locus(
                        row_stem, positions[col_idx], site_resolver)
                if locus:
                    has_bam = samples_with_bams is None or row_stem in samples_with_bams
                    has_vcf = (samples_with_vcfs is not None
                               and row_stem in samples_with_vcfs)
                    loadable = (
                        samples_with_bams is None and samples_with_vcfs is None
                    ) or has_bam or has_vcf
                    if not loadable:
                        classes.append("xlsx-igv-none")
                        unlinked.add(row_stem)
                    elif (not has_bam) and has_vcf:
                        classes.append("xlsx-variant")
                        classes.append("xlsx-igv-calls-only")
                        calls_only.add(row_stem)
                    else:
                        classes.append("xlsx-variant")
                attrs = (f' class="{" ".join(classes)}"' if classes else "") + site_attrs
                cells.append(f"<td{attrs}>{value}</td>")
            rows_cells.append(cells)
            bytes_so_far += sum(len(c) for c in cells)

            # Bound the OUTPUT, not just the cell count. Bytes per cell vary by
            # more than tenfold — a plain cell is ~30 bytes, a coloured variant
            # cell carrying an IGV anchor ~450 — so a cell budget bounds
            # nothing useful: a 480 KB sheet rendered to 48 MB, which is a page
            # no browser enjoys and a cache entry larger than the spreadsheet
            # that produced it.
            #
            # Enforced continuously rather than predicted once. A single
            # sample row is a bad estimator here: the first rows of a cascade
            # table are headers and annotations with no colour at all, so
            # estimating from them left the budget 5x overshot by the time the
            # dense rows arrived. After each row, project the finished size
            # from what has actually been emitted and narrow the window if it
            # is heading over — already-buffered rows are trimmed to match, so
            # the result is the same as if the width had been right all along.
            if bytes_so_far and effective_cols > 1:
                projected = bytes_so_far / len(rows_cells) * render_rows
                if projected > max_table_bytes:
                    scale = max_table_bytes / projected
                    narrowed = max(1, int(effective_cols * scale))
                    if narrowed < effective_cols:
                        effective_cols = narrowed
                        rows_cells = [r[:effective_cols] for r in rows_cells]
                        bytes_so_far = sum(len(c) for r in rows_cells for c in r)
    finally:
        wb.close()

    # Trim to the width the byte budget allows (a no-op when nothing was over).
    if effective_cols < render_cols:
        rows_cells = [r[:effective_cols] for r in rows_cells]
        colgroup_parts = colgroup_parts[:effective_cols]
    render_cols = min(render_cols, effective_cols)
    render_rows = len(rows_cells)

    # Look-alike names, resolved once the whole window is known.
    #
    # The clade-filtered renderer has always refused to link these, on the
    # grounds that a click would open the wrong specimen's alignment. This view
    # linked them anyway — the same table, the same rows, opposite answers, and
    # the permissive one is the dangerous one. Now they agree, and both say why.
    ambiguous = ambiguous_stems(row_labels[:render_rows])
    withheld = 0
    if ambiguous:
        for i, (raw, stem) in enumerate(row_labels[:render_rows]):
            if not stem or stem not in ambiguous:
                continue
            if _strip_vcf_suffix(str(raw).strip()) == stem:
                continue
            rows_cells[i] = _delink(rows_cells[i])
            withheld += 1

    style_css = "".join(f".{cls}{{{style}}}" for style, cls in style_classes.items())
    return {
        "igv_withheld": withheld,
        "igv_withheld_stems": ambiguous,
        "unlinked": sorted(unlinked),
        "calls_only": sorted(calls_only),
        "site_note": site_note,
        "title": title or xlsx_path.name,
        "filename": xlsx_path.name,
        "sheet": sheet_title,
        "total_rows": total_rows,
        "total_cols": total_cols,
        "shown_rows": render_rows,
        "shown_cols": render_cols,
        "style_css": style_css,
        "colgroup": "".join(colgroup_parts),
        # One entry per rendered row, so the page can ship a prefix and fetch
        # the rest as the user scrolls instead of sending everything at once.
        "rows": ["<tr>" + "".join(r) + "</tr>" for r in rows_cells],
        # Per-row sample stem and per-column locus, so the delegated IGV click
        # handler can resolve a cell without any per-cell markup.
        "row_samples": row_samples,
        "loci": {str(k): v for k, v in positions.items() if _igv_locus(v)},
        # Every site column's header, locus or not: the cleanup tools pick
        # columns by their header, and a VP1 amino-acid column
        # (`MG983720:aa54`) is a site with no IGV locus.
        "sites": {str(k): v for k, v in positions.items()},
        "project": project or "",
    }


def render_filtered_window(
    xlsx_path: Path,
    total_rows: int,
    total_cols: int,
    title: str | None,
    project: str | None,
    samples_with_bams: set[str] | None,
    samples_with_vcfs: set[str] | None,
    selection: "list[str] | set[str]",
    max_cells: int,
    max_rows: int,
    max_table_bytes: int = None,
    aliases=None,
    site_resolver=None,
    site_note: str = "",
) -> dict:
    """Render a SNP table subset to a tree clade, in one streaming pass.

    ``selection`` is the clade's tip names as read off the tree. Kept rows are
    the header, the structural rows (root / MQ / annotation), and every sample
    row whose label resolves to a selected tip (see _selection_key). Kept
    columns are column 1 plus every locus column with at least one COLOURED
    cell among the kept sample rows — colour is what marks a call as a SNP in
    these tables, so "columns with a SNP in this clade" and "columns a user
    sees highlighted" are the same set by construction.

    Single pass by design: a full streaming pass over a 35 MB cascade table
    costs ~30 s in XML parsing alone, so a look-ahead pass to pick columns
    first would double the dominant cost. Instead kept rows are buffered at
    full sheet width and the column choice is applied afterwards. The buffer
    is bounded by FILTER_BUFFER_MAX_CELLS; selections too large for it fall
    back to row filtering only (disclosed on the page), because a clade that
    big is the unfiltered table again for all practical purposes.

    Returns the same window dict as render_window, plus a ``filter`` block
    for the page banner. Raises FilterMatchError when nothing matched.
    """
    if max_table_bytes is None:
        max_table_bytes = DEFAULT_MAX_TABLE_BYTES
    known_stems = _union_stems(samples_with_bams, samples_with_vcfs)
    unlinked: set[str] = set()
    calls_only: set[str] = set()

    raw_sel = {_strip_vcf_suffix(str(s).strip()) for s in selection
               if str(s).strip()}
    raw_sel = {s for s in raw_sel if s and s.lower() not in _NON_SAMPLE_LABELS}
    sel_keys = {_selection_key(s, known_stems, aliases=aliases)
                for s in raw_sel}
    if not sel_keys:
        raise FilterMatchError("The clade selection contains no sample names.")

    # Row caps: samples up to the window bound, structural rows generously but
    # not unboundedly (a vSNP3 table has ~4; a sheet where thousands of rows
    # have no sample label is not a SNP table and must not be buffered whole).
    max_sample_rows = max(1, max_rows - 8)
    max_structural_rows = 50

    # Decide up front whether the full-width buffer fits. Kept rows can't
    # exceed the selection size (plus structural rows), so this is a real
    # bound, not an estimate.
    est_kept_rows = min(len(sel_keys), max_sample_rows) + max_structural_rows
    column_filter = est_kept_rows * total_cols <= FILTER_BUFFER_MAX_CELLS
    if column_filter:
        buffer_width = total_cols
    else:
        buffer_width = max(1, min(total_cols, max_cells // max(1, est_kept_rows)))

    layout = _sheet_layout(xlsx_path)
    default_width_units = layout["default_width"] or 8.43
    freeze_row, freeze_col = layout["freeze_row"], layout["freeze_col"]

    not_variant_table = False
    positions: dict[int, str] = {}
    # A locus column belongs to the clade when at least one selected sample
    # CALLS something different from the reference row there. Values, not
    # colours, decide this: in a real vSNP3 table every populated cell has a
    # fill (reference matches are painted near-white), so "has a colour"
    # would keep every column. Missing data ('-'/'N'/empty) is not a call —
    # a low-coverage sample must not drag thousands of columns into the view.
    col_snp = bytearray(total_cols + 1)
    col_called = bytearray(total_cols + 1)   # a selected sample called ANYTHING here
    # Columns contributed by rows that matched only through canonicalisation, kept
    # per row so that dropping such a row in the ambiguity pass also withdraws
    # its columns. Without this a look-alike row was excluded from the table while
    # its private SNP stayed on as a column of the clade's own. Only non-exact
    # matches are tracked, because only they can be dropped; exact matches go
    # straight into the bitmaps above.
    nonexact_cols: dict[int, tuple[set, set]] = {}
    root_vals: dict[int, str] | None = None  # the reference row's calls
    kept_frags: list[list[str]] = []     # per kept row, one fragment per column
    kept_rows: list[int] = []            # per kept row, its row number in the SHEET
                                         # — what the xlsx export of this clade
                                         # copies, so the download is the same
                                         # subset the page is showing and not a
                                         # second, differently-filtered answer
    kept_samples: list[str] = []         # per kept row, IGV stem ('' = structural)
    kept_meta: list[dict] = []           # per kept row: how it matched, for the
                                         # ambiguity pass below
    key_stems: dict[str, set] = {}       # canonical key -> the distinct label
                                         # stems that resolved to it
    style_classes: dict[str, str] = {}
    matched_rows = 0                     # sample rows that matched the clade
    shown_sample_rows = 0                # ...and were actually buffered
    total_sample_rows = 0                # all sample rows in the sheet
    structural_kept = 0
    bytes_so_far = 0

    def _call_of(cell) -> str:
        v = getattr(cell, "value", None)
        s = str(v).strip() if v is not None else ""
        return "" if s.upper() in ("", "-", "N") else s

    wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        ws = wb.active
        sheet_title = ws.title or "Sheet1"
        dxfs = []
        try:
            dxfs = list(wb._differential_styles.styles)
        except Exception:
            dxfs = []
        cf_ranges = _cf_from_sheet_xml(xlsx_path) if dxfs else []
        # Same reference-row capture as render_window: the `equal B$2` rule
        # needs row 2 to resolve, and row 2 streams past before any row that
        # asks for it.
        cf_sheet = _CapturedRowsSheet()
        cf_capture_rows = _cf_absolute_ref_rows(cf_ranges)
        style_memo = _CellStyleMemo()
        cf_memo = _CfMemo(cf_ranges, dxfs, cf_sheet, total_cols)

        for row_idx, row in enumerate(
                ws.iter_rows(min_row=1, max_row=total_rows,
                             min_col=1, max_col=total_cols), start=1):
            if row_idx in cf_capture_rows:
                cf_sheet.capture(row_idx, row)
            if row_idx == 1:
                for col_idx, cell in enumerate(row, start=1):
                    site = _site_header(getattr(cell, "value", None))
                    if site:
                        positions[col_idx] = site
                if len(positions) < 2:
                    # Not a variant table — a clade filter is meaningless here.
                    not_variant_table = True
                    break
                keep, row_stem, is_matched_sample = True, "", False
                meta = {"sample": False}
            else:
                first = getattr(row[0], "value", None) if row else None
                raw = str(first).strip() if first is not None else ""
                if not raw or raw.lower() in _NON_SAMPLE_LABELS:
                    if root_vals is None and raw.lower() == "root":
                        # The reference row — the baseline every sample's
                        # calls are compared against for the column choice.
                        root_vals = {}
                        for ci, c in enumerate(row, start=1):
                            if ci in positions:
                                call = _call_of(c)
                                if call:
                                    root_vals[ci] = call
                    keep = structural_kept < max_structural_rows
                    if keep:
                        structural_kept += 1
                    row_stem, is_matched_sample = "", False
                    meta = {"sample": False}
                else:
                    total_sample_rows += 1
                    stem = _strip_vcf_suffix(raw)
                    key = _canonical_stem(
                        stem, known_stems, aliases=aliases)
                    key_stems.setdefault(key, set()).add(stem)
                    # EXACT beats canonical. Canonicalisation exists so a tree
                    # tip and a table row that decorate the same sample
                    # differently still match, but its "longest known stem that
                    # prefixes this label" rule can also alias one specimen onto
                    # another: with only `19-1234` known on disk, the row
                    # `19-1234_2_Bovine_USA` (a different isolate) resolves to
                    # `19-1234` too. Recording how each row matched lets the
                    # ambiguity pass after the loop throw those back out.
                    exact = stem in raw_sel
                    is_matched_sample = exact or key in sel_keys
                    if is_matched_sample:
                        matched_rows += 1
                    keep = is_matched_sample and shown_sample_rows < max_sample_rows
                    if keep:
                        shown_sample_rows += 1
                        row_stem = key
                    else:
                        row_stem = ""
                    meta = {"sample": True, "exact": exact, "key": key, "stem": stem}
            if not keep:
                continue

            cells: list[str] = []
            for col_idx, cell in enumerate(row, start=1):
                if col_idx > buffer_width:
                    break
                if not hasattr(cell, "column"):     # EmptyCell: no value, no style
                    cells.append("<td></td>")
                    continue
                inline = style_memo.inline_style(cell)
                cf_frags = cf_memo.fragments_for(cell, row_idx, col_idx)
                if cf_frags:
                    inline = "; ".join([p for p in (inline,) if p] + cf_frags)
                colored = "background-color" in inline
                if is_matched_sample and row_stem and col_idx in positions:
                    call = _call_of(cell)
                    if call:
                        # Any call at all keeps the column when there is no
                        # reference to compare against (see below) — over-keeping
                        # is the recoverable direction.
                        base = (root_vals or {}).get(col_idx)
                        is_snp = base is not None and call != base
                        if meta.get("exact"):
                            col_called[col_idx] = 1
                            if is_snp:
                                col_snp[col_idx] = 1
                        else:
                            slot = len(kept_frags)   # the index this row will take
                            snp_set, called_set = nonexact_cols.setdefault(
                                slot, (set(), set()))
                            called_set.add(col_idx)
                            if is_snp:
                                snp_set.add(col_idx)
                classes = []
                if inline:
                    cls = style_classes.get(inline)
                    if cls is None:
                        cls = f"k{len(style_classes)}"
                        style_classes[inline] = cls
                    classes.append(cls)
                if row_idx <= freeze_row:
                    classes.append("xlsx-sticky-top")
                if col_idx <= freeze_col:
                    classes.append("xlsx-sticky-left")
                rot_class = style_memo.rotation_class(cell)
                if rot_class:
                    classes.append(rot_class)
                value = style_memo.value_html(cell)
                site_attrs = ""
                locus = None
                if row_stem and col_idx in positions and colored:
                    locus, site_attrs = _cell_locus(
                        row_stem, positions[col_idx], site_resolver)
                if locus:
                    has_bam = samples_with_bams is None or row_stem in samples_with_bams
                    has_vcf = (samples_with_vcfs is not None
                               and row_stem in samples_with_vcfs)
                    loadable = (
                        samples_with_bams is None and samples_with_vcfs is None
                    ) or has_bam or has_vcf
                    if not loadable:
                        classes.append("xlsx-igv-none")
                        unlinked.add(row_stem)
                    elif (not has_bam) and has_vcf:
                        classes.append("xlsx-variant")
                        classes.append("xlsx-igv-calls-only")
                        calls_only.add(row_stem)
                    else:
                        classes.append("xlsx-variant")
                attrs = (f' class="{" ".join(classes)}"' if classes else "") + site_attrs
                cells.append(f"<td{attrs}>{value}</td>")
            kept_frags.append(cells)
            kept_rows.append(row_idx)
            kept_samples.append(row_stem)
            kept_meta.append(meta)
            bytes_so_far += sum(len(c) for c in cells)

            # Row-filter-only mode has no post-pass column choice, so it must
            # bound its output the way render_window does: project the final
            # size from what has been emitted and narrow the buffered width.
            if not column_filter and bytes_so_far and buffer_width > 1:
                projected = bytes_so_far / len(kept_frags) * est_kept_rows
                if projected > max_table_bytes:
                    scale = max_table_bytes / projected
                    narrowed = max(1, int(buffer_width * scale))
                    if narrowed < buffer_width:
                        buffer_width = narrowed
                        kept_frags = [r[:buffer_width] for r in kept_frags]
                        bytes_so_far = sum(
                            len(c) for r in kept_frags for c in r)
    finally:
        wb.close()

    if not_variant_table:
        win = render_window(
            xlsx_path, total_rows, total_cols, title, project,
            samples_with_bams, samples_with_vcfs, max_cells, max_rows,
            max_table_bytes, aliases=aliases, site_note=site_note)
        win["filter"] = {
            "ignored": ("this sheet has no locus columns, so it is not a "
                        "SNP table and the clade filter does not apply"),
        }
        return win

    # Ambiguity pass. A row that matched ONLY through canonicalisation, onto a
    # key that more than one distinct label resolves to, is not this clade's
    # row — it is a different specimen whose name happens to extend a known
    # stem. Keeping it would add its private SNPs as columns and, worse, label
    # it with the other sample's stem, so a click would open the WRONG sample
    # in IGV. Dropped, and counted so the page can say so.
    ambiguous_keys = {k for k, stems in key_stems.items() if len(stems) > 1}
    dropped_ambiguous = 0
    surviving_slots = set(range(len(kept_frags)))
    if ambiguous_keys:
        keep_idx = []
        for i, meta in enumerate(kept_meta):
            if (meta.get("sample") and not meta.get("exact")
                    and meta.get("key") in ambiguous_keys):
                dropped_ambiguous += 1
                continue
            keep_idx.append(i)
        if dropped_ambiguous:
            surviving_slots = set(keep_idx)
            kept_frags = [kept_frags[i] for i in keep_idx]
            kept_rows = [kept_rows[i] for i in keep_idx]
            kept_samples = [kept_samples[i] for i in keep_idx]
            kept_meta = [kept_meta[i] for i in keep_idx]
            matched_rows -= dropped_ambiguous
            shown_sample_rows -= dropped_ambiguous
    # Fold in the columns of the non-exact rows that SURVIVED. A dropped row's
    # columns are simply never added, so a look-alike cannot leave its private
    # SNP behind as a column of this clade.
    for slot, (snp_set, called_set) in nonexact_cols.items():
        if slot not in surviving_slots:
            continue
        for c in snp_set:
            col_snp[c] = 1
        for c in called_set:
            col_called[c] = 1
    # A row kept on an ambiguous key must not carry that key as its IGV target
    # either: better a cell that is not clickable than one that opens another
    # sample's alignment. The cells were rendered before the ambiguity was known
    # (it takes the whole sheet to establish), so the classes are rewritten here
    # as well — a cell left looking clickable would resolve to a name with no
    # data behind it, which is a dead end dressed as a link.
    # Counted, not just done: a table where every SNP cell has quietly stopped
    # responding reads as a broken build, and was reported as one. The page says
    # how many rows lost their links and which folder names collided.
    igv_withheld = 0
    withheld_stems: dict = {}
    for i, meta in enumerate(kept_meta):
        if meta.get("sample") and meta.get("key") in ambiguous_keys:
            kept_samples[i] = meta.get("stem") or kept_samples[i]
            kept_frags[i] = _delink(kept_frags[i])
            igv_withheld += 1
            key = str(meta.get("key"))
            withheld_stems[key] = sorted(key_stems.get(meta.get("key"), ()))

    if matched_rows == 0:
        raise FilterMatchError(
            f"None of the {len(sel_keys)} selected samples appear in this "
            f"table (it has {total_sample_rows} sample rows). The tree and "
            "the table may not belong to the same Step 2 group."
        )

    # No reference row means no baseline, and the honest response is to keep
    # every position the clade has a call at rather than invent one.
    #
    # The previous fallback compared the selected samples against EACH OTHER,
    # which drops any position where the clade agrees internally but differs
    # from the reference — that is, precisely the clade-defining SNPs. On a real
    # 4-sample clade, relabelling the reference row alone lost 30 of 85
    # positions, every one of them monomorphic within the clade, while the page
    # went on stating that the hidden positions had no SNP in these samples.
    reference_found = root_vals is not None
    if not reference_found:
        col_snp = col_called

    locus_total = len(positions)
    truncated_cols = 0
    if column_filter:
        kept_cols = [c for c in range(1, total_cols + 1)
                     if c == 1 or c not in positions or col_snp[c]]
        locus_matched = sum(1 for c in kept_cols if c in positions)
        # Cell budget, then byte budget — both trim the column tail, never
        # column 1. A filtered table is nearly always far inside both.
        allowed = max(1, max_cells // max(1, len(kept_frags)))
        if len(kept_cols) > allowed:
            truncated_cols += len(kept_cols) - allowed
            kept_cols = kept_cols[:allowed]
        rows_cells = [[(r[c - 1] if c - 1 < len(r) else "<td></td>")
                       for c in kept_cols] for r in kept_frags]
        total_bytes = sum(len(c) for r in rows_cells for c in r)
        if total_bytes > max_table_bytes:
            scale = max_table_bytes / total_bytes
            narrowed = max(1, int(len(kept_cols) * scale))
            if narrowed < len(kept_cols):
                truncated_cols += len(kept_cols) - narrowed
                kept_cols = kept_cols[:narrowed]
                rows_cells = [r[:narrowed] for r in rows_cells]
    else:
        kept_cols = list(range(1, buffer_width + 1))
        locus_matched = sum(1 for c in kept_cols if c in positions)
        rows_cells = [[(r[c - 1] if c - 1 < len(r) else "<td></td>")
                       for c in kept_cols] for r in kept_frags]

    locus_shown = sum(1 for c in kept_cols if c in positions)
    colgroup_parts = [
        f'<col style="width: '
        f'{max(int(round(layout["widths"].get(ci, default_width_units) * 7)), 16)}px">'
        for ci in kept_cols
    ]
    loci = {str(new_idx): positions[orig]
            for new_idx, orig in enumerate(kept_cols, start=1)
            if orig in positions and _igv_locus(positions[orig])}
    sites = {str(new_idx): positions[orig]
             for new_idx, orig in enumerate(kept_cols, start=1)
             if orig in positions}
    style_css = "".join(f".{cls}{{{style}}}" for style, cls in style_classes.items())
    return {
        "unlinked": sorted(unlinked),
        "calls_only": sorted(calls_only),
        "site_note": site_note,
        "title": title or xlsx_path.name,
        "filename": xlsx_path.name,
        "sheet": sheet_title,
        "total_rows": total_rows,
        "total_cols": total_cols,
        "shown_rows": len(rows_cells),
        "shown_cols": len(kept_cols),
        "style_css": style_css,
        "colgroup": "".join(colgroup_parts),
        "rows": ["<tr>" + "".join(r) + "</tr>" for r in rows_cells],
        "row_samples": kept_samples,
        # The subset in SHEET coordinates. Carried on the window so the xlsx
        # export reuses the decisions made here — which rows matched the clade,
        # which columns hold one of its SNPs — instead of re-deriving them and
        # risking a download that disagrees with the page it came from.
        "kept_rows": kept_rows,
        "kept_cols": kept_cols,
        "loci": loci,
        "sites": sites,
        "project": project or "",
        "igv_withheld": igv_withheld,
        "igv_withheld_stems": withheld_stems,
        "filter": {
            "selected": len(sel_keys),
            "matched": matched_rows,
            "shown_samples": shown_sample_rows,
            "total_samples": total_sample_rows,
            "locus_total": locus_total,
            "locus_matched": locus_matched,
            "locus_shown": locus_shown,
            "column_filter": column_filter,
            "truncated_cols": truncated_cols,
            "truncated_rows": matched_rows - shown_sample_rows,
            # Everything the page has to admit to. Each of these was a way for
            # the old banner to state something untrue.
            "reference_found": reference_found,
            "unmatched": max(0, len(sel_keys) - matched_rows),
            "dropped_ambiguous": dropped_ambiguous,
            "ignored": None,
        },
    }


def write_filtered_xlsx(xlsx_path: Path, dest: Path,
                        rows: "list[int]", cols: "list[int]",
                        sheet_title: str | None = None) -> None:
    """Write the rows x columns of `xlsx_path` named by `rows`/`cols` to `dest`.

    The subset comes from render_filtered_window, so this copies a decision it
    does not make: the spreadsheet a user downloads from a clade view holds
    exactly the rows and columns that view is showing. Before this existed the
    "Download xlsx" link handed back the WHOLE table — every sample in the group
    and every position in it — because the download branch returned the file
    before the clade selection was even looked at. On a cascade table that is a
    35 MB answer to a question about twelve samples.

    Formatting is carried across, and conditional formatting is RESOLVED into
    static fills rather than re-emitted as rules. In these tables every colour on
    screen comes from CF (`equal B$2` whitens a reference match, then one rule per
    base paints the rest), and those formulas are anchored to the sheet they were
    written for: `B$2` means the reference row is row 2 and the block starts at
    B3. Re-emitting them over a subset would need that layout to survive column
    and row removal, and when it did not the file would open MIS-coloured, which
    is worse than plainly baked colour. Baked colour also guarantees the download
    matches the page, since both resolve through _cf_dxf_for.

    Streaming, read_only in and write_only out: these tables reach 10 million
    cells and this runs inside a web request.
    """
    if not rows or not cols:
        raise ValueError("nothing to write: the subset has no rows or no columns")
    row_set = set(rows)
    last_row = max(rows)
    last_col = max(cols)
    # Source column -> position in the output, so a row can be re-emitted in one
    # pass without searching the column list per cell.
    col_order = {c: i for i, c in enumerate(cols)}

    layout = _sheet_layout(xlsx_path)
    default_width = layout["default_width"] or 8.43

    out = openpyxl.Workbook(write_only=True)
    ws_out = out.create_sheet(sheet_title or "Sheet1")
    for i, c in enumerate(cols, start=1):
        ws_out.column_dimensions[get_column_letter(i)].width = (
            layout["widths"].get(c, default_width)
        )
    # Freeze whatever the source froze, translated into the output's coordinates:
    # a pane split is a number of leading rows/columns, and dropping some of them
    # moves it. Counting the kept ones is the translation.
    #
    # Set BEFORE the first append, not after: a write-only worksheet streams to
    # disk, and the pane lives in the sheet header, which is already written by
    # the time the first row goes out. Assigning it afterwards is silently
    # ignored — the file saves clean and opens with no frozen header, which on a
    # SNP table means scrolling right loses the sample names.
    fr = sum(1 for r in rows if r <= layout["freeze_row"])
    fc = sum(1 for c in cols if c <= layout["freeze_col"])
    if fr or fc:
        ws_out.freeze_panes = f"{get_column_letter(fc + 1)}{fr + 1}"

    wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        ws = wb.active
        try:
            dxfs = list(wb._differential_styles.styles)
        except Exception:
            dxfs = []
        cf_ranges = _cf_from_sheet_xml(xlsx_path) if dxfs else []
        # The `equal B$2` rule needs row 2 to resolve, and row 2 has streamed
        # past by the time any sample row asks for it — same capture the HTML
        # renderer does, for the same reason.
        cf_sheet = _CapturedRowsSheet()
        cf_capture_rows = _cf_absolute_ref_rows(cf_ranges)
        cf_memo = _CfMemo(cf_ranges, dxfs, cf_sheet, last_col)

        for row_idx, row in enumerate(
                ws.iter_rows(min_row=1, max_row=last_row,
                             min_col=1, max_col=last_col), start=1):
            if row_idx in cf_capture_rows:
                cf_sheet.capture(row_idx, row)
            if row_idx not in row_set:
                continue
            emit: list = [None] * len(cols)
            for col_idx, cell in enumerate(row, start=1):
                pos = col_order.get(col_idx)
                if pos is None:
                    continue
                if not hasattr(cell, "column"):     # EmptyCell: no value, no style
                    continue
                new_cell = WriteOnlyCell(ws_out, value=cell.value)
                try:
                    new_cell.number_format = cell.number_format or "General"
                    new_cell.font = copy(cell.font)
                    new_cell.alignment = copy(cell.alignment)
                    new_cell.border = copy(cell.border)
                    if cell.fill is not None and getattr(
                            cell.fill, "patternType", None):
                        new_cell.fill = copy(cell.fill)
                except (TypeError, ValueError):
                    pass   # an unusual style is not worth losing the value over
                dxf = cf_memo.dxf_for(cell, row_idx, col_idx)
                if dxf is not None:
                    _apply_dxf(new_cell, dxf)
                emit[pos] = new_cell
            ws_out.append(emit)
    finally:
        wb.close()

    # Written beside the destination and renamed in, so a failed or interrupted
    # build never leaves a truncated .xlsx for the browser to download.
    tmp = dest.with_name(dest.name + ".part")
    out.save(tmp)
    os.replace(tmp, dest)


def _apply_dxf(cell, dxf) -> None:
    """Bake a conditional format onto a cell as ordinary styling."""
    fill = getattr(dxf, "fill", None)
    if fill is not None:
        # A CF dxf fill carries its colour on bgColor; static fills read fgColor,
        # so the colour has to be moved across rather than the fill copied.
        rgb = None
        for attr in ("bgColor", "fgColor"):
            colour = getattr(fill, attr, None)
            raw = getattr(colour, "rgb", None)
            if isinstance(raw, str) and len(raw) in (6, 8) and raw[:2] != "00":
                rgb = raw if len(raw) == 8 else f"FF{raw}"
                break
        if rgb:
            cell.fill = PatternFill(fill_type="solid", start_color=rgb,
                                    end_color=rgb)
    font = getattr(dxf, "font", None)
    if font is not None:
        base = copy(cell.font)
        # openpyxl's dxf font uses the OOXML short names (.b/.i), not .bold/.italic.
        if getattr(font, "b", None) is True:
            base.bold = True
        if getattr(font, "i", None) is True:
            base.italic = True
        colour = getattr(font, "color", None)
        if colour is not None and getattr(colour, "rgb", None):
            base.color = copy(colour)
        cell.font = base


def download_link(label: str, href: str | None) -> str:
    """The bar's download anchor.

    A REAL link when the caller supplies the relative href
    (``?path=…&download=1`` resolves against this page's own URL, so it
    survives any proxy prefix), opening in a fresh tab — the exact mechanism
    the Step 2 Results download buttons use, which is the one download path
    proven to work everywhere this suite is served. The JS-assembled same-tab
    navigation this replaces could be dropped silently by the browser: the
    click ran, location.href was set, and no request ever reached the server
    (observed in Safari on tabs the app had opened with noopener — the same
    page's other JS links still worked). A native anchor has no such moving
    parts, and right-click "Download Linked File" works on it too.

    The JS fallback remains only for callers that cannot know their own URL.
    """
    esc = html.escape(label)
    if href:
        return (f'<a href="{html.escape(href, quote=True)}" '
                f'target="_blank" rel="noopener">{esc}</a>')
    return ('<a href="#" onclick="var u=new URL(window.location.href);'
            "u.searchParams.set('download','1');u.searchParams.delete('rows_from');"
            f'window.location.href=u.toString();return false;">{esc}</a>')


def view_controls(loci: dict, row_samples: "list[str]", site_note: str = "") -> str:
    """The view aids in the page bar: the identical-position toggle and the
    colour-marking hint.

    Both are statements about samples-at-positions, so they appear only on
    variant tables — locus columns recognised and at least one sample row.
    And both are VIEW aids, applied by the page itself: hiding a column or
    colouring a row changes what is emphasised, never what was rendered, so
    the download links keep handing back every position the view was built
    from.

    The toggle exists for the clade view: a clade's table keeps every position
    where any member differs from the reference, which includes the positions
    the whole clade shares — informative about the clade, noise when the
    question is what differs WITHIN it. "Identical" is exact-match across the
    shown sample rows; the JS says so on the tooltip and reports the count it
    hid.

    With one sample every position is trivially identical and the toggle
    would blank the table, so it renders disabled with the reason on its
    tooltip — a control that comes and goes between views reads as broken.
    """
    # What the site headers mean, when they are not genome coordinates (a VP1
    # table's `nt226`). It goes out whether or not the view aids do: a VP1
    # table has no loci, so it takes the early return below.
    note = (f'<span class="xlsx-ctl-note">{html.escape(site_note)}</span>'
            if site_note else "")
    n = sum(1 for s in (row_samples or []) if s)
    # A VP1 table (site_note set) gets the bar too, loci or not: its amino-acid
    # tables name residues, which are sites with no IGV locus, and they were
    # taking the early return — so the aa table lost the identical-position
    # toggle and the cleanup buttons that its nt twin had (2026-12-23).
    if (not loci and not site_note) or n < 1:
        return note
    if n >= 2:
        title = (
            f"Hide every position where all {n} shown samples have exactly "
            "the same call — including positions where the whole group "
            "shares one difference from the reference. A position stays "
            "whenever any two shown samples disagree, and comes back when "
            "this is unticked. The download links are unaffected."
        )
        box = '<input type="checkbox" id="xlsxInvariant">'
        cls = "xlsx-ctl"
    else:
        title = ("Only one sample row is shown, so every position is "
                 "trivially identical — there is nothing to compare against.")
        box = '<input type="checkbox" id="xlsxInvariant" disabled>'
        cls = "xlsx-ctl xlsx-ctl-off"
    return (
        note +
        f'<label class="{cls}" title="{html.escape(title, quote=True)}">'
        f'{box} Hide identical positions</label>'
        '<span class="xlsx-ctl-note" id="xlsxInvariantNote"></span>'
        '<span class="xlsx-ctl-note" title="The colours cycle through the '
        'tree viewer&#39;s palette. Click the same name or header again to '
        'remove its mark.">Click a sample name or position header to colour '
        'it.</span>'
        '<a href="#" id="xlsxHlClear" style="display:none">clear colours</a>'
        # Shown by the page only on a Step 2 group table (it needs the project
        # and the table's path); what it does is in the template's script.
        '<button type="button" id="xlsxFltBtn" class="xlsx-flt-btn" '
        'aria-pressed="false" hidden title="Pick position headers on this '
        'table and add them to this group&#39;s filter in the reference&#39;s '
        'defining-SNP file, so the next Step 2 run leaves them out.">'
        'Filter positions…</button>'
        '<button type="button" id="xlsxDefBtn" class="xlsx-flt-btn" '
        'aria-pressed="false" hidden title="Click one position header on this '
        'table and name a new group: it is added to the reference&#39;s '
        'defining-SNP file, and the next Step 2 run makes its tables.">'
        'Add defining SNP…</button>'
        '<button type="button" id="xlsxSmpBtn" class="xlsx-flt-btn" '
        'aria-pressed="false" hidden title="Pick sample names on this table and '
        'add them to the reference&#39;s remove_from_analysis list, so Step 2 '
        'leaves them out.">'
        'Filter samples…</button>'
        # The page rewrites these three for a VP1 table, where they write the
        # project's own exclusion list instead; see TABLE_KIND in the script.
    )


def initial_cols_for(initial_rows: int) -> int:
    """How many leading columns the first response inlines, for a page that
    starts with `initial_rows` rows: about INITIAL_CELLS cells, within the
    bounds above. 400 columns of a 72-row table, 200 of a 200-row one."""
    return max(MIN_INITIAL_COLS,
               min(MAX_INITIAL_COLS, INITIAL_CELLS // max(1, initial_rows)))


def _split_row(tr: str) -> "list[str]":
    """A rendered row's cells, from its HTML. Every cell is written as
    `<td…>…</td>` with its text HTML-escaped, so the closing tag cannot occur
    inside one and is a safe seam."""
    inner = tr[4:-5] if tr.startswith("<tr>") and tr.endswith("</tr>") else tr
    if not inner:
        return []
    parts = inner.split("</td>")
    return [part + "</td>" for part in parts[:-1]]   # "" follows the last cell


def window_cells(window: dict) -> "list[list[str]]":
    """Each rendered row as its list of cell strings.

    The window keeps its rows as whole `<tr>` strings — that is what the disk
    cache holds and what every row batch is cut from — and is split into cells
    once, here, the first time a column is asked for, and kept on the window
    under a key the cache never writes (see persistable()). On the largest
    window that fits (a million cells) the split is a few hundred
    milliseconds once per process, not per scroll.
    """
    cells = window.get("_cells")
    if cells is None:
        cells = [_split_row(tr) for tr in window["rows"]]
        window["_cells"] = cells
    return cells


def window_cols(window: dict) -> "list[str]":
    """The window's `<col>` elements, one per rendered column."""
    cols = window.get("_cols")
    if cols is None:
        cols = re.findall(r"<col\b[^>]*>", window.get("colgroup") or "")
        window["_cols"] = cols
    return cols


def persistable(window: dict) -> dict:
    """The window without its in-memory derivations (the keys that start with
    an underscore), for writing to the cache."""
    return {k: v for k, v in window.items() if not str(k).startswith("_")}


def rows_batch(window: dict, rows_from: int, rows_count: int | None,
               cols_count: int | None = None) -> str:
    """A block of rows for the scrolling page, as `<tr>` HTML.

    With `cols_count`, each row is cut to its first that many cells — the
    columns the page has loaded, so a batch of rows arriving under a column
    window is exactly as wide as the rows already there. Without it, whole rows.
    """
    start = max(0, int(rows_from))
    count = max(1, min(int(rows_count or 200), 1000))
    if cols_count is None:
        return "".join(window["rows"][start:start + count])
    width = max(1, int(cols_count))
    cells = window_cells(window)
    return "".join("<tr>" + "".join(r[:width]) + "</tr>"
                   for r in cells[start:start + count])


def cols_batch(window: dict, cols_from: int, cols_count: int | None,
               rows_count: int | None) -> dict:
    """A block of columns for the rows the page has loaded.

    Returns the `<col>` elements of those columns and, for each of the first
    `rows_count` rows, the cells of those columns as one HTML fragment, which
    the page appends to the row it already holds. Columns are 0-based like
    rows_from; `rows_count` is the number of rows on the page, so the fragments
    line up with its `<tr>`s one to one.
    """
    cells = window_cells(window)
    start = max(0, int(cols_from))
    count = max(1, min(int(cols_count or MAX_INITIAL_COLS), 2000))
    nrows = max(1, min(int(rows_count or len(cells)), len(cells))) if cells else 0
    return {
        "colgroup": "".join(window_cols(window)[start:start + count]),
        "rows": ["".join(r[start:start + count]) for r in cells[:nrows]],
    }


def compose_page(window: dict, initial_rows: int = DEFAULT_INITIAL_ROWS,
                 download_href: str | None = None,
                 full_href: str | None = None,
                 initial_cols: int | None = None) -> str:
    """Build the preview page from a rendered window.

    Only the first `initial_rows` rows and the first `initial_cols` columns
    (initial_cols_for(initial_rows) by default) are inlined; the rest are
    fetched by the page as it is scrolled down or right. A 1,000 x 1,000
    window is a million cells — fine to hold on the server, far too much to
    hand a browser in one document.

    ``download_href``/``full_href`` are RELATIVE URLs (query-only) built by the
    endpoint, so they re-enter the same route through any proxy prefix. See
    download_link() for why these are real anchors rather than JS navigation.
    """
    rows = window["rows"]
    cells = window_cells(window)
    n_head = min(initial_rows, len(rows))
    if initial_cols is None:
        initial_cols = initial_cols_for(max(1, n_head))
    initial_cols = max(1, int(initial_cols))
    available_cols = max((len(r) for r in cells), default=0)
    loaded_cols = min(initial_cols, available_cols)
    head = "".join("<tr>" + "".join(r[:loaded_cols]) + "</tr>" for r in cells[:n_head])
    colgroup = "".join(window_cols(window)[:loaded_cols])
    total_rows, total_cols = window["total_rows"], window["total_cols"]
    shown_rows, shown_cols = window["shown_rows"], window["shown_cols"]
    filt = window.get("filter")

    # The link target is the same preview minus the selection. Same-tab is
    # right here — the destination is a page, not a file.
    if full_href:
        _clear_filter_link = (f'<a href="{html.escape(full_href, quote=True)}">'
                              'Show the full table</a>')
    else:
        _clear_filter_link = (
            '<a href="#" onclick="var u=new URL(window.location.href);'
            "u.searchParams.delete('selection');u.searchParams.delete('rows_from');"
            'window.location.href=u.toString();return false;">Show the full table</a>'
        )

    notice = ""
    if filt and filt.get("ignored"):
        notice += (
            '<div class="xlsx-filter xlsx-filter-warn">'
            f'<strong>Clade filter not applied:</strong> {html.escape(filt["ignored"])}. '
            f'{_clear_filter_link}</div>'
        )
        filt = None
    if filt:
        bits = (f'<strong>Filtered to a tree clade:</strong> '
                f'{filt["shown_samples"]:,} of {filt["total_samples"]:,} samples')
        # What the position count MEANS depends on whether a reference row was
        # found; claiming "no SNP in these samples" without one is the sentence
        # that made a lost clade-defining SNP invisible.
        if filt.get("reference_found", True):
            bits += (f' and {filt["locus_shown"]:,} of {filt["locus_total"]:,} '
                     'SNP positions — positions where every selected sample '
                     'matches the reference are hidden')
        else:
            bits += (f' and {filt["locus_shown"]:,} of {filt["locus_total"]:,} '
                     'positions — this sheet has no <code>root</code> reference '
                     'row, so positions are kept wherever a selected sample has '
                     'a call, NOT by difference from the reference')
        # A tip that resolved to no row takes its positions with it, so an
        # unmatched count is a statement about missing DATA, not just names.
        if filt.get("unmatched"):
            bits += (f'. <strong>{filt["unmatched"]:,} of the '
                     f'{filt["selected"]:,} selected samples were not found in '
                     'this table</strong> and are not represented here')
        if filt.get("dropped_ambiguous"):
            bits += (f'. {filt["dropped_ambiguous"]:,} row(s) whose name could '
                     'not be told apart from another sample were excluded')
        if window.get("kept_rows") and window.get("kept_cols"):
            bits += ('. <em>Download this clade</em> above saves exactly these '
                     'rows and columns, not the whole table')
        notice += f'<div class="xlsx-filter">{bits}. {_clear_filter_link}</div>'
    elif shown_rows < total_rows or shown_cols < total_cols:
        bits = []
        if shown_rows < total_rows:
            bits.append(f"the first {shown_rows:,} of {total_rows:,} rows")
        if shown_cols < total_cols:
            bits.append(f"the first {shown_cols:,} of {total_cols:,} columns")
        notice = (
            '<div class="xlsx-truncated">'
            f'<strong>Showing {" and ".join(bits)}.</strong> '
            f'The full sheet is {total_rows:,} x {total_cols:,} '
            f'({total_rows * total_cols:,} cells), more than a browser can lay '
            'out. Use <em>Download xlsx</em> above for the complete table.'
            '</div>'
        )

    # Appended to whatever else the page has to say, because it is orthogonal to
    # all of it: a table can be filtered, truncated, both or neither and still
    # have had links withheld. Silence here is what turned a naming collision
    # into "clicking a SNP does nothing, not even a hover".
    wnote = withheld_note(window.get("igv_withheld_stems") or {},
                          window.get("igv_withheld") or 0)
    if wnote:
        notice += f'<div class="xlsx-filter xlsx-filter-warn">{wnote}</div>'

    table_html = (f'<table class="xlsx" id="xlsxTable"><colgroup>{colgroup}'
                  f'</colgroup><tbody id="xlsxBody">{head}</tbody></table>')
    # The download follows the view. Saying so on the link is half the fix: the
    # complaint that started this was "the download does not work", and what had
    # actually happened was that a clade view handed back the whole group's
    # table under a label that promised nothing more specific.
    download_label = ("Download this clade (xlsx)"
                      if window.get("kept_rows") and window.get("kept_cols")
                      else "Download xlsx")
    return _PAGE_TEMPLATE.format(
        download_link=download_link(download_label, download_href),
        title=html.escape(window["title"]),
        filename=html.escape(window["filename"]),
        sheet=html.escape(window["sheet"]),
        rows=total_rows,
        cols=total_cols,
        notice=notice,
        style_css=window["style_css"],
        table=table_html,
        loaded=n_head,
        available=len(rows),
        loaded_cols=loaded_cols,
        available_cols=available_cols,
        project=html.escape(window["project"], quote=True),
        # json.dumps does NOT escape "<", so a cell value containing the literal
        # "</script>" ended the block early and everything after it was parsed as
        # HTML — stored XSS from a spreadsheet, same-origin with the whole API.
        # Escaping "</" as "<\/" is inert inside a JS string (it means "/") and
        # cannot terminate the element; "<!--" is escaped for the same reason.
        loci_json=_json_for_script(window["loci"]),
        sites_json=_json_for_script(window.get("sites") or {}),
        samples_json=_json_for_script(window["row_samples"]),
        table_kind=("vp1" if window.get("site_note") else "step2"),
        controls=view_controls(window.get("loci") or {},
                               window.get("row_samples") or [],
                               window.get("site_note") or ""),
    )


def xlsx_to_html(
    xlsx_path: Path,
    title: str | None = None,
    project: str | None = None,
    samples_with_bams: set[str] | None = None,
    samples_with_vcfs: set[str] | None = None,
    max_cells: int = DEFAULT_MAX_CELLS,
    max_rows: int = DEFAULT_MAX_ROWS,
    download_href: str | None = None,
    aliases=None,
    site_resolver=None,
    site_note: str = "",
) -> str:
    """Render the first (active) sheet of an xlsx file as a self-contained HTML page.

    When ``project`` is provided and the sheet looks like a vSNP3 variant-alignment
    table, variant cells (those with a colored fill) become clickable
    IGV-launch targets — clicking anywhere in the cell opens the row's
    sample in the IgvStandalone viewer at the cell's locus (additive
    across clicks).

    ``samples_with_bams`` (optional) is the set of step1 sample names for
    which a BAM exists on disk.

    ``samples_with_vcfs`` (optional) is the set of sample names that have
    an imported VCF in ``step2/vcf_database/`` (no BAM, calls-only IGV).

    A cell is clickable if the sample is in EITHER set; calls-only mode is
    indicated in the tooltip (and italics) when only the VCF is present.
    The cell renders plain/non-clickable only when the sample is in
    neither set (genuinely nothing to load).
    """
    xlsx_path = Path(xlsx_path)
    # Decide the renderer from the sheet's declared size, which read-only mode
    # answers without reading any cells. Anything of ordinary size keeps the
    # full-fidelity path below, byte for byte as before; only sheets that the
    # old path could not open at all take the streaming route.
    try:
        total_rows, total_cols = sheet_extent(xlsx_path)
    except Exception:
        total_rows = total_cols = 0
    if total_rows * total_cols > STREAM_ABOVE_CELLS:
        return compose_page(render_window(
            xlsx_path, total_rows, total_cols, title, project,
            samples_with_bams, samples_with_vcfs, max_cells, max_rows,
            aliases=aliases,
        ))

    known_stems = _union_stems(samples_with_bams, samples_with_vcfs)
    wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=False)
    ws = wb.active
    dxfs = list(wb._differential_styles.styles) if hasattr(wb, "_differential_styles") else []
    cf_extras = _build_cf_extras(ws, dxfs)
    vtable = _detect_variant_table(ws) if project else None

    # Pre-compute merged-cell map: anchor coordinate → (rowspan, colspan);
    # all other cells in the merge get skipped.
    merge_anchors: dict[str, tuple[int, int]] = {}
    merged_skip: set[str] = set()
    for mr in ws.merged_cells.ranges:
        anchor = ws.cell(row=mr.min_row, column=mr.min_col).coordinate
        merge_anchors[anchor] = (mr.max_row - mr.min_row + 1, mr.max_col - mr.min_col + 1)
        for r in range(mr.min_row, mr.max_row + 1):
            for c in range(mr.min_col, mr.max_col + 1):
                coord = ws.cell(row=r, column=c).coordinate
                if coord != anchor:
                    merged_skip.add(coord)

    # Column widths — openpyxl stores column-range widths under a single
    # anchor key with `.min` / `.max` spanning the range (e.g. one entry on
    # `B` covers cols 2..52). Resolve to a per-column-index map first, then
    # emit the <colgroup>. Excel char-units → px is ~7 for Calibri 11pt.
    col_widths_units: dict[int, float] = {}
    for _letter, dim in ws.column_dimensions.items():
        if dim.width is None:
            continue
        lo = dim.min if dim.min is not None else 1
        hi = dim.max if dim.max is not None else lo
        for ci in range(lo, hi + 1):
            col_widths_units[ci] = float(dim.width)
    default_width_units = (
        float(ws.sheet_format.defaultColWidth)
        if ws.sheet_format and ws.sheet_format.defaultColWidth
        else 8.43  # Excel's documented default
    )
    colgroup_parts: list[str] = []
    for col_idx in range(1, ws.max_column + 1):
        w_units = col_widths_units.get(col_idx, default_width_units)
        width_px = max(int(round(w_units * 7)), 16)  # never collapse a column to invisible
        colgroup_parts.append(f'<col style="width: {width_px}px">')

    # Frozen panes: openpyxl exposes ws.freeze_panes as the top-left of the
    # *unfrozen* area, e.g. "B2" means row 1 + col A are frozen.
    freeze_row, freeze_col = 0, 0
    if ws.freeze_panes:
        try:
            anchor_cell = ws[ws.freeze_panes]
            freeze_row = anchor_cell.row - 1
            freeze_col = anchor_cell.column - 1
        except Exception:
            freeze_row, freeze_col = 0, 0

    rows_html: list[str] = []
    # One entry per emitted <tr>, aligned by construction (appended in the same
    # loop): the sample stem for a sample row, "" for everything else. This is
    # what lets the view aids (colour marks, the identical-position toggle)
    # tell a sample row from root/MQ/annotation on this path too.
    row_samples_full: list[str] = []
    for row in ws.iter_rows():
        if not row:
            continue
        # Per-row height. Excel stores row height in points (1pt ≈ 1.333px).
        row_idx = row[0].row
        # The on-disk stem, not the label printed in column 1. These two are
        # the same only while the reference's metadata leaves the sample's id
        # alone; when it rewrites it (`EPI-ISL-19152935` reported as
        # `GISAID-19152935_…`) the label names no sample, and this array is
        # what the page's IGV launcher clicks with. The cell-level decision a
        # few lines down had always resolved the label — so on this path a cell
        # could be drawn as clickable and then open nothing. Resolved once per
        # row and shared with that decision.
        row_label = vtable["samples"].get(row_idx, "") if vtable else ""
        row_stem_here = (_canonical_stem(row_label, known_stems, aliases=aliases)
                         if row_label else "")
        row_samples_full.append(row_stem_here)
        row_dim = ws.row_dimensions.get(row_idx)
        row_style = ""
        if row_dim and row_dim.height:
            row_style = f' style="height: {int(round(row_dim.height * 1.333))}px"'
        rows_html.append(f"<tr{row_style}>")
        for cell in row:
            if cell.coordinate in merged_skip:
                continue
            inline_parts = [_cell_inline_style(cell)] if _cell_inline_style(cell) else []
            cf_frags = cf_extras.get(cell.coordinate)
            if cf_frags:
                # CF wins over direct cell styles for the properties it sets,
                # so put it last (later declarations override).
                inline_parts.extend(cf_frags)
            inline = "; ".join(inline_parts)
            attrs = ""
            if cell.coordinate in merge_anchors:
                rs, cs = merge_anchors[cell.coordinate]
                if rs > 1:
                    attrs += f' rowspan="{rs}"'
                if cs > 1:
                    attrs += f' colspan="{cs}"'
            # Class bundle: sticky pane hints + rotation
            classes = []
            if cell.row <= freeze_row:
                classes.append("xlsx-sticky-top")
            if cell.column <= freeze_col:
                classes.append("xlsx-sticky-left")
            rot_class = _cell_rotation_class(cell)
            if rot_class:
                classes.append(rot_class)
            if classes:
                attrs += f' class="{" ".join(classes)}"'
            value = _format_cell_value(cell)
            # Cascade-table IGV launch: only on variant cells in a detected
            # variant-alignment table when a project context is available. A "variant"
            # here is any cell in the data area with a resolved background
            # color (direct fill or conditional formatting) — that's the
            # visible signal vSNP3 uses to mark a call that differs from root.
            # The whole variant cell becomes a clickable IGV-launch target
            # (cell_inner wraps the value in an anchor); other cells render
            # their value bare.
            cell_inner = value
            cell_locus, cell_note = None, ""
            if (
                vtable
                and cell.row in vtable["samples"]
                and cell.column in vtable["positions"]
                and any("background-color" in p for p in inline_parts)
            ):
                site = vtable["positions"][cell.column]
                cell_locus = _igv_locus(site)
                if not cell_locus and site_resolver and row_stem_here:
                    hit = site_resolver(row_stem_here, site)
                    if hit:
                        cell_locus, cell_note = hit
            if cell_locus:
                # Resolved once for the row above; the same stem decides
                # loadability, the IGV track id and the row's entry in SAMPLES.
                row_stem = row_stem_here
                has_bam = samples_with_bams is None or row_stem in samples_with_bams
                has_vcf = samples_with_vcfs is not None and row_stem in samples_with_vcfs
                # Loadable if either source is present (default-loadable when
                # caller didn't supply sets).
                this_loadable = (
                    samples_with_bams is None and samples_with_vcfs is None
                ) or has_bam or has_vcf
                this_calls_only = (not has_bam) and has_vcf
                cell_inner = _igv_cell_html(
                    value,
                    project=project,
                    this_stem=row_stem,
                    locus=cell_locus,
                    this_loadable=this_loadable,
                    this_calls_only=this_calls_only,
                    note=cell_note,
                )
                classes.append("xlsx-variant")
                # Re-emit class attr — `attrs` already had it baked in above
                # for sticky/rotation classes, so replace rather than append.
                attrs = re.sub(r'\s+class="[^"]*"', "", attrs)
                attrs += f' class="{" ".join(classes)}"'
            style_attr = f' style="{inline}"' if inline else ""
            rows_html.append(f"<td{attrs}{style_attr}>{cell_inner}</td>")
        rows_html.append("</tr>")

    display_title = html.escape(title or xlsx_path.name)
    colgroup = "<colgroup>" + "".join(colgroup_parts) + "</colgroup>"
    table_html = ('<table class="xlsx" id="xlsxTable">' + colgroup
                  + '<tbody id="xlsxBody">' + "".join(rows_html)
                  + "</tbody></table>")

    # The view aids resolve a cell by its DOM position, which matches sheet
    # coordinates only while nothing is merged — a merge removes cells and
    # shifts every index after it. vSNP3 tables never merge; a sheet that does
    # simply renders without the aids (loci/samples stay empty, so the page
    # offers no controls rather than mismapped ones). IGV launching is
    # unaffected either way: on this path every variant cell carries its own
    # anchor, which the delegated handler deliberately leaves alone.
    aids_ok = vtable is not None and not merged_skip and not merge_anchors
    loci_map = ({str(c): locus for c, locus in vtable["positions"].items()
                 if _igv_locus(locus)}
                if aids_ok else {})
    sites_map = ({str(c): site for c, site in vtable["positions"].items()}
                 if aids_ok else {})
    samples_list = row_samples_full if aids_ok else []

    # The full-fidelity path styles every cell inline and gives each variant
    # cell its own anchor, so it needs no style palette and has nothing to page
    # through — the lazy-loading and delegated-click machinery simply sits idle.
    page = _PAGE_TEMPLATE.format(
        download_link=download_link("Download xlsx", download_href),
        title=display_title,
        filename=html.escape(xlsx_path.name),
        sheet=html.escape(ws.title or "Sheet1"),
        rows=ws.max_row,
        cols=ws.max_column,
        notice="",
        style_css="",
        table=table_html,
        loaded=0,
        available=0,
        loaded_cols=0,
        available_cols=0,
        project=html.escape(project or "", quote=True),
        loci_json=json.dumps(loci_map),
        sites_json=json.dumps(sites_map),
        samples_json=json.dumps(samples_list),
        table_kind=("vp1" if site_note else "step2"),
        controls=view_controls(loci_map, samples_list, site_note),
    )
    return page


_MESSAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{
    --ink: #1a2536; --muted: #6a7585; --line: #d4ccb8;
    --bg: #f6f3ec; --panel: #fbf9f3;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; min-height: 100%; background: var(--bg);
    color: var(--ink); font-family: 'IBM Plex Sans', system-ui, sans-serif;
    line-height: 1.55; }}
  .tl-bar {{ background: var(--panel); border-bottom: 1px solid var(--line);
    padding: 10px 20px; font-size: 13px; color: var(--muted);
    font-family: 'IBM Plex Mono', ui-monospace, monospace; }}
  .tl-wrap {{ max-width: 640px; margin: 0 auto; padding: 48px 24px; }}
  h1 {{ font-size: 19px; font-weight: 650; margin: 0 0 12px; }}
  p {{ font-size: 15px; margin: 0; }}
  .tl-note {{ font-size: 13px; color: var(--muted); margin-top: 18px; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --ink: #e8edf2; --muted: #98a4b3; --line: #2d3d47;
      --bg: #0f171d; --panel: #17222b; }}
  }}
</style>
</head>
<body>
{bar}
<div class="tl-wrap">
  <h1>{heading}</h1>
  <p>{body}</p>
  {hint}
</div>
</body>
</html>
"""


_TOO_LARGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{
    --ink: #1a2536; --muted: #6a7585; --line: #d4ccb8;
    --bg: #f6f3ec; --panel: #fbf9f3; --accent: #b85a3e;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; min-height: 100%; background: var(--bg);
    color: var(--ink); font-family: 'IBM Plex Sans', system-ui, sans-serif;
    line-height: 1.55; }}
  .tl-bar {{ background: var(--panel); border-bottom: 1px solid var(--line);
    padding: 10px 20px; font-size: 13px; color: var(--muted);
    font-family: 'IBM Plex Mono', ui-monospace, monospace; }}
  .tl-wrap {{ max-width: 760px; margin: 0 auto; padding: 40px 24px 64px; }}
  h1 {{ font-size: 21px; font-weight: 650; margin: 0 0 12px; letter-spacing: -0.01em; }}
  .tl-lede {{ font-size: 15px; margin: 0 0 6px; }}
  .tl-dims {{ font-size: 13px; color: var(--muted);
    font-family: 'IBM Plex Mono', ui-monospace, monospace; margin: 0 0 28px; }}
  .tl-route {{ background: var(--panel); border: 1px solid var(--line);
    border-radius: 10px; padding: 18px 20px; margin: 0 0 14px; }}
  .tl-route h2 {{ font-size: 15px; font-weight: 650; margin: 0 0 6px; }}
  .tl-route p {{ font-size: 14px; margin: 0 0 14px; color: #2c3a4d; }}
  .tl-btn {{ display: inline-block; background: var(--accent); color: #fff;
    text-decoration: none; font-size: 14px; font-weight: 600;
    padding: 8px 16px; border-radius: 7px; }}
  .tl-btn:hover {{ filter: brightness(1.07); }}
  .tl-note {{ font-size: 12.5px; color: var(--muted); margin-top: 10px;
    font-family: 'IBM Plex Mono', ui-monospace, monospace; }}
  .tl-note code {{ font-size: 12px; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --ink: #e8edf2; --muted: #98a4b3; --line: #2d3d47;
      --bg: #0f171d; --panel: #17222b; --accent: #d4744f; }}
    .tl-route p {{ color: #cbd5df; }}
  }}
</style>
</head>
<body>
<div class="tl-bar">{filename}</div>
<div class="tl-wrap">
  <h1>{heading}</h1>
  <p class="tl-lede">{lede}</p>
  <p class="tl-dims">{dims}</p>

  <div class="tl-route">
    <h2>Open it in a spreadsheet application</h2>
    <p>Excel, LibreOffice Calc and OpenOffice Calc all handle sheets this size,
       with the conditional formatting intact.</p>
    <a class="tl-btn" href="{download_url}">Download the spreadsheet</a>
  </div>

  <div class="tl-route">
    <h2>{tree_lead}</h2>
    <p>{tree_body}</p>
    {tree_block}
  </div>
</div>
</body>
</html>
"""


_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  :root {{
    --xlsx-border: #d4ccb8;
    --xlsx-header-bg: #fbf9f3;
    --xlsx-text: #1a2536;
    --xlsx-muted: #6a7585;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; height: 100%; background: #f6f3ec; color: var(--xlsx-text); font-family: 'IBM Plex Sans', system-ui, sans-serif; }}
  .xlsx-bar {{
    position: sticky; top: 0; z-index: 10;
    background: var(--xlsx-header-bg);
    border-bottom: 1px solid var(--xlsx-border);
    padding: 10px 20px;
    display: flex; align-items: baseline; gap: 18px; flex-wrap: wrap;
  }}
  .xlsx-truncated {{
    margin: 0; padding: 10px 20px;
    background: #fff5e0; border-bottom: 1px solid #e6c98a;
    color: #4a3a12; font-size: 13px; line-height: 1.5;
  }}
  /* Clade-filtered view (opened from the tree viewer): green = a deliberate
     subset, distinct from the amber too-big-to-show truncation above. */
  .xlsx-filter {{
    margin: 0; padding: 10px 20px;
    background: #e9f2e7; border-bottom: 1px solid #a9c6a2;
    color: #1e3a1a; font-size: 13px; line-height: 1.5;
  }}
  .xlsx-filter a {{ color: #b85a3e; }}
  .xlsx-filter-warn {{
    background: #fff5e0; border-bottom: 1px solid #e6c98a; color: #4a3a12;
  }}
  /* Written only when a launch actually failed — a click that opens nothing has
     to say so somewhere the user is already looking. */
  .xlsx-igv-note {{
    padding: 10px 20px; background: #fdecea; border-bottom: 1px solid #e6a8a0;
    color: #5a1d16; font-size: 13px; line-height: 1.5;
  }}
  .xlsx-bar .filename {{ font-weight: 600; font-size: 14px; }}
  .xlsx-bar .meta {{ color: var(--xlsx-muted); font-size: 12px; font-family: 'IBM Plex Mono', monospace; }}
  .xlsx-bar a {{ color: #b85a3e; text-decoration: none; font-size: 13px; }}
  .xlsx-bar a:hover {{ text-decoration: underline; }}
  .xlsx-wrap {{ padding: 16px 20px; overflow: auto; }}
  table.xlsx {{
    border-collapse: collapse;
    background: white;
    font-size: 13px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.06);
    table-layout: fixed;  /* honor <colgroup> widths */
  }}
  table.xlsx td {{
    padding: 2px 4px;
    border: 1px solid #eee;  /* light default; cell inline styles override */
    white-space: nowrap;
    vertical-align: middle;
    text-align: center;
    overflow: visible;  /* let rotated annotation rows extend past the row when needed */
  }}
  /* Sample-name column (anchored at first column) should left-align its long
     identifiers rather than centering. */
  table.xlsx td:first-child {{ text-align: left; padding-left: 8px; }}
  .xlsx-sticky-top {{ position: sticky; top: 0; z-index: 2; background: var(--xlsx-header-bg); }}
  .xlsx-sticky-left {{ position: sticky; left: 0; z-index: 1; background: var(--xlsx-header-bg); }}
  .xlsx-sticky-top.xlsx-sticky-left {{ z-index: 3; }}
  /* Excel text-rotation: 1..90 = bottom-to-top read; 91..180 = top-to-bottom. */
  .xlsx-rot-up, .xlsx-rot-down, .xlsx-rot-stacked {{
    white-space: nowrap;
    vertical-align: bottom;
    text-align: left;
    padding: 4px 1px;  /* tight horizontal — narrow column is already the rotated text height */
  }}
  .xlsx-rot-up {{ writing-mode: vertical-rl; transform: rotate(180deg); }}
  .xlsx-rot-down {{ writing-mode: vertical-rl; }}
  .xlsx-rot-stacked {{ writing-mode: vertical-rl; text-orientation: upright; }}
  /* IGV launch on variant cells: the whole colored cell is clickable.
     The anchor fills the cell and inherits color/alignment so the
     nucleotide letter reads normally; a hover outline signals the cell
     is a launch target. */
  td.xlsx-variant {{ position: relative; padding: 0; }}
  td.xlsx-variant a.xlsx-igv-cell {{
    display: block;
    width: 100%;
    height: 100%;
    padding: 2px 4px;
    box-sizing: border-box;
    color: inherit;
    text-align: inherit;
    text-decoration: none;
    cursor: pointer;
    min-height: 1em;
  }}
  td.xlsx-variant a.xlsx-igv-cell:hover {{
    outline: 2px solid rgba(15, 22, 33, 0.6);
    outline-offset: -2px;
  }}
  /* Calls-only — sample is loadable but has only the VCF, no BAM; italic
     hints that this click won't produce a reads pile-up. */
  td.xlsx-variant a.xlsx-igv-cell.xlsx-igv-calls-only {{ font-style: italic; }}
  /* Disabled — sample has neither BAM nor imported VCF; render the value
     plain (not clickable). Tooltip explains why. */
  td.xlsx-variant span.xlsx-igv-disabled {{
    display: block;
    padding: 2px 4px;
    cursor: default;
  }}
  /* Cheap variant cells (streaming renderer): the whole <td> is the launch
     target, so it needs no inner anchor at all. The sample comes from the
     row's first cell and the locus from the header row, both resolved by the
     delegated click handler below. */
  td.xlsx-variant {{ cursor: pointer; }}
  td.xlsx-variant:hover {{
    outline: 2px solid rgba(15, 22, 33, 0.6);
    outline-offset: -2px;
  }}
  td.xlsx-igv-calls-only {{ font-style: italic; }}
  td.xlsx-igv-none {{ cursor: default; }}
  #xlsxMore {{
    padding: 10px 20px; font-size: 13px; color: var(--xlsx-muted);
  }}
  #xlsxMore button {{
    font: inherit; padding: 4px 10px; cursor: pointer;
  }}
  /* View aids in the bar: the identical-position toggle and the colour hint. */
  .xlsx-ctl {{ font-size: 12.5px; white-space: nowrap; }}
  .xlsx-ctl input {{ vertical-align: -2px; margin: 0 4px 0 0; }}
  .xlsx-ctl-off {{ color: var(--xlsx-muted); }}
  .xlsx-ctl-note {{ font-size: 12px; color: var(--xlsx-muted); }}
  /* Cells that toggle a colour mark: sample names and position headers. */
  td.xlsx-hl-target {{ cursor: pointer; }}
  td.xlsx-hl-target:hover {{
    outline: 2px dashed rgba(15, 22, 33, 0.45);
    outline-offset: -2px;
  }}
  /* Filter positions: header clicks pick positions for the group's filter. */
  .xlsx-flt-btn {{ font: inherit; font-size: 12.5px; padding: 1px 10px; cursor: pointer; }}
  .xlsx-flt-btn[aria-pressed="true"] {{ background: #b85a3e; border-color: #b85a3e; color: #fff; }}
  .xlsx-flt {{ flex-basis: 100%; font-size: 12.5px; line-height: 1.5;
    padding: 6px 0 2px; border-top: 1px dashed var(--xlsx-border); }}
  .xlsx-flt[hidden] {{ display: none; }}
  .xlsx-flt .flt-row {{ display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap; margin: 2px 0; }}
  .xlsx-flt label {{ white-space: nowrap; }}
  .xlsx-flt button {{ font: inherit; padding: 2px 10px; cursor: pointer; }}
  .xlsx-flt .flt-chips {{ display: block; max-height: 4.8em; overflow-y: auto; }}
  .xlsx-flt .flt-chip {{ display: inline-block; margin: 1px 4px 1px 0; padding: 0 5px;
    font-family: ui-monospace, Menlo, monospace; font-size: 11.5px; cursor: pointer;
    background: #f6d6cc; border: 1px solid #b85a3e; border-radius: 3px; }}
  .xlsx-flt .flt-why {{ flex: 1 1 320px; min-width: 200px; font: inherit; padding: 2px 6px; }}
  .xlsx-flt .flt-status {{ color: #1e3a1a; }}
  .xlsx-flt .flt-status.err {{ color: #9a2a12; }}
  body.xlsx-flt-on #xlsxBody td.xlsx-hl-target {{ cursor: copy; }}
  /* Per-cell styles, deduplicated into classes — the same handful of fills and
     fonts repeat across every cell of these tables. */
  {style_css}
</style>
</head>
<body>
<div class="xlsx-bar">
  <span class="filename">{filename}</span>
  <span class="meta">sheet: {sheet} · {rows} rows × {cols} cols</span>
  {controls}
  <span style="margin-left: auto;">{download_link}<span id="xlsxDfDlWrap" hidden> · <a id="xlsxDfDl" href="#" target="_blank" rel="noopener" title="The reference&#39;s defining-SNP filter workbook (*_define_filter.xlsx) as it is now: the file the next Step 2 run reads, and the one the Reference Editor&#39;s Define Filter Download gives.">Download define filter</a></span></span>
  <div id="xlsxFlt" class="xlsx-flt" hidden></div>
</div>
{notice}
<div id="xlsxIgvNote" class="xlsx-igv-note" style="display:none"></div>
<div class="xlsx-wrap" id="xlsxWrap">
{table}
</div>
<div id="xlsxMore"></div>
<script>
// IGV launcher for cascade-table variant cells. First click opens an IGV tab;
// later clicks reuse it additively (postMessage tells IgvStandalone to add any
// new samples and navigate to the new locus).
//
// Every failure here used to be silent, which is the whole reason "I click a
// SNP and no tab opens" was so hard to pin down. Three of them:
//
//  1. postMessage into a STALE handle. `w.closed` is false for a tab that is
//     still open but no longer running this app — which is routine under Open
//     OnDemand, where the URL carries the compute node and port and both change
//     when the session is recycled. The message went nowhere, we returned as if
//     delivered, and nothing happened at all. The viewer now has to ACKNOWLEDGE
//     it; if no ack arrives we treat the handle as dead and open a fresh tab.
//  2. `window.open` returning null when a pop-up blocker refuses. Never
//     checked, so the click did nothing and said nothing. Now reported.
//  3. The new tab was never focused, so on setups that open it in the
//     background the user's answer is still "nothing happened".
(function() {{
  var ACK_MS = 700;

  window.addEventListener("message", function(ev) {{
    if (ev.origin !== window.location.origin) return;
    if (ev.data && ev.data.type === "vsnpIgvAck") window.__vsnpIgvAck = true;
  }});

  function say(msg) {{
    var el = document.getElementById("xlsxIgvNote");
    if (!el) return;
    el.textContent = msg;
    el.style.display = msg ? "block" : "none";
  }}

  function openFresh(url) {{
    // A NAMED target reuses a tab called "vsnp_igv" anywhere in this browser
    // session, including one left over from an earlier OOD session pointing at
    // a node and port that no longer exist. That reuse is wanted when the tab
    // is live and is why the name is here; the ack check above is what stops it
    // being a dead end when it is not.
    var win = window.open(url, "vsnp_igv");
    window.__vsnpIgvWin = win;
    if (!win) {{
      say("Your browser blocked the IGV window. Allow pop-ups for this site, "
          + "then click the cell again. (Ctrl- or Cmd-click opens it directly.)");
      return;
    }}
    say("");
    try {{ win.focus(); }} catch (e) {{ /* focus is a courtesy, not a requirement */ }}
  }}

  window.__vsnpLaunchIgv = function(url) {{
    var w = window.__vsnpIgvWin;
    if (w && !w.closed) {{
      window.__vsnpIgvAck = false;
      var sent = false;
      try {{
        w.postMessage({{ type: "vsnpIgvLaunch", url: url }}, window.location.origin);
        sent = true;
        w.focus();
      }} catch (e) {{ sent = false; }}
      if (sent) {{
        setTimeout(function() {{
          if (!window.__vsnpIgvAck) {{
            window.__vsnpIgvWin = null;
            openFresh(url);
          }}
        }}, ACK_MS);
        return;
      }}
    }}
    openFresh(url);
  }};
}})();

// ---------------------------------------------------------------------------
// Delegated variant-cell clicks, view aids, and load-as-you-scroll.
//
// The delegation exists because a cascade table is far too big to hand the
// browser at once. Giving every variant cell its own <a href onclick title
// target> cost ~450 bytes a cell, which capped the preview at ~24 columns of a
// 10,001-column table. A cell now carries only a class; the sample is read from
// its row's first cell and the locus from the header row, so one listener on
// the table resolves any cell from its position.
(function() {{
  var LOCI = {loci_json};        // column index (1-based) -> "contig:pos"
  // Every site column's header, whether or not it is an IGV locus: a VP1
  // amino-acid column is `MG983720:aa54`, a residue on a real genome but no
  // place IGV can go to. The cleanup tools pick columns by header, so they
  // read this; IGV reads LOCI, which stays coordinates only.
  var SITES = {sites_json};
  // The header of site column c, for everything but IGV.
  function siteAt(c) {{ return SITES[String(c)] || LOCI[String(c)] || ""; }}
  var SAMPLES = {samples_json};  // row index (0-based, incl. header) -> stem
  var PROJECT = "{project}";
  // "step2" for a vSNP3 comparison table, "vp1" for a VP1 tree run's
  // site table. It decides which cleanup tools the bar offers and which
  // list they write to; the two share every other line of this page.
  var TABLE_KIND = "{table_kind}";
  var loaded = {loaded}, available = {available};                 // rows
  var loadedCols = {loaded_cols}, availableCols = {available_cols};  // columns
  var body = document.getElementById("xlsxBody");
  var more = document.getElementById("xlsxMore");
  var table = document.getElementById("xlsxTable");
  if (!body || !table) return;

  table.addEventListener("click", function(ev) {{
    // Full-fidelity pages give every variant cell its own anchor (and every
    // no-data cell an explanatory span). Those cells answer for themselves;
    // acting here as well would launch IGV twice per click — or once for a
    // sample whose cell was deliberately left unclickable.
    if (ev.target.closest && ev.target.closest("a, .xlsx-igv-disabled")) return;
    var td = ev.target.closest ? ev.target.closest("td") : null;
    if (!td || !td.classList.contains("xlsx-variant")) return;
    var tr = td.parentNode;
    // Row index within the whole table, so SAMPLES lines up after lazy loads.
    var rowIdx = tr.rowIndex;
    var colIdx = td.cellIndex + 1;
    var sample = SAMPLES[rowIdx];
    // A cell that carries its own locus (a VP1 table, mapped per sample)
    // wins over the column's entry, which such a table does not have.
    var locus = td.getAttribute("data-locus") || LOCI[String(colIdx)];
    if (!sample || !locus) return;
    var url = "../../../?view=igv&tracks=" + encodeURIComponent(PROJECT + ":" + sample)
            + "&locus=" + encodeURIComponent(locus);
    // Modifier-click keeps the browser's own "open in a new tab" behaviour.
    if (ev.metaKey || ev.ctrlKey || ev.shiftKey) {{ window.open(url, "_blank"); return; }}
    window.__vsnpLaunchIgv(url);
  }});

  // ---- colour marks -------------------------------------------------------
  // Click a sample name to mark its row, a position header to mark its
  // column — the table's version of the tree viewer's "Colour it", in the
  // same palette. Marks are nth-child CSS rules rather than edits to cells:
  // rows that lazy-load later pick their marks up on arrival, and a column
  // mark costs one rule instead of one edit per cell. The marks are drawn as
  // lane edges and a tinted name/header cell, never as cell fills — in these
  // tables the fill IS the data (it says which base was called), and a mark
  // that painted over it would cost exactly the information being compared.
  var PALETTE = ["#1f77b4", "#d95f02", "#2ca02c", "#9467bd",
                 "#8c564b", "#e7298a", "#17becf", "#bcbd22"];
  var hlRows = new Map(), hlCols = new Map(), hlNext = 0;
  var hlStyle = document.createElement("style");
  document.head.appendChild(hlStyle);
  var clearLink = document.getElementById("xlsxHlClear");

  function tintOf(hex) {{
    var mix = function(v) {{ return Math.round(255 - (255 - v) * 0.25); }};
    return "rgb(" + mix(parseInt(hex.slice(1, 3), 16))
         + "," + mix(parseInt(hex.slice(3, 5), 16))
         + "," + mix(parseInt(hex.slice(5, 7), 16)) + ")";
  }}

  function renderMarks() {{
    var css = [];
    hlRows.forEach(function(colour, r) {{
      var tr = "#xlsxBody tr:nth-child(" + (r + 1) + ")";
      css.push(tr + " td {{ box-shadow: inset 0 2px 0 0 " + colour
               + ", inset 0 -2px 0 0 " + colour + "; }}");
      css.push(tr + " td:first-child {{ background-color: " + tintOf(colour)
               + "; box-shadow: inset 3px 0 0 0 " + colour + "; }}");
    }});
    hlCols.forEach(function(colour, c) {{
      css.push("#xlsxBody td:nth-child(" + c + ") {{ box-shadow: inset 2px 0 0 0 "
               + colour + ", inset -2px 0 0 0 " + colour + "; }}");
      css.push("#xlsxBody tr:first-child td:nth-child(" + c
               + ") {{ background-color: " + tintOf(colour)
               + "; box-shadow: inset 0 3px 0 0 " + colour + "; }}");
    }});
    hlStyle.textContent = css.join(" ");
    if (clearLink) clearLink.style.display = (hlRows.size || hlCols.size) ? "" : "none";
  }}

  function toggleMark(map, key) {{
    if (map.has(key)) map.delete(key);
    else {{ map.set(key, PALETTE[hlNext++ % PALETTE.length]); }}
    renderMarks();
  }}

  if (clearLink) clearLink.addEventListener("click", function(ev) {{
    ev.preventDefault();
    hlRows.clear(); hlCols.clear(); hlNext = 0;
    renderMarks();
  }});

  table.addEventListener("click", function(ev) {{
    if (ev.target.closest && ev.target.closest("a")) return;
    var td = ev.target.closest ? ev.target.closest("td") : null;
    if (!td) return;
    var tr = td.parentNode;
    if (tr.rowIndex === 0 && siteAt(td.cellIndex + 1)) {{
      if (!headerPick(td.cellIndex + 1, ev.shiftKey)) toggleMark(hlCols, td.cellIndex + 1);
    }} else if (td.cellIndex === 0 && SAMPLES[tr.rowIndex]) {{
      if (!samplePick(tr.rowIndex, ev.shiftKey)) toggleMark(hlRows, tr.rowIndex);
    }}
  }});

  // The clickable name/header cells say so on hover. Applied to rows and
  // header cells as they arrive — markTargets() starts where the previous
  // call stopped, in both directions.
  var markedTo = 0, markedCols = 0;
  function markTargets() {{
    var rows = body.rows;
    if (!rows.length) return;
    var hdr = rows[0].cells;
    for (var c = markedCols; c < hdr.length; c++) {{
      if (siteAt(c + 1)) {{
        hdr[c].classList.add("xlsx-hl-target");
        hdr[c].title = headerTitle(c + 1);
      }}
    }}
    markedCols = hdr.length;
    for (var r = Math.max(markedTo, 1); r < rows.length; r++) {{
      if (SAMPLES[r] && rows[r].cells.length) {{
        rows[r].cells[0].classList.add("xlsx-hl-target");
        rows[r].cells[0].title = sampleTitle(r);
      }}
    }}
    markedTo = rows.length;
  }}
  markTargets();

  // ---- edits to the reference from this table -----------------------------
  // Three modes share one panel, picked with the buttons in the bar:
  //   "filter"  — click position headers; they go under this table's group in
  //               the reference's defining-SNP workbook (or under its All
  //               column), so the next Step 2 run leaves them out.
  //   "define"  — click ONE position header and name a new group; a new
  //               column (row 1 the position, row 2 the name) is added.
  //   "samples" — click sample names; they go on the reference's
  //               remove_from_analysis list.
  // The server works out the reference, file and group from where this table
  // sits; the page only says what was picked. The rationale is typed into the
  // panel, never asked for in a pop-up: a browser that declines to show one
  // answers "cancelled" without showing anything, and the edit silently did
  // nothing (2026-11-18).
  var fltBtn = document.getElementById("xlsxFltBtn");
  var defBtn = document.getElementById("xlsxDefBtn");
  var smpBtn = document.getElementById("xlsxSmpBtn");
  var fltBox = document.getElementById("xlsxFlt");
  var TABLE_PATH = new URL(window.location.href).searchParams.get("path") || "";
  var IS_VP1 = TABLE_KIND === "vp1";
  // beside this page: /api/projects/<p>/
  var fltApi = IS_VP1 ? "vp1-table-filter" : "snp-table-filter";
  var fltMode = "", fltOn = false, flt = null, fltToAll = false, fltLast = null;
  var fltBusy = false, fltTimer = null, fltStatus = "", fltStatusErr = false;
  var fltRationale = "", fltLock = "";
  var picked = new Map();            // filter: column (1-based) -> locus
  var defCol = null, defName = "", defCopy = true;          // define
  // VP1 define: the base that defines the group, and what is called at the
  // picked site. A Step 2 defining SNP is a position in a workbook the run
  // reads per group; a VP1 group is a position AND the base there, so the
  // page offers the bases this table actually carries rather than taking one
  // on trust.
  var defState = "", defStates = null, defStatesFor = "", defStatesErr = "";
  var pickedRows = new Map();        // samples: row index -> {{stem, label}}
  var listedCols = [], listedRows = [];
  var fltStyle = document.createElement("style");
  document.head.appendChild(fltStyle);
  var none = function() {{ return false; }};
  var inGroup = none, inAll = none, removedSet = {{}};
  var MODE_TITLE = {{ filter: "Filter positions", define: "Add a defining SNP", samples: "Filter samples" }};
  if (IS_VP1) {{
    // The same three buttons, with the same names as on a Step 2 table.
    // They named what the VP1 list does ("leave positions out", "leave taxa
    // out") rather than what the user came looking for: someone
    // who cleans up a vSNP table knows "filter positions" and "filter
    // samples", and a second vocabulary for the same act helps nobody
    // (Tod, 2026-12-23). What differs \u2014 the list is the project's, not the
    // reference's \u2014 the panel says in full when it opens.
    if (fltBtn) {{
      fltBtn.title = "Pick site headers on this table and filter them out of "
        + "this project's VP1 tables. The alignment and the tree keep them.";
    }}
    if (defBtn) {{
      defBtn.title = "Click one site header on this table and name a group "
        + "defined by the base there: this project's VP1 run then also writes "
        + "that group's own tables, of the rows carrying it.";
    }}
    if (smpBtn) {{
      smpBtn.title = "Pick names on this table \u2014 a sample, a lineage "
        + "genome or a GenBank record \u2014 and drop them from this project's "
        + "VP1 alignment, tree and tables when it is next rebuilt.";
    }}
  }}

  function esc(s) {{
    return String(s == null ? "" : s).replace(/[&<>"]/g, function(ch) {{
      return {{ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }}[ch];
    }});
  }}

  // vsnp3 matches a single listed position as text and expands a range by
  // its numbers (commas allowed), so "already filtered" is decided the same way.
  function parseEntry(e) {{
    e = String(e);
    var i = e.lastIndexOf(":");
    if (i < 1) return null;
    var m = /^(\\d[\\d,]*)(?:-(\\d[\\d,]*))?$/.exec(e.slice(i + 1).trim());
    if (!m) return null;
    var a = parseInt(m[1].replace(/,/g, ""), 10);
    var b = m[2] ? parseInt(m[2].replace(/,/g, ""), 10) : a;
    return {{ chrom: e.slice(0, i).trim(), a: a, b: b, range: !!m[2] }};
  }}
  function coverTest(entries) {{
    var exact = {{}}, ranges = [];
    (entries || []).forEach(function(e) {{
      var p = parseEntry(e);
      if (p && p.range) ranges.push(p); else exact[String(e).trim()] = true;
    }});
    if (!ranges.length && !Object.keys(exact).length) return none;
    return function(locus) {{
      if (exact[locus]) return true;
      var q = parseEntry(locus);
      if (!q) return false;
      for (var i = 0; i < ranges.length; i++) {{
        var r = ranges[i];
        if (r.chrom === q.chrom && r.a <= q.a && q.a <= r.b) return true;
      }}
      return false;
    }};
  }}
  // vsnp3 drops a VCF named <name>, <name>.vcf or <name>_zc.vcf, so a sample is
  // "on the list" when its name and an entry agree once those endings go.
  function sampleKey(s) {{
    return String(s || "").trim().replace(/\\.vcf(\\.gz)?$/i, "").replace(/_zc$/, "");
  }}

  function listedWhy(c) {{
    if (!fltOn || fltMode !== "filter") return "";
    var locus = siteAt(c);
    if (!locus) return "";
    if (inAll(locus)) return "Already left out of every table (" + flt.all_name + ")";
    if (inGroup(locus)) return "Already in the " + flt.group + " filter";
    return "";
  }}
  function definesWhat(c) {{
    var locus = siteAt(c);
    return (flt && flt.defining && locus && flt.defining[locus]) || "";
  }}
  function rowRemoved(r) {{
    return !!(SAMPLES[r] && removedSet[sampleKey(SAMPLES[r])]);
  }}
  // A pick that would change nothing for the chosen target.
  function blocked(c) {{
    var locus = siteAt(c);
    if (!locus) return true;
    if (inAll(locus)) return true;
    return !(flt.is_all || fltToAll) && inGroup(locus);
  }}
  function headerTitle(c) {{
    if (fltOn && fltMode === "filter") {{
      return listedWhy(c) || ("Click to pick " + siteAt(c) + " for the filter. "
        + "Shift-click picks every position from the last pick to here.");
    }}
    if (fltOn && fltMode === "define") {{
      var g = definesWhat(c);
      return g ? siteAt(c) + " already defines " + g
               : "Click to make " + siteAt(c) + " the new group's defining SNP";
    }}
    return "Click to colour this position";
  }}
  function sampleTitle(r) {{
    if (fltOn && fltMode === "samples") {{
      return rowRemoved(r) ? "Already on the remove_from_analysis list"
        : "Click to pick this sample for remove_from_analysis. "
          + "Shift-click picks every sample from the last pick to here.";
    }}
    return "Click to colour this sample";
  }}
  function retitle() {{
    var rows = body.rows;
    if (!rows.length) return;
    var hdr = rows[0].cells;
    for (var c = 0; c < hdr.length; c++) {{
      if (siteAt(c + 1)) hdr[c].title = headerTitle(c + 1);
    }}
    for (var r = 1; r < rows.length; r++) {{
      if (SAMPLES[r] && rows[r].cells.length) rows[r].cells[0].title = sampleTitle(r);
    }}
  }}

  function renderFltStyle() {{
    var css = [];
    var chunked = function(list, sel, rule) {{
      for (var j = 0; j < list.length; j += 400) {{
        css.push(list.slice(j, j + 400).map(sel).join(",") + " {{ " + rule + " }}");
      }}
    }};
    if (fltOn && fltMode === "filter") {{
      chunked(listedCols, function(c) {{ return "#xlsxBody tr:first-child td:nth-child(" + c + ")"; }},
              "text-decoration: line-through; opacity: 0.45;");
      picked.forEach(function(_locus, c) {{
        css.push("#xlsxBody td:nth-child(" + c + ") {{ box-shadow: inset 2px 0 0 0 #b85a3e, inset -2px 0 0 0 #b85a3e; }}");
        css.push("#xlsxBody tr:first-child td:nth-child(" + c + ") {{ background-color: #f6d6cc; box-shadow: inset 0 0 0 2px #b85a3e; }}");
      }});
    }}
    if (fltOn && fltMode === "define" && defCol !== null) {{
      css.push("#xlsxBody td:nth-child(" + defCol + ") {{ box-shadow: inset 2px 0 0 0 #2e7d4f, inset -2px 0 0 0 #2e7d4f; }}");
      css.push("#xlsxBody tr:first-child td:nth-child(" + defCol + ") {{ background-color: #d6eedd; box-shadow: inset 0 0 0 2px #2e7d4f; }}");
    }}
    if (fltOn && fltMode === "samples") {{
      chunked(listedRows, function(r) {{ return "#xlsxBody tr:nth-child(" + (r + 1) + ") td:first-child"; }},
              "text-decoration: line-through; opacity: 0.45;");
      pickedRows.forEach(function(_s, r) {{
        css.push("#xlsxBody tr:nth-child(" + (r + 1) + ") td {{ box-shadow: inset 0 2px 0 0 #b85a3e, inset 0 -2px 0 0 #b85a3e; }}");
        css.push("#xlsxBody tr:nth-child(" + (r + 1) + ") td:first-child {{ background-color: #f6d6cc; box-shadow: inset 0 0 0 2px #b85a3e; }}");
      }});
    }}
    fltStyle.textContent = css.join(" ");
    document.body.classList.toggle("xlsx-flt-on", fltOn);
  }}

  function tick(since) {{
    var s = (Date.now() - since) / 1000;
    return s < 10 ? s.toFixed(1) + " s" : Math.round(s) + " s";
  }}
  function startBusy(label) {{
    var since = Date.now();
    fltBusy = true;
    fltStatus = label; fltStatusErr = false;
    renderPanel();
    clearInterval(fltTimer);
    fltTimer = setInterval(function() {{
      var el = document.getElementById("xlsxFltTick");
      if (el) el.textContent = tick(since);
    }}, 100);
  }}
  function stopBusy() {{
    fltBusy = false;
    clearInterval(fltTimer);
    fltTimer = null;
  }}
  function setStatus(msg, err) {{
    fltStatus = msg; fltStatusErr = !!err;
    renderPanel();
  }}

  function rationaleRow() {{
    return '<div class="flt-row"><label for="xlsxFltWhy">Rationale (required; kept in the audit log)</label>'
      + '<input type="text" id="xlsxFltWhy" class="flt-why" value="' + esc(fltRationale) + '"></div>';
  }}
  function statusRow(addLabel) {{
    if (!fltStatus) return "";
    return '<div class="flt-row flt-status' + (fltStatusErr ? ' err' : '') + '">' + esc(fltStatus)
      + (fltBusy ? ' <span id="xlsxFltTick"></span>' : '')
      + (fltLock && !fltBusy ? ' <button type="button" data-flt="force">' + esc(addLabel) + ' anyway</button>' : '')
      + '</div>';
  }}
  function chipsRow(items, emptyText) {{
    return '<div class="flt-row flt-chips">' + (items.length ? items.join("")
      : '<span class="xlsx-ctl-note">' + esc(emptyText) + '</span>') + '</div>';
  }}
  function chip(attr, key, text) {{
    return '<span class="flt-chip" ' + attr + '="' + key + '" title="Click to un-pick">' + esc(text) + ' &times;</span>';
  }}

  function renderPanel() {{
    if (!fltBox) return;
    if (!fltMode) {{ fltBox.hidden = true; fltBox.innerHTML = ""; return; }}
    fltBox.hidden = false;
    var title = MODE_TITLE[fltMode];
    var h = [];
    if (!flt) {{
      fltBox.innerHTML = '<div class="flt-row"><strong>' + title + '</strong> <span>Reading the reference files… '
        + '<span id="xlsxFltTick"></span></span></div>';
      return;
    }}
    if (!flt.available && !(fltMode === "samples" && flt.reference)) {{
      fltBox.innerHTML = '<div class="flt-row"><strong>' + title + '</strong> <span class="flt-status err">'
        + esc(flt.reason) + '</span> <button type="button" data-flt="done">Close</button></div>';
      return;
    }}
    if (fltMode === "filter") renderFilter(h);
    else if (fltMode === "define") renderDefine(h);
    else renderSamples(h);
    fltBox.innerHTML = h.join("");
  }}

  function renderFilter(h) {{
    var toAll = !!(flt.is_all || fltToAll);
    h.push('<div class="flt-row"><strong>' + esc(MODE_TITLE.filter) + '</strong><span>Click position headers to pick them; '
      + 'shift-click picks every position from the last pick to the one clicked. '
      + (listedCols.length ? listedCols.length + ' position' + (listedCols.length === 1 ? '' : 's')
         + ' in this table ' + (listedCols.length === 1 ? 'is' : 'are') + ' already filtered (struck through).'
         : '') + '</span></div>');
    if (IS_VP1) {{
      h.push('<div class="flt-row xlsx-ctl-note">These columns are left out of this '
        + 'project&#39;s VP1 tables only. The alignment and the tree keep them, so the '
        + 'tree beside this table does not move when a position goes.</div>');
    }} else if (!flt.is_all && flt.all_name) {{
      h.push('<div class="flt-row">Leave them out of: '
        + '<label><input type="radio" name="xlsxFltTo" value="group"' + (fltToAll ? '' : ' checked') + '> '
        + esc(flt.group) + ' only</label> '
        + '<label><input type="radio" name="xlsxFltTo" value="all"' + (fltToAll ? ' checked' : '') + '> every group ('
        + esc(flt.all_name) + ')</label></div>');
    }} else if (flt.is_all) {{
      h.push('<div class="flt-row">This is the ' + esc(flt.all_name) + ' table, so picked positions are left out of every table.</div>');
    }}
    var cols = Array.from(picked.keys()).sort(function(a, b) {{ return a - b; }});
    h.push(chipsRow(cols.map(function(c) {{ return chip("data-col", c, picked.get(c)); }}), "No positions picked yet."));
    h.push(rationaleRow());
    var canAdd = cols.length && flt.writable && !fltBusy;
    h.push('<div class="flt-row"><button type="button" data-flt="add"' + (canAdd ? '' : ' disabled') + '>Add '
      + cols.length + (IS_VP1 ? ' to this project\u2019s VP1 filter list'
                              : ' to the ' + esc(toAll ? flt.all_name + ' filter (every group)' : flt.group + ' filter'))
      + '</button> '
      + '<button type="button" data-flt="clear"' + (cols.length && !fltBusy ? '' : ' disabled') + '>Clear picks</button> '
      + '<button type="button" data-flt="done">Done</button> '
      + '<span class="xlsx-ctl-note">Writes to ' + esc(flt.file)
      + (IS_VP1 ? ' in this project. ' : ' (reference ' + esc(flt.reference) + '). ')
      + esc(flt.effect_positions
            || "Takes effect the next time Step 2 runs; this table does not change.")
      + '</span></div>');
    if (!flt.writable) h.push('<div class="flt-row flt-status err">' + esc(flt.not_writable_reason) + '</div>');
    h.push(statusRow("Add"));
  }}

  function renderDefine(h) {{
    var locus = defCol !== null ? siteAt(defCol) : "";
    h.push('<div class="flt-row"><strong>Add a defining SNP</strong><span>Click the position header '
      + 'that defines the new group'
      + (IS_VP1 ? ', pick the base that defines it, then name the group.' : ', then name the group.')
      + '</span></div>');
    if (IS_VP1) {{
      h.push('<div class="flt-row xlsx-ctl-note">The definition belongs to this project&#39;s '
        + 'VP1 analysis, not to a reference: the next VP1 tables run writes the group its own '
        + 'tables &mdash; the rows carrying that base, and the sites that vary among them &mdash; '
        + 'beside this run&#39;s. This run&#39;s own tables, the alignment and the tree do not change.</div>');
    }}
    h.push(chipsRow(locus ? [chip("data-defcol", defCol, locus)] : [], "No position picked yet."));
    if (IS_VP1 && locus) h.push(statesRow(locus));
    h.push('<div class="flt-row"><label for="xlsxDefName">New group name</label>'
      + '<input type="text" id="xlsxDefName" class="flt-why" placeholder="e.g. '
      + esc(IS_VP1 ? "Group1" : ((flt.group || "Group") + "X")) + '" value="' + esc(defName) + '"></div>');
    var n = (flt.entries || []).length;
    if (!flt.is_all && n) {{
      h.push('<div class="flt-row"><label><input type="checkbox" id="xlsxDefCopy"' + (defCopy ? ' checked' : '')
        + '> Start its filter list with ' + esc(flt.group) + '&#39;s ' + n + ' filtered position'
        + (n === 1 ? '' : 's') + '</label></div>');
    }}
    h.push(rationaleRow());
    var canAdd = locus && defName.trim() && flt.writable && !fltBusy
                 && (!IS_VP1 || defState);
    h.push('<div class="flt-row"><button type="button" data-flt="add"' + (canAdd ? '' : ' disabled') + '>Add group'
      + (defName.trim() ? ' ' + esc(defName.trim()) : '') + '</button> '
      + '<button type="button" data-flt="done">Done</button> '
      + '<span class="xlsx-ctl-note">' + (IS_VP1
          ? 'Writes the definition to ' + esc(flt.groups_file || "vp1_groups.json")
            + ' in this project. The group gets its own tables the next time the VP1 tables are rebuilt.'
          : 'Adds a column to ' + esc(flt.file) + ' (reference ' + esc(flt.reference)
            + '): row 1 the position, row 2 the name. The group gets its own tables the next time Step 2 runs.')
      + '</span></div>');
    if (!flt.writable) h.push('<div class="flt-row flt-status err">' + esc(flt.not_writable_reason) + '</div>');
    h.push(statusRow("Add"));
  }}

  function renderSamples(h) {{
    h.push('<div class="flt-row"><strong>' + esc(MODE_TITLE.samples) + '</strong><span>Click sample names to pick them; '
      + 'shift-click picks every sample from the last pick to the one clicked. '
      + (listedRows.length ? listedRows.length + ' sample' + (listedRows.length === 1 ? '' : 's')
         + ' in this table ' + (listedRows.length === 1 ? 'is' : 'are') + ' already on the list (struck through).'
         : '') + '</span></div>');
    h.push('<div class="flt-row xlsx-ctl-note">' + (IS_VP1
      ? 'The list belongs to this project&#39;s VP1 analysis: a taxon on it &mdash; a sample, '
        + 'a lineage genome or a GenBank record &mdash; is dropped before the alignment, so it '
        + 'leaves the tree and these tables together. No other project is affected.'
      : 'The remove_from_analysis list belongs to the reference: a sample on it '
        + 'is left out of every Step 2 run on ' + esc(flt.reference) + ', in every project.')
      + '</div>');
    var rows = Array.from(pickedRows.keys()).sort(function(a, b) {{ return a - b; }});
    h.push(chipsRow(rows.map(function(r) {{ return chip("data-row", r, pickedRows.get(r).label); }}),
                    "No samples picked yet."));
    h.push(rationaleRow());
    var file = flt.remove_file || "";
    var canAdd = rows.length && file && !fltBusy;
    h.push('<div class="flt-row"><button type="button" data-flt="add"' + (canAdd ? '' : ' disabled') + '>Add '
      + rows.length + ' to ' + esc(file || "remove_from_analysis") + '</button> '
      + '<button type="button" data-flt="clear"' + (rows.length && !fltBusy ? '' : ' disabled') + '>Clear picks</button> '
      + '<button type="button" data-flt="done">Done</button> '
      + (file ? '<span class="xlsx-ctl-note">' + esc(flt.effect_samples
                 || "Takes effect the next time Step 2 runs; this table does not change.")
                 + '</span>' : '')
      + '</div>');
    if (!file) {{
      h.push('<div class="flt-row flt-status err">' + (IS_VP1
        ? 'This project folder cannot be written to, so nothing can be left out.'
        : 'This reference has no remove_from_analysis file yet. '
          + 'Create one in the Reference Editor (Remove from Analysis, Create from Template), then pick again.')
        + '</div>');
    }}
    h.push(statusRow("Add"));
  }}

  function dropBlockedPicks() {{
    picked.forEach(function(_locus, c) {{ if (blocked(c)) picked.delete(c); }});
    pickedRows.forEach(function(_s, r) {{ if (rowRemoved(r)) pickedRows.delete(r); }});
    if (defCol !== null && definesWhat(defCol)) defCol = null;
  }}
  function setCtx(d) {{
    flt = d;
    fltOn = !!fltMode && (!!d.available || (fltMode === "samples" && !!d.reference));
    if (d.available && d.is_all) {{ inAll = coverTest(d.entries); inGroup = none; }}
    else if (d.available) {{ inGroup = coverTest(d.entries); inAll = coverTest(d.all_entries); }}
    else {{ inGroup = none; inAll = none; }}
    removedSet = {{}};
    (d.removed || []).forEach(function(n) {{ removedSet[sampleKey(n)] = true; }});
    listedCols = Object.keys(LOCI).map(Number).filter(function(c) {{ return !!listedWhy(c); }});
    listedRows = [];
    if (fltMode === "samples") {{
      for (var r = 1; r < SAMPLES.length; r++) if (rowRemoved(r)) listedRows.push(r);
    }}
    if (!fltRationale) {{
      var nameEl = document.querySelector(".xlsx-bar .filename");
      fltRationale = "Picked on " + (nameEl ? nameEl.textContent : "a SNP table");
    }}
    dropBlockedPicks();
    renderFltStyle();
    retitle();
  }}
  function statesRow(site) {{
    if (defStatesFor !== site) {{ loadStates(site); return '<div class="flt-row"><span>Reading the calls at ' + esc(site) + '\u2026</span></div>'; }}
    if (defStatesErr) return '<div class="flt-row flt-status err">' + esc(defStatesErr) + '</div>';
    var st = defStates || [];
    if (!st.length) return '<div class="flt-row flt-status err">Nothing is called at ' + esc(site) + ' in this table.</div>';
    var h = ['<div class="flt-row"><span>Defined by</span> '];
    st.forEach(function(e) {{
      h.push('<label><input type="radio" name="xlsxDefState" value="' + esc(e.state) + '"'
        + (defState === e.state ? ' checked' : '') + '> ' + esc(e.state) + ' <span class="xlsx-ctl-note">('
        + e.rows + ' row' + (e.rows === 1 ? '' : 's')
        + (e.samples ? ", " + e.samples + " of them your samples" : "") + ')</span></label> ');
    }});
    h.push('</div>');
    return h.join("");
  }}
  function loadStates(site) {{
    defStatesFor = site; defStates = null; defStatesErr = ""; defState = "";
    fetch(fltApi + "/states?path=" + encodeURIComponent(TABLE_PATH) + "&site=" + encodeURIComponent(site),
          {{ headers: {{ "Accept": "application/json" }} }})
      .then(function(r) {{
        return r.json().catch(function() {{ return {{}}; }}).then(function(d) {{
          if (!r.ok) throw new Error(d.detail || ("HTTP " + r.status));
          return d;
        }});
      }})
      .then(function(d) {{
        if (defStatesFor !== site) return;
        defStates = d.states || [];
        // The minority state is nearly always the one a group is defined on,
        // and it is last in the list the server sorts by how many rows carry
        // it; nothing is picked for the user, who confirms either way.
        if (defStates.length && !defState) defState = "";
      }}, function(e) {{
        if (defStatesFor === site) defStatesErr = "Could not read the calls at " + site + " (" + e.message + ").";
      }})
      .then(function() {{ if (fltMode === "define") renderPanel(); }});
  }}
  function loadCtx() {{
    return fetch(fltApi + "?path=" + encodeURIComponent(TABLE_PATH), {{ headers: {{ "Accept": "application/json" }} }})
      .then(function(r) {{
        return r.json().catch(function() {{ return {{}}; }}).then(function(d) {{
          if (!r.ok) throw new Error(d.detail || ("HTTP " + r.status));
          return d;
        }});
      }})
      .then(setCtx, function(e) {{
        setCtx({{ available: false, reason: "Could not read the reference files (" + e.message + ")." }});
      }});
  }}
  function pressButtons() {{
    [[fltBtn, "filter"], [defBtn, "define"], [smpBtn, "samples"]].forEach(function(p) {{
      if (p[0]) p[0].setAttribute("aria-pressed", fltMode === p[1] ? "true" : "false");
    }});
  }}
  function clearPicks() {{
    picked.clear(); pickedRows.clear(); defCol = null; fltLast = null;
    defState = ""; defStates = null; defStatesFor = ""; defStatesErr = "";
  }}
  function openMode(mode) {{
    stopBusy();
    fltMode = mode; fltOn = false; flt = null; fltStatus = ""; fltLock = "";
    clearPicks();
    pressButtons();
    renderFltStyle();
    startBusy("");
    renderPanel();
    loadCtx().then(function() {{ stopBusy(); fltStatus = ""; renderPanel(); }});
  }}
  function closeFlt() {{
    stopBusy();
    fltMode = ""; fltOn = false; flt = null; fltStatus = ""; fltLock = "";
    clearPicks(); listedCols = []; listedRows = [];
    inGroup = none; inAll = none; removedSet = {{}};
    pressButtons();
    renderFltStyle();
    retitle();
    renderPanel();
  }}

  // Header and sample-name clicks land here first; false means "not mine",
  // and the click colours the column or row as usual.
  function headerPick(c, shift) {{
    if (!fltOn || fltBusy) return false;
    if (fltMode === "filter") {{ pickClick(c, shift); return true; }}
    if (fltMode === "define") {{
      fltStatus = ""; fltLock = "";
      var g = definesWhat(c);
      if (g) fltStatus = siteAt(c) + " already defines " + g + "; a position can define only one group.";
      else defCol = (defCol === c) ? null : c;
      renderFltStyle(); renderPanel();
      return true;
    }}
    return false;
  }}
  function samplePick(r, shift) {{
    if (!fltOn || fltBusy || fltMode !== "samples") return false;
    fltStatus = ""; fltLock = "";
    var label = function(k) {{
      var row = body.rows[k];
      return {{ stem: SAMPLES[k], label: (row && row.cells[0] ? row.cells[0].textContent.trim() : "") || SAMPLES[k] }};
    }};
    if (shift && fltLast !== null && fltLast !== r) {{
      var lo = Math.min(fltLast, r), hi = Math.max(fltLast, r);
      for (var k = lo; k <= hi; k++) if (SAMPLES[k] && !rowRemoved(k)) pickedRows.set(k, label(k));
      fltLast = r;
    }} else if (pickedRows.has(r)) {{
      pickedRows.delete(r); fltLast = r;
    }} else if (rowRemoved(r)) {{
      fltStatus = label(r).label + " is already on the remove_from_analysis list.";
    }} else {{
      pickedRows.set(r, label(r)); fltLast = r;
    }}
    renderFltStyle(); renderPanel();
    return true;
  }}
  function pickClick(c, shift) {{
    fltStatus = ""; fltLock = "";
    if (shift && fltLast !== null && fltLast !== c) {{
      var lo = Math.min(fltLast, c), hi = Math.max(fltLast, c), hidden = {{}};
      (hiddenCols || []).forEach(function(k) {{ hidden[k] = true; }});
      for (var k = lo; k <= hi; k++) {{
        if (siteAt(k) && !hidden[k] && !blocked(k)) picked.set(k, siteAt(k));
      }}
      fltLast = c;
    }} else if (picked.has(c)) {{
      picked.delete(c);
      fltLast = c;
    }} else if (blocked(c)) {{
      fltStatus = siteAt(c) + ": " + (listedWhy(c) || "already filtered") + ".";
    }} else {{
      picked.set(c, siteAt(c));
      fltLast = c;
    }}
    renderFltStyle();
    renderPanel();
  }}

  function postJson(url, payload) {{
    return fetch(url, {{
      method: "POST",
      headers: {{ "Content-Type": "application/json", "Accept": "application/json" }},
      body: JSON.stringify(payload)
    }});
  }}
  // One save for every mode: say why when it cannot go, offer "anyway" when the
  // workbook looks open in Excel (a 409), and on success re-read the reference
  // so what was just written shows as done.
  function save(url, payload, describe) {{
    var rationale = (fltRationale || "").trim();
    if (!rationale) {{ setStatus("Not saved: write a rationale in the box above first.", true); return; }}
    payload.rationale = rationale;
    fltLock = "";
    startBusy("Saving…");
    postJson(url, payload).then(function(r) {{
      return r.json().catch(function() {{ return {{}}; }}).then(function(d) {{
        if (r.status === 409) {{
          // The workbook looks open in Excel. Said here, with the choice
          // beside it, rather than in a dialog a browser may not show.
          stopBusy();
          fltLock = d.detail || "That file may be open in Excel.";
          setStatus("Not saved yet: " + fltLock, true);
          return;
        }}
        if (!r.ok) {{ stopBusy(); setStatus("Not saved: " + (d.detail || ("HTTP " + r.status)), true); return; }}
        var msg = describe(d);
        if (d.master) msg += " Written to the shared file " + d.master + ".";
        clearPicks();
        return loadCtx().then(function() {{ stopBusy(); setStatus(msg, false); }});
      }});
    }}).catch(function(e) {{ stopBusy(); setStatus("Not saved: " + e.message, true); }});
  }}
  function addPicked(ignoreLock) {{
    if (fltBusy) return;
    if (fltMode === "filter") {{
      var cols = Array.from(picked.keys()).sort(function(a, b) {{ return a - b; }});
      if (!cols.length) {{ setStatus("Not added: pick at least one position header first.", true); return; }}
      var toAll = !!(flt.is_all || fltToAll);
      save(fltApi + "/add", {{ path: TABLE_PATH, all_groups: toAll, ignore_lock: !!ignoreLock,
                              positions: cols.map(function(c) {{ return picked.get(c); }}) }}, function(d) {{
        var added = d.added || [], skipped = d.skipped || [];
        var msg = added.length
          ? "Added " + added.length + " to " + (toAll ? flt.all_name + " (every group)" : flt.group)
            + " in " + d.filename + " (column " + d.column
            + (d.rows ? (d.rows[0] === d.rows[1] ? ", row " + d.rows[0]
                                                 : ", rows " + d.rows[0] + "–" + d.rows[1]) : "") + ")."
          : "Nothing new to add.";
        if (skipped.length) {{
          msg += " Skipped " + skipped.map(function(s) {{ return s.position + " (" + s.why + ")"; }}).join(", ") + ".";
        }}
        if (added.length) msg += " " + (flt.effect_positions || "They are left out the next time Step 2 runs.");
        return msg;
      }});
    }} else if (fltMode === "define") {{
      var locus = defCol !== null ? siteAt(defCol) : "";
      var name = defName.trim();
      if (!locus) {{ setStatus("Not added: click the position header that defines the group first.", true); return; }}
      if (!name) {{ setStatus("Not added: give the new group a name first.", true); return; }}
      if (IS_VP1 && !defState) {{ setStatus("Not added: pick the base that defines the group first.", true); return; }}
      var copy = defCopy && !flt.is_all && (flt.entries || []).length > 0;
      save(fltApi + "/add-group", {{ path: TABLE_PATH, position: locus, group: name,
                                    state: defState, copy_filters: copy,
                                    ignore_lock: !!ignoreLock }}, function(d) {{
        defName = ""; defState = ""; defStatesFor = "";
        if (IS_VP1) {{
          return "Added group " + d.group + ", defined by " + d.state + " at " + d.site
            + ", to " + d.filename + ". It gets its own tables the next time the VP1 tables are rebuilt.";
        }}
        return "Added group " + d.group + " defined by " + d.position + " (column " + d.column + " of "
          + d.filename + ")" + (d.filters ? ", with " + d.filters + " filter position" + (d.filters === 1 ? "" : "s")
          + " copied from " + d.filters_copied_from : "") + ". It gets its own tables the next time Step 2 runs.";
      }});
    }} else {{
      var rows = Array.from(pickedRows.keys()).sort(function(a, b) {{ return a - b; }});
      if (!rows.length) {{ setStatus("Not added: click at least one sample name first.", true); return; }}
      save(fltApi + "/remove-samples", {{ path: TABLE_PATH, ignore_lock: !!ignoreLock,
                                         samples: rows.map(function(r) {{ return pickedRows.get(r).stem; }}) }}, function(d) {{
        var added = d.added || [], skipped = d.skipped || [];
        var tr = Object.keys(d.translated || {{}});
        var msg = added.length ? "Added " + added.length + " to " + d.filename + ": " + added.join(", ") + "."
                               : "Nothing new to add.";
        if (skipped.length) msg += " Already listed: " + skipped.join(", ") + ".";
        if (tr.length) msg += " Written as the VCF file name vsnp3 matches: "
          + tr.map(function(k) {{ return k + " → " + d.translated[k]; }}).join(", ") + ".";
        if (added.length) msg += " " + (flt.effect_samples
          || ("They are left out of every Step 2 run on " + flt.reference + " from the next run."));
        return msg;
      }});
    }}
  }}

  if (fltBox) {{
    fltBox.addEventListener("click", function(ev) {{
      var chipEl = ev.target.closest ? ev.target.closest(".flt-chip") : null;
      if (chipEl && !fltBusy) {{
        if (chipEl.hasAttribute("data-col")) picked.delete(parseInt(chipEl.getAttribute("data-col"), 10));
        if (chipEl.hasAttribute("data-row")) pickedRows.delete(parseInt(chipEl.getAttribute("data-row"), 10));
        if (chipEl.hasAttribute("data-defcol")) defCol = null;
        renderFltStyle();
        renderPanel();
        return;
      }}
      var b = ev.target.closest ? ev.target.closest("button[data-flt]") : null;
      if (!b || b.disabled) return;
      var what = b.getAttribute("data-flt");
      if (what === "done") closeFlt();
      else if (what === "clear") {{ clearPicks(); fltStatus = ""; renderFltStyle(); renderPanel(); }}
      else if (what === "add") addPicked(false);
      else if (what === "force") addPicked(true);
    }});
    fltBox.addEventListener("input", function(ev) {{
      if (ev.target.id === "xlsxFltWhy") {{ fltRationale = ev.target.value; fltLock = ""; }}
      if (ev.target.id === "xlsxDefName") {{
        defName = ev.target.value; fltLock = "";
        // The button names the group; refresh it without re-rendering the box being typed in.
        var btn = fltBox.querySelector('button[data-flt="add"]');
        if (btn) {{
          btn.textContent = "Add group" + (defName.trim() ? " " + defName.trim() : "");
          btn.disabled = !(defCol !== null && defName.trim() && flt && flt.writable && !fltBusy);
        }}
      }}
    }});
    fltBox.addEventListener("keydown", function(ev) {{
      if ((ev.target.id === "xlsxFltWhy" || ev.target.id === "xlsxDefName") && ev.key === "Enter") {{
        ev.preventDefault(); addPicked(false);
      }}
    }});
    fltBox.addEventListener("change", function(ev) {{
      if (ev.target.id === "xlsxDefCopy") {{ defCopy = ev.target.checked; return; }}
      if (ev.target.name === "xlsxDefState") {{ defState = ev.target.value; renderPanel(); return; }}
      if (ev.target.name !== "xlsxFltTo") return;
      fltToAll = ev.target.value === "all";
      dropBlockedPicks();
      renderFltStyle();
      retitle();
      renderPanel();
    }});
  }}
  // All three tools, on a VP1 table too: a VP1 group is defined by a base at
  // a site exactly as a Step 2 group is, and gets its own tables
  // (vp1_groups.json, bin/fmdv_vp1_tables.py). What differs is where the
  // definition is kept, which the panel says.
  var MODE_BUTTONS = [[fltBtn, "filter"], [defBtn, "define"], [smpBtn, "samples"]];
  if (fltBox && PROJECT && TABLE_PATH && (IS_VP1 || Object.keys(LOCI).length)) {{
    MODE_BUTTONS.forEach(function(p) {{
      if (!p[0]) return;
      p[0].hidden = false;
      p[0].addEventListener("click", function() {{ if (fltMode === p[1]) closeFlt(); else openMode(p[1]); }});
    }});
    if (IS_VP1) {{
      // Nothing to download: the VP1 list is a JSON file in the project, not
      // a reference workbook.
    }} else {{
      // The define filter these tools write to, downloadable from the table as
      // from the Reference Editor. A real anchor beside this page
      // (/api/projects/<p>/snp-table-filter/download), so it survives a proxy
      // prefix; the server answers with a readable page when there is no file.
      var dfWrap = document.getElementById("xlsxDfDlWrap");
      var dfLink = document.getElementById("xlsxDfDl");
      if (dfWrap && dfLink) {{
        dfLink.href = fltApi + "/download?path=" + encodeURIComponent(TABLE_PATH);
        dfWrap.hidden = false;
      }}
    }}
  }}

  // ---- the identical-position toggle --------------------------------------
  // "Identical" is exact: a position hides only when every sample row shows
  // the very same text in its cell — same base, same ambiguity code, same
  // nothing. Any one sample disagreeing (a different call, a missing '-',
  // anything) keeps the position on screen.
  var invBox = document.getElementById("xlsxInvariant");
  var invNote = document.getElementById("xlsxInvariantNote");
  var invColsMemo = null;   // computed once; see the note at the toggle
  var colgroupEl = table.querySelector("colgroup");
  // Every <col> the page has received, in column order, whether or not it is
  // in the colgroup right now (setHiddenCols takes hidden ones out); column
  // batches push theirs on as they arrive.
  var allCols = colgroupEl ? Array.prototype.slice.call(colgroupEl.children) : [];
  var hiddenCols = [];
  var hideStyle = document.createElement("style");
  document.head.appendChild(hideStyle);

  function identicalCols() {{
    var rows = body.rows, sampleRows = [];
    for (var r = 0; r < rows.length; r++) if (SAMPLES[r]) sampleRows.push(rows[r]);
    var out = [];
    if (sampleRows.length < 2) return out;   // nothing to compare — hide nothing
    Object.keys(LOCI).forEach(function(k) {{
      var c = parseInt(k, 10) - 1;
      var first = null;
      for (var i = 0; i < sampleRows.length; i++) {{
        var cell = sampleRows[i].cells[c];
        var t = cell ? cell.textContent.trim() : "";
        if (first === null) first = t;
        else if (t !== first) return;
      }}
      out.push(c + 1);
    }});
    return out;
  }}

  function setHiddenCols(cols) {{
    // The <col> elements are physically removed (and restored) so the fixed
    // table layout keeps handing the right width to each cell that remains;
    // hiding only the cells would shift every column onto its neighbour's
    // width. The cells themselves hide by nth-child rule — those count DOM
    // position, so nothing renumbers and the IGV click mapping stays right.
    hiddenCols = cols;
    var hidden = {{}};
    cols.forEach(function(c) {{ hidden[c] = true; }});
    while (colgroupEl.firstChild) colgroupEl.removeChild(colgroupEl.firstChild);
    for (var i = 0; i < allCols.length; i++) {{
      if (!hidden[i + 1]) colgroupEl.appendChild(allCols[i]);
    }}
    var sels = cols.map(function(c) {{ return "#xlsxTable td:nth-child(" + c + ")"; }});
    var rules = [];
    for (var j = 0; j < sels.length; j += 400) {{
      rules.push(sels.slice(j, j + 400).join(",") + " {{ display: none; }}");
    }}
    hideStyle.textContent = rules.join(" ");
  }}

  if (invBox && !invBox.disabled && colgroupEl) {{
    invBox.addEventListener("change", function() {{
      if (!invBox.checked) {{
        setHiddenCols([]);
        invNote.textContent = "";
        return;
      }}
      // Memoized after the first computation: the answer walks every sample
      // cell of every row (~1M textContent reads near the full-view bound),
      // and it cannot change afterwards — loadAll() has fetched the whole
      // window, rows and columns, and row text is static (colour marks are
      // CSS classes, not text edits). Re-ticking the box is instant instead
      // of a multi-second walk.
      if (invColsMemo !== null) {{
        setHiddenCols(invColsMemo);
        invNote.textContent = invColsMemo.length
          ? "hiding " + invColsMemo.length + " of " + Object.keys(LOCI).length + " positions"
          : "no position is identical across the shown samples";
        return;
      }}
      invNote.textContent = "loading every row and column…";
      loadAll().then(function() {{
        var cols = identicalCols();
        invColsMemo = cols;
        setHiddenCols(cols);
        invNote.textContent = cols.length
          ? "hiding " + cols.length + " of " + Object.keys(LOCI).length + " positions"
          : "no position is identical across the shown samples";
      }}).catch(function() {{
        invBox.checked = false;
        invNote.textContent = "could not load the rest of the table — nothing was hidden";
      }});
    }});
  }}

  // ---- load-as-you-scroll: down for rows, right for columns ----------------
  // The page inlines a window of the table — the first rows and the leading
  // columns — and the rest arrives in batches: rows as the bottom comes into
  // view, columns as the right edge does. A cascade table is wide rather than
  // tall (72 samples by 10,001 positions on a real run), and inlining every
  // column cost the browser about 20 s of parsing and layout for a page the
  // server had answered in 0.1 s; a 400-column window opens in about a second.
  //
  // One request at a time, in order. A batch reads the other dimension's
  // count when it RUNS, not when it was queued, so a row batch is as wide as
  // the columns on the page and a column batch is as tall as the rows on it:
  // the table stays square however the two kinds of scrolling interleave.
  var rowsDone = loaded >= available, colsDone = loadedCols >= availableCols;
  var wrap = document.getElementById("xlsxWrap");
  var chain = Promise.resolve(), inflightRows = null, inflightCols = null;
  function serial(task) {{
    var p = chain.then(task, task);
    chain = p.then(function() {{}}, function() {{}});
    return p;
  }}
  function colBatch() {{
    // About 40,000 cells a batch: 400 columns of a 72-row table, 40 of a
    // 1,000-row one.
    return Math.max(40, Math.min(400, Math.floor(40000 / Math.max(1, loaded))));
  }}
  function status() {{
    if (!more) return;
    if (rowsDone && colsDone) {{ more.innerHTML = ""; return; }}
    var bits = [];
    if (!rowsDone) bits.push(loaded + " of " + available + " rows");
    if (!colsDone) bits.push(loadedCols + " of " + availableCols + " columns");
    var hint = (!rowsDone && !colsDone) ? "Scroll down or right for more."
             : (!rowsDone ? "Scroll down for more." : "Scroll right for more.");
    more.innerHTML = "Showing " + bits.join(" and ") + ". " + hint + " "
      + (rowsDone ? "" : "<button type=\\"button\\" id=\\"xlsxMoreRows\\">Load more rows</button> ")
      + (colsDone ? "" : "<button type=\\"button\\" id=\\"xlsxMoreCols\\">Load more columns</button>");
    var br = document.getElementById("xlsxMoreRows");
    if (br) br.addEventListener("click", function() {{ fetchMoreRows().catch(function() {{}}); }});
    var bc = document.getElementById("xlsxMoreCols");
    if (bc) bc.addEventListener("click", function() {{ fetchMoreCols().catch(function() {{}}); }});
  }}
  function failed(what, e, retry) {{
    if (!more) return;
    more.textContent = "Could not load more " + what + " (" + e.message + "). ";
    var b = document.createElement("button");
    b.textContent = "Retry";
    b.addEventListener("click", function() {{ more.textContent = ""; retry().catch(function() {{}}); }});
    more.appendChild(b);
  }}
  function fetchMoreRows() {{
    if (rowsDone) return Promise.resolve();
    if (inflightRows) return inflightRows;
    inflightRows = serial(function() {{
      if (rowsDone) return;
      if (more) more.textContent = "Loading rows " + (loaded + 1) + "-"
                                 + Math.min(loaded + 200, available) + "…";
      var u = new URL(window.location.href);
      u.searchParams.delete("cols_from");
      u.searchParams.set("rows_from", loaded);
      u.searchParams.set("rows_count", 200);
      u.searchParams.set("cols_count", loadedCols);
      return fetch(u.toString(), {{ headers: {{ "Accept": "text/html" }} }})
        .then(function(r) {{ if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); }})
        .then(function(htmlText) {{
          if (htmlText.trim()) body.insertAdjacentHTML("beforeend", htmlText);
          else rowsDone = true;
          loaded = body.rows.length;
          if (loaded >= available) rowsDone = true;
          markTargets();
          status();
        }});
    }}).then(function() {{ inflightRows = null; }},
             function(e) {{ inflightRows = null; failed("rows", e, fetchMoreRows); throw e; }});
    return inflightRows;
  }}
  function fetchMoreCols() {{
    if (colsDone) return Promise.resolve();
    if (inflightCols) return inflightCols;
    inflightCols = serial(function() {{
      if (colsDone) return;
      var count = colBatch();
      if (more) more.textContent = "Loading columns " + (loadedCols + 1) + "-"
                                 + Math.min(loadedCols + count, availableCols) + "…";
      var u = new URL(window.location.href);
      u.searchParams.delete("rows_from");
      u.searchParams.set("cols_from", loadedCols);
      u.searchParams.set("cols_count", count);
      u.searchParams.set("rows_count", loaded);
      return fetch(u.toString(), {{ headers: {{ "Accept": "application/json" }} }})
        .then(function(r) {{ if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); }})
        .then(function(data) {{
          var frags = data.rows || [];
          var rows = body.rows;
          var n = Math.min(frags.length, rows.length);
          for (var i = 0; i < n; i++) {{
            if (frags[i]) rows[i].insertAdjacentHTML("beforeend", frags[i]);
          }}
          if (colgroupEl && data.colgroup) {{
            var tpl = document.createElement("template");
            tpl.innerHTML = "<table><colgroup>" + data.colgroup + "</colgroup></table>";
            var cols = tpl.content.querySelectorAll("col");
            for (var j = 0; j < cols.length; j++) {{
              allCols.push(cols[j]);
              colgroupEl.appendChild(cols[j]);
            }}
            if (hiddenCols.length) setHiddenCols(hiddenCols);
          }}
          loadedCols = rows.length ? rows[0].cells.length : loadedCols;
          if (!frags.length || loadedCols >= availableCols) colsDone = true;
          markTargets();
          status();
        }});
    }}).then(function() {{ inflightCols = null; }},
             function(e) {{ inflightCols = null; failed("columns", e, fetchMoreCols); throw e; }});
    return inflightCols;
  }}
  // The whole window, before the identical-position toggle answers: a claim
  // about "all samples" must not be computed from whatever part happened to
  // be scrolled in.
  function loadAll() {{
    if (rowsDone && colsDone) return Promise.resolve();
    return (rowsDone ? fetchMoreCols() : fetchMoreRows()).then(loadAll);
  }}

  if (rowsDone && colsDone) {{ if (more) more.remove(); return; }}
  status();
  // Rows: the next batch as the bottom of the table comes into view, with the
  // buttons above as the manual fallback (and for browsers without the
  // observer).
  if (window.IntersectionObserver) {{
    new IntersectionObserver(function(entries) {{
      if (entries.some(function(e) {{ return e.isIntersecting; }})) fetchMoreRows().catch(function() {{}});
    }}, {{ rootMargin: "600px" }}).observe(more);
  }}
  // Columns: the next batch while the right edge of what is loaded is within
  // two screens of view — which includes the case where the loaded columns do
  // not yet fill the window at all.
  function nearRightEdge() {{
    if (!wrap) return false;
    return wrap.scrollLeft + wrap.clientWidth >= wrap.scrollWidth - 2 * wrap.clientWidth;
  }}
  function maybeCols() {{
    if (colsDone || !nearRightEdge()) return;
    fetchMoreCols().then(maybeCols).catch(function() {{}});
  }}
  if (wrap) wrap.addEventListener("scroll", maybeCols, {{ passive: true }});
  window.addEventListener("resize", maybeCols);
  maybeCols();
}})();
</script>
</body>
</html>
"""
