# Roadmap: the open performance work in one sequence

Date: 2026-11-29. Updated 2026-12-01: step 1 flown, step 1b added, and
the cross-plan points an outside review found (gate W, T5's need of T2,
P0 carrying the performance plan's baseline, Linux and macOS as beta).
Updated 2026-12-02: R14 found (a queue for the interpreter lock), K6
decided, step 1c added for the native open; step 1b done. Updated
2026-12-05: the reference flight (ref1) flown and replayed warm twice;
K4 reopened by what the replays showed (R17) and fixed, step 2a added
for its replay; gates W, R and M read on ref1. Step 2a done the same day:
K4 closed, 100 % ready in flight warm. Gate 0 passes on ref1, final after
the helicopter hop.

This file holds the order and the state of the work, nothing else. Each
plan keeps its own evidence, design, gates and "done when". When a stage
changes state, change it here and in its plan's status line.

## The plans

| Plan | The question it answers | State |
|---|---|---|
| [resource-usage-plan.md](resource-usage-plan.md) | Where RAM and CPU go by design | implemented |
| [performance-gap-plan.md](performance-gap-plan.md) | The gap to OrthoStudio XP Live | implemented in code; its baseline and definition of done are not measured (steps 2 and 11 below); B0's protocol set up 2026-12-05, not run |
| [hybrid-read-path-plan.md](hybrid-read-path-plan.md) | What a ready texture costs to serve | closed 2026-11-25 |
| [ready-share-plan.md](ready-share-plan.md) | Is what was built still there next time | flown 2026-12-01: K1, K3, K5 and the budget pass; R14 found 2026-12-02 and K6 decided: the native open is built (step 1c), K2 closes on its flight; step 1b done 2026-12-02. K4 reopened 2026-12-04 on ref1's warm replays (R17: the open refused partial entries that held the level read), fixed, and closed 2026-12-05 in step 2a |
| [prediction-plan.md](prediction-plan.md) | What is built ahead, and when | proposal; P0's tools built 2026-12-02; ref1 flown 2026-12-04: ready in flight 10 % cold, 100 % warm (2026-12-05); Gate 0 passes on ref1 and flight A (patched prefetcher 97.6 % cold at this PC's line), final after the helicopter hop |
| [in-place-texture-plan.md](in-place-texture-plan.md) | How a texture is stored and served | proposal, not started; gates read on ref1 (one route, provisional): W open, R closed, M open; W and M on the cold flight only |

## The sequence

Stage letters: K ready share, P prediction, T in-place texture.

| Step | What | Stages | Size | Decides | Needs | State |
|---|---|---|---|---|---|---|
| 1 | Fly the central Mexico route twice with a read trace, read the traces | K1 to K6 | 2 flights | K2 and K6 closed or built; native reads on by default (K5); the cache budget | nothing | **done 2026-12-01**: K1, K3, K5, budget pass; K4 6.0 % (target 5 %); K2, K6 open (R14). The cache store race found by the review fixed |
| 1b | Find the wait of native opens and releases (R14); native reads on by default on Windows; the trace counts native reads per handle, records `.ter` and `.dsf` opens and costs less (R16); the replay fails on read errors and reads counters per run | K5, K6, R15, R16 | S | | step 1 | done 2026-12-02. R14: a queue for the interpreter lock, which no Python change removes; K6 decided. Native reads on by default on Windows; trace, replay and sampler fixed. CI rebuilt the native libraries (aofast 1.2.0) |
| 1c | The native open: `aofast.c` answers a ready texture's `getattr`, `open` and `release`; the first read calls Python once. Design first | K2, S5 of the hybrid plan | M to L | K2 closed on one flight | step 1b; its table of ready textures is the first piece of the texture table; may overlap step 2 | not started |
| 2 | Measure: trace fields, simulator, scorecard, reference traces; memory, writes and live reads by kind; the performance plan's B0 and its gates | P0 (the in-place plan's T0 and the performance plan's B0 are part of it) | M | Gate 0 (patch the prefetcher or build the planner); gates W, R, M (how much of the in-place plan is built); the performance plan's open gates | step 1b | tools built 2026-12-02 (trace fields, scorecard, simulator, counters). Read from the 2026-12-01 flights: rings measured over the ground, F7 holds, Gate 0 passes provisionally on flight A (prediction plan, "P0 status"). Reference flight ref1 flown cold 2026-12-04 and replayed warm three times: ready in flight 10 % cold; 84 %, 86 % and, after step 2a, 100 % warm; F7 holds again; gates W open and M open on the cold flight only, R closed. The replay now puts back the reads native code answered. Gate 0 from the simulator on ref1 2026-12-05: passes (patched 97.6 % in flight at 36 Mbit/s, about 29 Mbit/s needed; current 56 %). B0's protocol decided and set up 2026-12-05 (performance plan, section 0: the code before the plan against this branch, scenarios cut from ref1, `tools/bench/b0.py`), not run. To do: run B0 (about 6½ h of an idle PC), the helicopter hop (Gate 0 final) |
| 2a | K4 again: partial entries served in flight from the levels they hold (ready share plan, R17); a third warm replay of ref1 | K4 | S | K4 closed; step 2's warm baseline | ref1's cache | **done 2026-12-05**: 9,319 of 9,319 opens that read in flight served from the cache, none refused or fallen back; K4 closed; the warm baseline |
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

On ref1 (2026-12-04, one route, so provisional) nothing falls away yet:
W opened on the cold flight (3.0 GB an hour written above what was
kept), R stayed closed, M opened (3.1 GB of tile buffers at the median).
After step 2a a warm pass opens neither W nor M (0.07 GB written, no tile
buffers), so both turn on what a cold flight builds through tiles.
Gate 0 passes on ref1 (2026-12-05) as on flight A: if the helicopter hop
keeps it, P2 and P4 fall away (steps 4 and 8 lose the planner) and the
patches (F1, F2, F4, F8 and F6, perhaps F9) take a step of their own
before P3. With R17 fixed, the paging model
no longer decides which cache entries are served, only what is fetched
ahead, so P1 matters for prefetch alone.

## Specified once

Two pieces of work appear in more than one plan. Each has one home; the
other plans point to it.

| Piece | Home | Used by |
|---|---|---|
| The texture table (one row per texture: what is ready, what X-Plane holds) | prediction plan, design part 1 | P2's planner, the cheap open (hybrid N3), the native open (K2, K6; step 1c builds its first piece: ready textures and their size), the in-place plan's index and eviction (T5) |
| The measurement stage (one replay harness, one scorecard, one "done when") | prediction plan, "P0 in detail" | Gate 0 and Gate A of the prediction plan; gates W, R, M of the in-place plan; the performance plan's baseline B0 and its gates |

## Next action

Step 2a is done (2026-12-05): K4 closed, and the warm baseline is 100 %
ready in flight. Gate 0 passes on ref1 the same day (prediction plan,
"Gate 0 on ref1"); the check against the measured cold flight found
nothing against the simulator but could not confirm its current
prefetcher either. The rest of step 2: B0 and its gates, set up
2026-12-05 and waiting for an idle PC (`b0.py --smoke`, then `--run`; the
performance plan, section 0); the helicopter hop last, which makes Gate 0
final, and then the sequence is redrawn without P2 and P4 if it holds.
B0 must be measured before the prefetcher patches land, or its B1 side
measures them too. Step 1c's design (ready share plan, K6)
can go beside them.
