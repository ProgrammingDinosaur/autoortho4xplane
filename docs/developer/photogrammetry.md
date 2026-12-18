# Photogrammetry

**Status, 2026-12-18.** Phase 0 awaits the accepted R12d flight results.
Phase 0a has an opt-in worker recorder and an offline replay tool. Matched
runs and macOS checks are pending. This work is separate from 3.6.0 validation.

## First question

Can a small amount of 3D work start without delaying a texture that X-Plane
needs? Measure the periods when imagery needs the network, CPU and disk
before choosing any mesh budgets. Keep the imagery wait policy, governor,
prefetch, recovery, image store and DDS files under their existing owners.

The starting revision is `121b18ca` on `develop`. It includes R12d and
`df3ec5ed`. Coarse and live rescue responses must decode at 256 × 256 before
the primary is cancelled. Both ordinary exact rows and timeout repairs pass
their granted thread limit to the native builder. The Windows DLL in this
checkout and both short-run controls has SHA-256
`982d2e5081c7d1dc649119daca0e4211e9c8233a1ba81c5ecd6e1481baa16eb9`.
Record the actual revision, native hashes, effective settings and evidence
when the full-flight control is accepted.

## What runs today

With `AO_PHOTOGRAMMETRY_TRACE` unset the mount worker skips the diagnostic
import. There is no new service, timer, cache walk, mesh request, SDK call or
settings change. The feature has no user-facing switch yet.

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
sub-interval changes. This code has no dispatch path.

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

## Checks on 2026-12-18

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

## Validation and next steps

1. **Freeze the imagery baseline.** Confirm the R12d controls, native
   artifact, `balanced` waits, zoom, memory and storage limits, logging,
   broker mode, warm and prediction switches. Preserve cold and warm results
   separately. Keep the baseline independent of this branch.
2. **Compare observer off and on.** On an idle machine use adjacent runs
   with the same mount layout, imagery occupancy and effective settings.
   Compare smoke first, then all 9,098 `ref1load` reads, especially seconds
   115–135. Include short native bursts, alternate refusal and completion,
   delayed probes, deferred repairs, parked startup, turns and approach.
   Inspect read counts, lengths and fidelity as well as tail waits, lag,
   CPU time, memory peaks, I/O and provider bytes. Investigate every
   suspected false clear. Require stable imagery and measured observer cost
   on Windows, Linux and macOS before relying on the signals.
3. **Prove plugin safety.** Use synthetic prebuilt OBJ8/DDS files and a
   fake worker. Exercise 200 objects, delayed callbacks, failure, relocation,
   restart and shutdown on all three platforms. Preserve the active scene
   while replacements load.
4. **Prove offline conversion and budgets.** Use local, rights-cleared
   fixtures first. Check terrain alignment, airport protection, seams,
   texture quality and fallback between detail levels 16 and 18. Before
   dispatch, add one parent coordinator, explicit reservations and expiry,
   fresh broker and memory evidence, camera generations and a final local
   recheck. Charge running work until completion. Test contention with
   synthetic loads before combined flights.

Live providers and Bing 3D are outside this milestone. Existing satellite
imagery sources continue to work independently.
