"""Kraken2 databases — the one list Kraken ID Parse and vSNP both show.

A Kraken2 database is a folder holding hash.k2d, opts.k2d and taxo.k2d. Three
places supply the ones a user can choose from:

* **shared** — one text file per site, read by every user:
  ``<site root>/refs/kraken2/locations/kraken_databases.txt``. An admin keeps
  it, by hand or with Add in either GUI. It sits beside the site's shared vSNP
  reference list (``refs/vsnp3/locations/reference_locations.txt``) and works
  the same way: whoever may write the file may change it.
* **yours** — ``saved_kraken_dbs`` in this user's
  ``~/.config/kraken_id_parse_gui/config.json``. Only that user sees them.
* **found** — folders under ``<database root>/kraken2/``, where
  ``bdtools setup-databases`` unpacks them.

Before the shared list, every user had to add each database themselves, and
from vSNP they had to leave for the other tool's Settings to do it
(2026-12-15).

A shared database this account cannot open is never dropped without a word. It
is listed as closed, with who owns the folder and the command that opens it:
the same commands vSNP gives for a closed reference folder (refs.py,
location_fix), which a test in vsnp_gui compares.

The shared list is a file people edit, so it is changed in place: Add appends a
line, Remove takes out only the matching line, and every note stays.

This module is stdlib-only and takes the Kraken GUI's config as an argument.
vsnp_gui keeps a byte-identical copy at the same path; the two GUIs run in
different environments but must agree on these files.
"""
from __future__ import annotations

import getpass
import os
import shlex
import stat as _stat
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

try:
    import grp
    import pwd
except ImportError:  # not POSIX
    grp = pwd = None

# What kraken2 itself requires: its wrapper stops at the first one missing.
NEEDED = ("hash.k2d", "opts.k2d", "taxo.k2d")
NEEDED_TEXT = "hash.k2d, opts.k2d and taxo.k2d"

# Where a database in the list came from.
SHARED = "shared"
YOURS = "yours"
FOUND = "found"

# The umbrella's launcher names the file (sites/site.conf KRAKEN_DB_LIST, else
# the default below); a tool started without it works the same path out.
LIST_ENV = "BDTOOLS_KRAKEN_DB_LIST"
SITE_ROOT_ENV = "BDTOOLS_SITE_ROOT"
LIST_REL = Path("refs") / "kraken2" / "locations" / "kraken_databases.txt"

LIST_HEADER = (
    "# Kraken2 databases shared by everyone at this site.\n"
    "#\n"
    "# One folder per line, as a full path. The folder is the one that holds\n"
    "# hash.k2d, opts.k2d and taxo.k2d. Kraken ID Parse and vSNP both read this\n"
    "# file, and the first database a user can open is the one used until they\n"
    "# choose another. Lines starting with # are notes and are kept.\n\n"
)


class Refused(ValueError):
    """An add or remove that did not happen, and why. `fix` is fix_for()'s when
    permissions are the cause; `holds` names databases inside the folder given,
    when it was the folder above them."""

    def __init__(self, message: str, fix: Optional[Dict] = None,
                 holds: Optional[List[str]] = None):
        super().__init__(message)
        self.message = message
        self.fix = fix
        self.holds = holds or []

    def detail(self) -> Dict:
        return {"message": self.message, "fix": self.fix, "holds": self.holds}


# ---------------------------------------------------------------------------
# Accounts and file facts, for messages that say who and where
# ---------------------------------------------------------------------------
def _uid_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name if pwd else f"uid {uid}"
    except KeyError:  # an account the name service does not know (HPC LDAP)
        return f"uid {uid}"


def _account() -> str:
    if hasattr(os, "geteuid"):
        name = _uid_name(os.geteuid())
        if not name.startswith("uid "):
            return name
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return "this account"


def _group_name(gid: int) -> Optional[str]:
    try:
        return grp.getgrgid(gid).gr_name if grp else None
    except KeyError:
        return None


def _personal_group(name: str, gid: int) -> bool:
    """A user-private group: named after a user whose primary group it is."""
    try:
        return bool(pwd) and pwd.getpwnam(name).pw_gid == gid
    except KeyError:
        return False


def _owner(p: Path) -> str:
    try:
        return _uid_name(p.stat().st_uid)
    except OSError:
        return "unknown"


def _describe(p: Path) -> str:
    try:
        st = p.stat()
    except OSError:
        return str(p)
    group = _group_name(st.st_gid) or f"gid {st.st_gid}"
    return (f"{p} (owner {_uid_name(st.st_uid)}, group {group}, mode "
            f"{_stat.S_IMODE(st.st_mode):04o})")


def _exists(p: Path) -> Optional[bool]:
    """True/False, or None when a folder on the way may not be entered."""
    try:
        p.stat()
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None


def _key(p: str) -> str:
    """A database's identity: its resolved path, so one reached through a link
    and by its real path is one entry."""
    return os.path.realpath(os.path.expanduser(p))


def _forms(p: str) -> List[str]:
    return sorted({f for f in (os.path.normpath(p), os.path.realpath(p)) if f != os.sep})


def _home_roots() -> Tuple[List[str], List[str]]:
    """(this account's home, the folder that holds home folders)."""
    home = os.path.expanduser("~")
    if not os.path.isabs(home):
        return [], []
    return _forms(home), _forms(os.path.dirname(os.path.normpath(home)))


def _under(p: str, roots: List[str]) -> bool:
    n = os.path.normpath(p)
    return any(n == r or n.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def in_home_folder(p: str) -> bool:
    own, homes = _home_roots()
    return _under(p, own) or _under(p, homes)


def in_own_home(p: str) -> bool:
    return _under(p, _home_roots()[0])


# ---------------------------------------------------------------------------
# One database
# ---------------------------------------------------------------------------
def probe(path: str) -> Dict:
    """Can this account run kraken2 on `path`? {"status", "reason",
    "size_bytes", "holds"}.

    status: "ok"; "closed" (permissions); "missing" (nothing there);
    "incomplete" (some of the three files); "not_database" (none of them; then
    `holds` names any databases directly inside); "error".

    The three files are opened, because that is what kraken2 will do. Mode bits
    do not settle it where an ACL or NFSv4 decides."""
    out: Dict = {"status": "ok", "reason": "", "size_bytes": 0, "holds": []}

    def say(status: str, reason: str) -> Dict:
        out.update(status=status, reason=reason)
        return out

    if not os.path.isabs(path):
        return say("not_database", "it is not a full path, which starts with /")
    p = Path(path)
    try:
        if not _stat.S_ISDIR(p.stat().st_mode):
            return say("not_database", "it is a file, not a folder")
    except (FileNotFoundError, NotADirectoryError):
        return say("missing", "there is no folder at this path")
    except PermissionError:
        return say("closed", f"account {_account()} may not enter a folder on the way to it")
    except OSError as exc:
        return say("error", f"it cannot be read ({exc.strerror or exc})")
    missing: List[str] = []
    closed: List[str] = []
    for name in NEEDED:
        try:
            with open(p / name, "rb") as fh:
                out["size_bytes"] += os.fstat(fh.fileno()).st_size
        except (FileNotFoundError, NotADirectoryError):
            missing.append(name)
        except PermissionError:
            closed.append(name)
        except OSError as exc:
            return say("error", f"its {name} cannot be read ({exc.strerror or exc})")
    if closed:
        where = p if not os.access(p, os.X_OK) else p / closed[0]
        return say("closed", f"account {_account()} may not open {_describe(where)}")
    if len(missing) == len(NEEDED):
        out["holds"] = _databases_in(p)
        if out["holds"]:
            names = ", ".join(Path(h).name for h in out["holds"])
            return say("not_database", f"it holds databases ({names}) but is not one itself")
        if not os.access(p, os.R_OK | os.X_OK):
            return say("closed", f"account {_account()} may not open {_describe(p)}")
        return say("not_database", "it is not a Kraken2 database (it has no hash.k2d, "
                                   "opts.k2d or taxo.k2d)")
    if missing:
        return say("incomplete", f"it is incomplete ({' and '.join(missing)} "
                                 f"{'is' if len(missing) == 1 else 'are'} missing)")
    return out


def _databases_in(folder: Path) -> List[str]:
    """The folders directly inside `folder` that hold a whole database."""
    try:
        kids = sorted(d for d in folder.iterdir() if not d.name.startswith("."))
    except OSError:
        return []
    out = []
    for d in kids:
        try:
            if all((d / n).is_file() for n in NEEDED):
                out.append(str(d))
        except OSError:
            continue
    return out


def found_in(roots: Iterable) -> List[str]:
    """The databases in the folders bdtools unpacks them into:
    <root>/kraken2/*, for each root the launcher names. Nothing else on disk is
    looked at."""
    out: List[str] = []
    for root in roots:
        out.extend(_databases_in(Path(root) / "kraken2"))
    return out


# ---------------------------------------------------------------------------
# The shared list
# ---------------------------------------------------------------------------
def shared_list_file() -> Optional[Path]:
    """This site's shared list, or None when the installation is one user's.

    The launcher's word first, then the site root it names, then the root of a
    tree laid out as <root>/tools/<this checkout>, which is how a tool started
    from its own Open OnDemand card finds its site."""
    val = os.environ.get(LIST_ENV, "").strip()
    if val:
        return Path(val)
    root = os.environ.get(SITE_ROOT_ENV, "").strip()
    if root:
        return Path(root) / LIST_REL
    checkout = Path(__file__).resolve().parents[2]
    if checkout.parent.name == "tools":
        return checkout.parent.parent / LIST_REL
    return None


def _entry(line: str) -> Optional[str]:
    """The path on one line, or None for a note or a blank line."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    return line.split(" #", 1)[0].rstrip() or None


def _read_shared(f: Path) -> str:
    with open(f, encoding="utf-8", errors="surrogateescape", newline="") as fh:
        return fh.read()


def shared_status() -> Dict:
    """The shared list and what this account may do with it: {"file", "exists",
    "readable", "writable", "state", "reason", "fix", "paths"}. `reason` says
    why it cannot be changed, or read; None when it can be changed."""
    f = shared_list_file()
    out: Dict = {"file": str(f) if f else None, "exists": False, "readable": True,
                 "writable": False, "state": "none", "reason": None, "fix": None, "paths": []}
    if f is None:
        out["reason"] = "This installation is yours alone, so it has no shared list."
        return out
    me = _account()
    try:
        text = _read_shared(f)
        out["exists"] = True
    except (FileNotFoundError, NotADirectoryError):
        text = ""
    except OSError as exc:
        out.update(exists=True, readable=False, state="not readable for you",
                   fix=fix_for(f),
                   reason=f"Account {me} cannot read the shared list {_describe(f)}: "
                          f"{exc.strerror or exc}.")
        return out
    for line in text.splitlines():
        p = _entry(line)
        if p and p not in out["paths"]:
            out["paths"].append(p)
    if out["exists"]:
        out["writable"] = os.access(f, os.W_OK)
        out["state"] = "you can change it" if out["writable"] else "read-only for you"
        blocked = f
    else:
        out["state"] = "not created yet"
        # Created on the first Add, inside a site tree that is already there.
        blocked = f.parent
        for _ in range(3):
            if _exists(blocked) is False:
                blocked = blocked.parent
        out["writable"] = blocked.is_dir() and os.access(blocked, os.W_OK | os.X_OK)
    if not out["writable"]:
        out["reason"] = (f"Account {me} cannot change the shared list: it may not write "
                         f"{_describe(blocked)}.")
    return out


def _open_for_everyone(p: Path, is_folder: bool) -> None:
    """A new list, or a new folder for it, that every user can read whatever
    the umask of the admin who created it; and that the folder's group can
    change where the folder above is already group-writable. On NFSv4 the
    folder's inherited ACL decides and chmod would rewrite it, so it is left."""
    if _filesystem_type(p) == "nfs4":
        return
    try:
        mode = _stat.S_IMODE(p.stat().st_mode)
        group_writes = p.parent.stat().st_mode & _stat.S_IWGRP
        want = mode | (0o755 if is_folder else 0o644) | (_stat.S_IWGRP if group_writes else 0)
        if want != mode:
            os.chmod(p, want)
    except OSError:
        pass  # a mount that fixes modes; what it gives is what there is


def _append_shared(path: str) -> None:
    f = shared_list_file()
    new_folders = []
    d = f.parent
    while _exists(d) is False:
        new_folders.append(d)
        d = d.parent
    for d in reversed(new_folders):
        os.mkdir(d)
        _open_for_everyone(d, is_folder=True)
    new = _exists(f) is False
    text = "" if new else _read_shared(f)
    with open(f, "a", encoding="utf-8", errors="surrogateescape", newline="") as fh:
        if new:
            fh.write(LIST_HEADER)
        elif text and not text.endswith("\n"):
            fh.write("\n")
        fh.write(path + "\n")
    if new:
        _open_for_everyone(f, is_folder=False)


def _remove_shared(path: str) -> None:
    f = shared_list_file()
    k = _key(path)
    kept = [ln for ln in _read_shared(f).splitlines(keepends=True)
            if _entry(ln) is None or _key(_entry(ln)) != k]
    # Written through the same file, so its owner, permissions and ACL stay.
    with open(f, "r+", encoding="utf-8", errors="surrogateescape", newline="") as fh:
        fh.write("".join(kept))
        fh.truncate()


# ---------------------------------------------------------------------------
# What both GUIs show
# ---------------------------------------------------------------------------
def personal(config: Dict) -> List[str]:
    """The databases this user added (the Kraken GUI's saved_kraken_dbs)."""
    out: List[str] = []
    for p in config.get("saved_kraken_dbs") or []:
        p = str(p or "").strip()
        if p and p not in out:
            out.append(p)
    return out


def is_shared(path: str) -> bool:
    k = _key(path)
    return any(_key(p) == k for p in shared_status()["paths"])


def survey(config: Dict, roots: Iterable = (), chosen: str = "", fallback: str = "") -> Dict:
    """Every database on offer, and the one a run uses until another is picked.

    `chosen` is what this user has set; `fallback` is the site's conventional
    database, when the caller knows one. `current` is the first of these this
    account can use: the user's choice, the first one on the shared list, the
    fallback. With none usable it is the user's choice or the fallback as it
    stands, so the page can say what is wrong with it. When the user's choice
    is passed over, `current_note` says so.

    Each database: {"name", "path", "source", "status", "reason", "size_bytes",
    "missing", "removable", "fix", "limited"}. `missing` is True for one that
    cannot be used. `limited` is set for a shared database that only this
    account, or only one group, can open; it is asked only for someone who can
    change the list, who otherwise sees a database that works and cannot know
    it is closed to everyone else."""
    chosen, fallback = (chosen or "").strip(), (fallback or "").strip()
    shared = shared_status()
    mine = personal(config)
    rows: List[Dict] = []
    by_key: Dict[str, Dict] = {}

    def take(path: str, source: str, removable: bool) -> None:
        k = _key(path)
        if k in by_key:
            return
        state = probe(path)
        row = {"name": Path(path).name, "path": path, "source": source, **state,
               "missing": state["status"] != "ok", "removable": removable,
               "fix": fix_for(Path(path)) if state["status"] == "closed" else None,
               "limited": None}
        if source == SHARED and shared["writable"] and state["status"] == "ok":
            row["limited"] = _limited(Path(path))
        by_key[k] = row
        rows.append(row)

    for p in shared["paths"]:
        # Another account's home folder is not shown to anyone else.
        if in_home_folder(p) and not in_own_home(p):
            continue
        take(p, SHARED, shared["writable"])
    for p in mine:
        take(p, YOURS, True)
    if chosen:
        take(chosen, YOURS, False)
    for p in found_in(roots):
        take(p, FOUND, False)
    if fallback:
        take(fallback, FOUND, False)

    def usable(path: str) -> bool:
        return bool(path) and by_key[_key(path)]["status"] == "ok"

    first_shared = next((r["path"] for r in rows if r["source"] == SHARED
                         and r["status"] == "ok"), "")
    current = next((p for p in (chosen, first_shared, fallback) if usable(p)),
                   chosen or fallback)
    note = ""
    if chosen and current != chosen:
        note = (f"The database you had set, {chosen}, cannot be used here "
                f"({by_key[_key(chosen)]['reason']}), so {current} is selected instead.")
    return {"databases": rows, "current": current, "current_note": note, "chosen": chosen,
            "shared": {k: v for k, v in shared.items() if k != "paths"},
            "saved": mine, "browse_start": _browse_start(rows, roots)}


def _browse_start(rows: List[Dict], roots: Iterable) -> str:
    """Where Browse opens: beside a database that works, else a database root."""
    for r in rows:
        if r["status"] == "ok":
            return str(Path(r["path"]).parent)
    for root in roots:
        for d in (Path(root) / "kraken2", Path(root)):
            if _exists(d):
                return str(d)
    return ""


def why_unusable(path: str) -> str:
    """"" when kraken2 can run on `path`, else the sentence that says why not.
    A bare name is left to kraken2, which looks it up in KRAKEN2_DB_PATH."""
    if "/" not in path:
        return ""
    state = probe(path)
    if state["status"] == "ok":
        return ""
    return f"The Kraken2 database {path} cannot be used: {state['reason']}."


# ---------------------------------------------------------------------------
# Add and remove
# ---------------------------------------------------------------------------
def _clean(path: str) -> str:
    """The database folder the user meant, as a full path without trailing
    slashes. One of the three files stands for its folder."""
    p = (path or "").strip().strip("'\"").strip()
    if not p:
        raise Refused("Type the database's folder first, or choose it with Browse.")
    if "\n" in p or "\r" in p:
        raise Refused("Give one folder at a time.")
    p = os.path.expanduser(p)
    if not os.path.isabs(p):
        raise Refused(f"{p} is not a full path. Start with /, or choose the folder with Browse.")
    p = os.path.normpath(p)
    return os.path.dirname(p) if os.path.basename(p) in NEEDED else p


def add(path: str, config: Dict, save: Callable[[Dict], None],
        share: Optional[bool] = None, fallback: str = "") -> Dict:
    """Add one database, once it is known to be one this account can use.

    It goes on the shared list when this account may change that and `share` is
    not False; otherwise on the user's own. A folder in a home folder is always
    the user's own, because other users cannot open it. Raises Refused, with
    the reason, for anything kraken2 could not run on.

    `save` persists `config`. When nothing already set can be used (see survey),
    the database a user adds becomes the one their runs use.

    Returns {"path", "added", "list", "note", "limited"}."""
    p = _clean(path)
    state = probe(p)
    if state["status"] != "ok":
        fix = fix_for(Path(p)) if state["status"] == "closed" else None
        if state["status"] == "missing":
            msg = f"There is no folder at {p}. Check the spelling, or choose it with Browse."
        elif state["holds"]:
            msg = f"{p} holds databases but is not one itself. Choose the one to add:"
        elif fix:
            msg = "Not added: your account cannot open this database."
        elif state["status"] == "incomplete":
            msg = f"{p} was not added: {state['reason']}. Kraken needs {NEEDED_TEXT}."
        elif state["status"] == "not_database":
            msg = f"{p} was not added: {state['reason']}. Choose the folder that holds them."
        else:
            msg = f"{p} was not added: {state['reason']}."
        raise Refused(msg, fix=fix, holds=state["holds"])

    shared = shared_status()
    k = _key(p)
    on_shared = any(_key(x) == k for x in shared["paths"])
    on_mine = any(_key(x) == k for x in personal(config))
    at_home = in_home_folder(p) or in_home_folder(k)
    out = {"path": p, "added": False, "list": None, "note": "", "limited": None}

    if on_shared:
        out["path"] = next(x for x in shared["paths"] if _key(x) == k)
        out["note"] = f"{p} is already on the shared list."
        return out
    if share is not False and shared["writable"] and not at_home:
        try:
            _append_shared(p)
        except OSError as exc:
            raise Refused(f"{p} was not added: the shared list {shared['file']} could not be "
                          f"saved ({exc.strerror or exc}).")
        out.update(added=True, list=SHARED, limited=_limited(Path(p)),
                   note=f"Added {p} to the shared list. Everyone here who can open it now "
                        "sees it in vSNP and in Kraken ID Parse.")
        return out
    if on_mine:
        out["path"] = next(x for x in personal(config) if _key(x) == k)
        out["note"] = f"{p} is already on your list."
        return out
    config["saved_kraken_dbs"] = personal(config) + [p]
    in_use = [str(config.get("kraken_db") or "").strip(), *shared["paths"], fallback]
    if not any(x and probe(x)["status"] == "ok" for x in in_use):
        config["kraken_db"] = p
    save(config)
    out.update(added=True, list=YOURS)
    out["note"] = f"Added {p} for you. It is in vSNP and in Kraken ID Parse."
    if share and at_home:
        out["note"] += " It is in a home folder, which other users cannot open, so it is not shared."
    elif share and shared["reason"]:
        out["note"] += f" It is not shared: {shared['reason']}"
    return out


def remove(path: str, config: Dict, save: Callable[[Dict], None],
           source: str = YOURS) -> Dict:
    """Take one database off the shared list or the user's own. Nothing on disk
    is touched. A user's removed database stops being the one their runs use.
    Returns {"note", "cleared_active"}."""
    p = (path or "").strip()
    k = _key(p)
    if source == SHARED:
        shared = shared_status()
        if not shared["writable"]:
            raise Refused(f"{p} is on the shared list. {shared['reason']}")
        try:
            _remove_shared(p)
        except OSError as exc:
            raise Refused(f"{p} was not removed: the shared list {shared['file']} could not "
                          f"be saved ({exc.strerror or exc}).")
        return {"note": f"Removed {p} from the shared list.", "cleared_active": False}
    config["saved_kraken_dbs"] = [x for x in personal(config) if _key(x) != k]
    active = str(config.get("kraken_db") or "").strip()
    cleared = bool(active) and _key(active) == k
    if cleared:
        config["kraken_db"] = ""
    save(config)
    return {"note": f"Removed {p} from your list.", "cleared_active": cleared}


# ---------------------------------------------------------------------------
# What opens a closed database
# ---------------------------------------------------------------------------
# The same commands as vsnp_gui's refs.location_fix, for a tool that has no
# refs.py. On NFSv4 chmod can rewrite a file's ACL, so the nfs4_setfacl form is
# given as well.

_PROC_MOUNTS = "/proc/mounts"
_IDMAPD_CONF = "/etc/idmapd.conf"
GROUP_PLACEHOLDER = "<group>"
DOMAIN_PLACEHOLDER = "<nfs4-domain>"


def _q(p) -> str:
    return shlex.quote(str(p))


def _nearest_existing(p: Path) -> Path:
    while not _exists(p) and p != p.parent:
        p = p.parent
    return p


def _filesystem_type(p: Path) -> str:
    """"nfs4" on an NFSv4 mount (Linux /proc/mounts), else "posix"."""
    try:
        text = Path(_PROC_MOUNTS).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "posix"
    target = os.path.realpath(_nearest_existing(p))
    best, fstype, opts = "", "", ""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        mnt = parts[1].replace("\\040", " ")
        if (target == mnt or target.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best):
            best, fstype, opts = mnt, parts[2], parts[3]
    if fstype == "nfs4" or (fstype == "nfs" and ("vers=4" in opts or "nfsvers=4" in opts)):
        return "nfs4"
    return "posix"


def _nfs4_domain() -> Optional[str]:
    try:
        text = Path(_IDMAPD_CONF).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        key, _, val = line.partition("=")
        if key.strip().lower() == "domain" and val.strip() and not line.lstrip().startswith("#"):
            return val.strip()
    return None


def _site_group(anchor: Path, notes: List[str]) -> str:
    """The group a site's users share, read off the folder of its shared list."""
    shown = _nearest_existing(anchor)
    try:
        gid = shown.stat().st_gid
    except OSError:
        gid = None
    name = _group_name(gid) if gid is not None else None
    if name and not _personal_group(name, gid):
        return name
    why = (f"the group of {shown}, {name}, is the personal group of user {name}"
           if name else f"the group of {shown} has no name here")
    notes.append(f"Replace {GROUP_PLACEHOLDER} with the lab group whose members use these "
                 f"tools ({why}).")
    return GROUP_PLACEHOLDER


def _blocker(target: Path) -> Tuple[Optional[Path], bool]:
    """(what stops this account reading `target`, is it `target` or inside it)."""
    try:
        target.stat()
    except PermissionError:
        here = Path(target.anchor or "/")
        for part in target.parts[1:]:
            here = here / part
            if _exists(here) and not os.access(here, os.X_OK):
                return here, False
        return None, False
    except OSError:
        return None, False
    if target.is_dir():
        if not os.access(target, os.R_OK | os.X_OK):
            return target, True
        for name in NEEDED:
            if _exists(target / name) and not os.access(target / name, os.R_OK):
                return target / name, True
    elif not os.access(target, os.R_OK):
        return target, True
    return None, False


def _commands(target: Path, blocker: Path, inside: bool) -> Dict:
    """The commands that let the site's group read `target`, whose `blocker`
    stands in the way: the whole of `target` when the blocker is in it, else
    only the right to pass through the folder above."""
    f = shared_list_file()
    notes: List[str] = []
    g = _site_group(f.parent if f else blocker, notes)
    fs = _filesystem_type(f.parent if f else blocker)
    domain = None
    if fs == "nfs4":
        domain = _nfs4_domain()
        if not domain:
            domain = DOMAIN_PLACEHOLDER
            notes.append(f"Replace {DOMAIN_PLACEHOLDER} with the NFSv4 domain (Domain in "
                         f"{_IDMAPD_CONF}; nfs4_getfacl shows it).")
    try:
        same_group = _group_name(blocker.stat().st_gid) == g
    except OSError:
        same_group = False
    linux = Path(_PROC_MOUNTS).exists()
    if inside:
        if same_group:
            posix = [f"chmod -R g+rX {_q(target)}"]
        elif linux:
            default = f",d:g:{g}:rX" if target.is_dir() else ""
            posix = [f"setfacl -R -m {_q(f'g:{g}:rX{default}')} {_q(target)}"]
        else:
            posix = [f"chgrp -R {_q(g)} {_q(target)}", f"chmod -R g+rX {_q(target)}"]
        nfs4 = [f"nfs4_setfacl -R -a {_q(f'A:fdg:{g}@{domain}:RX')} {_q(target)}"]
    else:
        if same_group:
            posix = [f"chmod g+x {_q(blocker)}"]
        elif linux:
            posix = [f"setfacl -m {_q(f'g:{g}:x')} {_q(blocker)}"]
        else:
            posix = [f"chgrp {_q(g)} {_q(blocker)}", f"chmod g+x {_q(blocker)}"]
        nfs4 = [f"nfs4_setfacl -a {_q(f'A:g:{g}@{domain}:X')} {_q(blocker)}"]
    return {"commands": posix, "nfs4_commands": nfs4 if fs == "nfs4" else [],
            "filesystem": fs, "notes": notes, "owner": _owner(blocker),
            "you_own_it": _owner(blocker) == _account(),
            "recheck": [f"ls -ld {_q(blocker)}"]}


def fix_for(target: Path) -> Optional[Dict]:
    """For a database (or the shared list) this account may not open: what is in
    the way, who owns it, and what they run. None when permissions are not the
    cause, and for anything in a home folder: nobody is told to open someone's
    home. {"problem", "owner", "you_own_it", "commands", "nfs4_commands",
    "filesystem", "notes", "recheck"}."""
    if in_home_folder(str(target)):
        return None
    blocker, inside = _blocker(target)
    if blocker is None or in_home_folder(str(blocker)):
        return None
    way = "" if inside else f", on the way to {target}"
    verb = "open" if inside else "pass through"
    return {"problem": f"Account {_account()} may not {verb} {_describe(blocker)}{way}.",
            **_commands(target, blocker, inside)}


def _limited(db: Path) -> Optional[Dict]:
    """For a shared database this account CAN open: who cannot, read off the
    permission bits. {"problem", ...the commands} when only its owner can, and
    {"problem"} alone when a group can, which may be what the site wants. None
    when everyone can, and where bits do not decide (an ACL, NFSv4)."""
    real = Path(os.path.realpath(db))
    if _filesystem_type(real) == "nfs4":
        return None
    steps = [(p, _stat.S_IXOTH, _stat.S_IXGRP) for p in [*reversed(real.parents), real]]
    steps += [(real / n, _stat.S_IROTH, _stat.S_IRGRP) for n in NEEDED]
    group = None
    for p, other_bit, group_bit in steps:
        try:
            st = p.stat()
            acl = hasattr(os, "listxattr") and "system.posix_acl_access" in os.listxattr(p)
        except OSError:
            return None
        if acl:
            return None
        if st.st_mode & other_bit:
            continue
        name = _group_name(st.st_gid)
        if st.st_mode & group_bit and name and not _personal_group(name, st.st_gid):
            group = group or name
            continue
        inside = p == real or real in p.parents
        return {"problem": f"Only {_uid_name(st.st_uid)} can open {_describe(p)}, so nobody "
                           f"else can use this database yet.",
                **_commands(db if inside else p, p, inside)}
    if group:
        return {"problem": f"Only members of group {group} can open this database. Everyone "
                           "else sees it listed as closed."}
    return None
