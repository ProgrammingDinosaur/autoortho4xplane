"""Run a list of test files, each in its own pytest process.

Running many of AutoOrtho's test modules in one pytest process has caused
cross-file interference (modules mix ``autoortho.x`` and top-level ``x``
imports, and some stub ``sys.modules``), so CI runs them one by one.

usage: python .github/scripts/run_test_files.py LIST_FILE [--platform NAME]

LIST_FILE holds one test file per line, relative to the repository root,
optionally followed by the platforms it runs on (``windows``, ``linux``,
``macos``); a line without platforms runs everywhere. ``#`` starts a comment.

Every file gets a fresh, empty HOME (and USERPROFILE), so a test that saves
``~/.autoortho`` cannot change what the next file reads, and a local run
leaves the user's own config alone. A file that is missing, fails, errors,
times out or runs no test fails the whole run. A table of the results goes
to stdout and, in GitHub Actions, to the job summary.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PLATFORMS = {"win32": "windows", "linux": "linux", "darwin": "macos"}
COUNTS = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected)")


def read_list(path, platform):
    files = []
    with open(path, encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.split("#", 1)[0].split()
            if not line:
                continue
            name, only = line[0], set(line[1:])
            unknown = only - set(PLATFORMS.values())
            if unknown:
                sys.exit(f"{path}:{lineno}: unknown platform(s) {sorted(unknown)}")
            if not only or platform in only:
                files.append(name)
    return files


def run_file(name, timeout, extra):
    home = tempfile.mkdtemp(prefix="ao-test-home-")
    env = dict(os.environ, HOME=home, USERPROFILE=home)
    cmd = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rfEs",
           "--durations=5", *extra, name]
    print(f"\n::group::{name}", flush=True)
    start = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=REPO, env=env, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding="utf-8", errors="replace")
        output, code = proc.stdout, proc.returncode
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        code = None
    secs = time.monotonic() - start
    shutil.rmtree(home, ignore_errors=True)
    print(output, flush=True)
    print("::endgroup::", flush=True)
    counts = {}
    for line in reversed(output.splitlines()):
        found = COUNTS.findall(line)
        if found and " in " in line:
            counts = {kind.rstrip("s") if kind.startswith("error") else kind: int(n)
                      for n, kind in found}
            break
    if code is None:
        status = f"timed out after {timeout} s"
    elif code == 0 and counts.get("passed", 0) == 0:
        status = "ran no test"
    elif code == 0:
        status = "ok"
    else:
        status = f"failed (exit {code})"
    return status, counts, secs


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("list_file")
    parser.add_argument("--platform", default=PLATFORMS.get(sys.platform, sys.platform))
    parser.add_argument("--timeout", type=int, default=600, help="seconds per file")
    parser.add_argument("pytest_args", nargs="*", help="extra pytest arguments (after --)")
    args = parser.parse_args()

    files = read_list(args.list_file, args.platform)
    if not files:
        sys.exit(f"{args.list_file} lists no test file for {args.platform}")
    rows, bad = [], []
    for name in files:
        if not os.path.isfile(os.path.join(REPO, name)):
            status, counts, secs = "missing", {}, 0.0
        else:
            status, counts, secs = run_file(name, args.timeout, args.pytest_args)
        rows.append((name, status, counts, secs))
        if status != "ok":
            bad.append(name)

    lines = [f"### {len(files)} test files on {args.platform}, one pytest process each",
             "", "| File | Result | Passed | Skipped | Failed | Errors | Seconds |",
             "|---|---|--:|--:|--:|--:|--:|"]
    for name, status, c, secs in rows:
        lines.append(f"| `{os.path.basename(name)}` | {status} | {c.get('passed', 0)} | "
                     f"{c.get('skipped', 0)} | {c.get('failed', 0)} | {c.get('error', 0)} | "
                     f"{secs:.0f} |")
    lines.append("")
    lines.append(f"**{len(bad)} of {len(files)} files failed:** " + ", ".join(
        f"`{os.path.basename(n)}`" for n in bad) if bad else f"All {len(files)} files passed.")
    table = "\n".join(lines)
    print("\n" + table)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(table + "\n")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
