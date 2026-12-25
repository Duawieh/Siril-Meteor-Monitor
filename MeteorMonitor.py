#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
MeteorMonitor.py - put this file in Siril's scripts folder
(%APPDATA%\\siril\\scripts on Windows, ~/.config/siril/scripts or
~/.local/share/siril/scripts on Linux, ~/Library/Application Support/siril/scripts
on macOS). Siril lists every file there in the Scripts menu.

Rather than copying the sources in, this launcher points Siril at the checkout, so
there is only ever one copy to edit. The checkout path is found in this order:

1. the SIRIL_SCRIPTS_REPO environment variable
2. MeteorMonitor.path next to this file - one absolute path, '#' starts a comment.
   (meteor_monitor_repo.txt is the older name of the same file and still works.)
3. this file's own directory - the sources were copied in, not linked
"""

import os
import runpy
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))


def _roots():
    env = os.environ.get("SIRIL_SCRIPTS_REPO")
    if env:
        yield env
    for name in ("MeteorMonitor.path", "meteor_monitor_repo.txt"):
        conf = os.path.join(_HERE, name)
        if os.path.isfile(conf):
            with open(conf, encoding=_sniff(conf)) as fh:
                for line in fh:
                    line = line.split("#", 1)[0].strip()
                    if line:
                        yield line
    yield _HERE


def _sniff(conf: str) -> str:
    """Encoding of the .path file, whatever Notepad was told to save it as.

    Notepad's "UTF-8" on Windows 10 1903+ and its older "Unicode" both write a
    BOM; utf-8-sig strips the UTF-8 one, and a UTF-16 file (which utf-8 cannot
    even decode) is picked up from its \xff\xfe / \xfe\xff signature. Anything
    else is read as UTF-8 with the system code page as a last resort, so a
    hand-edited file can never take the launcher down with a traceback.
    """
    with open(conf, "rb") as fh:
        head = fh.read(4)
    if head.startswith(b"\xff\xfe") or head.startswith(b"\xfe\xff"):
        return "utf-16"
    if head.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    try:
        with open(conf, encoding="utf-8") as fh:
            fh.read()
        return "utf-8"
    except UnicodeDecodeError:
        return "locale"


def _target():
    """The plugin lives in assets/src/ inside the checkout; the root fallback keeps
    an older flat layout working."""
    for root in _roots():
        for path in (os.path.join(root, "assets", "src", "siril_meteor_plugin.py"),
                     os.path.join(root, "siril_meteor_plugin.py")):
            if os.path.isfile(path):
                return path
    return None


def _run():
    target = _target()
    if target is None:
        raise SystemExit(
            "Meteor Monitor: siril_meteor_plugin.py not found.\n"
            "Set SIRIL_SCRIPTS_REPO to the checkout, or write that path into\n"
            f"{os.path.join(_HERE, 'MeteorMonitor.path')}"
        )
    # meteor_scan.py sits next to the plugin in assets/src/; the plugin inserts its
    # own directory too, but doing it here makes tracebacks read sanely.
    sys.path.insert(0, os.path.dirname(target))
    runpy.run_path(target, run_name="__main__")


# The guard matters: on Windows, multiprocessing re-imports __main__ for every worker,
# and an unguarded runpy would open a second plugin window in each of them.
if __name__ == "__main__":
    _run()
