"""A vsnp3 prefix is only an install if it can run.

vsnp3's entry points start with ``#!/usr/bin/env python``. A prefix that holds
the scripts but no interpreter runs only when some unrelated python happens to
be on PATH, and exits 127 when none is. The check used to ask for the script
alone, so such a prefix was chosen as vsnp3_path over a complete environment
and every sample of a run failed at the shebang before any work started, with
``env: 'python': No such file or directory`` the only trace.

Run directly:  python test_vsnp3_path_needs_interpreter.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402

FAILS: list[str] = []


def check(got, want, label):
    if got != want:
        FAILS.append(f"{label}\n    got:  {got!r}\n    want: {want!r}")


def _prefix(root: Path, name: str, script: bool, interpreter: str = "") -> Path:
    p = root / name
    (p / "bin").mkdir(parents=True)
    if script:
        (p / "bin" / "vsnp3_step2.py").write_text("#!/usr/bin/env python\n")
    if interpreter:
        (p / "bin" / interpreter).write_text("")
    return p


def check_a_prefix_without_an_interpreter_is_not_an_install(root: Path):
    p = _prefix(root, "scripts_only", script=True)
    check(config._looks_like_vsnp3(p), False,
          "scripts without an interpreter are not a runnable install")


def check_a_complete_prefix_is(root: Path):
    for name, interp in (("with_python", "python"), ("with_python3", "python3")):
        p = _prefix(root, name, script=True, interpreter=interp)
        check(config._looks_like_vsnp3(p), True,
              f"scripts plus {interp} are an install")


def check_an_interpreter_alone_is_not(root: Path):
    p = _prefix(root, "python_only", script=False, interpreter="python")
    check(config._looks_like_vsnp3(p), False,
          "an interpreter without the scripts is not an install")


def check_an_empty_prefix_is_not(root: Path):
    p = _prefix(root, "empty", script=False)
    check(config._looks_like_vsnp3(p), False, "an empty prefix is not an install")


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for fn in (check_a_prefix_without_an_interpreter_is_not_an_install,
                   check_a_complete_prefix_is,
                   check_an_interpreter_alone_is_not,
                   check_an_empty_prefix_is_not):
            fn(root)
    if FAILS:
        print(f"FAIL: {len(FAILS)} assertion(s)")
        for f in FAILS:
            print("  " + f)
        return 1
    print("ok: a vsnp3 prefix needs both the scripts and an interpreter")
    return 0


def test_zz_no_failures():
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
