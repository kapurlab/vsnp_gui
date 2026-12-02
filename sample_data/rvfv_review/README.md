# Experimental RVFV review data

This folder contains previously saved data for software review. No analysis was rerun to create it. All results are experimental and not clinically validated.

- `public_sequences/`: previously retrieved public L/M/S FASTA records, published accession table, isolate-linkage table and NCBI retrieval metadata. These are independently downloaded segments, not segments reconstructed from M-only inputs.
- `public_saved_results/`: saved JSON results for 237 benchmark sample folders; existing segment trees and provenance; one sample PDF and the original 237-sample run PDF. Preserve the distinction between M/Gn and full-segment results.
- `bc05_saved_results/`: existing sample/run PDFs, available result JSON and broad-screen summary/report. Missing segment assignments and trees remain missing; the saved M/Gn call does not supply L/S assignments. Read the handover caveats about unknown preparation and controls.
- `source_manifest.json`: original public-result source paths and checksums.
- `server_data.json`: location, size and previously verified checksum of the full bc05 FASTQ on wgs3. The 2.95 GB input and large alignments/databases remain there for Tod's direct review.
- `SHA256SUMS`: current checksum of every included data file, excluding this checksum file itself.

These are archived review fixtures, not a complete self-contained installation or a substitute for the original projects. Original saved JSON may contain historical filesystem paths. The supplied PDFs are historical outputs; timestamps and source contexts are preserved. The public results and bc05 results have different origins and must not be combined into one validation claim.
