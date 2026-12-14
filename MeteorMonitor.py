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
2. meteor_monitor_repo.txt next to this file (absolute path, '#' starts a comment)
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
    conf = os.path.join(_HERE, "meteor_monitor_repo.txt")
    if os.path.isfile(conf):
        with open(conf, encoding="utf-8") as fh:
            for line in fh:
                line = line.split("#", 1)[0].strip()
                if line:
                    yield line
    yield _HERE


def _target():
    for root in _roots():
        path = os.path.join(root, "siril_meteor_plugin.py")
        if os.path.isfile(path):
            return path
    return None


def _run():
    target = _target()
    if target is None:
        raise SystemExit(
            "Meteor Monitor: siril_meteor_plugin.py not found.\n"
            "Set SIRIL_SCRIPTS_REPO to the checkout, or write that path into\n"
            f"{os.path.join(_HERE, 'meteor_monitor_repo.txt')}"
        )
    # meteor_scan.py sits next to the plugin; the plugin inserts its own directory too,
    # but doing it here makes tracebacks read sanely.
    sys.path.insert(0, os.path.dirname(target))
    runpy.run_path(target, run_name="__main__")


# The guard matters: on Windows, multiprocessing re-imports __main__ for every worker,
# and an unguarded runpy would open a second plugin window in each of them.
if __name__ == "__main__":
    _run()
