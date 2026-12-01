"""The RVFV Gn lineage decision rule, without BLAST.

bin/rvfv_gn_type.py splits the rule from the search on purpose, so what the
caller decides can be read and pinned here from a hit list alone. What these
pin:
  * a clean best hit names its lineage, with the margin over the next lineage;
  * equally best hits from two lineages are reported as a tie, never broken;
  * a best hit below the identity floor names nothing;
  * too little of the marker called means no search is attempted at all;
  * no hit is a no-call, not a crash;
  * informative sites count panel-variable positions the slice actually covers,
    which is how a half-called slice is told from a well-covered one.

    <conda>/bin/python backend/app/test_rvfv_gn_type.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "bin"))

import rvfv_gn_type as gn                                 # noqa: E402

FAILS = []


def check(got, want, what):
    if got != want:
        FAILS.append(f"{what}\n    got:  {got!r}\n    want: {want!r}")


def hit(name, bitscore, identity=99.0, aligned=490, coverage=100.0):
    return {"name": name, "bitscore": bitscore, "identity": identity, "aligned": aligned,
            "coverage": coverage}


ROWS = {
    "C_DQ380196": {"name": "C_DQ380196", "accession": "DQ380196", "lineage": "C", "isolate": "9800523",
                   "country": "Kenya", "year": "1998", "source": "Human", "label_source": "pinned table"},
    "C_JF311378": {"name": "C_JF311378", "accession": "JF311378", "lineage": "C", "isolate": "",
                   "country": "", "year": "", "source": "", "label_source": "pinned table"},
    "K_DQ380191": {"name": "K_DQ380191", "accession": "DQ380191", "lineage": "K", "isolate": "Entebbe-44",
                   "country": "Uganda", "year": "1944", "source": "", "label_source": "pinned table"},
}


def test_a_clean_best_hit_names_its_lineage():
    got = gn.call_lineage([hit("C_DQ380196", 900.0), hit("C_JF311378", 880.0), hit("K_DQ380191", 850.0)],
                          ROWS, 96.0)
    check(got["status"], "typed", "a clear best hit is a call")
    check(got["lineage"], "C", "the lineage is the best hit's")
    check(got["best"]["accession"], "DQ380196", "the nearest record is named")
    check(got["runner_up"]["lineage"], "K", "the runner-up is the best hit of ANOTHER lineage")
    check(got["margin"], 50.0, "the margin is over that other lineage, not over the next hit")
    check(got["tied_lineages"], ["C"], "one lineage ties the best score")


def test_a_cross_lineage_tie_is_not_broken():
    got = gn.call_lineage([hit("C_DQ380196", 900.0), hit("K_DQ380191", 900.0), hit("C_JF311378", 700.0)],
                          ROWS, 96.0)
    check(got["status"], "unresolved: cross-lineage tie", "equal best scores from two lineages")
    check(got["lineage"], "", "and no lineage is reported")
    check(got["tied_lineages"], ["C", "K"], "both tied lineages are named")
    check("C, K" in got["reason"], True, "the reason names them too")
    check(got["margin"], 0.0, "the margin over the other lineage is zero, and says so")


def test_a_tie_within_one_lineage_is_still_a_call():
    got = gn.call_lineage([hit("C_DQ380196", 900.0), hit("C_JF311378", 900.0), hit("K_DQ380191", 100.0)],
                          ROWS, 96.0)
    check(got["status"], "typed", "two records of one lineage tying is not a conflict")
    check(got["lineage"], "C", "the lineage is called")


def test_a_distant_best_hit_names_nothing():
    got = gn.call_lineage([hit("C_DQ380196", 400.0, identity=85.0)], ROWS, 96.0)
    check(got["status"].startswith("unresolved: best match 85.0% identical"), True,
          "below the identity floor there is no call")
    check(got["lineage"], "", "and no lineage")
    check("may not be in this panel version" in got["reason"], True,
          "the reason says the lineage may be missing from the panel")
    check(got["best"]["accession"], "DQ380196", "the nearest record is still reported")


def test_the_identity_floor_is_a_threshold_not_a_constant():
    hits = [hit("C_DQ380196", 400.0, identity=92.0)]
    check(gn.call_lineage(hits, ROWS, 96.0, min_identity=95.0)["status"].startswith("unresolved"), True,
          "92% is below a 95% floor")
    check(gn.call_lineage(hits, ROWS, 96.0, min_identity=90.0)["status"], "typed",
          "and above a 90% one")


def test_too_little_called_means_no_search():
    got = gn.call_lineage([hit("C_DQ380196", 900.0)], ROWS, 50.0)
    check(got["status"], "untyped: Gn 50.0% called, below 80%", "a half-called slice is not searched")
    check(got["best"], None, "so no hit is reported")
    check(got["top"], [], "and no hit list")
    check(gn.call_lineage([hit("C_DQ380196", 900.0)], ROWS, None)["status"], "typed",
          "an unknown called fraction does not block the search")


def test_no_hit_is_a_no_call():
    got = gn.call_lineage([], ROWS, 96.0)
    check(got["status"], "unresolved: no match in the panel", "an empty hit list is a no-call")
    check(got["lineage"], "", "with no lineage")


def test_a_hit_the_manifest_does_not_know_still_carries_its_lineage():
    got = gn.call_lineage([hit("N_HM587122", 900.0)], ROWS, 96.0)
    check(got["lineage"], "N", "the panel header's lineage is read from the name")
    check(got["best"]["accession"], "HM587122", "and so is the accession")


def test_informative_sites_count_covered_variable_columns():
    panel = ["ACGTACGT", "ACGTACGA", "ACGAACGT"]
    cols = gn.variable_columns(panel)
    check(cols, [3, 7], "two columns vary across the panel")
    check(gn.informative_sites("ACGTACGT", cols), 2, "a fully called slice covers both")
    check(gn.informative_sites("ACGNNNNN", cols), 0, "a slice masked over both covers neither")
    check(gn.informative_sites("ACGTNNNN", cols), 1, "and one covers one")
    check(gn.variable_columns([]), [], "an empty panel has no variable columns")
    check(gn.variable_columns(["ACGT"]), [], "one record varies nowhere")
    check(gn.informative_sites("AC", [0, 1, 7]), 2, "a short slice counts only what it holds")


def test_thresholds_are_this_schemes_own():
    # Not the FMDV VP1 figures (50% of VP1 called, 70% identity): the review
    # that specified this scheme asked for them not to be reused.
    check((gn.MIN_CALLED, gn.MIN_IDENTITY), (80.0, 90.0), "the published defaults for Gn")


def test_zz_no_failures():
    assert not FAILS, "\n".join(FAILS)


if __name__ == "__main__":
    for fn in sorted([v for k, v in list(globals().items())
                      if k.startswith("test_") and k != "test_zz_no_failures"],
                     key=lambda f: f.__code__.co_firstlineno):
        fn()
    if FAILS:
        print(f"FAIL — {len(FAILS)} assertion(s)")
        for f in FAILS:
            print("  " + f)
        sys.exit(1)
    print("ok — RVFV Gn decision rule")
