# vSNP GUI Troubleshooting Guide

**Quick solutions to common issues**

---

## GUI Won't Start

### Issue: Backend fails to start

**Error:** `Address already in use` or `Port 8000 is in use`

**Solution:**
```bash
# Find what's using port 8000
lsof -i :8000

# Kill the process
kill -9 <PID>

# Or restart the GUI
./start_gui.sh
```

### Issue: Frontend fails to start

**Error:** `Port 5173 is in use`

**Solution:**
```bash
# Find what's using port 5173
lsof -i :5173

# Kill the process
kill -9 <PID>

# Or let Vite use another port (automatic)
```

### Issue: Missing dependencies

**Error:** `ModuleNotFoundError: No module named 'fastapi'`

**Solution:**
```bash
cd vsnp_gui/backend
source .venv/bin/activate
pip install -r requirements.txt
```

---

## Configuration Issues

### Issue: a SNP table says it is too large to display

A cascade table on a large group can be a thousand samples by ten thousand
positions — over ten million cells, which no browser can lay out. Such a table
is **not** rendered in part: *View* answers immediately with a page that states
the size and offers the two routes that work.

1. **Download the spreadsheet** and open it in Excel, LibreOffice Calc or
   OpenOffice Calc, which handle sheets this size with the colouring intact.
2. **Open the group's tree and click a branch.** The table then opens showing
   only that clade's samples and only the positions where they differ — usually
   the comparison you wanted, and it opens in about a second.

The cut-off is **one million cells** (`FULL_VIEW_MAX_CELLS` in
`backend/app/xlsx_html.py`). Anything at or under it renders in full — every row
and every column, the first 200 rows immediately and the rest as you scroll,
with a **Load more** button as the fallback. There is no row cap: a tall narrow
sheet renders entirely.

Earlier releases showed the first 1,000 × 1,000 corner of an oversized table
behind a "showing the first …" banner. That was withdrawn deliberately: a SNP
table missing most of its positions still reads like a SNP table, and the
banner was the only thing distinguishing the two.

### Issue: how do I view part of a large table? (clade selection)

Open the group's `.tre` from Step 2 Results (*View tree*) and click the branch —
or the node marker at the fork — leading into the clade you want. There is no
mode to switch on: clicking the tree selects clades by default whenever SNP
tables sit beside it, and the bar above the tree says so. The selected tips
highlight, and *Open SNP table for clade* opens the group's table showing **only
those samples and only the positions where they differ from the reference**.

On a 1,000 × 10,000 table a 30-sample clade comes back as a few-thousand-cell
table in about a second, with the colouring and the click-to-IGV cells intact,
and a banner stating exactly what was filtered (plus a link back to the full
table). Missing data (`-`/`N`) does not count as a SNP for the column choice, so
one low-coverage sample cannot drag thousands of positions into view.

Two things to know if a click seems to do nothing:

- **The node markers are the easier target.** A branch is a hairline, so it only
  answers a click within a pixel or two of the line itself. Branches thicken and
  highlight under the cursor to help; the round marker at a fork selects the
  same clade.
- **Check whether *Reroot mode* is ticked.** While it is, a branch click reroots
  the tree instead of selecting a clade. The bar above the tree says which mode
  has the click.

If even the selected clade is too large to lay out, the same too-large page
appears, and the advice becomes to select a smaller clade.

### Issue: the SNP-table preview cache is using space in my home directory

Opening a Step 2 SNP table renders it to HTML, which for the large ones takes
tens of seconds — so the result is cached and every later visit is instant. The
cache lives in `~/.cache/vsnp_gui/xlsx_preview/`. A cached window for one of
the biggest tables is around 35 MB; most are far smaller.

It is capped at **400 MB** by default and drops the least-recently-used entries
once it is full, so it cannot grow without limit. A dropped entry costs one
re-render and nothing else. Two environment variables change this — set them
wherever the app is launched (the OOD `script.sh.erb`, or `sites/site.conf`):

```bash
# Put the cache somewhere other than $HOME — scratch, node-local disk, a
# project volume. Useful when home directories are tightly quota'd.
export VSNP_GUI_PREVIEW_CACHE_DIR=/scratch/$USER/vsnp_gui_preview

# Change the budget, in MB. 0 disables caching entirely: previews still work,
# they just re-render every time (tens of seconds for the biggest tables).
export VSNP_GUI_PREVIEW_CACHE_MB=500
```

To reclaim the space right now, just delete the directory — it is only a cache
and is rebuilt on demand:

```bash
rm -rf ~/.cache/vsnp_gui/xlsx_preview
```

### Issue: Python packages missing (pandas, Bio)

**Error:** a run's log shows `ModuleNotFoundError: No module named 'pandas'` (or `'Bio'`). The GUI has no separate Preflight button; this shows up when a step runs.

**Solution:**
```bash
conda activate vsnp3  # or your environment name
conda install -n vsnp3 pandas biopython -c conda-forge
```

**Alternative (if not using conda):**
```bash
pip install pandas biopython
```

### Issue: vSNP3 scripts not found

**Error:** `vsnp3_step1.py: command not found`

**Possible causes:**
1. vSNP3 not installed
2. Wrong conda environment
3. Incorrect vSNP3 path in settings

**Solution:**
```bash
# Check if vSNP3 is installed
conda activate vsnp3
which vsnp3_step1.py

# If not found, install it:
conda install vsnp3 -c conda-forge -c bioconda

# Update GUI settings with correct path
# vSNP3 path should be the directory containing bin/vsnp3_step1.py
```

### Issue: References not showing up

**Symptoms:** Reference dropdown is empty or missing expected references

**Solution:**
1. Open Reference Editor > Reference Locations. Each location says which list
   it is on (site or personal), how many references it provides, and, for one
   this account cannot open, why.
2. The site list is `<SITE_ROOT>/refs/vsnp3/locations/reference_locations.txt`;
   your own additions are `reference_locations` in
   `~/.config/vsnp_gui/config.json`.
3. Ensure reference folders exist at the listed paths and that your account
   can open them.

---

## Step 1 Issues

### Issue: No samples created after Grab ready-to-run samples

**Symptoms:** Grab ready-to-run samples finishes but no sample folders appear

**Possible causes:**
1. No FASTQ files in download directory
2. Wrong file naming (not `*R1*.fastq.gz` / `*R2*.fastq.gz`)
3. Files not gzip compressed

**Solution:**
```bash
# Check download directory
ls -la download/

# Verify FASTQ file naming
# Good: Sample1_R1.fastq.gz, Sample1_R2.fastq.gz
# Good: Sample1_1.fastq.gz, Sample1_2.fastq.gz
# Bad: Sample1.R1.fq, Sample1_forward.fastq

# Re-compress if needed
gzip *.fastq
```

### Issue: Step 1 Run fails immediately

**Error in logs:** `Reference not found` or `Cannot open reference`

**Solution:**
1. Verify reference exists:
   ```bash
   ls /path/to/vsnp3/dependencies/Mycobacterium_AF2122/
   ```
2. Check reference name matches exactly (case-sensitive!)
3. Try auto-detect instead of manual selection

### Issue: FreeBayes fails or hangs

**Symptoms:** Step 1 runs for hours without completing

**Possible causes:**
1. Very large FASTQ files (>10GB each)
2. Insufficient memory (<8GB)
3. Corrupted BAM file

**Solution:**
```bash
# Check sample directory for errors
cd step1/SampleName
tail -100 run_step1.log

# Look for specific error messages
# Common: "out of memory", "segmentation fault"

# If memory issue, close other applications
# If persistent, try on machine with more RAM
```

### Issue: Low mapping rate

**QC shows:** `<50% reads mapped`

**Possible causes:**
1. Wrong organism/reference
2. Contamination
3. Poor sequencing quality
4. Adapter sequences not removed

**Solution:**
```bash
# Run Kraken to identify reads
conda activate kraken
kraken2 --db /path/to/database \
        --threads 4 \
        --paired Sample_R1.fastq.gz Sample_R2.fastq.gz \
        --output kraken_output.txt \
        --report kraken_report.txt

# View results
cat kraken_report.txt | head -20

# If wrong organism, select correct reference
# If contaminated, clean FASTQ files first
```

---

## Quality Control Issues

### Issue: High zero coverage (>10%)

**Interpretation:** Poor alignment to reference

**Possible causes:**
1. Reference too distant
2. Wrong organism
3. Missing regions in sequencing

**Solution:**
1. Check SNP count - if very high, try closer reference
2. Run with auto-detect to find best reference
3. If still high, consider:
   - Sample quality (check Q20 scores)
   - Sequencing depth (check average depth)
   - Reference-free phylogeny (Mashtree/kSNP)

### Issue: Very high SNP count (>1000 for bacteria)

**Interpretation:** Sample too distant from reference

**Rule of thumb:** SNPs >10% of genome size = problematic

**Solution:**
```bash
# Calculate acceptable SNP threshold
# E.g., M. bovis genome ~4.3 Mb
# 10% = 430,000 bp = 43,000 SNPs (way too high!)
# Aim for <1,000 SNPs for bacterial genomes

# Try closer reference or use reference-free methods
```

### Issue: Many mixed calls (>50 SNPs per sample)

**Interpretation:** Possible co-infection or contamination

**What it means:**
- Mixed calls (IUPAC codes) = both reference and alternate alleles present
- A few (<5) = sequencing noise (OK)
- Many (>20) = co-infection, contamination, or heterozygosity

**Solution:**
1. Review sample history - known co-infection?
2. Check if pattern affects multiple samples (contamination event?)
3. Run Kraken to identify contaminants
4. Consider excluding sample from Step 2 analysis
5. If biological (co-infection), document in report

### Issue: Step 1 Results shows "No stats loaded yet"

**Symptoms:** QC table in the Step 1 Results panel is empty after Step 1 completes (click **Refresh** there first)

**Possible causes:**
1. Step 1 didn't complete successfully
2. No `*_stats.xlsx` files generated
3. Pandas not installed or wrong version

**Solution:**
```bash
# Check if stats files exist
ls step1/*/*.xlsx

# If missing, check Step 1 logs
cd step1/SampleName
tail run_step1.log

# Verify pandas version
conda list pandas
# vSNP3 requires pandas <2.0

# If pandas >=2.0, downgrade:
conda install pandas -c conda-forge
```

---

## Step 2 Issues

### Issue: Mixed references error

**Error:** `Mixed references detected: Reference1, Reference2. Split into separate runs.`

**Explanation:** Step 2 cannot combine samples aligned to different references

**Solution:**
```bash
# Option 1: Create separate projects
# Project_Ref1 (samples aligned to Reference1)
# Project_Ref2 (samples aligned to Reference2)

# Option 2: Re-run Step 1 with consistent reference
# Select all samples to use same reference
```

**Not a mismatch: the same FASTA under another file name.** A VCF records its
reference by file name (`##reference=`, and the `alignment_<name>/` folder),
but what decides whether positions can be compared is the coordinate system:
the `##contig=<ID=…,length=…>` lines. When a VCF names another FASTA but its
contigs are exactly the project reference's — every sequence name and length —
the GUI counts it as the project's reference and says so under Reference check
("*N* VCFs name *X* as their reference, but their contigs … are exactly *Y*'s").
Nothing needs renaming or editing. A VCF whose lengths differ, that lacks a
segment, or that records no contig lines is still treated as a different
reference.

### Issue: No VCF files found for Step 2

**Symptoms:** Step 2 shows no VCFs (`VCFs in set: 0`, and Run is disabled)

**Possible causes:**
1. Step 1 not completed
2. No `*_zc.vcf` files in step1 directories
3. This project's **vcf_database** box not ticked on the Compare this project tab, and no reference database ticked

**Solution:**
```bash
# Check for VCF files
find step1 -name "*_zc.vcf"

# If missing, Step 1 didn't complete
# Check sample statuses in Step 1 panel
# Re-run failed samples
```

**Check the comparison set:**
- Step 1 adds each sample's VCF to `step2/vcf_database/` as it finishes, and Step 2's **Run** adds any that are missing
- Verify VCFs in `step2/vcf_database/` (`step2/vcf_source/` in projects made before the rename)

### Issue: RAxML fails to build tree

**Error in logs:** `RAxML error` or `Tree building failed`

**Possible causes:**
1. Too few samples (<3)
2. All samples identical (no SNPs)
3. Insufficient memory

**Solution:**
```bash
# Check number of VCF files
ls step2/vcf_database/*.vcf* | wc -l

# Need at least 3 samples for tree
# If >=3, check SNP matrix for variation

# View log
cd step2
tail -50 run_step2.log
```

### Issue: Step 2 Results show no outputs

**Symptoms:** "No Step 2 outputs found yet" after successful run

**Solution:**
```bash
# Check if files actually exist
ls step2/*.html step2/*.xlsx step2/*.tre

# If files exist, click Refresh in Step 2 Results
# If no files, check Step 2 logs for errors
```

---

## File & Data Issues

### Issue: FASTQ files not linking

**Symptoms:** Linking from **Inputs** → **Add local FASTQ** (**Browse server files…** → **Link all FASTQs in this folder**, or **Custom path…** → **Link**) finishes but no files appear in download/

**Possible causes:**
1. Path incorrect
2. No `*.fastq.gz` files in directory
3. Permission issues

**Solution:**
```bash
# Verify path exists and contains FASTQ
ls /path/to/fastq_dir/*.fastq.gz

# Check permissions
ls -la /path/to/fastq_dir/

# Try absolute path instead of relative
# Use: /Users/name/data/fastqs
# Not: ~/data/fastqs or ./fastqs
```

### Issue: SRA download fails

**Error:** `SRA download failed` or `fasterq-dump: command not found`

**Possible causes:**
1. SRA Toolkit not installed
2. Network connectivity issues
3. Invalid accession number

**Solution:**
```bash
# Install SRA Toolkit
conda install sra-tools -c bioconda

# Test manually
fastq-dump --split-files SRR10321138

# If network issue, GUI will try ENA fallback
# Check Live Logs for progress

# Verify accession is correct:
# Valid: SRR10321138, ERR123456, DRR456789
# Invalid: SRP123456 (project, not run)
```

### Issue: Disk space full

**Error:** `No space left on device`

**Solution:**
```bash
# Check available space
df -h

# Find large files
du -sh */

# Clean up:
# - Delete old projects (use Archive first!)
# - Remove debug files (alignment_*/ if not needed)
# - Delete intermediate files:
rm -rf step1/*/unmapped_reads/
rm -rf step1/*/sourmash/

# Use symlinks instead of copying FASTQ files
```

---

## Browser/UI Issues

### Issue: Page not loading (localhost:5173)

**Symptoms:** Browser shows "Can't connect" or blank page

**Solution:**
```bash
# Check if frontend is running
lsof -i :5173

# If not running:
cd vsnp_gui/frontend
npm run dev

# Check browser console (F12) for errors
# Try different browser (Chrome/Firefox/Safari)
```

### Issue: Buttons not working

**Symptoms:** Clicking buttons does nothing

**Solution:**
1. Check browser console (F12) for JavaScript errors
2. Hard refresh page (Cmd+Shift+R on Mac, Ctrl+Shift+R on Windows)
3. Clear browser cache
4. Check if backend is running (API calls failing)

### Issue: Live Logs not updating

**Symptoms:** Job running but logs frozen

**Solution:**
1. Check job status indicator (should show "running")
2. Refresh page
3. Check backend logs for errors:
   ```bash
   tail -f backend/.venv/lib/python*/site-packages/uvicorn.log
   ```

---

## Project Management Issues

### Issue: Cannot delete/archive project

**Error:** `Project not found` or operation fails silently

**Solution:**
```bash
# Check project exists
ls projects/

# Check backend logs for permission errors
# Ensure project directory is not in use

# Manual deletion (as last resort):
rm -rf projects/ProjectName/

# Don't forget to create backup first:
tar -czf ProjectName_backup.tar.gz projects/ProjectName/
```

### Issue: Project shows wrong file counts

**Symptoms:** FASTQ count is wrong, VCF count incorrect

**Solution:**
- Click project again to refresh counts
- Close and reopen GUI
- Counts update automatically, but may lag
- Check actual files:
  ```bash
  find projects/ProjectName/download -name "*.fastq.gz" | wc -l
  ```

---

## Performance Issues

### Issue: GUI is very slow

**Possible causes:**
1. Too many projects
2. Large log files
3. Insufficient system resources

**Solution:**
```bash
# Archive old projects
# GUI manages active projects more efficiently

# Clean up large log files
find . -name "*.log" -size +100M

# Check system resources
top  # or Activity Monitor on Mac

# Close other applications
# Allocate more RAM if running in VM
```

### Issue: switching to a large project is slow on shared storage

On a network filesystem (NFS, GPFS, Lustre) every file check is a round trip
to the server, and a project switch makes several per sample — a
9,000-sample project is tens of thousands. The backend makes those checks
concurrently, sixteen at a time by default, so they overlap instead of
queueing. The width is one environment variable, set wherever the app is
launched (the OOD `script.sh.erb`, or `sites/site.conf`):

```bash
# More in flight helps a fast parallel filesystem; fewer is gentler on a
# busy NFS server. 1 makes every check one at a time, as before v0.4.105.
export VSNP_GUI_FS_WORKERS=16
```

The same width applies to Step 2 staging (copying the chosen VCFs into the run
folder) and to VCF import. A newly started backend — every Open OnDemand launch
— reads the Step 1 status it last worked out from
`step1/.step1_status_cache.json` instead of opening every sample's files again;
it is only a cache, and deleting it costs one slower first visit.

### Issue: Step 1 taking very long (>1 hour per sample)

**Expected times:**
- Bacterial genome (4Mb, 50X): 5-15 min
- Large genome (>50Mb): 30-60 min
- Viral genome (<1Mb): 2-5 min

**If much slower:**
1. Check CPU usage - should be 100% (or close)
2. Check disk I/O - slow disks cause delays
3. Network drive? Copy files locally first
4. Insufficient RAM - check for swapping

---

## Common Error Messages

### `vSNP3 path is not set`

**Solution:** Set the vSNP3 path in Settings to the conda environment directory (e.g. `~/miniconda3/envs/vsnp3`)

### `vsnp3_step1.py not found`

**Solution:** Install vSNP3 or correct path in Settings

### `Reference type is required for Step 2`

**Solution:** Step 2 has no reference selector. It uses the project's reference (picked when the project was created), or else the one reference all of the project's Step 1 samples were run against; the **Reference:** badge above **Run** shows which. If the badge is missing, the Step 1 samples used more than one reference or none: run them against a single reference, or create the project with a reference

### `No FASTQ files found`

**Solution:** Check download/ directory has `*.fastq.gz` files

### `VCF file has wrong chromosome`

**Meaning:** Sample VCF doesn't match reference

**Solution:** Re-run Step 1 with correct reference for that sample

---

## Getting More Help

### Enable Debug Mode

For better error messages:
1. Step 1: Check **Debug** checkbox before running
2. Keeps intermediate files
3. More verbose logging

### Collect Diagnostic Information

When reporting issues, include:
```bash
# System info
uname -a
python --version
conda --version

# GUI version
cd vsnp_gui
git log -1 --oneline

# Error logs
cat step1/SampleName/run_step1.log
tail -100 backend/.venv/*/uvicorn.log

# File structure
tree -L 2 projects/ProjectName/
```

### Check Online Resources

- **vSNP3 GitHub Issues:** https://github.com/USDA-VS/vSNP3/issues
- **vSNP Paper:** https://pmc.ncbi.nlm.nih.gov/articles/PMC11143592/
- **User Guide:** `USER_GUIDE.md`
- **Alpha Testing Guide:** `ALPHA_TESTING.md`

---

## Emergency Recovery

### Corrupted Project

If project is corrupted but has valuable data:
```bash
cd projects/ProjectName

# Backup first!
tar -czf ../ProjectName_emergency_backup.tar.gz .

# Try to salvage specific files
cp step1/*/Sample*_zc.vcf ../rescued_vcfs/
cp step2/*.xlsx ../rescued_results/

# Create new project and import files
```

### Complete GUI Reset

If GUI is completely broken:
```bash
cd vsnp_gui

# Backup projects
cp -r projects ~/vsnp_projects_backup

# Reset backend
cd backend
rm -rf .venv data/
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Reset frontend
cd ../frontend
rm -rf node_modules/ dist/
npm install

# Restart
cd ..
./start_gui.sh
```

---

*For issues not covered here, please create a GitHub issue or contact support*
