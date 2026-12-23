"""Run every test module of a folder in a process of its own, several at a time (what CI uses).

    python3 run_modules.py [folder] [--jobs N] [--timeout SECONDS] [name part ...]

`python3 -m unittest discover` stays the plain way to run the suite. This runner adds what a build machine needs: a module
that hangs is stopped after --timeout with a traceback of the line it hangs on, and the other modules still report.
Modules that measure CPU time run alone at the end.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Tuple

CHILD = ("import faulthandler, sys, unittest\n"
         "faulthandler.dump_traceback_later(float(sys.argv[1]), exit=True)\n"
         "unittest.main(module=None, argv=['unittest', '-q', sys.argv[2]])\n")
ALONE = ("latency",)


def run_module(folder: Path, name: str, timeout: float) -> Tuple[str, int, int, float, str]:
    """(module, exit code, tests run, seconds, output). The output goes to a file: a child process that outlives its test
    would keep a pipe open and block the reader."""
    started = time.monotonic()
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen([sys.executable, "-W", "ignore", "-c", CHILD, str(timeout), name], cwd=str(folder),
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                env=dict(os.environ, PYTHONPATH=str(folder), PYTHONIOENCODING="utf-8"))
        try:
            code = proc.wait(timeout + 60)          # normally the child ends itself, with the traceback
        except subprocess.TimeoutExpired:
            proc.kill()
            code = proc.wait()
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
    ran = re.search(r"^Ran (\d+) test", text, re.M)
    return name, code, int(ran.group(1)) if ran else 0, time.monotonic() - started, text


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("folder", nargs="?", default=str(Path(__file__).resolve().parent))
    ap.add_argument("only", nargs="*", help="run only modules whose name contains one of these")
    ap.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
    ap.add_argument("--timeout", type=float, default=900)
    a = ap.parse_args(argv)
    folder = Path(a.folder).resolve()
    names = sorted(p.stem for p in folder.glob("test_*.py") if not a.only or any(part in p.stem for part in a.only))
    if not names:
        print(f"no test modules in {folder}")
        return 2
    total, bad = 0, []

    def report(result: Tuple[str, int, int, float, str]) -> None:
        nonlocal total
        name, code, ran, seconds, text = result
        total += ran
        print(f"{'ok  ' if code == 0 else 'FAIL'} {name}: {ran} tests, {seconds:.0f} s", flush=True)
        if code:
            bad.append(name)
            print(text[-30_000:], flush=True)

    alone = [n for n in names if any(part in n for part in ALONE)]
    with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as pool:
        waiting = [pool.submit(run_module, folder, n, a.timeout) for n in names if n not in alone]
        for done in concurrent.futures.as_completed(waiting):
            report(done.result())
    for name in alone:
        report(run_module(folder, name, a.timeout))
    print(f"{total} tests in {len(names)} modules" + (f"; failed: {', '.join(sorted(bad))}" if bad else ", all passed"))
    return 1 if bad else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main(sys.argv[1:]))
