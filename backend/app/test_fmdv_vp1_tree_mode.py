"""The VP1 tree's fast and thorough modes: the request model, the RAxML
command line, the thread rule and the arguments the backend hands the script.

What these pin:
  * a request with nothing but a serotype is the fast run (GTRCAT, 50
    bootstraps); "thorough" is GTRGAMMA with 100; a count of its own wins,
    between 0 and 1000; any other mode is refused by the model;
  * bin/fmdv_vp1_tree.py builds `-f a -m GTRCAT -x <seed> -# <N>` for the
    fast run and `-m GTRGAMMA` for the thorough one, with -T only for the
    PTHREADS binaries and never below 2, and no -f a when bootstraps is 0;
  * the two tables of modes and defaults in main.py and the script agree;
  * threads follow the machine: half the cores, between 2 and the cap, and
    never more than a session's core budget;
  * the progress text counts the slow searches a bootstrap count brings
    (one per five bootstrap trees, ten at most).

    backend/.venv/bin/python backend/app/test_fmdv_vp1_tree_mode.py
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import ValidationError  # noqa: E402

from app import fmdv_tree_progress as tp  # noqa: E402
from app.main import (FmdvVp1TreeRequest, _VP1_TREE_BOOTSTRAPS, _VP1_TREE_MAX_THREADS, _VP1_TREE_MODELS,  # noqa: E402
                      _vp1_tree_bootstraps, _vp1_tree_script_args, _vp1_tree_threads)

ROOT = Path(__file__).resolve().parent.parent.parent
spec = importlib.util.spec_from_file_location("fmdv_vp1_tree", ROOT / "bin" / "fmdv_vp1_tree.py")
tree = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tree)

FAILS = []


def check(got, want, what):
    if got != want:
        FAILS.append(f"{what}\n    got:  {got!r}\n    want: {want!r}")
    else:
        print(f"  OK  {what}")


# ---- request model -----------------------------------------------------------
r = FmdvVp1TreeRequest(serotype="A")
check(r.mode, "fast", "default mode is fast")
check(r.bootstraps, None, "default bootstraps left to the mode")
check(_vp1_tree_bootstraps(r), 50, "fast run: 50 bootstraps")
check(_vp1_tree_bootstraps(FmdvVp1TreeRequest(mode="thorough")), 100, "thorough run: 100 bootstraps")
check(_vp1_tree_bootstraps(FmdvVp1TreeRequest(mode="thorough", bootstraps=20)), 20, "a count of its own wins")
check(_vp1_tree_bootstraps(FmdvVp1TreeRequest(bootstraps=-5)), 0, "negative count is a best tree only")
check(_vp1_tree_bootstraps(FmdvVp1TreeRequest(bootstraps=5000)), 1000, "count capped at 1000")
try:
    FmdvVp1TreeRequest(mode="quick")
    check(True, False, "unknown mode refused")
except ValidationError:
    check(True, True, "unknown mode refused")
check(_VP1_TREE_MODELS, tree.TREE_MODES, "main.py and the script name the same models")
check(_VP1_TREE_BOOTSTRAPS, tree.DEFAULT_BOOTSTRAPS, "main.py and the script carry the same default counts")

# ---- the arguments the backend hands the script -------------------------------
check(_vp1_tree_script_args(FmdvVp1TreeRequest(serotype=" a "), 8, 50.0),
      ["--threads", "8", "--mode", "fast", "--bootstraps", "50", "--min-called", "50", "--serotype", "A"],
      "fast request becomes --mode fast --bootstraps 50")
check(_vp1_tree_script_args(FmdvVp1TreeRequest(mode="thorough", min_called=60.0), 4, 60.0),
      ["--threads", "4", "--mode", "thorough", "--bootstraps", "100", "--min-called", "60"],
      "thorough request, no serotype")

# ---- the RAxML command line ----------------------------------------------------
aln, out = Path("/x/VP1_aligned.fasta"), Path("/x")
check(tree.raxml_command("/env/bin/raxmlHPC-PTHREADS-AVX2", aln, out, 8, 50, "GTRCAT"),
      ["/env/bin/raxmlHPC-PTHREADS-AVX2", "-s", "/x/VP1_aligned.fasta", "-n", "VP1", "-m", "GTRCAT", "-p", "12345",
       "-w", "/x", "-T", "8", "-f", "a", "-x", "12345", "-#", "50"],
      "fast: rapid bootstrap under GTRCAT")
check(tree.raxml_command("/env/bin/raxmlHPC-PTHREADS-AVX2", aln, out, 8, 100, "GTRGAMMA")[5:7], ["-m", "GTRGAMMA"],
      "thorough: GTRGAMMA")
check("-T" in tree.raxml_command("/env/bin/raxmlHPC", aln, out, 8, 50), False, "no -T for the serial binary")
check(tree.raxml_command("/env/bin/raxmlHPC-PTHREADS", aln, out, 1, 50)[11:13], ["-T", "2"], "PTHREADS never below 2 threads")
cmd0 = tree.raxml_command("/env/bin/raxmlHPC-PTHREADS", aln, out, 4, 0)
check(any(x in cmd0 for x in ("-f", "-x", "-#")), False, "0 bootstraps: a single search, no -f a")
check(tree.TREE_MODES["fast"], "GTRCAT", "script: fast is GTRCAT")
check(tree.TREE_MODES["thorough"], "GTRGAMMA", "script: thorough is GTRGAMMA")

# ---- threads follow the machine ------------------------------------------------
check(_vp1_tree_threads(cores=4, budget=0), 2, "4 cores: 2 threads")
check(_vp1_tree_threads(cores=16, budget=0), 8, "16 cores: 8 threads")
check(_vp1_tree_threads(cores=128, budget=0), _VP1_TREE_MAX_THREADS, "128 cores: the cap")
check(_vp1_tree_threads(cores=1, budget=0), 2, "one core: still the 2 RAxML needs")
check(_vp1_tree_threads(cores=128, budget=4), 4, "a 4-core session budget caps the threads")
check(_vp1_tree_threads(cores=128, budget=1), 2, "a 1-core budget still gives RAxML its 2")

# ---- progress text follows the bootstrap count ---------------------------------
check(tp.slow_searches_total(20), 4, "20 bootstraps: 4 slow searches")
check(tp.slow_searches_total(50), 10, "50 bootstraps: 10 slow searches")
check(tp.slow_searches_total(100), 10, "100 bootstraps: 10 slow searches")
check(tp.slow_searches_total(0), tp.SLOW_SEARCHES, "unknown count: the usual ten")

if FAILS:
    print("\nFAILED:\n" + "\n".join(FAILS))
    sys.exit(1)
print("ok: VP1 tree modes, command line, threads and progress")
