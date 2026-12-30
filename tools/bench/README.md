# Replay benchmark

The tools the performance plan ([docs/developer/performance-gap-plan.md](../../docs/developer/performance-gap-plan.md))
judges its items by. Every figure there should come from these, run on an idle PC.

| File | What it does |
|---|---|
| `replay.py` | Replays a trace of X-Plane's texture opens and reads against a mount, feeds positions through a fake X-Plane, samples every AutoOrtho process, writes one JSON per run |
| `compare.py` | Prints runs side by side and evaluates the plan's gates and definition-of-done checks against the first (baseline) run |
| `cut_trace.py` | Cuts a recorded flight's trace into a scenario: a window cut by opens, so every file opened in it is kept whole and none opened before it is half read |
| `b0.py` | The performance plan's baseline B0 and its gates: the old code against this branch, 25 runs in order with a fresh app and home each, resumable and run by section (a round, about two hours) with a `STOP` file between runs; B1 at the packaged wait policy, a run finished with other settings run again; `--list`, `--smoke`, `--run`, `--report` (medians, definition of done 5 to 10, the gates, each pass, fail or open) |
| `make_scenario.py` | Makes a synthetic trace along a straight route from a mount's texture list, until a recorded one exists |
| `fake_xplane.py` | Answers AutoOrtho's dataref (RREF) subscriptions with the trace's positions |
| `sampler.py` | Per-process CPU seconds (user, kernel), working set, private bytes, threads, read and write bytes |
| `pressure_replay.py` | [Photogrammetry experiment](../../docs/developer/photogrammetry.md). Replays hypothetical work against worker pressure traces and checks for overlap with slow DDS operations |
| `chunk_store_gate.py` | Step 3's decision gate: chunk writes and texture reads, one file per chunk against the packed store |
| `scorecard.py` | The prediction plan's scorecard from a recorded trace: ready share by level and phase, the rings, F7, miss causes; with `--log`, the in-place plan's gates W, R and M |
| `predict_sim.py` | The prediction plan's simulator: a trace's demand replayed through the prefetcher as it was, as Gate 0 proposed to patch it and as shipped, and a capacity model (Gate 0), and the line, core and zoom matrix |

## 1. Record a trace

A recorded trace is X-Plane's real reading. Start AutoOrtho with `AO_READ_TRACE`
naming the trace file; the mount worker inherits the variable and appends every
DDS open, read and release, and the aircraft position once a second:

```powershell
$env:AO_READ_TRACE = "D:\ao-traces\vagar-east.trace"; python -m autoortho
```

In `cmd.exe` write `set AO_READ_TRACE=D:\ao-traces\vagar-east.trace`, with no
spaces around `=` and no quotes: with them `cmd` sets a variable whose name
ends in a space, and nothing is traced. The trace file appears as soon as
X-Plane opens scenery, so check that it exists and grows before flying. The
variable stays set in that window: a later start from it appends to the same
file.

Fly the route, then quit. Cut the trace into the plan's three scenarios (the
first five minutes for `load`, twenty minutes of cruise for the other two)
with `cut_trace.py`, which keeps each file opened in the window whole, drops
the reads of files opened before it, and shifts `t` so the scenario starts at
0. B0's scenarios (2026-12-05) were cut from the reference flight ref1:

```powershell
python tools/bench/cut_trace.py D:\ao-traces\ref1.trace --start 0 --minutes 5 --out D:\ao-bench\b0\scenarios\load.trace
python tools/bench/cut_trace.py D:\ao-traces\ref1.trace --start 2687 --minutes 20 --out D:\ao-bench\b0\scenarios\cruise.trace
python tools/bench/cut_trace.py D:\ao-traces\ref1.trace --start 0 --minutes 2 --out D:\ao-bench\b0\scenarios\smoke.trace
```

`b0.py` runs the whole B0 protocol from a bench folder holding `b0.json` (the
python, config, scenery root, mountpoint and the two checkouts) and those
scenarios; its docstring has the order and the rules. Start with
`--smoke` (two minutes on the old code), then `--run --sections 1` for
one round (about two hours), which can be stopped and run again:
finished runs are skipped. To stop between runs, put a file named `STOP`
in the bench folder. `--report` prints the medians and the plan's checks,
each pass, fail or open; after two rounds, a third is needed only if some
are open.

Without a recording, `make_scenario.py` imitates X-Plane's reading pattern
(read_pattern.py) along a straight route; say so when quoting its results:

```powershell
python tools/bench/make_scenario.py --mountpoint "X:\Custom Scenery\z_ao_eur" --lat 62.06 --lon -7.27 --heading 90 --minutes 20 --out tools/bench/scenarios/cruise.trace
```

## 2. Run

Start AutoOrtho normally with the scenery mounted and X-Plane closed (the fake
X-Plane takes its UDP port, 49000 by default). For a cold run, clear the cache
first (Settings, Cache, Delete cache); for a warm run, replay the same trace
again.

```powershell
python tools/bench/replay.py --attach --mountpoint "X:\Custom Scenery\z_ao_eur" --trace tools/bench/scenarios/cruise.trace --scenario cruise-cold --label B0
```

The driver kills orphaned broker processes of earlier runs, refuses to start
while other processes use more than one core (`--force` overrides), and prints
the mount's log level (the shipped default, DEBUG, is what users run).

Reads that native code answered in the recorded flight have no events in the
trace, only the levels they wanted on the release. The driver puts them back
before it starts: each such open gets the reads the trace recorded for opens
of a file of the same size that wanted the same level, or 64 KB stand-ins,
right after the open. It prints how many, and the run's JSON keeps the
counts (`reads.native_put_back`). Without this, opens that were ready in the
flight read nothing in the replay and drop out of a scorecard of the replay's
trace. `--no-native-reads` replays only what was recorded, as runs up to ref1's
warm replay (2026-12-04) did. Counters come from all the rotated logs (`autoortho.log.1`
to `.5`), so a long replay is not taken for a restart.

`--launch-worker --root ... --home ...` starts a mount worker alone instead
(no brokers, no stats server): quick, but not a whole-app measurement. The
position feed needs the parent too (it runs the dataref tracker and shares the
position with workers through the stats store), so a lone worker reads in
loading-screen mode.

Run each scenario three times. Profile with py-spy during `cruise-cold`:

```powershell
py-spy record --gil --duration 600 --pid <worker pid> -o worker.svg
```

## 3. Compare

```powershell
python tools/bench/compare.py tools/bench/runs/cruise-cold-B0-*.json tools/bench/runs/cruise-cold-new-*.json
```

The first file is the baseline. The output includes:

* step 0: two runs of one scenario within 5 % of each other's total CPU;
* step 2: diagnostics on against off (label the runs `diag-on` and `diag-off`);
* step 6: `native_teams_released` x 0.65 ms against 1 % of the worker's CPU;
* definition of done 5 to 8 for the scenario of the last run.

Counters come from the `STATS:` lines of the AutoOrtho log (`--log`, the
default log of the current user).

## 4. Score a flight, and replay its demand

The prediction plan's P0 reads a recorded flight in two ways, in seconds,
without a mount (docs/developer/prediction-plan.md, "P0 in detail"):

```powershell
python tools/bench/scorecard.py D:\ao-traces\mx-a.trace --report <session report.json> --log <autoortho.log>
python tools/bench/predict_sim.py D:\ao-traces\mx-a.trace --line 36 --cores 8
python tools/bench/predict_sim.py D:\ao-traces\mx-a.trace --matrix
```

`scorecard.py` prints the ready share by level for loading and flight and
for each segment of the flight (ground, departure, climb, cruise, descent,
low, slow: one flight that takes off, cruises, flies low and lands answers
for each), the rings where X-Plane first asked for each level (over the
ground and in 3-D), the ring constant under both F7 rules and the verdict,
and the miss causes from the report. `--log` adds gates W, R and M from the
STATS counters of the log's last session, read across the rotated files
beside it (`autoortho.log.1` to `.5`); `--json` writes it all. Copy the
logs and the session report next to the trace before AutoOrtho starts
again: a new session rotates the old one out.

`predict_sim.py` replays what X-Plane asked for (each texture's levels and
when) through a model of the prefetcher before the patches (`current`), of
Gate 0's patched one (`patched`: F1, F2, F4, F8) and of the one in the code
(`shipped`: it calls `prefetch_corridor.py` with the packaged constants),
with the rings the trace measured, and prints the ready
share (also by segment), miss causes, waits, leads and waste of each. `--matrix` runs 5, 20
and 100 Mbit/s against 4, 8 and 16 cores and zoom shifts -1, 0 and +1.
Give it the flight's own chunk size with `--chunk-kb` (bytes downloaded over
chunks downloaded in its session report: 16 to 20 KB on the reference
flights; the default of 9 KB came from the first two).

Both need traces recorded since 2026-12-02 for a full answer: older ones
have no level for opens that native reads served (the release's
`levels`), no file sizes on open and no `.ter` opens. The simulator's
other limits are in its docstring.

## 5. Against OrthoStudio XP Live

A replay cannot compare the two (OrthoStudio has no virtual disk to replay
reads against). Use OrthoStudio's own flight tooling, which flies X-Plane along
a route with either program: `tools/live/flights/fly.py` with its test-pilot
plugin and `sampler_windows.py` in the OrthoStudio checkout.
