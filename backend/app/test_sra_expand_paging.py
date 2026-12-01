"""Expanding a project accession returns every run, not the first twenty.

esearch answers with 20 ids unless it is told otherwise. The expansion used to
take that id list as the whole answer, so a BioProject of 67 runs resolved to
its first 20, the download script was built from those, and the job finished
with exit 0. Nothing anywhere said the other 47 had been dropped: the crosswalk
recorded the 20 as the resolution, and the only way to notice was to count the
files afterwards. Observed on PRJNA1106221, 67 runs, 20 fetched.

These checks use a fake eutils rather than the network, so they pin the paging
itself: the count drives the loop, pages are concatenated, duplicates across a
page boundary are dropped, and an empty page stops the walk instead of spinning
through the remaining offsets.

Run directly:  python test_sra_expand_paging.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import sra  # noqa: E402

FAILS: list[str] = []


def check(got, want, label):
    if got != want:
        FAILS.append(f"{label}\n    got:  {got!r}\n    want: {want!r}")


def _search_xml(count: int) -> bytes:
    return (f"<eSearchResult><Count>{count}</Count><RetMax>0</RetMax>"
            f"<WebEnv>W1</WebEnv><QueryKey>1</QueryKey></eSearchResult>").encode()


def _runs_xml(accessions) -> bytes:
    runs = "".join(f'<RUN accession="{a}"/>' for a in accessions)
    return f"<EXPERIMENT_PACKAGE_SET>{runs}</EXPERIMENT_PACKAGE_SET>".encode()


def _fake_eutils(pages, count, calls=None):
    """Stand in for _eutils_get: one search answer, then one page per efetch."""
    def get(url: str, timeout: int) -> bytes:
        q = parse_qs(urlparse(url).query)
        if calls is not None:
            calls.append(q)
        if "esearch" in url:
            return _search_xml(count)
        start = int(q.get("retstart", ["0"])[0])
        return _runs_xml(pages.get(start, []))
    return get


def check_every_run_comes_back(monkey):
    """67 runs over pages of 200 is one page; the point is the count, not 20."""
    accs = [f"SRR{28841802 + i}" for i in range(67)]
    calls = []
    monkey(_fake_eutils({0: accs}, 67, calls))
    got = sra._expand_single("PRJNA1106221")
    check(len(got), 67, "every run of the project is returned")
    check(got[0], "SRR28841802", "in the order eutils gave them")
    check(got[-1], "SRR28841868", "down to the last one")
    search = [c for c in calls if "usehistory" in c]
    check(bool(search and search[0].get("retmax") == ["0"]), True,
          "the search asks for no ids, only the count and the history")
    fetches = [c for c in calls if "WebEnv" in c]
    check(bool(fetches), True, "and efetch runs off that history, not an id list")


def check_a_set_larger_than_one_page(monkey):
    """The loop is driven by the count, so a set over one page is walked."""
    page = sra._EFETCH_PAGE
    first = [f"SRR{1000000 + i}" for i in range(page)]
    second = [f"SRR{2000000 + i}" for i in range(30)]
    monkey(_fake_eutils({0: first, page: second}, page + 30))
    got = sra._expand_single("PRJNA_BIG")
    check(len(got), page + 30, "both pages are returned")
    check(got[page], second[0], "in order, the second page after the first")


def check_a_repeat_across_a_boundary_is_dropped(monkey):
    """NCBI can repeat a record across a page edge; a run is wanted once."""
    page = sra._EFETCH_PAGE
    first = [f"SRR{1000000 + i}" for i in range(page)]
    second = [first[-1], "SRR9999999"]
    monkey(_fake_eutils({0: first, page: second}, page + 2))
    got = sra._expand_single("PRJNA_DUP")
    check(len(got), page + 1, "the repeat is not counted twice")
    check(len(set(got)), len(got), "and the result holds no duplicates")


def check_an_empty_page_stops_the_walk(monkey):
    """An expired history answers empty; stop rather than walk every offset."""
    page = sra._EFETCH_PAGE
    first = [f"SRR{1000000 + i}" for i in range(page)]
    calls = []
    monkey(_fake_eutils({0: first}, page * 10, calls))
    got = sra._expand_single("PRJNA_SHORT")
    check(len(got), page, "what was returned is kept")
    check(len([c for c in calls if "WebEnv" in c]), 2,
          "and the walk stops at the first empty page rather than asking ten times")


def check_nothing_found_falls_back_to_the_input(monkey):
    """A count of zero is not an error: the accession may be a run already."""
    monkey(_fake_eutils({}, 0))
    check(sra._expand_single("SRR28841802"), ["SRR28841802"],
          "an accession eutils cannot expand is returned as itself")


def check_the_concurrency_reaches_the_script(_monkey):
    """The Settings pane offers a download parallelism. It is stored and shown,
    so it has to arrive in the script: the value was passed nowhere for a while
    and every run used the function's own default instead, which is invisible
    from the interface because the setting still reads back as the user left
    it."""
    import re
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        for n in (1, 2, 6):
            script = sra.build_download_script(
                Path(td), ["SRR28841802", "SRR28841803"], False, concurrency=n)
            check(re.findall(r"xargs\s+-P\s*(\d+)", script), [str(n)],
                  f"concurrency {n} reaches the download loop")
        script = sra.build_download_script(
            Path(td), ["SRR28841802"], False, concurrency=0)
        check(re.findall(r"xargs\s+-P\s*(\d+)", script), ["1"],
              "and a nonsensical zero becomes one worker rather than none")


def main() -> int:
    original = sra._eutils_get
    tests = [check_every_run_comes_back, check_a_set_larger_than_one_page,
             check_a_repeat_across_a_boundary_is_dropped,
             check_an_empty_page_stops_the_walk,
             check_nothing_found_falls_back_to_the_input,
             check_the_concurrency_reaches_the_script]
    try:
        for t in tests:
            t(lambda fn: setattr(sra, "_eutils_get", fn))
    finally:
        sra._eutils_get = original
    if FAILS:
        print(f"FAIL: {len(FAILS)} assertion(s)")
        for f in FAILS:
            print("  " + f)
        return 1
    print("ok: SRA project expansion pages over every run")
    return 0


def test_zz_no_failures():
    """Collected by pytest: the checks above run in main()."""
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
