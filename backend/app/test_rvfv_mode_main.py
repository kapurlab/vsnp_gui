"""RVFV mode's backend plumbing: the Step 1 plan, the Results columns, the
endpoints, and the segment-aware consensus pieces.

What these pin:
  * Step 1 is handed the library's three-segment reference folder with -t, and
    one after-sample line that runs the consensus and then the caller;
  * that line is indented to sit inside run_sample's success branch and cannot
    fail the sample;
  * the Results rows carry the call, the reason when there is none, the margin
    and the panel digest;
  * the endpoints refuse a project that is not in RVFV mode, and refuse to
    start without a panel;
  * fmdv_consensus's VCF, depth and pileup readers keep one segment's rows when
    a chromosome is named, and read every record of a multi-record reference,
    which is what a segmented genome needs;
  * the marker slice is cut at the library's interval, and a reference too
    short for it yields no slice rather than a short one.

    <conda>/bin/python backend/app/test_rvfv_mode_main.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "bin"))

from fastapi import HTTPException                          # noqa: E402

from app import rvfv_mode                                  # noqa: E402
import fmdv_consensus as fc                                # noqa: E402
import rvfv_consensus as rc                                # noqa: E402

FAILS = []

MARKER = {"chrom": "NC_014396", "start": 816, "end": 1305, "length": 490, "segment": "M", "region": "Gn"}


def check(got, want, what):
    if got != want:
        FAILS.append(f"{what}\n    got:  {got!r}\n    want: {want!r}")


def test_the_step1_plan():
    with tempfile.TemporaryDirectory() as td:
        lib = Path(td) / "rvfv_refs"
        ref_arg, line = rvfv_mode.step1_plan(lib, "/opt/env/bin/python")
        folder = lib / "reference_options" / "RVFV_A_ZH-548"
        check(ref_arg, f"-t {folder}", "vsnp3 is handed the three-segment reference folder")
        check(line.startswith("    "), True, "the after-sample line is indented into run_sample")
        check(all(ln.startswith("    ") for ln in line.splitlines()), True, "both of its lines are")
        check("rvfv_consensus.py" in line and "rvfv_gn_type.py" in line, True,
              "the consensus runs, then the caller")
        check(line.index("rvfv_consensus.py") < line.index("rvfv_gn_type.py"), True, "in that order")
        check(line.count("|| echo"), 3, "neither step can fail the sample")
        check("/opt/env/bin/python" in line, True, "the backend's own interpreter runs them")
        check("--lib " in line and str(lib) in line, True, "and both are told where the library is")
        check("fmdv_choose_reference" in line, False, "there is no per-sample reference chooser")


def test_the_step1_plan_quotes_a_difficult_path():
    lib = Path("/tmp/rvfv refs; rm -rf x")
    ref_arg, line = rvfv_mode.step1_plan(lib)
    check(ref_arg, "-t '/tmp/rvfv refs; rm -rf x/reference_options/RVFV_A_ZH-548'",
          "the reference folder reaches the script quoted whole")
    check(line.count("'/tmp/rvfv refs; rm -rf x'"), 3, "and so does the library, once per call")
    check("; rm -rf x" in line.replace("'/tmp/rvfv refs; rm -rf x'", ""), False,
          "nothing of it is left unquoted")


def test_library_readiness_names_the_missing_step():
    with tempfile.TemporaryDirectory() as td:
        lib = Path(td) / "lib"
        got = rvfv_mode.library_ready(lib)
        check((got["marker"], got["reference"], got["panel"]), (False, False, False), "nothing built yet")
        (lib / "reference_options" / "RVFV_A_ZH-548").mkdir(parents=True)
        (lib / "reference_options" / "RVFV_A_ZH-548" / "RVFV_A_ZH-548.fasta").write_text(">NC_014396\nACGT\n")
        (lib / "marker.json").write_text(json.dumps(MARKER))
        got = rvfv_mode.library_ready(lib)
        check((got["marker"], got["reference"], got["panel"]), (True, True, False),
              "the reference is built but the panel is not")
        (lib / "panels").mkdir()
        (lib / "panels" / "gn.fasta").write_text(">A_NC_014396\nACGT\n")
        check(rvfv_mode.library_ready(lib)["panel"], True, "and then it is")


def test_the_panel_summary_carries_the_provenance():
    with tempfile.TemporaryDirectory() as td:
        lib = Path(td) / "lib"
        (lib / "panels").mkdir(parents=True)
        check(rvfv_mode.panel_summary(lib)["ready"], False, "an unbuilt panel is not ready")
        (lib / "marker.json").write_text(json.dumps(MARKER))
        (lib / "panels" / "gn.json").write_text(json.dumps(
            {"records": 51, "digest": "748a1ac7bb67", "lineages": {"A": 6, "C": 5}}))
        got = rvfv_mode.panel_summary(lib)
        check(got["ready"], True, "a built panel is")
        check(got["panel"]["records"], 51, "the record count is reported")
        check(got["marker"]["length"], 490, "and the marker's length")
        check(got["built"], {"marker": True, "reference": False, "panel": False},
              "the readiness flags stay apart from the version document they would otherwise overwrite")


def _sample(step1: Path, name: str, consensus: dict, typed: dict) -> None:
    d = step1 / name
    d.mkdir(parents=True)
    (d / "rvfv_consensus.json").write_text(json.dumps(consensus))
    (d / "rvfv_gn_type.json").write_text(json.dumps(typed))


def test_the_results_rows():
    with tempfile.TemporaryDirectory() as td:
        step1 = Path(td) / "step1"
        _sample(step1, "RV-001",
                {"called_percent": 97.4, "marker_called_percent": 99.8,
                 "segments": [{"chrom": "NC_014397", "called_percent": 96.1},
                              {"chrom": "NC_014396", "called_percent": 98.2},
                              {"chrom": "NC_014395", "called_percent": 99.0}]},
                {"sample": "RV-001", "status": "typed", "lineage": "C", "scheme": "Grobbelaar A-O",
                 "margin": 18.0, "informative_sites": 41, "panel_variable_sites": 44,
                 "best": {"accession": "DQ380196", "isolate": "9800523", "country": "Kenya",
                          "year": "1998", "identity": 99.39},
                 "runner_up": {"lineage": "K"}, "tied_lineages": ["C"],
                 "panel": {"digest": "748a1ac7bb67"}, "reason": ""})
        _sample(step1, "RV-002",
                {"called_percent": 61.0, "marker_called_percent": 54.0, "segments": []},
                {"sample": "RV-002", "status": "untyped: Gn 54.0% called, below 80%", "lineage": "",
                 "reason": "too little of the marker is called to search on", "best": None,
                 "runner_up": None, "tied_lineages": [], "panel": {"digest": "748a1ac7bb67"}})
        rows = [{"sample": "RV-001"}, {"sample": "RV-002"}, "not a row"]
        rvfv_mode.flag_rows(rows, step1)
        a, b = rows[0], rows[1]
        check(a["rvfv_lineage"], "C", "the call is a column")
        check(a["rvfv_status"], "typed", "so is the status")
        check(a["rvfv_identity"], 99.39, "the nearest record's identity")
        check(a["rvfv_nearest"], "DQ380196 9800523 Kenya 1998", "and who it is")
        check(a["rvfv_margin"], 18.0, "the margin over the next lineage")
        check(a["rvfv_runner_up"], "K", "which lineage that was")
        check(a["rvfv_gn_called"], 99.8, "how much of the marker was called")
        check(a["rvfv_segment_calls"], "NC_014397 96.1%, NC_014396 98.2%, NC_014395 99.0%",
              "and each segment, since one genome's figure would hide a lost segment")
        check(a["rvfv_informative_sites"], 41, "covered variable sites")
        check(a["rvfv_panel_digest"], "748a1ac7bb67", "the panel version the call belongs to")
        check(b["rvfv_lineage"], "", "a no-call carries no lineage")
        check(b["rvfv_status"], "untyped: Gn 54.0% called, below 80%", "but does carry the status")
        check(b["rvfv_reason"], "too little of the marker is called to search on", "and the reason")
        check(b["rvfv_identity"], None, "with no identity to report")


def test_the_run_is_counted_with_its_no_calls():
    with tempfile.TemporaryDirectory() as td:
        step1 = Path(td) / "step1"
        for name, typed in (("RV-001", {"status": "typed", "lineage": "C"}),
                            ("RV-002", {"status": "typed", "lineage": "C"}),
                            ("RV-003", {"status": "typed", "lineage": "K"}),
                            ("RV-004", {"status": "unresolved: cross-lineage tie",
                                        "reason": "equally best hits carry lineages C, K"})):
            d = step1 / name
            d.mkdir(parents=True)
            (d / "rvfv_gn_type.json").write_text(json.dumps({"sample": name, **typed}))
        got = rvfv_mode.project_lineages(step1)
        check(got["samples"], 4, "every sample with a result is counted")
        check(got["called"], {"C": 2, "K": 1}, "calls by lineage")
        check([n["sample"] for n in got["no_call"]], ["RV-004"], "and the no-calls are named")
        check(got["no_call"][0]["reason"], "equally best hits carry lineages C, K", "with their reason")
        check(got["call_rate"], 0.75, "the call rate has the no-calls in its denominator")
        check(rvfv_mode.project_lineages(step1 / "nowhere")["call_rate"], None,
              "an empty run has no rate rather than a zero one")


def _router(mode: str, lib: Path):
    """The endpoints, keyed by their function name rather than by the last
    segment of their path: the mode's GET and POST share one path."""
    started = {}
    state = {"mode": mode, "writes": 0}

    def start_job(name, command, cwd):
        started.update({"name": name, "command": command, "cwd": cwd})
        return "job-1"

    def update_meta(project_dir, updates):
        state["writes"] += 1
        state.update(updates)
        return dict(state)

    router = rvfv_mode.make_router(
        load_config=lambda: {"rvfv_reflib": str(lib)},
        project_dir_for=lambda cfg, project: lib.parent / project,
        project_mode=lambda project_dir: state["mode"],
        lib_for=lambda cfg: lib,
        start_job=start_job,
        tool_env=lambda: {"env_bin": "", "ready": False},
        job_cwd=Path("/tmp"),
        update_meta=update_meta)
    by_name = {r.endpoint.__name__: r.endpoint for r in router.routes}
    return by_name, started, state


def test_the_endpoints():
    with tempfile.TemporaryDirectory() as td:
        lib = Path(td) / "lib"
        (lib / "panels").mkdir(parents=True)
        (lib / "marker.json").write_text(json.dumps(MARKER))
        project = lib.parent / "RVFV_demo"
        (project / "step1").mkdir(parents=True)

        routes, _, _ = _router("fmdv", lib)
        for name in ("rvfv_gn_type", "rvfv_panel"):
            try:
                routes[name]("RVFV_demo", rvfv_mode.GnTypeRequest()) if name == "rvfv_gn_type" \
                    else routes[name]("RVFV_demo")
                FAILS.append(f"{name} on an FMDV project\n    got:  no refusal\n    want: a 400")
            except HTTPException as exc:
                check((exc.status_code, exc.detail), (400, "Not an RVFV project"),
                      f"{name} refuses a project that is not in RVFV mode")

        routes, started, _ = _router("rvfv", lib)
        try:
            routes["rvfv_gn_type"]("RVFV_demo", rvfv_mode.GnTypeRequest())
            FAILS.append("gn_type without a panel\n    got:  no refusal\n    want: a 400")
        except HTTPException as exc:
            check(exc.status_code, 400, "typing refuses to start when no panel is built")
            check("rvfv_reflib.py panel" in exc.detail, True, "and says which command builds one")

        (lib / "panels" / "gn.fasta").write_text(">A_NC_014396\nACGT\n")
        got = routes["rvfv_gn_type"]("RVFV_demo", rvfv_mode.GnTypeRequest(force=True, min_called=70.0))
        check(got["job_id"], "job-1", "with a panel the job starts")
        check(started["name"], "rvfv_gn_type:RVFV_demo", "named after the project")
        check("rvfv_gn_type.py" in started["command"], True, "running the caller")
        check("--force" in started["command"], True, "forcing a recall when asked")
        check("--min-called 70.0" in started["command"], True, "with the threshold the caller was given")
        check("--min-identity" in started["command"], False, "and only the thresholds that were set")

        (lib / "panels" / "gn.json").write_text(json.dumps({"records": 51, "digest": "abc"}))
        summary = routes["rvfv_panel"]("RVFV_demo")
        check(summary["reference"], "RVFV_A_ZH-548", "the panel endpoint names the reference")
        check(summary["panel"]["records"], 51, "the panel version")
        check(summary["calls"]["samples"], 0, "and what the run has called so far")


def test_the_mode_is_turned_on_and_off():
    """The control the interface draws: a summary that answers for any project,
    and a setter that will not convert another mode's project behind its back."""
    with tempfile.TemporaryDirectory() as td:
        lib = Path(td) / "lib"
        (lib / "panels").mkdir(parents=True)
        (lib / "marker.json").write_text(json.dumps(MARKER))
        project = lib.parent / "RVFV_demo"
        (project / "step1").mkdir(parents=True)

        # Unlike the typing endpoints, the summary answers for a project that
        # is not in the mode: the checkbox is drawn from it.
        routes, _, state = _router("", lib)
        summary = routes["rvfv_get"]("RVFV_demo")
        check(summary["mode"], "", "a plain project reports no mode rather than refusing")
        check(summary["built"]["panel"], False, "and says the panel is not built")
        check(summary["calls"], {}, "with no calls to report")
        check("typing_ready" in summary, True,
              "and whether a lineage can be called at all, since a missing BLAST+ "
              "leaves samples uncalled without failing them")
        with patch.object(rvfv_mode.shutil, "which", return_value=None):
            check(rvfv_mode.typing_ready(str(lib)), False, "no blastn in an empty tools folder")
        (lib / "blastn").write_text("#!/bin/sh\n")
        check(rvfv_mode.typing_ready(str(lib)), True, "blastn in the tools folder is enough")

        summary = routes["rvfv_set"]("RVFV_demo", rvfv_mode.RvfvModePayload(mode="rvfv"))
        check(summary["mode"], "rvfv", "turning the mode on reports it on")
        check(state["writes"], 1, "and writes the project once")

        routes["rvfv_set"]("RVFV_demo", rvfv_mode.RvfvModePayload(mode="rvfv"))
        check(state["writes"], 1, "asking for the mode it already has writes nothing")

        summary = routes["rvfv_set"]("RVFV_demo", rvfv_mode.RvfvModePayload(mode=""))
        check(summary["mode"], "", "and it can be turned off again")

        try:
            routes["rvfv_set"]("RVFV_demo", rvfv_mode.RvfvModePayload(mode="fmdv"))
            FAILS.append("setting another mode\n    got:  accepted\n    want: a 400")
        except HTTPException as exc:
            check(exc.status_code, 400, "only its own mode can be set from here")

        routes, _, state = _router("fmdv", lib)
        try:
            routes["rvfv_set"]("RVFV_demo", rvfv_mode.RvfvModePayload(mode="rvfv"))
            FAILS.append("converting an FMDV project\n    got:  converted\n    want: a 400")
        except HTTPException as exc:
            check((exc.status_code, "fmdv mode" in exc.detail), (400, True),
                  "an FMDV project is not converted silently, and the message names the mode")
        check(state["writes"], 0, "nothing was written")


def test_the_consensus_readers_keep_one_segment():
    vcf_text = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "NC_014396\t100\t.\tA\tG\t900\t.\tAC=2;DP=50\n"
        "NC_014395\t100\t.\tA\tT\t900\t.\tAC=2;DP=50\n"
        "NC_014396\t200\t.\tN\t.\t.\t.\t.\n"
        "NC_014395\t300\t.\tN\t.\t.\t.\t.\n"
        "NC_014396\t400\t.\tC\tT\t900\t.\tAC=1;DP=50\n"
    )
    with tempfile.TemporaryDirectory() as td:
        vcf = Path(td) / "s_zc.vcf"
        vcf.write_text(vcf_text)
        subs, zero, ambiguous = fc.vcf_calls(vcf, 150.0, chrom="NC_014396")
        check(subs, {100: "G", 400: "N"}, "only the named segment's calls, ambiguous ones as N")
        check(zero, [200], "and only its zero-coverage positions")
        check(ambiguous, 1, "the ambiguous call is counted")
        subs_s, zero_s, _ = fc.vcf_calls(vcf, 150.0, chrom="NC_014395")
        check((subs_s, zero_s), ({100: "T"}, [300]), "another segment's rows are its own")
        all_subs, all_zero, _ = fc.vcf_calls(vcf, 150.0)
        check(len(all_subs), 2, "without a chromosome the same position from two segments collides, "
                                "which is why the segmented caller always names one")
        check(sorted(all_zero), [200, 300], "and the zero-coverage lists merge")


def test_a_multi_record_reference_is_read_record_by_record():
    with tempfile.TemporaryDirectory() as td:
        fa = Path(td) / "ref.fasta"
        fa.write_text(">NC_014397 segment L\nAAAA\nAAAA\n>NC_014396 segment M\nCCCC\n>NC_014395\nGG\n")
        check(fc.read_fasta_records(fa), [("NC_014397", "AAAAAAAA"), ("NC_014396", "CCCC"),
                                          ("NC_014395", "GG")],
              "three records, names cut at the first space")
        name, seq = fc.read_fasta(fa)
        check((name, len(seq)), ("NC_014395", 14), "the single-record reader joins them, which is why "
                                                   "the segmented caller does not use it")


def test_the_marker_slice():
    seq = "A" * 1400
    got = rc.marker_slice(seq, MARKER)
    check((got["length"], got["start"], got["end"]), (490, 816, 1305), "the slice is the marker interval")
    check(got["called_percent"], 100.0, "a fully called segment gives a fully called marker")
    check(got["sequence"], seq[815:1305], "cut at the 1-based closed interval")
    half = "A" * 1060 + "N" * 340
    check(rc.marker_slice(half, MARKER)["called_percent"], 50.0, "masked bases are not called")
    check(rc.marker_slice("A" * 1304, MARKER), None, "a segment one base short gives no slice at all")
    check(rc.marker_slice("A" * 1305, MARKER)["length"], 490, "and one that just reaches gives the marker")
    check(rc.bare("NC_014396.1"), "NC_014396", "the versioned accession matches the FASTA's bare one")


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
    print("ok — RVFV mode plumbing")
