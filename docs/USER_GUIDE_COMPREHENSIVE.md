# vSNP GUI - Comprehensive User Guide

**Complete guide for whole genome SNP analysis using vSNP3**

Based on: Stuber TP, et al. (2024). "vSNP: a SNP pipeline for the generation of transparent SNP matrices and phylogenetic trees." BMC Genomics. [Read the paper](https://pmc.ncbi.nlm.nih.gov/articles/PMC11143592/)

---

## Documentation Index

This comprehensive guide covers all aspects of using the vSNP GUI. For quick reference:

- **First time users:** Start here with [Quick Start](#quick-start)
- **Experienced users:** See [QUICK_REFERENCE.md](QUICK_REFERENCE.md)
- **Workflow overview:** See [WORKFLOW_DIAGRAM.md](WORKFLOW_DIAGRAM.md)
- **Having problems?:** See [TROUBLESHOOTING.md](TROUBLESHOOTING.md)
- **Alpha testers:** See [ALPHA_TESTING.md](ALPHA_TESTING.md)

---

## Table of Contents

1. [Introduction & Background](#1-introduction--background)
2. [Installation & Setup](#2-installation--setup)
3. [Project Management](#3-project-management)
4. [Input Data Methods](#4-input-data-methods)
5. [Step 1: Alignment & Variant Calling](#5-step-1-alignment--variant-calling)
6. [Quality Control & Metrics](#6-quality-control--metrics)
7. [Step 2: SNP Matrices & Trees](#7-step-2-snp-matrices--trees)
8. [Interpreting Results](#8-interpreting-results)
9. [Best Practices & Guidelines](#9-best-practices--guidelines)
10. [Advanced Topics](#10-advanced-topics)

---

## 1. Introduction & Background

### What is vSNP?

**vSNP (validate SNPs)** is a bioinformatics pipeline developed by the USDA for high-resolution single nucleotide polymorphism (SNP) analysis from whole genome sequencing data.

**Key Features:**
- ISO 17025 accredited by NVSL (2017)
- Transparent SNP calling with manual review capability
- Two-step modular workflow (Alignment → Phylogeny)
- Designed for diagnostic laboratories and outbreak investigation
- Works with minimal computational resources (4 cores, 8GB RAM)

**Applications:**
- Disease outbreak investigations
- Bacterial/viral typing and surveillance
- Phylogenetic analysis of pathogens
- SNP-based epidemiology
- Contact tracing and transmission studies

**Supported Organisms:**
- Mycobacterium bovis & M. tuberculosis complex
- Brucella species (all biovars)
- SARS-CoV-2 and other viruses
- African swine fever virus
- Highly pathogenic avian influenza
- Newcastle disease virus
- Any organism with a reference genome

### Why Use the vSNP GUI?

The GUI provides:
- ✅ Easy-to-use interface (no command line required)
- ✅ Visual project management
- ✅ Real-time progress monitoring
- ✅ Interactive quality control review
- ✅ One-click SRA data download
- ✅ Integrated result visualization

---

## 2. Installation & Setup

### Prerequisites

Before first use, ensure you have:

**1. vSNP3 Software:**
```bash
conda create -n vsnp3 python=3.9
conda activate vsnp3
conda install vsnp3 -c conda-forge -c bioconda
```

**2. Required Python packages:**
```bash
conda install -n vsnp3 pandas biopython -c conda-forge
```

**Important:** vSNP3 requires pandas <2.0. If you have pandas >=2.0:
```bash
conda install -n vsnp3 pandas biopython -c conda-forge
```

**3. Reference Genomes:**
- vSNP3 includes some references by default
- Additional references can be added via `vsnp3_path_adder.py`
- References are stored in `vsnp3/dependencies/`

### First-Time Configuration

**Step 1: Launch the GUI**
```bash
cd vsnp_gui
./start_gui.sh
```
Or double-click `vSNP.app` (macOS)

**Step 2: Configure Settings**

Navigate to the **Settings** panel and enter:

| Setting | Example | Description |
|---------|---------|-------------|
| **vSNP3 path** | `~/miniconda3/envs/vsnp3` | Conda environment directory containing vSNP3 scripts (`bin/vsnp3_step1.py`) and Python runtime |
| **Projects root** | `/Users/yourname/vsnp3/projects` | Where project folders will be created |

Click **Save & Refresh**

**Step 3: Check the paths**

1. Look for a green ✓ beside **vSNP3 path** and **Projects root**
2. A red ✗ means the folder was not found (or, for Projects root, cannot be written). Fix the path and click **Save & Refresh** again
3. When both are set, the yellow **Setup required** banner goes away and the action buttons enable

There is no separate Preflight button. If a run later fails because pandas or Bio is missing, install them (see Prerequisites above).

**Troubleshooting Setup:**
- If a path stays ✗ or a package is missing, see [TROUBLESHOOTING.md](TROUBLESHOOTING.md)
- For alpha testing setup, see [ALPHA_TESTING.md](ALPHA_TESTING.md)

---

## 3. Project Management

### Creating a New Project

**What is a project?**
A project is a self-contained analysis workspace containing:
- Input FASTQ files
- Step 1 outputs (alignments, VCFs, QC metrics)
- Step 2 outputs (SNP matrices, phylogenetic trees)

**How to create:**
1. Navigate to **Projects** panel
2. Enter a descriptive project name
3. Optionally pick the project's reference in the **-- reference (optional) --** list
4. Click **Create**

**Naming Guidelines:**
- ✅ Use descriptive names: `TB_Outbreak_Hospital_Feb2026`
- ✅ Include organism: `Brucella_Farm_Survey_2026`
- ✅ Use underscores (not spaces): `My_Project` not `My Project`
- ❌ Avoid special characters: `@#$%` etc.

### Project Directory Structure

Each project automatically creates:

```
ProjectName/
├── download/          # Raw FASTQ files
├── step1/            # Per-sample analysis
│   ├── Sample1/      # Individual sample folder
│   │   ├── *.fastq.gz (symlinks to download/)
│   │   ├── *_zc.vcf (zero-coverage VCF)
│   │   ├── *_stats.xlsx (QC metrics)
│   │   ├── alignment_*/ (BAM files)
│   │   └── run_step1.log
│   └── Sample2/
└── step2/            # Multi-sample analysis
    ├── vcf_database/ # VCFs collected from Step 1
    ├── *.xlsx        # SNP matrices
    ├── *.tre         # Phylogenetic trees
    └── *.html        # Summary reports
```

### Managing Projects

**Archive a Project:**
1. Click **Archive** next to project name, then confirm
2. The project folder moves into `projects_archive/`
3. Frees up space in active projects list
4. Data preserved for long-term storage

**Delete a Project:**
- There is no Delete button. Archive is reversible; deleting a project removes every read, alignment and result in it, so it is done deliberately from the command line
- ⚠️ **Warning:** Deleting is permanent and cannot be undone. Consider archiving instead

**Best Practices:**
- Archive completed projects regularly
- Export important results before deleting
- Keep one project per organism/reference
- Document project purpose in project name

---

## 4. Input Data Methods

The GUI supports three methods for adding FASTQ sequencing data:

### Method 1: Link FASTQs Already on the Server

**When to use:** You have FASTQ files already on the computer/server running the GUI

**Steps:**
1. Navigate to **Inputs** → **Add local FASTQ**
2. Click **Browse server files…**
   - Go to your FASTQ directory: type its path and click **Go**, or use **↑ Up** and the folder list
   - Example: `/Users/yourname/sequencing_data/run_2026_02/`
3. Click **Link all FASTQs in this folder**, or tick individual files and click **Link N selected**

**Other ways to pick the folder:**
- **Pick a folder on the server…** lists other projects' `download/` folders; choosing one links it straight away
- In the same list, **Custom path…** opens a box: type the **full path** and click **Link** (⚠️ use absolute paths, not relative; `~/` may not work)
- In the Electron app, click **Choose Folder** and pick the folder

**What happens:**
- GUI creates **symbolic links** to `*.fastq.gz` files
- Original files remain in place (not copied)
- Saves disk space
- Fast (no file copying)

**File Requirements:**
- Must be gzip-compressed: `*.fastq.gz`
- Paired-end reads must follow naming convention:
  - `SampleName_R1.fastq.gz` + `SampleName_R2.fastq.gz`
  - OR `SampleName_1.fastq.gz` + `SampleName_2.fastq.gz`
- Sample name = everything before `_R1`/`_R2` or `_1`/`_2`

**Example file names:**
```
✅ Good:
   Sample_A_R1.fastq.gz + Sample_A_R2.fastq.gz
   ERR123456_1.fastq.gz + ERR123456_2.fastq.gz

❌ Bad:
   Sample_A_forward.fq (not gzipped, wrong suffix)
   SampleB.R1.fastq.gz (period instead of underscore)
```

### Method 2: Upload / Drag & Drop

**When to use:** You want to copy files into the project

**Steps:**
1. Navigate to **Inputs** → **Add local FASTQ** → the **…or upload / drag & drop** box
2. Either:
   - **Click** **Choose Files** and select FASTQ files
   - **Drag** files from Finder directly onto the dropzone

**What happens:**
- Files are **copied** to `download/` directory
- Original files remain unchanged
- Uses more disk space (files duplicated)
- Slower for large files

**When to prefer this method:**
- Source files on removable drive
- Want project to be self-contained
- Source location may change/disappear

### Method 3: SRA Download

**When to use:** Your data is in NCBI Sequence Read Archive

**Steps:**
1. Navigate to **Inputs** → **SRA Download**
2. Enter SRA accessions, **one per line**:
   ```
   SRR10321138
   SRR10321141
   SRR10321143
   ```
3. (Optional) Enter subfolder name:
   - Example: `2026-02-01_batch1`
   - Organizes downloads by date/batch
4. Click **Download**

**Supported Accession Types:**
- **Run** (SRR, ERR, DRR): Downloads individual sequencing run
- **Experiment** (SRX, ERX, DRX): Expands to all runs in experiment
- **Sample** (SRS, ERS, DRS): Expands to all runs from that sample

**Download Process:**
1. GUI attempts **SRA Toolkit** (`fasterq-dump`) first
2. Falls back to **ENA FTP/HTTPS** if SRA Toolkit fails
3. Progress shown in **Live Logs** panel
4. Job status indicator shows when complete

**Troubleshooting Downloads:**
- Check accession numbers are correct (copy from NCBI website)
- Verify internet connection
- Large files may take 10-30 minutes
- Check Live Logs for specific error messages

---

## 5. Step 1: Alignment & Variant Calling

### What Step 1 Does

Step 1 processes **each sample individually** to:

1. **Align** reads to reference genome using BWA-MEM
2. **Call variants** using FreeBayes
3. **Filter** SNPs (quality score QUAL ≥ 20)
4. **Generate VCF files:**
   - Standard VCF with all variants
   - **Zero-coverage VCF** (positions with no reads + SNPs)
5. **Calculate QC metrics** for sequencing and alignment
6. **Annotate SNPs** with gene/position information

### Step 1a: Grab

**Purpose:** Organize FASTQ files into sample-specific folders

**Steps:**
1. Click **Grab ready-to-run samples** in the Step 1 panel
2. GUI creates directory structure:
   ```
   step1/
   ├── Sample1/
   │   ├── Sample1_R1.fastq.gz (copy)
   │   └── Sample1_R2.fastq.gz (copy)
   └── Sample2/
       ├── Sample2_R1.fastq.gz
       └── Sample2_R2.fastq.gz
   ```
3. Grab runs as a background job — watch its progress in **Live Logs**

**File Pairing Logic:**
- Pairs R1/R2 files by matching prefix
- Example: `ERR123456_R1.fastq.gz` pairs with `ERR123456_R2.fastq.gz`
- Sample name = `ERR123456` (everything before `_R1` or `_R2`)
- A file with no `_R1`/`_R2` marker (ONT long reads, a single-end dump) is
  staged on its own as a single-file sample

**What Grab does and does not do:** it only stages samples **not already in
Step 1** — the same set the Inputs pane lists under *Ready to run*, matched by
base name so a sample already there as `<sample>-trim200` is recognised. Grab
copies the reads unchanged; trimming is a **Run** option (see Step 1c).

**Verification:**
- Check **Step 1 Status** → **Samples** list
- Should show all expected samples
- If samples missing, check FASTQ file naming

### Step 1b: Reference Selection

**Critical Decision:** Reference genome must be closely related to your samples!

**Option 1: Auto-detect (Recommended)**
- Select **"Auto-detect (best match)"** from dropdown
- vSNP uses **Sourmash** k-mer matching
- Automatically selects closest reference
- Best for unknown/mixed samples
- Fastest option

**Option 2: Manual Selection**
- Choose specific reference from dropdown
- Examples:
  - `Mycobacterium_AF2122` - M. bovis AF2122/97
  - `mtbc0_v1.1` - M. tuberculosis complex
  - `NC_045512_wuhan-hu-1` - SARS-CoV-2 Wuhan
  - `Brucella_abortus1` - B. abortus biovar 1

**Reference Selection Guidelines:**

| SNP Distance | Alignment Quality | Recommendation |
|--------------|-------------------|----------------|
| <500 SNPs | Excellent | ✅ Optimal |
| 500-1,000 SNPs | Good | ✅ Acceptable |
| 1,000-5,000 SNPs | Poor | ⚠️ Try closer reference |
| >5,000 SNPs | Very Poor | ❌ Wrong reference/organism |

**For bacterial genomes (~4-5 Mb):**
- SNPs >10% of genome size (>400,000 bp) = problematic
- Typically aim for <1,000 SNPs

**What if reference is wrong?**
- No problem! Re-run Step 1 with different reference
- Original FASTQ files unchanged
- Step 1 is independent for each sample

### Step 1c: Run

**Steps:**
1. Verify reference is selected
2. (Optional) Enable **Debug mode:**
   - ☑ Check "Debug (keep intermediates, skip cleanup)"
   - Keeps all intermediate files
   - Useful for troubleshooting
   - Uses more disk space
3. (Optional) Enable **Trim FASTQs to `N` MB** — see below
4. Click **Run** button

**Optional: Trim FASTQs to `N` MB**

A 1 GB+ pair of Illumina FASTQs usually carries far more depth than the
alignment needs, and every extra read costs Step 1 time. Tick this and Run cuts
each oversized staged FASTQ down before aligning it.

- Only samples whose reads are **over** the size are trimmed; anything under it
  is left exactly as it is, under its own name.
- A trimmed sample is renamed **`<sample>-trimN`** (e.g. `Sample1-trim200`) —
  folder and FASTQs both, because vSNP3 takes the sample name from the FASTQ
  filename. That name carries into the VCF, the SNP table and the tree label,
  so the result records that it came from trimmed reads.
- Trimming keeps the **first** reads of the file. For a pair, R1 and R2 keep the
  same read count, so every header stays matched with its mate. For an ONT run,
  whole reads are kept — a long read is never cut in half.
- The untouched originals stay in `download/`; only the staged copy is replaced.
- The resulting file size is approximate: `200` means roughly 200 MB per FASTQ.
- A trimming Run is **two jobs**: the trim, then the batch it hands off to. The
  Live Logs pane follows the trim, then switches to the alignment by itself.
- Trimming an already-trimmed sample to a *different* size is refused rather
  than cutting a cut. To redo one at another size, **Remove** it and Grab again.

**What Happens:**
```
For each sample:
  1. BWA-MEM alignment → BAM file
  2. Remove PCR duplicates → *_nodup.bam
  3. FreeBayes variant calling → VCF files
  4. Filter SNPs (QUAL ≥ 20)
  5. Identify zero-coverage regions
  6. Annotate SNPs with gene info
  7. Calculate QC statistics → *_stats.xlsx
  8. Generate final VCF files
```

**Monitoring Progress:**
- Watch **Live Logs** panel for real-time output
- Check **Step 1 Status** → **Samples** for per-sample status:
  - 🟢 **Complete**: Finished successfully
  - 🟡 **Running**: Currently processing
  - 🔴 **Error**: Failed (click **View log**)
  - ⚪ **Not started**: Waiting in queue

**Typical Processing Times:**
| Genome Type | Size | Coverage | Time/Sample |
|-------------|------|----------|-------------|
| Bacterial | ~4 Mb | 50X | 5-15 min |
| Large bacterial | >8 Mb | 100X | 15-30 min |
| Viral | <50 Kb | 1000X | 2-5 min |

*Times assume 4 CPU cores, SSD storage*

### Step 1 Outputs

For each sample, you get:

**1. Zero-Coverage VCF (`*_zc.vcf`)** ⭐ Most important
- Contains SNP positions + zero-coverage positions
- **This file is used in Step 2!**
- Format: VCF with positions having no reads marked

**2. Quality Metrics (`*_stats.xlsx`)**
- Excel file with comprehensive QC data
- Used for the Step 1 Results (QC summary) table
- Contains ~30 metrics

**3. BAM Files (`*_nodup.bam` + `.bai`)**
- Aligned reads (duplicates removed)
- Can view in IGV (Integrated Genomics Viewer)
- Inspect alignment quality, coverage, SNP positions

**4. Annotated VCF (`*_filtered_hapall_annotated.vcf`)**
- All SNPs with gene annotations
- QUAL ≥ 20 filter applied
- Human-readable variant descriptions

**5. Log File (`run_step1.log`)**
- Complete processing log
- Useful for debugging
- Contains all command outputs

**Optional Outputs (if enabled):**
- `unmapped_reads/` - Reads that didn't align
- `sourmash/` - Reference matching results

---

## 6. Quality Control & Metrics

### QC Summary Table (Step 1 Results panel)

After Step 1 completes, the **Step 1 Results** panel displays metrics for all samples.

**How to access:**
1. Select the project; the table loads by itself, and reloads when a Step 1 run finishes
2. Click **Refresh** in the Step 1 Results panel to re-read it at any time
3. Table populates with metrics from `*_stats.xlsx` files

### Critical Quality Metrics

#### 1. Average Depth of Coverage

**What it measures:** Average number of reads covering each position in the reference genome

**Thresholds:**
- ✅ **Good:** ≥40X for bacteria, ≥100X for viruses
- ⚠️ **Low:** 20-40X (marginal, may miss some SNPs)
- ❌ **Poor:** <20X (insufficient for confident calling)

**Interpretation:**
- Higher depth = more confident SNP calls
- Low depth → may miss true SNPs (false negatives)
- Very high depth (>200X) usually fine, but check for duplicates

**Action if low:**
- Accept lower confidence
- Note in report/metadata
- Consider re-sequencing if critical sample

#### 2. Percent Reference with Zero Coverage

**What it measures:** Percentage of reference genome with no aligned reads

**Thresholds:**
- ✅ **Good:** <5%
- ⚠️ **Moderate:** 5-10% (may be acceptable for distant references)
- ❌ **High:** >10% (poor alignment, likely wrong reference)

**Interpretation:**
- Low zero coverage → good alignment to reference
- High zero coverage → reference too distant OR poor sequencing

**Actionif high:**
1. Check SNP count - if also very high, wrong reference
2. Try auto-detect or closer reference
3. Re-run Step 1 with new reference
4. Consider reference-free phylogeny (Mashtree, kSNP)

#### 3. Duplicate Percent of Mapped Reads

**What it measures:** PCR or optical duplicates (removed from analysis)

**Thresholds:**
- ✅ **Good:** <50%
- ⚠️ **Moderate:** 50-80% (library complexity issues)
- ❌ **High:** >80% (poor library quality)

**Interpretation:**
- Duplicates are automatically removed
- High duplicates → limited unique DNA molecules
- Usually due to low input DNA or excessive PCR cycles

**Action if high:**
- Usually acceptable (duplicates already removed)
- Note for sequencing facility feedback
- If >90%, check actual depth after duplicate removal

#### 4. R1/R2 Passing Q20

**What it measures:** Percentage of bases with quality score ≥20 (99% accuracy)

**Thresholds:**
- ✅ **Good:** >50% for both R1 and R2
- ⚠️ **Moderate:** 30-50% (marginal quality)
- ❌ **Poor:** <30% (poor sequencing run)

**Interpretation:**
- Q20 = 1% error rate
- R2 typically lower than R1 (normal)
- Poor Q20 → many bases filtered out

**Action if low:**
- Check if sequencing run had issues
- Consider re-sequencing
- Check for adapter contamination (trim if needed)

#### 5. Quality SNPs

**What it measures:** Number of SNPs called with QUAL ≥ 20

**Expected Range:**
- **Varies widely** by organism and reference
- Closely related samples: 0-100 SNPs
- Moderately related: 100-1,000 SNPs
- Distantly related: >1,000 SNPs

**Rule of Thumb for Bacteria:**
- SNPs >10% of genome size = problematic
- Example: M. bovis (~4.3 Mb genome)
  - 10% = 430,000 bases
  - Anything >5,000 SNPs is getting distant
  - >10,000 SNPs = wrong reference

**Action if very high:**
1. Check zero coverage% - if also high, confirms wrong reference
2. Try closer reference
3. Verify sample identity (mix-up?)
4. Run Kraken to check for contamination

### Using the Step 1 Results Panel

**Filter Flagged Samples:**
1. Check ☑ **Show only flagged samples**
2. Table shows only samples failing QC thresholds
3. Review why each sample is flagged

The **Filter samples…** box and the **Run date** filter (**Today**, **Last 7d**, **Last 30d**, **Clear dates**) narrow the table further.

**Exclude Poor Quality Samples:**
1. Check boxes in **Exclude** column for samples to remove
2. Each tick saves on its own; the panel shows `Saving exclusions…` and then `Exclusions saved ✓` (if it shows **Exclusion save failed — Retry**, click it)
3. The list is kept in the project's `step2/` folder
4. These samples won't be included in Step 2 analysis

**Download QC Data:**
- Click **Download CSV** or **Download XLSX**
- Exports the QC table, limited to the name and run-date filters if you set them
- Use for reports, publications, or further analysis in Excel/R

**View Sample-Specific Logs and Files:**
- In the **Step 1** panel's sample list, click **View log** next to any sample to open its Step 1 log
- In Step 1 Results, click **Files** on a row for **Open Folder**, **IGV**, **Edit VCF** and **Stats**
- Review processing steps and any warnings/errors

**Correct a SNP Call (Edit VCF):**
- In Step 1 Results, click **Files** → **Edit VCF**, enter the position, the correct base and a reason, then **Apply**. The original VCF is kept and the edited copy is the one Step 2 compares from then on.

---

## 7. Step 2: SNP Matrices & Trees

### What Step 2 Does

Step 2 performs **multi-sample comparative analysis**:

1. **Collects** zero-coverage VCF files from all Step 1 samples
2. **Identifies** SNP positions where allele count (AC) = 1
3. **Compiles** SNP matrix with all samples × all SNP positions
4. **Converts** mixed SNPs to IUPAC ambiguity codes
5. **Builds** phylogenetic tree using RAxML (GTR-CATI model)
6. **Generates** three differently-sorted SNP tables
7. **Groups** samples by defining SNPs (if applicable)
8. **Annotates** SNPs with gene information

**Key Advantage:** Step 2 can be re-run multiple times without re-running Step 1!
- Modify exclusions
- Adjust quality thresholds
- Filter problematic SNP positions
- No need to re-align reads

### Step 2a: The comparison set

The Step 2 pane has two tabs. Both end the same way — press **Run**. There is no
separate build step: Step 1 adds each sample's VCF to `step2/vcf_database/` as it
finishes, and Run copies in anything still missing before it starts.

#### Tab 1 — “Compare this project” (the normal path)

Two numbered boxes, read top to bottom, then the sample list:

**1. This project's samples** — ticked by default. Every finished Step 1 sample's
`*_zc.vcf` is collected into `step2/vcf_database/`, which is the folder Step 2
reads. Samples you excluded in Step 1 Results are kept out of the comparison
automatically. Untick this only to compare the reference databases on their own.

**2. Reference databases to compare against** (optional) — one checkbox per
curated VCF folder that matches the project's reference (e.g. `minimum_tree`,
`representative`), with its sample count. Tick one to place your samples against
that panel; Run copies its VCFs into `vcf_database` before it starts. Unticking one
leaves its samples out of the run, even once they have been copied in. Under **More options** you can add
your own folder of VCFs, choose copy vs link, set duplicate handling, clear the
set, or copy the `vcf_database` path.

**N VCF files in vcf_database** — always on the page under the boxes: everything in
the set, with per-sample exclude checkboxes. When anything is held back (Step 1
Results, a tick in the list, the remove list, an unticked source), a second number
follows it, **· M will be run**: the VCF files the next Run compares. A sample excluded in Step 1 Results is
already marked there. Above it the pane reports the set's composition by source, and
under **Run** what the next run compares, including anything Run will copy in first.

##### What the tick boxes do — and what they don't do

This is the one thing to be clear about:

- **The ticks decide what a Run compares.** Nothing more.
- **Run only ever adds files.** `step2/vcf_database/` is a permanent, growing
  collection of the project's VCFs. Step 1 and Run copy in whatever is missing;
  nothing deletes from it.
- **So unticking a source deletes nothing.** Its VCFs stay in the folder and are
  simply skipped by the next Run — dropped from the comparison via the same
  `-remove_by_name` mechanism the exclusion lists use. The pane tells you how many
  are being skipped. Tick the source again and they are back.
- The one exception is **Clear comparison set** (under *More options*), which does
  empty the folder.

Only samples that can be attributed to an unticked source are skipped, so a VCF you
copied into `vcf_database` by hand is never dropped behind your back. With
everything ticked, nothing is skipped.

#### Tab 2 — “Compare a list of samples”

For comparing a named subset of the project — a cluster, an outbreak, a
re-analysis of specific accessions.

**Steps:**
1. Paste the sample names into the text box — one per line, or space/comma
   separated. Lines starting with `#` are ignored, tab-delimited spreadsheet
   pastes use the first column, and pasted file names (`…_zc.vcf.gz`) are accepted.
2. Optionally tick **Also include the reference databases ticked on the Build tab**.
3. Read the summary in box 3 — how many samples matched, which names matched
   nothing, and which matched more than one sample.
4. Press **Run**.

##### How a name is matched: only the part left of the first underscore counts

That leading part — the accession or lab ID — is the whole of what gets compared.
Everything after the first underscore is treated as a label (host, country,
lineage, `parsed_reads`) and is ignored, on your list **and** on the project's
sample names. All three of these mean the sample `ERR036186`:

| Pasted | |
|---|---|
| `ERR036186` | the ID on its own |
| `ERR036186_parsed_reads` | ID + a pipeline suffix |
| `ERR036186_Malawi_human_L2` | ID + a descriptive label |

**What you need:** one name per line, and the part before the first underscore
spelled correctly (at least 4 characters). The rest of the line does not matter.

An ID with no underscore at all — a dashed lab ID such as `13-1941-6-S4-L001` —
has to be given in full, or as a leading piece of it (`13-1941`).

**Watch for this:** if two samples share a leading ID (the same accession sequenced
twice, say `ERR036186_run1` and `ERR036186_run2`), one pasted name matches **both**
and both are included. Every such case is listed in box 3 as “matched more than one
sample”. Read it before pressing Run.

Only samples that are **in this project** and already collected into
`vcf_database` can match — build the set on tab 1 first. Names that match nothing
are listed and ignored.

The list decides what that one run compares and nothing else: `vcf_database` is not
changed, and the samples left out are not deleted.

**Reference Lock Check:**

vSNP Step 2 requires all samples use the **same reference genome**.

- ✅ **Single reference detected:** Ready to proceed
  - Message: "Detected reference from Step 1: Mycobacterium_AF2122"
- ❌ **Mixed references detected:** Cannot run Step 2
  - Error: "Mixed references detected: Reference1, Reference2"
  - **Solution:** Create separate projects for each reference

**Why is this required?**
- SNP positions are relative to reference coordinates
- Different references = incompatible coordinate systems
- Tree building requires consistent alignment

### Step 2b: Run

**Steps:**
1. Verify reference matches Step 1 (auto-populated)
2. Click **Run** button
3. Monitor progress in **Live Logs**

**Step 2 Options — `-hash` ("Also run hashed (#) groups")**

A reference's defining-SNP file (`<reference>_define_filter.xlsx`) lists one
defining SNP position per group. A group can be held back by putting a `#` in
front of its position — e.g. `#MTBC0:2096350`. Such a position never matches
anything on a normal run, so the group is silently skipped; that is how
provisional / under-review lineages stay in the file without being reported.
Tick **Also run hashed (#) groups** and vsnp3 strips the `#` and analyses them
too, so you get a table and tree for every group in the file. Nothing else about
the run changes. (`mtbc0_v1.1` currently holds 20 such groups.)

**Processing Steps:**
```
1. Read all *_zc.vcf files
2. Identify positions with AC=1 (allele count = 1)
3. Build SNP position list
4. Extract calls for each sample at each SNP position
5. Handle mixed calls (convert to IUPAC codes)
6. Generate 3 SNP matrices (different sorting)
7. Build phylogenetic tree (RAxML)
8. Annotate SNPs with gene information
9. Group samples if defining SNPs present
10. Create HTML summary report
11. Archive VCF files for reproducibility
```

**Typical Processing Time:**
| Sample Count | SNP Positions | Time |
|--------------|---------------|------|
| 5-10 samples | 100-500 SNPs | 1-2 min |
| 10-50 samples | 500-2000 SNPs | 2-5 min |
| 50-100 samples | 2000-5000 SNPs | 5-15 min |

### Step 2 Outputs

**SNP Matrices (3 versions, same data, different sorting):**

**1. Cascading Matrix (`*_sort_table.xlsx`, `*_sort_table.txt`)**
- **Sorting:** Most common SNPs first → rare SNPs → unique SNPs
- **Purpose:** Reveals evolutionary patterns and population structure
- **Best for:**
  - Understanding relatedness
  - Identifying defining SNPs
  - Seeing selection pressure
  - Publication figures

**Example:**
```
SNP Position  Sample1  Sample2  Sample3  Sample4  Count
100          A        A        A        A        0 (all ref)
250          T        T        T        A        3 (common)
500          G        G        A        A        2 (moderate)
750          C        A        A        A        1 (unique)
```

**2. Alternative Cascading Matrix (`*_alt_sort_table.txt`)**
- **Sorting:** Designed to highlight problematic samples
- **Purpose:** Quality control, outlier detection
- **Best for:**
  - Identifying contamination
  - Finding co-infections (many mixed calls)
  - Spotting sequencing errors

**3. Position-Sorted Matrix (`*_position_sort_table.txt`)**
- **Sorting:** By reference genome position
- **Purpose:** Regional analysis
- **Best for:**
  - Inspecting specific genome regions
  - Hotspot identification
  - Gene-specific SNP analysis

**Phylogenetic Tree:**
- **File:** `*_tree.tre` (Newick format)
- View in: FigTree, iTOL, Dendroscope, R (ape package)
- Shows evolutionary relationships
- Branch lengths = SNP distances

**HTML Summary:**
- **File:** `step2_summary.html`
- Interactive visual report
- Open in any web browser
- Contains:
  - Sample summary table
  - SNP statistics
  - Quality metrics
  - Links to output files

**Group Folders (if defining SNPs exist):**
- Samples grouped by shared defining SNPs
- Each group gets folder with:
  - Group-specific SNP tables
  - FASTA alignment files
  - Statistics and summaries

**Edit the Reference from a SNP Table:**
Each of these buttons asks for a reason, backs up and logs the file it changes, and takes effect on the next Step 2 run.
- **Filter positions…** — click position columns to stop them showing in this group's tables (adds them to the group's list in `*_define_filter.xlsx`).
- **Add defining SNP…** — click one position column and name a new group defined by it (a new column in `*_define_filter.xlsx`).
- **Filter samples…** — click sample names to leave them out of every Step 2 run on this reference (adds them to the Remove from Analysis file).

**Reproducibility Archive:**
- **File:** `vcf_starting_files.zip`
- Contains:
  - All input VCF files
  - Parameters used
  - vSNP version info
- Enables exact replication of analysis

---

## 8. Interpreting Results

### Reading SNP Matrices

SNP matrices show nucleotide calls at variable positions:

**Matrix Structure:**
- **Rows:** Samples (one per sequencing run)
- **Columns:** SNP positions (genomic coordinates)
- **Cells:** Nucleotide calls or special codes

**Cell Values:**

| Symbol | Meaning | Interpretation |
|--------|---------|----------------|
| A, C, G, T | Nucleotide call | High-confidence base call |
| R | A or G (purine) | Mixed call ~50/50 |
| Y | C or T (pyrimidine) | Mixed call ~50/50 |
| M | A or C (amino) | Mixed call ~50/50 |
| K | G or T (keto) | Mixed call ~50/50 |
| S | C or G (strong) | Mixed call ~50/50 |
| W | A or T (weak) | Mixed call ~50/50 |
| N | Low quality or indel | Call below threshold |
| - | Zero coverage | No reads at position |

**Example Matrix:**
```
Position     100    250    500    750
Reference    A      C      G      T
───────────────────────────────────────
Sample1      A      C      G      T    (identical to reference)
Sample2      T      C      G      T    (SNP at position 100)
Sample3      T      Y      G      T    (SNP at 100, mixed at 250)
Sample4      T      C      -      T    (no coverage at 500)
Sample5      A      C      N      T    (low quality at 500)
```

**Interpretation:**
- **Sample 2 & 3** share SNP at position 100 (closely related)
- **Sample 3** has mixed call at 250 (possible co-infection)
- **Sample 4** missing data at position 500 (can't determine relationship there)
- **Sample 5** low confidence at 500 (treat as missing data)

### Understanding Mixed Calls (IUPAC Codes)

**What causes mixed calls?**

**Biological:**
- **Co-infection** - Two strains in same sample (bacterial/viral)
- **Within-host diversity** - Multiple variants circulating
- **Contamination** - Sample混杂 during processing

**Technical:**
- **Low coverage** - Insufficient reads to confidently call
- **Alignment artifacts** - Repetitive regions
- **Sequencing errors** - Random errors creating "mixture"

**How to interpret:**

**Few mixed calls (<5 per sample):**
- ✅ Likely sequencing noise or low coverage
- Usually safe to proceed
- Check if at same positions across samples (artifact)

**Moderate mixed calls (5-20 per sample):**
- ⚠️ Borderline - investigate
- Check coverage at those positions
- Review for pattern (random vs. clustered)

**Many mixed calls (>20 per sample):**
- ❌ Likely biological mixture or contamination
- Check cascading matrix for patterns
- Run Kraken for contamination check
- Consider excluding from phylogenetic tree
- Document in report

**Quality Thresholds:**
- ~95% alternate allele → Called as pure (A, C, G, or T)
- ~90% alternate allele → Called as mixed (IUPAC code)
- <threshold → Called as "N"
- Adjustable in Step 2 with `--qual` parameter

### Phylogenetic Tree Interpretation

**Tree Components:**

```
        ┌── Sample1
    ┌───┤
    │   └── Sample2  (2 SNPs apart)
────┤
    │       ┌── Sample3
    └───────┤
            └── Sample4  (15 SNPs from Sample3)
```

**Branch Lengths:**
- Length = number of SNPs
- Longer branch = more mutations
- Short branches = closely related

**Clades/Clusters:**
- Samples grouping together = recent common ancestor
- Outbreak clusters = very short branches
- Endemic diversity = longer branches

**Root:**
- Usually reference or outgroup
- Basal sample = earliest divergence

**Important Limitations:**

⚠️ **Trees cannot easily show mixed SNP calls!**
- IUPAC codes are ambiguous for tree building
- Mixed samples may have misleading placement
- **Always check SNP matrix** for samples with many mixed calls

**Best Practices:**
- Include outgroup for proper rooting
- Samples with >20 mixed calls → review carefully
- Compare tree topology with SNP matrix patterns
- Bootstrap values indicate node support — but they are **not calculated by default**.
  Step 2's *Bootstrap (replicates)* option (Advanced options) is 0 unless you set it,
  and with 0 replicates RAxML builds the best tree only: the trees that run writes
  carry no support values at all, and the tree viewer's **Bootstrap** tick is greyed
  out with a note saying so. Set 100 replicates to get them. Expect Step 2 to take
  substantially longer — bootstrapping is the slow part — so leave it off unless the
  support values are what you are after.

### Gene Annotations

SNP tables include annotation columns:

**Key Annotation Fields:**
- **Position:** Nucleotide position in reference genome
- **Gene:** Gene name (if in coding region)
- **Product:** Protein function/description
- **Effect:** Synonymous vs. non-synonymous
  - **Synonymous:** Silent mutation (same amino acid)
  - **Non-synonymous:** Changes amino acid
- **Map Quality:** Alignment quality score at position

**Interpretation:**
- **Non-synonymous SNPs:** May affect protein function
- **SNPs in essential genes:** May indicate selection pressure
- **Hotspot regions:** Many SNPs in same gene
- **Intergenic SNPs:** Between genes (regulatory?)

---

## 9. Best Practices & Guidelines

### Reference Selection Strategy

**Initial Unknown Samples:**
1. Use **Auto-detect** for 2-3 representative samples
2. Review QC metrics (zero coverage, SNP count)
3. If good (low zero coverage, reasonable SNPs), use for all
4. If poor, try alternative reference

**Ongoing Surveillance:**
- Use same reference for consistency
- Update only if new closer reference becomes available
- Document reference changes in metadata

**Multiple Organism Types:**
- Create separate projects per organism
- Don't mix M. bovis and M. tuberculosis in same run
- Different references = different projects

### Quality Control Workflow

**Step-by-Step QC:**

1. **After Grab ready-to-run samples (Step 1):**
   - Verify all expected samples present
   - Check R1/R2 pairing is correct

2. **During Step 1 Run:**
   - Monitor Live Logs for errors
   - Check sample status indicators

3. **After Step 1 Complete:**
   - Review the Step 1 Results table
   - Filter flagged samples
   - Investigate outliers:
     - Very high/low SNP count
     - High zero coverage
     - Poor Q20 scores
   - Decide on exclusions
   - Document reasons for excluding samples

4. **Before Step 2:**
   - Verify reference lock (single reference)
   - Confirm VCF count matches expectations
   - Check Step 1 Results shows `Exclusions saved ✓` if you excluded any samples

5. **After Step 2:**
   - Review SNP matrix for patterns
   - Check for samples with many mixed calls
   - Verify tree topology makes biological sense
   - Export results

### Data Management

**Organization:**
- One project per study/outbreak
- Descriptive names with dates
- Archive completed projects monthly
- Keep raw FASTQ in central location (link, don't copy)

**Backup Strategy:**
```bash
# Export important results before archiving
cp step2/*.xlsx results/
cp step2/*.tre results/
cp step2/*.html results/

# Then archive project
# Click "Archive" in GUI

# Periodic backup of all projects
tar -czf vsnp_projects_backup_$(date +%Y%m%d).tar.gz projects/
```

**Disk Space Management:**
- Use symbolic links for FASTQ (don't copy)
- Delete intermediate files if space limited:
  ```bash
  # Safe to delete after QC review:
  rm -rf step1/*/alignment_*/unmapped.bam
  rm -rf step1/*/sourmash/
  ```
- Archive old projects
- Compress FASTQ files (already .gz)

### Reproducibility & Documentation

**What to record:**
- vSNP3 version: `conda list vsnp3`
- Reference genome used
- QC thresholds applied
- Samples excluded (and why)
- Date of analysis
- Any manual filtering/curation

**For Publications:**
- SNP matrix (Excel) → Supplementary Table
- Tree file (.tre) → Figure (via FigTree)
- QC summary CSV → Methods section
- Document in Materials & Methods:
  ```
  "SNP analysis was performed using vSNP3 (Stuber et al. 2024).
   Reads were aligned to [Reference] using BWA-MEM, and variants
   called with FreeBayes (QUAL ≥ 20). Samples with >10% zero
   coverage or <40X average depth were excluded. Phylogenetic
   tree was built using RAxML with GTR-CATI model."
  ```

---

## 10. Advanced Topics

### Re-running Analyses

**Re-run Step 1 with different reference:**
```bash
# Original FASTQ files unchanged
# Just click new reference and Run again
# Previous results overwritten
```

**Re-run Step 2 with different parameters:**
```bash
# VCF files unchanged
# Can modify:
# - Exclusion list
# - Quality thresholds
# - Filters

# No need to re-run Step 1!
```

### Custom Filtering

**Exclude specific SNP positions:**
1. Open SNP matrix in Excel
2. Identify problematic positions (e.g., repetitive regions)
3. Delete those columns
4. Save as new file
5. No need to re-run vSNP - just use filtered table

**Filter by gene/region:**
1. Use position-sorted matrix
2. Extract SNPs in region of interest
3. Build focused tree for that region

### Integration with Other Tools

**View alignments in IGV:**
```bash
# Open IGV
# Genome → Load Genome from File → reference.fasta
# File → Load from File → step1/Sample1/alignment_*/Sample1_nodup.bam
# Navigate to SNP positions
# Inspect coverage, quality, mapping
```

**Build reference-free trees:**
```bash
# For very distant samples
# Use Mashtree or kSNP3

# Mashtree (fast):
conda activate mashtree
mashtree --numcpus 4 download/*.fastq.gz > tree.tre

# kSNP3 (slower, more accurate):
conda activate ksnp
# See vSNP3 docs/instructions/additional_tools.md
```

**Check for contamination:**
```bash
# Kraken2 + Krona
conda activate kraken
kraken2 --db /path/to/db \
        --threads 4 \
        --paired Sample_R1.fastq.gz Sample_R2.fastq.gz \
        --report kraken_report.txt

# Creates HTML with taxonomic breakdown
```

### Troubleshooting Complex Issues

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for detailed solutions to:
- GUI startup failures
- Step 1/2 errors
- Poor alignment quality
- Reference selection problems
- Performance issues

### Getting Help

**Resources:**
- This guide: Comprehensive usage
- [QUICK_REFERENCE.md](QUICK_REFERENCE.md): One-page cheat sheet
- [WORKFLOW_DIAGRAM.md](WORKFLOW_DIAGRAM.md): Visual workflow
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md): Problem solving
- [ALPHA_TESTING.md](ALPHA_TESTING.md): Setup for testers

**External Resources:**
- vSNP3 Paper: https://pmc.ncbi.nlm.nih.gov/articles/PMC11143592/
- GitHub: https://github.com/USDA-VS/vSNP3
- Original vSNP: https://github.com/USDA-VS/vSNP/blob/master/docs/detailed_usage.md

---

## Appendix: Complete Workflow Checklist

**Initial Setup (Once):**
- [ ] Install vSNP3 in conda environment
- [ ] Install pandas, biopython
- [ ] Configure GUI settings and click Save & Refresh
- [ ] Green ✓ beside vSNP3 path and Projects root

**Per-Project Workflow:**
- [ ] Create new project
- [ ] Add FASTQ files (link/upload/SRA)
- [ ] Click Grab ready-to-run samples in Step 1
- [ ] Select reference (auto-detect or manual)
- [ ] Run Step 1
- [ ] Review Step 1 Results (QC)
- [ ] Exclude poor quality samples
- [ ] Verify reference lock (single reference)
- [ ] Run Step 2
- [ ] Review SNP matrices
- [ ] Inspect phylogenetic tree
- [ ] Export results
- [ ] Document analysis parameters
- [ ] Archive project

**Quality Checks:**
- [ ] Average depth ≥40X
- [ ] Zero coverage <5%
- [ ] R1/R2 Q20 >50%
- [ ] SNP count reasonable for organism
- [ ] No samples with excessive mixed calls (>20)
- [ ] Tree topology makes biological sense

**Before Publication:**
- [ ] Export QC summary CSV
- [ ] Export SNP matrix (Excel)
- [ ] Export tree file (.tre)
- [ ] Create publication-quality tree figure
- [ ] Document methods (vSNP version, reference, QC thresholds)
- [ ] Archive analysis for reproducibility

---

**End of Comprehensive User Guide**

*For questions or issues not covered here, please consult the troubleshooting guide or create a GitHub issue.*

**Citation:**
Hicks, Stuber, Lantz, Torchetti, Robbe-Austerman. vSNP: a SNP pipeline for the generation of transparent SNP matrices and phylogenetic trees from whole genome sequencing data sets. BMC Genomics. 2024 Jun 1;25(1):545. PMID: 38822271
