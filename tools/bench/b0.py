"""The performance plan's baseline B0 and its gates: the run protocol.

    python tools/bench/b0.py --bench D:\\ao-bench\\b0 --list
    python tools/bench/b0.py --bench D:\\ao-bench\\b0 --smoke
    python tools/bench/b0.py --bench D:\\ao-bench\\b0 --run [--only ID ...] [--stop-after ID]
    python tools/bench/b0.py --bench D:\\ao-bench\\b0 --report

docs/developer/performance-gap-plan.md, step 0, "Baseline B0" (the protocol
decided 2026-12-05). Two sides replay the same scenarios on this PC:

* ``B0``: the code before the plan, commit ``f315eab8`` (the two fixes of
  2026-11-22) with ``ea45f412`` on top so that ``python -m autoortho``
  starts it, from a checkout of its own;
* ``B1``: this branch.

Each round runs, with the side that goes first alternating from round to
round so that the provider's speed over the day falls on both sides:
``load`` on each side; ``load`` on B1 with four brokers and no autoscale
(item 5's gate); ``cruise-cold`` on each side; ``cruise-cold`` on B1 with
diagnostics off (item 2, definition of done 9); ``cruise-cached`` on each
side, on the cache that side's ``cruise-cold`` filled in the round. Three
rounds, then one more ``cruise-cold`` on B1 with py-spy on the worker, one
broker and the parent (its times are not used).

Every run starts the app afresh from its side's checkout with a home of
its own: a copy of the user's config with ``cache_dir`` and the run's
settings changed. Cold runs get an empty cache folder with the terrain
index copied in. The app is stopped through ``.poison`` after the replay.
Nothing in the user's home or cache is touched. Finished runs are kept in
``state.json`` and skipped, so a sequence can stop and resume. A run the
replay refuses (a busy PC) stops the sequence.

The bench folder holds ``b0.json`` (this PC's paths), ``scenarios``
(``load.trace``, ``cruise.trace`` and ``smoke.trace``, cut from a recorded
flight with ``cut_trace.py``) and what the runs write: ``runs/<id>`` (the
home with its logs and session report, the app's and the replay's output,
flame graphs), ``caches/<name>``, ``results`` (one replay JSON per run),
``harness-home`` and ``sequence.log``. ``b0.json``::

    {"python": "C:/.../envs/ao314/python.exe",
     "config": "C:/Users/<you>/.autoortho",
     "root": "D:/.../z_autoortho/scenery/z_ao_stream_xp12",
     "mountpoint": "D:/.../Custom Scenery/z_ao_stream_xp12",
     "checkouts": {"B0": "D:/ao-bench/autoortho-b0", "B1": "D:/.../autoortho4xplane"}}

X-Plane must not run (the fake X-Plane takes its UDP port), the PC must be
idle, and neither checkout may change while a sequence runs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import compare  # noqa: E402

TRACES = {"load": "load", "cruise-cold": "cruise", "cruise-cached": "cruise", "smoke": "smoke"}
FOUR_BROKERS = {("autoortho", "provider_broker_autoscale"): "False",
                ("autoortho", "provider_broker_processes"): "4"}
DIAG_OFF = {("diagnostics", "performance_profiling"): "False"}
MOUNT_MARK = "Earth nav data"  # only the scenery root has it, not the placeholder
REPLAY_BUSY = 3  # replay.py's exit code when it refuses a busy PC


@dataclass
class Run:
    id: str
    side: str
    scenario: str
    label: str
    cache: str
    fresh: bool = True
    overrides: dict = field(default_factory=dict)
    profile: bool = False

    @property
    def trace(self) -> str:
        return TRACES[self.scenario]


def protocol(rounds: int = 3) -> list:
    """The runs of B0 and its gates, in order."""
    runs = []

    def add(tag, side, scenario, label=None, cache=None, fresh=True, overrides=None, profile=False):
        label = label or side
        rid = f"{len(runs) + 1:02d}-{tag}-{scenario}-{label}"
        runs.append(Run(rid, side, scenario, label, cache or rid, fresh, dict(overrides or {}), profile))

    for r in range(1, rounds + 1):
        tag = f"r{r}"
        sides = ("B1", "B0") if r % 2 else ("B0", "B1")
        for side in sides:
            add(tag, side, "load")
        add(tag, "B1", "load", label="B1-4brokers", overrides=FOUR_BROKERS)
        for side in sides:
            add(tag, side, "cruise-cold", cache=f"{tag}-{side}-cruise")
        add(tag, "B1", "cruise-cold", label="diag-off", overrides=DIAG_OFF)
        for side in sides:
            add(tag, side, "cruise-cached", cache=f"{tag}-{side}-cruise", fresh=False)
    add("profile", "B1", "cruise-cold", label="B1-profile", profile=True)
    return runs


# ------------------------------------------------------------------ config


def _section_span(lines: list, section: str) -> tuple:
    header = f"[{section}]"
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is None:
        return None, None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")),
               len(lines))
    return start, end


def set_option(text: str, section: str, key: str, value: str) -> str:
    """The config ``text`` with ``key = value`` in ``section``: a set or
    commented-out line of that key is replaced, else the line is added at
    the end of the section (and the section at the end of the file)."""
    lines = text.splitlines()
    start, end = _section_span(lines, section)
    entry = f"{key} = {value}"
    if start is None:
        return "\n".join(lines + ["", f"[{section}]", entry]) + "\n"
    pattern = re.compile(rf"^\s*#?\s*{re.escape(key)}\s*=")
    for i in range(start + 1, end):
        if pattern.match(lines[i]):
            lines[i] = entry
            return "\n".join(lines) + "\n"
    insert = end
    while insert > start + 1 and not lines[insert - 1].strip():
        insert -= 1
    lines.insert(insert, entry)
    return "\n".join(lines) + "\n"


def get_option(text: str, section: str, key: str):
    lines = text.splitlines()
    start, end = _section_span(lines, section)
    if start is None:
        return None
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=\s*(.*)$")
    for i in range(start + 1, end):
        match = pattern.match(lines[i])
        if match:
            return match.group(1).strip()
    return None


def run_config(template: str, cache: str, overrides: dict) -> str:
    text = set_option(template, "paths", "cache_dir", cache.replace("\\", "/"))
    for (section, key), value in overrides.items():
        text = set_option(text, section, key, value)
    return text


# ------------------------------------------------------------------ the app


def load_settings(bench: str) -> dict:
    with open(os.path.join(bench, "b0.json"), encoding="utf-8") as handle:
        return json.load(handle)


def env_for(settings: dict, home: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AO_")}
    base = os.path.dirname(settings["python"])
    env["PATH"] = os.pathsep.join(
        [base, os.path.join(base, "Library", "bin"), os.path.join(base, "Scripts"), env.get("PATH", "")]
    )
    env["USERPROFILE"] = home
    env["HOME"] = home
    return env


def trace_seconds(path: str) -> int:
    """The time of a trace's last event, in whole seconds."""
    last = 0.0
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                last = max(last, float(json.loads(line).get("t", 0.0)))
            except ValueError:
                continue
    return int(last) + 1


def mounted(mountpoint: str) -> bool:
    return os.path.isdir(os.path.join(mountpoint, MOUNT_MARK))


def wait_until(check, timeout: float, step: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(step)
    return check()


def xplane_running() -> bool:
    import psutil

    for proc in psutil.process_iter(["name"]):
        name = (proc.info.get("name") or "").lower()
        if name.startswith("x-plane"):
            return True
    return False


class Bench:
    def __init__(self, bench: str, settings: dict):
        self.bench = bench
        self.settings = settings
        self.state_path = os.path.join(bench, "state.json")
        self.log_path = os.path.join(bench, "sequence.log")
        with open(settings["config"], encoding="utf-8") as handle:
            self.template = handle.read()

    # -- bookkeeping
    def log(self, message: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}"
        print(line, flush=True)
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def state(self) -> dict:
        if not os.path.exists(self.state_path):
            return {"runs": {}, "smoke": []}
        with open(self.state_path, encoding="utf-8") as handle:
            return json.load(handle)

    def save_state(self, state: dict) -> None:
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2)
        os.replace(tmp, self.state_path)

    # -- one run
    def prepare(self, run: Run) -> tuple:
        run_dir = os.path.join(self.bench, "runs", run.id)
        if os.path.exists(run_dir):
            os.replace(run_dir, f"{run_dir}.aborted-{time.strftime('%Y%m%d-%H%M%S')}")
        home = os.path.join(run_dir, "home")
        os.makedirs(home)
        cache = os.path.join(self.bench, "caches", run.cache)
        if run.fresh:
            if os.path.exists(cache):
                os.replace(cache, f"{cache}.aborted-{time.strftime('%Y%m%d-%H%M%S')}")
            os.makedirs(cache)
            source = get_option(self.template, "paths", "cache_dir")
            index = os.path.join(source, "terrain_index") if source else None
            if index and os.path.isdir(index):
                shutil.copytree(index, os.path.join(cache, "terrain_index"))
        elif not os.path.isdir(cache):
            raise RuntimeError(f"{run.id}: its cache {cache} does not exist (run the cold run first)")
        with open(os.path.join(home, ".autoortho"), "w", encoding="utf-8") as handle:
            handle.write(run_config(self.template, cache, run.overrides))
        return run_dir, home

    def harness_env(self) -> dict:
        home = os.path.join(self.bench, "harness-home")
        if not os.path.exists(os.path.join(home, ".autoortho")):
            os.makedirs(home, exist_ok=True)
            with open(os.path.join(home, ".autoortho"), "w", encoding="utf-8") as handle:
                handle.write(self.template)
        return env_for(self.settings, home)

    def start_profilers(self, root_pid: int, run_dir: str, seconds: int) -> list:
        import psutil
        from sampler import _role

        wanted = {"parent": None, "mount-worker": None, "broker": None}

        def find():
            for proc in [psutil.Process(root_pid)] + psutil.Process(root_pid).children(recursive=True):
                role = _role(proc, root_pid)
                if role in wanted and wanted[role] is None:
                    wanted[role] = proc.pid
            return all(wanted.values())

        wait_until(find, 60.0, 2.0)
        spy = os.path.join(os.path.dirname(self.settings["python"]), "Scripts", "py-spy.exe")
        procs = []
        for role, pid in wanted.items():
            if pid is None:
                self.log(f"  no {role} process to profile")
                continue
            out = os.path.join(run_dir, f"{role}.svg")
            procs.append(subprocess.Popen(
                [spy, "record", "--gil", "--nonblocking", "--duration", str(seconds),
                 "--pid", str(pid), "-o", out],
                stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
            ))
        return procs

    def stop_app(self, app: subprocess.Popen) -> bool:
        """Stop the app through .poison; True when it exited by itself."""
        mountpoint = self.settings["mountpoint"]
        try:
            with open(os.path.join(mountpoint, ".poison"), "rb"):
                pass
        except OSError:
            pass  # the open fails on purpose
        try:
            app.wait(timeout=180)
            clean = True
        except subprocess.TimeoutExpired:
            import psutil

            clean = False
            try:
                parent = psutil.Process(app.pid)
                for child in parent.children(recursive=True):
                    child.kill()
                parent.kill()
            except psutil.Error:
                pass
            app.wait(timeout=60)
        wait_until(lambda: not mounted(mountpoint), 60.0)
        return clean

    def run_one(self, run: Run) -> dict:
        settings = self.settings
        mountpoint = settings["mountpoint"]
        if xplane_running():
            return {"status": "refused", "why": "X-Plane is running"}
        if mounted(mountpoint):
            return {"status": "refused", "why": f"{mountpoint} is already mounted"}
        trace = os.path.join(self.bench, "scenarios", f"{run.trace}.trace")
        run_dir, home = self.prepare(run)
        checkout = settings["checkouts"][run.side]
        self.log(f"{run.id}: start {run.side} from {checkout}")
        started = time.time()
        with open(os.path.join(run_dir, "app.out"), "w", encoding="utf-8") as out:
            app = subprocess.Popen(
                [settings["python"], "-m", "autoortho", settings["root"], mountpoint],
                cwd=checkout, env=env_for(settings, home), stdout=out, stderr=subprocess.STDOUT,
            )
        if not wait_until(lambda: mounted(mountpoint) or app.poll() is not None, 300.0):
            self.stop_app(app)
            return {"status": "failed", "why": "the mount did not appear in 300 s"}
        if app.poll() is not None:
            return {"status": "failed", "why": f"the app exited with {app.returncode} before mounting"}
        profilers = []
        if run.profile:
            profilers = self.start_profilers(app.pid, run_dir, seconds=trace_seconds(trace) + 30)
        replay_cmd = [
            settings["python"], os.path.join(HERE, "replay.py"), "--attach", "--pid", str(app.pid),
            "--mountpoint", mountpoint, "--trace", trace,
            "--log", os.path.join(home, ".autoortho-data", "logs", "autoortho.log"),
            "--scenario", run.scenario, "--label", run.label,
            "--out", os.path.join(self.bench, "results"),
        ]
        self.log(f"{run.id}: replay {run.trace}.trace ({run.scenario}, {run.label})")
        replay = subprocess.run(replay_cmd, cwd=os.path.dirname(os.path.dirname(HERE)),
                                env=self.harness_env(), capture_output=True, text=True)
        with open(os.path.join(run_dir, "replay.out"), "w", encoding="utf-8") as out:
            out.write(replay.stdout + replay.stderr)
        for proc in profilers:
            try:
                proc.wait(timeout=trace_seconds(trace) + 120)
            except subprocess.TimeoutExpired:
                proc.kill()
        clean = self.stop_app(app)
        match = re.search(r"^Wrote (.+\.json)$", replay.stdout, re.MULTILINE)
        result = {
            "side": run.side, "scenario": run.scenario, "label": run.label,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)),
            "minutes": round((time.time() - started) / 60.0, 1),
            "replay_rc": replay.returncode, "clean_stop": clean,
            "result": match.group(1) if match else None,
        }
        if replay.returncode == REPLAY_BUSY:
            result.update(status="refused", why="the PC was busy")
        elif replay.returncode != 0 or not match:
            result.update(status="failed", why=f"replay exited with {replay.returncode}")
        elif "did not subscribe" in replay.stderr:
            # Without positions every read runs in loading-screen mode.
            result.update(status="failed", why="the app never subscribed to the fake X-Plane")
        else:
            result["status"] = "done"
        return result

    # -- sequences
    def run_sequence(self, runs: list, only=None, stop_after=None) -> int:
        state = self.state()
        for run in runs:
            if only and run.id not in only:
                continue
            if state["runs"].get(run.id, {}).get("status") == "done":
                continue
            result = self.run_one(run)
            state["runs"][run.id] = result
            self.save_state(state)
            self.log(f"{run.id}: {result['status']}"
                     + (f" ({result.get('why')})" if result.get("why") else "")
                     + (f", {result['minutes']} min" if "minutes" in result else ""))
            if result["status"] != "done":
                self.log("sequence stopped")
                return 1
            if stop_after and run.id == stop_after:
                break
        return 0

    def smoke(self, side: str) -> int:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        run = Run(f"smoke-{side}-{stamp}", side, "smoke", f"smoke-{side}", f"smoke-{side}-{stamp}")
        result = self.run_one(run)
        state = self.state()
        state.setdefault("smoke", []).append(dict(result, id=run.id))
        self.save_state(state)
        self.log(f"{run.id}: {result['status']}"
                 + (f" ({result.get('why')})" if result.get("why") else ""))
        return 0 if result["status"] == "done" else 1


# ------------------------------------------------------------------ report


def _median(values):
    values = [v for v in values if isinstance(v, (int, float))]
    return statistics.median(values) if values else None


def summarize(results: list) -> dict:
    """Per (scenario, label): the median of each metric over its runs, the
    spread of total CPU (step 0) and the share of opens served direct."""
    groups = {}
    for run in results:
        groups.setdefault((run["scenario"], run["label"]), []).append(run)
    out = {}
    for key, runs in groups.items():
        rows = [compare.metrics(r) for r in runs]
        median = {name: _median([row[name] for row in rows]) for name in rows[0]}
        cpu = [row["total CPU s"] for row in rows]
        shares = []
        for r in runs:
            opens = r["reads"].get("opens") or 0
            direct = (r.get("counters") or {}).get("dds_direct_opens", 0)
            shares.append(direct / opens if opens else 0.0)
        median["direct share"] = _median(shares)
        median["runs"] = len(runs)
        median["CPU spread"] = (max(cpu) - min(cpu)) / min(cpu) if len(cpu) > 1 and min(cpu) else None
        out[key] = median
    return out


def checks(summary: dict) -> list:
    """The plan's definition of done 5 to 9 and the gates of items 0, 2, 5
    and 6, on the medians: ``(name, value, passed)``."""
    out = []

    def get(scenario, label):
        return summary.get((scenario, label))

    for key, m in sorted(summary.items()):
        if m["CPU spread"] is not None and key[1] in ("B0", "B1"):
            out.append((f"step 0: {key[0]}/{key[1]} total CPU spread", m["CPU spread"],
                        m["CPU spread"] < 0.05))
    b0, b1 = get("cruise-cold", "B0"), get("cruise-cold", "B1")
    if b0 and b1:
        cpu = 1 - b1["total CPU s"] / b0["total CPU s"]
        kernel = 1 - b1["worker kernel s"] / b0["worker kernel s"]
        out.append(("DoD 5: cruise-cold total CPU down (>= 30 %)", cpu, cpu >= 0.30))
        out.append(("DoD 5: cruise-cold worker kernel CPU down (>= 50 %)", kernel, kernel >= 0.50))
    b0, b1 = get("cruise-cached", "B0"), get("cruise-cached", "B1")
    if b1:
        out.append(("DoD 6: cruise-cached opens direct (>= 70 %)", b1["direct share"],
                    b1["direct share"] >= 0.70))
    if b0 and b1:
        ws = 1 - b1["worker WS median MB"] / b0["worker WS median MB"]
        out.append(("DoD 6: cruise-cached worker median working set down (>= 25 %)", ws, ws >= 0.25))
    b0, b1 = get("load", "B0"), get("load", "B1")
    if b0 and b1:
        out.append(("DoD 7: load time to the last read, B1 / B0 (<= 1)", b1["wall s"] / b0["wall s"],
                    b1["wall s"] <= b0["wall s"]))
    b1 = get("cruise-cold", "B1")
    if b1:
        out.append(("DoD 8: cruise processes (<= 4)", b1["processes"], b1["processes"] <= 4))
        out.append(("DoD 8: cruise threads (< 150)", b1["threads"], b1["threads"] < 150))
        out.append(("DoD 8: cruise helper processes MB (< 400)", b1["helpers WS MB"],
                    b1["helpers WS MB"] < 400))
        team = b1["teams released"] * compare.TEAM_REBUILD_MS / 1000.0 / max(1e-9, b1["worker CPU s"])
        out.append(("item 6 gate: team rebuilds, share of worker CPU (< 1 % closes it)", team, team < 0.01))
    off = get("cruise-cold", "diag-off")
    if b1 and off:
        cost = b1["total CPU s"] / off["total CPU s"] - 1
        out.append(("DoD 9: diagnostics cost (<= 1 %)", cost, cost <= 0.01))
    on, four = get("load", "B1"), get("load", "B1-4brokers")
    if on and four:
        ratio = on["wall s"] / four["wall s"] - 1
        out.append(("item 5 gate: load time, brokers on demand against four (<= 5 %)", ratio,
                    ratio <= 0.05))
    return out


def report(bench: Bench) -> int:
    state = bench.state()
    results = []
    for rid, entry in sorted(state["runs"].items()):
        if entry.get("status") != "done" or not entry.get("result"):
            continue
        run = compare.load(entry["result"])
        if compare.failure(run):
            print(f"left out {rid}: {compare.failure(run)}")
            continue
        results.append(run)
    if not results:
        print("no finished runs")
        return 1
    summary = summarize(results)
    for (scenario, label), m in sorted(summary.items()):
        print(f"{scenario}/{label} ({m['runs']} runs): total CPU {m['total CPU s']} s, worker kernel"
              f" {m['worker kernel s']} s, worker WS {m['worker WS median MB']} MB, wall {m['wall s']} s,"
              f" direct {m['direct share']:.0%}, read p95 {m['read p95 ms']} ms")
    print()
    for name, value, passed in checks(summary):
        shown = f"{value:.1%}" if isinstance(value, float) and abs(value) < 10 else value
        print(f"  {'PASS' if passed else 'FAIL'}  {name}: {shown}")
    return 0


# ------------------------------------------------------------------ main


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bench", required=True, help="the bench folder (holds b0.json)")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--list", action="store_true", help="print the runs in order")
    action.add_argument("--smoke", action="store_true", help="one short replay on one side")
    action.add_argument("--run", action="store_true", help="run the protocol, skipping finished runs")
    action.add_argument("--report", action="store_true", help="medians, definition of done, gates")
    parser.add_argument("--side", default="B0", help="the side of --smoke")
    parser.add_argument("--only", nargs="*", help="run only these ids")
    parser.add_argument("--stop-after", help="stop after this id")
    args = parser.parse_args(argv)
    runs = protocol()
    if args.list:
        done = {}
        if os.path.exists(os.path.join(args.bench, "state.json")):
            with open(os.path.join(args.bench, "state.json"), encoding="utf-8") as handle:
                done = json.load(handle).get("runs", {})
        for run in runs:
            status = done.get(run.id, {}).get("status", "")
            extra = ", ".join(f"{k}={v}" for (_, k), v in run.overrides.items())
            print(f"{run.id:34s} {run.side}  cache {run.cache:18s}"
                  f" {'fresh' if run.fresh else 'warm '}  {extra:55s} {status}")
        return 0
    bench = Bench(args.bench, load_settings(args.bench))
    if args.smoke:
        return bench.smoke(args.side)
    if args.run:
        return bench.run_sequence(runs, only=set(args.only or []), stop_after=args.stop_after)
    return report(bench)


if __name__ == "__main__":
    sys.exit(main())
