> **USDA RVFV review snapshot:** [Start with the handover, review findings and sample data](docs/usda_review/README.md). Experimental; not clinically validated.

# vSNP GUI

A local web interface for running [vSNP3](https://github.com/USDA-VS/vSNP3) SNP analysis pipelines.

## Two-Repo Setup

This project consists of two separate repositories:

1. **vSNP3** (the analysis pipeline) — installed separately via conda/git. This is the bioinformatics engine that performs alignment, SNP calling, and phylogenetic analysis.
2. **vsnp_gui** (this repo) — provides a graphical interface that calls vSNP3 commands. It connects to vSNP3 via the paths you configure in Settings.

### Typical directory layout

```
~/miniconda3/envs/vsnp3/     # Conda environment with Python + dependencies
~/vsnp3/                      # vSNP3 pipeline repo (cloned from GitHub)
~/vsnp_gui/                   # This GUI repo (cloned from GitHub)
~/vsnp3/projects/             # Project data (configurable)
```

## Requirements

- macOS (tested) or Linux
- Python 3.9+
- Node.js 18+
- vSNP3 installed via conda

## Recommended Conda/Mamba Environment

Create a single environment with vSNP3 and all dependencies:

```bash
mamba create -n vsnp3 -c conda-forge -c bioconda vsnp3 nodejs
```

Notes:
- The environment name can be anything. Set the full path in **vSNP3 path** in Settings (e.g. `~/miniconda3/envs/vsnp3`).
- `nodejs` is required for running the Electron app in dev mode; browser-only usage can omit it.
- `bcftools` (required for the VCF edit workflow) ships as a dependency of the `vsnp3` bioconda package, so it does not need to be installed separately.

## Quick Start (5 minutes)

### 1. Clone and launch

**Browser version:**
```bash
git clone https://github.com/kapurlab/vsnp_gui.git
cd vsnp_gui
./start_gui.sh
```
Opens at http://localhost:5173

**Desktop app (Electron):**
```bash
./start_electron.sh
```
Native file dialogs for easier path selection

On startup, the script will auto-detect your conda installation and print the detected paths:
```
================================================
  vSNP GUI — Detected Paths
================================================
  GUI root:        /Users/you/vsnp_gui
  vSNP3 path:      /Users/you/miniconda3/envs/vsnp3
================================================
```
Copy the vSNP3 path into the Settings panel.

### 2. Configure (Settings panel)

On first launch, a yellow banner appears and all actions are disabled until you configure:

| Setting | Example | Description |
|---------|---------|-------------|
| vSNP3 path | `~/miniconda3/envs/vsnp3` | Path to the vSNP3 conda environment (contains scripts, references, and runtime) |
| Projects root | `~/vsnp3/projects` | Where project data is stored |

Click **Save & Refresh**. A ✓ beside each path means it was found; the banner disappears and the buttons enable.

### 3. Try the demo (no FASTQ needed)

The repo ships 8 MTBC VCFs in `sample_data/vcf_lite/`, so you can go straight to Step 2. The demo needs the `mtbc0_v1.1` reference: if it is not in the Projects panel's reference list, your vSNP3 install doesn't have it and the demo won't run.

1. **Projects** → type `demo`, pick `mtbc0_v1.1` in the reference list, click **Create**, then click `demo` to select it
2. **Step 2** → **Build the comparison set** tab → under box 2, open **More options** → enter the full path to the `sample_data/vcf_lite` folder (e.g. `/Users/you/vsnp_gui/sample_data/vcf_lite`) → **Add**. It appears in box 2 as **vcf_lite (8 samples)**, ticked
3. **Build comparison set** → **Run**

You'll get a phylogenetic tree and SNP matrices in under a minute. Afterwards, click the **x** next to `vcf_lite` in box 2. Otherwise it stays ticked in every `mtbc0_v1.1` project and its 8 samples get added to your real comparisons.

## Full Workflow

```
FASTQ → Step 1 (align + call) → QC Review → Step 2 (tree + matrix)
```

1. **Create project** - Organizes your analysis
2. **Add inputs** - Four ways, one at a time in the Inputs panel: a MinKNOW run
   folder, FASTQ files already on the server (or uploaded), **Sequences** (a
   FASTA or GenBank file, or a GenBank accession), or SRA accessions
3. **Step 1: Grab ready-to-run samples** - Copies the downloaded FASTQs into Step 1, one folder per sample
4. **Step 1 Run** - Aligns reads, calls SNPs (per sample)
5. **Step 1 Results** - Review QC metrics, exclude bad samples
6. **Step 2: Build comparison set** - Gathers the VCFs to compare into step2/vcf_database
7. **Step 2 Run** - Build phylogenetic tree and SNP matrices

### A sequence instead of reads

The **Sequences** tab takes a FASTA or GenBank file, or a GenBank accession
it fetches from NCBI, and makes **perfect paired reads from the sequence**
(`backend/app/seq_import.py`) into `download/`. From there it is an ordinary
sample: Grab, Step 1, Step 2, the tree. That is how a published genome, an
assembly, or a consensus another laboratory sent you joins a comparison
without a round trip through the command line.

- **Read depth** is `100x` by default and is set beside the preview (1 to
  1000). It matters only where a tool has a minimum-depth rule — vsnp3 calls
  a position N under 10x. Perfect reads are no more right at 500x than at
  100x.
- The reads skip every run of N, so a masked region reads back as zero
  coverage rather than invented bases.
- The sample is badged **Simulated** in Step 1 Results and gets **no QC
  verdict**: depth, mapping rate and coverage would describe the simulation,
  not a sample. `step1/<name>/imported_sequence.json` records where the
  record came from, its checksum and the depth used.
- In an FMDV project the same import also types the record and can bring it
  in as tree context instead (`docs/FMDV_SEQ_IMPORT.md`).

## Documentation

- [docs/DOCUMENTATION_INDEX.md](docs/DOCUMENTATION_INDEX.md) - Start here
- [docs/QUICKSTART.md](docs/QUICKSTART.md) - Step-by-step tutorial with screenshots
- [docs/USER_GUIDE_COMPREHENSIVE.md](docs/USER_GUIDE_COMPREHENSIVE.md) - Full documentation
- [docs/QUICK_REFERENCE.md](docs/QUICK_REFERENCE.md) - One-page cheat sheet
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) - Common issues and solutions

## Sample Data

The `sample_data/vcf_lite/` folder contains 8 pre-processed VCF files for testing Step 2 without running Step 1.

## Development

```bash
# Backend (FastAPI)
cd backend && python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000

# Frontend (React + Vite)
cd frontend && npm install && npm run dev

# Electron (desktop app)
cd electron && npm install && VITE_DEV_SERVER_URL="http://localhost:5173" npm run dev
```

## Browser vs Electron

| Feature | Browser (`start_gui.sh`) | Electron (`start_electron.sh`) |
|---------|-------------------------|-------------------------------|
| Path selection | Manual text entry | Native folder picker |
| Access | Any browser on network | Desktop app only |
| Setup | Simpler | Requires Electron |

Both versions use the same backend and frontend code. The Electron version adds native file dialogs via `window.vsnp.selectPath()`.

## Changelog (Unreleased)

> **Alpha 0.01**: This is an early alpha release. It is intended for local, controlled deployments and internal testing only.

### Post-hoc Step 1 (feature/posthoc-step1)

- Adds a Post-hoc tab in Step 1 Results to merge QC summaries across multiple Step 1 folders.
- Folder picker defaults to projects root; toggle to include the current project's Step 1.
- Post-hoc table supports Open Folder, IGV, and Stats links using original paths (no duplication).
- Step 1 list height/scrolling aligned with Step 2 panel; clearer "scroll for more" UX.

### VCF Edit Workflow (feature/vcf-edit)

- Adds per-sample VCF editing with audit trail (patched VCF + JSONL log).
- Edit modal can fetch current REF/ALT, auto-fills ALT, and requires an edit reason.
- Step 1 + Post-hoc tables show Edited badges and Edit Log links.
- Step 2 prefers patched VCFs; warns when edits exist and writes `edited_samples.json`.
- Robust handling of corrupt patched VCFs with automatic rebuild from source.
- Settings include `bcftools` path for edits; text logs open in TextEdit on macOS.

## Citation

Hicks J, Stuber T, Lantz K, Torchetti M, Robbe-Austerman S. vSNP: a SNP pipeline for the generation of transparent SNP matrices and phylogenetic trees from whole genome sequencing data sets. *BMC Genomics*. 2024;25:545. PMID: 38822271
