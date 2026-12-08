import logging
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

# NCBI eutils rate limits: 3 req/s without an API key, 10 req/s with one.
# Stay slightly under either limit so we don't trip 429 under load. Once we
# do trip 429 NCBI typically blocks for several seconds before recovering.
_NCBI_API_KEY = (os.environ.get("NCBI_API_KEY") or "").strip()
_MIN_INTERVAL = 0.11 if _NCBI_API_KEY else 0.40
_RETRY_BACKOFFS = (1.0, 2.0, 4.0, 8.0)  # seconds to wait between retries on 429

_last_call_at = 0.0


class SRAExpansionError(Exception):
    """Raised when SRA-accession expansion against eutils fails so the caller
    can decide whether to abort or proceed with the unexpanded input."""


def _eutils_get(url: str, timeout: int) -> bytes:
    """GET an eutils URL with simple in-process rate limiting and 429 retry."""
    global _last_call_at
    if _NCBI_API_KEY and "api_key=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}api_key={_NCBI_API_KEY}"
    for attempt in range(len(_RETRY_BACKOFFS) + 1):
        # Throttle to MIN_INTERVAL since last call across the process.
        elapsed = time.monotonic() - _last_call_at
        if elapsed < _MIN_INTERVAL:
            time.sleep(_MIN_INTERVAL - elapsed)
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                _last_call_at = time.monotonic()
                return response.read()
        except urllib.error.HTTPError as e:
            _last_call_at = time.monotonic()
            if e.code == 429 and attempt < len(_RETRY_BACKOFFS):
                wait = _RETRY_BACKOFFS[attempt]
                logger.warning("eutils 429; backing off %.1fs (attempt %d)", wait, attempt + 1)
                time.sleep(wait)
                continue
            raise
    raise RuntimeError("unreachable")


def expand_accessions(accessions: List[str], *, strict: bool = False) -> List[str]:
    """Expand a list of SRA project / study / experiment / sample accessions to
    their underlying run accessions (SRR/ERR/DRR).

    Already-run accessions pass through unchanged. With strict=True, a failed
    expansion raises SRAExpansionError; with strict=False (default, legacy
    behavior) the unexpanded input is returned for that entry. Callers that
    care about expansion fidelity should use strict=True.
    """
    return expand_accessions_with_mapping(accessions, strict=strict)[0]


def expand_accessions_with_mapping(
    accessions: List[str], *, strict: bool = False
) -> tuple[List[str], List[tuple[str, List[str]]]]:
    """Like `expand_accessions`, but also returns the input→runs mapping so
    callers can persist a crosswalk file alongside the downloaded fastqs.

    Returns (flat_run_list, mapping) where:
      - flat_run_list is what `expand_accessions` returns (used to build the
        download script)
      - mapping is a list of (input_accession, [resolved_run, ...]) tuples
        preserving input order, including duplicates if the caller passed
        the same SRS twice. Each mapping entry tells you which sample-level
        accession produced which runs — essential for cross-walking results
        back to the original input list.
    """
    expanded: List[str] = []
    mapping: List[tuple[str, List[str]]] = []
    for acc in accessions:
        acc = acc.strip()
        if not acc:
            continue
        if not is_valid_accession(acc):
            raise SRAExpansionError(
                f"{acc!r} is not a valid accession (letters, digits, dot, "
                "underscore and hyphen only)"
            )
        if acc.startswith(("SRR", "ERR", "DRR")):
            expanded.append(acc)
            mapping.append((acc, [acc]))
            continue
        try:
            runs = _expand_single(acc)
            expanded.extend(runs)
            mapping.append((acc, runs))
        except SRAExpansionError:
            if strict:
                raise
            logger.warning("SRA expansion failed for %s; using literal", acc)
            expanded.append(acc)
            mapping.append((acc, [acc]))
    return expanded, mapping


def write_crosswalk_tsv(download_dir: Path, mapping: List[tuple[str, List[str]]]) -> Path:
    """Write a 2-column TSV recording the input→runs resolution. One line per
    input accession; multiple runs joined by comma in the second column.

    Lives at <download_dir>/sra_crosswalk.tsv. Appended to (not overwritten)
    so multiple download batches into the same project preserve history;
    duplicate input rows are tolerated and intentional (they mean the user
    submitted the same accession in two batches)."""
    crosswalk_path = download_dir / "sra_crosswalk.tsv"
    is_new = not crosswalk_path.exists()
    with crosswalk_path.open("a", encoding="utf-8") as fh:
        if is_new:
            fh.write("# SRS/DRS/SRX → SRR/DRR resolution. Generated at download time.\n")
            fh.write("input\tresolved_runs\n")
        for inp, runs in mapping:
            fh.write(f"{inp}\t{','.join(runs)}\n")
    return crosswalk_path


# An SRA/ENA/DDBJ accession as it may appear in a generated shell script.
# Real values are SRR/ERR/DRR/SRX/SRS/SRP/PRJNA/SAMN + digits; the charset also
# admits the dot/underscore/hyphen forms NCBI occasionally returns. Anything
# else is refused rather than quoted, because these values are interpolated into
# a bash array literal inside DOUBLE quotes, where $(...) and `...` expand.
_SRA_ACC_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")


def is_valid_accession(acc: str) -> bool:
    return bool(_SRA_ACC_RE.match((acc or "").strip()))


def _expand_single(accession: str) -> List[str]:
    try:
        xml_data = _eutils_get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
            f"?db=sra&term={accession}&usehistory=y",
            timeout=10,
        )
        root = ET.fromstring(xml_data)
        ids = [e.text for e in root.findall(".//Id") if e.text]
        if not ids:
            return [accession]
        fetch_xml = _eutils_get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
            f"?db=sra&id={','.join(ids)}",
            timeout=30,
        )
        fetch_root = ET.fromstring(fetch_xml)
        runs = [
            run.get("accession")
            for run in fetch_root.findall(".//RUN")
            if run.get("accession")
        ]
        return runs or [accession]
    except (urllib.error.HTTPError, urllib.error.URLError, ET.ParseError, TimeoutError) as e:
        raise SRAExpansionError(f"could not resolve {accession}: {type(e).__name__}: {e}") from e


_OUTCOMES = {"ok": "downloaded", "fail": "failed", "skip_step1": "already_in_step1"}


def progress_summary(download_root: Path) -> Dict[str, Any]:
    """Where a download stands, read from the record its script keeps in
    <download_root>/.sra_progress (see build_download_script).

    Per accession: finished (with its outcome), running (with the bytes on disk
    so far and when they last grew), or still waiting for a worker. The bytes
    are every file in the folder named for the accession (<acc>.sra.part,
    <acc>_1.fastq.gz.part, <acc>_1.fastq while fasterq-dump writes it, …), so a
    transfer that has stopped moving shows as one whose last change is old."""
    pdir = download_root / ".sra_progress"
    out: Dict[str, Any] = {
        "total": 0, "route": "", "running": [], "waiting": 0,
        "finished": {"downloaded": [], "failed": [], "already_in_step1": []},
    }
    try:
        accs = [a.strip() for a in (pdir / "accessions").read_text(encoding="utf-8").splitlines() if a.strip()]
    except OSError:
        return out
    try:
        out["route"] = (pdir / "route").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    out["total"] = len(accs)
    files: List[tuple] = []
    try:
        for entry in os.scandir(download_root):
            if entry.is_file(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                files.append((entry.name, st.st_size, st.st_mtime))
    except OSError:
        pass
    for acc in accs:
        try:
            outcome = (pdir / f"{acc}.done").read_text(encoding="utf-8").strip()
        except OSError:
            outcome = ""
        if outcome:
            out["finished"].setdefault(_OUTCOMES.get(outcome, "failed"), []).append(acc)
            continue
        try:
            started = (pdir / f"{acc}.start").stat().st_mtime
        except OSError:
            out["waiting"] += 1
            continue
        mine = [f for f in files if f[0].startswith(acc + ".") or f[0].startswith(acc + "_")]
        if any(name == acc + ".sra" for name, _s, _m in mine):
            phase = "converting"
        elif any(name.endswith(".part") for name, _s, _m in mine):
            phase = "downloading"
        elif mine:
            phase = "finishing"
        else:
            phase = "starting"
        out["running"].append({
            "accession": acc,
            "started": started,
            "bytes": sum(s for _n, s, _m in mine),
            "last_change": max([m for _n, _s, m in mine] + [started]),
            "phase": phase,
        })
    return out


def build_download_script(
    download_dir: Path,
    accessions: List[str],
    allow_insecure_https: bool,
    concurrency: int = 4,
    step1_dir: Path | None = None,
    report_path: Path | None = None,
) -> str:
    """Generate a bash script that downloads each accession via xargs -P
    parallelism. concurrency caps simultaneous workers — past ~4-6 NCBI's
    per-IP S3 throttling and the local fasterq-dump CPU/disk start to bite,
    so 4 is the documented sweet spot.

    step1_dir is the project's step1/ folder. When given, an accession that has
    already been aligned there is skipped (and reported as such) instead of being
    re-fetched over the network — Step 1 keeps its own copy of the reads, so the
    download/ copy can be gone while the sample is fully processed.

    report_path, when given, is a TSV the script (over)writes at the end with one
    ``outcome<TAB>accession`` row per accession (downloaded / already_in_step1 /
    failed). It's the persistent, machine-readable record of the last download so
    the UI can show which accessions were skipped-because-already-run without the
    user having to scroll the live log — the point being that with hundreds of
    samples a skipped one leaves no other on-screen trace."""
    curl_insecure = "-k" if allow_insecure_https else ""
    concurrency = max(1, int(concurrency))
    # Re-validated at the interpolation site itself: accessions also arrive from
    # eutils XML, and this is the line that becomes shell.
    for _a in accessions:
        if not is_valid_accession(_a):
            raise SRAExpansionError(f"refusing to build a download script for {_a!r}")
    acc_block = "\n".join([f'    "{a}"' for a in accessions])
    # Empty string disables the Step 1 skip check (older callers / no project).
    step1_dir_str = str(step1_dir) if step1_dir is not None else ""
    # Empty string disables report writing (older callers / no project).
    report_path_str = str(report_path) if report_path is not None else ""

    return f"""#!/bin/bash
set -u

cd "{download_dir}"

# Project's step1/ folder (empty = skip check disabled). Used by
# already_in_step1 to avoid re-downloading a sample that's already been aligned.
STEP1_DIR="{step1_dir_str}"
# Persistent per-accession outcome report (empty = disabled).
REPORT_PATH="{report_path_str}"

# ── Tool detection ──────────────────────────────────────────────
HAS_WGET=0; HAS_FASTERQ=0; HAS_ENADATAGET=0; HAS_CURL=0; HAS_PIGZ=0

if command -v wget >/dev/null 2>&1; then
  HAS_WGET=1; echo "[OK] wget found: $(command -v wget)"
else
  echo "[OK] wget not found; curl fetches from NCBI instead"
fi

if command -v fasterq-dump >/dev/null 2>&1; then
  HAS_FASTERQ=1; echo "[OK] fasterq-dump found: $(command -v fasterq-dump)"
else
  # Not a fault, but it decides how fast this run is, so say what it means and
  # how to fix it rather than one word no one can act on (Ames, 2026-11-20:
  # four minutes at 50 kB/s on the fallback, with "[MISSING]" the only clue).
  echo "[MISSING] fasterq-dump — the fast route (NCBI S3 + fasterq-dump) is off."
  echo "          Reads will come from the European archive over curl instead,"
  echo "          which on a slow link can be many times slower."
  echo "          To turn the fast route on, in the tools folder:"
  echo "              bin/bdtools pull && bin/bdtools update-packages vsnp_gui"
  echo "          That installs sra-tools, which tools.yml pins for vsnp_gui."
fi

if command -v enaDataGet >/dev/null 2>&1; then
  HAS_ENADATAGET=1; echo "[OK] enaDataGet found: $(command -v enaDataGet)"
else
  echo "[MISSING] enaDataGet — Method 2 (ENA Data Get) will be skipped"
fi

if command -v curl >/dev/null 2>&1; then
  HAS_CURL=1; echo "[OK] curl found: $(command -v curl)"
else
  echo "[MISSING] curl — Method 3 (ENA HTTPS/FTP) will be skipped"
fi
# A transfer that stops moving has to end. curl sets no limit of its own: a
# connection that goes quiet midway is waited on for ever, and the job then
# says "Downloading" until someone kills it (Ames HPC, 2026-11-19: SRR34371563
# stopped at 12.2 of 50.3 MB and sat there). Under 1 KB/s for 60 s is a stall;
# curl ends with exit 28 and fetch_resumable carries on from the bytes it has.
CURL_STALL="--connect-timeout 30 --speed-limit 1024 --speed-time ${{SRA_STALL_SECONDS:-60}}"

if command -v pigz >/dev/null 2>&1; then
  HAS_PIGZ=1; echo "[OK] pigz found (fast compression)"
else
  echo "[OK] pigz not found, will use gzip"
fi

# Check that at least one download method is available. Method 1 needs
# fasterq-dump and a way to fetch the .sra file: curl (preferred, it has a stall
# limit and resumes) or wget. It used to need wget specifically, so a machine
# with curl and sra-tools but no wget fell through to the slow European route.
CAN_METHOD1=0; CAN_METHOD2=0; CAN_METHOD3=0
if [ "$HAS_FASTERQ" -eq 1 ] && {{ [ "$HAS_CURL" -eq 1 ] || [ "$HAS_WGET" -eq 1 ]; }}; then CAN_METHOD1=1; fi
if [ "$HAS_ENADATAGET" -eq 1 ]; then CAN_METHOD2=1; fi
if [ "$HAS_CURL" -eq 1 ]; then CAN_METHOD3=1; fi

if [ "$CAN_METHOD1" -eq 0 ] && [ "$CAN_METHOD2" -eq 0 ] && [ "$CAN_METHOD3" -eq 0 ]; then
  echo "[DEPENDENCY_ERROR] No download methods available. Install sra-tools (fasterq-dump), enaDataGet, or curl."
  exit 1
fi

# ── Progress record, read by the GUI while the job runs ─────────
# .sra_progress/accessions   every accession of this run, one per line
# .sra_progress/route        "ncbi" when the fast route is on, else "ena"
# .sra_progress/<acc>.start  written when a worker picks the accession up
# .sra_progress/<acc>.done   ok / fail / skip_step1 when it is finished
# The job log alone could not say which samples were still going: a transfer
# that went quiet left "Downloading 9 accessions…" and a timer on screen for as
# long as it hung, with nothing to say that 8 were done and which one was not
# (NCAH, 2026-12-07). The dot-folder is invisible to the Inputs list and to Grab.
PROGRESS_DIR=".sra_progress"
rm -rf "$PROGRESS_DIR"; mkdir -p "$PROGRESS_DIR"
if [ "$CAN_METHOD1" -eq 1 ]; then echo ncbi > "$PROGRESS_DIR/route"; else echo ena > "$PROGRESS_DIR/route"; fi

echo ""

# ── Helper functions ────────────────────────────────────────────

already_have() {{
  local acc="$1"
  # A pair counts only when BOTH mates are here. ENA can serve one mate and
  # refuse the other, and a lone mate used to count as "have": pressing
  # Download again then skipped the sample, and it went on to Step 1 as half
  # of a pair.
  if [ -f "${{acc}}_1.fastq.gz" ] && [ -f "${{acc}}_2.fastq.gz" ]; then
    return 0
  fi
  if [ -f "${{acc}}_1.fastq.gz" ] || [ -f "${{acc}}_2.fastq.gz" ]; then
    return 1
  fi
  # Check for single-end file
  if [ -f "${{acc}}.fastq.gz" ]; then
    return 0
  fi
  return 1
}}

# True if this accession has already been ALIGNED in the project's Step 1.
# Mirrors the backend's own "run" signal (main.py step1_status): the per-sample
# .provenance/exit_code sentinel written as 0 on success, or — for legacy
# projects predating the sentinel — a finished alignment's *_nodup.bam. Reads
# staged into step1/ but not yet aligned do NOT count, so a sample you set up
# but never ran can still be (re)fetched.
already_in_step1() {{
  local acc="$1"
  [ -n "$STEP1_DIR" ] || return 1
  local d="$STEP1_DIR/$acc"
  [ -d "$d" ] || return 1
  if [ -f "$d/.provenance/exit_code" ] && [ "$(cat "$d/.provenance/exit_code" 2>/dev/null)" = "0" ]; then
    return 0
  fi
  if ls "$d"/alignment_*/*_nodup.bam >/dev/null 2>&1; then
    return 0
  fi
  return 1
}}

compress_fastqs() {{
  local acc="$1"
  for fq in "${{acc}}"*.fastq; do
    if [ -f "$fq" ]; then
      echo "  Compressing $fq"
      if [ "$HAS_PIGZ" -eq 1 ]; then
        pigz "$fq"
      else
        gzip "$fq"
      fi
    fi
  done
}}

# A paired run can also carry a few reads whose mate is missing. fasterq-dump
# --split-3 writes those to <acc>.fastq beside <acc>_1/_2, and ENA serves them
# as a third file. Nothing uses them: Step 1 aligns the pair. Left in download/
# the file was listed as a second, single-end sample of the same name, so nine
# accessions showed as ten samples (SRR6797355: a 52 kB file beside two 71 MB
# mates; NCAH, 2026-12-07).
drop_unpaired_leftover() {{
  local acc="$1"
  if [ -f "${{acc}}_1.fastq.gz" ] && [ -f "${{acc}}_2.fastq.gz" ] && [ -f "${{acc}}.fastq.gz" ]; then
    echo "  [$acc] paired run: removed $(human "$(size_of "${{acc}}.fastq.gz")") of reads without a mate (${{acc}}.fastq.gz); Step 1 aligns the pair"
    rm -f "${{acc}}.fastq.gz"
  fi
}}

# ── Method 1: NCBI's copy on S3 + fasterq-dump ─────────────────

method1() {{
  local acc="$1"
  if [ "$CAN_METHOD1" -eq 0 ]; then return 1; fi

  echo "  [Method 1] NCBI (S3) + fasterq-dump"
  local sra_file="${{acc}}.sra"
  local url="https://sra-pub-run-odp.s3.amazonaws.com/sra/${{acc}}/${{acc}}"

  # Fetched with the same stall limit, resume and progress lines as the ENA
  # route. It was `wget -q` with no time limit: a transfer that went quiet
  # printed nothing and never ended, so the whole download sat at 8 of 9 for
  # as long as anyone waited, and only a second Download fetched the ninth
  # (NCAH, 2026-12-07). wget is the fallback only where curl is missing, and
  # then with a time limit too.
  if [ "$HAS_CURL" -eq 1 ]; then
    if ! fetch_resumable "$url" "$sra_file" none; then
      echo "  [Method 1] download from NCBI failed"
      rm -f "$sra_file"
      return 1
    fi
  elif ! wget -q -c --timeout=60 --tries=5 -O "$sra_file" "$url" 2>&1; then
    echo "  [Method 1] wget download failed"
    rm -f "$sra_file"
    return 1
  fi

  if [ ! -s "$sra_file" ]; then
    echo "  [Method 1] Downloaded file is empty"
    rm -f "$sra_file"
    return 1
  fi

  # Convert with fasterq-dump --split-3 (handles single and paired)
  echo "  [$acc] converting to FASTQ (fasterq-dump)"
  if ! fasterq-dump --split-3 "$sra_file" 2>&1; then
    echo "  [Method 1] fasterq-dump conversion failed"
    rm -f "$sra_file"
    return 1
  fi

  rm -f "$sra_file"
  compress_fastqs "$acc"
  drop_unpaired_leftover "$acc"
  return 0
}}

# ── Method 2: enaDataGet ───────────────────────────────────────

method2() {{
  local acc="$1"
  if [ "$CAN_METHOD2" -eq 0 ]; then return 1; fi

  echo "  [Method 2] enaDataGet"
  if ! enaDataGet --format fastq "$acc" 2>&1; then
    echo "  [Method 2] enaDataGet failed"
    return 1
  fi

  # enaDataGet puts files in a subdirectory named after the accession
  if [ -d "$acc" ]; then
    mv "$acc"/*.fastq.gz . 2>/dev/null || true
    mv "$acc"/*.fastq . 2>/dev/null || true
    rmdir "$acc" 2>/dev/null || true
  fi

  compress_fastqs "$acc"
  drop_unpaired_leftover "$acc"
  return 0
}}

# ── Method 3: ENA curl (HTTPS then FTP fallback) ───────────────

size_of() {{
  if [ -f "$1" ]; then echo $(( $(wc -c < "$1") )); else echo 0; fi
}}

# Fetch one URL into "<name>.part" and give it its real name only when it is
# whole, so a file still arriving (or abandoned) is never listed as ready to
# run. A try that added bytes is followed by another that resumes where it
# stopped (-C -), up to 30 of them; three tries in a row that add nothing end
# it, which is what covers ENA's 403-under-load and a dead link alike. curl's
# own --retry is not used: it starts the file again from the beginning.
# Bytes as a person reads them, for the one-line-per-event log below.
human() {{
  awk -v b="$1" 'BEGIN {{
    if (b >= 1048576) printf "%.1f MB", b/1048576;
    else if (b >= 1024) printf "%.0f kB", b/1024;
    else printf "%d B", b
  }}'
}}

# The third argument says how to check a finished file: "gzip" (the default,
# for FASTQ) or "none" (an .sra file, which is not gzip).
fetch_resumable() {{
  local url="$1" out="$2" part="$2.part" check="${{3:-gzip}}"
  local before after try=0 idle=0 rc t0 took cpid last lastt now dt rate
  while [ "$try" -lt 30 ]; do
    try=$((try + 1))
    before=$(size_of "$part")
    t0=$SECONDS
    # --no-progress-meter, deliberately: four workers run in parallel and
    # curl's meter is a carriage-return animation, so with -P 4 the log became
    # interleaved columns of numbers from different files that no one can read
    # (Ames, 2026-11-20). Every event below is one line naming its own file.
    curl -f -C - --no-progress-meter $CURL_STALL {curl_insecure} "$url" -o "$part" &
    cpid=$!
    # One line every PROGRESS_EVERY seconds while it runs. Without it a 50 MB
    # file on a slow link prints nothing at all between "Downloading" and the
    # end -- which is the same "it is stuck" as the meter it replaced, just
    # quieter. With it, a slow transfer is visibly a slow transfer.
    last=$(size_of "$part"); lastt=$SECONDS
    while kill -0 "$cpid" 2>/dev/null; do
      sleep 3
      kill -0 "$cpid" 2>/dev/null || break
      now=$(size_of "$part"); dt=$((SECONDS - lastt))
      if [ "$dt" -ge "${{PROGRESS_EVERY:-30}}" ]; then
        rate=$(( (now - last) / dt ))
        echo "  ${{out}}: $(human "$now") so far, $(human "$rate")/s"
        last=$now; lastt=$SECONDS
      fi
    done
    wait "$cpid"
    rc=$?
    took=$((SECONDS - t0))
    after=$(size_of "$part")
    if [ "$rc" -eq 0 ]; then
      if [ "$check" = "gzip" ] && ! gzip -t "$part" 2>/dev/null; then
        echo "  [FAILED] ${{out}}: arrived damaged (gzip test) — discarded"
        rm -f "$part"
        return 1
      fi
      echo "  [OK] ${{out}} — $(human "$after") in ${{took}}s"
      mv -f "$part" "$out"
      return 0
    fi
    if [ "$after" -gt "$before" ]; then
      idle=0
      # 28 is curl's timeout, which is how the stall limit in CURL_STALL ends a
      # transfer that has gone quiet. Say which it was: a stall that resumes is
      # normal on a slow link, a hard error is not.
      if [ "$rc" -eq 28 ]; then
        echo "  ${{out}}: no data for ${{SRA_STALL_SECONDS:-60}}s, stopped at $(human "$after") — resuming (try ${{try}})"
      else
        echo "  ${{out}}: interrupted (curl $rc) at $(human "$after") — resuming (try ${{try}})"
      fi
    else
      idle=$((idle + 1))
      if [ "$idle" -ge 3 ]; then
        echo "  [FAILED] ${{out}}: three tries added nothing (curl $rc); giving up"
        break
      fi
      echo "  ${{out}}: nothing received (curl $rc, try ${{try}}) — trying again"
    fi
    sleep 5
  done
  # Nothing is kept from a transfer that ended without progress: a leftover
  # the server will not extend would fail every later Download the same way.
  rm -f "$part"
  return 1
}}

method3() {{
  local acc="$1"
  if [ "$CAN_METHOD3" -eq 0 ]; then return 1; fi

  echo "  [Method 3] ENA curl"
  local api_url="https://www.ebi.ac.uk/ena/portal/api/filereport?accession=${{acc}}&result=read_run&fields=fastq_ftp"
  # This is the only method a laptop has (no sra-tools there), so one bad
  # answer must not cost the sample. The portal sometimes replies with an error
  # line instead of the table ("ERROR occurred. Not all results may have been
  # written."), and taking the last line as the file list turned that message
  # into a "URL" and failed the accession. Read only this run's row, and ask
  # again before giving up.
  local urls="" attempt
  for attempt in 1 2 3 4; do
    urls=$(curl -s --connect-timeout 30 --max-time 60 {curl_insecure} "$api_url" | awk -F'\\t' -v a="$acc" '$1 == a {{print $2; exit}}')
    case "$urls" in
      *fastq*) break ;;
    esac
    urls=""
    if [ "$attempt" -lt 4 ]; then
      echo "  [Method 3] ENA gave no file list for $acc (try $attempt of 4) — asking again"
      sleep $((attempt * 5))
    fi
  done

  if [ -z "$urls" ]; then
    echo "  [Method 3] ENA did not return URLs for $acc"
    return 1
  fi

  local all_ok=1
  IFS=';' read -ra url_array <<< "$urls"
  # A paired run that ENA lists with a third file (reads without a mate) is
  # fetched as the pair alone: see drop_unpaired_leftover.
  case ";$urls;" in
    *"/${{acc}}_1.fastq.gz;"*"/${{acc}}_2.fastq.gz;"*)
      local kept=() u
      for u in "${{url_array[@]}}"; do
        if [ "$(basename "$u")" = "${{acc}}.fastq.gz" ]; then
          echo "  [$acc] paired run: not fetching ${{acc}}.fastq.gz (reads without a mate); Step 1 aligns the pair"
        else
          kept+=("$u")
        fi
      done
      url_array=("${{kept[@]}}")
      ;;
  esac
  for url in "${{url_array[@]}}"; do
    local filename
    filename=$(basename "$url")
    echo "  Downloading $filename"
    # Try HTTPS first, then FTP. fetch_resumable retries the transient errors
    # a 26-sample batch reliably meets somewhere, and resumes a stalled file.
    if fetch_resumable "https://$url" "$filename"; then
      echo "  [OK] $filename downloaded via HTTPS"
    elif fetch_resumable "ftp://$url" "$filename"; then
      echo "  [OK] $filename downloaded via FTP"
    else
      echo "  [FAILED] Could not download $filename"
      rm -f "$filename"
      all_ok=0
    fi
  done

  if [ "$all_ok" -eq 0 ]; then
    # Never leave half of a pair behind: a lone mate is staged by Grab and
    # aligned as if it were the whole sample.
    for url in "${{url_array[@]}}"; do rm -f "$(basename "$url")"; done
    return 1
  fi
  # A run ENA serves as ONE file is a single-read run whatever the file is
  # called, and for Nanopore runs it is called <acc>_1.fastq.gz (SRR34371563).
  # already_have reads a lone _1 as half of a pair, so that finished download
  # was reported as failed. Give it the name fasterq-dump gives the same run.
  if [ "${{#url_array[@]}}" -eq 1 ] && [ -f "${{acc}}_1.fastq.gz" ] && [ ! -f "${{acc}}.fastq.gz" ]; then
    mv "${{acc}}_1.fastq.gz" "${{acc}}.fastq.gz"
  fi
  return 0
}}

# ── Per-accession worker (called by xargs in parallel) ─────────

finish_one() {{
  local acc="$1" outcome="$2"
  echo "$outcome" > ".status_${{acc}}"
  echo "$outcome" > "$PROGRESS_DIR/${{acc}}.done"
}}

download_one() {{
  local acc="$1"
  echo "── $acc ──"
  date +%s > "$PROGRESS_DIR/${{acc}}.start"

  # Already processed in this project — don't re-fetch over the network. Step 1
  # keeps its own copy of the reads, so download/ can be empty while the sample
  # is done. Reported separately in the summary so the user knows why it's here.
  if already_in_step1 "$acc"; then
    echo "  [$acc] already aligned in Step 1 for this project — skipping (reads in step1/$acc; no re-download)"
    finish_one "$acc" skip_step1
    return 0
  fi

  if already_have "$acc"; then
    # A pair fetched before the leftover was dropped still has it.
    drop_unpaired_leftover "$acc"
    echo "  [$acc] Already have reads in download/, skipping"
    finish_one "$acc" ok
    return 0
  fi

  local downloaded=0
  for method in method1 method2 method3; do
    if $method "$acc"; then
      downloaded=1
      break
    fi
  done

  if [ "$downloaded" -eq 1 ] && already_have "$acc"; then
    echo "  [$acc] [OK] downloaded"
    finish_one "$acc" ok
  else
    echo "  [$acc] [FAILED] all methods exhausted"
    finish_one "$acc" fail
  fi
}}

# xargs subshells need our functions and the HAS_*/CAN_* state.
export -f download_one finish_one already_have already_in_step1 compress_fastqs method1 method2 method3
export -f size_of human fetch_resumable drop_unpaired_leftover
export HAS_WGET HAS_FASTERQ HAS_ENADATAGET HAS_CURL HAS_PIGZ CURL_STALL
export CAN_METHOD1 CAN_METHOD2 CAN_METHOD3
export STEP1_DIR PROGRESS_DIR

# ── Main download loop (parallel via xargs -P) ────────────────

ACCESSIONS=(
{acc_block}
)

# Clear any stale status files from a prior run in this same dir.
for acc in "${{ACCESSIONS[@]}}"; do rm -f ".status_${{acc}}"; done
printf '%s\n' "${{ACCESSIONS[@]}}" > "$PROGRESS_DIR/accessions"

echo "Dispatching ${{#ACCESSIONS[@]}} accessions across {concurrency} parallel workers..."
echo "(per-accession lines will interleave; look for '[ACC]' prefix)"
echo ""

# -P {concurrency}: up to N workers. -I {{}}: substitute placeholder per call.
# -n 1: one accession per worker call. bash -c '...' "" {{}} passes the
# accession as $1 to download_one.
printf '%s\n' "${{ACCESSIONS[@]}}" | \
  xargs -P {concurrency} -n 1 -I {{}} bash -c 'download_one "$@"' _ {{}}

# ── Tally results from status files ────────────────────────────

SUCCEEDED=0
FAILED_COUNT=0
FAILED_LIST=""
SKIPPED_STEP1=0
SKIPPED_LIST=""
# Fresh report each run: it records THIS download's outcomes, so the UI's
# "Last download" summary reflects the most recent action, not an accumulation.
if [ -n "$REPORT_PATH" ]; then
  : > "$REPORT_PATH"
  printf '# Last SRA download outcome — regenerated each download.\n' >> "$REPORT_PATH"
  printf '# outcome\taccession  (outcome in: downloaded, already_in_step1, failed)\n' >> "$REPORT_PATH"
fi
for acc in "${{ACCESSIONS[@]}}"; do
  status="$(cat ".status_${{acc}}" 2>/dev/null)"
  if [ "$status" = "ok" ]; then
    SUCCEEDED=$((SUCCEEDED + 1))
    outcome="downloaded"
  elif [ "$status" = "skip_step1" ]; then
    SKIPPED_STEP1=$((SKIPPED_STEP1 + 1))
    SKIPPED_LIST="$SKIPPED_LIST $acc"
    outcome="already_in_step1"
  else
    FAILED_COUNT=$((FAILED_COUNT + 1))
    FAILED_LIST="$FAILED_LIST $acc"
    outcome="failed"
  fi
  if [ -n "$REPORT_PATH" ]; then
    printf '%s\t%s\n' "$outcome" "$acc" >> "$REPORT_PATH"
  fi
  rm -f ".status_${{acc}}"
done

# ── Summary ─────────────────────────────────────────────────────

echo ""
echo "== Summary =="
echo "Succeeded: $SUCCEEDED / ${{#ACCESSIONS[@]}}"

if [ "$SKIPPED_STEP1" -gt 0 ]; then
  echo "Skipped (already aligned in Step 1, not re-downloaded):$SKIPPED_LIST"
fi

if [ "$FAILED_COUNT" -gt 0 ]; then
  echo "[FAILED] Failed accessions:$FAILED_LIST"
fi

if ls *.fastq.gz >/dev/null 2>&1; then
  echo ""; echo "Downloaded files:"
  ls -lh *.fastq.gz
elif [ "$SUCCEEDED" -eq 0 ] && [ "$SKIPPED_STEP1" -gt 0 ]; then
  echo "No new files downloaded — every accession was already aligned in Step 1."
else
  echo "[FAILED] No .fastq.gz files found after download"
fi

# Fail the job only if real download attempts failed and nothing else worked;
# a run where every accession was skipped (already in Step 1) is a success.
if [ "$FAILED_COUNT" -gt 0 ] && [ "$SUCCEEDED" -eq 0 ] && [ "$SKIPPED_STEP1" -eq 0 ]; then
  exit 1
fi
exit 0
"""
