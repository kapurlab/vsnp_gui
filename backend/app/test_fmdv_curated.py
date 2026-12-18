"""Curated GenBank accessions, and what is kept out of them.

NanoFMDV's collection is a snapshot: at the 18 December 2026 build it held
557 SAT2 VP1 records of which TWO were from 2020 or later, so a sample from a
recent outbreak was given a nearest published relative from the 1990s. A
reference laboratory's own accession list closes that gap — the two shipped
with this release take SAT2 from 2 records since 2020 to 56.

What this pins, without touching the network:
  * a list is read whether it is a TSV with a header or the spreadsheet shape
    a laboratory sends (accession, then <acc>_FMDV_<sero>_<country>_<year>_…);
  * a row whose first column is not a GenBank accession is REJECTED, because
    curated lists arrive with laboratory identifiers in them and those belong
    to the laboratory, not in a database that ships to other sites;
  * nothing is inferred: no topotype in the list means no topotype on the
    record, so it can be a nearest relative but cannot name a lineage;
  * an accession the library already holds is recognised, so a list can be
    re-applied as it grows.

Run directly:  <conda>/bin/python backend/app/test_fmdv_curated.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "bin"))

FAILS = []


def check(got, want, what):
    if got != want:
        FAILS.append(f"{what}\n    got:  {got!r}\n    want: {want!r}")
    else:
        print(f"  OK  {what}")


def assert_true(cond, what):
    if not cond:
        FAILS.append(what)
    else:
        print(f"  OK  {what}")


def main() -> int:
    import fmdv_curated as C

    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        print("a list with a header")
        tsv = t / "list.tsv"
        tsv.write_text(
            "# a reference laboratory's panel\n"
            "accession\tserotype\ttopotype\tcountry\tyear\thost\tisolate\n"
            "PP432657\tSAT2\t\tTurkey\t2023\t\tSAT2/TUR/4/2023\n"
            "KM268900\tSAT2\tIV\tTanzania\t2012\tbovine\tTAN/5/2012\n"
            "LIMS-010-23-O\tSAT2\t\t\t\t\t\n"
            "LIMS-25-50-S48\tSAT2\t\t\t\t\t\n")
        rows, rejected = C.read_list(tsv)
        check([r["accession"] for r in rows], ["PP432657", "KM268900"],
              "the GenBank accessions are kept")
        check(sorted(rejected), ["LIMS-010-23-O", "LIMS-25-50-S48"],
              "and the laboratory identifiers are not")
        check(rows[0]["country"], "Turkey", "the laboratory's country comes through")
        check(rows[0]["year"], "2023", "and its year")
        check(rows[0]["isolate"], "SAT2/TUR/4/2023", "and its isolate name")
        check(rows[0]["topotype"], "", "no topotype in the list means no topotype on the record")
        check(rows[1]["topotype"], "IV", "a list that HAS one carries it through")

        print("\nthe spreadsheet shape, accession then a descriptive name")
        plain = t / "plain.tsv"
        plain.write_text(
            "PV524765\tPV524765_FMDV_SAT2_Namibia_2020_NMB/1/2020\n"
            "AF540910\tAF540910_FMDV_SAT2_no-location_no-date\n"
            "LAB-0001-002\tLAB-0001-002_FMDV_SAT2_x_2025_x\n")
        rows, rejected = C.read_list(plain)
        check([r["accession"] for r in rows], ["PV524765", "AF540910"], "two of the three are accessions")
        check(rejected, ["LAB-0001-002"], "a sample identifier is not an accession and is left out")
        check(rows[0]["serotype"], "SAT2", "the serotype is read from the name")
        check(rows[0]["country"], "Namibia", "with the country")
        check(rows[0]["isolate"], "NMB/1/2020", "and the isolate")
        check((rows[1]["country"], rows[1]["year"]), ("", ""),
              "'no-location' and 'no-date' are blanks, not values")

        print("\nwhat the library already holds")
        lib = t / "lib"
        (lib / "vp1_context").mkdir(parents=True)
        (lib / "panels").mkdir()
        (lib / "vp1_context" / "SAT2.tsv").write_text(
            "name\tserotype\ttopotype\tcountry\tyear\thost\taccession\tlength\tisolate\n"
            "SAT2-IV_KM268900\tSAT2\tIV\tTanzania\t2012\t\tKM268900\t639\tTAN/5/2012\n")
        (lib / "panels" / "vp1.fasta").write_text(">SAT2-IX_AY593849\nACGT\n")
        known = C.library_accessions(lib)
        assert_true("KM268900" in known, "an accession in a context set is known")
        assert_true("AY593849" in known, "and one in the 79-genome panel is too")
        assert_true("PP432657" not in known, "a new one is not")

        print("\nthe accession pattern")
        for good in ("PP432657", "AF540910", "NC_039210", "LC801597.1", "U12345"):
            assert_true(bool(C.ACCESSION.match(good)), f"{good} reads as an accession")
        for bad in ("LIMS-010-23-O", "LIMS-25-50-DENOVO", "LAB-0001-002", "", "SAT2/TUR/4/2023"):
            assert_true(not C.ACCESSION.match(bad), f"{bad!r} does not")

    if FAILS:
        print("\nFAILED:")
        for f in FAILS:
            print(" -", f)
        return 1
    print("\ntest_fmdv_curated: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
