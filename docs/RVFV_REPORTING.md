# Experimental RVFV results and reports

This branch presents existing RVFV results. It does not introduce a typing
scheme, change the caller or reference panel, or rerun phylogenetic inference.
All RVFV views and reports identify the workflow as experimental and not
clinically validated.

## Two stages, then phylogenetic context

1. Mapping and recovery: the coordinate reference, read provenance, and called
   fraction for each segment come from saved consensus and run statistics.
2. Typing: the saved M/Gn result retains its marker scheme, panel digest,
   nearest record, identity, margin, status, and reason. Optional saved L/M/S
   results have a separate table and their own method and evidence.
3. Trees are rendered from saved Newick and comparison manifests. Segment scope
   and support methods are used only when recorded in tree metadata. A tree's
   presence does not supply assignment confidence or a missing segment call.

FMDV's curated mapping panel and VP1 database serve separate purposes. RVFV's
mapping reference and Gn panel are likewise separate resources; this reporting
integration does not imply equivalence of their validation or coverage.

## Saved input contract

Each `step1/<sample>/` can contain `rvfv_consensus.json`,
`rvfv_gn_type.json`, and optionally `rvfv_segment_type.json` with a `records`
list. Each segment record names `segment` (L, M, or S), `status`, `assignment`,
`candidate`, `confidence`, and `reason`. Optional provenance and evidence
fields are displayed as saved. A candidate or assignment on a record whose
status is not `assigned` does not establish concordance. Duplicate segment
records, absent files, and malformed files remain unavailable.

No L/S results are borrowed from linked public records. Imported public-record
benchmark results belong in a separate, explicitly labeled project, not in the
original sample project. `project.json.report_context` supplies its visible
source statement. Mismatched accessions between saved assignment and linked
record files generate review warnings without changing either source.

Confidence is not synthesized from identity, tree support, or a displayed
lineage. Agreement compares accepted saved labels only; it is not evidence of
transmission or a reassortment diagnosis. Missing results stay in run totals.

## Integration

- Step 1 writes a sample report after the existing consensus and Gn hooks.
- At batch completion it writes the run report.
- A successful RVFV Step 2 refreshes both report types using saved trees.
- The GUI's **Generate sample + run reports** starts a presentation-only job.
  It polls the job, shows failure states, and refreshes links on completion.
- HTML and PDF links are confined to report filenames under the project.
- Report writes are atomic. PDF failure leaves HTML available, removes a stale
  PDF, records the failure, and fails the report job. Automated hooks log that
  failure without changing the analysis exit status.
- Per-sample report status stores source-JSON hashes; the GUI warns when these
  inputs have changed since generation. Tree changes are reflected by the
  successful Step 2 refresh or explicit report regeneration.

Standalone regeneration (does not run analysis):

```sh
python bin/rvfv_sample_report.py --project /path/to/project --lib /path/to/rvfv_refs
```

Use `--no-pdf` for HTML only. PDF generation requires WeasyPrint, already
available in the wgs3 application environment. The tree renderer uses the
standard library; this change adds no sequence-analysis dependencies.

## Verification

```sh
python -m unittest discover -s tests/rvfv_reports -v
python backend/app/test_rvfv_mode_main.py
python backend/app/test_fmdv_mode_main.py
python backend/app/test_fmdv_clip_reaches_vsnp3.py
cd frontend && npm test && npm run build
```

The wgs3 deployment build used the same installed Node 18 / Vite 4.5.14
`node_modules` as the running RVFV checkout. The repository's declared frontend
dependency versions were not changed by this report integration.
