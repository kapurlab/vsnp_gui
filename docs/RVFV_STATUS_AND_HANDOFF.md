RVFV / bdtools
Implementation and results report

Status verified 2 December 2026 | the analysis server | Experimental, not clinically validated

Executive assessment

The project now has an experimental RVFV reporting and review surface modeled on FMDV: per-sample results and reports, plus a dedicated Step 2 view for run-wide saved typing, segment concordance and existing trees. It is not yet an end-to-end automatic L/M/S lineage-typing and phylogenetic workflow.

The key distinction is between recovery, assignment and placement. The latest saved bc05 files record substantial recovery of L, M and S. They record an M/Gn lineage C call, but no separate full-segment L/M/S assignment file and no matching saved comparison tree. Missing assignments must not be presented as absent segments.

Capability | Current status
Original input and broad screening | bc05 transferred, integrity checked, host subtraction and Kraken screening complete.
Public-record context | Published L/M/S records linked by isolate; existing segment trees and experimental benchmark results retained.
Sample and run reports | HTML/PDF generation from saved results implemented; bc05 report files exist.
RVFV Step 2 presentation | Live: typing/context tab first, whole-genome comparison second; experimental labels retained.
Automatic full-segment typing | Not integrated into the routine Step 1 workflow. An earlier offline experimental prototype and benchmark exist.
Automatic marker/context phylogeny | Not delivered by the new Step 2 display. It renders existing trees only.
Clinical validation / reassortment diagnosis | Not established; neither is claimed.

Most important correction

Earlier conversation blurred “L/S not assigned” with “L/S not recovered,” and blurred imported benchmark results with an automated pipeline capability. The verified current state resolves both: bc05 has saved recovery across all three segments; routine automated full-segment assignments remain a gap.


======================================================================

1. Work completed and provenance

Initial work extracted the paper's M-segment accessions and lineage labels, retrieved the corresponding public sequences, and compared the user's typing with the publication. Deliverables include accession/lineage tables, an M FASTA, comparison tables and disagreement records. These are historical deliverables; no sequence analysis was rerun to prepare this report.

The scope expanded to L and S, using independently retrieved public records and isolate/strain evidence to link them to M anchors. These L/S records were not reconstructed from the original M-only samples. Matching evidence, unmatched records and exclusions were preserved.

Segment | Paper records | Linked to M | In saved segment tree
L | 236 | 206 | 234
M | 237 | 237 | 237
S | 247 | 167 | 244

The archived analysis reports 153 M-anchored isolates with a match in all three tables; 152 triplets passed that analysis's tree eligibility rule. These counts describe public-record linkage and tree inclusion, not the number of complete experimentally sequenced samples.

The original M-only benchmark retained 236 Gn calls and one missing result among 237 sample folders. A separate public-record benchmark project was later populated with saved results for display and reporting. It must retain its explicit public-record provenance.

Report and interface development

The supplied FMDV sample and run PDFs informed the report structure. Reporting modules were added for per-sample summaries, run summaries, saved-tree figures, evidence provenance, experimental confidence labels and segment concordance. Both HTML and PDF outputs are supported.

The FMDV architecture remains the design reference, not evidence that RVFV is equivalently validated. FMDV uses the user's established whole-genome mapping panel and VP1 context database. RVFV's existing automatic marker call is based on M/Gn; full-segment benchmark results are a separate evidence source.

Execution location

The bc05 transfer, host screen, Kraken screen and live GUI deployment described here are on the analysis server. Earlier public-record research packages were prepared separately and their saved results were imported; their presence on the analysis server does not mean the routine GUI generated every analysis. This report does not re-audit every earlier analysis host.


======================================================================

2. bc05 input, screening and current saved results

The user identifies bc05 as a cattle-serum metagenomic MinION sample. Library preparation remains unknown. Platform/basecaller identifiers do not establish whether the preparation captured DNA, RNA-derived cDNA, or both. Negative-control availability is not recorded.

Input / integrity item | Verified record
Input | bc05.fastq.gz; 2,949,991,548 compressed bytes
Read count / bases | 5,087,832 reads; 2,578,109,023 bases
Lengths | Mean 506.72 bp; median 495 bp; N50 535 bp
Integrity | Full gzip/FASTQ checks passed; local and remote SHA256 matched
Transfer | Completed through an authenticated jump route to the analysis server

Screening stage | Reads | Denominator
Original reads | 5,087,832 | 100% of input
Primary bovine alignment | 4,721,317 | 92.80% of input
Host-unmapped | 366,515 | 7.20% of input
Kraken classified | 284,831 | 77.71% of host-unmapped
Kraken unclassified | 81,684 | 22.29% of host-unmapped

The bovine panel combined taurine and indicine nuclear references and mitochondrial representation. The screen used the installed 8 GB Standard Kraken database. Original reads and the host alignment were retained. This was a command-line screen imported into the project's Kraken results layout, not a full GUI Step 1 run.

Leading species-level assignments included Bibersteinia trehalosi (27,387 reads) and Escherichia coli (8,942). A total of 3,472 reads received an RVFV taxonomic assignment: approximately 0.95% of screened reads and 0.068% of the original input. These are exploratory assignments, not confirmed diagnoses or organism-abundance estimates. Taxonomic parent and child rows overlap and must not be summed.

Saved evidence | L | M | S
Consensus called positions (%) | 97.05 | 96.11 | 92.96
Separate full-segment assignment | Absent | Absent | Absent

The saved M/Gn record reports lineage C and 100% marker called positions. This is distinct from a full-M assignment. The latest saved files exist after the earlier “no Gn slice” status; this reporting work read those outputs but did not launch that targeted analysis. Sample and run HTML/PDF files are present. No matching saved tree was found for bc05; concordance is unresolved/incomplete.


======================================================================

3. Current software and user-interface state

Live endpoint: the local interface port. Server checkout: <checkout>. Branch: feature/rvfv-segment-typing-reports. Verified HEAD: e273729, “Add RVFV Step 2 view for saved typing and phylogenetic context.”

Surface | Delivered behavior
Step 1 | Existing per-sample processing and results remain. The run-wide saved-results component moved to Step 2.
Step 2: Typing & phylogenetic context | Default RVFV view. Saved lineage totals, uncalled reasons, L/M/S evidence, confidence labels, concordance, report links and existing tree display.
Step 2: Whole-genome comparison | Existing build/list comparison surface remains separate, with its existing reference requirements.
Saved trees | Original saved topology and metadata rendered. Recorded support displayed separately from assignment confidence; all internal-node labels also available.
Missing evidence | Explicit empty state when no matching saved tree exists. Public-record provenance is retained. Full-segment trees are not relabeled as marker trees.
Reports | Sample/run report links and saved-results report generation are accessible from the Step 2 view.

Interface problems investigated

MinKNOW import: bc05 is a single merged FASTQ. The run-folder importer expects barcode directories or filenames containing barcodeNN; it does not recognize bc05.fastq.gz as that layout. FASTQ files is the appropriate import surface. The existing project did not need deletion or re-import.

Duplicate count: the original and staged copy were initially counted as two FASTQ files, although there was only one sample. A later project-count change was present in the worktree and the live bc05 card displayed one FASTQ. That change remains uncommitted in backend/app/projects.py and was not included in the Step 2 commit.

Disabled Step 1 Run: an RVFV-mode gating inconsistency was diagnosed. A separate newer commit, cd62ee7, was already present when the Step 2 work began. It was preserved; it is not part of e273729. The new Step 2 presentation does not change analysis launch controls.

Deployment boundaries

The branch is deployed locally on port 8205; no push or merge is claimed. Other local work was preserved. The production frontend build used the installed Vite 4.5.14 environment; dependency versions were not changed. A separate reproducible dependency/build review remains advisable.


======================================================================

4. Evidence, benchmark limitations and checks

An earlier offline package reconciled paper annotations with a pinned public repository and produced isolate-held-out experimental full-segment predictions. This prototype exists as historical work; it was not wired into the routine GUI Step 1 by the reporting integration. “No automatic segment typing” therefore means “not integrated,” not “no prototype was ever written.”

Segment | Trusted evaluation records | Correct accepted calls | Abstentions | Missing-lineage errors
L | 180 | 169 | 11 | 2
M | 202 | 187 | 15 | 0
S | 211 | 193 | 18 | 3

The archived package reports no label disagreements among 549 accepted predictions in the reconciled evaluation set, with 44 abstentions. However, five false assignments occurred when an entire lineage was withheld. This is internal annotation-based evaluation, not clinical validation, and it does not establish reliable handling of unseen lineages. These metrics were reviewed from the saved package, not independently recomputed here.

The annotation audit recorded 13 paper/repository label conflicts (7 L, 6 S), another 16 records with repository “unassigned” status despite agreeing letters, and unmatched records. Source uncertainty must remain visible. Historical folder names containing “validated” do not confer clinical validation.

Across the displayed 237 public benchmark folders: 121 have concordant accepted L/M/S labels, 115 are unresolved/incomplete, and one has partial discordance with incomplete evidence. These are comparisons of saved labels, not demonstrated reassortment or transmission links.

Verification completed for the Step 2 change

Frontend build passed. Existing tree-layout and tree-view checks each passed 28 assertions; IGV checks passed 17 assertions; Step 2 selection passed 26 tests; elapsed-time checks passed. The existing 28 report tests passed. Two new endpoint checks verified empty-tree handling, escaped metadata, unchanged inputs and no launched jobs.

Browser verification checked both tabs, the 237-sample benchmark totals and 19 rendered tree panels. A separate bc05 display check confirmed one saved M/Gn call, unavailable full-segment assignments, incomplete concordance, report links and an explicit no-tree state. No caller or tree inference was executed by those UI checks.

Interpretation limits

Read classification, reference recovery, marker lineage, full-segment lineage, and tree support are different measures. A nearest public match is not a geographic source attribution. A whole-genome sequencing intention is not proof of complete coverage. Unknown preparation and controls limit interpretation of negative and positive screening findings. The RVFV screening signal requires independent confirmation by an appropriately qualified laboratory.


======================================================================

5. Remaining work and acceptance criteria

The target product behavior is one clear assessment per segment and one consistent run summary. Completing that behavior requires an independently reviewed analysis component as well as interface work. This handoff specifies product outcomes and evidence requirements; it does not provide operational instructions for targeted RVFV genomic analysis.

Priority / workstream | Required outcome
1. Status semantics and reporting | Display recovery and assignment separately. Distinguish not run, unsupported capability, insufficient data, unresolved result, failed job and accepted saved assignment. Never infer absence from a missing result file.
2. Analysis capability decision | A qualified bioinformatics/reference-laboratory team must determine and validate the appropriate L/M/S analysis component. Reassess the historical prototype and its missing-lineage failures before any claim of routine reliability.
3. Result integration | Once approved results exist, the GUI and reports should consume versioned segment outcomes with evidence, provenance, coverage, confidence semantics and reasons for no call. Do not silently substitute M/Gn for full-M or transfer its label to L/S.
4. Phylogenetic context | Distinguish marker, full-segment and whole-genome comparisons; identify included samples, panel/context records, provenance, support method and missing context. The current surface displays saved trees; it does not produce them automatically.
5. Concordance | Summarize only accepted, comparable segment results. Keep incomplete evidence distinct from disagreement. Treat disagreement as a review flag, not a reassortment diagnosis.
6. Import and count UX | Finish review/commit of the project-count fix; clarify FASTQ versus MinKNOW inputs; explain disabled actions and avoid duplicate-sample language for staged copies.
7. Workflow orchestration | The proposed original/unmapped input selector and explicit classification/keep/exclude read options are not implemented. Existing Kraken launch and target-retention functions must be described accurately.
8. Release readiness | Review the branch diff and uncommitted work, establish reproducible dependencies, verify report freshness/failure states and cross-mode regression coverage, then perform the normal release review.

End-user acceptance: a reviewer can tell what was measured, which segment was assessed, what remains absent, why a call was withheld, which evidence supports it, and whether a report is stale. Experimental status must persist in the GUI, exports and PDFs. Report generation must not silently rerun analysis or change calls.

For bc05 specifically, the current display should state: L/M/S recovery is recorded; M/Gn has a saved experimental C call; separate L/M/S assignments are missing; no matching comparison tree is available. Further biological interpretation is not supplied by this reporting patch.


======================================================================

6. Handoff inventory and next review

The following locations identify evidence and software. They are file locations, not commands to run. Server paths refer to the analysis server; deliverable directories refer to the shared local workspace.

Evidence / software | Location
Live checkout / branch | <checkout>
feature/rvfv-segment-typing-reports
Presentation commit | e273729; preceding Run-control commit cd62ee7
Uncommitted work | backend/app/projects.py
bc05 project | <projects>/MinION_cattle_serum_bc05_20261201
bc05 broad screen | screen_20261202/summary.json; kraken.report.tsv; kraken.log
bc05 saved recovery / marker result | step1/bc05/rvfv_consensus.json; rvfv_gn_type.json
Missing assignment artifact | step1/bc05/rvfv_segment_type.json was absent at verification
Saved reports | step1/bc05/bc05_RVFV_report.html/.pdf; project-level *_RVFV_run_report.html/.pdf
Step 2 implementation notes | docs/RVFV_STEP2_VIEW.md in the branch
Local research packages | outputs/rvfv_three_segment_analysis/; outputs/rvfv_typing_validation/
Local presentation / screen evidence | outputs/rvfv_gui_integration/; outputs/rvfv_step2/; outputs/minion_bc05_screen/
Original extraction/comparison outputs | outputs/rvfv_m_segment_accession_lineage.csv; rvfv_lineage_comparison.csv; rvfv_lineage_disagreements.csv

Evidence precedence

Current branch status, live API/browser observations and current saved bc05 JSON files take precedence over earlier README deployment notes. Some archived packages say “not deployed” or “no analysis started”; those statements describe their creation-time state and are not current project status. Existing reports and public benchmark results remain experimental.

Recommended next review meeting

Confirm the desired product boundary: per-sample recovery and approved calls in Step 1; run-wide evidence and comparisons in Step 2. Assign ownership for the scientific analysis component, interface/result integration and release testing. Review the unresolved annotation and validation issues separately from the successful reporting/UI tests. Do not treat a working display as validation of the biological classifier.

Source basis and scope

Prepared from the conversation's completed work, archived package summaries, current the analysis server git status, the saved bc05 JSON/report artifacts, broad-screen logs, and the verified Step 2 browser view. This report summarizes existing results; it performs no new sequence analysis, lineage inference or phylogenetic inference. Review date: 2 December 2026 (America/New_York).
