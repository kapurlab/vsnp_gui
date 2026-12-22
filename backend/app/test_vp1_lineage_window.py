"""Which record is allowed to name a sample's lineage.

The serotype comes from the nearest published VP1. The LINEAGE comes from the
nearest record that carries one, provided it is within NEAR_BEST percent of
the best hit — because a large share of the published records have no topotype
against them, and a 100% hit on an unannotated deposit must not be read as
"lineage NA".

That search used to run over the twenty reported hits only. Annotated records
are a minority that grows slowly while unannotated deposits arrive in numbers,
so growing the database pushed them out of the top twenty: when the context
sets went from 9,191 to 13,942 records on 22 December 2026, a sample whose
nearest published VP1 improved from 96.7% to 99.4% came back with NO lineage,
because twenty newer, nearer, unannotated records now sat above the annotated
one that had named it.

What this pins, in fmdv_vp1_type.name_lineage:
  * the naming record is the nearest annotated hit within NEAR_BEST, however
    many unannotated hits are nearer;
  * an annotated record further away than NEAR_BEST still does not name it,
    and is reported as the nearest annotated record instead;
  * the lineage agreement is read over the annotated records in that same
    window, not over a top-twenty that may hold none of them;
  * the serotype agreement still comes from the reported twenty.

Run directly:  python test_vp1_lineage_window.py
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

BIN = Path(__file__).resolve().parents[2] / "bin" / "fmdv_vp1_type.py"
spec = importlib.util.spec_from_file_location("fmdv_vp1_type", BIN)
T = importlib.util.module_from_spec(spec)
spec.loader.exec_module(T)  # type: ignore[union-attr]

FAILED = 0


def check(label: str, cond: bool) -> None:
    global FAILED
    if cond:
        print(f"  OK  {label}")
    else:
        FAILED += 1
        print(f"  FAIL {label}")


def meta_for(rows):
    """name -> the row describe() reads out of a context set's TSV."""
    return {name: {"name": name, "serotype": sero, "topotype": topo, "lineage": topo,
                   "country": "", "year": "", "host": "", "isolate": "", "accession": name}
            for name, sero, topo in rows}


def hits_for(pairs):
    return [{"name": n, "identity": i, "coverage": 100.0, "aligned": 630,
             "bitscore": 2000.0 - i} for n, i in pairs]


def name(hits, meta):
    top = [{**T.describe(h["name"], meta), "identity": round(h["identity"], 2),
            "coverage": h["coverage"], "aligned": h["aligned"], "bitscore": h["bitscore"]}
           for h in hits[:T.TOP_N]]
    return T.name_lineage(hits, top, top[0], meta)


def main() -> int:
    LIN = "ME-SA/Ind-2001/e"

    print("[annotated records pushed below the reported twenty]")
    rows = [(f"O-NA_NEW{i:03d}", "O", "") for i in range(25)]
    rows += [("O-ME-SA-Ind-2001-e_MG983720", "O", LIN),
             ("O-ME-SA-Ind-2001-e_OLD001", "O", LIN),
             ("O-EURO-SA-O1_FAR001", "O", "EURO-SA/O1")]
    meta = meta_for(rows)
    hits = hits_for([(f"O-NA_NEW{i:03d}", 99.40 - i * 0.02) for i in range(25)]
                    + [("O-ME-SA-Ind-2001-e_MG983720", 97.50),
                       ("O-ME-SA-Ind-2001-e_OLD001", 97.10),
                       ("O-EURO-SA-O1_FAR001", 90.00)])
    got = name(hits, meta)
    check("the lineage is still named", (got["typed_by"] or {}).get("lineage") == LIN)
    check("by the nearest annotated record",
          (got["typed_by"] or {}).get("name") == "O-ME-SA-Ind-2001-e_MG983720")
    check("though no annotated record is in the reported twenty",
          not [h for h in hits[:T.TOP_N] if meta[h["name"]]["lineage"]])
    ag = got["agreement"]
    check("the lineage agreement counts the window's annotated records",
          ag["n_annotated"] == 2 and ag["lineage"] == 1.0)
    check("the serotype agreement is still over the reported twenty", ag["n"] == T.TOP_N)
    check("and the window is reported", ag["n_window"] == 27)

    print("[nothing annotated within NEAR_BEST]")
    rows2 = [("O-NA_NEW000", "O", ""), ("O-NA_NEW001", "O", ""),
             ("O-EURO-SA-O1_FAR001", "O", "EURO-SA/O1")]
    meta2 = meta_for(rows2)
    hits2 = hits_for([("O-NA_NEW000", 99.4), ("O-NA_NEW001", 99.0),
                      ("O-EURO-SA-O1_FAR001", 88.0)])
    got2 = name(hits2, meta2)
    check("the lineage is left unassigned", got2["typed_by"] is None)
    check("the nearest annotated record is still reported",
          (got2.get("nearest_annotated") or {}).get("name") == "O-EURO-SA-O1_FAR001")
    check("and no lineage agreement is claimed", got2["agreement"]["lineage"] is None)

    print("[an annotated record is the best hit]")
    rows3 = [("SAT2-V_KF112957", "SAT2", "V"), ("SAT2-NA_NEW000", "SAT2", "")]
    meta3 = meta_for(rows3)
    hits3 = hits_for([("SAT2-V_KF112957", 86.9), ("SAT2-NA_NEW000", 86.0)])
    got3 = name(hits3, meta3)
    check("it names the lineage", (got3["typed_by"] or {}).get("lineage") == "V")
    check("with full agreement among the annotated", got3["agreement"]["lineage"] == 1.0)

    print("[disagreement is reported, not hidden]")
    rows4 = [("O-NA_NEW000", "O", ""), ("O-A_ANN1", "O", "A/x"), ("O-B_ANN2", "O", "B/y")]
    meta4 = meta_for(rows4)
    hits4 = hits_for([("O-NA_NEW000", 99.0), ("O-A_ANN1", 98.0), ("O-B_ANN2", 97.5)])
    got4 = name(hits4, meta4)
    check("the nearest annotated one names it", (got4["typed_by"] or {})["lineage"] == "A/x")
    check("and the agreement says half", got4["agreement"]["lineage"] == 0.5)

    print("[the search reaches past the reported hits]")
    check("NAME_WITHIN is the blastn limit and exceeds TOP_N", T.NAME_WITHIN > T.TOP_N)
    check("the 3% rule is unchanged", T.NEAR_BEST == 3.0)

    print("PASS" if not FAILED else f"{FAILED} FAILURE(S)")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
