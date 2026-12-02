# Roadmap: the open performance work in one sequence

Date: 2026-11-29. Updated 2026-12-01: step 1 flown, step 1b added, and
the cross-plan points an outside review found (gate W, T5's need of T2,
P0 carrying the performance plan's baseline, Linux and macOS as beta).

This file holds the order and the state of the work, nothing else. Each
plan keeps its own evidence, design, gates and "done when". When a stage
changes state, change it here and in its plan's status line.

## The plans

| Plan | The question it answers | State |
|---|---|---|
| [resource-usage-plan.md](resource-usage-plan.md) | Where RAM and CPU go by design | implemented |
| [performance-gap-plan.md](performance-gap-plan.md) | The gap to OrthoStudio XP Live | implemented in code; its baseline and definition of done are not measured (steps 2 and 11 below) |
| [hybrid-read-path-plan.md](hybrid-read-path-plan.md) | What a ready texture costs to serve | closed 2026-11-25 |
| [ready-share-plan.md](ready-share-plan.md) | Is what was built still there next time | flown 2026-12-01: K1, K3, K5 and the budget pass, K4 just over; K2 and K6 wait on R14 (step 1b) |
| [prediction-plan.md](prediction-plan.md) | What is built ahead, and when | proposal, not started |
| [in-place-texture-plan.md](in-place-texture-plan.md) | How a texture is stored and served | proposal, not started |

## The sequence

Stage letters: K ready share, P prediction, T in-place texture.

| Step | What | Stages | Size | Decides | Needs | State |
|---|---|---|---|---|---|---|
| 1 | Fly the central Mexico route twice with a read trace, read the traces | K1 to K6 | 2 flights | K2 and K6 closed or built; native reads on by default (K5); the cache budget | nothing | **done 2026-12-01**: K1, K3, K5, budget pass; K4 6.0 % (target 5 %); K2, K6 open (R14). The cache store race found by the review fixed |
| 1b | Find and remove the wait of native opens and releases (R14); native reads on by default on Windows; the trace counts native reads per handle and records `.ter` and `.dsf` opens; the replay fails on read errors and reads counters per run | K2, K5, K6, R15 | S to M | K2 and K6: a small fix, K2's native answer, or S5 | step 1 | not started |
| 2 | Measure: trace fields, simulator, scorecard, reference traces; memory, writes and live reads by kind; the performance plan's B0 and its gates | P0 (the in-place plan's T0 and the performance plan's B0 are part of it) | M | Gate 0 (patch the prefetcher or build the planner); gates W, R, M (how much of the in-place plan is built); the performance plan's open gates | step 1b | not started |
| 3 | True track, vertical speed, turn rate; the ring model saved per screen | P1 | S | path error under 5 degrees | nothing; may overlap step 2 | not started |
| 4 | The texture file's format and its writer, not wired in; beside it, the planner in shadow with the texture table | T1, P2 | M, L | state block at the end of the file or a sidecar; Gate A | gate W for T1; Gate 0 and step 3 for P2 | not started |
| 5 | The cache stores through the one writer | T2 | L | | T1 | not started |
| 6 | Background jobs build coarse levels as files | P3 | M | gate W read again on P3's writes, if it was closed | step 5 if gate W is open; otherwise first, on today's storage | not started |
| 7 | Native reads follow the file's live state | T3 | M | | T2, K5 closed, gate R | not started |
| 8 | The planner on; then the load-level floor, with the texture table as the cache's index and level-0 eviction | P4, then P5 and T5 | L, S, M | Gate B | P2, P3; T2 for T5 | not started |
| 9 | Tiles and the background builder build into the file | T4 | L | gate M, read again after step 8 | T3, step 8 done | not started |
| 10 | Governor, start and route, yielding | P6, P7, P8 | M, M, S | | P4 | not started |
| 11 | Retire the old writers; wait or open in C if its gate opened; Linux and macOS (beta: recorded, not gating); comparison flights against OrthoStudio XP | T7, T6, P9, S4 of the hybrid plan | S | the performance plan's definition of done | everything above | not started |

## Rules of the order

- **Nothing landed before step 1.** The flights tested the checkout as
  built (with `develop` merged for the prefetch admission fix).
- **Measure before building.** Step 2 can cut whole steps (below).
- **Storage before the stage that multiplies writes** (5 before 6) when
  gate W says the writes cost: the planner writes many levels, and today
  each one rewrites and syncs a JSON sidecar. If gate W is closed, P3
  goes first on today's storage and counts its own writes.
- **Windows decides.** Linux and macOS are beta for these plans (decision
  of 2026-11-26): their tests run and their numbers are recorded, and no
  stage waits on them.
- **One branch at a time on the cache and on the tile from step 5 on.**
  P4 and T4 change the same parts of `getortho.py` and never overlap.
- **The riskiest stage last of its plan** (T4), after the planner has
  changed how much is built through tiles.

## What can fall away

- **Gate 0 passes** (the patched prefetcher is enough): P2 and P4 are
  skipped; the texture table is then built by T5 alone, if the in-place
  plan still needs it.
- **Gate W stays closed on today's flights and on P3's:** T1 to T7 are
  not built. (Until 2026-12-01 gate W opened whenever P3 was planned,
  and P3 is always planned, so it could never close.)
- **Gate R closes:** T3 is built only if gate M is open, because T4
  needs it.
- **Gate M closes:** T4 is not built.

## Specified once

Two pieces of work appear in more than one plan. Each has one home; the
other plans point to it.

| Piece | Home | Used by |
|---|---|---|
| The texture table (one row per texture: what is ready, what X-Plane holds) | prediction plan, design part 1 | P2's planner, the cheap open (hybrid N3), the native open if a flight reopens it (K2, K6), the in-place plan's index and eviction (T5) |
| The measurement stage (one replay harness, one scorecard, one "done when") | prediction plan, "P0 in detail" | Gate 0 and Gate A of the prediction plan; gates W, R, M of the in-place plan; the performance plan's baseline B0 and its gates |

## Next action

Step 1b, first item: find the wait of a native open and release (ready
share plan, R14). In order: a replay of `D:\ao-traces\mx-b.trace` warm
with building beside it; `py-spy --idle --threads` on the worker during
a burst of opens; one short flight with `AO_SWITCH_INTERVAL_MS=1` only if
those do not settle it. Then the rest of step 1b, then step 2.
