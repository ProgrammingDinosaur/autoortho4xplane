# Photogrammetry

**Windows status, 18 December 2026.** The implementation on
`feature/photogrammetry` is ready for its first manual X-Plane 12 flight.
The Windows test build uses application commit `c6938670`. Start with the
[flight guide](../photogrammetry-windows.md). The R12d flight result,
matched imagery replays and simulator performance remain open. This feature
is separate from the 3.6.0 validation. Linux and macOS are deferred.

## What this build does

The feature is opt-in on Windows x64. It uses the keyless Google Earth
Rocktree protocol observed in XPME 4.9.2. The adapter and converter are
implemented here. No XPME component, Google API key, Google account, Bing
3D data or MSFS installation is required. The existing 2D provider setting
is independent. The source is undocumented. A successful request provides
technical evidence only. Check [Google Earth's additional terms](https://www.google.com/help/terms_maps-earth/)
and establish the permissions for in-app use, processing, retention and
attribution before a public release. Do not distribute source responses or
converted scenery with the build.

| Phase | Windows implementation | Evidence still needed |
| --- | --- | --- |
| 0 | Based on merged R12d at `121b18ca`. The test build recompiles the imagery DLL and crash collector from the same source revision as the app. | Accepted R12d result and the native hashes from that run |
| 0a | Optional pressure recorder and offline replay. Live use has extra safeguards below. | Matched off/on cost with real startup and approach traffic |
| 1 | XPLM host for X-Plane 12, SDK shim, camera and terrain probes, atomic snapshots, expiration, failure handling and replacement | Rendering, plugin reloads, camera continuity and actual callback cost in X-Plane |
| 2 | Spherical source to WGS84 local conversion, clipped levels 16 and 18, OBJ8 and full BC1 mip chains | Checkpoints, shorelines, vertical residuals and custom airport packs |
| 3a | Separate worker, one supervisor across all mounts, resource vetoes, expiring network credits, graphics and disk bounds | Imagery tails under real simultaneous demand |
| 3b | Single converter, one async object load, selective near atlases, pressure recovery and timing counters | Paired flights and comparison with alternative conversion and upload rates |
| 4 | Keyless live source, limited single-cell test, offline transport fault tests, visible source credit and session workspace | Provider permission, reliable live coverage and attribution review |
| 5 | Default-off controls, plugin install/update/remove, health display, Windows packaging and a first-flight checklist | Real flight acceptance and release decision |

### How work is shared

* The parent owns one mesh process, even with separate mount workers.
  Each mount publishes a sequence, generation, monotonic time and pressure
  readings. The parent requires every worker and independently checks
  network, CPU and disk quiet periods. An idle, unopened region with no
  startup work can clear the startup flag only while the camera is live.
  An active mount, a direct fallback or unknown stage keeps its own veto.
  The recorder retains the conservative raw observations.
* A mesh transfer never enters the imagery request queue. Each active
  broker must have spare capacity. Credits come from the same byte limiter,
  leave a reserve for imagery, expire after 400 ms and are not reissued
  after a lost datagram. No credits during a broker drain, route change,
  backlog or direct downloader mode. One HTTP stream, an extra 16 Mbit/s
  limit and 16 KiB application reads bound the first implementation.
  Socket buffers, TLS and protocol overhead are outside the payload counter.
  Redirects, 401, 403, 429 and 451 stop network requests for that worker.
  Transient failures use backoff and a provider-wide pause. A repeated
  invalid payload is parked. Ten distinct invalid responses in five minutes
  stop the source. Previously validated models can still be used.
* The worker runs below normal priority. It limits nested library threads
  to one. Memory checks include the parent, mounts, broker processes,
  actual worker and launchers. An additional 384 MiB must be available
  before starting a conversion. Memory and CPU pressure can stop new
  stages. Costly disk verification runs on the converter thread.
  Auto, Advise and Off maintain the same hard guards. Flights with a mesh
  supervisor have a separate learned tuning key.
* The 3D estimate includes compressed textures and the larger of the
  object file and a triangle-based geometry estimate. The plugin charges
  both revisions during a swap. The parent subtracts existing held
  satellite estimates from 95% of the imagery graphics budget, and also
  caps model use at one eighth of that budget. Missing gauges restrict the
  allowance. The figures do not measure actual GPU residency.
* The planner uses the camera's footprint, altitude and motion, with
  aircraft approach protection. Screen size selects 512, 1,024 or 2,048 px
  textures. Active objects survive failed upgrades. Under pressure, new
  work first uses cheaper variants and then a shorter far radius. A
  higher-quality trial waits 30 s. Frame regression delays the next trial.
  One converter and one load remain deliberate Windows test limits until
  real frame headroom is known.

### Simulator safety and files

The companion plugin lives at
`Resources/plugins/AutoOrthoPhoto/win_x64/AutoOrthoPhoto.xpl`. The
installer verifies ownership, the binary and its checksum before replacing
or removing it. It refuses linked directories and foreign contents.
Existing scenery packs and other plugins remain in place. Existing
buildings can overlap the mesh. There is no exclusion pack.

The protocol uses a loopback socket, a random token per worker and
monotonic camera and scenery generations. The helper thread reads
`endpoint.bin` and `catalog.bin` and writes `state.bin` under
`Output/AutoOrthoPhoto`. A PID check rejects dead endpoints. Catalog and
state rows have fixed lengths and a CRC. Only X-Plane callbacks call XPLM.
Terrain comes from a 15 × 15 grid of valid hits including the sector edges,
spread across frames. The parser follows enabled airport packs in order,
protects boundaries, holes, strips, blast pads and heliports and rejects
crossing triangles. It checks the entire triangle footprint against a
conservative sampled water mask. Thin channels can escape that grid.
Uncertain fits are suppressed. A changed airport or shoreline mask can
withdraw an already displayed object during scenery reload.

New revisions use immutable paths under `tiles/pg-<digest>/`. One
exclusive writer stages the OBJ8, DDS and manifest on the output volume.
The session ceiling defaults to 8 GiB, independent of the satellite
allocation, with at least 2 GiB free required. At 95% the worker trims
unused revisions toward 80%. It does not delete a queued, catalogued,
pending or active revision. Telemetry loss alone never releases a pin.
After a confirmed clear, shutdown removes unused models. On interruption
the next complete plugin snapshot reconciles outstanding references.
The airport index is local metadata and persists between sessions. There
is no persistent provider packet store or cross-flight scenery library.

The new model is positioned before the previous instance is destroyed.
Failed loads retain the old instance and use bounded retries. The plugin
shows a Google Earth credit while source models are visible. The status
panel and the AutoOrtho log include wait reasons, source bytes, queue
and conversion timings, placement counts, failures, graphics estimates,
first observed placement, and frame and plugin-loop timing distributions.
Frame percentiles are cumulative upper bin edges for valid, unpaused
camera intervals, at 1 ms resolution capped at 255 ms. Flight-loop bins
use 5 µs increments capped at 1,275 µs. These exclude work done elsewhere
by X-Plane and its renderer. Frames with a model only indicate that at
least one instance was active. They do not establish visible-area quality.

## R12d starting point and pressure recorder

Can a small amount of 3D work start without delaying a texture that X-Plane
needs? Measure the periods when imagery needs the network, CPU and disk
before choosing any mesh budgets. Keep the imagery wait policy, governor,
prefetch, recovery, image store and DDS files under their existing owners.

The starting revision is `121b18ca` on `develop`. It includes R12d and
`df3ec5ed`. Coarse and live rescue responses must decode at 256 × 256 before
the primary is cancelled. Both ordinary exact rows and timeout repairs pass
their granted thread limit to the native builder. The Windows DLL used for both earlier
short-run controls had SHA-256
`982d2e5081c7d1dc649119daca0e4211e9c8233a1ba81c5ecd6e1481baa16eb9`.
Record the actual revision, native hashes, effective settings and evidence
when the full-flight control is accepted.

### Using the recorder without 3D dispatch

With photogrammetry off and `AO_PHOTOGRAMMETRY_TRACE` unset, the mount
worker skips the diagnostic import. No mesh supervisor or converter starts.

For a diagnostic run each mount process writes one bounded JSONL file. A
shared worker counts once. Sampling runs on a daemon thread at a target of
4 Hz for at most 64,000 samples. Samples contain monotonic times, a sequence,
a local scenery generation and numeric gauges. No tile IDs, coordinates,
URLs, credentials or image bytes enter this trace. The recorder never asks
for broker statistics, drives the flight tracker, opens the lazy getter or
resets the normal native peak. A write error stops the recorder. Unmount
waits at most half a second for it.

| Signal | Resources deferred |
|---|---|
| No valid flight data, expected first focus, unfinished warm work, imminent early rows, RAM brake or shutdown | Network, CPU and disk |
| Unknown download stage, live queue, deferred or outstanding requests, alternates, clustered timeouts and imminent or active probes | Network |
| Live build pressure, waiting live admissions, queued or running exact rows and deferred repairs | CPU and disk |
| Native thread reservations and waiters | CPU |
| Pending partial row writes, active writer or disk brake | Disk |

A parked aircraft may still be in the starting phase. Once a valid focus is
planned and real warm work drains, the parked flag and retained tiles alone
do not hold the observer closed. A five-minute hold on a missing image
does not occupy a resource. A probe due within one second does. Short
native reservations, eligible alternates, probe starts and exact rows
survive until the next sample, even if they finish in the meantime.

The analyzer proposes one hypothetical request per resource every 250 ms.
It combines every expected worker and uses only samples available by the
request time. Each resource needs two seconds of continuous quiet. A missing
worker or a sample older than one second blocks new proposals. A dropped
sequence or changed generation restarts the quiet period. Mixed sessions,
extra worker lifetimes and out-of-order samples invalidate the comparison.

**A proposal is only an absence of observed imagery pressure.** The model
has no view of guaranteed broker capacity, available frame time or how much
memory a real mesh stage would need. Some gauges are snapshots and can miss
sub-interval changes. The offline analyzer never dispatches work.

## Collect and review a diagnostic run

Use an isolated bench home and cache. Leave the control run uninstrumented.
For a separate run set `AO_PHOTOGRAMMETRY_TRACE` to an **existing, empty,
absolute directory** in the bench environment before starting AutoOrtho.
Use a new directory for every session. Run the [normal harness](../../tools/bench/README.md)
with the same setting. It records the monotonic start and root PID in the
replay JSON so actual operation times can be matched across processes.
Keep the JSON beside its `.ops.csv.gz` file. End the session before analyzing.

From the checkout root, with the repository Python environment active, use
the capture directory alone or include a matching replay.

```shell
python -m tools.bench.pressure_replay CAPTURE_DIR
python -m tools.bench.pressure_replay CAPTURE_DIR --replay RUN.json --csv decisions.csv
```

The CSV shows elapsed wall seconds, reasons for each resource or `propose`,
and the number of slow DDS opens or reads in progress. With a replay,
elapsed time starts at the first replay event. Without one it starts when
the first sample becomes available. The default `--slow-ms 50` selects
operations for inspection. It is a diagnostic threshold. Review
`proposed_during_slow_dds` and `blocked_on_next_tick_by` alongside the raw
timestamps. An overlap identifies a possible conflict. Only a matched
experiment can establish a performance effect. Several reasons can apply
to one tick. A standalone worker terminated by the Windows harness may lack
a clean footer. In that case analysis requires a matching replay covered
through its end.

## Earlier recorder checks on 2026-12-18

Windows on Python 3.14.7 and Ubuntu under WSL on Python 3.14.10 each
passed 536 tests in 21 separate suites, including 43 new tests. A simulated
filesystem exercise ran two worker processes serving three mounts. Each
process wrote one trace and exited cleanly. The analyzer caught a native
reservation completed between samples on both systems.

A separate timing check used saved operation files from smoke, full
loading and a flight segment. With synthetic observations, all 1,669
quarter-second checks agreed with a direct count of concurrent slow DDS
operations. The historical files establish operation times only. They
contain no measurements of the new observer.

On Windows, 500 back-to-back idle samples including JSON encoding, a
buffered write and a flush every fourth sample took a median 17.8 µs
and p95 28.6 µs each. This excludes normal thread wakeups, contention
and the cost of the event hooks under load. The paired runs below remain
necessary.

## Windows validation of application c6938670

A packaged AutoOrtho mounted a real WinFsp drive. A local SDK test host
loaded the actual companion plugin. It supplied a stationary camera over
Midtown Manhattan (40.7484, -73.9857), synthetic frame intervals of 1/60 s
and the installed default Global Scenery height raster. The airport
database and raster were read-only. No simulator was running.

The first of two bounded live runs requested **one cell** from Google Earth. It received
5,483,261 payload bytes in 52 requests. The first active snapshot arrived
**7.251 s after the first valid camera sample**. There were two placements,
one replacement and no load failures, terrain misses, provider denials or
worker restarts. Release at shutdown left no host objects or instances.

| Source level | Triangles | Atlas | Transfer | Conversion | Raw → fitted p95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 16 | 8,561 | 512 px | 0.913 s | 0.080 s | 3.72 → 2.27 m |
| 18 | 162,560 | 2,048 px | 7.312 s | 0.513 s | 3.04 → 1.66 m |

The coarse fit exceeds the 2 m target. This estimate uses groups of likely
ground points. It cannot certify alignment against the loaded mesh or
surveyed landmarks. Measure both levels during the flight. A single cell
also cannot establish sustained throughput, city coverage or frame cost.

Four diagnostic snapshots from that run showed up to 114.3 MiB of worker working set,
21 MiB estimated model graphics memory and 27.32 MiB of managed disk use.
The longest recorded planning pass took 1.055 ms. Shorter resource peaks
may have been missed. The host's frame intervals are synthetic.

A second live run with the optional pressure trace off reopened the full
satellite DDS while the coarse model was active. The first active report
came at 9.858 s. The worker reported recovery and chose a 1,024 px atlas
for the same 162,560-triangle replacement. It spent 8.442 s transferring
and 0.410 s converting the detailed model. The two fitted residuals were
unchanged. The run used 53 requests and 5,499,645 payload bytes. No load
failures, terrain misses or worker restarts were recorded. Different
request timing precludes attributing the change to the recorder.

| Check | Observed result |
| --- | --- |
| Packaged control and live run | The first 65,664 bytes of one mounted imagery DDS matched exactly. SHA-256 `1f0722dee11c02bbab0b3503f98f3efe06aeae79fa557d11e022f07ac672b3e2`. Input was a generated local GO2 pyramid. No mesh loads or terrain probes with the feature off. |
| Whole satellite DDS | All 13 mip levels, 11,184,952 bytes with header, matched with 3D off, a synthetic model active and a live Google model active. SHA-256 `b106829562fd610ae34ef434cc76ba308a74dfeefe181f1c098729f9ec10eb3b`. Each run used its own scratch profile and generated input. This checks data integrity on one tile. |
| Plugin imports | The installed Windows `XPLM_64.dll` exports all 26 required SDK functions. The plugin exports the five X-Plane entry points. Runtime loading still needs the flight. |
| Mounted shutdown | Both controls exited with code 0. The existing supervisor logged its mount-exited warning after the harness deliberately sent the stop signal in both cases. |
| Multiple regions | Two mounted regions using one shared worker and then separate workers both allowed synthetic placements. |
| Native plugin | 200 initial placements and 200 replacements under the SDK host. No pending objects, SDK errors or remaining handles after shutdown. On that run the host measured 0.035 ms p95 and 0.085 ms p99 per callback. |
| Lifecycle | A forced worker crash retained all three instances. A changed airport boundary withdrew unsafe scenery. Hide, re-enable and confirmed release followed by simulator exit were exercised. |
| Missing camera | 60 s without samples preserved all three objects and file timestamps. Worker CPU averaged 0.39% of one core. |
| Airport data | Default index of 38,886 airports took 2.837 s cold and 0.038 s warm in a separate check. Masks sampled at KJFK, MMMX, KSFO, EGLL, RJTT and YSSY. |
| Packaged settings | The configuration window opened in an isolated profile. The plugin install, update and removal tests used scratch simulator trees. |

All 120 tests passed across nine Windows photogrammetry suites. They cover
admission, recorder, replay,
planning, geometry, network faults, storage, native plugin and worker.
The synthetic host checks the acknowledged manifest for every final
level-18 instance. A coarse offer can be replaced before its first load,
so the shutdown test reconciles the actual loads, placements and releases.
That test also passed three consecutive standalone repeats.

Separate regression checks passed on 361 imagery tests covering live
admission, exact and partial rows, startup, idle warming, native limits,
timeouts and download stages, plus targeted broker, budgeting, settings
and UI suites. In `test_mount_worker_supervisor.py`, 20 passed and four
failures matched the existing local baseline by name. The failures were
`test_mount_worker_command_and_env_non_frozen`,
`test_posix_stop_retains_worker_stuck_after_sigkill`,
`test_posix_worker_fault_is_collected_before_handle_cleanup` and
`test_provider_probe_failure_does_not_fail_healthy_mounts`. This was a
targeted validation run. Full matched replays remain outstanding.

| Windows artifact | SHA-256 |
| --- | --- |
| `autoortho.exe` | `55715f7636e90c1a2192f857ceb425a66236ee0f7c6197379d547b03df9f0a31` |
| `AutoOrthoPhoto.xpl` | `7b4a98f64ef4b6ddb28f57e043c1a0b569210c54433b4b8256c2554a0df05255` |
| `aopipeline.dll` | `adcf84cc126f78afa3db40ee2b093e29272ed9efaf1a084324860e379cc2f755` |

## Reproduce the Windows checks

Build from a committed checkout into a new empty location. Use the
project's Python 3.14 dependencies and PyInstaller. Keep the Python
environment's DLL directory on PATH. The Windows workflow fetches
[X-Plane's SDK](https://github.com/X-Plane/xpsdk/tree/ed88aed734106466436ba9efd9a87332fbd9808e)
at `ed88aed734106466436ba9efd9a87332fbd9808e` (4.4.0-r2). Have a matching
local checkout for the build. Only the XPLM import library is linked.
The private fake SDK DLL must be absent from every distributable.

Run this from the repository root, replacing paths with the local build
locations. Use a scratch profile for every test. The build script archives
Git before switching the profile. Run Git commits from a normal shell.

```powershell
$build = 'D:\ao-work\photo-run'
$python = 'D:\ao-work\env\Scripts\python.exe'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools/photogrammetry/build_windows.ps1 -Destination $build -Python $python -Sdk 'D:\ao-work\xpsdk' -Compiler 'C:\Programs\msys2\mingw64\bin\gcc.exe'
$env:USERPROFILE = $env:HOME = "$build\profile"
$env:QT_QPA_PLATFORM = 'offscreen'
$env:AO_TEST_PHOTO_PLUGIN = "$build\source\build\photogrammetry\AutoOrthoPhoto.xpl"
$env:AO_TEST_PHOTO_STRESS = '1'
$app = "$build\dist\autoortho\autoortho.exe"
foreach ($test in (Get-ChildItem autoortho/tests/test_photogrammetry_*.py)) {
    & $python -m pytest -q -p no:cacheprovider $test.FullName
    if ($LASTEXITCODE -ne 0) { throw "Failed $test" }
}
& $python -m tools.photogrammetry.check_host --packaged $app
& $python -m tools.photogrammetry.check_mount $app $env:AO_TEST_PHOTO_PLUGIN --whole-dds --parked --off
& $python -m tools.photogrammetry.check_mount $app $env:AO_TEST_PHOTO_PLUGIN --whole-dds --parked
```

The mount checks require an existing WinFsp driver. They create isolated
profiles and a small generated local satellite pyramid. Compare the whole
DDS digest between runs. Use `--imagery` in place of `--whole-dds` to
read just the prefix and record the optional pressure trace in the
enabled run. To test two regions,
use a source checkout with a `python.exe` that has the runtime dependencies.
Pass that interpreter in place of the packaged app and add `--layout shared`
or `--layout separate`. The source harness replaces the unrelated geolocation
diagnostic with a check that both mounts are inside its scratch directory.

Only for an approved live check, add `--live-database XPLANE_ROOT` to the
enabled single-mount command. This requests one Manhattan cell and uses
the installed default airports and elevation raster read-only. It does
not open the user's mounts. The raster is a test surrogate. Only XPLM
can measure the actual loaded terrain. This check is outside CI.

The worker writes aggregate diagnostics to the ordinary AutoOrtho log.
To summarize one or more logs, give rotations oldest first. This reads
only local files and reports each child lifetime separately.

```powershell
& $python -m tools.photogrammetry.flight_report 'older.log' 'latest.log'
```

## Flight acceptance remains open

1. Freeze the accepted R12d result, effective limits, wait policy, native
   hashes, imagery settings, camera path, weather, hardware and monitor
   refresh. Keep cold and warm results separate.
2. On an idle PC, compare adjacent controls in the same conditions. Use
   smoke before the longer ref1load, ref1 and heli1 traces. Investigate
   every false clear or imagery regression before moving to the next test.
   Require no new read failures or missed recovery and a matched increase
   of at most 5% in p95 read time and 10% in p99.
3. Start with the [Windows flight guide](../photogrammetry-windows.md).
   Repeat the same five-minute track in each configuration at least three
   times. Compare baseline, installed but off, and Medium. Measure p95 and
   p99 frame times and average FPS, including startup. Target a maximum
   10% FPS loss, 10% p95 and 15% p99 frame-time increases, with no new
   mesh-attributable frames over 100 ms. These are test gates.
4. Inspect coastal, steep and high-altitude terrain, a custom mesh and
   a coverage edge. Check five airports with default and custom boundaries.
   Require no protected-area intrusion and investigate every discontinuity.
   Target 2 m horizontal and 2 m p95 vertical error at surveyed sites. The
   fit metric in the log uses candidate ground observations and cannot
   establish either of those independently.
5. Measure time to first correctly positioned detail (target 20 s), old/new
   graphics overlap, queue age, memory peaks, a one-hour soak, ten-minute
   stationary and paused behavior, and repeat visits. Confirm no recurring
   idle catalog writes or unnecessary downloads. Keep full-flight results,
   platform work and distribution approval separate from this local build.
