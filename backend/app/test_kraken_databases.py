"""The Kraken2 databases in the Run Kraken ID Parse window.

The window used to say "No Kraken2 database configured. Open the Kraken ID
Parse app's Settings and add one". Now a database is added there, and the ones
on the site's shared list are offered without adding anything.

kraken_databases.py is Kraken ID Parse's module, and its own tests are in that
tool. Pinned here is what vSNP adds:
  - the copy is byte-identical to the sibling checkout's (skipped without one);
  - a closed database gets the same commands as a closed reference folder
    (refs.location_fix), so the two screens never give different advice;
  - an add from this window is kept in Kraken ID Parse's settings, with
    everything else in them untouched, and never replaces a file it cannot read;
  - a run uses the shared database, and is refused on one that cannot be used.

Run directly:  PYTHONPATH=<checkout>/backend <env>/bin/python backend/app/test_kraken_databases.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

TMP = Path(tempfile.mkdtemp(prefix="vsnp_kdb_")).resolve()
os.environ["XDG_CONFIG_HOME"] = str(TMP / "xdg")   # before app.main reads any config
for var in ("BDTOOLS_DB_ROOT", "BDTOOLS_DB_ROOTS", "BDTOOLS_KRAKEN_DB_LIST"):
    os.environ.pop(var, None)
SITE = TMP / "site"
os.environ["BDTOOLS_SITE_ROOT"] = str(SITE)

from fastapi import HTTPException  # noqa: E402

from app import kraken_databases as K  # noqa: E402
from app import main as M  # noqa: E402
from app import refs as R  # noqa: E402

FAILED = []


def check(label, ok):
    print(("  OK  " if ok else "  FAIL") + "  " + label)
    if not ok:
        FAILED.append(label)


def database(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    for name in K.NEEDED:
        (path / name).write_bytes(b"x")
    return str(path)


def refused(fn, *args):
    try:
        fn(*args)
    except HTTPException as exc:
        return exc
    return None


def test_the_copy():
    print("the module is Kraken ID Parse's")
    sibling = M._KRAKEN_GUI_ROOT / "backend" / "app" / "kraken_databases.py"
    if sibling.is_file():
        check("kraken_databases.py is byte-identical in both tools",
              sibling.read_bytes() == (HERE / "kraken_databases.py").read_bytes())
    else:
        print(f"  SKIP  no copy in a sibling checkout at {sibling.parent}")


def test_same_advice_as_references():
    print("a closed database and a closed reference folder get the same commands")
    folder = Path(database(TMP / "shut" / "k2"))
    site_list = SITE / "refs" / "vsnp3" / "locations" / "reference_locations.txt"
    for f in (site_list, SITE / K.LIST_REL):
        f.parent.mkdir(parents=True, exist_ok=True)
    cfg = {"reference_locations_file": str(site_list)}
    mounts, idmap = TMP / "mounts", TMP / "idmapd.conf"
    idmap.write_text("[General]\nDomain = lab.example\n")
    names = ("_PROC_MOUNTS", "_IDMAPD_CONF", "_personal_group")
    saved = [(m, n, getattr(m, n)) for m in (K, R) for n in names]
    try:
        for fs in ("nfs4", "xfs"):
            mounts.write_text(f"disk {TMP} {fs} rw 0 0\n")
            for personal in (False, True):
                for m in (K, R):
                    m._PROC_MOUNTS, m._IDMAPD_CONF = str(mounts), str(idmap)
                    m._personal_group = lambda name, gid, _p=personal: _p
                for shut, what in ((folder, "the folder itself"), (folder.parent, "one on the way")):
                    os.chmod(shut, 0 if shut == folder else 0o600)
                    try:
                        mine, theirs = K.fix_for(folder), R.location_fix(cfg, folder)
                    finally:
                        os.chmod(shut, 0o755)
                    same = all(mine[k] == theirs[k] for k in
                               ("commands", "nfs4_commands", "filesystem", "owner", "recheck"))
                    check(f"{what}, {fs}, {'group unknown' if personal else 'group known'}",
                          same and mine["commands"])
    finally:
        for m, n, v in saved:
            setattr(m, n, v)


def test_adding_from_the_window():
    print("adding from the window")
    mine = database(TMP / "dbs" / "k2_mine")
    path = M._kraken_gui_config_path()
    check("the settings written are Kraken ID Parse's",
          path == TMP / "xdg" / "kraken_id_parse_gui" / "config.json")
    d = M.kraken_dbs()
    check("with none anywhere the list is empty, not an error", d["databases"] == [] and d["current"] == "")
    path.parent.mkdir(parents=True, exist_ok=True)
    before = {"blast_db": "nt", "projects_root": "/p", "saved_blast_dbs": ["nt"], "something_new": 1}
    path.write_text(json.dumps(before))
    d = M.kraken_dbs_add(M.KrakenDbAddPayload(path=mine, share=False))
    after = json.loads(path.read_text())
    check("it is offered and used at once", d["current"] == mine and d["result"]["added"])
    check("everything else in those settings is untouched", {k: after[k] for k in before} == before)
    exc = refused(M.kraken_dbs_add, M.KrakenDbAddPayload(path=str(TMP / "nope")))
    check("a wrong folder is a 400 that says why", exc.status_code == 400 and "no folder" in exc.detail["message"])
    path.write_text("{ not json")
    exc = refused(M.kraken_dbs_add, M.KrakenDbAddPayload(path=mine))
    check("settings that cannot be read are left alone",
          exc is not None and exc.status_code == 409 and path.read_text() == "{ not json")
    path.unlink()


def test_the_shared_list():
    print("the site's shared list")
    shared, other = database(TMP / "dbs" / "k2_shared"), database(TMP / "dbs" / "k2_other")
    f = SITE / K.LIST_REL
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(f"{shared}\n{other}\n")
    d = M.kraken_dbs()
    check("is offered to a user with no settings at all", [x["path"] for x in d["databases"]] == [shared, other])
    check("its first database is the one a run uses", d["current"] == shared)
    os.chmod(shared, 0)
    try:
        check("...the first one that opens", M.kraken_dbs()["current"] == other)
        check("a run on the closed one is refused with the reason", shared in K.why_unusable(shared))
    finally:
        os.chmod(shared, 0o755)
    f.unlink()


if __name__ == "__main__":
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print("SKIP: root can open everything")
        sys.exit(0)
    SITE.mkdir()
    test_the_copy()
    test_same_advice_as_references()
    test_adding_from_the_window()
    test_the_shared_list()
    print(("\nFAILED: " + ", ".join(FAILED)) if FAILED else "\nAll vSNP Kraken2 database checks passed.")
    sys.exit(1 if FAILED else 0)
