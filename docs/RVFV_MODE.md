# RVFV mode

Rift Valley fever virus lineage typing in the vSNP GUI. One question per
sample: which broad lineage of the Grobbelaar A to O scheme does the M segment
support, or is the sample unresolved. Within-lineage outbreak relationships and
reassortment are separate analyses and this mode does not attempt them.

A project is in RVFV mode when its `project.json` carries `"mode": "rvfv"`.

## Why it is not the FMDV mode with other references

FMDV mode chooses a reference per sample. It has to: topotypes of one serotype
differ by up to 21 percent, serotypes do not align across the capsid at all,
and a distant reference loses coverage exactly in the typing region. RVFV is
one species, so every sample is mapped to one three-segment coordinate
reference and the lineage question is answered afterwards from a marker slice.
There is no reference chooser and no primer clipping step in this mode.

What is harder instead is the genome. RVFV has three segments, so every
position exists three times over and the per-position work has to name a
segment. `bin/fmdv_consensus.py`'s readers take an optional `chrom`, and
`bin/rvfv_consensus.py` builds one segment at a time with them.

| | FMDV mode | RVFV mode |
|---|---|---|
| reference | one lineage genome per sample, chosen from reads | one three-segment reference for the project |
| typing region | VP1, located per reference by mapping | Gn marker, a fixed interval on the M segment |
| answer | serotype, topotype, lineage | M/Gn lineage, or unresolved with the reason |
| panel | about 9,000 GenBank VP1 records per serotype | 51 published Gn representatives, versioned |
| Step 2 grouping | one comparison per chosen reference | one comparison, since every sample shares the reference |

## The marker

The published Gn typing region is 490 nt. The pinned public representative file
is an alignment of 51 records in M-segment coordinates: 3885 columns, 490
called bases in each record, and the called columns are contiguous at 816 to
1305. Those positions of `NC_014396.1` are byte-identical to that alignment's
own record for the same accession, so the interval is
**`NC_014396.1:816-1305`**.

`bin/rvfv_reflib.py panel` re-derives that interval from the alignment on every
build and refuses a build whose alignment disagrees with it. The result is
written to `marker.json` with the derivation, so nothing downstream depends on
a constant in the source.

## Lineage labels belong to a scheme

The scheme is Grobbelaar A to O, 15 lineages. A label is only meaningful
together with the scheme that produced it: the same historical Ugandan isolate
is K under this scheme and E under another published one. Every manifest row
therefore carries the lineage, the scheme, and `label_source`, the file and
content digest the label came from.

A label is never inferred from a neighbour. `panel --add-accessions` takes
labels from the pinned lineage table by accession and refuses an accession the
table does not label, unless `--lineage` is given with `--label-source`, which
records who assigned it.

## The library

```
rvfv_reflib.py build  --lib <dir>     # the three isolates, the reference folder, annotations
rvfv_reflib.py panel  --lib <dir>     # the Gn panel, its manifest and version
rvfv_reflib.py list   --lib <dir>
```

`build` fetches three published isolates, one row per isolate, L / M / S:

| isolate | lineage | role | L | M | S |
|---|---|---|---|---|---|
| ZH-548 | A | coordinate reference (RefSeq; NCBI marks the M record provisional) | NC_014397 | NC_014396 | NC_014395 |
| 9800523 | C | East African epidemic comparator | DQ375400 | DQ380196 | DQ380169 |
| Entebbe 44 | K | historical comparator for the second lineage in recent surveillance | DQ375429 | DQ380191 | DQ380156 |

The reference folder `reference_options/RVFV_A_ZH-548/` holds the three ZH-548
records in one FASTA, with the catch-all filter workbooks vsnp3 expects, built
the way `fmdv_reflib.materialize` builds a single-record one.

The library is looked for at the site's `refs/rvfv`, then the database root's
`rvfv/rvfv_refs`, then `~/rvfv_refs`; a user's own `rvfv_reflib` in config.json
wins over all of them.

`panel` fetches two public files by content digest, verifies the digest, and
refuses the build if the upstream file has changed. Neither file is copied into
this repository: the classifier repository they come from is GPL-3.0 and this
one is not. The panel that results holds 51 records, 47 distinct marker
sequences and all 15 lineages, and `panels/gn.json` records the digests, the
counts and the marker interval that a call is later reported against.

## What a sample run does

Step 1 is stock vsnp3 against the three-segment reference, with two scripts
after each sample that return 0 returns:

1. `bin/rvfv_consensus.py` builds a masked consensus per segment (vsnp3's
   substitutions applied, indels not, anything under the depth floor N) and
   cuts the marker out of the M segment. Writes `<sample>_consensus.fasta` with
   three records, `<sample>_Gn.fasta`, and `rvfv_consensus.json`.
2. `bin/rvfv_gn_type.py` searches the slice against the panel with blastn and
   decides. Writes `rvfv_gn_type.json`.

Neither can fail a sample. Without BLAST+ the sample is left uncalled, with the
reason in its JSON.

### The decision rule

1. At least **80 percent** of the marker's 490 bases must be called, or the
   sample is `untyped` and nothing is searched.
2. Every hit that ties the best hit's bitscore must carry the same lineage. A
   cross-lineage tie is `unresolved` and is never broken.
3. The best hit must be at least **90 percent** identical, or the sample is
   `unresolved`.
4. Otherwise the lineage is called.

The two thresholds are this scheme's own and deliberately not the FMDV VP1
figures: VP1 typing reads a sublineage off thousands of records across
serotypes that differ by 30 percent, and the two problems do not share a scale.

A result carries, call or no call: the status and the reason, the nearest
record with its identity, the best hit of the next lineage and the bitscore
margin between them, how many panel-variable sites the slice actually covers
(121 vary in the current panel), the called fraction, and the panel's record
count and digest.

### The Results columns

`rvfv_lineage`, `rvfv_status`, `rvfv_reason`, `rvfv_identity`, `rvfv_nearest`,
`rvfv_margin`, `rvfv_runner_up`, `rvfv_tied_lineages`, `rvfv_gn_called`,
`rvfv_segments_called`, `rvfv_segment_calls`, `rvfv_informative_sites`,
`rvfv_panel_sites`, `rvfv_panel_digest`. Per-segment called fractions are
listed one by one because a single genome-wide figure hides a lost segment.

### Endpoints

- `GET /api/projects/{project}/rvfv` answers for any project, in the mode or
  not: whether this one is in RVFV mode, what the library has built, and the
  calls so far. The checkbox is drawn from it, so it cannot require the mode.
- `POST /api/projects/{project}/rvfv` turns the mode on or off. It refuses to
  convert a project that is in another mode, and writes nothing when the mode
  asked for is the one the project already has. `POST .../fmdv` refuses the
  same way, so neither mode can take over the other's project.
- `POST /api/projects/{project}/rvfv/gn_type` recalls every sample in the
  background, which is what to run after the panel version changes.
- `GET /api/projects/{project}/rvfv/panel` returns the panel version, the
  marker interval, what is built, and the run's calls and no-calls with the
  no-calls' reasons.

### In the interface

RVFV mode is a checkbox in Step 1's Reference pane, beside the FMDV one, and
an option in the new-project reference list. Each checkbox is disabled while
the other mode is on, which is the same rule the endpoints enforce.

With the mode on, `frontend/src/RvfvPanel.jsx` sits under the checkbox. It
names the reference every sample is mapped to, the marker interval, the panel's
record and lineage counts and the first twelve characters of its digest, then
what the run has called and what it has not, with each no-call's reason. Its
one button types every sample again, for samples run before the panel existed
or after its version changed.

There is nothing else to configure, and that is the point of the mode: no
scope, no per-sample chooser, no primer scheme. The settings that matter are
the marker interval and the two thresholds, and all three belong to the panel
rather than to a project, so they are shown rather than offered.

The Results table swaps its FMDV columns for the lineage, the status, the
identity to the nearest panel record, the bitscore margin over the next
lineage, the called fraction of the marker, the informative sites covered and
the called fraction of the whole three-segment genome. The margin is a column
of its own because the benchmark below shows a thin call and a confident one
are otherwise indistinguishable on screen.

## The benchmark

`bin/rvfv_benchmark.py --lib <library> --out <dir>` scores the rule against the
published labels, leave one out: each distinct marker sequence is withheld with
its identical copies, the panel is rebuilt from the rest, and the withheld
sequence is called by the production rule. Needs BLAST+.

Run on 1 December 2026 against panel digest `748a1ac7bb67` (51 records, 47
distinct sequences, 15 lineages):

Queries whose lineage still has another member in the panel, 42 of them:

| sequence available | correct | wrong call | cross-lineage tie |
|---|---|---|---|
| full 490 nt | 42 | 0 | 0 |
| first 245 nt | 28 | 3 | 11 |
| last 245 nt | 37 | 2 | 3 |

The half-length rows are searched with the called-bases floor lowered, since
the production floor of 80 percent refuses a 50 percent slice before any
search. They show what that floor prevents, not what the caller does to a
half-length sample. The two halves are not equivalent, which is the point: the
location of the missing sequence changes the answer, not only its amount.

Zero errors on 42 selected sequences does not establish field accuracy. The
sequences are the panel's own, and every one of them has a published label
derived from the same marker.

### Against published assignments from another method

The leave-one-out above shows the rule is consistent with the labels its own
panel was built from. The second mode shows something else: whether the call
agrees with an assignment somebody published by a different method, on
sequences the panel mostly does not hold.

```
bin/rvfv_benchmark.py --lib <library> --out <dir> \
  --published-labels <csv> [--accession-column Accession] [--lineage-column Lineage] \
  [--note-column Note] [--cache <dir>]
```

Each accession's M record is fetched from GenBank and cached, the marker is cut
from it by blastn, every panel record of that same accession is withheld, and
the production rule runs. Rows the published method itself left unassigned are
reported apart rather than scored.

Run on 1 December 2026 against a published per-accession lineage table from a
phylogenetic classifier on near-complete M sequences, 218 accessions, 8 of them
unassigned by that method:

**209 of 210 scored accessions agree, 99.5 percent, with no wrong calls.**

| published lineage | scored | agree | disagree | no call |
|---|---|---|---|---|
| A | 11 | 11 | 0 | 0 |
| B | 1 | 1 | 0 | 0 |
| C | 78 | 78 | 0 | 0 |
| D | 1 | 0 | 0 | 1 |
| E | 3 | 3 | 0 | 0 |
| F | 1 | 1 | 0 | 0 |
| G | 3 | 3 | 0 | 0 |
| H | 92 | 92 | 0 | 0 |
| I | 2 | 2 | 0 | 0 |
| K | 3 | 3 | 0 | 0 |
| L | 8 | 8 | 0 | 0 |
| M | 1 | 1 | 0 | 0 |
| N | 5 | 5 | 0 | 0 |
| O | 1 | 1 | 0 | 0 |

201 of the agreeing accessions are not in the panel at all, so this is
agreement on sequences the caller had not seen, not self-consistency. The one
no call is the panel's only lineage D record: withholding it leaves no D in the
panel, and the caller reported a tie with E and G rather than naming one, which
is the same behaviour the leave-one-out showed.

Correct calls ran from 97.8 to 100 percent identity with margins of 5 to 59
bits. Two correct calls sat at 5 bits, inside the range of the false
assignments below, so the margin remains a figure to read rather than a
threshold to trust.

The eight accessions the published method left unassigned, where its bootstrap
support fell below its own threshold, were all assigned a lineage here, one of
them on a 1-bit margin. That is not evidence this method is better. It is the
same overconfidence the panel-coverage test below measures, showing up where an
independent method declined to commit.

The label table used for that run carries no licence, so it is an input fetched
at run time and named by path, never copied into this repository.

### The limit this measured

Five queries belong to lineages with no other representative, so after
withholding, their lineage is absent from the panel and the only right answer
is a no call. At full length, four of the five were still assigned a lineage,
one was a tie.

| withheld | published lineage | call | identity | margin, bits |
|---|---|---|---|---|
| HM587045 | B | A | 99.4 | 9 |
| DQ380221 | D | no call, tie with E and G | 99.0 | 0 |
| HM587101 | F | D | 98.8 | 3 |
| DQ380222 | J | O | 97.1 | 1 |
| HM587125 | O | G | 98.6 | 4 |

Correct full-length calls ran from 97.8 to 99.8 percent identity, with margins
from 4 to 59 bits. The false assignments sit inside both ranges, so **neither
the identity floor nor a bitscore margin can tell that a sample's lineage is
missing from the panel.** The panel's coverage is the limit, not the rule. That
is why a call is always reported with the panel digest beside it, why the
nearest record and the margin are in the result, and why `rvfv_gn_type.json`
carries that caveat in words.

Raising the identity floor would not fix it: 90 percent already passes every
one of these, and RVFV lineages sit well above it on this marker.

## Not built yet

- No GUI control. The mode is backend and command line only, and the Results
  fields and endpoints are there for a front end to pick up.
- No L and S placement, and no reassortment flag. Those are the outbreak
  analyses, and the published phylodynamic trees that would validate a
  reassortment call filtered potential reassortants out first.
- No canonical-SNP caller. Published lineage-associated SNP profiles exist, but
  several alleles occur in more than one lineage, so a SNP caller would need
  its own validation.
- No reproduction from reads of a sample that is RVFV: both benchmarks run on
  marker sequences, not on a run through Step 1, and the checks below stop at
  the mapping and at the caller. Public Illumina reads for this are BioProject
  `PRJNA1106221`, genomic surveillance of RVFV in Kenya, Burundi and Rwanda:
  67 runs, every one paired Illumina, 56 amplicon and 11 whole-genome, 14.7 GB
  of FASTQ in all, with sample aliases by country (BDI, KEM, JU, RU and a P
  series). Their published labels are 64 lineage C, 2 E and 1 A, so the set
  tests the mapping, the segment consensus and the marker slice, not
  performance across lineages. Read counts per run span 0.18 to several
  million; `SRR28841864`, `SRR28841846` and `SRR28841823` are the smallest of
  each kind and are enough to exercise the path.

### One run from PRJNA1106221, end to end

`SRR28841864`, the Kenyan amplicon sample, 175,863 read pairs, through Step 1
in RVFV mode against `RVFV_A_ZH-548`: 27 seconds, and 93.3 percent of the
three-segment genome called, by segment 90.4 L, 97.3 M and 95.2 S. The marker
came out 99.0 percent called and the call is **lineage C**, nearest record
`JF311378` from Madagascar at 99.0 percent identity, 31 bits ahead of the next
lineage, with 117 of the 121 panel-variable sites covered. Lineage C is what
this project's published labels give for all but three of its samples.

BLAST+ was not on the path Step 1 ran under, so the sample came out of Step 1
uncalled and the caller was run afterwards by hand. That is the designed
behaviour, not a failure: the consensus and the slice are written, the sample
is not failed, and the run log carries the reason. It is also why the mode
reports `typing_ready` and the panel says so plainly, since otherwise a run
types nothing and only the log knows.

### A sample that is not RVFV

The rule that decides a lineage cannot be the only thing standing between a
sample of something else and a confident label, because the leave-one-out run
above shows a missing lineage drawing a neighbour at an ordinary identity and
margin. What stops it is earlier: the reference.

Mapped against the three-segment reference with minimap2's `map-ont` preset,
none of 4,023 simulated FMDV amplicon reads aligned. With no coverage the
segment consensus is entirely N, the marker's called fraction is zero, and the
80 percent floor leaves the sample `untyped` without a search. The caller
states that as its reason rather than returning an empty lineage.

The floor was checked on a real marker as well. A panel record's own sequence
is called at its published lineage, 100 percent identity and 49 bits ahead of
the next lineage, with all 121 panel-variable sites covered. One quarter of the
same sequence masked to N gives 75.1 percent called, under the floor, and the
sample is `untyped` rather than called from the three quarters that remain.

## Tests

```
backend/app/test_rvfv_gn_type.py     the decision rule, no BLAST needed
backend/app/test_rvfv_panel.py       the panel builder, offline, on a fixture alignment
backend/app/test_rvfv_mode_main.py   the Step 1 plan, Results columns, endpoints, segment readers
```

They run under pytest or as scripts. The pinned requirements need Python 3.12:

```
uv run --no-project --python 3.12 --with pytest --with-requirements backend/requirements.txt \
  pytest backend/app/test_rvfv_*.py -q
```
