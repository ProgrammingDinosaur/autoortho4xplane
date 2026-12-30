# Roadmap: the open performance work in one sequence

Date: 2026-11-29. Updated 2026-12-01: step 1 flown, step 1b added, and
the cross-plan points an outside review found (gate W, T5's need of T2,
P0 carrying the performance plan's baseline, Linux and macOS as beta).
Updated 2026-12-02: R14 found (a queue for the interpreter lock), K6
decided, step 1c added for the native open; step 1b done. Updated
2026-12-05: the reference flight (ref1) flown and replayed warm twice;
K4 reopened by what the replays showed (R17) and fixed, step 2a added
for its replay; gates W, R and M read on ref1. Step 2a done the same day:
K4 closed, 100 % ready in flight warm. Gate 0 passes on ref1. B0's rounds
1 and 2 ran the same day; B1's runs are to be run again at the packaged
wait policy. Updated 2026-12-06: the slow flight (heli1) flown, Gate 0
final: it passes. The sequence is redrawn without the planner (P2, P4)
and with the prefetcher patches as step 3a; gates W, R and M read on
heli1. Steps 3 and 3a built and replayed the same day: their exit is
met (decided, step 3a), a flight is to do. The 3.5.0 releases added ("Releases" below).
Updated 2026-12-07: B1 run again at `balanced`; step 2 done. Step 1c run on a
real mount and merged for 3.5.0; its replay met K2's rule, and so did its
flight the same evening, so it is on by default on every system (decided the
same day); the upgrade test passed. R19 found on that flight and fixed.
No beta: what is built is released as 3.5.0, and step 6 goes into 3.6.0
(decided 2026-12-07). Updated 2026-12-08: the native tests passed on a Mac at
GitHub, R19's fix is replayed, pull request 537 is merged in and tested. The flight at
the packaged settings is flown ("The flight on Balanced"). It showed R20, R21 and R22, which are
fixed, and confirmed on a second flight the same day ("The second flight on Balanced").
Updated 2026-12-09: 3.5.0 released; stage 6a built and replayed cold on ref1 and heli1;
ref1 replayed against OrthoStreamXP 2.1.1, and the goal for 3.6.0 set against it
("3.6.0: ahead of OrthoStreamXP"); four fixes written after the replays.
Updated 2026-12-15: the second round built, replayed and corrected (R2 to R5 on ref1);
OrthoStreamXP 2.2.1 became the version to beat. R6 had short replays. R7 finished
cold ref1 with two disk rows still behind. R8 closed both. Check stand-ins, flight
waits and median memory before the final validation.
Updated 2026-12-16. R9c completed smoke, the seeded approach and cold ref1.
R10d led 2.2.1 on wait, p99 and slow reads in all three short loading
rounds. R10d ref1 stopped after 48.2 minutes with quality failures.
R10e fixed the cancelled retry and passed offline recovery, smoke
and the affected segment.
Updated 2026-12-17. R10e completed cold ref1. The worker thread
target passed. R10f restored the correct bytes in all 20 controlled
timeout cases. Three loading pairs reduced wait and reads over 100 ms.
The affected segments and seeded approach completed without read errors
or reported substitutions. Cold ref1 on R10f passed all three R10
targets with no read over one second. Disk reads exceeded the saved
2.2.1 run by 103.53 MiB. R11 with 32 MiB closed the read gap on
cold ref1. Six diagnostics and an isolated builder test support
back-to-back flight tests. R11 is accepted for release preparation.
The three ref1 runs later exposed repeated waits and quality misses.
Updated 2026-12-18. R12b passed controlled recovery and staging checks.
Smoke, three loading pairs and two pairs per affected segment finished.
R12c reduced the time spent changing download priorities and completed
smoke, three short loading pairs and cold ref1. R12c leads the saved
2.2.1 flight on median memory and process reads. R12d recovered all
eight missing rows and cut both isolated stalls in controlled tests.
Whole-flight behavior is still open. See the
[3.6.0 technical debt register](3.6.0-technical-debt.md).

This file holds the order and the state of the work, nothing else. Each
plan keeps its own evidence, design, gates and "done when". When a stage
changes state, change it here and in its plan's status line.

## The plans

| Plan | The question it answers | State |
|---|---|---|
| [resource-usage-plan.md](resource-usage-plan.md) | Where RAM and CPU go by design | implemented |
| [performance-gap-plan.md](performance-gap-plan.md) | The gap to OrthoStudio XP Live | implemented in code; its baseline is measured (step 2, 2026-12-07): much cheaper on cached ground, no cheaper on new ground; definition of done 5 and 8 fail. Step 11 is left |
| [hybrid-read-path-plan.md](hybrid-read-path-plan.md) | What a ready texture costs to serve | closed 2026-11-25 |
| [ready-share-plan.md](ready-share-plan.md) | Is what was built still there next time | flown 2026-12-01: K1, K3, K5 and the budget pass; R14 found 2026-12-02 and K6 decided: the native open is built (step 1c) and flown 2026-12-07, which closes K2; step 1b done 2026-12-02. K4 reopened 2026-12-04 on ref1's warm replays (R17: the open refused partial entries that held the level read), fixed, and closed 2026-12-05 in step 2a. R18 (dark distant textures: `smooth` gave a new texture's base level no wait) found and fixed 2026-12-05 on branch `fix/r18-coarse-missing-color`: confirmed on a replay, merged and flown 2026-12-07. R19 (the memory cleanup stopped all of Python) found on that flight, fixed the same day, replayed 2026-12-08; Python's own full collections are left |
| [prediction-plan.md](prediction-plan.md) | What is built ahead, and when | proposal; P0's tools built 2026-12-02; ref1 flown 2026-12-04: ready in flight 10 % cold, 100 % warm (2026-12-05); Gate 0 final 2026-12-06: it passes on flight A, ref1 and the slow flight heli1 (patched prefetcher 97.6 to 99.97 % cold at this PC's line), so P2 and P4 are skipped; P1 and PF built 2026-12-06 (the code's rule in the simulator: 97.8 to 100 %) and replayed cold on ref1 and heli1 (exit met, decided 2026-12-06), flown 2026-12-07 with the same numbers. Next: P3 (step 6): design decided and stage 6a built 2026-12-09 ("P3 design"), replayed cold the same day (levels 1 to 3 ready, level 4 not; four fixes followed), also against OrthoStreamXP; next replay later in the week |
| [orthostreamxp-gap-plan.md](orthostreamxp-gap-plan.md) | How 3.6.0 gets ahead of OrthoStreamXP on every row | R11 completed the three-way comparison. R12c completed cold ref1. R12d completed controlled and short checks. Full-flight confirmation remains open |
| [photogrammetry.md](photogrammetry.md) | When 3D scenery can share resources with live imagery | Windows build with keyless Google streaming, plugin and resource controls ready for the [manual X-Plane flight](../photogrammetry-windows.md). R12d results, matched replays, release and other platforms remain open |
| [in-place-texture-plan.md](in-place-texture-plan.md) | How a texture is stored and served | proposal, not started; T1 and T2 (steps 4 and 5) in 3.6.0, for the writes against OrthoStreamXP (decided 2026-12-09); gates read on ref1 and on heli1 (2026-12-06): R closed on both, M open on both (cold flights only), W open on ref1 and closed on heli1; on the replays with the new prefetcher W is closed on both (0.87 and 0.66 GB an hour) |

## The sequence

Stage letters: K ready share, P prediction (PF: the prefetcher patches
that Gate 0 put in the planner's place), T in-place texture.

| Step | What | Stages | Size | Decides | Needs | State |
|---|---|---|---|---|---|---|
| 1 | Fly the central Mexico route twice with a read trace, read the traces | K1 to K6 | 2 flights | K2 and K6 closed or built; native reads on by default (K5); the cache budget | nothing | **done 2026-12-01**: K1, K3, K5, budget pass; K4 6.0 % (target 5 %); K2, K6 open (R14). The cache store race found by the review fixed |
| 1b | Find the wait of native opens and releases (R14); native reads on by default on Windows; the trace counts native reads per handle, records `.ter` and `.dsf` opens and costs less (R16); the replay fails on read errors and reads counters per run | K5, K6, R15, R16 | S | | step 1 | done 2026-12-02. R14: a queue for the interpreter lock, which no Python change removes; K6 decided. Native reads on by default on Windows; trace, replay and sampler fixed. CI rebuilt the native libraries (aofast 1.2.0) |
| 1c | The native open: `aofast.c` answers a ready texture's `getattr`, `open` and `release`; the first read calls Python once. Design first | K2, S5 of the hybrid plan | M to L | K2 closed on one flight | step 1b; its table of ready textures is the first piece of the texture table; may overlap step 2 | design proposed 2026-12-05 (ready share plan, under K6): a late open in C for textures in a ready table, the first read calls Python once, an unread open never does. Its step 1 (2026-12-05): warm, every unread open is of a ready texture; cold, 10 % of them (26 % of their time), the rest being textures not ready (the late open left open). Code written 2026-12-06, off by default (`[streaming] native_open`). 2026-12-07: run on a real mount (same bytes on and off, no read errors), compiled and tested on Linux, and merged: it goes into 3.5.0. The warm replay of ref1 on an idle PC met K2's rule (2026-12-07: unread opens 0.31 ms on against 0.79 ms off, 10.8 s against 16.7 s per 25 minutes). **Flown 2026-12-07**: on cached ground C answered 99 to 100 % of the opens and K2's rule holds. On by default on every system (decided the same day), mounted on Linux, never mounted on a Mac; its tests passed on a Mac at GitHub. **Done 2026-12-07** |
| 2 | Measure: trace fields, simulator, scorecard, reference traces; memory, writes and live reads by kind; the performance plan's B0 and its gates | P0 (the in-place plan's T0 and the performance plan's B0 are part of it) | M | Gate 0 (patch the prefetcher or build the planner); gates W, R, M (how much of the in-place plan is built); the performance plan's open gates | step 1b | tools built 2026-12-02 (trace fields, scorecard, simulator, counters). Read from the 2026-12-01 flights: rings measured over the ground, F7 holds, Gate 0 passes provisionally on flight A (prediction plan, "P0 status"). Reference flight ref1 flown cold 2026-12-04 and replayed warm three times: ready in flight 10 % cold; 84 %, 86 % and, after step 2a, 100 % warm; F7 holds again; gates W open and M open on the cold flight only, R closed. The replay now puts back the reads native code answered. Gate 0 from the simulator on ref1 2026-12-05: passes (patched 97.6 % in flight at 36 Mbit/s, about 29 Mbit/s needed; current 56 %). B0's protocol decided and set up 2026-12-05 (performance plan, section 0: the code before the plan against this branch, scenarios cut from ref1, `tools/bench/b0.py`); later that day run by sections (a round each, about two hours, a third only if a check is still open), with imagery quality (definition of done 10) in its report. Rounds 1 and 2 ran 2026-12-05 (performance plan, "Baseline B0: rounds 1 and 2"): cached CPU halved, read p95 down three to five times in cruise, item 6 closed by its gate; definition of done 5, 6 (memory) and 8 fail; but B1 ran under the user's `smooth` wait policy, so 10 was not a fair comparison, and B1's runs were run again at `balanced` on 2026-12-07 (performance plan, "B1 at `balanced`"): on cached ground CPU down 65 %, memory down 59 %, read p95 from 44 to 1.4 ms; on new ground no cheaper (CPU up 2.6 %, memory up 11 %); imagery quality not lower; definition of done 6 now passes, 5 and 8 fail. The slow flight heli1 flown 2026-12-06 and simulated: patched 99 %, Gate 0 final, with F9 and a shorter lead added to the patches (prediction plan, "Gate 0 on heli1"). **Done 2026-12-07** |
| 2a | K4 again: partial entries served in flight from the levels they hold (ready share plan, R17); a third warm replay of ref1 | K4 | S | K4 closed; step 2's warm baseline | ref1's cache | **done 2026-12-05**: 9,319 of 9,319 opens that read in flight served from the cache, none refused or fallen back; K4 closed; the warm baseline |
| 3 | True track, vertical speed, turn rate; the ring model saved per screen; waste counted in the prefetch ledger | P1 | S | path error under 5 degrees | nothing; may overlap step 2 | **built 2026-12-06**, exit passes: 0.1 to 0.2 degrees at the median on the three traces (3 to 10 before); the ring constant fits at 3,665 to 3,685 and is kept per screen (prediction plan, "P1 and PF status") |
| 3a | Today's prefetcher patched: a corridor around the path, looked at every cycle, ordered by ring crossing, along the true track, a share kept while X-Plane reads, from about 5 m/s, a lead of at most about 120 s | PF (F1, F2, F4, F8, F6, F9) | M | the simulator's numbers kept by the code; Gate B, read with step 6 | step 3 (true track, waste counted). B1 runs from a frozen checkout, so it does not wait for B0's rerun | added 2026-12-06 by Gate 0, in place of the planner; **built the same day**: the simulator with the code's rule and constants gives 100, 97.8 and 99.2 % in flight with 10 to 14 % waste. Cold replay of ref1 2026-12-06: passes its exit (causes other than `late` 3.4 % of the blurry near reads, 71 % as flown; waste 12.2 %); ready in flight 11.7 %, which waits for step 6. heli1 the same evening: 11 % (8 of 73) against the limit of 5 %, all 8 of them imagery that had arrived and was not built, which is step 6's work; none was planned wrong; waste 22.6 %. Decided 2026-12-06: those are judged at step 6, and 3a's exit is met. **Flown 2026-12-07** over new ground: causes other than `late` 4.0 %, waste 12.0 % (prediction plan, "PF flown"). Done |
| 4 | The texture file's format and its writer, not wired in. (The planner in shadow, P2, was here: skipped, Gate 0, 2026-12-06) | T1 | M | state block at the end of the file or a sidecar | gate W | not started |
| 5 | The cache stores through the one writer | T2 | L | | T1 | not started |
| 6 | Background jobs build coarse levels as files | P3 | M | gate W read again on P3's writes, if it was closed; blurry near reads whose imagery was in but not built (`done`, from step 3a: 8 of 73 on heli1, 15 of 475 on ref1) | step 3a (what is fetched is what gets built). Not step 5: decided 2026-12-06, first, on today's storage | design decided 2026-12-09 (prediction plan, "P3 design"): a job per prefetched level, built by the live read's own function once its imagery is in, kept building while X-Plane reads; the load level comes with it. Stage 6a built the same day (`fdddfc01`), replayed cold on ref1 and heli1 the same day: 37.9 % and 8.6 % ready (PF 9.5 % and under 2 %); four fixes followed, to be replayed later in the week |
| 7 | Native reads follow the file's live state | T3 | M | | T2, K5 closed, gate R | not started |
| 8 | The load-level floor, with the texture table as the cache's index and level-0 eviction. (The planner on, P4, was here: skipped, Gate 0, 2026-12-06; Gate B moved to steps 3a and 6) | P5 and T5 | S, M | load-level reads ready: at least 95 % | steps 3a and 6; T2 for T5 | not started |
| 9 | Tiles and the background builder build into the file | T4 | L | gate M, read again after step 8 | T3; steps 3a, 6 and 8 done | not started |
| 10 | Governor, start and route, yielding | P6, P7, P8 | M, M, S | | steps 3a and 6 (P6's levers and P8's rules were the planner's: restated for the patched prefetcher) | not started |
| 11 | Retire the old writers; wait or open in C if its gate opened; Linux and macOS (beta: recorded, not gating); comparison flights against OrthoStudio XP | T7, T6, P9, S4 of the hybrid plan | S | the performance plan's definition of done | everything above | not started |

## Releases

Added 2026-12-06. The sequence above is cut into releases, so that what
is built gets used on other PCs before step 6 changes how textures are
built. *Decided 2026-12-07:* no beta. What is built now is released as 3.5.0,
and step 6 is 3.6.0. Draft notes: [release-notes-3.5.0.md](release-notes-3.5.0.md).

| Release | Comes after | What it carries |
|---|---|---|
| **3.5.0** | the checks below | the performance plan's code, native reads, the ready share work, steps 1b, 2a, 3 and 3a, R18's fix, step 1c (the native open, on by default on every system; decided 2026-12-07), R19's fix, the update helper's fix of pull request 537 (decided 2026-12-08) |
| **3.6.0** | step 6 flown (Gate B), and the gap to OrthoStreamXP closed on every row, ahead where it can be ("3.6.0: ahead of OrthoStreamXP", decided 2026-12-09) | step 6: background jobs that build coarse levels as files, the gain in new areas, with the four fixes of 2026-12-09; Python's own full collections made rare (R19); stretched levels not saved as real ones (R23); the slowest read capped on the loading screen; the cold open in C; the DSF open fetching before the flight; steps 4 and 5 (T1, T2; decided 2026-12-09: a larger release is fine if it puts us ahead). By the replay: the process count, parts of step 10. Problems reported from 3.5.0 come first |
| later, after 3.6.0 | 3.6.0 | the in-place stages after T2 (T3 to T7), if they are still needed. Steps 8 and 11, and what of step 10 3.6.0 does not take, are not assigned to a release yet |

**3.5.0 was released on 2026-12-09.** How it got there:

On 2026-12-08: this branch went into `develop` as pull request 538 (6c086f71; 537
closed as merged with it, 534 closed); `release/3.5.0` was cut from it, and pull request 539
(`release/3.5.0` to `main`) is open as a draft with the notes as its text. The notes then told
people to edit the config file to turn the new options off; the user asked for them in the
settings window instead (2026-12-08): Cached Textures under Settings > Advanced (native reads,
native opens, partly filled files), "Pack downloaded imagery into a few files" under
Setup & Storage, and "Start extra download processes only when needed" under Advanced >
Engine, Network and Memory. The user chose a plain check box for the packed format: whoever
wants to be able to go back to 3.4.3 copies the cache folder before updating.

On 2026-12-09 that change went into `develop` as pull request 540 (80ad4717) and
`release/3.5.0` was moved up to it. Taking 539 out of draft published `3.5.0-rc-1` (05:18 UTC,
all builds green, Mac included); merging 539 into `main` (3216d2a9, 05:42 UTC, on the
user's "do the release") published 3.5.0. The two red checks on 539 were the "Unstable
Release" run of the develop push, which still rejects the version name 'unstable' on Windows
and Mac (a bug from before this work, for 3.6.0). The screenshot of Home during the cache
conversion was not added; the chart's two sides stay the code before this work and a build
of 2026-12-05 (decided 2026-12-08: the tests done are enough).

**The checks for 3.5.0:**

| What | Why | Who | State |
|---|---|---|---|
| Step 3a's cold replays of ref1 and heli1, then one flight | the new prefetcher has only been replayed | replays: idle PC; flight: the user | replays done 2026-12-06, exit met (step 3a); **flown 2026-12-07**, the same numbers (prediction plan, "PF flown") |
| R18's fix merged, and tried on one load | dark distant terrain in new areas under `smooth` | the user, at the start of step 3a's flight | merged and **flown 2026-12-07**: the distant terrain looked right |
| B1's runs again at `balanced`, and its report | imagery quality (definition of done 10) was not compared fairly, and B1's worker held 4.5 GB on a cold cache against B0's 1.7 GB | idle PC, about 2 h 20 min | **done 2026-12-07**: quality not lower than B0; 1.9 GB at `balanced`, so the 4.5 GB came with `smooth`, up to the memory limit. The notes say so under "Known limits" |
| An upgrade from a 3.4.3 cache folder (a copy), with the packaged build: the chunk files move, a stop in the middle resumes, nothing is downloaded again; then back to 3.4.3 | the packed chunk store moves every user's imagery, and is the change that is hardest to take back | idle PC | **done 2026-12-07** ("The upgrade test" below): no image lost, and the notes' part about going back corrected |
| R19's fix in a cold replay under `smooth`, before and after | the fix is timed in a test process only | idle PC, about 45 min | **done 2026-12-08**: the cleanup's pauses (29 of about 0.3 s) are gone. Reads are no faster over the whole replay, and Python's own full collections stay (13, up to 0.38 s), proposed for 3.6.0 (ready share plan, R19) |
| R20's fix: a replay that compares the bytes served with the right ones, then a look in X-Plane at the same place | found on the flight on Balanced (2026-12-08): distant textures show a pale band along their south edge | replay: idle PC; look: the user, with a new packaged build | fixed 2026-12-08 with tests; **replayed the same day**: the band is wrong in all of 642 recorded opens without the fix and in none with it, and the same in the packaged builds (24 of 24, 0 of 24). **Flown the same day**: no pale rectangles (the user), with 641 of the reads that caused them |
| R21's and R22's fixes: saves that Windows refuses are tried again, and the flight report counts a read by the level X-Plane asked for | found in the logs of the flight on Balanced (2026-12-08) | the user, on the same flight as R20's look | fixed 2026-12-08 with tests; R21 tried in the packaged builds (0 of 6 textures saved before, 6 of 6 after), R22 replayed (ready share plan); **flown the same day**: no save given up, "Smooth flight", 100 % sharp |
| The native tests on macOS (`test-native-macos`, new in pull request 533), with a library built as the release does | native reads and the native open are on by default there and have never run; the old macOS job does not touch the native code. No mount, so a real Mac stays unchecked | CI, after a push | **passed 2026-12-07**: 51 tests, none skipped |
| One short flight at the packaged settings (`balanced`); proposed 2026-12-07 | without an rc, 3.5.0 goes to everyone at once at these settings; ref1 and heli1 were flown under `smooth` | the user | **flown 2026-12-08** ("The flight on Balanced" below): no crash, no failed read; found R20, and that the memory figure in the notes was too low |
| Pull request 537 merged in (issue 531: a leftover AutoOrtho process blocks a self-update on Windows), and tried with packaged builds | it had only run on Linux, and the bug is on Windows. Its change to the stats process is left out: that process is gone here | | **done 2026-12-08** ("The self-update test" below) |
| `main` merged in: `f6828223` (mount workers and `PYTHONPATH`, in 3.4.3) was on neither `develop` nor this branch | a 3.4.3 fix would be lost | | **done 2026-12-07** |
| The full tests per file against the known failures, and the read path tests in CI (pull request 533) | 533's last run (2026-12-02) failed: one Windows test needs a FUSE library, which the test machine had not, and four Linux tests failed. (The "library without native reads" errors in its log are its own check that a broken library fails the tests.) | idle PC; CI | per file done 2026-12-07 with step 1c merged (`90c93b4d`): all 151 files, the same 91 tests that fail or cannot run on this PC as on `b189b34a` and no new one. Again the same day with both native settings on and R19's fix: 152 files, the same 91. CI: the causes are fixed, and the run of 2026-12-07 passed every Windows and Linux job. GitHub had no Mac for the macOS job then. Run again the same day with the new defaults: all seven jobs passed. `test-macos` needed a second try, because `test_get_best_chunk` downloads from Bing and once got nothing in 5 s. The run of 2026-12-08 (`df027a5a`) failed two files. `test_native_reads.py` on Windows and Linux: those jobs load the library in the repository, built 2026-12-02 without R20's fix. `test_base_level_wait.py` on Windows: creating the chunk store's database probably took over 1 s there and used up the wait the tests measure; a delay of 1.1 s fails the same 7 of 12 here, and the tests now create it first. With the three libraries rebuilt (`4a18956f`, `60f235da`) every Windows and Linux job passed, and so did both Mac jobs at the second try (GitHub had no Mac machine for the first). **533 merged 2026-12-08** (`a6fcfa22`). A change to the native sources needs the workflow "Build aopipeline libraries" run by hand before these tests can pass |

Definition of done 5 and 8 of the performance plan do not hold 3.5.0 back.
8 misses its targets but is better than B0. 5 misses them too: on new
ground 3.5.0 costs about what the old code did (CPU up 2.6 %, memory of
all processes up 11 %), and the notes promise nothing there.

**The upgrade test (2026-12-07).** A packaged build of this branch on a copy of
a cache with 175,933 chunk files (3 GB), with 3.4.3 run from its tag. After
every step all images were compared with the originals, byte by byte.

| Step | Result |
|---|---|
| 3.4.3 reads half of the cruise scenario's textures | the cache is unchanged |
| 3.5.0's window starts, and is killed at 30 % | nothing lost or damaged; 7 images in both places |
| 3.5.0 mounts the half converted cache | as many images found and missed as in a repeated pass of 3.4.3 (17,736 and 56), nothing downloaded; the conversion pauses, and what is read moves over |
| 3.5.0's window starts again | it resumes; all images are in the store. 113,740 files in 40 s |
| 3.5.0 mounts the converted cache, native open off and on | the same bytes as on the half converted cache over what X-Plane uses of all 1,193 textures; with the native open on all 7,629 reads are the same |
| Back to 3.4.3 | it runs. It downloads imagery again, removes built textures (700 of 1,193: it counts partly filled ones at full size) and does not use the ones that hold only distant levels. The draft notes said built textures are kept; corrected |
| 3.5.0 again | it takes over the files 3.4.3 wrote in between (a fix of the same day, `1ed54572`) |
| `chunk_store = False` | nothing is converted, and new images are written as files |

1,179 of the 1,193 textures are the same from 3.4.3 and 3.5.0. In the other 14
the levels from 5 down were made from another photo of the same place: the
provider's own coarse image instead of the finer one halved. Most textures
are like that in both versions (1,040 and 1,054).

The test found one defect: mounting a single folder from the command line did not
pause the conversion. "Start streaming" in the window did. Fixed (`38ac7e3d`).

**The self-update test (2026-12-08).** Packaged builds on Windows, a 3.4.3 folder
install (as from the zip), its main process ended as in Task Manager, then the
update helper of the new build, started with a plan as the app writes it
(`D:/ao-bench/selfupdate/selfupdate.py`). Not covered: the download, and installs
made with the installer.

| Case | Result |
|---|---|
| 3.4.3 is ended | its stats process stays, which is the cause 537 suspected |
| 3.5.0 without the fix | fails after 81 s with `WinError 32`, as in the issue; 3.4.3 stays installed and starts again |
| 3.5.0 with the fix | ends the leftover process after 5 s and is installed and running after 11 s |
| the same with a second 3.4.3 open | stops after 61 s and says that another AutoOrtho is running; that one keeps running, and only the leftover process is ended |
| 3.5.0 is ended the same way | nothing stays |

An install made with the installer runs a copy of its own version's helper, so it
gets the fix one update later, after 3.5.0.

**The flight on Balanced (2026-12-08).** The packaged build of `4707e185` at the packaged
settings, 46 minutes over new ground with a new cache, max zoom 17 and a memory limit
of 8 GB. The recording and the logs are in `D:/ao-traces/bal350-1.trace` and
`D:/ao-traces/bal350/`. A disk search I started by mistake ran for a minute or two while X-Plane
was loading, so the loading times do not count.

| What | Result |
|---|---|
| Crashes, failed reads | none |
| Reads in flight (24,153) | median 9 ms, 95 % within 102 ms, 99 % within 200 ms; 3 over 1 s, two of them 5.1 s |
| The two reads of 5.1 s | level 4 reads whose image came late; they waited the full 5 s that Balanced allows |
| Pauses | none seen: the position came every second, the longest gap was 1.3 s |
| Sharpest level | every byte served was the real imagery |
| Prefetched images that were not read | 12 to 14 % |
| Memory, all processes | 2.0 GB after 13 minutes, 4.5 GB after 40, 5.9 GB at the peak |
| How it looked | "very good" (the user), but for the pale bands on distant textures: R20 |

- **Memory:** 2.6 GB of it were buffers of textures X-Plane had already closed. They are
  kept for the next open and dropped near the memory limit, which this flight did not
  reach. The replays were 20 minutes long and showed about 2 GB before and after this
  work, so it is the design and not new. The notes now give this flight's figure.
- **Finished textures not saved (R21)** and **a wrong verdict in the flight report (R22)**
  were found in the logs. Neither shows in X-Plane. Both were fixed the same day
  (ready share plan).

**The second flight on Balanced (2026-12-08).** The packaged build of `9ff65310`, with the fixes of R20,
R21 and R22, at the same settings: 40 minutes and 234 nm with an empty texture cache. 75 % of the
imagery was still there from earlier flights, so its times do not compare with the first flight's. The
recording and the logs are in `D:/ao-traces/bands350-1.trace` and `D:/ao-traces/bands350/`.

| What | Result |
|---|---|
| Crashes, failed reads, errors in the log | none |
| Pale rectangles (R20) | none seen (the user); X-Plane made 641 of the reads that caused them |
| Saves Windows refused (R21) | 12 went through at a later try, none was given up |
| Verdict (R22) | "Smooth flight", 100 % of nearby reads sharp (233 of 233); no byte of level 0 came from a lower zoom, no image was missing |
| Automatic tuning | 0 decisions |
| Reads in flight (19,397) | median 6 ms, 95 % within 59 ms, 99 % within 120 ms, the longest 0.8 s |
| Pauses | none seen: the position came every second, the longest gap was 1.4 s |
| Memory, all processes | 5.0 GB at the peak |

**How it is cut.** This branch goes to `develop`, then `release/3.5.0` is
opened as a pull request to `main` with the notes as its text, as a draft
until everything above is done. Merging it publishes 3.5.0. A draft cannot
be merged, and as soon as the pull request is not a draft the workflow
publishes `3.5.0-rc-1` on its own (`release_candidate.yml`), as it did for
3.4.0 to 3.4.3. It is then only the test of the release build, offered to users
on the "Release candidates" update channel, and the merge follows once it has
built. To have no rc at all, that workflow has to be changed first.

## Rules of the order

- **Nothing landed before step 1.** The flights tested the checkout as
  built (with `develop` merged for the prefetch admission fix).
- **Measure before building.** Step 2 can cut whole steps (below).
- **Storage before the stage that multiplies writes** (5 before 6) when
  gate W says the writes cost: the level builder writes many levels, and today
  each one rewrites and syncs a JSON sidecar. If gate W is closed, P3
  goes first on today's storage and counts its own writes. *2026-12-06:*
  the gate disagreed between the two routes, and P3 goes first.
- **Windows decides.** Linux and macOS are beta for these plans (decision
  of 2026-11-26): their tests run and their numbers are recorded, and no
  stage waits on them.
- **One branch at a time on the cache and on the tile from step 5 on.**
  P3 and T4 change the same parts of `getortho.py` and never overlap
  (until 2026-12-06 this named P4, now skipped; step 3a changes the
  prefetcher, not the tile).
- **The riskiest stage last of its plan** (T4), after the patches and
  the level builder have changed how much is built through tiles.

## What can fall away

- **Gate 0 passes** (the patched prefetcher is enough): P2 and P4 are
  skipped. **This happened on 2026-12-06.** The texture table is then
  built by step 1c (its first piece) and T5 alone, if the in-place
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
Gate 0 is final (2026-12-06): it passes on flight A, ref1 and heli1. P2
and P4 fall away (steps 4 and 8 lose the planner) and the patches (F1, F2,
F4, F8, F6, F9 and a lead of at most about 120 s) take a step of their own
before P3: step 3a in the table above, redrawn the same day. On heli1
gate W stayed closed (0.3 GB an hour written above what was kept), R
stayed closed and M opened again (1.2 GB of tile buffers), so the two
routes disagree on W alone, and with it on whether steps 4 and 5 come
before step 6. With R17 fixed, the paging model
no longer decides which cache entries are served, only what is fetched
ahead, so P1 matters for prefetch alone.

## Specified once

Two pieces of work appear in more than one plan. Each has one home; the
other plans point to it.

| Piece | Home | Used by |
|---|---|---|
| The texture table (one row per texture: what is ready, what X-Plane holds) | prediction plan, design part 1 | P2's planner (skipped 2026-12-06), the cheap open (hybrid N3), the native open (K2, K6; step 1c builds its first piece: ready textures and their size), the in-place plan's index and eviction (T5) |
| The measurement stage (one replay harness, one scorecard, one "done when") | prediction plan, "P0 in detail" | Gate 0 and Gate A of the prediction plan; gates W, R, M of the in-place plan; the performance plan's baseline B0 and its gates |

## 3.6.0: ahead of OrthoStreamXP

*Decided by the user, 2026-12-09:* 3.6.0 must at least close the gap to OrthoStreamXP
on every row below, and should open a gap in our favour. Measured as on that day: a
cold replay of ref1 against OrthoStreamXP's current release at Ultra (our texture
sizes), on this PC, from `D:/ao-bench/osxp` (prediction plan, "ref1 against
OrthoStreamXP 2.1.1"). For the release, heli1 is replayed on both too (OrthoStreamXP
has not run it yet), and a newer OrthoStreamXP is measured again.

*Decided by the user, later the same day:* "i don't mind 3.6.0 being a larger release
if it means pulling ahead on all items". So the aim is ahead on every row, closing is
the floor, and steps 4 and 5 (T1, T2) are in 3.6.0. Each row's causes, the paths
weighed and the one taken are in [orthostreamxp-gap-plan.md](orthostreamxp-gap-plan.md)
(2026-12-09); the table below is its summary. That analysis corrected three things said
earlier the same day: the writes are closed by what the cache keeps of the downloaded
images, not by steps 4 and 5; the memory margin is 0.38 GB on the all-process median,
not 0.5 GB; OrthoStreamXP's 19 s on the loading screen comes from its own log, which
misses 301 s that the harness saw over its run.

| Row (ref1, cold) | OrthoStreamXP 2.1.1 | AutoOrtho, stage 6a | Gap | What closes it | Step | Outlook |
|---|---:|---:|---|---|---|---|
| Waits on the loading screen | 19 s | 873 s | 46 times | load level not ready 563 s: fixes 4 and 1, the entry kept on open, level 3 for 4096 px; images never answered 156 s: a wait cap before the first flight; the start airport 154 s: the start focus from the first full-detail read | 6 | likely closed to 25 to 90 s at the next replay; under 19 s needs the idle-gap warm and host rotation |
| Waits in flight | 1,028 s | 1,012 s | even | level 4 built ahead (fix 1); images that timed out not waited for again (fix 3) | 6 | likely ahead: reads of level 4 were most of our waits |
| Read time, 95th percentile | 10 ms | 102 ms | 10 times | the same: our 95th percentile is reads waiting for level 4 | 6 | likely closed |
| Slowest read | 6.3 s | 39 s | 6 times | the wait cap before the first flight (4 s after an image is sent, or one broker timeout); in flight ours is already 6.05 s | 6 (new, S) | likely ahead |
| Opening a texture that is never read, 95th percentile | 0.8 ms | 6.2 ms (96 s in all, against 18 s) | 8 times | cold rows: a ready-table row for every texture a `.ter` names, sized from its name, so C answers its opens before it is cached (no C change) | new (M) | p95 likely ahead; p50 and the total unproven |
| CPU, all processes | 1,865 s | 2,058 s | 10 % more | our user time is 440 s below theirs; the gap is kernel time and the two download processes (431 s). Downloads in the worker on one libcurl handle (-350 to -420 s), the native thread count capped by the work, the writes row | new (M) | ahead with the in-process downloader |
| Memory, all processes, median and peak | 2.37 and 4.33 GB | 1.98 and 2.52 GB | ours lower | a guard on fix 2 (kept tiles only for load-level jobs, or under 256 MB) and counters | 6 | ahead now |
| Written to disk | 20.1 GB | 52.1 GB | 2.6 times | the image store (SQLite writes each image about 2.3 times and keeps images saved textures already hold) 67 % of the gap; level 0 written twice 27 %; levels rewritten 8 %. Now: rows held 60 s and dropped when the texture lands, the complete store in place; then images written late and forgotten once used (B1) and kept only for the base, the user's map downloads and partly built levels (B2, decided by the user 2026-12-09) | new | about 20 GB with B2, built for the next replay |
| Read from disk | 18.9 GB | 55.1 GB | 2.9 times | the image store and whole reloads of row files; a reload reads only the rows a tile lacks (now), then B1 and B2 | new | about 16 GB with B2 |
| Downloaded | 9.46 GB | 10.28 GB | 9 % more | 39.8k images more: ZL12 6.3k, levels too fine 24.4k, level 1 although level 0 was in hand 19.1k, 15.6k unexplained. Counted now; then no ZL12 (after the base is redefined), the level-1 skip, margin and lead | 6, 10 | possible |
| Picture quality | 13 of 13,326 reads of a wanted level not real | 0 of 5,905 Python reads of a wanted level not real | even | counted in its unit at the next replay; the bar is 13 or fewer | | even now |

What is built for the next replay and what waits for it is in the plan ("What goes
into the next replay"). Ahead on every row for 3.6.0 needs four larger pieces beyond it:
the in-process downloader as the default; B1 and B2 for the writes; level 0 built whole
or ahead, with level 4 at least 80 % ready, for p95 and p50; the start warm checked at a
second airport. All of them landing in one release: about 20 to 30 %; ahead on at least
15 of about 20 sub-rows: likely (the plan, "Feasibility").

*Replayed 2026-12-10:* the first round of pieces against OrthoStreamXP 2.1.1 again, under
the same harness and the same loading boundary. The causes, the options weighed and the
second round are in the plan ("The replay of 2026-12-10"); this is the summary.

| Row (ref1, cold) | OrthoStreamXP 2.1.1 | AutoOrtho, round 1 | Now | The next piece (plan item) | Outlook |
|---|---:|---:|---|---|---|
| Waits, total / in flight | 1,056 / 992 s | 459 / 309 s | ahead | | ahead |
| Waits on the loading screen | 64 s | 150 s | behind | the start warm from the first level-0 read, finest and nearest first, in the live lane; levels 0 to 2 whole during the start (5) | level at 50 to 75 s; ahead needs host rotation or the idle-gap warm |
| Read p50 / p99 / slowest | 0.31 / 368 ms / 6.3 s | 0.13 / 89 ms / 3.2 s | ahead | | ahead |
| Read p95 | 9.6 ms | 19.8 ms | behind | level-0 rows built in parallel (3) and the cache file's levels in live tiles (4) | ahead, about 3 to 4 ms (modelled) |
| Opens, unread p95 / total | 0.82 ms / 16.7 s | 3.58 ms / 59.1 s | behind | no Python callback per open on Windows (2) | level; a lead needs one more measured piece |
| CPU | 1,789 s | 1,867 s | 4 % behind | the in-process downloader as the default (6), cheaper diagnostics, then pooled build buffers (8, 9) | ahead, about 1,350 to 1,570 s |
| Memory median / peak | 2.17 / 4.05 GB | 2.16 / 2.53 GB | tied / ahead | the kept-after-build tiles held to their budget (1) | ahead, about 1.88 GB median |
| Written | 20.1 GiB | 26.7 GiB | 33 % behind | the cache file's levels in live tiles, so level stores consume their images (4); rows written once (8) | ahead, about 18.6 to 19.2 GiB |
| Read from disk | 18.7 GiB | 21.9 GiB | 17 % behind | the same (4, 8) | ahead, about 16.5 GiB |
| Downloaded | 9.44 GB | 10.39 GB | 10 % behind | no ZL12 (7); then the level-1 skip, margin and lead, sized by new counters (10) | behind at 10.2 GB after round 2; about 9.4 GB with item 10 |
| Quality | 6 stand-ins on wanted levels | 0 | ahead | | ahead |

*Replayed 2026-12-15:* OrthoStreamXP 2.2.1 (released 2026-12-14) and our versions R4 and R5 on
ref1, cold, same harness. Agreed with the user: 2.2.1 is the version to beat. R4 and R5
ran with two switches on that are off by default in the code (`AO_PAGING_TIGHT`,
`AO_CORRIDOR_DROP_REST`). Causes and details are in the plan ("The night and day of
2026-12-15"). Memory and disk in GiB, downloads in GB:

| Row (ref1, cold) | OrthoStreamXP 2.2.1 | AutoOrtho R5 | Now | The next piece |
|---|---:|---:|---|---|
| Waits, total / in flight | 1,115 / 1,081 s | 176 / 111 s | ahead | |
| Waits on the loading screen | 35 s | 65 s | **behind** | the idle warm (built, off by default) |
| Read p50 / p95 / p99 | 0.34 / 18.5 / 374 ms | 0.13 / 3.2 / 34 ms | ahead | |
| Slowest read | 6.4 s | 5.7 s | ahead, by little | |
| Reads over 1 s in flight | 74 | 2 | ahead | |
| Opens, unread p95 / total | 0.79 ms / 17.1 s | 0.53 ms / 10.3 s | ahead | |
| CPU | 2,154 s | 1,413 s | ahead | |
| Memory median / peak | 2.19 / 3.80 | 1.76 / 2.30 | ahead | |
| Written | 20.1 | 18.5 | ahead | |
| Read from disk | 19.0 | 19.7 | **behind, 4 %** | DSF files read only as far as needed (in R6, about 1.0 less) |
| Downloaded | 9.48 GB | 9.75 GB | **behind, 3 %** | fewer prefetched images that are never read (22,699 on R5, about 0.4 GB); not designed yet |
| Quality, wanted levels not real | 4 of 13,326 | 0 of 346 (Python reads only) | ahead | |

*R6, the same day:* the fixes for those rows (`c9333f5d`, local) on the short replays
only. On ref1's loading screen alone, runs in turn: R6 with the idle warm 27.6 to 31.3 s,
OrthoStreamXP 2.2.1 33.9 to 38.5 s, R6 without it 50.4 to 55.3 s, R5 61.6 to 62.2 s. The
idle warm costs 0.14 GB of downloads. Disk reads there fell from 1.15 to 0.74 GB
(decimal; 2.2.1 0.69). ref1 has not run on R6, so the disk-read row is expected ahead but
not measured.

*R7, 2026-12-15* (`6499f265`, local). Smoke and all nine loading runs had no
read errors. R7 averaged 28.6 s against R6's 29.8 s with idle warm. The full
cold ref1 finished with 75,277 reads and no errors. The last column compares
against the earlier cold ref1 for OrthoStreamXP 2.2.1.

| Row | R7 | 2.2.1 | State |
|---|---:|---:|---|
| Wait, loading / flight, s | 30.4 / 43.7 | 35 / 1,081 | ahead |
| Downloaded, decimal GB | 9.29 | 9.48 | ahead |
| Disk reads, GiB | 47.0 | 19.0 | behind |
| Disk writes, GiB | 20.3 | 20.1 | behind |

All other previously leading performance rows stayed ahead. The quality
samples still differ. See [the comparison and I/O breakdown](orthostreamxp-gap-plan.md#cold-ref1-on-r7-1613-to-1817-local).
The experimental settings are still off by default.

*R8, 2026-12-15* (`b35fa0ff`, local). Cold ref1 finished with 75,277 reads
and no errors. Reads fell to 18.31 GiB and writes to 18.66 GiB against
19.01 and 20.08. Downloads stayed ahead at 9.28 GB and loading at 31.8 s.
Median memory trailed by 3.91 MiB. In-flight wait rose from R7's 43.7 s to
130.7 s. See [R8 results](orthostreamxp-gap-plan.md#r8-cold-ref1-1954-to-2158-local).

*R9, 2026-12-16* (`dd256065`, local). Four experiments are built and off
by default. All 197 Windows test files were checked with no new failures
against R8. The 39 Linux files passed with five skips. The frozen bench
uses `autoortho-p12b`. See [R9 implementation and local checks](orthostreamxp-gap-plan.md#r9-implementation-and-local-checks).
[R9 smoke](orthostreamxp-gap-plan.md#r9-smoke-against-r8-on-2026-12-16) had
no read errors or reads over one second. Total wait, CPU and memory were
higher than R8. The sample never exercised early rows.

*R9c, 2026-12-16* (`25c64541`, local). The brokers accounted for 79% of
the original smoke CPU difference. Trace-only repeats showed a much
smaller gap. A seeded approach exposed premature cache refusals. The fix
keeps the existing budget. Windows had no new failures against R9 and
the selected Linux files passed. Smoke and the approach passed. On cold
ref1, flight wait fell to 62.0 s, one read exceeded a second and the
trace recorded zero stand-ins. Median memory was 1.959 GiB. This was
one run with three R9 switches on and late tracing off. See
[R9c results](orthostreamxp-gap-plan.md#r9c-variation-and-cold-ref1-on-2026-12-16).

*R10 investigation, 2026-12-16.* R9c remains the baseline. The
[analysis and proposed work](orthostreamxp-gap-plan.md#r10-investigation-and-proposed-work)
use saved reads and an isolated Windows DLL test.

| Open measurement | R9c | 2.2.1 | Target |
|---|---:|---:|---:|
| Loading reads over 100 ms | 76 | 37 | ≤36 |
| Loading p99 | 87.428 ms | 25.713 ms | <25.713 ms |
| Busiest process median threads | 238 | 144 | ≤143 |

The same 520 follow-up reads on 53 textures requesting levels 1 and 2
account for 41 of the 76 slow reads and 119 of 191 at or above 25.713 ms.
Eliminating those waits alone would leave 35 over 100 ms, a narrow margin.
A native build requesting seven threads used 28 in isolation. Two temporary
callers could leave 54 helpers after exit. The replay did not record the
owner of each thread. Further reductions will be needed to reach 143.

*R10a and R10b, 2026-12-16.* The
[local checks](orthostreamxp-gap-plan.md#r10a-and-r10b-local-checks)
show that a seven-thread cap now holds through the native build. Twelve
temporary jobs left no extra helpers. R10b can prepare the next rows
of levels 1 and 2 from resident images during loading. It matched ordinary
read bytes in the tests. No new failures appeared in the full Windows
suite before the boundary adjustment. After it, 493 focused checks passed
on Windows and 491 on Linux with two Windows-only skips.

*R10 short replays, 2026-12-16.* The [17 completed runs](orthostreamxp-gap-plan.md#r10-short-replays-on-2026-12-16)
had zero read or scenery errors. The approach preserved all 23 seeded
textures' lower levels. R10b used all staged rows in the loading tests.

| Three cold loading runs per build, medians | R9c | R10a | R10b | 2.2.1 |
|---|---:|---:|---:|---:|
| Accumulated wait, s | 29.91 | 27.79 | 19.30 | 52.80 |
| Reads over 100 ms | 88 | 76 | 38 | 67 |
| Loading p99, ms | 95.80 | 85.91 | 32.96 | 46.46 |
| Busiest process median threads | 155 | 126 | 126 | 183 |

R10b leads these medians. It lost one round on reads over 100 ms.
The earlier 2.2.1 flight had 37 such reads, p99 of 25.713 ms and
144 median threads. R10b had 144 median threads on approach. R9c
remains the last full flight. All three full-flight targets are open.

*R10c, 2026-12-16.* The [19 short replays](orthostreamxp-gap-plan.md#r10c-short-replays-on-2026-12-16)
included three smoke runs, three alternating loading rounds and
four seeded approaches. All 138,185 reads completed without read
or scenery errors. No defaults changed.

| Cold loading medians | R10b | R10c original limit | R10c compact | 2.2.1 |
|---|---:|---:|---:|---:|
| Accumulated wait, s | 16.87 | 18.02 | 17.98 | 34.62 |
| Reads over 100 ms | 30 | 35 | 35 | 37 |
| Loading p99, ms | 33.04 | 31.00 | 34.48 | 28.96 |
| Busiest process median threads | 126 | 126 | 126 | 187 |

R10c avoided unused startup work on approach. Both variants had
138 median worker threads there. R10b had two nearby stand-ins
and two download timeouts in its first approach. Its repeat tied
R10c with the original limit within 0.05 s of accumulated wait.
All four retained the lower levels of all 23 seeded textures.

*R10d, 2026-12-16.* The [22 short replays](orthostreamxp-gap-plan.md#r10d-short-replays-on-2026-12-16)
had zero read or scenery errors. R10d built exact small levels during
idle time and moved the level-2 image budget to the first rows.
The original helper limit stayed in place. Both new switches default off.

| Cold loading medians | R10b | R10c | R10d level 3 only | R10d | 2.2.1 |
|---|---:|---:|---:|---:|---:|
| Accumulated wait, s | 17.85 | 18.62 | 13.41 | 10.36 | 44.84 |
| Reads over 100 ms | 33 | 39 | 28 | 19 | 55 |
| Loading p99, ms | 29.46 | 30.84 | 17.71 | 18.06 | 33.82 |
| Busiest process median threads | 126 | 126 | 126 | 126 | 191 |

R10d p99 ranged from 17.80 to 18.29 ms and one loading read exceeded
a second. Loading used more disk I/O than R10c. All 1,894 classified
texture/level pairs per run matched both controls in the final cache.
R10d's approach had the shortest accumulated wait but the highest
single wait and median memory. One texture each on R10b and R10d
had lower levels regenerated from full detail. All ten completed
level-0 payloads matched across builds. See the plan for quality
coverage and the pixel comparison.

*R10d interrupted ref1, 2026-12-16.* The user stopped the run
after 48.2 minutes. AutoOrtho shut down cleanly. The partial worker
trace had 301 stand-in reads and 21 reads marked with missing colour
across 46 textures. All seven textures with missing colour had
cancelled retries during an HTTP 500 burst. An offline test reproduced
a stranded live reader on both R9c and R10d. See the
[diagnosis](orthostreamxp-gap-plan.md#r10d-interrupted-ref1-on-2026-12-16).
There is no full-flight result. R9c remains the last completed ref1.

*R10e, 2026-12-16.* [Retry recovery](orthostreamxp-gap-plan.md#r10e-retry-recovery-on-2026-12-16)
passed 492 focused tests on each of Windows and Linux. Injecting a
500 and cancelling the owner stranded 14 readers on R10d. R10e
recovered all 14 in each of three failure sequences. Smoke and the
two-minute flight segment had zero read or scenery errors and no
read over a second. The seven textures with missing colour on R10d
matched R9c across all 70 saved levels checked. Neither short run
saw a live HTTP error. R9c remains the last complete ref1.

*R10e, 2026-12-17.* [Cold ref1](orthostreamxp-gap-plan.md#r10e-cold-ref1-on-2026-12-17)
completed all 75,277 reads without read or scenery errors. R10e leads
the original performance rows against the saved 2.2.1 flight. Median
worker threads fell to 141 against 144, while the whole tree used 193.
Loading p99 was 26.474 against 25.713 ms, with 47 reads over 100 ms
against 37. There was no missing colour. Four textures accounted for
all 52 lower-detail reads and 93% of the extra flight wait against
R9c. Ten image requests exhausted their retries. Two textures still
had substitutions when reopened 14 and 25 minutes later.

*R10f, 2026-12-17.* [Timeout recovery and loading](orthostreamxp-gap-plan.md#r10f-timeout-recovery-and-loading-on-2026-12-17)
passed 704 focused tests on each of Windows and Linux. The timeout
fix (`ef669c15`) recovered all ten coordinates in both controlled
failure sequences. Two overlapping reads waited once for the same
row. Exact imagery replaced the fallback on reopening. Smoke passed.
The level 1 experiment (`47ecbce9`, `AO_START_IDLE_WARM_L1_ROWS=1`)
reduced median loading wait from 10.631 to 10.024 s, reads over
100 ms from 21 to 15 and p99 from 20.173 to 19.307 ms. Loading cost
rose by 23.27 MB downloaded and 7.34 CPU seconds at the median.
Neither build repeated the one-second stalls. R10f beat the saved
2.2.1 p99 in two of three pairs.

*R10f flight checks, 2026-12-17.* [Affected segments and seeded approach](orthostreamxp-gap-plan.md#r10f-flight-checks-on-2026-12-17)
completed 10,525 R10f reads. No reported substitutions or waits over
one second. All 53 saved levels on the four previously affected
textures matched earlier clean builds. All ten requested level 0
textures matched across the two approaches. Each build rewrote
coarser levels on one seeded texture. Check visual consistency in a
real flight. R10f approach p99 fell from 65.85 to 61.80 ms, while the
maximum rose from 156 to 307 ms and peak memory rose by 0.079 GiB.
Keep the early level 1 row for the next candidate. Loading CPU was
90.28 s against 153.34 s in the saved 2.2.1 sample.

*R10f cold ref1, 2026-12-17.* [Full results](orthostreamxp-gap-plan.md#r10f-cold-ref1-on-2026-12-17)
cover all 75,277 reads. No read or scenery errors, reported
substitutions or reads over one second. All 54 saved levels on the
four previous timeout textures matched R9c. The six former loading
stalls each took at most 11.05 ms. Loading wait was 9.10 s, p99 was
16.988 ms and 16 reads exceeded 100 ms. The busiest process used
139 median threads. Keep the early level 1 row for testing. CPU was
1,160 s against 2,154 s and downloads were 9.268 against 9.479 GB.
Disk reads rose to 19.116 GiB against 19.015 GiB. Whole-tree threads
and page faults remain higher than on the competitor.

*R10f read attribution, 2026-12-17.* [Four loading probes](orthostreamxp-gap-plan.md#r10f-read-attribution-on-2026-12-17)
traced most of the extra loading reads to native DDS delivery and
whole-file loads. Keep the early row and all quality checks. A 32 MiB
buffer for recently saved level 4 and coarser bytes would cover
123–124 MiB of loading reads in the model. All 3,021 saved payloads
checked matched the full flight by SHA-256. Net savings and stability
with live reuse are untested.

*R11 short checks, 2026-12-17.* [Verification and sizing](orthostreamxp-gap-plan.md#r11-short-checks-on-2026-12-17)
on `7201dfce` found no mismatches in 181.34 MiB checked against
disk. Both 16 and 32 MiB stayed within their per-process page limits
and released memory under pressure. At 32 MiB process reads fell by
125.10 MiB on average during loading and 59.34 MiB on the affected
segment. Segment median and peak memory rose 7.59 and 53.58 MiB.
Loading wait rose 0.81 s and flight segment wait fell 1.61 s. All
82,914 accepted reads completed without errors or one-second stalls.

*R11 cold ref1, 2026-12-17.* [Full results](orthostreamxp-gap-plan.md#r11-cold-ref1-on-2026-12-17)
on `7201dfce` with the 32 MiB limit lead the saved 2.2.1 flight on
the original performance targets and all three R10 targets. Process
reads were 17.753 GiB against 19.015. The pool served 693.55 MiB.
All 75,277 reads completed without errors or one-second waits. No
reported substitutions. Median / peak memory was 1.812 / 2.149 GiB,
up 51 / 78 MiB on R10f. Flight peak fell by 22 MiB and the last
sample was 104 MiB higher. Whole-tree threads and page faults remain
higher than the competitor. Keep the 32 MiB setting for confirmation.

*R11 diagnostics, 2026-12-17.* [Six short checks and a builder test](orthostreamxp-gap-plan.md#r11-memory-and-build-diagnostics-on-2026-12-17)
found 10 hard faults among R11's 17.92 million faults. More than
99.6% of sampled thread states were waiting. Two overlapping builds
coincided with a 92 MiB increase, reproduced with a second native
builder. The recent-read pool emptied on each short run. Timing
determined which of two build paths produced the ten changed tails.
The finest levels matched. R11 loading waits exceeded R10f in both
instrumented pairs. Keep the 32 MiB candidate for confirmation.

*R12b, 2026-12-18.* [Short validation](orthostreamxp-gap-plan.md#r12b-short-validation-on-2026-12-18)
covered earlier retries, a spare broker for stalled coarse imagery,
release of backed partial tiles and a single read for staged data.
All 123 controlled recovery checks passed. On copies of the 14 affected
textures, 25 requests restored all missing rows. R12b had zero read
errors, reported substitutions or reads over a second in 42,915 reads.
The ordinary runs did not exhaust retries. Loading wait and p99 were
higher on average. A brief native build peak occurred on both versions.

*R12c, 2026-12-18.* [Tracing the switch from cached to live reads](orthostreamxp-gap-plan.md#r12c-cache-to-live-investigation-on-2026-12-18)
found a queue-wide priority update on the read path. R12c limits the
update to the tile's outstanding downloads. The instrumented pair
reduced that work from 1,482 to 61 ms. Overall p99 rose in that pair.
Both ordinary pairs improved wait and p99 with faster HTTP responses.
Mean CPU rose 2.45 s and process reads rose 16.41 MiB. The 1,216
saved full-detail rows and 123 controlled recovery cases passed.
Leave speculative first-row preparation out of the trial.

*R12c cold ref1, 2026-12-18.* [Full flight and quality checks](orthostreamxp-gap-plan.md#r12c-cold-ref1-on-2026-12-18)
matched the schedules and returned lengths of all 75,277 reads.
Median RAM was 2.057 GiB and process reads 18.058 GiB. Both lead the
saved 2.2.1 measurements from the previous day. R12c served 43
substitutes on nine textures. Five reads exceeded a second. The
previously stalled open 99272 completed quickly, but open 90946
waited twice. All saved full-detail rows passed integrity checks.

*R12d, 2026-12-18.* [Short validation](orthostreamxp-gap-plan.md#r12d-short-validation-on-2026-12-18)
isolated two successful slow BI16 responses from the later BI17
failure. The spare broker kept exact output and cut both controlled
waits below 0.7 s. Recovery after tile release restored eight rows
matching R11. If both connections stall, the original wait can remain.

## Next action

*2026-12-18.* [Draft PR 544](https://github.com/ProgrammingDinosaur/autoortho4xplane/pull/544)
contains the R11 work. The [three cold ref1 flights](orthostreamxp-gap-plan.md#three-cold-ref1-flights-on-2026-12-17)
showed 79% less summed wait on R11 than 3.5.0, but 31 reads over a
second vs zero. R11 trailed 2.2.1 on median RAM and process reads.
**Use ref1 only** for this release comparison. Skip heli1 on both sides.

1. **Review the R12d short results.** Keep the 32 MiB limit. A flight
   still needs to check the count of long reads and substitutions,
   lag, early and late memory, process reads and writes, and the
   additional network cost. Record both successful probes and exact
   rows published, since the former alone can overstate coverage.
2. **Check the remaining recovery cases.** Track stalls affecting both
   connections, the other three R12c long reads that served substitutes,
   and recovery of higher mipmap numbers on reopen. Keep the thread,
   fault and kernel CPU measurements separate.
3. **Confirm shipped behavior.** Review the test switches against
   fresh and upgraded defaults. Repeat smoke after changes. Confirm
   the intended configuration on ref1 and check the competitor
   version before making release comparisons. Use back-to-back
   results for the release charts. A replay cannot establish simulator
   frame times.
4. **Review changes and release notes before merging.** Pushing the
   new changes, merging and publication are separate decisions.
   Merging into `develop` starts the public Unstable Release build.

The [3.6.0 technical debt register](3.6.0-technical-debt.md) tracks
thread and fault costs, the ZL13 storage policy, power use, validation
limits and deferred texture format work. Preserve image quality and
stability when revisiting these trade-offs.

### Before 2026-12-15

*2026-12-08.* Steps 1 to 3a are done. Gate 0 is final (the slow
flight heli1; prediction plan, "Gate 0 on heli1"): today's prefetcher is
patched, the planner is not built, and the sequence above is redrawn
(step 3a added; steps 4, 8 and 10 changed). Steps 3 and 3a are built, with
the simulator's numbers kept, and did in the replays and in X-Plane what they were
built for. On new ground most near reads are still `late`, which is step 6's work.

The last tests:

- *Flown 2026-12-07:* the flight under `smooth` over new ground. R18's fix, step
  3a's prefetcher and step 1c's native open all did what they were built for
  (ready share plan, "Step 1c"; prediction plan, "PF flown"). It found R19:
  memory cleanup passes that stop Python for up to 0.8 s (ready share plan).
- *Replayed 2026-12-08:* R19's fix. The cleanup's pauses are gone; the reads are no
  faster over the whole replay, and Python's own full collections stay.

- *Flown 2026-12-08:* the flight at the packaged settings ("Releases"). R20, R21 and R22 were found on
  it, fixed, and confirmed on a second flight the same day.

3.5.0 was released on 2026-12-09 ("Releases").

Since the release (2026-12-09): `main` is merged back into `develop`, and the
"Unstable Release" build no longer refuses its own name (`autoortho.spec`), with
pull request 542 (merged 2026-12-09).

Next, in this order. Problems reported from 3.5.0 come before all of it. The bar for
3.6.0 is the table in "3.6.0: ahead of OrthoStreamXP".

1. Step 6 (P3). Its design is decided (prediction plan, "P3 design": Gate B stays the
   bar) and stage 6a is built (2026-12-09, `fdddfc01` on `feature/build-ahead-levels`,
   pushed, no pull request yet). Replayed cold on ref1 and heli1 on 2026-12-09
   (prediction plan, "The ref1 replay of 6a"): levels 1 to 3 ready for 81 to 100 % of
   reads in flight, level 4 not (half the builder's jobs built level 5, which X-Plane
   never reads first). ref1 was replayed against OrthoStreamXP the same day. Four fixes
   followed (level 4, eviction, images that timed out, the `.ter` load-ahead on the
   loading screen), with R19's leftover and R23, committed on
   `feature/rare-collections-stretched-levels` (`c2a7a243`, pushed 2026-12-10 with what follows, no pull request). In order:
   1. the pieces for the next replay (orthostreamxp-gap-plan.md, "What goes into the
      next replay"), built 2026-12-09 with their tests and the harness's same-boundary
      splits, with B1 and B2 (decided by the user), reviewed and fixed (the plan's "Built
      and reviewed"); all at `4ec9b278`;
   2. the session of 2026-12-10 (done, 00:42 to 04:55, from the frozen copy
      `D:/ao-bench/autoortho-p4` at `4ec9b278`): a smoke run, ref1 with the builder on,
      and OrthoStreamXP's ref1 again with the same harness. Ahead now on waits, p50,
      p99, the slowest read, peak memory and quality. Behind on the loading screen, p95,
      opens, CPU (4 %), writes, disk reads and downloads (the table above). The builder-off
      and in-process downloader runs, and the heli1 pair, did not fit before 06:15;
   3. the second round (the plan, "The second round, and why"), in this order:
      - the kept tiles held to their budget;
      - no Python callback per open on Windows;
      - level-0 rows built in parallel, with the dead read-ahead fixed;
      - the cache file's levels installed into live tiles, with level stores
        consuming their images;
      - the start warm rebuilt;
      - the in-process downloader replayed for the default;
      - ZL12 dropped, with the counters the level-1 skip needs.
      Built and reviewed 2026-12-14 (the plan, "What the second round built"). The opens'
      real cause was found on the way: a filter on D: opens each file's folder, and each
      of those Python callbacks waited for the interpreter lock. Two of the three calls
      are gone, and aofast now answers the last one natively, so a texture open reaches
      no Python callback (lab: open p50 0.20 ms under load on D:, against 0.54 with the
      Python part alone and 0.11 on C:).
      Then a replay session: round 2 on ref1, the downloader run, and the heli1 pair;
   4. a flight by the user, then the pull request into `develop`.
   *Done 2026-12-14 and 15:* the round 2 replay and three corrected versions after it.
   The heli1 pair is still to run.
2. Steps 4 and 5 (T1, T2), in 3.6.0 (decided 2026-12-09). The plan found they are not
   what closes the writes: rows held and dropped (A1) and the complete store in place
   (A3) save the same texture bytes on today's format, and the image store is the larger
   part (B1, B2). They stay for the fsyncs and JSON parsing, one writer, and T3; their
   scope is to be decided again after the replay.
3. The release check: ref1 and heli1 replayed cold against OrthoStreamXP's current
   release, every row at or under it; then the notes for 3.6.0.
4. One comparison flight against OrthoStudio XP right after step 6, not at the end
   (proposed 2026-12-09): the performance plan's definition of done 1 to 4 has never
   been measured, and its result should decide whether steps 7 and 9 and the process
   count (definition of done 8) are worth their work.

*Decided 2026-12-06:* step 6 comes before steps 4 and 5, on today's
storage, and counts its own writes. Gate W opened on ref1 and stayed closed
on heli1 (the in-place plan, T0); it is read again on P3's writes.
