"""A location closed to this account is passed over, and named, not a crash.

USDA SciComp, 2026-12-17: Step 2 said "Could not read the remove list (HTTP
500)" for one user and worked for another on the same site. The remove-list
read asks every reference location for a folder named for the reference, and
Path.is_dir() raises PermissionError (until Python 3.14) for a path inside a
folder the account may not enter. One closed location failed the read, and the
Step 2 counts, setup and Run with it. The VCF database folders had the same gap.

What is pinned here, with folders really closed (mode 000):

  * a closed reference location, an unlistable reference folder and an
    unreadable workbook leave the open lists applied, and are named in `closed`;
  * nothing closed: `closed` is empty;
  * a closed VCF database folder costs only its own panels;
  * an error no route expected reaches the page with its reason.

Run directly:  <env>/bin/python backend/app/test_closed_location.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import openpyxl  # noqa: E402

import app.main as m  # noqa: E402

FAILED = 0


def check(label, cond):
    global FAILED
    if cond:
        print(f"  OK  {label}")
    else:
        FAILED += 1
        print(f"  FAIL {label}")


@contextmanager
def closed(path: Path, mode: int = 0o000):
    was = path.stat().st_mode & 0o7777
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(was)


def workbook(path: Path, names) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    for n in names:
        wb.active.append([n])
    wb.save(path)
    return path


def get(path: str):
    """(status, JSON body) of a GET through the whole app, no client library
    needed. The app raises an unexpected error again once it has answered."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
             "root_path": "", "headers": [(b"host", b"localhost")],
             "client": ("127.0.0.1", 1), "server": ("localhost", 80)}
    try:
        asyncio.run(m.app(scope, receive, send))
    except PermissionError:
        pass
    body = b"".join(s.get("body", b"") for s in sent if s["type"] == "http.response.body")
    return sent[0]["status"], json.loads(body)


def call(label, fn):
    """fn()'s answer, or None and a failure when it raises."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        check(f"{label}: raised {type(exc).__name__}: {exc}", False)
        return None


def main() -> int:
    if os.geteuid() == 0:
        print("SKIP: root may open every folder")
        return 0
    tmp = Path(tempfile.mkdtemp(prefix="closed_location_")).resolve()
    site = tmp / "site_refs"          # the site's own folder, closed below
    refs = tmp / "refs"               # where the reference really is
    other = tmp / "other"             # a second copy of the reference
    own = workbook(refs / "H5" / "H5_remove_from_analysis.xlsx", ["S1"])
    copy = workbook(other / "H5" / "H5_remove_from_analysis.xlsx", ["S2"])
    (site / "H5").mkdir(parents=True)
    dbs = tmp / "vcf_dbs"
    for ref, vcf in (("H5", "P1"), ("H7", "P2")):
        (dbs / ref / "panel").mkdir(parents=True)
        (dbs / ref / "panel" / f"{vcf}_zc.vcf").write_text("##fileformat=VCFv4.2\n")

    proj = tmp / "projects" / "p1"
    db = proj / "step2" / "vcf_database"
    db.mkdir(parents=True)
    (proj / "project.json").write_text('{"reference": "H5"}', encoding="utf-8")
    for s in ("S1", "S2", "S3"):
        (db / f"{s}_zc.vcf").write_text("##fileformat=VCFv4.2\n")

    cfg = {"vsnp3_path": str(tmp / "vsnp3"), "projects_root": str(proj.parent),
           "vsnp3_reference_options_root": str(site), "vcf_db_folders_root": str(dbs)}
    m.load_config = lambda: cfg
    m._project_dir_for = lambda _cfg, _name: proj
    m.reference_roots = lambda _cfg: [refs, other]

    def blocked():
        got = call("remove list", lambda: m.step2_blocklist_get("p1"))
        return (got["samples"], got["closed"]) if got else (None, None)

    print("[everything open]")
    check("both lists applied, nothing closed", blocked() == (["S1", "S2"], []))

    print("[the site's reference folder is closed: the SciComp report]")
    with closed(site):
        check("the open lists still apply and the folder is named",
              blocked() == (["S1", "S2"], [str(site)]))
        n = call("counts", lambda: m.step2_vcf_count("p1"))
        check("the counts leave out what the lists hold back",
              bool(n) and (n["total"], n["comparison"]) == (3, 1))
        s = call("setup", lambda: m.step2_setup("p1"))
        check("setup works too", bool(s) and s["excluded_reference_blocklist"] == 2)

    print("[a registered location is closed]")
    with closed(other):
        check("its list is not applied, and it is named",
              blocked() == (["S1"], [str(other)]))

    print("[the folder opens but cannot be listed, or the workbook cannot be read]")
    with closed(other / "H5", 0o111):
        check("an unlistable folder is named", blocked() == (["S1"], [str(other / "H5")]))
    m._REMOVE_XLSX_CACHE.clear()
    with closed(copy):
        check("an unreadable workbook is named", blocked() == (["S1"], [str(copy)]))
    m._REMOVE_XLSX_CACHE.clear()
    workbook(copy, [])
    check("an empty workbook is not called closed", blocked() == (["S1"], []))

    print("[a VCF database folder is closed]")
    with closed(dbs / "H7"):
        got = call("databases", lambda: m._resolved_vcf_db_folders(cfg))
        check("only its own panels are missing",
              got is not None and [f["reference"] for f in got] == ["H5"])
        check("the other panel's samples are still known",
              call("panel names", lambda: m._reference_panel_accessions(cfg, "H5")) == {"P1"})
    with closed(dbs):
        check("the whole tree closed is no panels, not an error",
              call("databases", lambda: m._resolved_vcf_db_folders(cfg)) == [])
    user_db = tmp / "lab" / "panel"
    user_db.mkdir(parents=True)
    cfg["vcf_db_folders"] = [{"path": str(user_db), "reference": "H5", "enabled": True}]
    with closed(tmp / "lab"):
        check("a closed folder a person added is passed over",
              call("panel names", lambda: m._reference_panel_accessions(cfg, "H5")) == {"P1"})

    print("[an error no route expected says why]")
    def boom(_project):
        raise PermissionError(13, "Permission denied", "/site/closed")
    m._project_reference, keep = (lambda _p: boom(_p)), m._project_reference
    try:
        status, body = get("/api/projects/p1/step2/blocklist")
    finally:
        m._project_reference = keep
    check("HTTP 500 with the reason and the path",
          status == 500 and body == {"detail": "Permission denied: /site/closed"})
    check("an error with no file says its kind",
          m._failure_reason(KeyError("sample")) == "KeyError: 'sample'")

    own.unlink()
    print("PASS" if not FAILED else f"{FAILED} FAILURE(S)")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
