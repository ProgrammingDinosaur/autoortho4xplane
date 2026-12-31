"""The performance plan's baseline B0 and its gates: the run protocol.

    python tools/bench/b0.py --bench D:\\ao-bench\\b0 --list
    python tools/bench/b0.py --bench D:\\ao-bench\\b0 --smoke
    python tools/bench/b0.py --bench D:\\ao-bench\\b0 --run [--sections N] [--sides B1] [--only ID ...]
    python tools/bench/b0.py --bench D:\\ao-bench\\b0 --report

docs/developer/performance-gap-plan.md, step 0, "Baseline B0" (the protocol
decided 2026-12-05). Two sides replay the same scenarios on this PC:

* ``B0``: the code before the plan, commit ``f315eab8`` (the two fixes of
  2026-11-22) with ``ea45f412`` on top so that ``python -m autoortho``
  starts it, from a checkout of its own;
* ``B1``: this branch, from a checkout of its own frozen at the commit
  rounds 1 and 2 ran (``bench/b1-b189b34a``, 2026-12-05), so that work on
  the branch can go on between sections.

B0 has no ``[streaming] texture_wait_policy``: it waits. B1 runs at that
setting's packaged default, ``balanced``, whatever the user's config says
(decided 2026-12-05, after rounds 1 and 2 ran B1 under the user's
``smooth``, which never waits and so lowers imagery quality by design).
A run finished with other settings than the protocol's is run again; its
entry is kept in ``state.json`` under ``superseded``.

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
``state.json`` and skipped, so a sequence can stop and resume.

**Sections and stopping points.** Each round is a section of about two
hours, self-contained (both sides of every scenario run within it), so
sections can run on different days: ``--sections 1`` runs the next one
and stops. Between any two runs the sequence also stops when the bench
folder holds a file named ``STOP`` (it removes the file); the run under
way finishes first. A run the replay refuses at its start (a busy PC), or
during which the PC's load outside AutoOrtho averaged over one core, is
not counted and stops the sequence.

**Two rounds may be enough.** A median of three values always lies between
any two of them, so after two rounds ``--report`` knows the range each
median will end in and marks a check decided when every value in those
ranges gives the same verdict. If every check is decided, the third round
cannot change one and may be skipped (the figures recorded are then the
middles of two runs).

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
     "checkouts": {"B0": "D:/ao-bench/autoortho-b0", "B1": "D:/ao-bench/autoortho-b1"}}

X-Plane must not run (the fake X-Plane takes its UDP port), the PC must be
idle, and neither checkout may change while a sequence runs.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import compare  # noqa: E402

TRACES = {"load": "load", "cruise-cold": "cruise", "cruise-cached": "cruise", "smoke": "smoke"}
FOUR_BROKERS = {("autoortho", "provider_broker_autoscale"): "False",
                ("autoortho", "provider_broker_processes"): "4"}
DIAG_OFF = {("diagnostics", "performance_profiling"): "False"}
# Every B1 run: the packaged default, not the user's choice (B0 has no such setting)
B1_DEFAULTS = {("streaming", "texture_wait_policy"): "balanced"}
MOUNT_MARK = "Earth nav data"  # the scenery root has it, and so does the placeholder,
PLACEHOLDER_MARK = ".AO_PLACEHOLDER"  # which alone has this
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
    section: int = 0
    # Environment variables the app runs with in this run alone (such as
    # AO_DOWNLOADER), on top of the bench's environment.
    env: dict = field(default_factory=dict)

    @property
    def trace(self) -> str:
        return TRACES[self.scenario]

    @property
    def minutes(self) -> int:
        """About how long the run takes, the app's start and stop included."""
        return ESTIMATE_MIN[self.scenario]


# Measured in rounds 1 and 2: the replay (a load replay ends at the trace's
# last texture event, about 140 s) and the app's start and stop.
ESTIMATE_MIN = {"load": 3, "cruise-cold": 21, "cruise-cached": 21, "smoke": 4}
BUSY_CORES = 1.0  # other load during a run above this average spoils it
STOP_FILE = "STOP"  # in the bench folder: stop at the next stopping point


def protocol(rounds: int = 3) -> list:
    """The runs of B0 and its gates, in order. Each round is a section
    (about two hours) and the profiled run is the last one."""
    runs = []

    def add(section, tag, side, scenario, label=None, cache=None, fresh=True, overrides=None,
            profile=False):
        label = label or side
        rid = f"{len(runs) + 1:02d}-{tag}-{scenario}-{label}"
        settings = {**(B1_DEFAULTS if side == "B1" else {}), **(overrides or {})}
        runs.append(Run(rid, side, scenario, label, cache or rid, fresh, settings, profile,
                        section))

    for r in range(1, rounds + 1):
        tag = f"r{r}"
        sides = ("B1", "B0") if r % 2 else ("B0", "B1")
        for side in sides:
            add(r, tag, side, "load")
        add(r, tag, "B1", "load", label="B1-4brokers", overrides=FOUR_BROKERS)
        for side in sides:
            add(r, tag, side, "cruise-cold", cache=f"{tag}-{side}-cruise")
        add(r, tag, "B1", "cruise-cold", label="diag-off", overrides=DIAG_OFF)
        for side in sides:
            add(r, tag, side, "cruise-cached", cache=f"{tag}-{side}-cruise", fresh=False)
    add(rounds + 1, "profile", "B1", "cruise-cold", label="B1-profile", profile=True)
    return runs


def settings_of(run: Run) -> list:
    """The settings a run changes, as recorded in ``state.json``, and its
    own environment variables as ``env.NAME=value``."""
    return sorted([f"{section}.{key}={value}" for (section, key), value in run.overrides.items()]
                  + [f"env.{name}={value}" for name, value in run.env.items()])


def is_done(entry: Optional[dict], run: Optional[Run]) -> bool:
    """True when ``entry`` finished ``run`` with the protocol's settings.
    Entries from before settings were recorded changed none."""
    return (run is not None and bool(entry) and entry.get("status") == "done"
            and entry.get("settings", []) == settings_of(run))


def counted(state: dict, runs: list) -> tuple:
    """The finished entries the report counts, ``[(id, entry)]``, and the
    ids of those finished with other settings than the protocol's."""
    by_id = {r.id: r for r in runs}
    kept, other = [], []
    for rid, entry in sorted(state["runs"].items()):
        if entry.get("status") != "done" or not entry.get("result"):
            continue
        if is_done(entry, by_id.get(rid)):
            kept.append((rid, entry))
        else:
            other.append(rid)
    return kept, other


def pick(runs: list, done: set, sections: int = 0, sides=None) -> list:
    """The unfinished runs to do now: of the next ``sections`` sections that
    have any (all when 0), and of ``sides`` only when given."""
    todo = [r for r in runs if r.id not in done and (not sides or r.side in sides)]
    if sections:
        wanted = sorted({r.section for r in todo})[:sections]
        todo = [r for r in todo if r.section in wanted]
    return todo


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


def cpu_busy_s() -> float:
    """CPU seconds the whole PC has spent busy, all cores together."""
    import psutil

    times = psutil.cpu_times()
    return float(times.user + times.system)


def other_cores(result_path: str, busy_s: float, wall_s: float):
    """The PC's average load outside AutoOrtho and the harness during a
    run, in cores, or None when the run's JSON lacks what it needs."""
    try:
        with open(result_path, encoding="utf-8") as handle:
            run = json.load(handle)
        app = float(run["resources"]["total_cpu_s"])
        harness = float(run.get("harness_cpu_s") or 0.0)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return round(max(0.0, busy_s - app - harness) / max(1.0, wall_s), 2)


CACHE_PARTS = ("chunks", "dds_cache", "terrain_index")


def cache_bytes(cache: str) -> dict:
    """The bytes a run's cache folder holds: the image store
    (``chunks/*.sqlite*``), the texture cache (``dds_cache``), the terrain
    index copied in at the start, everything else, and the total."""
    out = dict.fromkeys(CACHE_PARTS + ("other",), 0)
    for folder, _dirs, files in os.walk(cache):
        rel = os.path.relpath(folder, cache)
        top = "" if rel == "." else rel.split(os.sep, 1)[0]
        for name in files:
            try:
                size = os.path.getsize(os.path.join(folder, name))
            except OSError:
                continue
            if top == "chunks" and ".sqlite" in name:
                out["chunks"] += size
            elif top in ("dds_cache", "terrain_index"):
                out[top] += size
            else:
                out["other"] += size
    out["total"] = sum(out.values())
    return out


def mounted(mountpoint: str) -> bool:
    """True when the app's file system is mounted: the folder shows the
    scenery root, not the placeholder the app leaves when it is stopped."""
    return (os.path.isdir(os.path.join(mountpoint, MOUNT_MARK))
            and not os.path.exists(os.path.join(mountpoint, PLACEHOLDER_MARK)))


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
                cwd=checkout, env=dict(env_for(settings, home), **run.env), stdout=out,
                stderr=subprocess.STDOUT,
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
        busy_before, clock_before = cpu_busy_s(), time.monotonic()
        replay = subprocess.run(replay_cmd, cwd=os.path.dirname(os.path.dirname(HERE)),
                                env=self.harness_env(), capture_output=True, text=True)
        busy_s, wall_s = cpu_busy_s() - busy_before, time.monotonic() - clock_before
        with open(os.path.join(run_dir, "replay.out"), "w", encoding="utf-8") as out:
            out.write(replay.stdout + replay.stderr)
        for proc in profilers:
            try:
                proc.wait(timeout=trace_seconds(trace) + 120)
            except subprocess.TimeoutExpired:
                proc.kill()
        clean = self.stop_app(app)
        match = re.search(r"^Wrote (.+\.json)$", replay.stdout, re.MULTILINE)
        try:
            # What the run left on disk (the writes row's end state).
            kept = cache_bytes(os.path.join(self.bench, "caches", run.cache))
        except OSError:
            kept = None
        result = {
            "side": run.side, "scenario": run.scenario, "label": run.label,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)),
            "minutes": round((time.time() - started) / 60.0, 1),
            "replay_rc": replay.returncode, "clean_stop": clean,
            "result": match.group(1) if match else None,
            "cache_bytes": kept,
        }
        if match:
            result["other_cores"] = other_cores(match.group(1), busy_s, wall_s)
        if replay.returncode == REPLAY_BUSY:
            result.update(status="refused", why="the PC was busy")
        elif replay.returncode != 0 or not match:
            result.update(status="failed", why=f"replay exited with {replay.returncode}")
        elif "did not subscribe" in replay.stderr:
            # Without positions every read runs in loading-screen mode.
            result.update(status="failed", why="the app never subscribed to the fake X-Plane")
        elif (result.get("other_cores") or 0.0) > BUSY_CORES:
            # Someone used the PC during the run: its times are not evidence.
            result.update(status="refused",
                          why=f"the PC got busy during the run ({result['other_cores']} cores"
                              " on average outside AutoOrtho)")
        else:
            result["status"] = "done"
        return result

    # -- sequences
    def run_sequence(self, runs: list, only=None, stop_after=None, sections: int = 0,
                     sides=None) -> int:
        """Run what is unfinished. Between any two runs the sequence stops
        when the bench folder holds a file named STOP (and removes it)."""
        state = self.state()
        done = {r.id for r in runs if is_done(state["runs"].get(r.id), r)}
        todo = pick(runs, done, sections, sides)
        if only:
            todo = [r for r in todo if r.id in only]
        if todo:
            self.log(f"sequence: {len(todo)} runs, about {sum(r.minutes for r in todo)} min"
                     f" (sections {sorted({r.section for r in todo})})")
        stop_file = os.path.join(self.bench, STOP_FILE)
        for run in todo:
            if os.path.exists(stop_file):
                os.remove(stop_file)
                self.log(f"stopped before {run.id}: the STOP file asked for it")
                return 0
            previous = state["runs"].get(run.id)
            if previous and previous.get("status") == "done":
                # Finished with other settings: kept, but no longer counted.
                state.setdefault("superseded", []).append(dict(previous, id=run.id))
            result = dict(self.run_one(run), settings=settings_of(run))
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
        self.log("sequence finished")
        return 0

    def smoke(self, side: str, overrides: Optional[dict] = None, env: Optional[dict] = None) -> int:
        """One short replay of ``side``, with the run settings and
        environment of the runs it checks when given."""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        run = Run(f"smoke-{side}-{stamp}", side, "smoke", f"smoke-{side}", f"smoke-{side}-{stamp}",
                  overrides=dict(overrides or {}), env=dict(env or {}))
        result = self.run_one(run)
        state = self.state()
        state.setdefault("smoke", []).append(dict(result, id=run.id, settings=settings_of(run)))
        self.save_state(state)
        self.log(f"{run.id}: {result['status']}"
                 + (f" ({result.get('why')})" if result.get("why") else ""))
        return 0 if result["status"] == "done" else 1


# ------------------------------------------------------------------ report


def _median(values):
    values = [v for v in values if isinstance(v, (int, float))]
    return statistics.median(values) if values else None


def _share(part, whole):
    return part / whole if whole else None


def run_metrics(run: dict) -> dict:
    """``compare.metrics`` and the shares the plan judges: opens served
    direct, mipmap-0 bytes served exact, near reads answered with a
    stand-in."""
    row = dict(compare.metrics(run))
    counters = run.get("counters") or {}
    row["direct share"] = _share(counters.get("dds_direct_opens", 0), run["reads"].get("opens") or 0)
    exact = counters.get("mm0_served_exact_bytes", 0)
    row["mm0 exact share"] = _share(exact, exact + counters.get("mm0_served_lower_zl_bytes", 0)
                                    + counters.get("mm0_served_missing_bytes", 0)
                                    + counters.get("mm0_served_unknown_bytes", 0))
    # A count, not a share of the near reads: the reads native code answers
    # (aofast) are not in near_reads_real, so B1's share falls with every read
    # it serves from a file. They are never stand-ins: a cache entry holds no
    # level with missing colour, and a read of a level it does not hold goes
    # to Python. Both sides replay the same trace, so the counts compare.
    standins = counters.get("near_reads_standin", 0)
    seen = standins + counters.get("near_reads_real", 0) + counters.get("dds_native_reads", 0)
    row["near stand-ins"] = standins if seen else None
    return row


def summarize(results: list) -> dict:
    """Per (scenario, label): each metric's median over the runs, and the
    range its median of three must end in. A median of three always lies
    between any two of the three values, so with two runs the range is
    theirs; with three or more it is the median itself; with one it is
    unknown (None)."""
    groups = {}
    for run in results:
        groups.setdefault((run["scenario"], run["label"]), []).append(run)
    out = {}
    for key, runs in groups.items():
        rows = [run_metrics(r) for r in runs]
        median, bounds = {}, {}
        for name in rows[0]:
            values = [row[name] for row in rows if isinstance(row[name], (int, float))]
            median[name] = _median(values)
            if len(values) >= 3:
                bounds[name] = (median[name], median[name])
            elif len(values) == 2:
                bounds[name] = (min(values), max(values))
            else:
                bounds[name] = None
        cpu = [row["total CPU s"] for row in rows]
        out[key] = {
            "median": median, "bounds": bounds, "runs": len(runs),
            "CPU spread": (max(cpu) - min(cpu)) / min(cpu) if len(cpu) > 1 and min(cpu) else None,
        }
    return out


def _judge(summary: dict, name: str, inputs: list, rule) -> Optional[tuple]:
    """``(name, value, verdict)`` of one check, or None when a group it
    needs has no runs. ``rule(*values)`` gives ``(value, passed)``; the
    verdict is "pass" or "fail" when every corner of the inputs' ranges
    agrees (more runs cannot change it), else "open"."""
    medians, ranges = [], []
    for group, metric in inputs:
        cell = summary.get(group)
        if cell is None or cell["median"].get(metric) is None:
            return None
        medians.append(cell["median"][metric])
        ranges.append(cell["bounds"].get(metric))
    value, _ = rule(*medians)
    if any(r is None for r in ranges):
        return name, value, "open"
    outcomes = {rule(*corner)[1] for corner in itertools.product(*ranges)}
    if len(outcomes) > 1:
        return name, value, "open"
    return name, value, "pass" if outcomes.pop() else "fail"


def _down(new, old):
    return 1 - new / max(1e-9, old)


def checks(summary: dict) -> list:
    """The plan's definition of done 5 to 10 and the gates of items 0, 2,
    5 and 6: ``(name, value, verdict)`` with the value at the medians."""
    out = []
    for key, cell in sorted(summary.items()):
        if cell["CPU spread"] is not None and key[1] in ("B0", "B1"):
            out.append((f"step 0: {key[0]}/{key[1]} total CPU spread (< 5 %)", cell["CPU spread"],
                        "pass" if cell["CPU spread"] < 0.05 else "fail"))
    cold0, cold1 = ("cruise-cold", "B0"), ("cruise-cold", "B1")
    cached0, cached1 = ("cruise-cached", "B0"), ("cruise-cached", "B1")
    load0, load1 = ("load", "B0"), ("load", "B1")

    def down_by(least):
        return lambda new, old: (_down(new, old), _down(new, old) >= least)

    candidates = [
        ("DoD 5: cruise-cold total CPU down (>= 30 %)",
         [(cold1, "total CPU s"), (cold0, "total CPU s")], down_by(0.30)),
        ("DoD 5: cruise-cold worker kernel CPU down (>= 50 %)",
         [(cold1, "worker kernel s"), (cold0, "worker kernel s")], down_by(0.50)),
        ("DoD 6: cruise-cached opens direct (>= 70 %)",
         [(cached1, "direct share")], lambda s: (s, s >= 0.70)),
        ("DoD 6: cruise-cached worker median working set down (>= 25 %)",
         [(cached1, "worker WS median MB"), (cached0, "worker WS median MB")], down_by(0.25)),
        ("DoD 7: load time to the last read, B1 / B0 (<= 1)",
         [(load1, "wall s"), (load0, "wall s")], lambda new, old: (new / old, new <= old)),
        ("DoD 8: cruise processes (<= 4)", [(cold1, "processes")], lambda n: (n, n <= 4)),
        ("DoD 8: cruise threads (< 150)", [(cold1, "threads")], lambda n: (n, n < 150)),
        ("DoD 8: cruise helper processes MB (< 400)", [(cold1, "helpers WS MB")],
         lambda mb: (mb, mb < 400)),
        ("DoD 9: diagnostics cost (<= 1 %)",
         [(cold1, "total CPU s"), (("cruise-cold", "diag-off"), "total CPU s")],
         lambda on, off: (on / off - 1, on / off - 1 <= 0.01)),
        ("item 5 gate: load time, brokers on demand against four (<= 5 % longer)",
         [(load1, "wall s"), (("load", "B1-4brokers"), "wall s")],
         lambda on, four: (on / four - 1, on / four - 1 <= 0.05)),
        ("item 6 gate: team rebuilds, share of worker CPU (< 1 % closes it)",
         [(cold1, "teams released"), (cold1, "worker CPU s")],
         lambda teams, cpu: (teams * compare.TEAM_REBUILD_MS / 1000.0 / max(1e-9, cpu),
                             teams * compare.TEAM_REBUILD_MS / 1000.0 / max(1e-9, cpu) < 0.01)),
    ]
    for scenario in ("load", "cruise-cold", "cruise-cached"):
        new, old = (scenario, "B1"), (scenario, "B0")
        candidates.append((f"DoD 10: {scenario} mipmap-0 bytes served exact, B1 against B0 (no lower)",
                           [(new, "mm0 exact share"), (old, "mm0 exact share")],
                           lambda a, b: (a - b, a >= b)))
        candidates.append((f"DoD 10: {scenario} near reads served a stand-in, B1 less B0 (no more)",
                           [(new, "near stand-ins"), (old, "near stand-ins")],
                           lambda a, b: (a - b, a <= b)))
    for name, inputs, rule in candidates:
        judged = _judge(summary, name, inputs, rule)
        if judged is not None:
            out.append(judged)
    return out


def report(bench: Bench, runs: list) -> int:
    kept, other = counted(bench.state(), runs)
    for rid in other:
        print(f"left out {rid}: finished with other settings than the protocol's (to run again)")
    results = []
    for rid, entry in kept:
        run = compare.load(entry["result"])
        if compare.failure(run):
            print(f"left out {rid}: {compare.failure(run)}")
            continue
        results.append(run)
    if not results:
        print("no finished runs")
        return 1
    summary = summarize(results)

    def pct(value):
        return "-" if value is None else f"{value:.0%}"

    for (scenario, label), cell in sorted(summary.items()):
        m = cell["median"]
        print(f"{scenario}/{label} ({cell['runs']} runs): total CPU {m['total CPU s']} s, worker kernel"
              f" {m['worker kernel s']} s, worker WS {m['worker WS median MB']} MB, wall {m['wall s']} s,"
              f" direct {pct(m['direct share'])}, mm0 exact {pct(m['mm0 exact share'])},"
              f" read p95 {m['read p95 ms']} ms")
    print()
    results_of_checks = checks(summary)
    for name, value, verdict in results_of_checks:
        # DoD 8 counts processes, threads and megabytes, and DoD 10 reads;
        # the rest are shares or ratios
        is_count = name.startswith("DoD 8") or "stand-in" in name
        shown = f"{value:.1%}" if isinstance(value, float) and not is_count else value
        print(f"  {verdict.upper():4s}  {name}: {shown}")
    still_open = [name for name, _, verdict in results_of_checks if verdict == "open"]
    missing = sorted({f"{r.scenario}/{r.label}" for r in runs if not r.profile}
                     - {f"{scenario}/{label}" for scenario, label in summary})
    print()
    if missing:
        print(f"No finished runs yet of {', '.join(missing)}: the checks that need them are not"
              " shown.")
    if still_open:
        print(f"{len(still_open)} checks still open: more runs (the next round) can decide them.")
    elif not missing:
        print("Every check is decided: further rounds cannot change a verdict.")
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
    parser.add_argument("--sections", type=int, default=0,
                        help="run only the next N sections that have unfinished runs (a round"
                             " is a section, about two hours; the profiled run is the last)")
    parser.add_argument("--sides", nargs="*", help="run only these sides (B1 alone if B0 cannot run)")
    parser.add_argument("--only", nargs="*", help="run only these ids")
    parser.add_argument("--stop-after", help="stop after this id")
    args = parser.parse_args(argv)
    runs = protocol()
    if args.list:
        done = {}
        if os.path.exists(os.path.join(args.bench, "state.json")):
            with open(os.path.join(args.bench, "state.json"), encoding="utf-8") as handle:
                done = json.load(handle).get("runs", {})
        for section in sorted({r.section for r in runs}):
            in_section = [r for r in runs if r.section == section]
            left = [r for r in in_section if not is_done(done.get(r.id), r)]
            print(f"section {section}: {len(in_section)} runs, about"
                  f" {sum(r.minutes for r in in_section)} min ({len(left)} left)")
            for run in in_section:
                status = done.get(run.id, {}).get("status", "")
                if status == "done" and not is_done(done.get(run.id), run):
                    status = "redo (other settings)"
                extra = ", ".join(f"{k}={v}" for (_, k), v in run.overrides.items())
                print(f"  {run.id:34s} {run.side}  ~{run.minutes:2d} min  cache {run.cache:18s}"
                      f" {'fresh' if run.fresh else 'warm '}  {extra:55s} {status}")
        return 0
    bench = Bench(args.bench, load_settings(args.bench))
    if args.smoke:
        return bench.smoke(args.side)
    if args.run:
        return bench.run_sequence(runs, only=set(args.only or []), stop_after=args.stop_after,
                                  sections=args.sections, sides=set(args.sides or []))
    return report(bench, runs)


if __name__ == "__main__":
    sys.exit(main())
