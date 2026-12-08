# Ready share plan: keep what was flown, and make an open cost nothing

Date: 2026-11-25. **Status (2026-12-02): the two flights are flown
(roadmap step 1), R14 is found, and step 1b is done: native reads are on
by default on Windows, and the trace and the replay tools are fixed
before P0. K1, K3 and K5 pass and the budget holds; K4 is just over its
target. K6 is decided: build the native open (S5) as K2's native answer
(roadmap step 1c). K2 stays open until it flies.** **2026-12-04: K4
reopened.** On the warm replays of the reference flight (roadmap step 2)
the open refused partial entries in flight that held the level X-Plane
read (R17). Fixed the same day. **2026-12-05: K4 closed** on a third
warm replay: every open that read in flight came from the cache, and
none was refused as too coarse. **2026-12-05: step 1c's design
proposed** (under K6). **2026-12-07: the native open flown: K2 closed.** It and
native reads are on by default on every system, in 3.5.0. R18 and R19 are fixed
(R19 replayed 2026-12-08). On the second flight 85 % of the textures came from the cache
file (0.6 % in flight 3 of 2026-11-25) and nothing was evicted. What
still costs is the open and release of a ready texture: 4 ms and 2 ms at
the median. That is not a fixed wait but a queue for the interpreter
lock while X-Plane opens a batch of textures from 16 threads (R14,
measured 2026-12-02), and no change to the Python open can bring it near
0.5 ms. The flights are recorded under "Implementation status",
2026-12-01; what is left is "What is left" at the end. Findings R7 to
R16 record what changed from the plan as first written.

Follows [hybrid-read-path-plan.md](hybrid-read-path-plan.md), which is
closed: a texture that is ready is now served at close to the speed of a
plain file. Comes before the building stages of
[prediction-plan.md](prediction-plan.md): that plan decides what to build
ahead; this one makes sure what was already built is still there the next
time, and that asking for it is cheap. Added 2026-11-26:
[in-place-texture-plan.md](in-place-texture-plan.md) proposes how a texture
is stored (one file, built in place). It changes nothing here: none of it
lands before the flights below, and it keeps K1's count and K3's and K4's
behaviour. [roadmap.md](roadmap.md) places every stage of the open plans
in one sequence and holds their state.

## The idea in short

Three flights over the same route on 2026-11-25 showed the fast read path
working and almost unused: 16 of 18,984 opens were served from the cache.
The reads are no longer the problem. Three things in front of them are:

| | Today | This plan |
|---|---|---|
| A route flown an hour ago | 89 % of its opens find nothing in the cache: the cache thinks it is full and evicts what the flight just stored | the cache counts the disk space it really uses, and holds whole routes |
| An open that reads nothing (85 % of all opens) | 5 to 7 ms of Python each, 2 to 4 minutes of X-Plane's loader threads per flight | well under a millisecond |
| A texture on the loading screen, or one a live read built | built again, though its levels are or were at hand | served from the cache file |

## What the flights showed

Central Mexico, max zoom 17 (8,192 px textures), WinFsp, read traces in
`D:\ao-traces\flight1..3.trace`. All 2,245 textures of flight 3 were also
opened in flight 1.

| | Flight 1 | Flight 2 | Flight 3 |
|---|---|---|---|
| Traced minutes | 26 | 25 | 7 |
| Texture opens | 31,326 | 48,316 | 18,984 |
| Different textures | 3,583 | 3,562 | 2,245 |
| Opens with at least one read | 4,543 (15 %) | 7,057 (15 %) | 2,578 (14 %) |
| Opens that read nothing | 26,783 | 41,259 | 16,406 |
| Time in opens that read nothing | 121 s | 254 s | 112 s |
| Opens served from the cache file | 0 | 4 | 16 |
| Cache entries evicted during the flight | 3,164 | 3,520 | 4,197 |
| Worker had the aircraft position | no | no | yes |

Why an open was not served from the cache in flight 3
(`dds_direct_skip_*`): no entry 16,812; partial entry but no level named
(loading screen) 645; live tile already open 360; partial entry too coarse
99.

## Findings

Each names its evidence. R1 and R2 are new; R3 and R4 are F12 and F11 of
the prediction plan, measured here on a real flight.

**R1. The cache budget counts sizes that are not on disk.** A partial
entry is a sparse file: its nominal size is the whole texture (44.7 MB at
8,192 px), but only the coarse levels are written.
`DynamicDDSCache._entry_disk_size` and
`DiskBudgetManager._scan_dir_size` both add up `st_size`. After flight 3
the cache held 581 entries: 22.6 GB by that count, against a DDS budget of
24 GB (80 % of `file_cache_size` = 30), and **1.5 GB on disk**. The 462
partial ZL17 entries alone count as 19.25 GB and use 0.05 GB. So the cache
is always "full", and every store evicts about 60 entries to "free"
2.5 GB that were never used: 4,197 entries in the seven traced minutes of
flight 3, more than the flight has textures. A route cannot stay.

**R2. 85 % of texture opens read nothing, and each costs 5 to 7 ms.**
X-Plane (or Windows on its behalf) opens every texture about seven times
without reading, each held about 1 ms, beside the one open that reads.
Each of them runs AutoOrtho's whole open: the load-ahead note, the cache
lookup, and for a texture not in the cache `TileCacher._open_tile`, which
creates a live tile, all in Python with X-Plane's other loader threads
taking turns. Median 4.6 ms in flight 1 and 6.7 ms in flight 3; the opens
that do read took 0.4 and 4.8 ms. Per texture that is about 40 ms of
waiting before its first byte: as much as all the reads of a ready
level-0 texture took through Python, with eight readers, before the
hybrid plan (41.8 ms). Not known yet: what makes these
opens (an attribute query that WinFsp turns into open and release, or
X-Plane's own probing), and whether Linux and macOS see them.

This is what gate C of the hybrid plan was reaching for, measured on the
wrong opens: it timed the opens of ready textures and never looked at the
ones that read nothing.

**R3 (prediction F12). Partial entries are not served on the loading
screen.** A partial entry is served only at the level the paging model
names, and with no camera it names none. In flight 3, 2,142 of the 2,578
opens that read happened in the first 75 s, before the first position:
the loading screen is where most textures are read, and there every
partial entry is refused (645 opens, and far more once R1 lets entries
stay).

**R4 (prediction F11). Levels a live read builds are often not kept.** On
the synthetic replay the warm pass found entries starting at level 4
where the cold pass had read level 1 (106 of 239 opens). 99 opens in
flight 3. Likely cause: `Tile._try_incremental_dds_store` keeps only
levels whose whole buffer was built, and level-1 reads are answered by
row-range builds that never complete a level. To confirm before fixing.

**R5. The ready share was measured over the wrong opens.**
`read_trace.summarize` divides ready opens by all opens. With 85 % of
opens reading nothing, a flight where every texture came from the cache
would still show about 15 %. The share must be over opens that read, and
given for the loading screen and the flight apart.

**R6. A complete texture at zoom 17 is 44.7 MB.** The 24 GB budget holds
about 550 of them, a quarter of this route. That is real disk space, not
an accounting error, and R1 does not change it. X-Plane reads most
textures only at coarse levels, so a route is mostly partial entries of
about 0.1 MB; the complete ones are the textures under the aircraft. What
to evict first when the real budget is reached (level 0 of far-away
textures before any coarse level) is item 9 of the prediction plan; here
only the count is fixed.

### Added by the review of 2026-11-26

**R7. An open that reads nothing waits; it does not work.** The same
traces, with the opens that read nothing split by how many other opens
were in flight when each began (median time):

| | Flight 1 (worker idle) | Flight 3 (worker building) |
|---|---|---|
| Alone, tile already in memory | 0.24 ms (6,275) | 3.7 ms (1,266) |
| Alone, creates the tile | 1.0 ms (785) | 6.0 ms (101) |
| 2 to 4 opens in flight | 2.4 ms | 6.4 ms |
| 5 to 16 opens in flight | 6.1 to 6.7 ms | 6.9 ms |

The open's own work is a quarter of a millisecond, one millisecond when
it creates the tile. 87 % of the time is in opens of a texture whose tile
already exists (104 of 121 s in flight 1, 98 of 112 s in flight 3), so
the tile's constructor is not the cost. The rest is waiting for a turn:
the open is a Python callback, and with sixteen file system threads, or
with one busy builder thread, each waits about one interpreter switch
interval (5 ms by default; nothing in the repository sets it). That it is
the interpreter lock and not `tc_lock` is an inference from these
numbers: flight 3's opens wait 3.7 ms with no other open in flight. To
confirm (K0).

What follows: removing work from the open (both designs of K2 as first
written) cannot bring it under 0.5 ms while the open is still a Python
callback. See K2.

*Corrected the same day by the replays ("Implementation status", K2):
the opens do wait rather than work, but not for the worker's
interpreter. The same opens cost 0.02 ms in a replay with the builders
busy, and a shorter switch interval changes nothing. What is left is
R13.*

In flight 3, 14,637 of the 16,412 opens that read nothing (102 of 112 s)
came before the first position: this is loading-screen time.

**R8. The cost in R2 is a lower bound.** Only `open` is timed. `release`
is recorded without a duration and `getattr` is not recorded at all, and
each is a Python callback that waits the same way; the file system calls
`getattr` at least once for every open. The 121 to 254 s per flight count
one of three or more callbacks.

**R9. The trace cannot tell which open a read belongs to.**
`read_trace.summarize` pairs by path: a read counts for the last open of
its path, and the first release of that path ends the pairing. Several
opens of one path overlap in the traces (three within 6 ms at the start
of flight 3), and every live open returns handle 0, so `release` cannot
say which open it ends. The 85 % is therefore approximate (it cannot be
far off: 8 to 10 opens per texture against about 1.2 that read). The
trace has no process id either, so X-Plane's opens cannot be told from an
antivirus's or the indexer's.

**R10. Eviction by real size would delete what costs nothing.**
`evict_lru` deletes entries oldest first until it has freed enough bytes.
Once sizes are real (K1) a partial entry frees about 0.1 MB, so a pass
that must free 2.4 GB (10 % of the budget) deletes every partial entry
older than about the 54th-oldest complete texture: thousands of entries,
for nothing. The route would be lost again every time the cache really
fills, which at zoom 17 is after about 550 complete textures.

**R11. Every mount worker keeps its own count.** Each worker builds its
own `DynamicDDSCache` and `DiskBudgetManager` over the same folder
(`getortho.start_predictive_dds`), counts what it found at start and then
only what it stores itself, each against the whole budget. With nominal
sizes this was hidden by constant eviction. With real sizes, N workers
can together hold more than the budget, and one worker evicts by an order
that knows nothing of what the others read. On Windows and Linux the
parent serves several mounts from one shared worker ("Serving N mounts
from one shared worker"), and this PC has one mount, so this is a
question for macOS, where each mount has its own worker. Not checked
yet: whether anything scans again.

**R12. The cache will hold a hundred times more entries.** 581 today;
about 3,500 per route once they stay, three files each. The start scan
reads every `.ddm` in every worker, K1 adds one system call per sparse
file, and Windows Defender looks at each file. Nothing here has been
measured above a few hundred entries.

**R13. Every open with no cache entry called the parent process.**
`DynamicDDSCache._bump` counted with `inc_stat`, which in a mount worker
is a call to the parent's statistics store, and since `447c5a59` all of
a worker's calls share one connection, one at a time. `open_direct`
counts why it refused on every open: 16,812 such calls in flight 3, each
made from a file system thread that then waits for its turn again. This
is at least part of why an open alone took 3.7 ms in flight 3 and 0.24 ms
in flight 1, where the connection was lost and counts stayed local. Fixed
with K1 (the cache now counts through getortho's batched counter). Not
measured yet how much of R7 it explains; other calls to the store on the
open path, if any, are to be looked for with K0's timings.

**Smaller.** *Corrected 2026-11-26:* the default `dds_budget_pct` is 80,
as on the PC of these flights (the config template in `aoconfig.py`). The
40 first reported here was only the literal `getortho` falls back to when
the setting is missing, which it never is; that literal is now 80 too.
K1's "done when" does not
need two flights at first: replaying `flight3.trace` twice against a
running mount shows whether entries stay.

**Fixed on the way, for the record.** The worker lost the parent's
statistics store, and with it the aircraft position, in every flight
(`447c5a59`). Native builds were stored 16 bytes short and never served
(`fff86acd`); the 45 complete entries now in the cache are whole.
Entries stored short before that fix are refused until evicted; no repair
is planned.

### Added by the flights of 2026-12-01

**R14. With native reads on, the open and release of a ready texture
queue for the interpreter lock.** Flight B (numbers in "Implementation
status", 2026-12-01): 32,836 native opens at 4.0 ms median and 7.6 ms
p95, and their releases at 2.1 ms median, 73 s of release alone. Opens
answered in Python with no entry cost 0.4 ms. The native opens are cheap
most of the time (0.4 to 0.6 ms in most two-minute windows) and slow in
the windows when X-Plane loads a batch of scenery (4 to 6 ms), which is
when most opens happen.

*As first read (2026-12-01), wrong:* counted against the opens in flight
alone, the cost seemed to stop at about 4.5 ms, like one wait of a fixed
length: the interpreter lock taken back after a ctypes call, up to one
switch interval (5 ms). The fix proposed then (`ctypes.PyDLL`) would not
have helped.

*Measured 2026-12-02,* on the flight B trace and on a lone mount worker
over a copy of the flown cache, with 1 or 16 threads opening and closing
ready textures as fast as they can (served natively, as in flight;
tracing off unless said):

- **It is a queue.** Counted against every callback in flight (getattr,
  open, read, release), a native open alone took 0.44 ms median in flight
  B; with 2 or 3 others 0.8 ms, 4 to 7 1.5 ms, 8 to 15 2.7 ms, 16 or more
  4.7 ms. 70 % of the native opens (22,764) had 16 or more callbacks in
  flight. Releases: 0.07 ms alone, 3.1 ms with 16 or more.
- **The queue is the interpreter lock.** 16 threads: 4.4 ms per open,
  3,590 open-release cycles a second, and the worker's user time is one
  core (0.94): about 0.26 ms of Python per cycle, and 16 waiting threads
  times that is the 4.4 ms. One thread: 0.52 ms, 1,830 cycles a second.
- **Not the switch interval.** `AO_SWITCH_INTERVAL_MS=1`: 3,594 cycles a
  second, 4.40 ms. No change.
- **Not one lock of ours either.** Stack dumps show most waiting threads
  at `disk_texture._files_lock`, which `_acquire_file` holds across the
  file's open and `fstat`. Opening outside the lock: 3,842 cycles a
  second and 4.1 ms, user time still one core. 7 %; not kept.
- **Python cannot reach the target.** A plain file passed through the
  same mount, with no texture work at all, does 8,973 cycles a second and
  1.7 ms per open with 16 threads, user time again one core: the
  callback layer alone (mfusepy and its ctypes callbacks) costs about
  0.1 ms of interpreter time per cycle. An open that did nothing of its
  own would still take about 1.7 ms in a burst, against K2's 0.5 ms.
- Where a ready open's time goes with one thread (py-spy): the two
  `os.stat` calls of `_direct_info` 44 %, the cache file's open 16 %,
  `NativeReads.register` 12 %, the rest small. The stat and open calls
  release the interpreter lock: they lengthen an open, they do not make
  the queue.
- The trace itself takes a third of the throughput (R16).

So the empty callbacks of a ready texture have to be answered without
Python: K2's native answer, which is S5 (K6).

**R16. The read trace takes a third of the callback throughput.** The
same 16-thread run with `AO_READ_TRACE` on: 2,427 cycles a second and
6.6 ms per open, against 3,586 and 4.4 ms without. Its writer thread
encodes each event as JSON under the interpreter lock, in the same queue
as the callbacks. Traced flights overstate open and release times in
bursts by about that much: flight B's 4.0 ms median would be nearer
3 ms untraced. The trace gets cheaper before P0, or each traced run
records what the trace cost. *Done 2026-12-02:* the callbacks append to a
deque and the writer wakes ten times a second; `getattr` no longer asks
for the caller's pid (a foreign call). The same run: 3,184 cycles a
second against 3,575 untraced, 11 % (was 32 %).

**R15. Found by an outside review of 2026-12-01, checked against the
code.**

- **The trace counts every native open as one that read.** Native reads
  write no `read` events, so `summarize` counts an open answered natively
  as reading whatever it did. `empty_open_ms` then holds only the opens
  answered in Python, and K2 would look met when it is not. K2 is judged
  below on all open and release time. The trace needs a count of the
  native reads per handle, written at release. *Done 2026-12-02:* each
  native slot counts its reads (aofast 1.2.0, `aofast_unregister_counted`),
  the release carries `native_reads`, and open, read and release carry
  the handle, so `summarize` pairs them exactly and counts an open native
  code answered nothing for as one that read nothing.
- **Two cache stores could leave metadata that lies.** `store` and
  `store_incremental` replaced the `.dds` file outside the texture's
  lock; only the `.ddm` write was locked, and `store_incremental` did not
  merge the latest `populated_mipmaps` under it. A whole-texture store and
  a level store of one texture at the same time could leave a `.ddm` that
  names levels the file does not hold, served as zeros. Fixed 2026-12-01
  (see "Implementation status").
- **The level store of K4 ran on the read thread.** With zstd on it
  decompresses and compresses the whole texture. The flights show no tail
  from it (live reads over flight A's ground: p99 89 ms, max 277 ms), but
  it is the read X-Plane waits for. Moved to a background thread
  2026-12-01.
- **The start scan deleted files a store had just written.** It removes a
  `.dds` with no `.ddm` beside it, and a store writes the `.dds` first.
  Now it leaves files younger than a minute.
- **The replay's counters and errors.** `replay.py` subtracts `STATS`
  lines read from the log across restarts, so the recorded passes show
  negative counts; the two "every CPU busy" passes had 1,605 and 5,116
  read errors, which nothing reported. Their medians in the K2 table below
  are not evidence, and "CPU pressure is not it" is withdrawn. To fix
  before P0 (roadmap step 2), with the sampler's baseline when attached
  and the trace's missing `.ter` and `.dsf` opens. *Done 2026-12-02:*
  `replay.py` reads the counters of the latest app session only, records
  no counters and fails the run when the app restarted or a counter went
  down, and fails on any texture open or read error (scenery errors are
  counted apart); `compare.py` refuses failed runs. The sampler counts a
  process that was running when it attached from its first sample. The
  trace records `.ter` and `.dsf` opens and releases.

### Added by the reference flight of 2026-12-04

The prediction plan's reference flight, ref1 (roadmap step 2): flown cold,
then replayed twice against the cache it filled. Files in
`D:\ao-traces\ref1`; numbers under "Implementation status", 2026-12-04.

**R17. In flight the open refused partial entries that held the level
X-Plane read.** In the second warm replay 1,339 of the 9,315 opens that
read in flight went to a live tile. For 1,292 of them the cache entry had
not changed since before the replay (1,194 since the cold flight) and
held exactly the level X-Plane then read. Every live open had a counted
skip, most of them `dds_direct_skip_partial_coarse` (2,475 in the
session): the open asked the paging model for the level an entry must
start at (`_partial_direct_level`), and the model asked for one finer
than the entry held. The live tile then built the level X-Plane read and
nothing finer, so the entry never grew: the same 1,271 opens went live in
both replays. The partial opens that were served fell back to a live
tile 4 times in 58,522, all on the loading screen. Served from the
cache, the ready share in flight would have been about 99.5 % instead of
85.6 %, and K4's count of opens refused as too coarse 14 % (1,339 of the
9,315 that read) instead of under 5 %. Replaying the model offline at the
flown positions did not reproduce the finer guesses for any constant from
4,570 to 10,917 and leads of 0 to 60 s; the constant and lead the worker
used are not recorded. Flight B of 2026-12-01 (6.0 % refused as too
coarse) was put down to levels not kept and left to P3; it was not
checked against what the entries held, and R17 is the likelier cause.
*Fixed 2026-12-04:* partial entries are served in flight from what they
hold, as on the loading screen (K3). The margin is gone. *Confirmed
2026-12-05* on the third warm replay: 9,319 of 9,319 opens that read in
flight came from the cache, and none fell back to a live tile.

**R18. Levels built with missing colour are never kept.** In the cold
flight the chunk budget ran out 208,303 times before the chunks came
(`chunk_budget_exhausted_local_fallback`), and 16,245 coarser levels were
built with missing colour (`lower_mipmaps_built_with_missing_color`).
Such levels are rightly never stored (`_try_incremental_dds_store` skips
them), so the first warm replay built them again from real chunks: it
downloaded 2.6 GB, against 0.3 GB in the second, which built none. Its
loading screen waited 142 s on live tiles; the second waited 1 s. The
first warm pass over a route flown short of bandwidth finishes the cold
flight's work. Nothing to change here: fetching ahead is the prediction
plan's. *Reopened 2026-12-05:* B0's replays of ref1's own windows, on the
same line, built 9 such levels on `load` and 18 on `cruise-cold`, against
16,128 and 2,076 to 3,194 on this branch (performance plan, "Baseline B0:
rounds 1 and 2"), and a slow flight showed them as dark distant textures.
So it is not bandwidth alone; to be found.

*Found 2026-12-05: the base level waited for nothing under `smooth`.* A
header read of a new texture builds its base level (one low-zoom chunk;
`_ensure_base_mipmap`), which every coarser level and every stand-in is
made from. That build got the far band's wait *in flight*
(`wait_seconds(FAR, starting=False)`), on the loading screen too, and
`smooth` makes it 0 s. In flight the row wait (`get_maxwait`, the near
band's) is 0 s as well. On a cold cache the chunk is never on hand that
fast: the native builder found none ("Only 0/1 chunks ready for mipmap
5"), and the Python one painted the base and every coarser level, about
8 per texture, in missing colour. X-Plane keeps them until it opens the
texture again. B0 has no policy: its base waits `far_wait_seconds`,
0.5 s. The logs (`Budget exhausted, will build mipmap N with
missing_color` where N is the base level, and
`native_mipmap_threshold_miss`):

- `load`, B1 under `smooth`: all 1,984 new textures at their first read,
  1,984 threshold misses, 16,128 to 16,218 levels (8.2 a texture). B0:
  none, and 0 or 1 threshold miss.
- ref1's cold flight (flown under `smooth`): the same 1,984 on the
  loading screen (12:36 to 12:37) and 16,245 levels, which is all of
  them. The 5,440 base builds in flight had no budget either, but the
  chunk was always on hand. The 208,303 exhausted budgets are `smooth`'s
  reads in flight filled from lower zooms, as designed
  (`mm0_served_missing_bytes` 0).
- `cruise-cold`, B1 under `smooth`: 2,390 base builds with no budget,
  434 and 344 of them with no chunk on hand: 3,194 and 2,076 levels.
- The user's flight of 2026-12-05: 1,984 at 22:19 to 22:20 while X-Plane
  loaded the flight, 16,200 levels.

So it was not bandwidth, and not the prefetcher's gap (the prediction
plan's "The cold flight ran short" says otherwise). Under `balanced` the
base already waited 0.5 s, as in B0, and B1's rerun at `balanced`
(2026-12-07, without this fix) showed B0's counts on `load`: 0 and 9 levels.
On `cruise-cold` it built 0 and 92.

*Fixed 2026-12-05:* the base level waits for its chunk under every
policy, up to `wait_bands.base_wait_seconds()`: the configured
`far_wait_seconds` (0.5 s), never less, longer under `quality`. It holds
for any build of the base level while it is not built (the header read, a
far read of the coarse tail, a read of part of the base level), whatever
the read's own budget, and only for it: a finer level in flight under
`smooth` still waits for nothing. A chunk in memory or on disk costs no
wait. `balanced` and `quality` do not change. What it costs: under
`smooth`, the header read of a texture whose base chunk is not yet
fetched waits up to 0.5 s in flight (none in ref1's flight; 344 to 434
reads on `cruise-cold`). New counter `base_level_wait_floor`: base builds
whose budget was raised. Tests in `test_base_level_wait.py`.

*Confirmed 2026-12-05* on one `load` replay under `smooth` with the fix
(B1's trace, line and config, run apart from the frozen bench in
`D:\ao-bench\r18`):

| | B0 (2 runs) | B1 (2 runs) | Fix |
|---|---|---|---|
| Levels in missing colour | 0, 9 | 16,218, 16,128 | **0** |
| Base builds with no chunk on hand | 0, 1 | 1,984, 1,984 | 0 |
| Time to the last read, s | 167.2, 139.0 | 140.8, 138.9 | 138.9 |
| Header reads, mean | | 6 ms | 41 ms |
| Reads p95, max | 204 / 153 ms, 39 / 0.5 s | 293 / 154 ms, 4.2 / 2.6 s | 77 ms, 0.4 s |
| Reads that wanted a level, served real | 347, 347 | 189, 200 | 335 |
| CPU, all; the worker | 130 / 129 s; 101 s | 110 / 103 s; 84 / 81 s | 131 s; 111 s |

- The floor raised all 1,984 base builds, and every chunk came within
  it. The header reads' wait (82 s in all against 12 s) runs on
  X-Plane's loading threads side by side: the load took no longer.
- The worker's extra CPU is mostly kernel time (59 s against 37 s): the
  base levels are real now, so they are stored (5,948 level writes
  against 4,047), as B0 did. B1's lower CPU on `load` in rounds 1 and 2
  was partly this defect.
- 17 near reads instead of 23: 8 reads fell in the middle band instead
  (the replay's timing); every mipmap-0 byte was exact, as in every run.

### Added by the flight of 2026-12-07

**R19. A memory cleanup pass stops all of Python for up to 0.8 s.** On the first
flight 28 reads took over 1 s (39 an hour, against 3 an hour on ref1), and 25
opens took over 0.7 s. 25 of the 28 reads and all 25 opens came within 10 s of an
eviction pass (31 % of all reads did). The position sampler, a thread of the
worker that has nothing to do with textures, was more than 0.4 s late 32 times,
28 of them within 3 s of a pass (7 % of its samples were). The cause is the
full `gc.collect()` in `_release_memory_to_os` after every pass, and a second
one in `_evict_batch` after more than 50 tiles: it walks every object of every
live tile and holds the interpreter lock. It also ran whenever 8 finished
tiles were dropped. The slowest read, 4.2 s, is more than one such stop and is
not explained. 3.4.3 has the same code. It shows under `smooth` in new
areas, because the worker then runs at the memory limit (median 6.4 GB, peak
7.8 GB, limit 8 GB).

*Timed and fixed the same day.* In a process with the scenery index and tiles of
256 images each, a full collection takes 0.19 s at 500 tiles, 0.53 s at 1,500 and
1.1 to 1.3 s at 3,000 (the most the worker keeps). It had nothing to do: closing
200 tiles freed 1,044,400 objects by itself, and the collection after it found
none. The cleanup now collects only young objects (`gc.collect(1)`, under 0.1 ms
there). `test_eviction_pause.py` checks that a closed tile is freed without a
collection and that the cleanup asks for no full one.

*Replayed 2026-12-08*, the B0 cruise on an emptied cache, `smooth`, a 5 GB memory
limit, idle PC, one run each, the fixed code first because the second cold run
downloads faster (17,249 reads, no errors in either; `D:/ao-bench/r19`):

| | fixed | before |
|---|---|---|
| cleanup passes | 21 | 22 |
| collections by the cleanup | 30, at most 2 ms | 29, 0.23 to 0.37 s, 9.0 s in all |
| Python's own full collections | 13, up to 0.38 s, 3.2 s in all | 9, up to 0.35 s, 1.8 s in all |
| callbacks over 0.3 s / over 0.5 s | 7 / 0 | 8 / 1 |
| X-Plane's reads, median / p95 / longest | 7.5 / 46 / 432 ms | 7.6 / 44 / 665 ms |
| memory of all processes, median / peak | 4.5 / 5.8 GB | 4.15 / 5.7 GB |
| CPU | 436 s | 418 s |

- The cleanup's pauses are gone, and what they did was nothing: the full
  collections after a pass freed at most 13 MB.
- The reads are not faster over the whole replay, and it did not show the flight's
  reads over 1 s, with or without the fix. So the fix removes one cause of long
  reads; that the flight's are gone is not shown.
- Python still runs full collections of its own. They grow with the loaded
  tiles (0.06 s at the start, 0.38 s at the end), and 6 of the 7 callbacks over
  0.3 s in the fixed run came during one. Together they found 1,055 objects.
  Making them rare (`gc.set_threshold` in the worker) is proposed for 3.6.0, not
  3.5.0: it needs a run of some hours that shows memory does not grow. Under
  `balanced` the worker holds less than half the memory, so they should be shorter.
  On the flight on Balanced (2026-12-08) none was noticed: the position came every second, with
  1.3 s as the longest gap. Pauses much under a second would not show there.
- The higher median memory is one run against one, and not explained.

The flight's reads were slower than ref1's for other reasons too: X-Plane read
3.1 times as many new textures an hour (higher and faster), and each cost 1.6
times the wait. R18's fix is part of that, since a new texture's base level now
waits for its image; how much is not measured.

**R20. A pale band along the south edge of distant textures.** Seen by the user on
the flight on Balanced (2026-12-08), as "yellower rectangles" that are gone closer by. From
the screenshot, one is 9.6 km long and 1.5 km high: one texture wide, its last 16 %.

When X-Plane reads a texture from level 2 or finer, the first read is followed by one of
the file's last 16 pages, and then by everything between (665 times by 11:46, 422
textures). In an 8192 px texture those pages start inside level 4 and hold its last
15.7 %. `read_pattern.classify` took them for X-Plane's chunk for level 5, which starts with
the tail of level 4, and so did not ask for level 4. If level 4 was not built yet, the bytes were
stretched from the base level and never read again. The base level is ZL12, which Bing has
from another season there (levels 0 to 4, ZL17 to ZL13, agree within 2 of 255), so the band is easy to
see. Nothing counted it, and nothing wrong is stored in the texture cache. 3.4.3 has the
same rule.

*Fixed the same day:* only a read that starts on a 64 KB boundary can have such a tail. On the flight
every other read that crossed into a coarser level did, with 128 bytes of the finer one. The rule
is in `read_pattern.py` (twice) and in `aofast.c`, so a library built before the fix fails
`test_classify_matches_python`. The new tests in `test_read_classifier.py` fail with the old
rule.

*Replayed the same day* (`D:/ao-bench/tailfix/bytes.py` and `packaged.py`): the reads of the
flight on a copy of its downloaded imagery without the texture cache, and level 4 as it
was served compared with the right one. Where the flight had stored level 4, the right one was the same
(589 times) or differed by less than 3 of 255 on average (53 times, textures built whole from level 0).

| | Opens | Band wrong | by more than 10 of 255 | by more than 25 |
|---|---|---|---|---|
| Old rule | 642 | 642 | 588 | 387 |
| New rule | 642 | 0 | 0 | 0 |
| The flight's packaged build, through its mount | 24 | 24 | | |
| The packaged build of `8580d005`, through its mount | 24 | 0 | | |

*Flown the same day* with the packaged build of `9ff65310` (roadmap, "The second flight on Balanced"): the
user saw no pale rectangles. X-Plane read the last 16 pages 641 times.

**R21. A finished texture is not saved while X-Plane has the older file open.** On the
flight on Balanced 17 saves failed with `WinError 5`. 12 of them were finished textures, of 169 (7 %).
Windows does not replace a file that is open, even when it was opened with delete sharing (tried).
The older file, with the coarse levels only, had been opened about 1.2 s before for X-Plane, and was
released 0.02 to 0.05 s after the attempt. Nothing is wrong on the screen and no file is left
behind, but the save is not tried again, so the texture is built again on the next flight.

*Fixed the same day* (the user's decision, for 3.5.0): a whole texture's save is tried again every 0.05 s for up to
2 s (`_put_in_place` in `dynamic_dds_cache.py`), with the texture's lock free in between. It runs
on the background threads that save and build, not on a read. Metadata is tried five times within 0.05 s.
Counters: `dds_cache_replace_retried` (saved at a later try) and `dds_cache_replace_refused` (given up). The tests
hold the older file open as X-Plane does, and fail without the fix on Windows.
In the packaged builds (`D:/ao-bench/tailfix/packaged2.py`), with six textures finished while the older file
was held open, the flight's build saved none of them and the build of `9ff65310` all six.
On the second flight of 2026-12-08, 12 saves went through at a later try and none was given up.

**R22. The flight report calls a good flight "Often blurry".** It counts a nearby read as
sharp only if every coarser level is built too (`real_from()`). X-Plane reads the fine level first, so the read
counts as blurry although its own bytes are right. The flight on Balanced got "sharp at
target: 26 % of nearby reads", and every byte of level 0 was real. The same count (`near_reads_standin`)
is on Home and feeds the automatic tuning, which changed nothing on this flight. 3.4.3 has
it too.

*Fixed the same day* (the user's decision, for 3.5.0): the level X-Plane asked for decides alone
(`_served_level_is_real`). The rule for level 0 is the same as before. A level above 0 that was filled with pixels
stretched from a coarser one was not marked anywhere, and would now have counted as sharp, so it
is marked when it is built (`_standin_mipmaps`). In a replay of 172 of the flight's opens, with all
imagery at hand and no stretched piece, the old rule counted 0 of 168 reads as sharp and the new one 168.

Shares of sharp reads from before and after the fix cannot be compared. The automatic tuning sees less
blur than before and should act less often; that is not measured.

On the second flight of 2026-12-08 the report said "Smooth flight", with 233 of 233 nearby reads and 4,109 of 4,109
reads in all counted as sharp. Other counters agree: no byte of level 0 came from a lower zoom, and no image was missing.

**R23. A level stretched from a coarser one is saved like a real one.** Found in the code while fixing
R22, and confirmed in a test. When the images of a level above 0 are late, it is filled from a coarser one, and
`_try_incremental_dds_store` saves it, because it leaves out only levels with missing colour. The
texture then stays blurry at that level on later flights. 3.4.3 has the same code. It is rare at
`balanced`: the flight of 2026-12-08 had one stretched piece in 46 minutes. It should happen more often under `smooth`,
which is not measured. The mark from R22 makes it easy to leave such levels out, but where the provider
has no imagery at that zoom the stretched level is the best there is and has to be kept. Proposed for 3.6.0.

## The plan

| # | Stage | What it buys | Size | Risk | Depends on |
|---|---|---|---|---|---|
| K0 | Measure the right things | the numbers every stage below is judged by | S | low | nothing |
| K1 | The budget counts disk space really used | routes stay in the cache | S | low | K0 |
| K2 | An open that reads nothing costs nothing | 2 to 4 minutes of loader time per flight | M | medium | K0 |
| K3 | Partial entries on the loading screen | the loading screen served from the cache | S | low | K1 |
| K4 | Keep the levels live reads build | second passes need no build | S to M | medium | K1 |
| K5 | Native reads on by default | the hybrid plan's gain for every user | S | low | CI libraries, K1 |
| K6 | Decide the native open (S5) | closes or opens the last stage of the hybrid plan | - | - | K1 to K3 |

K1 first: without it nothing else can be measured on a second flight. K2
is independent of the cache and can run beside it. K3 and K4 only show
once K1 lets entries stay.

### K0. Measure the right things

- `read_trace.summarize`: opens with reads, opens that read nothing and
  their total and median time; the ready share over opens with reads, for
  the loading screen and the flight apart (R5).
- The read trace's `open` event gains the open flags the file system
  passes, to tell an attribute probe from a real open if the driver lets
  them be told apart (R2). One short session with WinFsp's own debug log
  to see what X-Plane asks for.
- STATS gauges of the DDS cache: entries, counted bytes, bytes on disk,
  entries evicted. Today eviction is only in DEBUG lines.
- A profile of `open` for a texture not in the cache, with sixteen
  threads opening at once (py-spy `--gil`, and the in-process timing used
  for N3), to see where the 5 ms go: the tile's constructor, `tc_lock`,
  or waiting for a turn. *Answered in part by R7: it is waiting. What is
  left is to confirm what for.*
- `release` and `getattr` of textures timed in the trace like `open`
  (R8), and every trace event of an open carrying an id of that open and
  the process id of the caller (R9). Live opens get a handle of their own
  for this, which K2 needs anyway.
- **The switch-interval experiment** (R7): the same replay with
  `sys.setswitchinterval` at 5 ms (today), 1 ms and 0.5 ms in the mount
  worker, read from an environment variable so no code path changes. If
  the opens that read nothing fall with it, the wait is the interpreter
  lock; the run also shows what a shorter interval costs the builders
  (CPU, build time).

**Done when** the three flight traces are summarized with the new
numbers in this file, the profile names the parts of the 5 ms, and the
switch-interval runs are in `tools/bench/runs`.

### K1. The budget counts disk space really used

- One helper, `allocated_size(path, stat)`: on Windows
  `GetCompressedFileSizeW`, called only for files whose attributes carry
  `FILE_ATTRIBUTE_SPARSE_FILE` (the `stat` already has them, so other
  files cost no extra call); on Linux and macOS `st_blocks * 512`; where
  that is unavailable, `st_size`.
- Used by `DynamicDDSCache._entry_disk_size` (and so `_current_size`, the
  LRU eviction and the startup scan) and by
  `DiskBudgetManager._scan_dir_size`. An entry is measured again when
  `store_incremental` adds levels to it, since it grows.
- Eviction frees what the entry really used; the log line and the Home
  and Settings figures show disk space, as the user's file manager does.
- On a volume without sparse files (FAT32, exFAT) the two sizes are the
  same and nothing changes.
- **Eviction keeps what frees nothing (R10).** A pass first deletes only
  entries that use at least 1 MB, oldest first, and stops when it has
  freed enough. Smaller entries are deleted, oldest first, only if that
  was not enough. A partial entry of a far texture then outlives the
  complete textures around it, which is the order item 9 of the
  prediction plan wants; the rest of item 9 (drop level 0 and keep the
  coarse levels) stays there.
- **More than one worker (R11).** To settle before the second flight:
  count the workers of a usual setup. If more than one, the smallest fix
  is that a worker scans the folder again before it evicts (the scan is
  the truth; its own count is a guess), and evicts by file time rather
  than by its own order.
- **Many entries (R12).** Time the start scan on a cache of 50,000
  entries (made by a script) before the stage is called done; if it
  takes more than a few seconds, the count moves into one index file
  written at shutdown.

**To check while implementing.** What `_extend_sparse` leaves allocated on
NTFS after rows are written in the middle of a file (allocation is in
64 KB units); that the JPEG side of the budget has no sparse files; that
a cache which was "full" at 24 GB and is found to use 1.5 GB does not
trigger anything at start.

**Tests.** A sparse entry of nominal 44 MB with 100 KB written counts as
about 100 KB on every platform that has sparse files; storing 1,000 such
entries under a 1 GB budget evicts nothing; a complete entry counts in
full; the budget manager's scan agrees with the cache's own count.

**Done when** the route is flown twice in a row and, on the second
flight, fewer than 10 % of the opens that read find no entry (89 % of all
opens today), with evictions only when the disk space used reaches the
budget.

### K2. An open that reads nothing costs nothing

**Changed by R7.** The open's work is not what costs; its turn is. The
two designs below, as first written, still answer every open from
Python, and neither can reach the target under load. The choice is now
among three, to be made on K0's switch-interval runs:

- **A shorter switch interval** in the mount worker. One line. Enough on
  its own only if the runs show the opens falling near 0.5 ms without
  the builders paying for it.
- **Answer the empty callbacks in native code.** `aofast.c` intercepts
  only `read` today. It would also answer a texture's `open`, `release`
  and `getattr` without Python: `open` hands out a handle and notes the
  path; the first `read` calls Python once to do the real open ("open
  late", below, with the lateness in C); a `release` without a read ends
  there. `getattr` needs the texture's size in native code: a table
  Python fills, or the size rule itself. This is stage S5 of the hybrid
  plan in a smaller shape, so K6 is decided here and not after.
- **Both**, if the first helps the opens that read and the builders
  tolerate it.

The two designs as first written remain what the Python side does at the
first read:

1. **Open late.** `open` answers at once with a handle and does the real
   work (cache lookup, native registration, or creating the live tile) at
   the first read. An open that is released without a read never did
   anything. The load-ahead note and the "X-Plane is loading here" focus
   move to the first read too, which is when X-Plane really loads the
   texture.
2. **Open cheaply.** Keep the order of work and remove what the profile
   finds: for example a tile created at open but its chunk grid and
   buffers only at the first read.

**To check before choosing.** What `getattr` must answer between such an
open and the first read: today the open records the texture's real size
(`_set_dds_size_cached`), and X-Plane sizes its reads from `getattr`. A
late open must not make `getattr` answer a different size than the read
will serve; under dynamic or airport zoom the estimate and the real size
differ (see N1 of the hybrid plan). Whether WinFsp calls `getattr` after
every open (it fills the file information of the create from it).
Whether the first read of a late open may run on a different thread than
the open (it may; the handle table already allows it).

**Risks.** The open is where one texture is kept to one source (direct
or live) and where a live tile's reference is counted; doing that at the
first read must keep `release` balanced for opens that never read. Tests
for every order: open and release; open, read, release; two opens of one
texture, one reading.

**Done when** in a recorded flight an open that reads nothing takes
under 0.5 ms at the median and the time in such opens is under 15 s per
25 minutes of flight (121 to 254 s today), with byte equality and the
fallback tests unchanged.

### K3. Partial entries on the loading screen (R3)

With no camera, `open_direct` is given no level and refuses every partial
entry. Serve it from its finest stored level instead; a read of a finer
level already hands that open to a live tile (`_switch_direct_to_live`),
which costs one extra open in the worst case. Such fallbacks must not
count against `_PartialDirectStats` (the margin that makes in-flight
partial opens ask for one level finer). Once the start position is known
(prediction plan, item 8) the level can come from the distance to it;
not in this plan.

**Done when** `dds_direct_skip_partial_no_level` is near zero on a second
flight and fewer than one in ten of those opens falls back to a live
tile.

*2026-12-04:* the same rule now holds in flight (R17): a partial entry is
served from what it holds whether or not there is a camera, and
`_PartialDirectStats` with its margin is gone. The loading screen's opens
and fallbacks are still counted apart.

### K4. Keep the levels live reads build (R4)

First confirm the cause on the replay: which levels a cold pass builds by
row ranges, and what `_try_incremental_dds_store` then stores. Then
persist a level when its last row is built, as a whole level is today.
Levels 1 and coarser only; level 0 keeps its own path with row
manifests.

**Done when** on a second pass over a route fewer than 5 % of the opens
that read are refused as "partial entry too coarse" (44 % on the replay,
4 % in flight 3, where few entries survived to be refused).

*Reopened 2026-12-04:* 14 % in flight on the second warm replay of the
reference flight, and the levels were kept: the open's check refused
them (R17). The check is removed; K4 is read again on the third warm
replay. It owes nothing to P3 any more.

*Closed 2026-12-05:* on the third warm replay no open was refused as too
coarse (the check is gone) and no partial open fell back in flight, so 0 %
of the 9,319 opens that read in flight went to a live tile.

### K5. Native reads on by default

Push the branch so CI rebuilds the libraries on the three platforms with
`aofast.c` (before pulling CI's commit, discard the local Windows build:
`git checkout -- autoortho/aopipeline/lib/windows/aopipeline.dll`). One
flight on CI's Windows library after K1, when the cache has something to
serve. The `read_cost` run on Linux and on macOS, recorded as N8 asked.
Then `native_direct_reads = True` in `streaming_options.DEFAULTS` and the
config template, with the setting kept as the way to turn it off.

**Done when** a flight with a ready share above 50 % ends with
`dds_native_reads` far above `dds_native_deferred`, no error, on CI's
library. (The Linux and macOS runs were dropped on 2026-11-26: those
platforms are beta, see "Decisions".) *Done 2026-12-02:* flight B of
2026-12-01 passed it; on by default on Windows, off on Linux and macOS.

### K6. Decide the native open (S5 of the hybrid plan)

After K1 to K3, from one recorded flight. Build S5 only if both hold:

1. at least half of the opens that read are ready (R5's share, not the
   old one);
2. the open is still a large part of a ready texture's time:
   `ready_open_time_share` above 0.25, or the p95 of `ready_open_ms`
   above 2 ms.

If K2 opens late, S5 shrinks to the lookup at the first read and may not
be worth a stage at all. Record the decision here either way.

*After R7:* if K2 answers `open`, `release` and `getattr` in native code,
that is S5, and this stage only records it. The two conditions above then
judge what is left: whether the first read's call into Python is still a
large part of a ready texture's time.

*Added 2026-11-26:* if a flight reopens this stage or K2's native answer,
the table of ready textures it needs is the texture table of the in-place
texture plan (its T5) and of the prediction plan (P2): one structure, not
a third.

*Decided 2026-12-02: build it,* as K2's native answer (roadmap step 1c).
Flight B meets condition 1 (85 %) and condition 2 (p95 7.6 ms), and R14
shows that no change on the Python side can remove the cost: the callback
layer alone queues for the interpreter lock. `aofast.c` answers
`getattr`, `open` and `release` of a texture in its table of ready
textures; the first `read` of an open calls Python once to do today's
open; a release after no read ends in C. The table is the first piece of
the texture table (prediction plan, design part 1): ready textures and
the size `getattr` must report, kept right by Python when an entry is
stored, healed or evicted, and when the target zoom of a texture changes.
The design comes first, in this plan. On the flight after it, the two
conditions above judge what is left: the first read's call into Python.

### Step 1c: the native open (design 2026-12-05, code 2026-12-06, on a mount 2026-12-07)

K6's decision made concrete. B0's B1 side runs from a frozen checkout, so
it does not measure this.

**State (2026-12-06).** Items 2 to 4 of the order below are written, with
the setting off by default: `aofast.c` 1.3.0, `AoFast.py`,
`native_open.py` (Python's half of the ready table), `_NativeOpens` and
`_bind_late` in `autoortho_fuse.py`, and the client-side open times in
`tools/bench/replay.py` (`open_times`). `test_native_open.py` covers the
test list below through mfusepy's own callbacks, with no FUSE driver under
them.

**State (2026-12-07).** Run on a real mount and merged: it goes into 3.5.0,
still off by default (turned on the same evening, after the flight below). The release builds compile the native library from
this source (`windows-native.yml`, `build_release.yml`), so a packaged app
has aofast 1.3.0. The library files in the repository are still 1.2.0: when
the app is started from source the setting does nothing until they are
rebuilt.

On Windows (WinFsp), from the cruise scenario's trace and its filled cache:

- *The same bytes.* Four runs from identical copies of the cache, two with
  the setting on and two off: all 15,417 reads are equal. One texture
  changes between the two passes of a run, with the setting off too.
- *What C answered.* 62,825 opens, of which 55,179 never reached Python. No
  read error, no crash file, and the mount stopped cleanly each time.
- *Times* (open, size and close from 16 threads, median): 16 to 18 ms off,
  3.2 to 4.9 ms on. In a replay at 4 times the speed, opens that read
  nothing took 7.2 ms off and 1.7 ms on (112 s against 28 s in all), and
  opens that read 19.2 s against 4.3 s. The reads took 11.0 s off and
  16.0 s on, because the first read now does the binding. The PC was in use
  and the speed is not X-Plane's, so these say which way it goes. They are
  not K2's numbers: its rule (0.5 ms) is judged on the warm replay of ref1
  on an idle PC.

On Linux (WSL, no mount): the library compiles without warnings,
`test_native_open.py` and `test_native_reads.py` pass, and ThreadSanitizer
reports no race in either (a deliberate race in the same setup is reported).
macOS is not built.

**K2's rule on the warm replay (2026-12-07): passed with the switch on, missed
with it off.** ref1 at real speed (124 minutes) on an idle PC, one run each way
from identical copies of a filled cache, `balanced`, the same aofast 1.3.0. Times
are the client's, so they include the queue in front of each callback:

| ref1, warm | Off | On | Rule |
|---|---|---|---|
| Opens that read nothing (55,632): open median | 0.79 ms | **0.31 ms** | under 0.5 ms |
| The same, opens and closes per 25 minutes | 16.7 s | **10.8 s** | under 15 s |
| The same, open p95 | 4.2 ms | 3.8 ms | |
| Opens that read (11,500): open median, p95 | 0.70, 1.15 ms | 0.36, 0.57 ms | |
| All opens and closes, whole flight | 93.8 s | 58.2 s | |
| All reads (75,277), whole flight | 23.2 s | 26.2 s | |
| Reads p50, p95, p99, max | 0.06, 1.42, 1.68, 191 ms | 0.12, 1.43, 1.69, 290 ms | |
| Read errors | 0 | 0 | none |
| AutoOrtho's CPU | 341 s | 328 s | |
| Working set of all processes, median; worker's peak | 0.85 GB; 1.25 GB | 0.85 GB; 1.41 GB | |
| Downloaded (prefetch) | 0.58 GB | 0.56 GB | |

- C answered 59,843 of the 67,132 opens, and 48,343 of those never reached
  Python. The other 7,289 are mostly a texture's first open, which always goes
  to Python (7,260 textures).
- **On an idle PC the gain is small:** 33 s less of X-Plane's waiting in 124
  minutes, opens, closes and reads together. The CPU (4 % less) is one run each
  way, and the prefetch did not download the same amount, so it shows no more
  than that the switch does not cost CPU. Under load the gap was wider (above:
  7.2 ms against 1.7 ms).
- The replay does not cover X-Plane itself; the flight below does.

**Flown 2026-12-07: K2's rule holds on cached ground.** The packaged build of
this branch with the switch on, `smooth`, an emptied cache, from Columbus,
Ohio: 43 minutes over new ground at up to 11,300 m with one turn of 70
degrees, then a new flight from the same airport in the same session (12
minutes). Trace `D:/ao-traces/new350-1.trace`, logs and report in
`D:/ao-traces/new350`.

| Texture opens | First load | First flight | Second load | Second flight |
|---|---|---|---|---|
| Opens, answered by C | 35,880, 6 % | 66,120, 17 % | 35,840, **99 %** | 9,562, **100 %** |
| Opens that read nothing: opens and closes in all | 110.6 s | 123.7 s | 0.4 s | 0.0 s |
| Slowest read in Python | 32.4 s | 4.2 s | 0.4 s | 0.65 s |

- Over the second load and flight, opens that read nothing cost 0.7 s per 25
  minutes (rule: 15 s), and the median is under a microsecond (rule: 0.5 ms).
  These are times inside the callbacks. What X-Plane waits for includes the
  file system's queue, which only the replay above could measure.
- 58,776 opens answered by C, 8,237 of them bound at their first read (54 to a
  live tile). No read error, no note dropped, no crash, a clean stop.
- The rest of the time is opens of textures that are not in the cache (70 s
  per 25 minutes on the first flight). That is the late open under "Left
  open", not this step.

**Decided 2026-12-07 by the user: on by default on every system**, with native
reads (`native_direct_reads`), which were on by default only on Windows and which
it needs. If someone has problems, they turn it off.

*On a Linux mount (2026-12-07, WSL, libfuse 3, no X-Plane).* The library built as
the release does, the default settings, 400 cached textures read by 16 threads,
three passes with both settings on and three with both off:

- No read errors, a clean stop. C answered 7,999 opens; 6,799 never reached Python.
- Size, open and close of a texture that is not read: 0.23 to 0.36 ms at the
  median on, 4.4 to 4.6 ms off.
- The same bytes for the 364 textures served from the cache in every pass. One read
  in each of the other 36 differs between passes, with both settings off too:
  those were built live from imagery in at least one of them.

The read path tests (54 files) passed on Linux the same day, with the new defaults
and the library built from source.

macOS is not run. Its GitHub job never touched the native code (it runs
`test_getortho.py`, `test_pydds.py` and `test_downloader.py`), so a job
`test-native-macos` is added (pull request 533): it builds the library as a release
does and runs `test_native_open.py` and `test_native_reads.py` against it through
mfusepy's own callbacks and macFUSE's library. It passed the same day (26 and 25
tests, none skipped, Apple silicon). It mounts nothing, so a real mount on a Mac
stays unchecked.

The code differs from the design in five places:

- *The first read binds, then C answers it.* C calls `bind(path, handle)`
  instead of handing the read itself to Python. Python serves that read
  only when the texture cannot be bound. The wanted-level samples and the
  read count of an open are then complete.
- *Rows are put only for paths X-Plane used.* A scenery's files keep the
  name of the map they were made with, while the cache entry has the map
  chosen. So a stored entry gives no path: `ReadyTable` remembers the path
  of each texture X-Plane asked for and puts that one.
- *A bound open's slot is freed by Python.* Its release closes the file in
  C and queues the note. The slot waits, in a state RELEASED, until Python
  has read the note, so its samples are not lost.
- *The trace keeps its tiers.* A native open is written as `direct` or
  `partial` with `native_open: true`, not as a tier of its own, so the
  scorecard, the summary and the replay read it unchanged.
- *A texture that outgrew the size X-Plane was told* (a setting changed
  between an open and its first read) gets a placeholder of the told size
  until X-Plane loads it again (`native_late_outgrown`).

The seconds field of a Windows `stat` is 8 bytes, not the 4 the design
says; the code takes the width from mfusepy.

**What it saves.** In ref1 X-Plane opened textures 67,132 times, and
11,458 of those opens read (17 %). The other 55,674 opened, asked the
size and closed. Each costs three callbacks today (`getattr`, `open`,
`release`), and each callback waits its turn for the interpreter lock
(R14): flight B spent 213 s in opens and releases in 35 minutes, 4 ms
and 2 ms at the median in bursts. On the third warm replay the
scorecard's ready texture share was 99.9 %. With this design an open of
a ready texture that reads nothing never calls Python, and one that
reads calls it once, at its first read.

**What C answers.** `aofast.c` takes four more fields of the mount's
`fuse_operations`, as it took `read`: `getattr`, `fgetattr` (FUSE 2:
Windows, macOS), `open` and `release`. It keeps the Python callbacks it
replaced. For a path in the ready table (below):

- `getattr` and `fgetattr` copy a stat template Python made once with
  today's `_getattr_dds` values (mode 33206, one link, block size, uid,
  gid), then write the row's size and the time now into it. Python passes
  the offsets and widths of `st_size` and the three time fields from
  mfusepy's `c_stat` (the seconds field is 4 bytes on Windows), so C
  includes no FUSE header, as for `fh`. An `fgetattr` with any tagged
  handle answers from its slot's size, even if the row is gone since.
- `open` with read-only flags claims a slot in a new state, LAZY: no file
  is opened. The slot keeps the row's id and size, and `fi->fh` gets the
  tagged handle (tag, generation, slot), as a Python-registered open does
  today. Other flags go to Python (every open in flight B had flags 0,
  K0).
- `release` of a LAZY slot frees it in C. For a slot a read bound to a
  file (below), it waits for reads in flight as `aofast_unregister`
  does, closes the file, frees the slot and queues a release note for
  Python. A slot Python's own open registered still calls Python's
  release, as today.

Every other path goes to the Python callback, which answers as today,
and so does anything C has a doubt about: a table miss, a path longer
than the table keeps, no free slot, the switch off. A miss costs one hash
and one compare.

**The first read.** C's read finds the slot LAZY, moves it to BINDING
with one compare-and-swap and hands the read to Python. Python's read
sees a tagged handle it has no entry for and does today's open of the
texture there, under a lock per handle: `open_disk_texture`, then one of
two outcomes.

- *Bind:* a new call, `aofast_bind`, registers the cache file into this
  slot, which becomes ACTIVE with the same handle.
- *Live tile:* when the entry is not servable any more (evicted,
  rewritten, a live tile already open for the texture), Python opens a
  live tile and marks the slot DISABLED, so every later read goes to
  Python.

Then Python answers the read the usual way. A second read of the same
handle meanwhile sees BINDING, goes to Python and waits on the same lock.
This is K2's "open late" (design 1) with the lateness in C. The reads
after the first are native, as today. One texture keeps one source: the
choice between direct and live is made once, at the first read.

**The ready table.** It is the first piece of the texture table
(prediction plan, design part 1), in C because the callbacks read it
without Python. It holds one row per texture path X-Plane may ask for:

- the path exactly as FUSE passes it (UTF-8, up to 128 bytes);
- the size `getattr` must report;
- a row id.

It is an open-addressed hash table of 65,536 rows, read under a shared
reader-writer lock (SRW lock on Windows, `pthread_rwlock` elsewhere) and
written by Python under the exclusive one. When it is full a put is
refused and counted, and the path stays with Python. Only the size lives
in C. Everything else about the texture (row, column, map type, zoom,
target zoom, cache key) lives in Python's half of the table, keyed by the
row id. A miss is always safe.

**How Python keeps it right.** The first read opens late and checks
everything as today's open does. So a row promises one thing only: the
size. A row that is stale in any other way costs nothing: an open that
never reads served nothing, and one that reads finds out at the bind.
Python puts a row when it knows a texture is servable at its current
target zoom, and drops it when the size could change:

- *Put:* after a Python open serves a texture from its cache file (the
  path X-Plane used), and when the cache stores an entry that makes a
  texture servable (the canonical path
  `/textures/{row}_{col}_{maptype}{zoom}.dds`).
- *Drop:* when the entry is evicted or invalidated, and when a Python open
  of the path finds it not servable for a reason that will not pass
  (stale, another zoom, needs healing).
- *Clear:* when a setting changes the size of any texture (max zoom, the
  near-airport zoom, the texture cap, the map type override, the DDS
  format), when serving from disk or partial direct reads are turned off,
  and at stop.
- **Dynamic zoom: off.** With `max_zoom_mode = dynamic`, a texture's
  target zoom follows the predicted altitude, so its size can change
  between two opens. The native open stays off in that mode until it is
  measured. Fixed is the default and this PC's setting.

Seasons change no row: the colour table applies to reads, and the bind
takes it as today's open does.

**What Python still learns.** An open answered in C queues a note: the
row id and the time. A thread drains the notes ten times a second, one
turn of the lock per batch, and does what today's open does with them:
`note_texture_requested` for load-ahead, and the cache's last-use time
for eviction.

A release note gives Python what today's release does: unpin the entry,
close the `DiskTexture`, close a live tile, feed the wanted-level
samples.

The queue is a fixed ring of 65,536 notes, kept in order, so a release
note follows its open's. When the ring is full, an open note is dropped
and counted (a missed hint). A release note is never dropped: that
release calls Python as today.

Two costs, both accepted:

- *A note's time is late by up to 100 ms.*
- *An unread open pins nothing.* The entry of a texture X-Plane holds may
  be evicted at the budget. A read after that binds to nothing and goes
  live, as a miss does today. Eviction takes the oldest first, and the
  notes keep the textures X-Plane opens newest.

**The read trace.** With `AO_READ_TRACE` on, C times each `getattr`,
`open` and `release` it answers and puts them in the same ring. The
drain writes them as `getattr`, `open` (`tier: "native_open"`) and
`release` events with the row's path, so the scorecard and K2 count them.
Times come from the clock `time.monotonic()` uses (QueryPerformanceCounter
on Windows, CLOCK_MONOTONIC elsewhere). C's time is the callback's own,
without the file system's queue in front of it. So the replay also
records open and release times on the client side (what X-Plane waits
for), and K2 is read on both.

**Starting.** A new setting, `[streaming] native_open`, is off by default
until K2's run passes, then on wherever native reads are on (Windows).
*Since 2026-12-07 both are on by default on every system.*
Python turns it on in C only after the first DDS access has started the
flight tracker and the runtime services, which today's `getattr` and
`open` start. Until then every callback is Python's.

**Counters**, in STATS like the native read counters:

- `native_getattr`, `native_opens`;
- `native_opens_unread`: released in C without a read;
- `native_late_opens`, split into `native_late_direct` and
  `native_late_live`;
- `native_releases_queued`, `native_notes_dropped`;
- `native_ready_rows`, `native_ready_puts_refused`;
- `native_ready_misses_dds`: table misses of paths ending in `.dds`.

**Tests**, through ctypes as `test_native_reads.py` does:

- the table: put, find, drop, clear, full, a long path;
- an open and release with no read never calls Python (a counting
  callback stays at 0);
- open, read, read, release calls Python once, and the reads after the
  first are native;
- two threads making the first read together bind once;
- a row whose entry was evicted binds to nothing and serves the read
  byte-equal from a live tile;
- an `fgetattr` after its row was dropped reports the opened size;
- the stat template matches mfusepy's own fill;
- the ring full: open notes are dropped, a release calls Python;
- with the switch off, everything is exactly as today.

On the mount, every order of K2's risks (open and release; open, read,
release; two opens of one texture, one reading), and the fallback tests
unchanged.

**Order.**

1. Before code, from ref1's cold trace and warm 3: the unread opens by
   tier at open (*done 2026-12-05*: "Step 1's count" below). On a cold flight a texture that is not ready keeps
   today's open, so the native share there is the ready share. Also
   whether WinFsp calls `getattr` or `fgetattr` around each open.
2. The table and `getattr`.
3. Open, release, the bind and the notes.
4. The trace events, and the replay's client-side times.
5. A warm replay of ref1 with the switch on and off, then one flight. CI
   builds the library (aofast 1.3.0).

**Done when** K2's rule holds on the warm replay and then in a flight: an
open that reads nothing takes under 0.5 ms at the median and under 15 s
in all per 25 minutes, with byte equality and the fallback tests
unchanged. Then K6's two conditions judge what is left: the first read's
call into Python.

**Risks.**

- *The callbacks every path passes become C:* any fault takes the mount
  down. So the fixed arrays, clipped lengths and slot rules of `aofast.c`
  hold here too, and a doubt goes to Python.
- *A lost release note would leak a pin:* release notes are never
  dropped.
- *A row wrong about the size would hand X-Plane a short or long file:*
  rows are dropped on every store, eviction and setting change, and
  dynamic zoom is off.

**Left open.** On a cold flight the unread opens of textures that are
not ready keep the Python open, and today that open creates the live
tile. A late open for them too would cover cold flights: a size row for
every DDS path, and the tile made at the first read. But it changes when
tiles start, so it is not in this step. Step 1's count decides whether
it is worth one.

**Step 1's count (2026-12-05).** From ref1's cold trace and its third
warm replay, pairing as `read_trace.summarize` does (a native open read
something unless its release says `native_reads` 0). Times are the
trace's own, measured inside the callbacks:

| ref1 | Cold flight | Warm 3 |
|---|---|---|
| Texture opens, of which read nothing | 67,132, 55,674 | 67,132, 55,632 |
| Unread opens of ready textures (tier `direct` or `partial` at open) | 5,448 (9.8 %): loading screen 0.2 %, in flight 13.2 % | 55,632 (100 %) |
| Unread opens of textures not ready (tier `live`) | 50,226 (90.2 %) | 0 |
| Their open time: ready, not ready | 28.9 s, 101.4 s | 55.4 s, - |
| Their release time: ready, not ready | 9.6 s, 10.7 s (half the `live` releases carry a time) | 21.7 s, - |
| Open median, every open of the tier: `partial`, `direct`, `live` | 4.49, 0.45, 0.48 ms | 0.37, 0.34 ms, - |
| `getattr` on textures | 134,270 calls, 2.00 an open, 0.8 s | 134,264, 2.00 an open, 0.6 s |

- **Warm, the native open covers every unread open.** Inside the
  callbacks they cost 77 s over 131 minutes (14.7 s per 25 minutes, open
  median 0.37 ms), at K2's line already. What these times leave out is
  the queue for the interpreter lock in front of each callback (R14),
  so the step is judged by step 4's client-side times, switch on
  against switch off, not by the trace's.
- **Cold, it covers 10 % of the unread opens but 26 % of their time:**
  on a cold flight the ready opens are the slow ones (a `partial` open
  takes 4.5 ms at the median beside the flight's downloads and builds).
  The textures not ready hold the other 74 % (112 s in 131 minutes) and
  90 % of the count, all of the loading screen's. That is the late open
  above: worth its own design after this step, judged by the same
  client-side times on a cold replay.
- **Two `getattr` calls an open,** both cheap inside (0.8 s in all) but
  each a turn for the lock. The trace's `getattr` events carry no handle,
  so whether WinFsp's second call is a `fgetattr` stays for step 2, which
  answers both.

## Found on the way, outside this plan

Small, separate fixes; none blocks a stage above.

- **The window fetches the scenery list on its main thread.**
  `_render_scenery_list` calls `downloader.parse`, which downloads from
  GitHub: 297 requests during flight 1, and a read timeout that went
  uncaught and wrote a crash report (`crash_20261125_164614.log`). Move
  it to a worker thread, cache the result for the session, catch the
  timeout.
- **Loading the config saves it.** `AOConfig.__init__` calls `save()` in
  every process that is not a mount worker, so running the tests or any
  tool that imports `aoconfig` rewrites the user's `~/.autoortho` (same
  values). Save only when a default was added or a value migrated.
- **`python -m autoortho` from the repository root fails**
  (`import flighttrack` in `autoortho.main`), while `python autoortho`
  works and the mount worker is started with `-m autoortho`. One import
  style for both.
- **Watch for `Shared stats` warnings** in flight logs: the connection
  fix (`447c5a59`) should leave none.

## Not in this plan

- What to build ahead and when: the prediction plan (its P0 should be
  run again after K1, since its baseline was taken with a cache that
  could not hold a route).
- What to evict first once the real budget is reached (R6): prediction
  plan, item 9.
- The comparison flights against OrthoStudio XP (S4 of the hybrid plan):
  deferred, worth doing after K1 to K3, when a second flight is served
  from the cache.
- How a texture is stored (the sidecar, the row records, the several
  functions that write an entry):
  [in-place-texture-plan.md](in-place-texture-plan.md).

## Risks across the plan

- **A larger cache in real terms.** After K1 the cache will fill to its
  true budget for the first time. Users who sized `file_cache_size`
  against what they saw used on disk will see it grow to the number they
  set. The release note should say so.
- **K2 touches the one place every texture passes.** It ships behind a
  setting for one release, like `native_direct_reads`.
- **Numbers from one route and one PC.** K0's summaries and each
  stage's "done when" are read on at least two routes, one of them at
  zoom 16, before a stage is called done.

## Definition of done

1. On a second flight over a route, at least 90 % of the opens that read
   find a cache entry, and at least 60 % are served from the cache file
   (0.6 % today). The rest is the prediction plan's.
2. Evictions happen only when the disk space really used reaches the
   budget.
3. An open that reads nothing costs under 0.5 ms at the median; the time
   in such opens is under 15 s per 25 minutes of flight.
4. No read returns bytes that differ from today's.
5. `native_direct_reads` is on by default on Windows, on libraries built
   by CI (Linux and macOS: beta, see "Decisions").
6. The native open (S5) is decided, with its numbers.

## Open questions

- What makes the opens that read nothing, and do Linux and macOS have
  them (K0)? *Windows answered 2026-12-01: X-Plane, every one, flags 0.*
- Does anything rely on a live tile existing between `open` and the first
  read (the tile radar on Home, the held-textures count the governor
  reads as graphics memory)?
- Should the budget's default grow now that it will be real? 24 GB holds
  about 550 complete zoom-17 textures. *Decided, see below.*
- Is the wait in R7 the interpreter lock (K0's switch-interval runs)?
  *Reopened 2026-12-01 as R14, for the native open and release.*

## Decisions (2026-11-26)

- **Linux and macOS are beta for this plan.** The Windows results decide
  each stage. The recorded `read_cost` runs on Linux and macOS are no
  longer part of K5 or of the definition of done, and the question of
  one count per mount worker (R11, macOS only) is a known limit there,
  not a blocker. Whether `native_direct_reads` is on by default on those
  platforms is settled at K5, with the flight on Windows in hand; the
  release note says the fast read path is not measured there.
- **The texture share of the cache stays at 80 %.** It was asked to pick
  the value best for performance and stability. The share cannot go up:
  the imagery side (20 %, 6 GB of the default 30) held 4.6 GB after the
  three flights of one route, so at 90 % (3 GB) the imagery a flight is
  building from would be evicted during that flight and downloaded again.
  It should not go down: a built texture is what a read is served from
  with no work, and the plan's whole gain is in keeping those. To
  revisit with the first flights after K1, when the texture side fills
  for real: if evictions of complete textures start within one flight at
  zoom 17, the answer is a larger `file_cache_size`, not another split.

## Implementation status

Updated as stages land. Everything below is committed on
`fix/prefetch-loop-and-dds-staging`.

**2026-11-26: K1 built, not yet flown or replayed.**

- `aopipeline/disk_usage.py`, `allocated_size(path, stat)`: as planned,
  and never more than the file's size, so files that are not sparse count
  exactly as before. Used by `DynamicDDSCache._entry_disk_size`,
  `DiskBudgetManager._scan_dir_size` and the cache inventory the window
  shows (`cache_inventory._scan_dds`).
- **Found while implementing: NTFS reports late.** Right after a write
  to a sparse file, `GetCompressedFileSizeW` says 0, and the real figure
  only once the data has left the system's write cache: more than 8 s in
  one measurement, 6 s in another, at once after a flush (0.8 ms on this
  SSD). The store path does not flush. Instead every stored entry is
  measured again for a minute (`remeasure_recent`, called from the tile
  cacher's housekeeping loop every 1 to 10 s), and the count, the budget
  manager and the eviction check follow. The start scan sees the truth in
  any case. If a flight shows the count lagging more than that, the
  alternative is a flush at each store.
- **Eviction takes small entries last (R10):** `evict_lru` deletes
  entries of 1 MB or more first, oldest first, and smaller ones only if
  that was not enough.
- **Counts are batched (R13).**
- **K0, the cache part:** gauges `dds_cache_entries:<pid>` and
  `dds_cache_bytes:<pid>` per worker, and the counter
  `dds_cache_evicted`.
- **On this PC's cache** (read only, nothing changed in it): 581
  textures, 536 of them sparse; 22.57 GB by file size, **1.55 GB by the
  new count**. The budget manager's scan of its 1,163 files took 77 ms,
  which at 50,000 entries would be several seconds (R12, still to
  measure).
- Tests: `test_dynamic_dds_cache.py` (ten new), all green on Windows
  (NTFS), with the other cache, inventory, direct-read and native-read
  test files.

- **R12 measured** on 20,000 synthetic partial entries (8,192 px, coarse
  levels only, made and deleted in a scratch folder on the same SSD):
  `scan_existing` took **62 s**, 3.1 ms an entry; the budget manager's
  scan of the same 40,000 files took 0.7 s, so the new size call is not
  the cost: reading each `.ddm` is (the files were minutes old, so an
  antivirus's first look is in that figure; an older cache may read
  faster). The scan runs in the background and reads are served without
  it, but at 50,000 entries it is minutes of disk work at every start
  with the count wrong meanwhile. An eviction pass over the 20,000
  entries took 0.03 s. Each partial entry used about 0.12 MB: NTFS
  allocates a sparse file in 64 KB pieces, so that is the floor however
  little is written.

- **R12 fixed without an index.** The scan now takes an entry's key,
  size and age from the directory listing and its path: the file name
  gives row, column and target zoom, the folder the map type and the
  1 degree cell, and only one zoom of the tile's name puts that row and
  column in that cell. The `.ddm` is read only for entries with row
  records or whose path does not settle the key. The same 20,000
  entries: **0.9 s** (was 62 s). No file to keep in step with the cache.
  A `.ddm` that cannot be parsed is no longer deleted by the scan; the
  open that finds it unusable stores over it.

Not done in K1: the check with more than one worker (R11, macOS: beta),
the replay of flight 3 twice, the flight.
Not checked: `st_blocks` on macOS (APFS) and on ZFS, which may report
late as NTFS does; the re-measure covers that case too.

**2026-11-26: K0, the parts that need no flight.**

- The trace times `release` and `getattr` of textures and records the
  caller's process id on opens and getattrs (R8, R9). Not done: an id per
  open, which needs live opens to have their own handle (with K2).
- `read_trace.summarize` gives the opens with and without reads, the
  ready share over the opens that read, loading screen and flight apart,
  and the cost of empty opens, getattrs and releases (R5):

  | | Flight 1 | Flight 2 | Flight 3 |
  |---|---|---|---|
  | Opens that read | 4,541 | 6,705 | 2,588 |
  | Opens that read nothing | 26,785 | 41,611 | 16,396 |
  | Their time, median | 121 s, 4.6 ms | 256 s, 5.7 ms | 112 s, 6.7 ms |
  | Ready share of the opens that read | 0 | 0.06 % | 0.62 % |
  | The same, loading screen / flight | no positions | 0 / 0.14 % | 0 / 3.6 % |

  (A few opens differ from the first table: an open served by native
  reads now counts as one that read.)
- `AO_SWITCH_INTERVAL_MS` in the mount worker's environment sets the
  interpreter's switch interval, for the experiment of R7. Off unless
  set. (Removed 2026-12-02: R14 showed it changes nothing.)

K0 still open: the switch-interval runs, a trace with the new timings
(any flight or replay from now on has them), the id per open.

**2026-11-26: K3 built.** With no aircraft position a partial entry is
served from the levels it holds (`open_direct(any_level=True)`); a read of
a finer level moves that open to a live tile as before. Counted as
`dds_direct_loading_opens` and `dds_direct_loading_fallbacks`, and kept
out of `_PartialDirectStats`. Its "done when" is read on a flight.

**2026-11-26: K4, cause confirmed in the code and fixed.** A read of
level 1 or coarser that is shorter than the level (X-Plane reads in
pieces) is built by `Tile.get_bytes` a few rows at a time into a sparse
buffer. When the rows make the whole level it is promoted to a dense,
retrieved level, and then only `_maybe_persist_complete_dds` ran, which
stores complete textures. `_try_incremental_dds_store`, the only thing
that keeps single levels, was called from `get_mipmap` and from the
derive-from-level-0 path alone. So a level read in pieces was never kept.
It is now stored when its last row lands (`partial_levels_kept`). The
store runs on the read that completed the level: one write of the level
(8 MB for level 1 of an 8,192 px texture), once per texture and level.

**2026-11-26: flight 3 replayed, cold and warm.** The whole app from
this checkout (parent, one worker, brokers, CI's library), an isolated
home with a copy of the PC's config and an empty scratch cache, Bing,
the fake X-Plane feeding the trace's positions; `flight3.trace` (7 min,
18,984 opens of 2,140 textures that were read, 12,834 reads) at its own
pace. Loading-screen behaviour for the first 75 s, as in the flight.

| Pass | Cache before | Textures served from the cache file alone | Reads p50 / p95 / max | CPU | Entries after, on disk | Evicted |
|---|---|---|---|---|---|---|
| cold | empty | 0 % | 8.2 / 152 ms / 39 s | 236 s | 294, 1.3 GB | 0 |
| warm 1 | imagery only | 8.4 % | 5.3 / 43 / 472 ms | 156 s | 2,265, 3.5 GB | 0 |
| **warm 2** | the route | **95.8 %** (2,050 of 2,140; 3.6 % partly; 0.6 % live) | **0.05 / 1.7 / 143 ms** | **37 s** | 2,270, 3.5 GB | 0 |

- **K1 holds.** The 2,270 entries are 81.7 GB by file size and 3.5 GB
  on disk. By the old count they are 3.4 times the 24 GB budget; by the
  new one nothing was evicted in any pass.
- **A cold pass keeps little, rightly.** With no imagery on disk the
  reads of the cold pass came before the downloads and were answered
  with stand-ins (`reads_wanted_standin` 2,396 against 216 real), which
  are never stored. The first pass with imagery at hand (warm 1) built
  the real levels and stored them; the pass after it is the one served
  from the cache. In a flight the prefetch does the work of warm 1.
- **K4 was most of "no entry".** Warm 1 kept 2,227 levels that reads
  had completed in pieces (`partial_levels_kept`); before the fix those
  2,227 would have been built and dropped. After warm 1, 1,941 of the
  1,954 textures whose level could be told held the level they were read
  at. In warm 2, 201 opens were refused as too coarse (1.1 % of opens;
  the stage asks for under 5 %).
- **K3.** Warm 2: 16,420 partial entries opened on the loading screen
  with no level named, none fell back to a live tile;
  `dds_direct_skip_partial_no_level` 28 (755 in the cold pass).
- **Native reads** (K5's numbers, on the replay): 18,188 of 18,984
  opens registered natively, `dds_native_reads` 11,218 against
  `dds_native_deferred` 910, of which 863 are first reads of rows checked
  once per process. No error. 87 % of all reads never reached Python.
- **The definition of done, on the replay:** point 1 asks for 90 % of
  the opens that read to find an entry and 60 % served from the cache
  file; warm 2 has 99 % and 96 % (per texture). Point 2 holds. These are
  to be confirmed on a flight, where X-Plane sets the pace and the
  prefetch replaces warm 1.
- `read_trace.summarize` now also answers per texture
  (`ready_texture_share`). With native reads on, an open answered
  natively counts as one that read, so X-Plane's probes of a ready
  texture lift the per-open share (99.5 % in warm 2); the per-texture
  number is the one to quote.

**2026-11-26: K2 and the experiments of K0. The replay does not show
the cost; a flight has to.** Four more passes over the same trace (all
in `tools/bench/runs/replay-flight3-20261126.json`):

| Pass | Opens that read nothing, median | Open of a ready texture, p50 / p95 | getattr / release, median |
|---|---|---|---|
| cold | 0.022 ms (2.0 s in all) | | 0.004 / 0.006 ms |
| cold, counters not batched (before the R13 fix) | 0.022 ms (4.5 s in all) | | 0.004 / 0.006 ms |
| warm 2 | 0.023 ms | 0.23 / 0.57 ms | 0.004 / 0.041 ms |
| warm, switch interval 1 ms | 0.023 ms | 0.23 / 0.55 ms | 0.004 / 0.041 ms |
| warm, every CPU busy (31.5 cores of other work) | 0.25 ms | 0.36 / 1.76 ms | 0.005 / 0.067 ms |
| the same, switch interval 1 ms | 0.52 ms | 0.37 / 1.62 ms | 0.005 / 0.071 ms |

In flight 3 the same opens took 6.7 ms. What the passes say:

- **R7's inference was wrong.** The worker's interpreter is not what the
  opens wait for: with the builders at work (cold pass) an open that
  reads nothing costs 0.02 ms, and a 1 ms switch interval changes
  nothing, idle or under load. `AO_SWITCH_INTERVAL_MS` stays as a switch
  for the next flight and is to be removed when K2 closes.
- **CPU pressure is not it either.** With every logical CPU taken by
  other processes the opens cost ten times more, 0.25 ms, not 300 times.
- **R13 is the explanation left standing, not proven here.** Before the
  fix every open with no entry and no open tile made a call to the
  parent's statistics store. In the replay the parent has no window and
  answers in about 0.3 ms (the cold pass with the fix removed: 2.5 s
  more over 8,646 such calls). In a flight the parent runs the window,
  and a call waits for the parent's interpreter, about one switch
  interval: the 5 ms the flights show. It also fits flight 1, where the
  opens that cost 0.24 ms came after the worker had lost its connection
  and counted locally. The replay cannot show this: its parent is
  headless.
- **So K2 has no more code to write until a flight is read.** The fix
  is in. The next trace times `open`, `getattr` and `release` and names
  the calling process, with the window open and X-Plane loading. If the
  opens that read nothing are under 0.5 ms there, K2 is closed by R13.
  If not, that trace shows which of the three calls waits, and the
  native answer described under K2 is the fallback.

**K6, on the replay: do not build the native open (S5).** Condition 1
holds (96 % of textures ready on a second pass). Condition 2 does not:
the open of a ready texture is 0.23 ms at the median and 0.57 ms at p95
(1.76 ms with every CPU busy), under the 2 ms the stage asks for, and
5 s in all for the 18,187 such opens of the pass.
`ready_open_time_share` cannot be read with native reads on (the reads
are not in the trace). To be confirmed with the flight's
`ready_open_ms`; if it holds, S5 is closed for good.

**2026-11-26: the side fixes.**

- The config file is written only when its text changes. One load saved
  twice with two different texts (before and after the hardware values
  were applied), which is why the file was rewritten at every start; the
  save in the middle of the load is gone.
- `python -m autoortho` starts the app (`flighttrack` and `datareftrack`
  are imported both ways in `main`, as the rest of that file does).
- The catalog worker parses the latest releases; drawing the scenery
  list does no I/O; a release's info file is downloaded once per
  process. A release that cannot be read is listed with its name and
  version.

**2026-11-26: CI's libraries.** The branch was pushed and the library
build run on it (`workflow_dispatch`; a push alone does not start it, it
runs for pull requests to `develop` that touch the C sources). Its commit
`ad397b51` is merged here and the local Windows build discarded; the
native-read tests pass on CI's `aopipeline.dll`.

**2026-12-01: the two flights (roadmap step 1).** Built from this branch
with `develop` merged (`272db7b4`: the prefetch admission fix of PR #528).
Querétaro (MMQT) northbound, climbing to 36,000 ft, max zoom 17,
WinFsp, `native_direct_reads = True`, `texture_wait_policy = smooth`, the
cache as it was (not cleared before flight A). Traces
`D:\ao-traces\mx-a.trace` and `mx-b.trace`; logs and session reports
copied to `D:\ao-traces\20261201\`. The traces of 2026-11-25 are gone;
these two are the reference traces now. Flight A ended at 23.22 N after
31.6 minutes; flight B flew 6 minutes past that, over ground nothing had
built, so B is read up to t = 1,707 s, where it passed A's end. The
ready share and the live reads are over A's ground; the counters and the
open and release totals are B's whole flight (the six extra minutes add
under 1 % of its opens).

| | Flight A | Flight B (over A's ground) | Target |
|---|---|---|---|
| Textures opened | 4,137 | 4,116 | |
| Served from the cache file alone | 84 (2 %) | **3,517 (85 %)** | 60 % (definition of done 1) |
| Opens that read and found no entry (`dds_direct_skip_no_entry`) | | 586, 1.7 % | under 10 % (K1) |
| Evicted; cache on disk | | 0; 11.7 of 24 GB | evict only at the budget (K1) |
| Loading-screen opens of partial entries; fallbacks to a live tile | | 16,104; 0 (`skip_partial_no_level` 504) | under a tenth (K3) |
| Refused as too coarse (`dds_direct_skip_partial_coarse`) | | 2,033, 6.0 % of the opens that read | under 5 % (K4) |
| Native reads; deferred to Python; errors | | 21,510; 1,554; none | far apart, none (K5) |
| Opens answered in Python with no read: median, total | 0.58 ms, 45.7 s | 0.43 ms, 2.4 s | 0.5 ms, 15 s per 25 min (K2) |
| Native opens: median, p95, total | 4.5 ms, 8.6 ms, 27 s | **4.0 ms, 7.6 ms, 137 s** | |
| Releases after a native open: median, total | 1.6 ms, 11 s | **2.1 ms, 73 s** | |
| Live reads: p99, max | 103 ms, 0.9 s | 89 ms, 0.28 s | |

What they say, stage by stage:

- **K1 closed.** Entries stay and are counted by the space they use.
- **K2 not closed.** The opens answered in Python meet the target, but
  with native reads on most opens are native, and those wait (R14). All
  open and release time in flight B is 213 s in 35 minutes, against 254 s
  in 25 minutes for the opens that read nothing alone in flight 2 of
  2026-11-25: better, not under 15 s. R13 was real but is not the whole
  answer. `AO_SWITCH_INTERVAL_MS` stays until R14 is settled.
- **K3 closed.**
- **K4 just over:** 6.0 % against 5 %. The levels reads complete are kept
  (`partial_levels_kept` 1,045 in flight B); what is refused is coarser
  than the level a read asked for. Building coarse levels ahead (P3 of
  the prediction plan) is the stage that answers the rest; not reopened
  here.
- **K5 passes.** Native reads become the default on Windows (roadmap
  step 1b).
- **K6 by its own rule says build S5** (condition 1: 85 %; condition 2:
  p95 7.6 ms over 2 ms). Not decided yet: if R14 is the interpreter lock
  around ctypes calls, a far smaller change removes the wait, and S5 would
  then be judged on what is left.
- **Budget: keep `file_cache_size`.** Two flights used 11.7 of 24 GB.
- **K0's question answered:** every open in flight B came from X-Plane
  (one process id) with flags 0. No `Shared stats` warnings.

**2026-12-01: what the outside review found (R15), fixed** in
`337f0b98`.

- **One locked step per store.** `store_incremental` reads the
  metadata and the file, merges, writes and updates the `.ddm` under the
  texture's lock; `store` and `store_from_file` put the file in place and
  write the `.ddm` in one locked step. `store` and `store_incremental`
  write a temp file per thread (two threads storing one texture wrote the
  same one). A test pauses a level store inside its merge and starts a
  whole-texture store: it now waits, and the entry ends complete and
  byte-equal; on the old code it ran through and the test fails.
- **A level whose bytes do not fit its place** is no longer named in
  `populated_mipmaps` (found while fixing the above; the old code skipped
  its bytes and named it anyway).
- **The level store leaves the read thread.** `enqueue_incremental` hands
  it to the cache's maintenance pool with copies of the levels; past
  256 MB of waiting levels it runs on the caller, so a level is kept and
  memory stays bounded. Counters: `dds_cache_incremental_queued`,
  `dds_cache_incremental_inline`.
- **The start scan** leaves a `.dds` without metadata alone while it is
  younger than a minute.
- **Tests.** K4 had a test after all (`test_level_completed_by_row_reads_is_kept`);
  the review missed it. `test_a_rewritten_file_is_checked_again` forgot
  every check before its second open and so tested nothing; it now
  changes the file's time behind the cache's back and expects the rows
  checked again, and `test_a_store_vouches_for_the_rows_it_wrote` covers
  the opposite case. Fourteen test files around the cache pass on
  Windows, one process each.
- **Not done here:** CI does not run these files (only three legacy files
  and the UI tests); that is its own change, in a separate session.

**2026-12-02: R14 found, K6 decided.** No flight and no code change. The
flight B trace, read against every callback in flight, shows a queue,
not a fixed wait. A lone mount worker over a copy of the flown cache
(texture files hard-linked, metadata copied, a fixed budget so nothing
was evicted; removed afterwards, the real cache untouched) gave the rest:
the interpreter lock is the queue, the switch interval plays no part,
`_files_lock` adds 7 %, and the callback layer alone holds the lock
about 0.1 ms per open and release, so no Python open reaches 0.5 ms in a
burst. Numbers under R14; the trace's own cost under R16. Decision under
K6: build the native open.

**2026-12-02: step 1b.** No flight.

- **Native reads on by default on Windows (K5).** `native_direct_reads`
  defaults to `True` on Windows and `False` on Linux and macOS, in
  `streaming_options.DEFAULTS`, the config template and
  `docs/config.md`. The config file writes defaults as comments, so a
  Windows user who never set it gets native reads; one who wrote `False`
  keeps them off.
- **The trace (R15, R16).** Each native slot counts the reads it
  answers, and `aofast_unregister_counted` (aofast 1.2.0) returns the
  count when the handle is released; the trace's `release` carries it as
  `native_reads`. Open, read and release carry the handle (`fh`), so
  `summarize` pairs them by handle, not by path, and reports
  `native_reads` (opens counted, reads, opens without reads). `.ter` and
  `.dsf` opens and releases are recorded (`scenery_opens`). The writer
  batches: callbacks append to a deque and the writer wakes every 0.1 s;
  `getattr` no longer records the caller's pid. Cost on the 16-thread
  stress run: 11 % of callback throughput (was 32 %). With a library
  older than 1.2.0 Python unregisters as before, the release has no
  count, and `summarize` counts the open as native, as before.
- **Replay, compare and sampler (R15).** As under R15. Also: the
  sampler's `process_count_peak` is the most processes alive at once (it
  was every process seen, so a restarted broker counted twice), and
  `processes_seen` is the old count.
- **`AO_SWITCH_INTERVAL_MS` removed** from the mount worker.
- **Checked.** 47 test files around the change, one process each,
  against a worktree of `02df03e0`: the same failures on both, by name
  (`test_dsf_prefetch_scheduler` 6, `test_macos_shutdown` 1,
  `test_mount_worker_supervisor` 4, `test_streaming_builder` 20,
  `test_update_ui` 2, `test_windows_crash_integration` 5); the new tests
  pass. The new native test passes on a local 1.2.0 build and skips on
  the committed 1.1.0 library. A stress trace over the hard-linked cache
  copy: releases carry `fh` and `native_reads`, `.ter` opens are there.
- **Not done here:** the committed native libraries are 1.1.0. CI
  rebuilds them on the next push; until then traces have no native read
  counts.

**2026-12-04: the reference flight and two warm replays (roadmap step 2).**
ref1: an MD-82 from Querétaro north at FL310, a turn to 300 degrees at
24.6 N, a descent, a low leg and a landing at Torreón, over ground the
cache did not hold; 131 minutes traced. Each warm pass is `replay.py`
replaying ref1's trace against the cache the flight filled, with
AutoOrtho headless from this checkout on an idle PC. Files in
`D:\ao-traces\ref1` (`warm`, `warm2`, `runs`).

| | Cold flight | Warm 1 | Warm 2 |
|---|---|---|---|
| Ready in flight (opens that read) | 10 % (936 of 9,280) | 84 % | **85.6 %** (7,976 of 9,315) |
| By level 0, 1, 2, 3, 4 | 29, 19, 14, 9, 8 % | 82, 51, 65, 58, 99 % | 100, 64, 65, 58, 99 % |
| Ready on the loading screen | 0 % | 21 % | 99.9 % |
| X-Plane's wait on live tiles: flight, loading screen | 886 s, 677 s | 122 s, 142 s | 73 s, 1 s |
| Downloaded | 10.1 GB | 2.6 GB | 0.3 GB |
| Levels built with missing colour | 16,245 | 18 | 0 |
| Refused: no entry, too coarse, live tile open, no level | 36,063, 6,982, 16,465, 1,259 | 375, 8,394, 7,586, 675 | 0, 2,475, 347, 422 |
| Partial opens that fell back to a live tile | 8 | 5 | 4 |

- **Warm 1 is corrected.** It replayed only the reads the trace
  recorded, so 933 opens that native code had answered in the cold flight
  read nothing and dropped out of its count (the scorecard printed 70 %
  over loading and flight together); 84 % adds them back as they were
  served (its 21 % on the loading screen does not). `replay.py` now puts those reads back before it starts, and
  reads its counters across the rotated logs (warm 1 was failed as "the
  app restarted" when the log rotated); see `tools/bench/README.md`.
  Warm 2 is scored as it ran.
- **Cold to warm 1 is R18**: the levels the cold flight built with
  missing colour were built again. **What stayed is R17.**
- **Definition of done 1** holds on warm 2: no open that read lacked an
  entry, and 85.6 % in flight came from the cache file (60 % asked).

**2026-12-04: K4's check removed (R17).** `getortho.open_disk_texture`
calls `open_direct(any_level=True)` whenever `[streaming]
partial_direct_reads` is on, in flight as on the loading screen;
`_partial_direct_level`, `_PartialDirectStats` and the margin are gone.
`dds_direct_loading_opens` and `dds_direct_loading_fallbacks` still count
the opens with no camera; fallbacks in flight are
`dds_direct_partial_fallbacks` less those. `docs/config.md` says so.

- **Tests** in `test_partial_direct_reads.py`: the replay's case (the
  entry holds level 3, the model asks for 2: served, and only a read of
  level 2 falls back); sixty fallbacks, then the next open is still
  served; the model's level, or none, changes nothing; the setting still
  turns it off. The cache, mount, native-read and bench test files pass,
  one process each, with only the known failures
  (`test_dsf_prefetch_scheduler` 6, `test_mount_worker_supervisor` 4).
- **The third warm replay** of ref1 started 2026-12-05.

**2026-12-05: the third warm replay, K4 closed (roadmap step 2a).** The
same replay as warm 2, with R17's fix, on an idle PC; 75,277 reads, no
errors. Files in `D:\ao-traces\ref1\warm3` and `runs`.

| | Warm 2 | Warm 3 |
|---|---|---|
| Ready in flight (opens that read) | 85.6 % (7,976 of 9,315) | **100 %** (9,319 of 9,319) |
| By level 0, 1, 2, 3, 4 | 100, 64, 65, 58, 99 % | 100 % at every level |
| Ready on the loading screen | 99.9 % | 100 % (4 opens of unknown level fell back) |
| X-Plane's wait on live tiles: flight, loading screen | 73 s, 1 s | 0 s, 0.4 s |
| Downloaded | 0.3 GB | 0.04 GB |
| Refused: no entry, too coarse, live tile open, no level | 0, 2,475, 347, 422 | 0, none (the check is gone), 0, 31 (none of them read) |
| Partial opens that fell back: in flight, loading screen | 0, 4 | 0, 4 |
| Replay reads p50, p95, p99, max | 0.08, 5.9, 18.8, 533 ms | 0.2, 2.4, 6.5, 35 ms |
| AutoOrtho's CPU; working set median, peak | 436 s; 3.4 GB, 7.0 GB | 312 s; 1.0 GB, 1.5 GB |
| Texture written; tile buffers, median | 2.1 GB; 1.1 GB | 0.07 GB; 0 |

*2026-12-07:* the two peaks may be up to twice too high. The sampler added two
passes that fell in the same second (fixed in `tools/bench/sampler.py`). Medians
and the peaks of single processes were right.

- **K4 closed**: 0 % of the opens that read in flight were refused or
  fell back (target under 5 %). The levels the cold flight kept were
  enough for every level X-Plane read, so the live tiles of warm 2 were
  all R17's (warm 1 also rebuilt R18's levels).
- **The live tiles cost more than their waits.** With them gone the
  working set fell by two thirds, the slowest read from 533 ms to 35 ms,
  and the 2 GB of whole textures warm 2 wrote went too (the in-place plan,
  T0).
- **The median read rose** from 0.08 to 0.2 ms. The likely cause is that
  reads of a live tile already in memory were faster than reads of the
  cache file, which now serves every read; not checked.
- **This replay is step 2's warm baseline.** The prediction plan's warm
  definition of done (99 % in flight) holds on ref1.

**2026-12-06: R18 on the slow flight, and what the black textures are.**
No code change on this branch.

- **The cause and the fix are on branch `fix/r18-coarse-missing-color`**
  (commit `893a2e26`): under `smooth` the build
  of a new texture's base level got no wait, so on a cold cache it and
  every coarser level were painted in missing colour; the fix lets that
  one build wait up to `far_wait_seconds` under every policy. The
  branch's copy of R18 above holds the evidence, the fix and its
  confirming replay (a `load` replay under `smooth`: 0 painted levels
  against 16,128 to 16,218, the load no longer). *Merged 2026-12-07*,
  with that copy.
- **The slow flight heli1** (prediction plan, "Gate 0 on heli1") ran
  without the fix, under `smooth`: while X-Plane loaded the flight, 1,742
  textures had no base chunk in time and 15,678 levels were painted, 9 a
  texture (levels 5 to 13; level 4 was real). `29216_14864`, for one, was
  stored with level 4 alone.
- **What the user sees** on that flight: distant terrain newly loaded is
  black, "no olive, literal black", until X-Plane reads finer levels
  close by. Missing colour is a dark olive (66, 77, 55). The distance
  and the moment fit R18; that painted levels show as black is not
  explained.
- **The black entries in X-Plane's texture browser are not this.** All
  77 readable ones in the user's screenshot are water masks
  (`<row>_<col>_ZL<z>.png`, which a `_sea_overlay.ter` names as its
  `BORDER_TEX`): 8-bit greyscale files of the scenery package, not
  imagery. 44 % of the flight's textures have one. No
  stand-in mask was served, and the two decoded are over 99 % white: the
  browser seems to draw them black whatever they hold.
- **The test that is left**, the user's: start AutoOrtho from this
  branch (the fix is merged) and load on ground at least 300 km from anything flown
  since the cache was emptied (X-Plane reads level 4 out to 290 km).
  With the fix `lower_mipmaps_built_with_missing_color` should stay near
  zero and `base_level_wait_floor` count about one per new texture. If
  the distant terrain is black all the same, there is a second defect,
  not looked for yet.

## What is left

In the order of [roadmap.md](roadmap.md). Step 1b is done (2026-12-02);
K4 closed 2026-12-05 (step 2a).

R18's fix is merged and flown (2026-12-07): the distant terrain looked right
in a new area under `smooth` (seen by the user), and 243 levels were built with
missing colour, all while loading, against 16,245 on ref1.

R19 is fixed (2026-12-07), and the cleanup's pauses were gone in the cold replay of
2026-12-08 (under R19). Left for 3.6.0: Python's own full collections.

R20 (a pale band along the south edge of distant textures) was found on the flight on Balanced and
fixed 2026-12-08. A replay of the flight's reads and a second flight confirmed it the same day.

R21 (finished textures not saved while the old file is open) and R22 (the flight report's verdict) come
from the same flight, were fixed the same day and confirmed on the second flight. R23 (stretched levels are saved) is proposed for 3.6.0.

Step 1c:

1. **The native open** (S5 as K2's native answer, decided under K6): the
   design first (what C answers, the table it reads, how Python keeps it
   right, the size `getattr` must match), then the code, then one flight.
   K2 closes on that flight.
   **Done 2026-12-07.** Merged, at first off by default (under K6, "Step 1c"): it ran on a
   real mount with the same bytes on and off, and the warm replay of ref1 and
   the flight met K2's rule the same day. On by default on every system
   (decided the same day). The native tests passed on macOS
   too (`test-native-macos`, on GitHub).

Not blocking: a second route flown twice at max zoom 16, for the rule
that numbers come from two routes.
