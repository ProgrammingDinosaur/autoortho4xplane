# Ahead of OrthoStreamXP: the plan for 3.6.0, row by row

Date: 2026-12-09. **Status: the first round of pieces was built and replayed on
2026-12-10 ("The replay of 2026-12-10"). The second round was built and reviewed on
2026-12-14 ("What the second round built"), replayed on ref1 the same day, and two
regressions it showed were fixed ("The replay of 2026-12-14"). On 2026-12-15 ref1 ran on
three corrected versions and on OrthoStreamXP 2.2.1, the version to beat from then on:
ahead on every row but disk reads, downloads and the loading screen ("The night and day of
2026-12-15"). R6 (`c9333f5d`) had short replays. R7 (`6499f265`) adds the download
experiment below. On cold ref1 it leads on downloads and loading. Reads and
writes to disk were behind on R7. R8 (`b35fa0ff`) moved both ahead on cold ref1.
Stand-ins and flight waits increased, and median memory trails by 3.91 MiB.
R9c (`25c64541`) fixed early-row admission and completed cold ref1 on 2026-12-16.
All original performance rows lead the saved 2.2.1 run. Quality counts
have different coverage. R10 analysis found repeat waits on levels 1 and 2
and reproduced excess native threads. R10d led 2.2.1 in all three
cold loading rounds on wait, p99 and reads over 100 ms. R10d ref1
stopped after 48.2 minutes with quality failures. A cancelled retry
can strand a live read on R9c and R10d. R10e fixed that failure and
passed controlled retries, smoke and the affected segment. Cold ref1
completed on 2026-12-17. Median worker threads now lead the saved
2.2.1 sample. R10f passed 20 controlled recovery cases, smoke and
three loading pairs. Loading p99 beat the saved sample in two pairs.
Both affected flight checks, the seeded approach and cold ref1
completed on R10f. All three R10 targets lead the saved 2.2.1 flight.
Disk reads trail by 103.53 MiB. No reads exceeded one second.
Four short probes traced the loading reads. R11 (`7201dfce`) passed
verification, smoke, two loading rounds and the affected flight segment.
The 32 MiB setting completed cold ref1. All original performance targets
and all three R10 targets lead the saved 2.2.1 flight. Read volume
fell to 17.753 GiB. Six short diagnostics and a native builder test
point to retained builder memory and timing-dependent staging.
R11 at 32 MiB is accepted for 3.6.0 release preparation. The three
cold ref1 flights exposed stalls, incomplete rows and retained RAM.
On 2026-12-18 R12b completed controlled checks, smoke and paired
short replays. R12c limited download priority updates to the live
tile and completed smoke, three loading pairs and cold ref1.
Median RAM and process reads now lead the saved 2.2.1 results.
R12d reproduced two long reads and the eight missing full-detail
rows. The controlled tests recovered the exact bytes. R12d has
short checks only. Release defaults remain open. The comparison is ref1 only.**
See [R12d short validation](#r12d-short-validation-on-2026-12-18) and
[R12c cold ref1](#r12c-cold-ref1-on-2026-12-18) for the latest results.
Previous checks include
[R12c cache-to-live investigation](#r12c-cache-to-live-investigation-on-2026-12-18),
[R12b short validation](#r12b-short-validation-on-2026-12-18),
[R10f cold ref1](#r10f-cold-ref1-on-2026-12-17),
[read attribution](#r10f-read-attribution-on-2026-12-17),
[R11 short checks](#r11-short-checks-on-2026-12-17),
[R11 cold ref1](#r11-cold-ref1-on-2026-12-17) and
[R11 diagnostics](#r11-memory-and-build-diagnostics-on-2026-12-17).

*Decided by the user, 2026-12-09:* 3.6.0 must be ahead of OrthoStreamXP on every row
of the comparison, with closing each gap as the floor, and a larger release is fine
if it gets there. This plan takes each row, finds where its gap comes from, weighs the
ways to close it, and says which way we take and why. The roadmap keeps the order and
the state ("3.6.0: ahead of OrthoStreamXP"); this file keeps the reasons.

The analysis was done by one read-only analyst per row, working from the ref1 runs
of both programs, our code and OrthoStreamXP's source (`D:/Programs/OrthoStreamXP`,
tag v2.1.1), and then checked by a critic who verified the main claims against the
code and the data. Their scratch evidence is not kept in the repository; the numbers
that matter are below.

## Release scope on 2026-12-17

[Draft PR 544](https://github.com/ProgrammingDinosaur/autoortho4xplane/pull/544)
preceded the [three-way comparison](#three-cold-ref1-flights-on-2026-12-17).
Skip heli1 for this release on both applications.
Earlier mentions of heli1 below are historical. The
[technical debt register](3.6.0-technical-debt.md) records the tested
settings, trade-offs, unresolved risks and how to resume each investigation.
See the [roadmap](roadmap.md#next-action) for the current sequence.

## The measurement

ref1, cold, the same trace on the same PC, OrthoStreamXP 2.1.1 at Ultra (our texture
sizes) against stage 6a (before the four fixes of 2026-12-09). Disk and memory in GiB
as the harness reports them, decimal GB in brackets where the analysis used them.

| Row | OrthoStreamXP | AutoOrtho 6a | Corrected or added by this analysis |
|---|---:|---:|---|
| Waits on the loading screen | 19 s | 873 s | OrthoStreamXP's figure is its own log; the harness saw 301 s more read time over its run than its log explains, and where those seconds fall is unknown |
| Waits in flight | 1,028 s | 1,012 s | the two figures come from different instruments; by read count we may already be about 200 s ahead (inference) |
| Read p50 / p95 / p99 / max | 0.33 / 9.96 / 398 / 6,262 ms | 0.61 / 102 / 227 / 39,399 ms | |
| Unread opens p50 / p95 / total | 0.256 / 0.773 ms / 17.6 s | 0.633 / 6.18 ms / 96.3 s | |
| Opens that read p50 / p95 | 0.368 / 0.597 ms | 0.471 / 2.04 ms | |
| CPU | 1,865 s (user 1,728, kernel 138, one process) | 2,058 s (user 1,288, kernel 770) | our user time is 440 s **below** theirs; the whole gap is kernel time and the download processes |
| Memory, all processes, median / peak | 2.37 / 4.33 GB | 1.98 / 2.52 GB | compare.py printed the worker alone (1.66) and a sum of per-process peaks; the true median margin is 0.38 GB |
| Written | 20.1 GiB [21.6 GB] | 52.1 GiB [55.8 GB] | |
| Read from disk | 18.9 GiB [20.3 GB] | 55.1 GiB [59.1 GB] | |
| Downloaded | 9.46 GB, 508,752 images | 10.28 GB, 548,534 images | `chunk_miss` (1.1 M) is not a download count: `chunk_download_completed` is |
| Quality | 13 of 13,326 reads of a wanted level not real (12 stand-ins, 1 flat) | 0 of 5,905 Python reads of a wanted level | its summary's 151 stand-ins are mostly header and tail reads, counted by design; the like-for-like unit is reads of a wanted level, and ours counts only Python reads today |

## Row by row

### Waits on the loading screen (873 s against 19 s)

**Where it comes from.** Every loading read was classified:

- **Load level not ready, 563 s (64.5 %).** That is the header, level 4 of 8192 px textures and level 3 of 4096 px ones. The measured build did not run the `.ter` load-ahead before the flight, so 1,984 textures were fetched and built inside X-Plane's reads. The network was idle: 115 to 207 images a second asked, against more than 1,100 it delivered later.
- **Images never answered, 156 s (17.9 %).** These are four reads of 39.4 s on three images, each waiting through three broker timeouts of 12 s plus backoff on the one Bing host we use. OrthoStreamXP fetched the same images in 1.6 s from its other hosts, and reported 0 timeouts on its loading screen. They are also the whole slowest-read row: in flight our slowest read is 6.05 s, against its 6.26 s.
- **Near and middle levels at the start airport, 154 s (17.6 %).** They are fetched only when X-Plane reads them (118.6 to 141.8 s), right after 61.6 s in which X-Plane opened and read nothing.

OrthoStreamXP's whole 19 s is the third kind. It infers the aircraft from the first full-detail read, then warms the textures nearby; after 2 to 4 s its near reads wait no longer.

**Paths weighed.**

| Path | Gain on ref1 | Cost | Verdict |
|---|---|---|---|
| Fix 4 (committed): the `.ter` load-ahead on the loading screen | most of the 563 s: the model leaves 0 to 20 s at 400 images/s, 28 to 112 s at 200 | done | keep: the base of everything else |
| Keep the load-ahead entry when X-Plane opens the texture (it is dropped today, `load_ahead.py`) | the model then leaves 0 to 1.6 s instead of 0 to 20 s. This is OrthoStreamXP's behaviour | S | **now** |
| Load level by texture width: level 3 for 4096 px, whose last 16 pages lie in level 3 (R20); fix 1 caps every texture at level 4 | 33 to 42 s on loading, 61 s in flight | S | **now** |
| A wait cap on reads before the first flight: stop waiting for an image 4 s after it was sent, or after one broker timeout; serve the coarser level and keep downloading; do not save the level (R23) | stuck images 156 s down to about 16 s; slowest read 39.4 s down to about 5 s, ahead of 6.26 s | S | **now**, counted. The cost is a blurry patch on a start texture until it is read again, held to the quality bar below |
| Start focus from the first full-detail read: place the aircraft and warm the rings around it, coarse levels first | 60 to 110 s of the 154 s (inference); OrthoStreamXP's own mechanism | S to M | **now**, behind an internal switch that is on |
| A bigger builder queue before the flight (256 to 1,024 jobs) | the jobs dropped as `queue_full` on the loading screen (1,248 in the run) | XS | **now**, counted |
| More builder threads and download share before the flight | moves the fix 4 residue from the 200 to the 400 images/s case: 25 to 90 s | S | after the replay, if its counters show the builder or the downloads behind |
| Rotate the Bing host on a retry after a timeout (OrthoStreamXP rotates 8 hosts) | most stuck images answered on the retry | S | after the user checks once that the other hosts return the same imagery; the per-host timeout counters go in now |
| Warm around the DSFs' centre in the idle gap (only we could do this; OrthoStreamXP leaves the gap unused) | 40 to 70 s (inference) | S to M | after the replay: both traces start at the same airport, and a second start place is needed to trust it |
| Fetch when the DSF opens | about 0: its `.ter` files open 0.3 s later | | rejected |
| Serve level 4 stretched from ZL12, or a header that never waits | quality (R18, R23) for what fix 4 already gives | | rejected |

**Decided:** fix 4 with the five pieces marked "now". The four causes each get the
cheapest change that removes them. The wait cap is the only change that bounds a read
whatever the network does. Under 19 s for 3.6.0 then needs the idle-gap warm and the host
rotation, both of which wait for a number from the replay.
**Target for the next replay:** about 25 to 90 s, with the slowest read under 6 s.

### Waits in flight, read p95 and p99, and picture quality

**Where it comes from.** In flight, reads take 1,057 s by our trace:

- **Level 4 not built: 576 s (55 %).** That is 2,110 of the reads in the p95 set. The load-ahead built level 5, which X-Plane never reads first; fix 1 corrects this.
- **Level 0 built row by row inside the reads: 393 s (37 %).** Even with all else fixed, this sets a p95 floor of 25 to 50 ms.
- **The 4096 px load level: 61 s.**
- **A partial read of a small level builds only its own rows.** So one not-ready level-4 open makes two or three download round trips, one after another.

OrthoStreamXP's p95 is 10 ms although it waits as long in all. When a level is not ready, it builds the whole chain in one go and the open's other reads copy from memory: 96 % of its reads never wait. Its far band never waits because level 4 is always built ahead (4,980 far reads in flight, 4,979 real). 963 s of its 1,028 s in flight are on levels 1 to 3, which we have ready for 93 to 100 % of reads.

**Paths weighed.**

| Path | Gain | Cost | Verdict |
|---|---|---|---|
| Level 4 built ahead (fix 1, committed) | at 60 to 80 % ready: flight 1,057 to 600-700 s, p95 102 to 73-83 ms | done | keep |
| A small level (16 images or fewer) built whole on its first partial read | -70 to -140 s in flight on top of fix 1; one slow read per not-ready open instead of two or three | S | **now** |
| Level 3 for 4096 px (same piece as above) | -61 s | S | **now** |
| Level 0 built whole on its first read when its images are present | -200 to -290 s; with the rest, p95 under 10 ms in the model | S to M | right after the replay, sized by a new counter of how many level-0 images are present at the first level-0 read |
| Level 0 built ahead (stage 6b) | as above, plus reads that never wait | M | after that, if most level-0 opens find their images missing |
| A far band that never waits (serve what we have) | up to 576 s, but 8,000 to 12,000 stand-ins against OrthoStreamXP's 13 | S | rejected: building ahead gives the same with real imagery |
| Shorter waits in `balanced` (6 s to 3 s) | 36 s for 25 more stand-ins | S | rejected: the same 6 s as OrthoStreamXP |

**Decided:** remove the waits by having the bytes ready, never by serving stand-ins.
Fix 1, the whole build of small levels and the width rule go into the replay. Level 0 follows, sized by the replay.
**Targets:** in flight 600 s or less after the replay and 300 s or less in 3.6.0 (OrthoStreamXP 1,028). p95 50 ms or less after the replay and under 10 ms in 3.6.0. p99 200 ms or less (398).

**Picture quality.**
- **The bar:** 13 or fewer reads of a wanted level not real on ref1, counted like OrthoStreamXP: real, stand-in or flat, per level.
- **Our count today:** Python reads only. Native reads are real by construction, since cache files hold real levels only (R23).
- **Why it matters now:** the wait cap and fix 3 can add stand-ins, so the count goes in with them.

### Opening a texture (unread p95 6.18 ms against 0.773 ms, total 96.3 s against 17.6 s)

**Where it comes from.**
- **No ready-table row for the texture yet.** The native open answers only textures that already have a row in its ready table, so on a cold flight most opens went to Python: 21,443 texture opens on ref1. The first open C answered was at 22.9 s.
- **Partial cache entries, all of the p95.** A partial entry's first open runs `open_disk_texture` in Python, with two `stat` calls and a file open, beside the run's heavy writes. These opens are 29.1 s in our code.
- **Cold opens, a further 20 to 39 s.** These are textures with no cache entry yet: three Python callbacks and a turn for the interpreter lock each.

OrthoStreamXP answers every open from the name: the size follows from it, and nothing is built or opened until the first read.

**Paths weighed.**

| Path | Gain | Cost | Verdict |
|---|---|---|---|
| Cold rows: a row in the ready table for every texture a `.ter` names, with its size from the name and the settings, before X-Plane opens it. Every texture open in both traces follows a `.ter` open naming it, at least 0.39 s earlier | Python texture opens 21,443 to under 100; unread p95 to about 0.6-1.0 ms; total to about 17-25 s | M (about 150 lines, no C change, no new option: it rides on the native open's existing check box) | **now** |
| C works out the size from the name | the same coverage on these traces | a new native version on 3 systems | only if the replay shows rows arriving late |
| A metadata timeout (`FileInfoTimeout`) | about 0: WinFsp sends every create to user mode anyway | | rejected |
| Cheaper Python opens | keeps the three callbacks, which are the cost | M | rejected as the main path |
| More WinFsp threads, a higher thread priority, a native WinFsp file system | unknown or weeks of work | | after the replay, only if C-answered opens stay above OrthoStreamXP's |

**Decided:** cold rows now, with the replay timing every open from the client's side,
split by who answered it.
**Target:** unread opens p50 0.25 ms or less, p95 0.7 ms or less, total 17 s or less.
Confidence is high for p95 under 1 ms, and low to medium for beating 0.256 ms at p50: the client cost of a C-answered open under cold load has never been measured on its own.

### CPU (2,058 s against 1,865 s)

**Where it comes from.**
- **Not our own work.** Our worker's user time (930 s) and all our user time (1,288 s) are below OrthoStreamXP's (1,728 s).
- **The two download processes, 431 s.** That is 786 µs of CPU per image, measured as 95 % per-request work. Only 13 % of it is the hop between processes; the rest is Python asyncio and HTTP work per request.
- **Kernel time in the worker, 629 s against 138 s for all of OrthoStreamXP.** Both use WinFsp, so the virtual disk is not the difference. Ours comes from:
  - the image store's write amplification and the redundant texture writes (see the writes row);
  - fsyncs and metadata rewrites;
  - fresh native buffers for large builds, about 15 to 20 s once the critic recounted the builds;
  - thread teams released and created again: 7,046 builds of 16 images or fewer ran on 14 threads, 5,685 of them single-image builds;
  - 150 to 300 s that nothing attributes yet.
- **The parent process, 61 s.**

**Paths weighed.**

| Path | Gain | Cost | Verdict |
|---|---|---|---|
| Downloads in the worker, on one libcurl multi handle polled by one thread | -350 to -420 s; two fewer processes (the performance plan's definition of done 8) | M | **built now, off by default**, and run as a third replay: it is the one lever that wins this row on its own |
| Trim the brokers' per-request work, or cheaper IPC | at most 50 to 120 s and 54 s | S, M | rejected: the downloader makes them moot |
| The existing asyncio broker inside the worker | 30 to 50 s, with 333 s of Python under the worker's lock | | rejected |
| Native thread count capped by the images in a build | at least 15 s; shorter header and level-4 builds | XS | **now** |
| A pool for large native buffers | 15 to 20 s | S to M, native rebuilds | after the replay's page-fault counter |
| Native build lanes that keep their thread teams | low once the cap is in | M | after, if the team counters stay high |
| 8 KB pages in the image store | -18.6 s, but more bytes written on the row where we are furthest behind | XS | rejected |
| Fewer bytes written and read (the writes row) | -50 to -90 s | see below | with the writes row |

**Decided:** the in-process downloader as an A/B run, the thread cap now, and the writes row's
changes; the buffer pool and lanes wait for the replay's counters.
**Target:** about 1,500 s after the downloader, 20 % under OrthoStreamXP.

### Written to disk and read from disk (52.1 GiB against 20.1, 55.1 against 18.9)

**Where it comes from.** This corrects the roadmap as written earlier the same day, which said steps 4 and 5 close this row. Of our 55.8 GB written (decimal):

- **The image store, about 23.3 GB (67 % of the gap).** SQLite writes each downloaded image about 2.3 times, counting the WAL frame, the checkpoint and the page overhead. It also keeps images that saved textures already hold, until the 6 GB budget evicts them.
- **Level 0 written twice, 9.2 GB (27 %).** Each exact row is appended and fsynced to `.ddm.rows`, then about 1.2 s later the whole texture is written again by the complete store.
- **Levels rewritten, 2.6 GB (8 %).** The complete store rewrites levels the file already holds.

Reads follow: 85 to 95 % of the read gap is the image store (checkpoints, builds reading back, eviction) and row reloads. Those reload the whole `.rows` file whenever the metadata changes, inferred at 6.7 to 9.3 GB.

OrthoStreamXP keeps downloaded images in a 256 MB memory cache and writes only zoom-13 base images to disk (0.43 GB). Each byte of its textures is written once.

**Paths weighed.**

| Path | Written, ref1 | Cost | Verdict |
|---|---|---|---|
| A1: rows wait 60 s and are dropped when the complete texture lands (96 % land within 60 s, median 1.2 s) | -8.8 GB, and most of the row reloads | S to M | **now** |
| A2: a row reload reads only the rows the tile lacks | reads -6 to -8 GB (inferred; the counter will tell) | S | **now** |
| A3: the complete store writes only what the file lacks, in place | -2.6 GB | S | **now** |
| B1: image writes held about 120 s and forgotten once the level that uses them is saved | 30 to 35 GB written and read in all, with A1 to A3 | S to M | after the replay, sized by its counters of how old an image is when used |
| B2: images kept on disk only for the low-zoom base and partly built levels (OrthoStreamXP's rule for images, ours for textures) | **about 20 GB written and 16 GB read: ahead by 7 to 10 % and 21 %** | M | **the end state for 3.6.0, if the user agrees** (decision below) |
| An append-only image file instead of SQLite | about 22 GB: a tie | L | only if every downloaded image must be kept |
| zstd on texture files | -1.9 GB, but native reads would decompress | M to L | rejected |
| T1 and T2 (the in-place texture file) | for these two rows, the same bytes as A1 and A3 | L | not needed for these rows; kept for the fsyncs, the JSON parsing (37 s), one writer and T3. A later T3/T4 must keep fresh builds served from memory, or the reads row rises |

**Decided:** A1, A2 and A3 now. B1 and B2 together, built after the pieces below are merged,
so the next replay measures them; B2 is the only path that is clearly ahead, and it changes
what the cache keeps (the user's decision below).

**Decided by the user, 2026-12-09:** after a texture level is saved, the downloaded images inside it are not kept ("Yes, let's do it").
- **What changes:** they are dropped once the texture holds them; images are written to the store only after a short delay, so most never reach the disk. Kept imagery (the user's offline map downloads) and partly built textures keep theirs.
- **What it costs:** a settings change that throws away saved textures, such as another compressor or max zoom, would download those images again.

**Targets:** after the replay, about 44 GB written. With B1, 30 to 35 GB. With B2, about 20 GB.

### Downloaded (10.28 GB against 9.46 GB)

**Where it comes from.** We fetched 39.8k images more (+9 % bytes; the bytes per image are equal):

- ZL12 for every 8192 px texture: 6.3k images. OrthoStreamXP never fetches it, and its source notes that Bing ZL12 is other imagery.
- Levels built finer than X-Plane read: 24.4k against its 17.8k.
- Level 1 fetched although level 0 was in hand: 19.1k. OrthoStreamXP derives level 1 from level 0.
- About 15.6k unexplained, probably coarser levels fetched again after eviction.

Its own waste (25.6k) offsets part of ours.

**Paths weighed.**

| Path | Gain | Cost | Verdict |
|---|---|---|---|
| Never fetch ZL12, never fetch a level the file already holds | -0.18 to -0.45 GB | S | after the replay. ZL12 is the base the header waits for today (R18, 1,984 header reads on the loading screen), so the base must first be redefined as level 4 |
| Downloads counted by purpose and zoom, and refetches detected | the 15.6k explained | M | **now** |
| Skip level 1 when level 0 is in hand | -0.37 GB | M | 3.6.0, after the counters confirm it |
| Ring margin 1.0 once the ring constant is fitted | -0.2 to -0.3 GB | XS | a separate A/B: it touches levels 1 to 3, our edge in flight |
| A shorter lead (90 to 60 s), less when turning | -0.25 to -0.35 GB | S to M | after the replay |
| Skip to level 0 on X-Plane's level-2 read | -0.42 GB | M | stretch for 3.6.0 |

**Decided:** count first, then cut the waste: the ZL12 change and the level-1 skip in 3.6.0.
**Target:** 9.2 GB or less on ref1, with in-flight waits no worse.

### Memory (ahead: 1.98 / 2.52 GB against 2.37 / 4.33 GB)

No row owned it, and several pieces add to it: fix 2 keeps built tiles, the row queue
(A1) holds up to 256 MB, B1 up to 512 MB. 6a already sat at the tile cap (3,047 tiles).
**Decided now:** fix 2 keeps a built tile only for load-level jobs (level 3 and coarser), or while the kept bytes stay under 256 MB. Counters count kept tiles, those opened later and those evicted unopened. The harness reports the all-process timeline. **Target:** median at least 15 % under OrthoStreamXP's, peak at least 30 % under.

## What goes into the next replay

Built now, each with unit tests and counters, on top of the four fixes:

1. **Loading:** the load-ahead keeps its entry when X-Plane opens a texture; the load level follows the texture's width; the wait cap before the first flight; the start focus from the first full-detail read; the builder queue at 1,024.
2. **In flight:** a small level built whole on its first partial read.
3. **Opens:** cold rows in the native ready table.
4. **Writes:** A1, A2 and A3; then B1 and B2 (images held briefly in memory, written only if no saved level holds them by then; images of saved levels removed), with an internal switch to turn them off.
5. **CPU:**
   - the native thread count capped by the work;
   - the in-process downloader, off by default, switched on for one run.
6. **Memory:** the guard on fix 2.
7. **Counters:**
   - every read's served kind in OrthoStreamXP's unit;
   - how late a level job was when X-Plane read;
   - level-0 images present at the first level-0 read;
   - live waits by phase, level and cause;
   - downloads by purpose and zoom, and refetches;
   - the image store's bytes, commits and the age of images when used;
   - broker timeouts per host;
   - skips while X-Plane holds a tile.
8. **The harness:**
   - waits, percentiles and opens split by loading and flight with the same boundary for both programs;
   - a file with every open and read from the client's side;
   - CPU user and kernel by process and by thread;
   - page faults;
   - the all-process memory timeline;
   - the settings pinned to 6a's;
   - compare.py on true totals.

### Built and reviewed (2026-12-10)

All of the above is on `feature/rare-collections-stretched-levels` at 4ec9b278 (pushed 2026-12-10, no pull request), in eight pieces built in parallel plus B1 and B2, each with its tests. The whole suite, run one file at a time, shows only the 89 known failures and two files that did not load before either. Two reviews read the merged code: eight reviewers by area, then five on B1 and B2.

**What differs from the plan** (read the replay with these in mind):
- **Load level:** it follows the texture's width (`paging_model.load_level_for_width`); BC3 is one level coarser.
- **Wait cap:** it also holds while a flight starts (until the aircraft first passes 10 m/s, and again after a jump), not only before the first flight. That covers the real loading screen, which goes on after the first position, so taxi reads at the start airport are capped too.
- **Unread opens:** an unread open answered by a cold row no longer takes a tile, so the builder and the load-ahead see fewer held tiles.
- **Row queue:** the partial-row queue is now 512 MB hard and 256 MB soft, with a 60 s grace (it was 16 MB).
- **B1 and B2 (decided by the user), narrowed by the review.** Only a complete store whose level 0 is all the provider's consumes its images. Kept as before:
  - **partly built textures (level stores):** a live open does not read the levels a partial file holds, so it rebuilds them from their images, and the level-0 fallbacks read level 2's images;
  - **images shared with textures of another tile-name zoom:** an airport ZL18 texture inside a ZL16 one uses the same images at ZL17 and coarser. The terrain index places them, and nothing is consumed before it is ready;
  - the user's kept imagery;
  - everything in dynamic zoom mode;
  - **prefetched images of a texture whose file holds some levels:** kept at the end of their window.

  Held writes wait up to 180 s, with a cap of 256 MB; over the cap the oldest are written early. `AO_KEEP_SAVED_IMAGES=1` turns all of this off.

**Fixed before the replay, from the reviews:**
- **Harness crash:** the sampler crashed at the end of a run when two processes of one role had thread data. The replay now keeps its result if a summary fails.
- **Deadline:** the session stops before a step that would end after its deadline.
- **Log rotation:** the runs keep nine rotated logs, so the start of a two-hour session is not lost to the longer STATS line.
- **OrthoStreamXP stop:** a slow stop no longer loses its logs.
- **Download priority:** a small level built whole on a live read queues its images at the read's band priority and raises those a prefetch had queued. Before this it used priority 0 and left prefetched images in the prefetch lane.
- **Counting fixes:**
  - the cap's cut wait is counted once;
  - opens by our prefetchers no longer count as X-Plane opening a tile kept after a build;
  - a read's download keeps its label when the sharp prefetch meets it;
  - stand-in reads are traced as `standin`;
  - rows held for their grace are not counted as row-to-servable waits;
  - compare.py reads the counter names the app writes.

**Left for later**, none needed for this replay's numbers:
- **Partial cache files and live tiles:** a live tile never loads the levels a partial cache file holds; it rebuilds them from images. This costs work today, and it is what keeps B2 from consuming on level stores. The fix is to install the partial entry's levels into the live tile.
- **RAM brake:** it does not release the held images or the row queue.
- **Counter accuracy:**
  - the ter warm registers a level job for a texture X-Plane already holds, so `level_read_job_*` counts those reads as waiting;
  - `load_ahead_level_*` and the X-Plane-open fetch counters count calls, not textures;
  - `dl_class_*` settle after 10 idle minutes, and the final settle is not in a replay's numbers;
  - the fix-2 guard counts a tile kept over budget while its downloads run.
- **Cold rows:** a cold row over a cached texture stays cold until the next store, so the scorecard counts its opens as unread.
- **Crash safety:**
  - the row queue flushes for only 2 s at shutdown, and a torn record hides the later rows of its file;
  - the uncompressed level store does not fsync before its .ddm, which A3 relies on after a power loss.
- **In-process downloader:** the parent's downloader gauge mixes with the worker's, which only affects the downloader run.
- **Reading the writes:**
  - `cache_write_bytes_chunks` counts images handed to the store, not written: use `chunk_store_data_bytes_written`;
  - held images left at the end of a replay (up to 256 MB, `chunk_store_delayed_bytes:<pid>`) are not in its writes;
  - the result's `app_env` records the broker's local token, and the harness should drop it.

**The session:**
- **Tonight**, ending by 06:15: a smoke run, ref1 with the builder on, and OrthoStreamXP's ref1 again with the same harness (its first run's loading figure came from its own log). The smoke run passed at 00:45.
- **Another night:**
  - ref1 with the builder off;
  - ref1 with the in-process downloader;
  - a heli1 pair on both programs: the release table needs it, and OrthoStreamXP has never run heli1.

Left for after the replay, by its counters:
- **Loading:** more builder capacity; host rotation (after the user's check); the idle-gap warm.
- **In flight:** level 0 whole or ahead.
- **CPU:** the buffer pool and lanes.
- **Downloads:** the ZL12 and level-1 changes; the margin and the lead.

## The replay of 2026-12-10

ref1, cold, replayed with the first round of pieces (`4ec9b278`, frozen copy
`D:/ao-bench/autoortho-p4`), then OrthoStreamXP 2.1.1 again under the same harness,
the same settings as 6a, on an idle PC. Both runs used the same loading/flight
boundary (the first position, 138.9 s). Six read-only analysts each took one row,
using the result files, the client-side ops files, the logs, our code and
OrthoStreamXP's source. A critic then cross-checked them and spot-checked the main
claims against the data. Their scripts are not kept; the numbers that matter are below.

| Row | AutoOrtho, round 1 | OrthoStreamXP | 6a | |
|---|---:|---:|---:|---|
| Read wait, total | 459 s | 1,056 s | 1,932 s | ahead |
| Read wait in flight | 309 s | 992 s | | ahead |
| Read wait on the loading screen | 150 s | 64 s | 873 s (own log) | behind |
| Read p50 / p99 / slowest | 0.13 / 89 ms / 3.2 s | 0.31 / 368 ms / 6.3 s | 0.61 / 227 ms / 39 s | ahead |
| Read p95 (flight) | 19.8 (19.6) ms | 9.6 (10.0) ms | 102 ms | behind |
| Reads over 10 ms / over 50 ms, flight | 11,567 / 542 | 3,310 / 2,632 | | mixed |
| Reads over 1 s, flight | 1 | 21 | | ahead |
| Unread opens p95 / total | 3.58 ms / 59.1 s | 0.82 ms / 16.7 s | 6.18 ms / 96.3 s | behind |
| Opens that read, p95 | 1.23 ms | 0.59 ms | 2.04 ms | behind |
| CPU (user / kernel) | 1,867 s (1,260 / 608) | 1,789 s (1,645 / 144) | 2,058 s | behind 4 % |
| Memory median / peak, all processes | 2.16 / 2.53 GB | 2.17 / 4.05 GB | 1.85 / 2.35 GB | tie / ahead |
| Written | 26.7 GiB | 20.1 GiB | 52.1 GiB | behind 33 % |
| Read from disk | 21.9 GiB | 18.7 GiB | 55.1 GiB | behind 17 % |
| Downloaded | 10.39 GB | 9.44 GB | 10.28 GB | behind 10 % |
| Reads of a wanted level not real | 0 | 6 stand-ins | 0 | ahead |

**Against 6a**, every row moved the right way: the loading wait fell 83 %, writes and
disk reads halved, p95 went from 102 to 19.8 ms, CPU fell 191 s. Two rows reversed:
waits in flight (now a third of OrthoStreamXP's) and p99 (a quarter of its). Not one
read in either run was served flat. Each program ran once, and OrthoStreamXP's own
figures moved between its two runs (CPU 1,865 against 1,789 s, own-log loading 19
against 36 s). A row decided by less than about 10 % needs a second replay before it
counts.

### What is left, row by row

**Loading screen (150 s against 64 s).** All of the gap is levels 0 to 2 of the
textures around the start airport, read between 118.8 and 135 s: 135.5 s against
24.2 s. We lead on everything coarser (level 3: 8.3 s against 20.2; level 4: 1.0 against
9.5; headers: 5.0 against 10.2). Causes, overlapping:
- **The start warm came late and in the wrong order.** The start focus waits for three
  reads of level 1 or finer (119.96 s), and its ring was queued 14.5 s later (134.46 s).
  It runs level 3 first and level 0 last, in the bounded prefetch lane. By 130.9 s it had
  fetched no images for levels 0 to 2. The guess was 6.1 km off, against
  OrthoStreamXP's 2.6 km. OrthoStreamXP places the aircraft on X-Plane's first level-0
  read and plans again every 1.5 km. Its warm builds the nearest textures first, at the
  level the paging model wants, with at most 8 heavy builds at once.
- **Row-by-row serving spreads the burst.** About 20 textures are in progress at once,
  each a row per read, with the rest of the level at read-ahead priority 50 behind
  every live row. So every texture finishes near the end of the burst. Example:
  texture 28896_14496, level 1, waited 5.17 s over 13 reads; OrthoStreamXP built the
  whole level in one go and waited 1.04 s.
- **Burst download rate is about half OrthoStreamXP's** (about 960 images per second
  against about 1,600). We use one Bing host with 320 requests in flight; it uses 128
  workers, rotates hosts and also uses Esri.
- The wait cap never fired (the slowest loading read was 1.96 s). The small-level
  whole build fired only for levels 3 and 4, since levels 0 to 2 are over its
  16-image limit. The network then sat idle from 60 to 118 s in both programs.

**Read p95 (19.6 ms against 10.0 in flight).** The reads that set p95 are not waits for
images; those all sit above p99.
- **Level 0 is built one 32-image row per X-Plane read.** That is 9,858 Python reads at
  about 18 ms each, 220 s, and 71 % of the flight reads over 10 ms. Of each read's cost,
  1.6 ms is the Python path; real image waits are 65.7 s, all above p99; the rest is the
  row build.
- **The read-ahead meant to build the next row never fires, here or in 6a.** Its check
  wants each read to start on the row after the last one ended. X-Plane's 1 MB reads
  overlap a row, because level 0 starts at byte 128. It also gives up whenever live work
  is queued.
- **Levels 1 and 2 are rebuilt inside level-0 opens:** 3,600 reads, 65 s, 28 % of the
  reads over 10 ms. The critic checked that 96 % of them rebuild levels the cache file
  already holds: once an open switches to the live tile, it stops reading the file.
- **No single level fixes p95.** With level 0 fast, p95 is 14.5 ms; with only levels 1
  and 2 fixed, 19.0. With both (modelled from the measured reads): flight p95 3 to
  4 ms, p99 about 11 ms, flight wait about 115 s.
- **OrthoStreamXP builds level 0 whole and mostly ahead:** 277 of its 313 level-0 builds
  were ahead. Its p95 sits on a cliff: 30 or 40 more slow reads would move it from 10 to
  over 16 ms. Its header reads cost 6.8 ms at p50 (ours 0.48).

**Opens (unread p95 3.58 ms against 0.82; total 59.1 s against 16.7).**
- **All of the time is spent before our first native callback.** Our callbacks take
  0.001 ms; segment A, from the client's open to our first getattr, holds 100 % of the
  tail.
- **That segment queues:** each open waiting ahead adds about 0.45 ms. OrthoStreamXP
  shows no queueing on the same driver, so the serial stage is in our process.
- **The likely cause is one Python callback per open** (inferred; a 2-minute smoke run
  with a counter will confirm it). We register `readlink`, so WinFsp-FUSE walks the path
  for reparse points and asks Python for `getattr('/textures')` on every open. That
  takes the interpreter lock, a Python lock and an `lstat`, against 16 dispatcher
  threads and the worker's busy threads. The same walk hits `/terrain` on every `.ter`
  open and the `Earth nav data` folders on every `.dsf` open.

**CPU (1,867 s against 1,789).**
- **Our user time is 385 s below OrthoStreamXP's; all of the deficit is kernel time**
  (608 s against 144).
- **Download path, about 500 s:** the broker process 363.5 s (0.66 ms per image, almost
  all of it per request, not per byte) and the worker's client threads 138 s.
- **Short-lived threads, 392 s:** mostly OpenMP team workers doing build work (65,141
  threads exited), half of it kernel time.
- **195 M page faults against 35 M:** probably the native build buffers allocated fresh
  for every build, plus `_heapmin()` after tile drops (not measured per source: an ETW
  trace would settle it).
- **System calls:** the image store's SQLite pages make 3.65 M writes of 7.8 KB and
  1.97 M reads, against 0.33 M and 0.05 M.
- **Diagnostics on by default:** the profiler's psutil walk, about 19 s plus part of
  the 95 s `clean` thread.
- Loading-phase CPU is already lower than OrthoStreamXP's (125 against 147 s).

**Memory (median tied, peak 38 % lower).**
- **The tiles kept after a build go over their budget:** median 538 MB against 256 MB.
  Only 169 of 7,268 were ever opened, and 4,786 were evicted unopened. That is a budget
  bug, and the cheapest row win.
- Held images (median 157 MB) and the row queue (median 0, peak 86 MB) are small and
  do not track the working set.

**Writes (26.7 GiB against 20.1) and disk reads (21.9 against 18.7).**
- **B1 and B2 did what they apply to.** 6.42 GB of images (62 % of the download) were
  never written, and P3's 55.9 GB of writes fell to 28.6 GB.
- **The rest of the writes gap is images of partly built textures**, which B2 does not
  consume. The image store still holds 2.85 GB of zoom 13 to 16 data, and each byte of
  image data costs 2.46 bytes of writes (WAL frame, checkpoint, 4 KB pages). That is
  about 6.5 GiB, 99 % of the gap.
- **We write fewer texture bytes than OrthoStreamXP:** 16.9 GiB against its 21.1 GB of
  chains. It rewrites the coarser levels on every finer build.
- **It keeps no image database.** It stores only zoom-13 tiles (0.43 GB) and keeps
  finer images in memory.
- **Our disk-read excess is the image store** (checkpoints and 59,065 images read back)
  plus the row files. On texture data we read less than OrthoStreamXP, which reads a
  whole chain again on every reopen.

**Downloads (10.39 GB against 9.44).**
- **The bytes X-Plane used are equal:** 9.180 GB against 9.163.
- **The whole gap is prefetch accuracy and one coarse level:**
  - images finer than X-Plane read: 0.81 GB against its 0.28;
  - ZL12, one image per ZL16 texture, never read: 0.18 GB;
  - level 3 and 4 of the airport textures, labelled unread: 0.12 GB;
  - smaller items.
- There were no re-downloads, and B2 caused none.
- **Cutting waste alone does not get below 9.44 GB:** even OrthoStreamXP's accuracy plus
  dropping ZL12 leaves about 9.69 GB. **The only lever below its wanted bytes is not
  fetching level 1 when level 0 is in hand or safely queued.** OrthoStreamXP pays those
  level-1 images too (about 1.2 GB).
- Picture quality is not lower: no stand-in on any read, no level 0 from a coarser zoom
  (6a had 229 KB), and more level 0 at its own zoom (9.05 GB against 8.00).

**Bugs found:**
- The row read-ahead never fires (above).
- The kept-after-build tiles go over their budget (above).
- `_heapmin()` after tile drops undoes heap reuse.
- The ledger labels the airport textures' coarse levels `unread`.
- `mm0_first_read_present_*` misses opens that switched from a cache file.

**Reading the counters:**
- **Loading waits:** compare the harness figures only. OrthoStreamXP's own log counts
  one wait per open; ours counts every read.
- **Image writes:** the scorecard's `chunks` written kind and `cache_write_bytes_chunks`
  count images handed to the store; what was written is `chunk_store_data_bytes_written`
  times about 2.46. `cache_write_bytes_complete_kept` counts bytes **not** written.
- **Wanted-level reads:** `reads_wanted_real` fell from 5,905 to 266 because almost every
  read is native now (Python reads 31,168 to 14,864) and the counter sees only Python
  level starts. Native reads need a wanted-level count by level to compare with
  OrthoStreamXP's 13,320.
- **Mislabelled counters:**
  - `partial_dds_persistence_queue_bytes` is cumulative, not a queue;
  - the `live` download latency lane includes prefetches a read promoted.

### The second round, and why

The order puts first the pieces that move the most rows per unit of work. It also
respects one dependency: the opens fix comes before anything that adds Python work to
the worker (the in-process downloader, parallel row builds).

1. **The kept-after-build tiles held to their budget** (XS to S, bug).
   - Memory median from a tie to about 13 % ahead (about 1.88 GB), with no CPU cost.
   - Capping held images lower as well was rejected: it costs writes once item 4 lands.
2. **No Python on the open path on Windows** (S).
   - Stop registering `readlink` there and stat through links. Add a count of Python
     getattrs by kind (folder, real file, texture), so the replay shows zero Python
     calls per texture open.
   - Expected about 17 to 25 s and p95 0.8 to 1.2 ms: parity, not a lead.
     *Withdrawn 2026-12-14: links were never enabled on WinFsp, so readlink was not
     the cost. The real cause, and the native folder table we took after all, are in
     "What the second round built".*
   - **Rejected:** a native table of folder paths in aofast. It gives the same gain, but
     needs a C change and three rebuilds; kept in reserve if links inside the root turn
     out to matter.
   - To be measured next for a lead: WinFsp's file-info timeout and more dispatcher
     threads. OrthoStreamXP uses a 1 s timeout and 96 threads; real X-Plane opens with
     more threads than the harness.
3. **Level-0 rows built in parallel from the first level-0 read** (S to M).
   - Fix both read-ahead traps. Add timers inside the row build: collect, store reads,
     wait for a build slot, native call, commit. They show whether part of the 17 ms
     is a fixed cost that can be removed.
   - p95 about 14.5 ms alone; the pairing with item 4 is what passes 10 ms.
   - **Rejected:**
     - building level 0 whole on its first read gives up our p99 and slowest-read lead;
     - building level 0 ahead (stage 6b) costs downloads and writes on rows we lose.
       It stays for the image waits above p99.
4. **The cache file's levels installed into live tiles, and level stores consuming
   their images** (M to L). This single piece moves the most rows:
   - **p95:** with item 3, about 3 to 4 ms;
   - **writes:** about 19.5 to 20.1 GiB, with item 8's write-once rows about 18.6 to
     19.2;
   - **disk reads:** about 17.2 to 18.0 GiB;
   - **CPU:** tens of seconds, since coarse levels are no longer re-decoded and
     re-compressed.
   - The level-0 fallbacks must read level 2 from the file too. Otherwise the zoom-15
     images stay, and writes land around 22 GiB.
   - **Rejected:** a pack file in place of SQLite. It is riskier, and still about
     21.6 GiB on its own.
   - **Also rejected:** dropping images at the end of their hold without this piece. It
     turns 59,065 store reads into downloads on a row we already lose.
5. **The start warm rebuilt along the lines that worked** (S to M). The start-time
   whole-level build for levels 0 to 2 reuses item 3's scheduler.
   - Set the focus on the first level-0 read, keep a running mean, and plan again when
     it moves 1.5 km.
   - Give each texture the level its distance asks for, finest and nearest first,
     level 3 after.
   - Queue in the live lane at a band priority, ahead of read-ahead.
   - Prepare the texture list in the idle gap, so queueing takes under 1 s.
   - During the start, build levels 0 to 2 whole on their first read, with at most
     about 8 heavy textures at once.
   - Expected about 50 to 75 s: parity. A lead needs a faster burst (host rotation,
     which waits on the user's check that the hosts serve the same imagery) or the
     idle-gap warm (which needs a second start place to trust its guess).
6. **The in-process downloader replayed, then made the default if it holds** (S, built).
   - About -300 to -400 s of CPU (inferred), so CPU goes clearly ahead.
   - It runs after item 2, gated on open and read p95.
7. **ZL12 dropped** (S, -0.18 GB, never read). The header chunk's base comes from the
   zoom-13 images instead.
   - In the same build, add the counters item 10 needs: images fetched while the finer
     ones were in hand, and native wanted-level reads by level.
8. **Smaller pieces:**
   - **Diagnostics:** the profiler's psutil walk replaced by cheap memory reads (XS,
     -20 to -40 s), without changing the default;
   - **write-once rows:** no row files for textures whose level 0 is queued, and in-place
     stores for the 27 that were not (S, about -0.9 GiB);
   - **the hold cap:** raised during the start once item 4 lands.
9. **After an ETW trace of the page faults:** the native build buffers pooled, or
   mimalloc linked into the native library (S to M, -30 to -80 s).
10. **After the counters of item 7:**
    - level 1 not fetched when level 0 is present or safely queued (M, -0.3 to -0.6 GB);
    - the paging margin and lead trimmed (an A/B replay gated on waits in flight);
    - queued level-0 images dropped when a texture leaves the corridor;
    - one ahead level for airport textures.

Items 1, 2, 3 and 7 are small, and items 4 and 5 are the large ones. All of them can go
into the next replay. The downloader run (item 6) needs its own run in the same session.

### What the second round built (2026-12-14)

Built by one builder per item, in parallel where the code allowed, merged on one
branch, then read by three reviewers (the live-tile read path, the rest, the start
warm). Everything below has unit tests; nothing is measured in a replay yet, so every
gain named here is still an inference. Every piece has an internal `AO_*` switch for
the A/B; none adds a user option.

**1. Kept tiles held to their budget.** The cause was a bug: the tiles of load-level
builds were always kept but still counted, so every finer build was refused (the 1,397
over-budget) and only the 3,000-tile cap ever evicted. Kept tiles are now ranked and
trimmed after each keep and on each clean pass, and closing a prefetch tile takes it
out of the tally. `AO_LEVEL_BUILD_KEPT_TRIM=0` restores the old guard. With it, the
profiler reads Windows' private working set directly (4 µs against 3 ms for psutil's
walk); Linux and macOS keep their 10 s walk.

**2. Opens.** The readlink idea was wrong: mfusepy lays out `fuse_operations` in
libfuse 2's order, WinFsp's header in another, so our readlink sat in another slot and
links were never on. The builder then found the real cause in a lab mount:

- D: carries a file system filter (most likely Xbox's game filter: D: is a games
  drive). Through it, every file opened via a mount point on D: first opens its folder:
  one getattr, one opendir and one releasedir per open, 3,200 of 3,200 texture opens.
  A mount point on C:, or the same mount opened by volume name, shows none.
- Each of those calls is a Python callback, and each waits for the interpreter lock
  behind whatever else is running: that is the serial stage, and why it grows with
  Python work in flight. OrthoStreamXP gets the same folder opens but answers them
  without a global lock.
- More dispatcher threads change nothing (`AO_FUSE_THREAD_COUNT=96` in the lab).
- **Built:** no opendir or releasedir on Windows, and a folder's getattr kept in
  memory for a second. In the lab under load: open p50 -53 %, p99 -40 %; with one
  thread holding the lock, p50 77 ms to 27 ms. `AO_FUSE_FOLDER_CALLBACKS=1` turns it
  off.
- **Also built:** aofast answers folder getattrs natively (aofast 1.4.0), for folders
  Python has already answered as folders, for 10 s; mkdir, rmdir, rename and unmount
  drop them. A texture open now reaches no Python callback; a .ter open keeps its own
  getattr, open and release, since .ter files are served from Python. In the lab on
  D:, the open's serial part at p50 / p99: 0.20 / 0.35 ms under eight Python loops
  (lever 1 alone 0.54 / 1.17, C: 0.11 / 0.21), and 0.26 / 0.46 ms with one thread
  holding the lock (lever 1 alone 30.6 / 172). `AO_NATIVE_FOLDER_GETATTR=0` turns it
  off. The library ships when CI rebuilds it; the replay uses a local build.
- Readlink is also off on Windows now (`AO_FUSE_READLINK=1` brings it back), and the
  replay counts Python getattrs and opens by kind (`fuse_py_*`).
- For benchmarks: where the mount point sits changes the open numbers.

**3. Level-0 rows built ahead.** Two findings changed the estimate:

- Each 1 MB read built two rows to serve one: X-Plane's reads overlap the row before,
  and that row was rebuilt and thrown away. Rows already built are now trimmed from a
  read's build (`AO_ROW_TRIM`).
- Windows' 15.6 ms timer tick slows the handoff of Python's lock between threads,
  which matches the 15.5 ms floor and the 34.5 to 36 ms bump in the read times.
  AutoOrtho now asks for a 1 ms timer, hands the lock over every 2 ms and opts out of
  power throttling while its tile cache runs, and undoes all three when it stops
  (`AO_WINDOWS_TIMER_MS`, `AO_GIL_SWITCH_MS`). In a test with the same load the median
  wait for the lock fell from 32 ms to 6 ms. The cost is a little more power use,
  which matters on laptops.
- The row scheduler builds level-0 rows ahead of the reads (3 in flight per texture,
  up to 8 ahead), and the dead read-ahead is fixed. After review, work ahead commits
  only rows whose images are all here, at any priority: only the row a read waits for
  may be painted.

**4. The cache file's levels in live tiles.** Live tiles read the levels a texture's
cache file holds instead of building them, fallbacks paint from those levels, and
level stores consume the images of the levels they wrote. A prefetched image of a
level the file holds is dropped at the end of its hold. Switches: `AO_FILE_LEVELS`,
`AO_FILE_LEVEL_FALLBACKS`, `AO_CONSUME_LEVEL_IMAGES`.

**5. The start warm.** Built as planned: the focus from X-Plane's first level-0 read
and a running mean, the plan from the paging model within a 1 GB budget, the list
made in the idle gap, the live lane behind every read X-Plane waits on, and whole
builds of levels 0 to 2 while the start lasts, at most 8 heavy textures at once. It
never paints: a level missing an image is left to the reads. `AO_START_WARM=0` turns
it off; the idle-gap download warm is a hook, off.

Its review found that the warm still got in the reads' way, and all of it is fixed:

- **The rest of each planned level 0:** it was queued in the live lane outside the
  warm's image cap, about 7,000 images across 8 textures, ahead of the far-texture
  prefetch and never withdrawn. Planned jobs now ask for their sliding window only.
  The rest is queued when a read wants it, and the warm takes its queued images back
  when a plan drops them.
- **Coarser levels:** they were derived at X-Plane's own build priority with no thread
  cap. They now take the warm's priority and a cap.
- **Reads behind warm builds:** a read could wait behind a warm build of its level. The
  build is now raised when a read waits on it, and it claims the level only when no
  read is building rows of it.
- **Painted levels:** a corrupt image could paint a level marked built. That level is
  now refused.
- **Order:** jobs go by plan rank, so the nearest texture is ready first.
- **Read jobs:** jobs of reads the warm hurried get their old lead back when the start
  ends.
- **Planning:** switching prefetch off and on plans again, and textures that load after
  the plan join it.
- **Memory:** the budget counts the images held as well as the levels, and the warm
  goes idle when memory is tight.

**7. ZL12 dropped.** The base level is now the load level: four ZL13 images for a ZL16
texture instead of one ZL12, with every coarser level halved from it. About -196 MB of
downloads on ref1 before second-order effects. The paging prefetch already fetched
those four ZL13 images for every texture it touched, so the base costs no extra
download on ref1. `AO_ZL12_BASE=1` restores the old base. The counters item 10 needs
are in: downloads whose four finer images were at hand (`dl_derivable_*`), native
reads by level, and the reads of a file's last pages.

- **A cost to decide before the release:** the base images are kept for good and do
  not count against the cache size limit, as before, but there are now four per
  texture. That is about 4 times the permanent disk use: roughly 0.6 GB per 8,000
  textures of new ground against 0.16 GB. Options: count them in the limit, cap them,
  or let base images of long-unvisited areas go.
- **Writes:** the ZL13 base images are written at once and never consumed, about
  0.27 GB more writes on ref1, against item 4's cut.

**What the reviews changed.** Fixed and merged:

- A reopen never rebuilt painted levels and served the same painted bytes again.
  This predates the round; its build coordinators are now reset, the base and every
  coarser level as one group.
- A config written by 3.1.0 kept the old ZL12 base setting. The base zoom now never
  goes below 13, and the old 12 is reset on load.
- The row scheduler could lose the rest of level 0 when a job ended early, and
  counted rows twice.
- Timers and probes published about 20 counters per row build. They now sum locally.
- The kept-tile budget could be exceeded until the next clean pass.
- The image-store check behind `dl_derivable_*` ran on the download thread. It now
  runs in batches on its own thread.

- A race could install the base level from the file without its coarser levels,
  which then stayed unbuilt while the texture was open. The base and every coarser
  level now go in from the file only together, and a coarser level missing under a
  built base is halved from it.
- The levels of pre-3.6.0 cache files are now installed too.
- The re-download guard now covers prefetched images.
- Which levels a file holds is now looked up once per texture every 5 s, not on
  every read.

**The replay.** Same scenarios and settings as 2026-12-10:

1. ref1 with round 2.
2. ref1 with round 2 and the in-process downloader (item 6).
3. heli1 with round 2.
4. heli1 with OrthoStreamXP.

About 7.5 hours, on an idle PC. The counters to check first are `fuse_py_getattr_folder`, close
to zero, and `native_folder_getattr`, close to the number of texture and .ter opens.

## The replay of 2026-12-14

Round 2 at 24de2ff4 (R2) on ref1, cold, with the pins of 2026-12-10 and the locally
built aofast 1.4.0. The user stopped the session after this run, so that the
in-process downloader and heli1 are measured on the fixed code. Against round 1
(P4on) and OrthoStreamXP (OSXP2):

| Row | OSXP2 | P4on | R2 |
|---|---:|---:|---:|
| CPU, all | 1,789 s | 1,867 s | 1,733 s |
| Read p50 / p95 / p99 | 0.31 / 9.62 / 368 ms | 0.13 / 19.8 / 89 ms | 0.13 / 3.70 / 111 ms |
| Read wait, total | 1,056 s | 459 s | 474 s |
| Loading-screen wait | 64 s | 150 s | 220 s |
| Flight wait | 992 s | 309 s | 253 s |
| Flight reads over 1 s | 21 | 1 | 13 |
| Slowest read | 6.3 s | 3.2 s | 10.6 s |
| Unread open p95 / total | 0.82 ms / 16.7 s | 3.58 ms / 59.1 s | 0.58 ms / 11.8 s |
| Memory median / peak | 2.17 / 4.05 GB | 2.16 / 2.53 GB | 6.96 / 8.33 GB |
| Written | 20.1 GB | 26.7 GB | 31.6 GB |
| Read from disk | 18.7 GB | 21.9 GB | 35.7 GB |
| Downloaded | 9.44 GB | 10.39 GB | 10.43 GB |

Opens are now ahead: `fuse_py_getattr_folder` was 634 against 154,855
`native_folder_getattr`, so the folder getattrs no longer reach Python. CPU, read
p95 and p99 and the flight wait are ahead too. Two regressions came with the round;
both are fixed (below) and wait for the next replay.

**The loading-screen burst (item 5 against the download stage).** About 120 s into
the start, the start warm queued 1,430 images just as X-Plane read levels 1 to 3 of
about a dozen 8192 px textures. Those reads waited 6 to 10 s for 16 ZL14 images each
(0.16 s in round 1). The images were not slow to arrive: they waited for admission
into the download stage.

- The warm asked at live priorities (36 to 47), so the stage counted it as live. It
  could take every slot, including the 80 kept back for live work.
- A worker admitted whatever it held whenever a slot was free, and never looked at
  the ordered deferred queue. About 5,000 warm images that ranked below the reads,
  and came later, went in ahead of them.

The fix:

- The warm's planned images count as background at the stage. Images a read raised,
  and the read work the warm adopted, stay live.
- Admission takes the best deferred image first, in every phase. The deferred queue
  is two heaps with an O(log n) head.
- Row-ahead windows go at 21, behind the middle band (reads ask at up to 20.25 there).
  A merge with the warm keeps the read job's lead limit.
- A new counter, `dl_admit_wait:<band>:<phase>:<bucket>`, records each image's wait
  for admission.

**Textures not stored whole (item 4 against the complete store).** Memory rose by
about 200 MB a minute to the 8 GB limit, row files grew from 0.63 to 8.19 GiB, and
images released after a build fell from 5.03 to 0.25 GB.

- A texture is stored whole only when a level build finds every level present.
- Item 4 fills coarser levels from the cache file, or halves them from the base,
  without a build. X-Plane reads level 0 first, so on every reopen the coarser levels
  arrived last, and nothing asked for the store.
- 46 textures were stored whole against 304 in round 1. Another 255 were left with
  all of level 0 in row records. Their images were never consumed or released, and
  their tiles never left memory.
- Each read after a store made in the middle of an open loaded the whole file to an
  install that is always refused: 229 loads, 9.7 GB of the 13.8 GB rise in disk reads.
  Item 4's own file-level reads, 5.25 GB, are meant (round 1 rebuilt those levels
  from images).

The fix:

- The store check runs after file levels are installed, after halving, and after the
  row-record promotion.
- One store at a time per tile.
- A read skips the whole-file load once a row of level 0 was served in the open.
- The next flight also completes the textures a run left in rows.
- Switches: `AO_COMPLETE_AFTER_FILE_LEVELS`, `AO_SKIP_FUTILE_CACHE_LOADS`.

**Not explained yet:** ZL15 downloads rose by 0.30 GB, and `chunk_promoted` rose
from 1,407 to 16,377. Both may fall with fewer reopens.

**The next replay:** ref1 with both fixes (R3), then ref1 with the in-process
downloader (R3inproc). Check these first:

- `dl_admit_wait` for near and middle reads in the load phase;
- the number of complete stores, against about 300 in round 1;
- memory against round 1.

heli1 waits for these results.

## The night and day of 2026-12-15

Three versions on ref1 (R3, R4, R5), then OrthoStreamXP 2.2.1 on the same trace, then
races on the loading screen alone. All cold, same PC, same pins. R4 and R5 ran with
`AO_PAGING_TIGHT=1` and `AO_CORRIDOR_DROP_REST=1`, which are **off by default in the
code**: their rows hold only with both on.

| Version | Commit | What it adds |
|---|---|---|
| R3 | `13098ea8` | the two fixes of 2026-12-14 |
| R4 | `c4b24b30` | fewer downloads: a level the texture already holds is not fetched again for a fallback (on); tighter prefetch rings, and prefetch that leaves the corridor stops fetching (both off by default) |
| R5 | `0da55020` | loading: the start is planned at a fixed 0.9 s after X-Plane's first level-0 read, download processes started before the burst. Writes: level 0's rows written once, images of levels the file already holds dropped |
| R6 | `c9333f5d` | the four fixes below |

**The version to beat is now OrthoStreamXP 2.2.1** (released 2026-12-14; agreed with the
user 2026-12-15). One ref1 run each; memory and disk in GiB, downloads in GB:

| Row | OSXP 2.1.1 | OSXP 2.2.1 | R3 | R4 | R5 | R5 against 2.2.1 |
|---|---:|---:|---:|---:|---:|---|
| CPU, all | 1,789 s | 2,154 s | 1,710 s | 1,379 s | 1,413 s | ahead |
| Memory median | 2.17 | 2.19 | 1.87 | 1.67 | 1.76 | ahead |
| Memory peak | 4.05 | 3.80 | 2.29 | 2.17 | 2.30 | ahead |
| Written | 20.1 | 20.1 | 20.6 | 19.1 | 18.5 | ahead |
| Read from disk | 18.7 | 19.0 | 21.0 | 19.7 | 19.7 | **behind, 4 %** |
| Downloaded | 9.44 | 9.48 | 10.45 | 9.74 | 9.75 | **behind, 3 %** |
| Read wait, total | 1,056 s | 1,115 s | 539 s | 266 s | 176 s | ahead |
| Loading-screen wait | 64 s | 35 s | 322 s | 177 s | 65 s | **behind** |
| Flight wait | 992 s | 1,081 s | 217 s | 89 s | 111 s | ahead |
| Flight reads over 1 s | 21 | 74 | 21 | 0 | 2 | ahead |
| Read p50 | 0.31 ms | 0.34 ms | 0.14 ms | 0.14 ms | 0.13 ms | ahead |
| Read p95 | 9.6 ms | 18.5 ms | 4.4 ms | 3.2 ms | 3.2 ms | ahead |
| Read p99 | 368 ms | 374 ms | 149 ms | 49 ms | 34 ms | ahead |
| Slowest read | 6.3 s | 6.4 s | 4.8 s | 3.3 s | 5.7 s | ahead |
| Unread open p95 | 0.82 ms | 0.79 ms | 0.57 ms | 0.55 ms | 0.53 ms | ahead |
| Wanted levels not real | 6 | 4 | 0 | 0 | 0 | ahead (see below) |

- **2.2.1's prepare-ahead did not shorten its flight waits.** It prepared 37 areas
  (6,910 textures) ahead, and its flight wait was 1,081 s against 992 s for 2.1.1. It
  prepares levels 3 and 4; the waits in flight are for levels 0 to 2. Its CPU rose by
  365 s.
- **Quality units differ.** OrthoStreamXP's 4 are out of 13,326 wanted-level reads. Ours
  counts only the reads Python answered (346), where 0 were not real. Over all levels R5
  served 4 stand-ins near the aircraft.
- **heli1 has not been run** on any version since 6a, nor on OrthoStreamXP.

### The loading screen: races on ref1's first minutes

`ref1load` is ref1's loading screen alone (9,098 reads, 2.6 min). The versions run in
turn, back to back, so the network is the same for all.

| Version, three runs each | Wait | Reads over 1 s | CPU | Peak memory |
|---|---:|---:|---:|---:|
| OrthoStreamXP 2.2.1 | 35.7 / 39.2 / 34.2 s | 0 | 148 to 163 s | 4.2 GB |
| R5 | 54.2 / 57.8 / 64.0 s | 8 to 9 | 109 to 110 s | 2.1 to 2.3 GB |

The two switches built for it, on R5, two runs each:

| Variant | Wait | Downloaded | Result |
|---|---:|---:|---|
| defaults | 60.0 / 52.2 s | 0.448 GB | |
| `AO_DL_FAR_SHARE=0.5` | 64.2 / 62.1 s | 0.45 GB | no help: download order is not the cause |
| `AO_START_IDLE_WARM=1` | 34.1 / 33.2 s | 0.585 GB | level with 2.2.1, for 0.14 GB more |
| both | 32.9 / 34.7 s | 0.586 GB | the same as the idle warm alone |

The idle warm fetches level 3 of the distant ground in the quiet gap before X-Plane's
burst. It asked for 11,984 images, of which 3,228 to 4,132 were read; its guess of the
position was 24.6 km off. Fewer unread images is the way to make it cheaper.

**Why our burst is slower:** Python, not the network. Both programs need about 18,000
images (300 MB) in the burst. OrthoStreamXP takes 4 to 6 s and we take about 10 s, and
the interpreter lock is held for 8.9 s of those. The largest avoidable piece was asking
the image store again for each image before its download (1.2 s of lock time), then the
wake messages to the download client (0.45 s).

### What was found and fixed for R6

1. **Keep mark lost** (`7e211fc5`). A function was used before it was defined at import,
   so images moved over from the old cache layout lost the mark that keeps them. Came with
   round 2, so it is in no release. A failure there is now a warning in the log.
2. **Scenery files read whole** (`d4976aba`). To see whether a packed DSF is packed (its
   first 6 bytes), we read all of it, and then unpacked all of it, only to read the list
   of names in its first 8 KB. On ref1 that was 44 files, 363 MB packed and 754 MB
   unpacked: about 1.1 GB of disk reads, more than the gap to 2.2.1 (0.75 GB). Now it
   stops after the names.
3. **Missing images asked for once** (`c9333f5d`). A texture's own lookup is trusted for
   30 s (`AO_CHUNK_MISS_MEMO_S`, 0 turns it off; counter
   `chunk_store_reads_known_missing`).
4. **One wake per burst** to the download client instead of one per request (the same
   commit).

### R6 on the short replays (2026-12-15, 13:49 to 14:21)

**Smoke:** no read errors, no read over 1 s. Read from disk 0.48 GiB (R5: 0.95), CPU 97 s
(108), read wait 14.2 s (11.1). R5's smoke ran ten hours earlier, so the wait does not
compare; the race does.

**Loading race:** 11 runs in turn, back to back, no read errors. Decimal GB.

| Version | Wait | Mean | Reads over 1 s | CPU | Peak memory | Read from disk | Written | Downloaded |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| R6 with the idle warm | 27.6 / 30.0 / 31.3 s | **29.6 s** | 0 | 105 to 108 s | 2.3 to 2.4 | 0.87 to 0.88 | 1.48 to 1.49 | 0.585 |
| OrthoStreamXP 2.2.1 | 33.9 / 34.5 / 38.5 s | 35.6 s | 0 | 157 to 189 s | 4.1 to 4.2 | 0.68 to 0.69 | 0.95 | not recorded here |
| R6, defaults | 50.4 / 53.4 / 55.3 s | 53.0 s | 6 to 8 | 99 s | 2.0 to 2.4 | 0.72 to 0.75 | 1.31 | 0.447 to 0.448 |
| R5, defaults | 61.6 / 62.2 s | 61.9 s | 8 to 10 | 103 to 110 s | 2.1 to 2.3 | 1.13 to 1.17 | 1.37 to 1.38 | 0.448 |

- **The idle warm puts the loading screen ahead** of 2.2.1 for the first time: all three
  runs are faster than its fastest. It costs 0.14 GB of downloads, 0.14 GB of disk reads
  and 0.17 GB of writes.
- **Fixes 2 to 4 without it:** the wait is 14 % lower than R5's, and disk reads are 0.41 GB
  lower, which is the size of the DSF reads that went away.
- **Not shown by this:** the row over a whole flight. ref1 has not run on R6.
- On the loading screen alone we still write more than 2.2.1 and read slightly more. Over
  ref1 the writes are ahead.

### What is left, row by row

| Row | State | Next |
|---|---|---|
| Read from disk | fix 2 should put it ahead (estimate: about 18.7 GiB against 19.0, plus about 0.1 with the idle warm); not measured over a flight | ref1 on R6 |
| Loading screen | ahead with the idle warm (29.6 against 35.6 s), behind without it (53.0 s) | the user decides its default, or it is narrowed first |
| Downloaded | 0.27 GB behind, and the idle warm adds 0.14 | fewer prefetched images that are never read, and fewer in the idle warm (below) |
| All others | ahead on ref1 | keep, and confirm on heli1 |

**The downloads row needs a new piece.** The level-1 skip (`AO_SKIP_LEVEL1_WITH_LEVEL0`,
built, off) would save nothing on ref1: its counters in R4 and R5 show that all 656 and
655 prefetch jobs it could act on found no level 0 at hand or on its way
(`prefetch_l1_jobs:none`). All images that finer ones at hand could have replaced come to
0.04 GB in R5 (`dl_derivable_bytes`). What is left to cut is prefetch that nobody reads:
22,699 images in R5 (`prefetch_ledger_unread_chunks`; R3 45,088 before the tight rings),
about 0.42 GB at the average image size, which is an estimate.

Further pieces, sized from the same analysis and not built: the ZL13 base images kept out
of the database's write-ahead log (0.57 GiB less written, 0.5 to 0.7 GiB less read);
levels of a cache file loaded only when read; downloads spread over Bing's host names,
which first needs the user's check that they serve the same imagery.

## R7 download experiment, 2026-12-15

The next full ref1 ran on R7 (`6499f265`). R6 remains available as a control if
a result regresses. Both use the same balanced policy, zoom settings, native
library and tight prefetch switches. The idle warm stays optional.

### Which downloads can change

R5's last logged settlement classified 351,023,886 bytes in 19,868 images as
finer than the level used. Full-detail prefetch accounted for 12,681 of these
images, paging for 5,443 and startup for 1,744. Another 94,373,799 bytes in
5,348 images were on unread textures, including 3,916 from terrain preparation.
The prefetch ledger's 22,699 outstanding or unread requests measure a different
population. They cannot be added to these figures or treated as a byte saving.
Settlement can also precede later use. R7's `AO_DL_LEVEL_STATS` breaks down
unwanted bytes by class, source and level to help explain the next result.

### Changes under test

- `AO_START_IDLE_SELECTIVE` keeps level 3 throughout the idle warm. It asks for
  the last three rows of level 2 only inside that level's predicted range plus
  28 km for uncertainty in the position inferred from scenery files. R6's
  position error on ref1 was 24.6 km. The focused and live paths are unchanged.
- `AO_PAGING_ADAPTIVE` with tight paging, an active builder and the DDS cache
  keeps the measured rings. It limits distant level-0 guesses on slow, turning
  or grazing paths. On a steady crossing the first level-1 request may arrive
  before level 0 enters the plan. Allow two planning cycles for a complete
  build, recheck the file each cycle, and fall back to the level-1 request at
  28 seconds of predicted lead if the file is still missing.
- The same switch allows one velocity candidate to retain up to 1,024 images
  across batches for a complete 8,192-pixel texture. The usual pool holds at
  most 512. The byte and queue limits still apply. The candidate skips row
  writes while reserved and releases the reservation with its lease.

### Offline check

At five-second intervals, project the recorded track straight ahead with a
90-second lead, the measured ring constant of 3,690.5 and loaded textures
only. Count a level as used on its first read at that level or finer.

| Trace | First level-1 requests deferred | Of these, later read at level 0 | Unused level-0 plans removed | Previously timely plans lost | Leads cut below 20 s |
|---|---:|---:|---:|---:|---:|
| ref1 | 139 | 135 | 10 of 26 | 0 | 7 |
| heli1 | 0 | 0 | 6 of 7 | 0 | 0 |

The removed plans cover 9,472 and 4,608 potential images. A plan can be
cancelled, cached or only partly downloaded. Only the timed replay measures
bytes, waits and the effect of queue and build contention.

### Tests and short replays

The 196-file Windows run passed 3,548 tests and skipped 58. All 73 failures
and 18 errors matched R6 by name. The older list misses two collection errors
in test_aoconfig and test_qt_ui, also reproduced on R5. The raw harness
includes six log messages from the crash collector. The 58 files run before
the final timing adjustment gave the same results on repeat. Linux passed
938 tests and skipped three across 29 files. On both platforms each test
file ran separately with a scratch home.

Smoke completed 7,671 reads without errors, with 11.2 seconds total wait
and a maximum of 295 ms. The three versions took turns on one idle PC
(15:48 to 16:12 local). All nine finished 9,098 reads without errors.
One earlier attempt stopped at the idle check before reading anything.

| Version | Wait per run, s | Mean, s | Reads over 1 s | Disk reads, decimal GB | Downloads, decimal GB |
|---|---|---:|---:|---|---|
| R7 selective idle warm | 27.8 / 28.9 / 29.3 | 28.6 | 0 | 0.79–0.81 | 0.529 |
| R6 idle warm | 28.4 / 30.6 / 30.3 | 29.8 | 0 | 0.86–0.87 | 0.585–0.586 |
| OrthoStreamXP 2.2.1 | 48.0 / 45.9 / 74.2 | 56.0 | 16 | 0.57–0.68 | unavailable |

R7 asked for 8,904 images in the gap, down from 11,984. The new warm saved
56 MB per load against R6. The speed of 2.2.1 varied considerably, so keep
its earlier full-flight target for the release decision.

### Cold ref1 on R7, 16:13 to 18:17 local

One run each. The R5 and 2.2.1 full flights are earlier runs from the same
day. Only the short comparison above ran back to back. R7 used
`AO_PAGING_TIGHT`, `AO_CORRIDOR_DROP_REST`, `AO_START_IDLE_WARM`,
`AO_START_IDLE_SELECTIVE`, `AO_PAGING_ADAPTIVE` and `AO_DL_LEVEL_STATS`,
each set to 1. The harness accepted the run and the app stopped cleanly.

| Row | R5 | R7 | 2.2.1 | R7 against 2.2.1 |
|---|---:|---:|---:|---|
| Reads / errors | 75,277 / 0 | 75,277 / 0 | 75,277 / 0 | level |
| Processor time, s | 1,413 | 1,416 | 2,154 | ahead |
| Memory median / peak, GiB | 1.76 / 2.30 | 2.10 / 3.08 | 2.19 / 3.80 | ahead |
| Written, GiB | 18.5 | 20.3 | 20.1 | behind |
| Read, GiB | 19.7 | 47.0 | 19.0 | behind |
| Downloaded, decimal GB | 9.75 | 9.29 | 9.48 | ahead |
| Wait total, s | 176 | 74.1 | 1,115 | ahead |
| Loading, s | 65 | 30.4 | 35 | ahead |
| In flight, s | 111 | 43.7 | 1,081 | ahead |
| In flight over 1 s | 2 | 4 | 74 | ahead |
| Read p50 / p95 / p99, ms | 0.13 / 3.23 / 33.91 | 0.12 / 0.60 / 7.00 | 0.34 / 18.54 / 373.86 | ahead |
| Slowest read, s | 5.73 | 6.02 | 6.44 | ahead |
| Unread opens p95, ms | 0.529 | 0.550 | 0.791 | ahead |
| Wanted level missing | 0 of 346 | 0 of 212 | 4 of 13,326 | coverage differs |

The 2.2.1 download total combines 6.47 GB ahead and 3.01 GB from reads.
AutoOrtho's last row covers Python responses only. The separate counter
`read_served_standin_near` counted four in R5 and four in R7. Two R7 flight
reads took just over six seconds. The overall wait fell, but long flight
reads and memory increased against R5.

### Why the disk rows moved

R7 completed 281 streaming builds against 22 on R5. All had zero fallbacks
and zero missing images. Of the 262 large ones, 154 already had levels 1 and
coarser saved. The other 108 already had levels 2 and coarser. The 108
missing level-1 grids match the size of the observed drop in paging
downloads at zoom 16, from 114,528 to 86,880 images. Downloads classified
as too fine actually rose from 351 to 410 MB, so a fall in that category
cannot explain the win.

| Read component, GiB | R5 | R7 |
|---|---:|---:|
| Native reads served from files | 11.60 | 22.97 |
| Live tile level reads from files | 4.60 | 1.25 |
| Two passes over completed staged files, estimated | 0.58 | 22.23 |
| Remainder | 2.95 | 0.52 |
| Process read total | 19.74 | 46.97 |

The first two are application counters. The staging estimate uses the
logged grid sizes, BC1 and two complete file reads, one in
`BackgroundDDSBuilder._manifest_rows_for_file` and another in
`DynamicDDSCache._store_from_file`. These are process I/O bytes,
which can include OS cache hits. Removing both staging reads alone would
still leave about 24.7 GiB. Full-file replacement also rewrites about
1.9 GiB of already present coarser levels. The in-place completion count
fell from 276 to 26.

Keep R7 frozen. The next experiment should leave level 0 with the live
builder, keep its source images until it is saved, and build only a missing
level 1 from exact images already held. Check that neither duplicate
downloads nor six-second waits rise. Hold defaults and heli1 until the
disk rows and the previous leads have been verified on another full flight.

## R8 disk experiment, 2026-12-15

R8 (`b35fa0ff`) adds `AO_PAGING_LEVEL1_ONLY=1` to R7's six switches for
the bench. All remain off by default. When a full-detail prefetch finishes
a large grid, check the cache's contiguous run of real levels. If level 1
is already present, leave the file alone. If the run starts at level 2,
finalize the native build in a pooled buffer and save just level 1. Require
a complete decode with no fallback or missing images. Only consume images
for the saved level after checking that the run reaches it. Preserve the
level-0 source images for the live build. Never mark the partial file as a
completed level-0 build. Other cases keep R7's original path.

### Checks before replay

A scratch checkout with the benchmark library and the same 1,024 JPEGs
per build gave the following process I/O in MiB. Each row measures the
background job alone. The live read was checked separately and made no
downloads in either R8 case.

| Finest level already saved | R7 read / written | R8 read / written |
|---|---:|---:|
| 1 | 85.368 / 42.674 | 0.001 / 0.000 |
| 2 | 85.340 / 42.674 | 0.002 / 8.001 |

The new level matched the original whole-file build byte for byte. The
coarser levels stayed unchanged. All 50 live file-level tests also passed
with the benchmark library. Linux passed 942 tests and skipped three in
29 files. The main risk is how often a live read has to wait for level 0,
and whether its images remain available for the whole lead time.

### Regression tests and preliminary results

The full Windows run covered 196 files. It had 3,551 passes, 58 skips,
74 failures and 18 errors. The one additional failure against R7 measured
87.8 ms for a Python Event wait with a 90 ms minimum. It passed on its own
and in a rerun of the whole file. Using the rerun gives 3,552 passes and
the same 73 failures and 18 errors as R7. The older baseline still omits
two collection errors seen since R5.

The 7,671-read smoke replay had zero errors and no read over one second.
Total wait was 11.4 s against R7's 11.2. Reads and writes were 0.53 and
1.21 GiB against 0.51 and 1.18. Both downloaded 0.52 GB. Neither exercised
a large background build. R7's first such build on ref1 was over six
minutes into the replay.

A separate three-minute segment starting at 925 s included a short lead-in
of scenery opens from the recording. R7 and R8 ran back to back on cold
caches. Both had 1,499 reads with no errors. R8 read 843 MiB against 792
and wrote 1,398 MiB against 1,327. No R8 build saw the required saved levels
in this slice, so it could not establish the effect of the new path.

### R8 cold ref1, 19:54 to 21:58 local

The replay and scoring completed cleanly. One full run per version.
R7 and OrthoStreamXP 2.2.1 came from earlier in the day. Network and
background load can differ. Lower values are better for these rows.

| Row | R7 | R8 | OrthoStreamXP 2.2.1 |
|---|---:|---:|---:|
| Reads / errors | 75,277 / 0 | 75,277 / 0 | 75,277 / 0 |
| Process reads, GiB | 46.97 | 18.31 | 19.01 |
| Process writes, GiB | 20.31 | 18.66 | 20.08 |
| Downloads, decimal GB | 9.29 | 9.28 | 9.48 |
| CPU, s | 1,416 | 1,486 | 2,154 |
| Median memory, GiB | 2.1000 | 2.1943 | 2.1905 |
| Peak memory, GiB | 3.08 | 2.45 | 3.80 |
| Loading wait, s | 30.4 | 31.8 | 34.6 |
| In-flight wait, s | 43.7 | 130.7 | 1,080.7 |
| Total wait, s | 74.1 | 162.4 | 1,115.3 |
| In-flight reads over 1 s | 4 | 11 | 74 |
| Read p50 / p95 / p99, ms | 0.12 / 0.60 / 7.00 | 0.13 / 2.68 / 27.50 | 0.34 / 18.54 / 373.86 |
| Maximum read, s | 6.018 | 6.019 | 6.444 |
| Unread open p95, ms | 0.550 | 0.513 | 0.791 |

R8 skipped 149 complete builds with level 1 already saved and wrote only
level 1 for 106 more. Just 23 full streaming builds remained. In-place
completions went from 26 to 272. Both disk rows moved ahead. Median
memory was 3.91 MiB higher than 2.2.1, a small difference hidden by rounding
and too close for a reliable ranking from single runs.

### Quality and remaining work

R8 had 33 near stand-in reads on five textures, up from four reads on two
textures in R7. Another five R8 reads were in the middle band. Five reads
waited just over six seconds. The 19 near stand-in reads of
`28416_14464_BI16.dds` alone account for more than half of the 33.
Four of the five affected near textures match images that exhausted three
broker timeout attempts. The fifth, `28400_14464_BI16.dds`, has no such
match. This association does not isolate a cause.

The separate wanted-level counter recorded one stand-in in 217 Python
responses against zero in 212 for R7. OrthoStreamXP recorded four in
13,326 using different coverage. A quality win cannot be inferred from
these counts. Check missing-image delivery and late live level-0 reads,
then retest waits, fidelity and median memory before choosing defaults
or moving to heli1. Keep the disk and download gains as constraints.

## R9 plan for flight waits, quality and memory

*Implemented and tested locally. Smoke completed 2026-12-16. The approach sample and ref1 remain open.*

Start from R8 (`b35fa0ff`) with the six R7 switches and
`AO_PAGING_LEVEL1_ONLY=1`. Keep the selective idle warm, the same zoom
and balanced wait policy, the level-1-only store and in-place completion.
Keep R7 as the reference for responsiveness. Test each change separately
behind a bench switch before combining the winners. Leave defaults alone.

### R9 implementation and local checks

*2026-12-16.* The frozen code is `dd256065` on `merge-r2`. It includes
`600768bc` and a fix for scheduler requests without a reason label.
The first Linux pass caught that case in the start warm. All four
experiments are off by default. The bench keeps R8's wait policy, zoom,
level-1 store and selective idle warm.

| Test switch | Change | Evidence to look for |
|---|---|---|
| `AO_LATE_READ_TRACE` | Record queue, dispatch, broker start, outcome, retry delay, promotion, row stages and first use. Count direct and Python opens by requested level separately. | `Late read` samples, `late_*` counters, timings and memory gauges |
| `AO_IMMINENT_PROMOTION` | On a near level-0 read, raise existing requests for the next row to priority 1. A current read at priority 0 can promote the actual owner through a coalesced waiter. | `imminent_images_promoted`, exhausted images, near stand-ins and the slowest reads |
| `AO_EARLY_ROWS` | On a steady approach with fixed target zoom, try rows 0 and 1 of one completed prefetch with level 1 on disk. Use the row scheduler with one build at a time and exact local JPEGs only. | `early_rows_started`, `early_rows_cache_miss`, `early_rows_built`, `early_rows_end_adopted` |
| `AO_RELEASE_IDLE_BUFFERS` | Between ordinary cleaner polls, revisit up to 256 recently closed or released texture IDs every two seconds. Require the same idle tile and a pinned, complete direct entry at its target zoom. | `idle_buffers_released`, cumulative `idle_buffer_bytes_released`, median working set and repeat disk reads |

The trace keeps up to 4,096 image histories with three slow or failed
attempts each and 4,096 recent row records. A read of at least 100 ms or
one served with a substitute can emit detail. The limits are 32 startup
samples and 256 flight samples per worker. Each carries at most four
level-0 rows and three image samples per row. The local `late_reads.py`
converts these log records to CSV. Match the owner sequence and the
velocity generation where available. A coordinate match may belong to
an earlier owner. The span from send to the client's STARTED notification
includes transport. The ready flag is sampled at completion. Level-0
substitute byte counts use proportional row provenance. The retained
JPEG gauge can overlap pending bytes in the image store.

The speculative job can start up to ten seconds before the predicted
crossing. Its two compressed rows count against the kept-tile budget.
It expires two seconds after the prediction. Turns, pressure and target
changes release the hold once the worker exits. Live work adopts exact
rows through the existing coverage map and can start the normal window.
There is no speculative rest-of-level download or partial-row write.
An open alone does not prove X-Plane used both rows. Compare first and
later read times with the counters and recorded offsets.

Retry timing is unchanged. R8 shows exhausted requests but does not
establish that shortening a retry would help. The tests cover the
three-timeout cap, unanswered hold, delayed success, cancellation, one
owner, eviction during a build, exact row manifests, preserved saved
levels, budget refusal and a tile replaced during a direct-file check.

| Local validation | Result |
|---|---|
| Windows, all 197 files | 3,575 passed, 58 skipped, 73 failed, 18 errors. Every failure and error was present on R8. |
| Linux under WSL, 39 files on the corrected revision | 1,230 passed, 5 skipped, no failures or errors |
| Windows, frozen checkout and local DLL, four R9 switches on | 461 passed in 12 files |
| Windows, all seven R8 and four R9 switches on | 24 selected checks passed in six files |

The scheduler fix landed during the Windows suite. The first 68 files
were repeated on the corrected code. Their repeats and the remaining
129 files form the verified result. The two collection errors in
`test_aoconfig.py` and `test_qt_ui.py` are absent from the older
known list but present on R8. Exclude captured crash-collector log lines
when comparing pytest names. Windows results are in
`tools/out/tests-r9-verified.txt` and `tools/out/names-r9-pytest.txt`
under the bench root. Linux results are in `nopen/linux-r9b-prepared.txt`.

The bench is `D:/ao-bench/p12` and the frozen checkout is
`D:/ao-bench/autoortho-p12b`. The earlier `autoortho-p12` points to the
superseded revision. The runner keeps the
eleven pinned settings and the local native library. The session accepts
`smoke-control`, `smoke-trace`, `smoke-promotion`, `smoke-early` and
`smoke-release` separately. The `smoke` step selects all four together.
Each profile explicitly turns off unused experiments. The comparison
reports which paths ran. An empty counter is insufficient evidence.
The flight sample still needs a seeded partial cache and preceding
approach activity before the full cold flight.

### R9 smoke against R8 on 2026-12-16

R9 with all four switches ran first at 08:40 local, followed by R8 at
08:43. Both used cold caches, the same native library and the seven R8
switches. Both processed 7,671 loading reads (571,595,808 bytes) and
zero flight reads. Run IDs were `smoke-R9-20261216-084031` in `p12` and
`smoke-R8-20261216-084347` in `p11`.

| Startup measurement | R8 | R9 |
|---|---:|---:|
| Read errors / scenery errors | 0 / 0 | 0 / 0 |
| Read wait, s | 11.302 | 11.805 |
| Reads over 100 ms / over 1 s | 36 / 0 | 31 / 0 |
| Read p50 / p95 / p99, ms | 0.05 / 1.83 / 27.29 | 0.05 / 2.13 / 31.67 |
| Slowest read, ms | 283.91 | 333.26 |
| Unread open p95, ms | 0.289 | 0.290 |
| CPU, s | 96.99 | 104.55 |
| Median / peak working set, GiB | 1.081 / 1.922 | 1.094 / 2.030 |
| Disk read / written, GiB | 0.515 / 1.190 | 0.528 / 1.217 |
| Downloaded, decimal MB | 523.65 | 523.76 |
| Python wanted-level stand-ins | 0 of 27 | 0 of 27 |
| Other cores, mean during run | 0.47 | 0.59 |

Both passed the startup correctness check. The session averages above
come from `state.json`. The three-second pre-replay samples in the result
files were 1.28 and 0.21 cores respectively. A single pair cannot
separate the effect of tracing, server response and other PC load.
Both source checkouts lacked `native-build.json`, so their crash collectors
did not start. Both logged worker exit code 0 as an error after the harness
sent its stop signal. All reads were complete by then.

R9 promoted 12 requests, released three buffers totalling 96 MiB and
recorded 31 slow reads. The released bytes are cumulative. Neither median
nor peak memory improved. No early rows were built. None of the 27 Python
wanted-level reads was level 0. The results give no verdict on the five
textures from the R8 flight. See `p12/smoke-comparison-20261216.txt` and
`p12/smoke-late-20261216.csv` in the bench folder.

### R9c variation and cold ref1 on 2026-12-16

The first R9 smoke used 7.562 s more CPU than R8. Download brokers accounted
for 5.985 s (79%), the mount worker 1.609 s and the parent −0.032 s.
Across the brokers, mean HTTP time rose from 22.60 to 67.01 ms for
30,596 and 30,604 requests respectively. Elapsed HTTP time and broker CPU
rose together. This pair cannot establish which part of the change came
from the server, dispatch timing or the code.

At 09:56 to 10:08 local, four runs on `dd256065` used control, trace only,
trace only, control in that order. The other three experiments were off.
Mean CPU rose from 97.125 to 97.945 s (+0.84%) with tracing. Mean wait
went from 10.653 to 10.646 s. Control peaks were 2,205 and 2,289 MiB.
Trace peaks were 2,356 and 2,288 MiB. The original CPU gap did not repeat.
There is too much spread to assign a precise overhead to tracing.

#### Reproducing and fixing the cache problem

A recorded approach with scenery activity used separate scratch caches.
Each started with the same verified lower levels (1 through 13) of 23
R8 textures, inserted through the incremental store. On the first pair,
R9 built two rows but dropped the job under pressure and refused five
others. The reservation could be rejected before the cache had tried to
free older entries. Commit `25c64541` gives the imminent pair the newest
rank and runs the regular trim before refusal or cancellation. The limit
stays at 256 MiB. Active readers, busy builds and the RAM brake still
take precedence. Retry policy and shipped defaults are unchanged.

The 152 focused Windows tests passed. Across 197 Windows files, 3,577
passed and 58 skipped. The 73 failures and 18 errors match the verified
R9 baseline by name, including the two collection errors omitted from the
old list. Linux passed 1,232 tests in 39 files with five skips. See
`tools/out/tests-r9c-verified.txt`, `tools/out/names-r9c-pytest.txt` and
`nopen/linux-r9c-prepared.txt` under the bench root.

The frozen `autoortho-p12c` used the local 1.4.0 native library. Smoke,
the approach and ref1 used R8's seven switches including selective idle
warm, plus `AO_IMMINENT_PROMOTION`, `AO_EARLY_ROWS` and
`AO_RELEASE_IDLE_BUFFERS`. `AO_LATE_READ_TRACE=0` kept the optional
diagnostic out of scoring. DEBUG logging and the normal read trace stayed
on. The smoke control used the same code with all four R9 switches off.

| Back-to-back short runs | Reads | CPU, s | Wait, s | Max, ms | Downloads, MB |
|---|---:|---:|---:|---:|---:|
| Smoke control | 7,671 | 101.45 | 10.587 | 268 | 523.51 |
| Smoke R9c | 7,671 | 97.17 | 10.444 | 237 | 523.65 |
| Approach R9c | 1,499 | 78.25 | 4.937 | 177 | 537.68 |
| Approach R8 | 1,499 | 74.98 | 5.196 | 233 | 561.15 |

All four runs had zero read and scenery errors. Smoke peak rose from
2,163 to 2,323 MiB and median from 1,109 to 1,111 MiB. Smoke did not
exercise early rows. On approach, all three R9c jobs built both rows and
were adopted without pressure drops or refusals. Both versions completed
ten textures. R9c preserved all 23 lower-level hashes. One R8 texture
(`28768_14496`) had different lower levels after replay. Its
metadata listed every level and no healing flag. The paired initial
manifests matched. The approach results cover the combined switches only.

#### Full replay

Cold ref1 ran 10:50 to 12:54 local. All 9,098 loading and 66,179 flight
reads completed with zero read or scenery errors. Average other load was
0.14 cores. The comparison uses saved R8 and OrthoStreamXP 2.2.1 flights
from December 15. Each is a single run at a different time. Use these as
reference values pending adjacent repeats. The latest release check on
December 16 still gave 2.2.1.

| Measurement | R8 | R9c | 2.2.1 |
|---|---:|---:|---:|
| CPU, s | 1,486 | 1,443 | 2,154 |
| Median / peak working set, GiB | 2.194 / 2.453 | 1.959 / 2.202 | 2.191 / 3.798 |
| Read / written, GiB | 18.306 / 18.665 | 18.078 / 18.409 | 19.015 / 20.077 |
| Downloaded, decimal GB | 9.280 | 9.213 | 9.48 |
| Total wait, s | 162.44 | 92.02 | 1,115.34 |
| Loading / flight wait, s | 31.78 / 130.66 | 30.01 / 62.01 | 34.62 / 1,080.72 |
| Flight reads over 1 s / 6 s | 11 / 5 | 1 / 0 | 74 / 4 |
| Read p50 / p95 / p99, ms | 0.13 / 2.68 / 27.50 | 0.12 / 2.51 / 15.52 | 0.34 / 18.54 / 373.86 |
| Worst read, s | 6.019 | 4.612 | 6.444 |
| Unread open p95, ms | 0.513 | 0.553 | 0.791 |
| Wanted stand-ins / classified | 1 / 217 | 0 / 193 | 4 / 13,326 |
| Loading reads over 100 ms | 94 | 76 | 37 |
| Loading p99, ms | 103.79 | 87.43 | 25.71 |
| Main process median threads | 187 | 238 | 144 |

The original whole-flight performance rows all lead in this sample.
Loading outliers and thread count still trail. Unread open p95 rose
0.040 ms against R8. Threads refer to the mount worker on AutoOrtho and
the parent on 2.2.1. Quality coverage differs. The wanted count covers
only Python classifications on AutoOrtho. Of 66,179 flight reads, 53,558
were native and 12,621 Python. The normal trace recorded zero stand-ins
against 33 near and five middle on R8. It cannot certify every native
byte against a reference image.

The operations files match by flight read path, offset and length. Wait
on the five textures with R8 near stand-ins fell from 39.529 to 1.391 s.
Other textures fell from 91.135 to 60.620 s. The sole read over one
second was a 1 MiB continuation at offset 2 MiB on
`27904_13872_BI16.dds`. It arrived unbuilt and returned real imagery.
No exhausted three-attempt request appeared in the retained logs. This
run cannot isolate the cause of that 4.612 s wait.

Of 177 early jobs, 174 were adopted, two expired and one ended on a
turn. All 354 rows built. There were 26 promotions and 165 idle buffer
releases. Median tile buffers fell from 559 to 404 MB. Adoption records
an open. The new Python counter for both rows ready on a classified
level-0 request recorded no hits, with just two such requests classified.
A separate trace check of near BI16 reads at offset 65,536 found the
requested range built on arrival on 173 of 264 handles against 2 of 262
on R8. These samples overlap on 261 paths and lengths. This checks only
the requested bytes. Entire level 0 was ready on 65 of 329 opens against
67 on R8. Most were partial (262). Live level-0 continuation wait was
34.806 s, down from 50.575 s. R7 still leads on total flight wait at
43.7 s. Varying server times and the combined switches limit attribution.

The source checkout lacked `native-build.json`, so the crash collector
did not start. As in smoke, shutdown logged a worker exit of zero as an
error after the stop request. The harness and scoring both exited zero.
See `p12/smoke-comparison-r9c.txt`, `p12/compare-r9c.json` and
`p12/verify-r9c.py` with its output `p12/verify-r9c.txt`.

### What the flight tells us

The R7 and R8 operations files have the same 66,179 in-flight reads by
path, offset and length. Group them by the five textures that had near
stand-ins in R8. Wait here includes **all** reads of each texture, including
real and middle-band reads. An exhausted image means all three broker
attempts timed out for a source image within that texture's footprint.

| Texture | Near stand-in reads | Exhausted images | R7 wait, s | R8 wait, s |
|---|---:|---:|---:|---:|
| `28864_14560_BI16.dds` | 5 | 1 | 0.697 | 11.289 |
| `28416_14464_BI16.dds` | 19 | 2 | 0.026 | 9.267 |
| `28400_14464_BI16.dds` | 2 | 0 | 0.026 | 6.634 |
| `28400_14432_BI16.dds` | 3 | 1 | 0.008 | 6.184 |
| `28192_14464_BI16.dds` | 4 | 1 | 0.009 | 6.156 |
| Five textures | 33 | 5 | 0.766 | 39.529 |
| All other textures | 0 | — | 42.934 | 91.135 |

The five account for 38.8 s of the 87.0 s increase. The other 48.2 s
merit a separate change. Grouping the same reads by duration gives
59.0 s extra below one second and 28.0 s extra at or above it. These
two breakdowns overlap. One flight per build cannot separate network
variation from code changes.

The level-0 scorecard shows 314 of 329 opens ready on R7 and 67 on R8.
Of the remaining R8 opens, 252 were partially ready. A partial file can
still have every source image in memory. The scorecard's median tile
buffers rose from 489 to 559 MB. R8's overall median exceeded 2.2.1 by
3.91 MiB, small enough that unrounded repeated measurements matter.

### Order of changes

1. **Trace the critical path first.** In `getortho.py`, `prefetch.py`
   and the broker, join requests by texture, target zoom, image and
   generation. Record predicted deadline, dispatch, queue delay, attempt
   outcome, promotion to live, image ready, row build and first use. Keep
   a bounded buffer and emit detail on a late or substituted read. Count
   all opens by requested level, distinct affected textures, reads and
   substituted bytes separately. Exclude tokens and URLs. Verify that
   quiet tracing does not materially change CPU or timings.

   Start with `28416_14464` (19 near reads) and `28400_14464` (no
   exhausted image). The latter had level 1 saved before its live read.
   Distinguish a queued image, a late response, lost source ownership and
   a ready image waiting for a build. A coordinate match alone cannot tell
   which row was waiting. Reproduce each confirmed failure with a fake
   clock and scripted broker responses before changing its scheduling.

2. **Get missing images to the right read.** For a confirmed queue delay,
   promote the existing request for the next needed row when it becomes
   urgent. Preserve one owner across prefetch and live work, with a single
   completion or cancellation. For a confirmed late retry, test moving
   an existing retry earlier within the same attempt budget, only when
   there is still time to use the answer. Keep provider backoff for rate
   limits and outages. Preserve the three-attempt cap, the unanswered-image
   hold and the live wait ceiling. Do not extend waits or persist a
   substitute as exact. Host rotation still needs the user's imagery check.

3. **Reduce ordinary level-0 waits.** Measure time in the image store,
   decode, row scheduling, loading saved levels and persistence separately.
   First test starting a small row job on an imminent, steady crossing
   when the required JPEGs are already present. Use the existing row
   scheduler, start with one tile and two rows, and let the live read
   adopt the work. Require exact provenance. Spend no additional downloads
   on this experiment. Release on a turn, expiry, memory pressure, eviction
   or a changed target. Continue through the existing live path on a miss.
   Measure the first read and subsequent reads separately. If the delay
   is in later rows, tune the existing lead before expanding the buffer.

4. **Pay for the memory before increasing concurrency.** Attribute bytes
   to active rows, retained JPEGs, file levels and queued complete DDS
   snapshots. Check ownership at `_maybe_persist_complete_dds` and
   `_release_build_hold`. Release duplicate buffers once a durable owner
   exists and no reader or builder needs them. Keep unsaved source images
   available. Charge advance rows to the existing budget. Recheck memory
   after each step and reject changes that shift the cost to disk or
   repeat downloads. No return to R7's whole-file staging.

### Validation and decision

- **Local tests.** Exercise promotion while queued and in flight, cancelled
  retries, an exhausted request, late success, a ready image blocked on a
  row, a turn, eviction, live takeover and a changed zoom. Assert one
  download per outstanding image, bounded holds, unchanged exact bytes
  and no leaked leases. Run broker, coordinator, row-ahead, wait-band,
  file-level, memory and quality tests, then the Windows suite and affected
  Linux files. Compare failures by name with R8's verified baseline.
- **Short replay.** Run and compare normal smoke after every code change.
  It guards startup and does not reach this flight path. For the flight
  check, build the required partial cache state through actual stores in
  separate scratch caches. Include the recorded approach and preceding
  scenery activity. Run R8 and each candidate back to back with the same
  initial levels. Include a repeatable injected delay as a separate test.
  Require counters for the affected path and verify existing levels byte
  for byte. An unexercised path gives no evidence of improvement.
- **Cold ref1.** On an idle PC after the short checks, score all 75,277
  reads. Use the same native library, settings and boundaries. Check the
  current competitor release before comparing. Keep code and scoring
  changes separate. Recheck close results in adjacent runs before a
  release claim.

| Decision | Proposed acceptance test |
|---|---|
| Quality and correctness | Zero read and scenery errors. Aim for zero wanted-level stand-ins and at most R7's four near stand-in reads across two textures. Check native and Python coverage separately. |
| Flight experience | First beat R8's 130.7 s and 11 reads over one second. Target R7's 43.7 s and four. Inspect every six-second read. |
| Disk, loading and network | Keep reads below 19.0 GiB, writes below 20.08 GiB, downloads below 9.48 decimal GB and loading below 34.6 s. Use unrounded comparator values for close calls. |
| Memory and existing leads | Beat the 2.1905 GiB median with a repeatable margin. Retain the peak, CPU, percentile, maximum-read and unread-open leads. Publish every row including regressions. |

If faster delivery fixes the five cases but ordinary waits stay high,
keep the two experiments separate. If a change loses a leading row,
isolate it on the short reproducer before spending another full flight.
Defer defaults, heli1 and release decisions until the evidence supports them.

## R10 investigation and proposed work

*2026-12-17. R10f completed cold ref1. All three targets below
lead the saved sample. R11 passed short checks and cold ref1 with 32 MiB.*
R10e is the adjacent loading control. R9c (`25c64541`, selective idle
warm, promotion, early rows and idle buffer release on, late tracing
off) remains the original flight baseline. No defaults have changed.
These three targets use the saved 2.2.1 flight. Repeat adjacent runs
before treating a difference as reproducible.

| Remaining measurement | R9c | 2.2.1 | To lead on the same sample |
|---|---:|---:|---|
| Loading reads over 100 ms | 76 | 37 | At most 36, a reduction of 40 |
| Loading p99, ms | 87.428 | 25.713 | Below 25.713, at most 90 reads at or above that time |
| Median threads in the busiest process | 238 | 144 | At most 143, a reduction of 95 |

### Loading waits recur within the same open

All 76 reads over 100 ms were scheduled between 118.797 and 125.609 s.
The harness takes sorted index 9,007 for p99 across 9,098 loading reads.
191 reached 25.713 ms on R9c, so at least 101 have to move below it.

Match reads by path, recorded time, offset and length. Group each open by
the finest level requested using `read_pattern.classify`. A read may start
in the tail of the preceding level. The harness's starting offset alone
does not identify the target. Exclude headers and the first data read of
each open. The remaining 520 reads on 53 textures requesting level 1 or 2
give the same sample across all four runs.

| Follow-up reads | At least 25.713 ms | Over 100 ms | Wait, s |
|---|---:|---:|---:|
| R7 | 118 | 50 | 13.844 |
| R8 | 120 | 60 | 14.920 |
| R9c, level 1 only (232 reads) | 47 | 24 | 6.279 |
| R9c, level 2 only (288 reads) | 72 | 17 | 6.368 |
| R9c, both | 119 | 41 | 12.647 |
| 2.2.1, both | 0 | 0 | 0.191 |

All 119 slow follow-ups matched unique live reads marked unbuilt on
arrival. They took 11.635 s at the client and 11.126 s inside the worker.
That localizes the delay to serving unfinished bytes. The trace cannot
separate pending images, build slots, decoding and row assembly. The median
gap since the previous read finished was 253 ms for level 1 and 316 ms for
level 2 on those reads. The warm-up has time to work between reads.

Holding every other duration fixed and setting only these follow-ups to
zero gives **lower bounds**, not predicted results. Level 1 alone leaves
52 over 100 ms and p99 of 62.620 ms. Level 2 alone leaves 59 and 58.801 ms.
Together they leave 35 and 18.485 ms. Only one extra slow read fits below
37. Measure the first read separately so moving waits there cannot pass
unnoticed. If needed, use the first-read timing to prioritize the first
missing rows of already selected textures.

### Why thread counts jump

`compare.py` selects the process with most CPU time. That is the mount
worker here and the parent for 2.2.1. The worker reports show the change
during loading, well before the later flight workload.

| Worker | About 60 s | 130 s | 140 s | Full-run median |
|---|---:|---:|---:|---:|
| R8 | 152 | 188 | 188 | 187 |
| R9c | 152 | 213 | 242 | 238 |

An isolated Windows test used the benchmark DLL, the repository's
256-pixel JPEG fixture and the worker's OpenMP default and limit of 28.
Single-level, chain and multi-zoom builds capped at seven actually used
the caller plus 27 helpers. The bounded partial build requested four and
used four. With two successive short-lived multi-zoom callers and no
explicit release, 27 then 54 helpers survived caller exit. Releasing on
the caller before it exited left zero extra threads. A diagnostic default
of one reduced 27 helpers to six per seven-thread build. Output hashes
matched across these settings for the fixture.

In R9c's `aodds.c` the decode loops specify a team size, while composition
and reduction can use the runtime default. In `getortho.py`,
`_settle_native_team` accounts for the requested count. A seven-thread
job can therefore keep 27 helpers while accounting for six. The startup
path creates a new `ao-start-build` thread per whole-level job. Two
retained teams reproduce the 54-thread difference at 140 s. The saved
counts cannot identify their owners. Even subtracting 54 from 238
would leave 184, still 41 above target. Count remaining pools before
changing their sizes.

### Implementation order and checks

1. **Bound native work and release temporary teams first.** Apply each
   build's cap through decode, composition, reduction and compression.
   Preserve caller settings on every return. Release temporary callers'
   teams before exit and reconcile retained-team accounting. Reuse a
   bounded set of startup workers if repeated creation remains costly.
   Keep the per-thread decoder rule. Measure requested and actual team
   sizes, retained helpers by caller, thread peaks and median, CPU and
   throughput. Separate WinFsp, Python pools and native helpers. Use a
   smaller pool only where measured idle capacity permits. Check total
   process-tree threads as well as the busiest process.
2. **Prepare level 1 and 2 continuations during loading.** In R9c,
   `StartWarm.on_level_read` adopts a request. For these two levels,
   adoption normally leaves assembly to the reader. The scheduler treats
   nonzero levels as one unit. The partial read path runs row-ahead only
   on level 0. The whole-first-read shortcut covers at most 16 images.
   Start with timing from the first request through image availability,
   slot acquisition, row completion and the next live read. Test one
   bounded next-range job per active texture using the existing image
   requests. Build exact rows as they become available. Respect saved
   levels, coordinate with whole builds and allow a live read to take
   over. Keep current deadlines, cancellation and memory limits. Avoid
   new speculative downloads. Test both levels and cross-level reads.
3. **Validate each change separately, then together.** Check native
   thread limits, release on failure, byte equality, delayed images,
   duplicate ownership, cancellation and live takeover. Run Windows and
   affected Linux tests, then compare smoke after code changes. Smoke
   misses most of the burst. Alternate cold `ref1load` controls and
   candidates on an idle PC, including adjacent 2.2.1 runs. Record each
   run's first and later reads, p99, counts, total wait, errors, CPU,
   memory, threads, I/O and downloads. Retain the seeded approach check.
   Reserve cold ref1 for the final candidate. Confirm the full-flight
   median and original leads against an adjacent competitor run.
   Require zero errors and no new stand-ins. Revisit the
   4.612 s flight read separately. Defaults and heli1 follow validation.

Reproduce the offline analysis with `p12/r10-loading.py` and the isolated
DLL test with `p12/r10-threads.py` under the bench root. Their matching
`.txt` files hold the results. Use the prepared Python environment and
scratch home. Neither test replays a flight.

### R10a and R10b local checks

*2026-12-16. Built locally on `merge-r2`. Short replay results follow.*
R9c remains the last candidate with a full flight.

**R10a (`31467c64`).** Seven DDS entry points now carry the requested
cap into composition, reduction and fallback compression. Each parallel
region uses its own thread count. This leaves the caller's OpenMP
settings unchanged, including on failure. Existing API signatures and
the per-thread decoder rule are unchanged. Temporary startup jobs release
their retained helpers before signaling completion, including on errors.
A failed release keeps the prior reservation in the budget.

All seven new cap tests failed against the R9c DLL and passed on the
rebuild. The single-level, chain and multi-zoom probes with a cap of seven
used seven threads on Windows with a default of 28. The prior DLL used
28. The fixture hashes matched. Twelve startup jobs with the new DLL
(six successful, six forced to fail after native work) each left zero
extra threads and zero reserved helpers. The eight focused files passed
323 tests on Windows and 321 on Linux with two Windows-only skips.
The busiest process still needs measurement through loading and cruise.

Use the local DLL in `tools/r10a/aopipeline.dll` under the bench root
for both candidates. Its SHA-256 is
`c03e6668368d4458de1b97f85ac4ce05903c140d7caadba58ccde53156a42bff`.
See `tools/r10a/verify-teams.txt`. Keep the R9c DLL for the control.
The repository binaries have not been replaced. Rebuild the native
libraries in CI after an authorized push.

**R10b (`fa10e42b`, boundary adjustment `e71097f1`).** An adopted read
changes the startup plan. Whole builds apply to planned levels 1 and 2.
Once a read takes over, the warm-up requests its images but normally
leaves assembly to the reads. With `AO_START_ROWS=1`, a loading read can
prepare the next aligned range from JPEGs already in memory. No new
images are requested. Two existing read-ahead workers can run the jobs,
one range per tile, up to 16 ranges of at most 1 MiB each. This limit
covers staged compressed bytes. Native scratch memory is additional.
The switch defaults to off.

The job stages exact bytes outside the DDS. Only a live reader can
commit them after checking coverage, ownership, revision and saved
levels. Unfinished, missing or corrupt data takes the ordinary read
path. The reader never waits on the job. Count committed rows with
`start_rows_used_l1` and `start_rows_used_l2`. Also check
`start_rows_images_pending`, `start_rows_full`, `start_rows_late_l1`,
`start_rows_late_l2`, `start_rows_corrupt` and `start_rows_build_us`.
Prepared bytes are outside the DDS at arrival, so the old built-at-arrival
flag alone cannot measure their use. Check the two executor threads and
their retained native helpers in the thread comparison.

The last row of level 1 can end just short of level 2. Preparing its
successor at that point covers a previously missed crossing. The recorded
offsets now allow at least one matching range on 41 of the 41 targeted
reads over 100 ms and 103 of the 119 at or above 25.713 ms. Sixteen
involve a tail outside that window. These are eligibility counts.
The check assumes images and CPU time are available and assigns no
speedup. The required reductions of 40 and 101 leave little margin.
See `tools/r10b/offsets.py` and `tools/r10b/offsets.txt`.

The 11 new continuation tests cover overlapping reads, growing reads,
the level boundary, ordinary byte equality, late jobs, priority of file
levels, unavailable and corrupt imagery, pressure and cancellation.
The byte comparison disables the shared persistent cache. After the
boundary adjustment, 19 focused files passed 493 tests on Windows
with the R9c flags and `AO_START_ROWS=1`. The same files passed 491
tests on Linux with two Windows-only skips. All 70 tests in the changed
file also passed with Windows defaults.

The full Windows suite ran on a clean archive of `fa10e42b` with the
rebuilt DLL and default flags, before the opt-in boundary adjustment.
Across 197 files, 3,614 tests passed, 45 skipped, 73 failed and 18
errored. All 91 failure and error names matched the verified R9c list.
The older known list omits two existing collection errors in
`test_aoconfig.py` and `test_qt_ui.py`. The 37 additional passes are the
24 new tests and 13 previously skipped tests in `test_native_open.py`.
See `tools/out/tests-r10b-verified.txt` and `tools/out/names-r10b-pytest.txt`.

Use `tools/r10b/score-loading.py` under the bench root with saved
result JSON paths. It checks the 9,098 operations and returned byte
counts against R9c, then separates first data reads from later reads.
R9c spent 7.766 s on the 53 first reads of the targeted textures
(25 over 100 ms) and 12.647 s on the 520 follow-ups (41 over 100 ms).
Count both to catch any shift of work onto the first read. The script
reproduced the R9c totals and matched the operations in saved short runs
of both products. Resource totals refer to each result's full duration.

**Short replay protocol.** Use R9c's
`TIGHT` and `IDLE` settings from `p12/run_p12c.py`, including promotion,
early rows and idle buffer release, with late tracing off. Explicitly set
`AO_START_ROWS=0` for R9c and R10a and `AO_START_ROWS=1` for R10b.
Run and compare smoke on both frozen candidates. Check for a newer
OrthoStreamXP release before the comparison. Alternate short cold
`ref1load` runs on R9c, R10a, R10b and OrthoStreamXP. Compare median and
peak threads after the loading burst, the 520 follow-ups, first reads,
errors, imagery, total wait, CPU, memory, disk and network costs. Check
the seeded approach before the final flight. Choose R10c changes from
measured misses and remaining pools. Keep defaults unchanged until agreed.

### R10 short replays on 2026-12-16

*15:05 to 16:01 local. Stopped before ref1 at the user's request.*
R10b is the strongest short-run candidate. R9c is still the last full
flight. Treat the three full-flight targets as open.

The bench checked for an idle PC before each run. R9c, R10a and R10b
used the same settings as above, including selective warm-up. Only R10b
enabled `AO_START_ROWS`. R10a and R10b used the rebuilt DLL. The competing
release was still 2.2.1 at Ultra. A fresh cache was used for every smoke
and loading run. Each short trace matched on requested paths, times,
offsets, lengths and byte counts across builds. All 135,187 reads in 17
completed runs had zero read or scenery errors. Other load averaged
0.38 to 0.80 cores per run, below the bench limit of one.

| Smoke, 7,671 reads | Wait, s | p99, ms | Over 100 ms | Max, ms | CPU, s | Median threads |
|---|---:|---:|---:|---:|---:|---:|
| R9c | 10.748 | 28.84 | 31 | 233 | 97.4 | 155 |
| R10a | 10.171 | 27.37 | 27 | 302 | 80.5 | 126 |
| R10b | 6.639 | 12.80 | 11 | 257 | 81.1 | 126 |

R10b used all 76 staged rows on smoke. All three passed the screen for
errors and reads over a second. Smoke covers only part of the burst.

#### Three alternating cold loading rounds

Each round contains 9,098 reads per build. Order was R9c, R10a, R10b,
2.2.1, then R10b, 2.2.1, R10a, R9c, then R10a, R9c, 2.2.1, R10b.
In round two a separate 2.2.1 launch entered setup before mounting.
The app and harness were looking in different profile folders. The retry
used one scratch folder for both. Only the completed retry is counted.
The first round's slow 2.2.1 run remains in the sample. Its first data
reads took 90.95 s of its 108.55 s of accumulated wait.

| Build | Wait by run, s | p99 by run, ms | Reads over 100 ms | Busiest process median threads |
|---|---|---|---|---|
| R9c | 30.90 / 29.91 / 28.81 | 93.36 / 95.80 / 96.52 | 85 / 88 / 88 | 155 / 155 / 155 |
| R10a | 26.11 / 27.79 / 30.74 | 85.91 / 80.13 / 105.07 | 76 / 70 / 94 | 126 / 126 / 126 |
| R10b | 19.30 / 19.79 / 19.01 | 32.96 / 30.55 / 34.85 | 38 / 43 / 34 | 126 / 129 / 126 |
| 2.2.1 | 108.55 / 35.75 / 52.80 | 244.42 / 34.84 / 46.46 | 105 / 41 / 67 | 173 / 183 / 183 |

| Median of the three runs | R9c | R10a | R10b | 2.2.1 |
|---|---:|---:|---:|---:|
| Accumulated read wait, s | 29.91 | 27.79 | 19.30 | 52.80 |
| Loading p99, ms | 95.80 | 85.91 | 32.96 | 46.46 |
| Reads over 100 ms | 88 | 76 | 38 | 67 |
| Busiest process median / peak threads | 155 / 273 | 126 / 153 | 126 / 163 | 183 / 364 |
| Whole process tree median threads | 223 | 194 | 194 | 183 |
| CPU, s | 103.9 | 84.4 | 83.4 | 156.9 |
| Median / peak memory, GiB | 1.098 / 2.171 | 1.092 / 1.991 | 1.094 / 2.277 | 1.191 / 3.891 |
| Read / written, decimal GB | 0.794 / 1.357 | 0.803 / 1.353 | 0.794 / 1.356 | 0.656 / 0.962 |
| Downloaded, decimal GB | 0.5293 | 0.5289 | 0.5289 | 0.4310 |
| First data reads on 53 textures, s | 6.467 | 6.975 | 6.996 | 12.923 |
| Their 520 follow-ups, s | 14.062 | 12.267 | 3.798 | 0.194 |
| Their follow-ups over 100 ms | 56 | 42 | 6 | 0 |

Wait sums concurrent read durations. Downloads use AutoOrtho's
`bytes_dl` and the competitor's flight report `Bytes`. Resource totals
cover loading only. Zero stand-ins were reported in the classified
reads. The products have different classification coverage.

**Decision.** Retain the R10a thread correction and take R10b forward
for loading. R10a cut CPU and threads, but had 76 slow reads at the
median. R10b cut that to 38. The 53 first reads took 0.529 s longer
than R9c at the median while the 520 follow-ups saved 10.264 s.
R10b consumed 271 / 223 / 221 staged rows, all it prepared. It found
images pending on 32 / 37 / 30 attempts. R10b led today's 2.2.1
medians on the three targets. It lost round two on slow reads, 43 to 41.
Loading still cost more I/O, downloads and total process-tree threads.
Peak memory rose 0.106 GiB against R9c.

#### Seeded approach and remaining risks

Separate caches started with identical levels 1 to 13 of the same 23
textures as the R9c test. Each built ten full textures and retained all
23 sets of lower levels byte for byte, with no healing flags.

| Approach, 1,499 reads each | R9c | R10b |
|---|---:|---:|
| Wait, s | 6.168 | 4.935 |
| p99 / max, ms | 77.95 / 146.05 | 61.66 / 160.88 |
| Reads over 100 ms | 11 | 5 |
| Busiest process median threads | 164 | 144 |
| CPU, s | 78.44 | 67.45 |
| Peak memory, GiB | 1.275 | 1.323 |
| Downloaded, MB | 554.05 | 567.94 |

One pair cannot isolate the cause. Although the trace starts in flight,
the application starts fresh. R10b prepared 22 rows during startup,
used zero and counted nine late lookups. Check this startup interval
before attributing any approach gain to staging.

**Before ref1.** The saved 2.2.1 flight had 37 loading reads over
100 ms and p99 of 25.713 ms. Only one R10b run beat 37 and none beat
25.713. At least 15 / 16 / 25 reads must move below 25.713 ms in these
runs to beat that p99. The worker ended loading at 143 / 146 / 143
threads and the approach median was 144. The full-flight goal is 143
or fewer. A short-run median cannot establish it.

A focused R10c experiment is warranted for margin. Across R10b's runs,
81 of the targeted follow-ups reached 25.713 ms. Of these, 32 were at
the first level-2 row crossings (offsets 42,172,416 and 42,369,024),
including 17 of the 19 over 100 ms. Another 38 were at the transitions
to coarser levels (44,040,192 and 10,485,760). Test earlier preparation
of just the next needed rows when some images are still missing. Check
coarser-level readiness separately. Use level geometry, never hard-code
trace offsets. Even removing all wait at these four positions leaves
26.21 ms p99 in round three. Measure first data reads too. They account
for 88 of the 115 loading reads over 100 ms across the three runs.
Check retained helpers and the total thread count after the burst.
Repeat smoke and short comparisons after changes. Reserve full ref1
for the approved candidate and idle window. No defaults changed.

Under the bench root, see `p13/short.py`, `p13/short-results.csv`,
`p13/load.csv`, `p13/verify.txt` and `p13/offsets.txt`. The three short
scenarios are the only ones in this bench.

### R10c short replays on 2026-12-16

*17:00 to 18:03 local. Hold full ref1.* Retain R10b as the loading
control. R10c with the original helper limit improved p99 by 2.04 ms
against R10b's median but missed the adjacent 2.2.1 median by 2.04 ms.
It gave up 1.15 s of accumulated wait and five reads over 100 ms against
R10b. R9c remains the last full flight. No defaults changed.

#### What ran

R10c (`566bb005`, test adjustment `c89973c1`) prepares startup rows only
with a startup plan. It can stage the ready prefix of a request, retry
once when pending images arrive and skip rows already covered. It can
build the next small level 3 from images already requested. This tests
whether doing work earlier helps without asking for extra imagery.

R10b (`e71097f1`) and both R10c runs used the same rebuilt native library,
R9c bench settings and `AO_START_ROWS=1`. Standard (`R10cStd` in p14)
kept the original idle helper limit. Compact (`R10c` in p14) enabled
`AO_COMPACT_NATIVE_TEAMS=1` to halve the ordinary idle helper budget.
Active limits and row scheduler reservations were unchanged.

The full Windows suite on the production changes ran 197 files, with
3,629 passes, 45 skips, 73 failures and 18 errors. The failing names
matched R10b. A focused run with compact enabled found a test assuming
the original budget. After testing both policies explicitly, 22 files
passed with 572 passes on Windows and 570 on Linux (two Windows-only
skips). The full suite preceded that test-only edit.

All 19 short replays completed on an idle PC. The 138,185 reads matched
by scenario on path, time, offset, length and bytes returned. No read or
scenery errors. Other load averaged 0.20 to 0.53 cores per run. The
native crash collector failed to start in all AutoOrtho source runs.
The workers stopped cleanly. Wait is the sum of read durations.

| Cold smoke, 7,671 reads | Wait, s | p99, ms | Over 100 ms | Max, ms |
|---|---:|---:|---:|---:|
| R10b | 6.176 | 11.45 | 10 | 269 |
| Standard | 7.140 | 12.91 | 12 | 259 |
| Compact | 6.726 | 12.37 | 10 | 356 |

All passed smoke. Neither R10c variant improved smoke wait or p99.

#### Cold loading, 9,098 reads each

OrthoStreamXP 2.2.1 ran at Ultra. Order was R10b, Standard, Compact,
2.2.1, then Compact, 2.2.1, Standard, R10b, then 2.2.1, R10b, Compact,
Standard. Compare within these rounds. The earlier runs above had
different network conditions.

| Build | Wait, s | p99, ms | Reads over 100 ms |
|---|---|---|---|
| R10b | 15.95 / 17.96 / 16.87 | 27.28 / 34.86 / 33.04 | 28 / 39 / 30 |
| Standard | 18.02 / 18.24 / 18.01 | 31.00 / 29.80 / 31.93 | 35 / 35 / 35 |
| Compact | 17.98 / 23.24 / 17.08 | 34.26 / 44.09 / 34.48 | 35 / 53 / 33 |
| 2.2.1 | 34.62 / 38.32 / 34.32 | 28.96 / 59.20 / 25.29 | 37 / 54 / 36 |

| Median | R10b | Standard | Compact | 2.2.1 |
|---|---:|---:|---:|---:|
| Wait, s | 16.87 | 18.02 | 17.98 | 34.62 |
| p99, ms | 33.04 | 31.00 | 34.48 | 28.96 |
| Reads over 100 ms | 30 | 35 | 35 | 37 |
| Busiest process / process tree threads | 126 / 194 | 126 / 194 | 126 / 194 | 187 / 187 |
| CPU, s | 81.7 | 82.1 | 82.4 | 155.9 |
| Memory median / peak, GiB | 1.096 / 1.967 | 1.092 / 2.126 | 1.097 / 2.060 | 1.181 / 3.901 |
| Disk read / written, GB | 0.805 / 1.355 | 0.835 / 1.350 | 0.814 / 1.336 | 0.687 / 0.949 |
| Downloads, GB | 0.5292 | 0.5291 | 0.5292 | 0.4235 |

Downloads use AutoOrtho's `bytes_dl` and the competitor report's
`Bytes`. R10b won accumulated wait every round. Standard beat 2.2.1
on reads over 100 ms in all three rounds but on p99 in just one.
Compact ended loading with 137 worker threads in each run versus
143 to 144 for both other builds. It gave up p99 without reducing
median loading threads. Keep the original helper limit.

Across three rounds Standard used 690 of 696 prepared rows, shortened
nine, retried 14 times and built 24 level-3 transitions. At the saved
25.713 ms threshold the two coarser transitions improved from 44 to 24
slow reads, while the early level-2 crossings rose from 25 to 37.
All targeted follow-ups together rose from 78 to 80. First data reads
accounted for 82 of Standard's 105 waits over 100 ms. These combined
runs cannot attribute the changes to any single part of R10c.

#### Seeded approach, 1,499 reads each

| In run order | Wait, s | p99 / max, ms | Over 100 ms | Median worker threads | Nearby stand-ins | Full textures |
|---|---:|---:|---:|---:|---:|---:|
| R10b | 33.169 | 366.07 / 6028.69 | 80 | 144 | 2 | 9 |
| Standard | 5.535 | 59.87 / 169.54 | 6 | 138 | 0 | 10 |
| Compact | 6.099 | 81.56 / 299.38 | 11 | 138 | 0 | 10 |
| R10b repeat | 5.493 | 57.84 / 221.42 | 8 | 142 | 0 | 10 |

All four caches retained the lower levels of all 23 textures byte for
byte, with no healing flags. R10b prepared 18 and 23 unused startup
rows. Both R10c runs prepared zero. The first R10b run had four reads
over a second, two broker timeouts and a degraded level-0 read on
`28736_14512_BI16`. One timed-out image was inside that texture.
The timeouts do not explain all earlier delays. The repeat had no
timeouts and nearly the same wait as Standard. Keep both results.
There is no evidence yet of a repeatable approach speedup.

#### Decision before ref1

Standard had 103 / 109 / 103 reads at or above 25.713 ms. Moving
13 / 19 / 13 of these below that threshold would meet the saved
p99 target. Keep the startup-plan check. Next, measure when the first
images arrive, when the worker starts and when the first rows become
readable. Compare coarser preparation alone against R10b before
combining it with row retries. Count why pending first rows cannot
retry in time. Recheck smoke, alternating loads and the seeded
approach. Seek fewer than 37 reads over 100 ms and p99 below
25.713 ms without losing wait or quality. Confirm fewer than 144
median threads in the busiest process over the eventual full flight.
Reserve that run for an approved candidate.

Evidence under the bench root includes `p14/short-results.csv`,
`p14/load.csv`, `p14/hotspots.txt`, `p14/verify.txt` and `p14/short.log`.

### R10d short replays on 2026-12-16

*19:04 to 20:13 local. Stopped before full ref1.* R10d (`e6ca3cf3`)
with both changes and the original native helper limit is the strongest
loading candidate. It led 2.2.1 on accumulated wait, p99 and reads over
100 ms in every round. Its slowest read lost round two by 39 ms.
Quality and consistency matter alongside speed. Preserve the target
resolution and wait policy. R9c remains the last full flight.

#### What changed and how it was checked

The R10c first reads above 100 ms included 48 level-2 reads in three
rounds. Another 81 first reads of level 3 reached 25.713 ms. The idle
pass already requested these textures' level-3 images but released the
tile when the images arrived. It also warmed the last three rows of
level 2, while the first data read needs the first row. The 128 bytes
before a level on an aligned read are incidental.

- `AO_START_IDLE_BUILD_L3=1` runs one exact build at a time on the idle
  thread while the position is unknown, before releasing the hold.
  It needs the level's images in memory, the partial DDS cache and at
  most 16 images. It skips open tiles and yields to memory pressure.
  The existing builder handles the cache, native slot and quality checks.
- `AO_START_IDLE_HEAD=1` moves the level-2 row budget to the start.
  The radius, image cap and download priorities stay the same.
- Both switches default off. The L3 column enables only the first.
  R10d enables both. All AutoOrtho runs used the p14 standard settings
  including `AO_START_ROWS=1` and `AO_COMPACT_NATIVE_TEAMS=0`, the same
  rebuilt library, balanced waits and zoom 17/18. R10b and R10c are
  `e71097f1` and `c89973c1`. OrthoStreamXP 2.2.1 ran at Ultra.

Windows ran all 197 files separately. The 3,639 passes and 45 skips
came with the same 73 failures and 18 errors by name as R10c, including
the two older collection errors. With both switches on, 22 focused
files passed on Windows (581) and Linux (579 plus two Windows skips).
The native crash collector did not start in the AutoOrtho source runs.

The bench checked for an idle PC. The first 2.2.1 launch in round
three refused to replay on a busy PC. Its fresh-cache retry is L3r.
All 22 completed runs matched the read requests and returned byte
counts by scenario, with zero read or scenery errors in 171,651 reads.
Other load averaged 0.20 to 0.54 cores per run. Wait sums individual
read durations. It does not measure wall time on the loading screen.

| Smoke, 7,671 reads each | Wait, s | p99, ms | Over 100 ms | Max, ms |
|---|---:|---:|---:|---:|
| R10b | 6.69 | 10.84 | 13 | 308 |
| R10c | 6.92 | 15.84 | 11 | 386 |
| L3 | 5.17 | 8.73 | 11 | 199 |
| R10d | 4.69 | 9.57 | 5 | 215 |

Two idle zoom-15 requests timed out twice on R10d smoke. Their BI16
textures were read at level 4 on smoke and no finer than level 3 on
the full loading trace. Neither needed the missed level-2 images.
There were no broker timeouts in the completed R10d loading or approach runs.

#### Three cold loading rounds

Each used 9,098 reads per build. Order was R10b, R10c, L3, R10d,
2.2.1, then R10d, 2.2.1, R10c, R10b, L3, then 2.2.1, L3, R10b,
R10c, R10d. Retain the slower runs when judging consistency.

| Build | Wait, s | p99, ms | Over 100 ms | Over 1 s | Max, ms |
|---|---|---|---|---|---|
| R10b | 17.85 / 16.86 / 22.28 | 32.05 / 29.46 / 28.18 | 33 / 32 / 41 | 0 / 0 / 2 | 469 / 505 / 1046 |
| R10c | 17.35 / 22.52 / 18.62 | 30.84 / 32.31 / 29.70 | 33 / 45 / 39 | 0 / 0 / 0 | 986 / 825 / 417 |
| L3 | 12.38 / 13.41 / 36.09 | 17.71 / 15.28 / 28.21 | 27 / 28 / 52 | 0 / 1 / 8 | 414 / 1316 / 2205 |
| R10d | 10.36 / 11.56 / 10.34 | 17.80 / 18.06 / 18.29 | 17 / 19 / 19 | 0 / 1 / 0 | 405 / 1052 / 299 |
| 2.2.1 | 59.69 / 44.84 / 36.21 | 61.31 / 32.82 / 33.82 | 72 / 55 / 40 | 6 / 1 / 0 | 3088 / 1013 / 633 |

| Median | R10b | R10c | L3 | R10d | 2.2.1 |
|---|---:|---:|---:|---:|---:|
| Wait, s | 17.85 | 18.62 | 13.41 | 10.36 | 44.84 |
| p99, ms | 29.46 | 30.84 | 17.71 | 18.06 | 33.82 |
| Over 100 ms | 33 | 39 | 28 | 19 | 55 |
| At or above 25.713 ms | 100 | 109 | 68 | 71 | 98 |
| Busiest process / tree threads | 126 / 194 | 126 / 194 | 126 / 194 | 126 / 194 | 191 / 191 |
| CPU, s | 80.9 | 82.2 | 82.9 | 81.9 | 153.3 |
| Median / peak memory, GiB | 1.095 / 1.977 | 1.094 / 1.995 | 1.030 / 1.939 | 1.031 / 1.888 | 1.169 / 3.829 |
| Disk read / written, GB | 0.788 / 1.353 | 0.827 / 1.340 | 0.955 / 1.378 | 0.960 / 1.375 | 0.641 / 0.959 |
| Downloads, GB | 0.5292 | 0.5292 | 0.5288 | 0.5288 | 0.4300 |

Downloads use AutoOrtho's `bytes_dl` and the competing app's reported
bytes. Check the extra 0.133 GB read and 0.035 GB written against R10c
over a flight. The whole process tree also has three more median threads
than 2.2.1 during loading. R10d ended loading at 143 / 143 / 144 worker
threads. A flight median below 144 remains to be demonstrated.

Both R10d configurations built 291 exact level-3 textures in the idle
gap each time. Across the three rounds first level-3 reads took 7.34 s
on R10c, 0.24 s on L3 and 0.24 s on R10d. Moving the level-2 budget
reduced first level-2 reads over 100 ms from 46 on L3 to 14 on R10d.
First-row composition had 51 deferred level-2 calls on L3 and zero
on R10d. Early level-2 crossings over 100 ms fell from 12 on R10c to
zero on R10d, although 41 still reached 25.713 ms on each. The R10d
second-round 1.052 s read was the first 64 KiB after the header chunk
on `115712_58080_BI18`. It went from a partial cache file to a live
level-0 build. The trace records real imagery. The exact cause of the
long wait within this build is unresolved.

#### Approach and quality checks

| Seeded approach, 1,499 reads | R10b | R10d | R10c |
|---|---:|---:|---:|
| Wait, s | 14.26 | 9.44 | 10.66 |
| p99 / max, ms | 250 / 503 | 125 / 834 | 174 / 449 |
| Over 100 ms | 58 | 24 | 27 |
| Busiest process median threads | 142 | 138 | 138 |
| Median memory, GiB | 1.236 | 1.591 | 1.174 |
| Unchanged lower-level hashes | 22/23 | 22/23 | 23/23 |

No idle level-3 builds or startup row staging on R10d approach.
Its worst read and median memory were higher than both controls.
The approach is one sample per build. The startup changes cannot
take credit for these flight timings.

- No stand-ins in R10d's traced reads or Python wanted counters.
  The three loading runs classified just 85 wanted reads in Python.
  Native reads have different coverage. The 2.2.1 reports also show
  zero stand-ins.
- After each loading run, the saved DDS bytes at the classified finest
  level matched both controls for all 1,894 texture/level pairs
  (6 / 17 / 36 / 133 / 1,702 at levels 0 to 4). No healing flags.
  This checks the cache after replay. It cannot certify every byte
  delivered through the mount or the appearance in X-Plane.
- All three approaches completed the same ten textures. All 320
  finest-level row hashes per build matched their manifests, all
  sources were at target resolution, and all ten level-0 payloads
  matched across builds. The background streaming builder rewrote
  levels 2 to 13 on R10d's `28752_14512` and 1 to 13 on R10b's
  `28768_14496`. It reported 1,024 decoded images and zero missing
  or fallback on each. This whole-file store bypasses the live
  completion path that preserves saved levels.
- Strict preservation failed on one texture per affected build.
  To check detail, compare decoded BC1 channels against repeated
  2-by-2 averaging of the shared level 0. Mean absolute error on a
  0 to 255 scale fell from 5.87 to 3.51 at level 2 and 5.76 to 3.19
  at level 3 on the changed R10d texture. All changed levels tested
  through level 6 were closer to level 0. This supports consistency
  with the detailed image. It does not prove that switching between
  versions is invisible.

**Before a full flight.** Keep both R10d switches for the candidate.
Check for visible switches when the background builder replaces
saved levels and repeat the seeded approach for stability. If a
change is needed, repeat smoke and the short comparisons. Verify all
R9c leads, disk traffic, memory, the slowest live reads and the thread
median on a separately authorized cold ref1. No defaults changed.

Local evidence under `p15/` includes `short-results.csv`, `load.csv`,
`detail.csv`, `hotspots.txt`, `verify.txt`, `quality.txt`, `files.txt`,
`pixels.txt` and the corresponding scripts.

### R10d interrupted ref1 on 2026-12-16

*Quality failed. Stopped at the user's request at 21:30:35 local,
48.2 minutes into the bench session. R9c remains the last complete ref1.*
The replay driver was stopped intentionally. The harness shut down
AutoOrtho cleanly at 21:30:40. Its failed exit code records the
interruption. There is no whole-flight scorecard or new comparison.
The R10d revision, library and switches matched the successful smoke
and loading runs above. All 291 idle level-3 builds finished.

#### What the worker recorded

| Partial trace | Count |
|---|---:|
| Reads marked as using lower-detail imagery, near / middle | 240 / 61 |
| Reads marked with missing colour, middle | 21 |
| Distinct affected textures / open handles | 46 / 64 |
| Reads over 5.9 s, all with a quality flag | 97 |
| Wanted levels flagged by Python, levels 2 / 3 / 4 | 1 / 5 / 7 |
| Level-0 compressed bytes served from lower zoom | 1,310,720 |
| HTTP 500 / 503 responses | 734 / 7 |
| Distinct image coordinates returning either HTTP status | 104 |
| Broker timeout events / exhausted requests | 45 / 12 |

The 13 wanted-level misses overlap the served-read counts. A read
can span several levels. For levels above zero a flag can cover an
entire level with one bad region. The counts cannot be translated
to a number of visibly bad textures. Native reads have different
coverage. The first 48 minutes of R9c's saved trace had zero such
flags. R9c ran under different network conditions.

The first substitution was around 20:54:39. The first affected
texture had zoom-17 timeouts and a logged fallback of 32,764 bytes
in a 1 MiB read. From 21:04:49 to 21:11:00, 291 of 322 affected
reads coincided with the HTTP 500 burst. Using the texture footprint
and a window from 60 s before to 10 s after a read, 308 affected
reads across all 46 textures had a matching 5xx or timeout event.
This establishes correlation. Exact per-image ownership was not
traced. The last flagged read was around 21:22:49. Seven flagged
reads later had a real read of the same path, offset and length.
259 had no later identical request in the Python trace. The duration
on screen is unknown. At shutdown 40 affected textures had metadata
with no healing flag and six had no DDS metadata. Absence of a flag
does not prove that every level is present.

#### Reproduced failure and remaining uncertainty

1. **A cancelled download can leave a live read waiting with no work
   queued.** An HTTP error schedules a delayed retry. Its original
   object can be cancelled while still registered under the image ID.
   A live request for the same ID joins it as a duplicate. On the
   unresolved completion, `ChunkGetter._settle_chunk` drops the owner
   but leaves the waiting readers. `Getter._finalize_attempt` skips
   the retry when that owner is cancelled. The duplicate remains
   marked queued, has no data and cannot resubmit. The offline
   reproduction reached empty queues and a stranded reader on both
   R9c and R10d. Its uncancelled control completed normally.
2. **All seven textures with missing colour matched this pattern.**
   Each had a zoom-13 HTTP 500, a cancellation and a skipped retry
   for the same image. Each first level-4 read took about six seconds
   and three reads per texture were marked flat. This is strong
   evidence for the cancellation bug in those seven cases. It does
   not explain every near substitution. The near reads also faced
   repeated timeouts and backoff past their read deadlines.
3. **The 100% error warning has a broken denominator.** Failed
   statuses increment `req_err`, but the success path does not
   increment `req_ok`. Between the 21:04:55 and 21:11:08 statistics
   samples the app counted 36,408 successful image downloads and 732
   HTTP errors. The warning and the governor's error share use the
   same counters. The trace does not establish a governor action or
   why the remote requests returned errors.

**Next.** Fix the cancelled-owner handoff under the queue lock. Ensure
each live waiter gets a valid owner or can resubmit, including a new
owner racing an old delayed callback. Test cancellation on either side
of duplicate registration, exactly one retry, successful fan-out and
shutdown. Restore HTTP success accounting. Exercise repeated 500/503
and timeout sequences offline, then check that near reads recover
without losing resolution or caching missing colour. Keep the R10d
loading improvements for those comparisons. Repeat smoke and a short
flight segment with the affected textures before another authorized
ref1. No new defaults or product changes in this diagnosis.

The local `p15/stopped-ref1-r10d/` folder holds a verified evidence
archive, SHA-256 manifest, per-texture table, analysis and reproduction
scripts, and both reproduction outputs. The original run and sparse
cache were left in place. The archive includes local logs and stays
outside the public repository. Use a fresh name for any future flight.

### R10e retry recovery on 2026-12-16

**The cancelled retry reproduced on R10d and recovered on R10e
(`be5d5238`). Smoke and the short flight segment passed. Full ref1 is
on hold for the user's decision.**

A transient failure keeps the image ID registered through backoff and
resubmission. When its owner is cancelled, the most urgent live reader
takes over under the queue lock. Other readers share the one download.
The new owner inherits the attempt, transient error and broker timeout
counts. A stale completion or targeted cancellation cannot remove a
replacement object. Shutdown retires the readers. Synchronous and broker
workers use the same settlement path. A received HTTP 200 with a readable
body now increments `req_ok`. Missing imagery and invalid JPEGs retain
their separate counters. The R10d loading features, quality settings,
retry limits and wait budgets are unchanged.

#### Recovery with controlled failures

The first nine regression cases failed on the previous code. The final
ten focused test files passed on Windows and Linux (492 tests each).
They include the real broker scheduler with a simulated response,
cancellation before and after a live reader joins, late callbacks,
prefetch cancellation, shutdown, and HTTP counters. The full suite has
not been rerun for R10e.

A separate offline check used the seven zoom-13 coordinates that had
skipped retries on R10d. Each had two readers. It ran the production
queue, workers, broker scheduling and backoff with a simulated broker.
The recovery responses used the seven original JPEGs from the R10e
segment cache. Every successful reader had to return the exact bytes.

| Version | Replies in order | Owner cancelled relative to readers joining | Correct reads | Stranded | Requests | Time to all correct reads |
|---|---|---|---:|---:|---:|---:|
| R10d | 500, then 200 available | before | 0/14 | 14 | 7 | never retried |
| R10e | 500, 200 | before | 14/14 | 0 | 14 | 1.19 s |
| R10e | 500, 503, 200 | after | 14/14 | 0 | 21 | 3.40 s |
| R10e | timeout, 500, 200 | before | 14/14 | 0 | 21 | 2.40 s |

R10d had empty queues and no registered owner after the callback.
R10e issued one request per coordinate per attempt, with no outstanding
work after success. These are simulated failure sequences. A prolonged
provider outage can still exceed the read deadline.

#### Two cold Windows checks

Same native DLL, settings and switches as R10d. The second trace is
1410 to 1530 seconds into the recorded flight. It retains the positions
and complete opens in that interval, with native reads reconstructed
before trimming. Both runs started with fresh, separate bench caches
and shut down cleanly.

| Check | Reads | Read / scenery errors | Total wait | p99 | Maximum | Over 1 s | Other cores |
|---|---:|---:|---:|---:|---:|---:|---:|
| Smoke | 7,671 | 0 / 0 | 5.86 s | 6.82 ms | 604 ms | 0 | 0.40 |
| Affected segment | 3,246 | 0 / 0 | 40.63 s | 187.19 ms | 564 ms | 0 | 0.19 |

Smoke completed all 291 idle level-3 builds. Python classified 181
imagery reads in smoke and 823 in the segment as real, with 69 additional
headers in the segment. Neither trace flagged lower detail or missing
colour. HTTP successes were 30,584 and 15,812 respectively. Neither
short run saw an HTTP error. The native crash collector lacked its
packaging manifest in both development runs, as on R10d. No worker
crash occurred.

The segment included 506 reads across 29 of the 46 previously affected
textures. All 29 had saved metadata without missing, fallback or healing
flags. Native code served the 28 reads of the seven textures with previous
missing colour. For those seven, all saved levels 4 through 13 were
complete and matched the corresponding R9c DDS bytes by SHA-256 (70/70).
The segment starts cold partway through the flight. It cannot establish
full-flight quality, a performance lead or recovery from every outage.

Local evidence in `p16` includes `short.log`, `segment.py`, `verify.txt`,
`offline.py`, `checks/offline-r10d.txt` and `checks/offline-r10e.txt`.
The interrupted R10d evidence and cache remain intact.

### R10e cold ref1 on 2026-12-17

**Completed with zero read or scenery errors. Quality and two loading
targets remain open.** The cold run of `be5d5238` began on December 16 at
21:57:55 local, stopped cleanly on December 17 at 00:02:07 and finished
scoring at 00:02:16. It used the R10e smoke settings, DLL and switches.
The harness measured 0.22 other cores across the run. The development
checkout lacked the packaged crash collector manifest as in the short
checks. No crash occurred.

All 75,277 requests matched by path, scheduled time, offset, length
and returned byte count against both saved flights. There were 9,098
loading and 66,179 in-flight reads. Wait is the sum of read durations.
The [latest release](https://github.com/flysimdev/OrthoStreamXP/releases/latest)
still pointed to 2.2.1 before this run. These flights were recorded at
different times. Repeat them back to back before claiming a release lead.

| Measurement | R9c | R10e | 2.2.1 |
|---|---:|---:|---:|
| CPU, s | 1,443 | 1,263 | 2,154 |
| Median / peak working set, GiB | 1.959 / 2.202 | 1.916 / 2.258 | 2.191 / 3.798 |
| Disk read / written, GiB | 18.078 / 18.409 | 18.849 / 18.599 | 19.015 / 20.077 |
| Downloaded, decimal GB | 9.213 | 9.254 | 9.479 |
| Total read wait, s | 92.02 | 115.32 | 1,115.34 |
| Loading / flight wait, s | 30.01 / 62.01 | 30.23 / 85.09 | 34.62 / 1,080.72 |
| Flight reads over 1 s / 6 s | 1 / 0 | 3 / 2 | 74 / 4 |
| Read p50 / p95 / p99, ms | 0.12 / 2.51 / 15.52 | 0.12 / 2.67 / 17.72 | 0.34 / 18.54 / 373.86 |
| Worst read, s | 4.612 | 6.010 | 6.444 |
| Unread open p95, ms | 0.553 | 0.549 | 0.791 |
| Loading reads over 100 ms / 1 s | 76 / 0 | 47 / 6 | 37 / 0 |
| Loading p99, ms | 87.428 | 26.474 | 25.713 |
| Loading maximum, ms | 622 | 2,236 | 784 |
| Busiest process median threads | 238 | 141 | 144 |
| Whole process tree median threads | 283 | 193 | 144 |
| Wanted-level substitutions / classified | 0 / 193 | 3 / 125 | 4 / 13,326 |

The original performance rows lead this sample. The disk read margin
is only 0.166 GiB. Of the three R10 targets the busiest process now
leads. Its median excludes the parent and broker processes. The whole
tree uses more threads. Other diagnostic costs include 128.34 million
page faults against 34.46 million, and maximum harness lag of 14.21 s
against 6.44 s. Quality classifications have different coverage. The
scorecard attributes 53,569 flight reads to native code and 12,610 to
Python. Six opens were unmatched during the scorecard join.

#### Where the extra wait went

The worker classified 13,252 imagery reads as real, 52 as lower detail
(42 near, ten middle) and none as missing colour. There were also 65
headers. The three wanted-level misses overlap the 52 (one at level 1,
two at level 3). Level 0 had 163,840 bytes from lower zoom and zero
missing bytes. For the seven textures with missing colour on R10d,
saved levels 4 through 13 matched R9c by SHA-256 in all 70 cases.

No HTTP error or cancelled retry handoff was recorded. The previous
controlled failure tests remain the direct evidence for the fix.
There were 31 broker timeouts and ten image coordinates exhausted all
three attempts. Eight of those coordinates fall within the following
four textures. Every flagged read was on one of them. Spatial and
timing matches alone cannot prove the cause of every substitution.

| Texture | Lower-detail reads | Opens affected | Exhausted images in footprint | Worst worker read |
|---|---:|---:|---:|---:|
| 28080_14432_BI16 | 6 | 1 | 1 | 20 ms |
| 28016_13968_BI16 | 10 | 2 | 1 | 4,554 ms |
| 27920_14000_BI16 | 4 | 1 | 2 | 19 ms |
| 27920_13984_BI16 | 32 | 3 | 4 | 6,009 ms |

For 326 in-flight reads of those textures, harness wait went from
0.495 s on R9c to 22.073 s on R10e. That accounts for 93% of the
23.08 s increase. The other 65,853 reads took 61.516 and 63.022 s.
All three flight reads over one second returned lower detail. Both
six-second reads were successive 1 MiB ranges of 27920_13984_BI16.

Two textures still had substitutions on later opens, roughly 14 and
25 minutes after their first affected reads. Both intervals exceed
the five-minute hold of `UnansweredChunks`. At shutdown level 3 of
28016_13968 matched R9c. Level 1 of 27920_13984 was absent. Two level-0
partial textures lacked rows 4 and 8, and 3 and 13 respectively, matching
the timed-out zoom-17 images. No affected metadata had a healing flag.
The trace does not establish how long reduced detail was visible.

#### Loading and next checks

All six loading reads over one second returned real imagery. They were
scheduled at 120.158 to 125.746 s, beyond smoke. Five were continuation
reads. The worker recorded 63 pending row images against 21 in each
short R10d loading run, and ten late level-1/2 rows against zero.
The longest recorded chunk queue wait during the burst was 6.04 s.
This suggests a backlog. The run alone cannot distinguish provider
speed, scheduling and other causes. To lead the saved sample, at least
11 reads must move to 100 ms or less and at least two of the 92 at or
above 25.713 ms must fall below it.

1. Reproduce the ten timeout sequences and later opens with an offline
   broker. Check whether partial levels can recover after the hold
   expires and whether successive reads repeat a wait for the same
   missing data. Verify level bytes against a clean reference.
2. Compare repeated full loading traces with queue, admission and
   first-row timings. Keep the background builds and quality settings
   fixed. Use smoke and the affected segments before a new full flight.
3. Keep defaults and heli1 on hold until quality and loading pass.

Local evidence is in `p16` under `ref1-review.py`, `ref1-review.txt`,
`ref1-affected.csv`, the run's scorecard and `compare-r10e.json`.
Keep raw logs and environment data local.

### R10f timeout recovery and loading on 2026-12-17

**Controlled recovery passed. The loading experiment reduced total wait
and reads over 100 ms in all three pairs. The full flight is pending.**
R10f is `47ecbce9`, including the timeout fix `ef669c15`. Both builds used
the R10e native library and the same quality, zoom and wait settings.
The [latest OrthoStreamXP release](https://github.com/flysimdev/OrthoStreamXP/releases/latest)
still pointed to 2.2.1. Its saved numbers below are reference values.
Only R10e and R10f ran back to back today.

#### Recovering an image after a timeout

After three broker timeouts, a grid could keep a permanently failed
image after the five-minute hold expired. A partial level could keep
the stretched pixels. A whole level released its grid and lost the
evidence of which images had failed. Both level 1 and level 3 still
returned their old bytes on R10e after the hold.

- The cache maintenance pass can try one image at a time after 15 s,
  at healing priority, when the flight and network pressure rules
  allow it. It keeps at most 64 candidates and gives each one attempt.
  The queue holds coordinates without retaining a texture. A successful
  response releases that image's current hold early. Failure or refusal
  leaves the original expiry in place. Live reads can retry after expiry
  even if the background pass never runs.
- A grid replaces an eligible failed slot and checks the cache again.
  Whole builds retain failed image IDs. On reopening, level 0 uses its
  existing row records. Higher levels with recoverable stretches discard
  stale bytes and coverage before rebuilding. Levels loaded from an
  exact file stay protected. A provider response marking no imagery
  does not trigger a timeout retry.
- A 1 MiB read can start 128 bytes inside a row served by the previous
  read. Keep the bytes already served in this open. Build only the
  uncovered rows at the edges of the next request.

**Controlled failures.** The offline broker injected three consecutive
timeouts at each of the ten R10e coordinates, one coordinate per case.
It either returned a JPEG on the early probe or timed out once more
and succeeded on demand after the hold. The clock and backoffs were
accelerated. Original failed JPEGs were unavailable, so each case
used synthetic JPEGs for both the clean build and recovery. All 20
reopened DDS row ranges at levels 0, 1 and 3 matched the corresponding
clean bytes. There were four or five wire attempts per case and no
remaining admissions or queued work. This tests recovery on a new
open. It does not force the simulator to reload an existing texture.

The two 1 MiB reads at offsets 35,651,584 and 36,700,160 on
`27920_13984_BI16` were also replayed offline with image
`13997_27925_16_BI` still in flight and a 150 ms read budget.

| Version | First rows / wall time | Next rows / wall time | Levels reopened after arrival |
|---|---|---|---:|
| R10e | 3–5 / 167 ms | 5–7 / 157 ms | 0 |
| R10f | 3–5 / 166 ms | 6–7 / 8 ms | 1 |

The first deadline can still expire. The second read no longer waits
again on row 5. R10f rebuilt level 1 without a substitution after
reopening. The short deadline demonstrates the mechanism. A full
flight must measure the change in seconds under real conditions.

#### Loading burst

The first 65,536-byte level 1 requests start at the head of the level.
With `AO_START_IDLE_HEAD=1`, the new test switch
`AO_START_IDLE_WARM_L1_ROWS=1` asks for one such row inside the level 1
paging ring plus the existing position allowance. It first reserves
the queued level 2 and 3 work within the 12,000-image cap. The switch
defaults to zero. R10f used it in smoke and the loading pairs. All runs
kept the R10e switches, including the exact level 3 builds.

Smoke completed all 7,671 reads in the same ranges as R10e, with 5.442 s
of total read wait, a 261 ms maximum and no reported substitutions or
errors. Smoke includes 143 reads scheduled at or after 120 s on handles
opened earlier. It covers two of the six R10e stalls and misses four.
Use the complete loading trace to check this burst.

Every retained load matched all 9,098 ref1 requests by time, path,
offset, length, bytes returned, read stage and requested level. The
bench rejected A2's R10e run for 1.18 other cores. Exclude both sides
of A2. B2 repeats its order. Retained runs measured 0.33 to 0.63 other
cores. Wait is the sum of read durations. Each cell lists R10e / R10f.

| Pair in run order | Wait, s | p99, ms | Reads over 100 ms | Maximum, ms | First level 1 deferral, s |
|---|---:|---:|---:|---:|---:|
| A1, e then f | 21.297 / 13.190 | 35.301 / 25.783 | 38 / 19 | 827 / 308 | 4.288 / 0.065 |
| B2, f then e | 10.187 / 10.024 | 17.832 / 19.307 | 17 / 12 | 292 / 332 | 0.919 / 0.028 |
| A3, e then f | 10.631 / 9.595 | 20.173 / 18.369 | 21 / 15 | 342 / 294 | 1.120 / 0.000 |
| Median | 10.631 / 10.024 | 20.173 / 19.307 | 21 / 15 | 342 / 308 | 1.120 / 0.028 |

All six loads built 291 exact level 3 textures. No read or scenery
errors, flat reads, reported substitutions, exhausted timeouts or
reads over one second occurred. Worker traces cover only a subset of
reads. Neither build reproduced the six long waits. For those six
specific requests, the largest observed times were 338 ms on R10e
and 189 ms on R10f. The previously slowest request at 120.781 s
remained above 100 ms in two of the three R10f runs.

The measurable improvement is in the first level 1 waits. Median
deferral fell by 98%. Median pending row images rose from 24 to 32.
Neither build had late level 1 or 2 rows, against ten on the full
R10e flight. Mean worker image queue time fell from 240 to 166 ms in
A1 and was close in B2 and A3. Broker HTTP times also varied. The
largest gain came in the slowest pair. The original burst is consistent
with a backlog, but these runs cannot isolate one cause for every stall.

| Loading median | R10e | R10f |
|---|---:|---:|
| Idle image requests | 8,884 | 10,520 |
| Downloads, MB | 528.70 | 551.97 |
| Disk read / written, MB | 955.20 / 1,370.68 | 945.65 / 1,372.92 |
| CPU, s | 82.94 | 90.28 |
| Peak working set, MiB | 2,138 | 2,044 |

The saved 2.2.1 flight had 34.625 s of loading wait, 37 reads over
100 ms and p99 of 25.713 ms. R10f beat the first two values in every
pair and p99 in two of three. A1 missed p99 by 0.070 ms. The added
23.27 MB and 7.34 CPU seconds are loading medians. Their full-flight
cost is unknown. The previous disk read lead was only 0.166 GiB.

**Decision.** Keep timeout recovery. Carry one early level 1 row into
the next flight candidate with the switch explicit. Check the affected
flight reads and seeded approach before a new cold ref1. Watch later
opens, flight waits, both loading thresholds, image bytes, disk reads
and CPU. Keep defaults and heli1 on hold. A release comparison needs
adjacent competitor runs.

The 21 focused test files passed on Windows and Linux, 704 tests on
each. The full suites have not run on R10f. Local evidence in `p17`
includes `checks/controlled.txt`, `checks/overlap.txt`, `short.log`,
`loading.csv`, `focus.txt` and `stages.txt`. The last three come from
`score.py`, `focus.py` and `stages.py`. Raw logs stay local.

### R10f flight checks on 2026-12-17

**Ready for a separate cold ref1 decision.** The frozen R10f build
(`47ecbce9`) kept the smoke settings. All 10,525 R10f reads completed.
No read or scenery errors, reported lower-detail or flat reads, HTTP
failures or reads over one second. All four runs including the control
stopped cleanly. The known development crash collector manifest was
absent. No worker crashed.

| Scenario | Reads | Sum of read waits, s | p99, ms | Maximum, ms | CPU, s | Peak GiB | Other cores |
|---|---:|---:|---:|---:|---:|---:|---:|
| R10f, earlier missing colour | 3,246 | 22.011 | 124.26 | 282.24 | 39.41 | 0.816 | 0.23 |
| R10f, four textures and reopens | 5,780 | 41.001 | 93.26 | 365.74 | 177.92 | 2.365 | 0.17 |
| R10e, seeded approach | 1,499 | 5.330 | 65.85 | 155.51 | 70.05 | 1.682 | 0.18 |
| R10f, seeded approach | 1,499 | 5.326 | 61.80 | 306.80 | 61.69 | 1.761 | 0.44 |

#### Affected reads

The first trace repeated the 1,410–1,530 s section used on R10e. The
506 reads of 29 previously affected textures left clean metadata.
All 70 saved levels checked on the seven prior missing-colour textures
matched R9c at levels 4 through 13.

The second trace joined 18 windows of ref1 after reconstructing native
reads, preserving timing within windows, aircraft positions and complete
opens. Both reopens that previously showed lower detail were over 300 s
after the first affected open. The gaps between windows are shorter
than a full flight and change the prefetch history. All 326 reads in
26 opens on the four target textures matched the original offsets,
lengths and byte counts. They waited 1.869 s in total with a 148.49 ms
maximum. The two formerly six-second reads took 0.307 and 0.313 ms on
the corresponding open. This replay had no timeouts. The controlled
tests above provide the failure and recovery evidence.

| Texture | Reads | Worst, ms | Saved levels | Checks |
|---|---:|---:|---|---|
| 28080_14432 | 38 | 124.24 | 1–13 | All match R9c |
| 28016_13968 | 32 | 148.49 | 2–13 | All match R9c |
| 27920_14000 | 121 | 39.84 | 0–13 | Levels 0 and 1 match R9c, the rest match R7 |
| 27920_13984 | 135 | 36.13 | 0–13 | Level 1 matches R5, the rest match R9c |

All 53 levels matched prior clean files, 40 on R9c. The two finest
levels also passed all 64 row hashes and target-source checks. The
level 1 variant of 27920_13984 was less close to averaged level 0
than R9c (mean absolute colour difference 6.75 against 4.31 out of
255). Its bytes also occurred on R2 through R5. File comparisons
cannot establish whether a change in appearance is visible in flight.

#### Seeded approach and CPU trade-off

R10e and R10f ran back to back with identical read signatures and
separate, verified copies of the same 23 partially built textures.
Both completed the same ten requested level 0 payloads byte for byte.
R10e additionally completed 28720_14512 in the background. The trace
only requested level 1 and coarser on that texture. All 352 completed
rows on R10e and 320 on R10f matched their hashes and used exact sources.

Strict preservation of all saved bytes failed once on each build.
The streaming builder replaced levels 2–13 on 28720_14512 on R10e
and 28752_14496 on R10f. Each decoded 1,024 images without fallback
or missing pixels. Levels 2–6 were closer to averaged level 0 on both.
On R10f the level 2 mean absolute colour difference fell from 6.51
to 3.95 out of 255. Keep visual consistency on the real-flight checklist.

R10f had seven reads over 100 ms against six on R10e. Its slowest
read was at 132.583 s on 28768_14496. The worker recorded a 304.5 ms
partial build with concurrent first-attempt zoom 17 HTTP requests
taking up to 289.6 ms. They returned 200. Peak memory rose by 0.079
GiB. Downloads were 511.39 MB on R10f and 582.43 MB on R10e. The
different amount of background work limits CPU and download comparisons.
The early loading pass did not run on either approach.

**Keep one early level 1 row enabled for the next candidate.** Rechecking
the same 9,098 requests in nine saved loading runs gave median CPU of
82.94 s on R10e, 90.28 s on R10f and 153.34 s on OrthoStreamXP 2.2.1.
The competitor ran the previous day, so the 41% lower sample is a
reference. The adjacent R10e/R10f pairs reduced median reads over
100 ms from 21 to 15 and improved total wait in every pair. Those
gains justify the extra loading cost for validation. Recheck total CPU,
disk traffic, downloads, peak memory, worst reads, quality and both
loading targets on full ref1 before changing defaults.

Local evidence in `p17` includes `flight-checks.log`, `flight-metrics.csv`,
`flight-verify.txt`, `returns-times.json`, `returns-levels.csv`,
`flight-pixels.txt` and `cpu-reference.csv`.

### R10f cold ref1 on 2026-12-17

**All 75,277 reads completed with zero read or scenery errors. The three
R10 targets passed. Disk reads are the remaining performance target.**
The frozen build (`47ecbce9`) ran from 08:58:02 to 11:02:14 local and
finished scoring at 11:02:23. The harness measured 0.20 other cores
and a clean stop. The run used the same settings and library as smoke,
including one early level 1 row. The development build lacked its native
crash collector manifest. No crash occurred.

All scheduled paths, times, offsets, lengths and returned byte counts
matched R9c, R10e and OrthoStreamXP across 25,865,326,472 bytes. Loading
covered 9,098 reads and flight covered 66,179. Wait is the sum of read
durations. The [latest release](https://github.com/flysimdev/OrthoStreamXP/releases/latest)
was still 2.2.1. These single cold flights were run at different times.
Repeat back to back before making a release claim.

| Measurement | R10e | R10f | 2.2.1 |
|---|---:|---:|---:|
| CPU, s | 1,262.81 | 1,159.72 | 2,154.06 |
| Loading CPU, s | 85.42 | 84.24 | 155.28 |
| Median / peak working set, GiB | 1.916 / 2.258 | 1.762 / 2.072 | 2.191 / 3.798 |
| Disk read, GiB | 18.849 | **19.116** | **19.015** |
| Disk written, GiB | 18.599 | 18.466 | 20.077 |
| Downloaded, decimal GB | 9.254 | 9.268 | 9.479 |
| Total read wait, s | 115.32 | 63.30 | 1,115.34 |
| Loading / flight wait, s | 30.23 / 85.09 | 9.10 / 54.20 | 34.62 / 1,080.72 |
| Loading reads over 100 ms / 1 s | 47 / 6 | 16 / 0 | 37 / 0 |
| Loading p99 / maximum, ms | 26.474 / 2,236 | 16.988 / 201 | 25.713 / 784 |
| Flight reads over 100 ms / 1 s | 43 / 3 | 15 / 0 | 2,578 / 74 |
| Read p50 / p95 / p99, ms | 0.124 / 2.665 / 17.723 | 0.121 / 2.336 / 11.748 | 0.342 / 18.536 / 373.857 |
| Worst read, ms | 6,010 | 579 | 6,443 |
| Unread open p95, ms | 0.549 | 0.511 | 0.791 |
| Busiest process median threads | 141 | 139 | 144 |
| Whole process tree median threads | 193 | 182 | 144 |
| Page faults, millions | 128.34 | 128.12 | 34.46 |
| Maximum replay lag, s | 14.210 | 2.236 | 6.444 |
| Wanted-level substitutions / classified | 3 / 125 | 0 / 61 | 4 / 13,326 |

**Quality.** No broker timeouts, exhausted retries, reported substitutions
or missing-colour reads. All 499,230 HTTP successes were counted. The
worker reported 12,819 real reads and 18 headers. Native code served
62,440 reads outside that worker trace. One open was unmatched in the
scorecard. The quality denominators differ. No missing or fallback
flags appeared in 7,260 saved metadata files. This run did not exercise
outage recovery. The controlled cases above supply that evidence.

The 326 reads on the four previous timeout textures took 0.495 s in
total against 22.073 s on R10e. All 54 saved levels matched R9c by
SHA-256, including both complete level 0 payloads. All 64 level 0 rows
matched their manifests at target resolution. The two previously slow
1 MiB reads took 0.319 and 0.310 ms. On the two formerly degraded later
opens no read exceeded 0.45 ms. All 70 levels checked on the seven older
missing-colour textures matched R9c. The six former loading stalls each
took at most 11.05 ms. The slowest read this time was 578.922 ms on
`27920_14192_BI16` at 3,994.474 s.

**Disk reads.** The process I/O counter exceeded the saved competitor
by 108,558,860 bytes (103.53 MiB, 0.53%). R10f read 914.93 MiB during
loading against 645.00 MiB and recovered 166.40 MiB of that difference
in flight. Compared with R10e, 240.15 of the additional 273.56 MiB
came during loading. The worker's cumulative counter was 12.75 MiB
lower at 120 s and 243.48 MiB higher at 140 s. The six short controls
and candidates ranged from 834.67 to 934.27 MiB at 140 s. Both builds
reached similar totals in the short checks. The time window motivated the file probes below.

**Decision.** Keep the early row enabled for testing. CPU was 46.2%
lower than the saved competitor, downloads were 211 MB lower and no
read exceeded one second. The whole tree still had more threads and
page faults, separate from the busiest-process target. Keep defaults,
heli1 and release on hold.

Local evidence in `p17` includes `ref1-metrics.csv`, `ref1-review.txt`,
`ref1-quality.txt`, `ref1-levels.csv`, `compare-r10f.json` and the
run's scorecard. The full replay and comparison scripts are local.

### R10f read attribution on 2026-12-17

**Keep the early row and the recovery fix.** The benchmark counts
Windows process read bytes, which can include data served by the OS
cache. It cannot tell us physical drive traffic. The 103.53 MiB gap
is against the saved 2.2.1 flight. The breakdown below explains
variation between AutoOrtho runs. We have no equivalent file trace
for the competitor.

**Where the extra bytes went.** Match worker reads by texture, offset
and length against the first 9,098 scheduled reads. Count the remaining
nonzero-offset bytes as an estimate of native DDS payload. The request
signatures and returned lengths match across both flights and all four
probes. Native output counters include generated header padding, so
their absolute values overstate file reads.

| Loading, MiB | R10e ref1 | R10f ref1 | Change |
|---|---:|---:|---:|
| Native payload estimate | 434.91 | 613.09 | +178.17 |
| Whole DDS loads in Python, from cache hit logs and layout | 10.67 | 85.33 | +74.67 |
| Individual levels read in Python | 41.33 | 41.33 | 0 |
| Other I/O and estimation difference, net change | | | −12.69 |
| Process read bytes | 674.78 | 914.93 | +240.15 |

Native reads on opens targeting levels 0, 1 and 2 accounted for
106.17, 58.55 and 13.33 MiB of the increase. The pattern is consistent with
more builds being ready to serve from the cache. Removing these reads by delaying work risks
bringing back the waits. Python loaded `28944_14528_BI16` and
`28944_14512_BI16` 133 and 283 ms after saving. Both requested level 1
during loading. The whole-file path also checks every level 0 row.
Skipping those checks would weaken integrity. Even eliminating both
loads would save at most 85.33 MiB here.

**Short checks.** Two adjacent cold pairs in opposite order, using
a bench-only native file probe and Python file wrappers. Excluded I1
at 1.46 other cores. The four valid runs used 0.46–0.57 other cores.
Each completed 9,098 reads with zero read or scenery errors and no
read over one second. Treat timings as diagnostic.

| Run, MiB | Process | Native partial DDS | Native complete DDS | Python whole DDS | Python levels |
|---|---:|---:|---:|---:|---:|
| I3 R10f | 923.89 | 509.11 | 106.67 | 85.33 | 41.33 |
| I3 R10e | 898.51 | 482.44 | 106.67 | 85.33 | 41.33 |
| I2 R10e | 911.66 | 495.78 | 106.67 | 85.33 | 41.33 |
| I2 R10f | 967.40 | 506.44 | 106.67 | 128.00 | 41.33 |

The DDS columns exclude small header and last-block reads on partial
files. The process column also includes startup and other I/O. Native
partial payload was identical through worker second 120. The later
difference was 26.67 MiB in I3 and 10.67 MiB in I2. I2 R10f also
loaded `28912_14512_BI16` whole. The paired increases were 25.38 and
55.74 MiB overall. The larger historical gap varies with readiness.

**Opportunity.** Keep a short-lived copy of bytes already written for
distant textures. This targets an expense common to both versions.
Model only incremental saves of level 4 and every coarser level
together. Use a first-in, first-out byte limit, a 10 s lifetime and
the first native open at least 200 ms after the save. Discard the entry
on a later logged store or eviction. Count only matching payload ranges.
The short probes use actual file ranges. Full flights use aligned store
logs and inferred native reads. No caching change ran in these tests.

| Payload limit | Short loading ranges eligible, MiB | R10f ref1 loading estimate | R10f flight estimate |
|---|---:|---:|---:|
| 16 MiB | 56.86–57.65 | 57.88 | 295.17 |
| 32 MiB | 123.09–124.11 | 122.99 | 568.79 |
| 64 MiB | 201.45–203.30 | 198.38 | 757.39 |

At 32 MiB the short trace estimates were within 0.55 MiB of the
probe-based counts. All 3,021 eligible saved payloads across the
four probes (767 distinct textures) matched the corresponding R10f
flight files by SHA-256 from level 4 through the end. These are
end-of-run checks. They cannot establish freshness at read time.
The 691.78 MiB total represents potential reuse. Actual hits, memory
overhead, contention and net process savings remain unmeasured.

**Proposed experiment.** Start with 32 MiB behind a test switch.
Publish immutable uncompressed bytes only after successful data and
metadata publication. Keep normal open validation and colour handling.
Match the file identity, generation, layout and range. On ambiguity,
replacement, healing, eviction or memory pressure, take the current
file path. Bound memory including in-flight references. Never replace
a finer request with a coarser one. Leave whole-file verification and
the eager installation of coarser levels alone for now. The latter
accounts for 977 MiB marked unread after build, but those bytes can
still protect fallback and persistence.

First compare every proposed hit against the real file in a diagnostic
build. Exercise concurrent opens, replacement, invalidation, pressure
and timeout recovery. Require byte equality, clean shutdown and no
new substitutions. Then measure with verification overhead removed,
using smoke, alternating full loading checks and an affected flight
segment. Look for a repeatable net reduction with margin, stable waits
and bounded memory before requesting ref1. Keep R10f if quality or
stability suffers.

Local evidence under `p17` includes `probe-run.py`, `probe/`, `io.jsonl`,
`io-attribution.txt`, `io-level4.txt` and `io-checksums.csv`, with their
offline analysis scripts.

### R11 short checks on 2026-12-17

**Candidate for ref1, pending review.** Keep the 32 MiB limit for the
first full test. The 16 MiB setting remains a viable lower-memory option.
The difference to beat in the historical full flights was 103.53 MiB.
The standalone loading and flight samples cannot be added to predict
the full result. Keep ref1, heli1 and changes to defaults on hold.

**Implementation.** `1ca98689` added aofast 1.5.0 and `7201dfce` connected
the pool to the worker RAM brake. The switches are `AO_RECENT_DDS_MB`
(off, 16 or 32) and `AO_RECENT_DDS_VERIFY=1` (off by default). Use
R10f settings including the early row. R11 copies plain levels 4 through
the end saved together after successful DDS and metadata writes.
The native read path checks the opened file identity, size, write and
change timestamps and the requested range. In-place updates discard
the copy. Finer requests, uncertain matches and contention use the
existing paths. The usual colour transform runs after the read.
Verification mode compares against disk and returns the file bytes.

Page-rounded allocations are capped per worker process. An entry expires
after 10 s and the normal stats drain frees expired pages. The RAM
brake stops admission and clears the pool at the next poll. An isolated
Windows stress test filled each size three times. Allocations peaked at
15.96 and 31.91 MiB, with zero retained after clearing or expiry. RSS
ended 0.03 MiB above the starting value. Multiple worker processes
could each allocate a pool. No public setting or default changed.

**Local checks.** The Windows file-by-file run covered 198 files with
3,674 passes. All 89 known failing names recurred. Three further names
were reproduced on R10f. Two older top-level tests could not import
`config_ui` or `autoortho.aoconfig`. The test for a level deliberately
left out of the file intermittently found level 3 already stored. It
failed once in six direct R10f attempts and passed six of six on R11,
plus three file reruns. Keep this intermittent issue visible. The
brake hook landed during the broad run. The final frozen code passed
449 focused Windows tests and 999 Linux tests, including eviction,
expiry, replacement, in-place invalidation, byte mismatch and pressure
checks. The 20 controlled outage cases recovered exact imagery.

**Replays.** Twelve accepted cold runs using the same short traces,
82,914 reads. V1 smoke and A1 control were refused for background
load and excluded. Verification smoke and the affected segment compared
181.34 MiB in total, with zero mismatches. The active 32 MiB smoke
served 123.26 MiB from RAM. Process reads fell from 578.23 to 468.37
MiB between verification and active smoke. Four reads exceeded 100 ms
in each. Smoke covers only the first two minutes.

Loading order was R10f, 32, 16, then 16, 32, R10f. Each row gives
the mean of two 9,098-read runs. Peak is the mean of run peaks. Wait
is the sum of read times. Memory covers the process tree.

| Loading | Read MiB | Served from RAM MiB | Median / peak MiB | CPU s | Wait s | p99 ms | Reads over 100 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| R10f | 927.87 | 0 | 1099 / 2263 | 82.70 | 9.50 | 18.84 | 14 |
| R11 16 MiB | 854.43 | 57.85 | 1095 / 1968 | 84.79 | 9.61 | 18.98 | 14 |
| R11 32 MiB | 802.77 | 123.40 | 1097 / 2077 | 84.13 | 10.31 | 21.26 | 17.5 |

The 32 MiB setting saved 146.38 and 103.83 MiB in the two rounds.
The second result barely covers the historical gap. The extra 0.81 s
of mean wait and higher p99 merit checking during ref1. Worst loading
reads were 288 ms on R10f and 211 ms on R11 at 32 MiB.

| Affected segment, one run each, 3,246 reads | Read MiB | Served from RAM MiB | Median / peak MiB | CPU s | Wait s | p99 ms | Reads over 100 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| R10f | 152.94 | 0 | 505 / 866 | 38.42 | 19.80 | 83.53 | 21 |
| R11 16 MiB | 123.13 | 28.96 | 511 / 924 | 39.52 | 19.43 | 74.51 | 24 |
| R11 32 MiB | 93.60 | 58.53 | 513 / 919 | 39.05 | 18.19 | 67.17 | 20 |

**RAM.** Both R11 segment peaks fell in the 40–50 s sampling interval.
The 32 MiB run was back to 488 MiB at 50 s. It ended at 834.17 MiB
against 832.95 on R10f. Separate, differently aligned worker samples
caught another burst at worker second 93 while textures were being
built. The worker alone reached 1,029 MiB against 903 and returned
to 658 against 639 by second 95. Worker p95 was 654 against 650.
Short runs cannot establish the long-term trend. Track both sampling
series, pool peak, pressure events and memory after bursts on ref1.

**Quality.** No read or scenery errors, reported substitutions or
reads over one second. Within each trace the read signatures and
returned lengths matched. All saved level 4 tails matched by SHA-256
and no saved metadata carried missing or fallback flags. The affected
runs matched all 749 tails and 203 finer levels. Three loading textures
had two level 2 variants across runs. On `28896_14496`, `28944_14496`
and `28944_14544`, both hashes occurred on earlier R10f runs and
followed whether levels 1 and 2 were stored together or separately.
R11 only reuses level 4 and coarser data.

Local evidence in `p18` includes `short.log`, `summary.csv`, `memory.csv`,
`worker.csv`, `report.txt`, `deep.txt`, `variants.txt`, `stress.txt`,
`controlled.txt`, `ramfocus.txt` and the corresponding scripts.

### R11 cold ref1 on 2026-12-17

**Keep the 32 MiB candidate for confirmation.** R11 closed the remaining
read-volume gap in this sample. The saved flights ran at different times.
Repeat back to back before a release claim. The [latest release](https://github.com/flysimdev/OrthoStreamXP/releases/latest)
was still 2.2.1 at preflight. Defaults remain unchanged.

Frozen `7201dfce`, local aofast 1.5.0, R10f settings plus
`AO_RECENT_DDS_MB=32` and `AO_RECENT_DDS_VERIFY=0`. Same settings as
accepted smoke, both loading rounds and the affected segment. Started
12:52:44 local, clean stop 14:56:56, scored 14:57:05. The harness
recorded 0.25 other cores. All 75,277 read signatures and 25,865,326,472
returned bytes matched the saved runs by path, scheduled time, offset
and length. Content checks are separate below. No read or scenery errors.

| Measurement | R10f | R11 32 MiB | 2.2.1 |
|---|---:|---:|---:|
| Process reads, GiB | 19.116 | **17.753** | 19.015 |
| Loading / flight reads, MiB | 915 / 18,660 | 784 / 17,395 | 645 / 18,826 |
| Writes, GiB | 18.466 | 18.451 | 20.077 |
| Downloads, decimal GB | 9.268 | 9.249 | 9.479 |
| CPU, s | 1,159.72 | 1,164.70 | 2,154.06 |
| Median / peak working set, GiB | 1.762 / 2.072 | 1.812 / 2.149 | 2.191 / 3.798 |
| Total read wait, s | 63.30 | 64.26 | 1,115.34 |
| Loading / flight wait, s | 9.10 / 54.20 | 9.97 / 54.29 | 34.62 / 1,080.72 |
| Loading p99 / max, ms | 16.99 / 201 | 21.41 / 249 | 25.71 / 784 |
| Loading reads over 100 ms / 1 s | 16 / 0 | 12 / 0 | 37 / 0 |
| Flight reads over 100 ms / 1 s | 15 / 0 | 9 / 0 | 2,578 / 74 |
| Read p50 / p95 / p99, ms | 0.121 / 2.336 / 11.748 | 0.126 / 2.332 / 12.575 | 0.342 / 18.536 / 373.857 |
| Slowest read, ms | 579 | 249 | 6,443 |
| Unread open p95, ms | 0.511 | 0.483 | 0.791 |
| Busiest process / tree median threads | 139 / 182 | 139 / 183 | 144 / 144 |
| Page faults, millions | 128.12 | 129.60 | 34.46 |
| Peak replay lag, s | 2.236 | 0.323 | 6.444 |
| Wanted substitutions / classified | 0 / 61 | 0 / 48 | 4 / 13,326 |

**Attribution.** Windows process read bytes fell 1,395.57 MiB against
R10f and 1,292.04 MiB (6.64%) against 2.2.1. Only 693.55 MiB came
directly from the pool, near the model's 691.78 MiB. R11 staged three
large complete textures from files against nine in R10f. Each staged
file is read twice, in `_manifest_rows_for_file` and `_store_from_file`.
The six-file difference accounts for roughly 512 MiB of potential
variation. Native bytes returned also fell 190 MiB as the worker
handled more data. These counters have different coverage. Avoid
attributing the full gap to reuse or equating process I/O with
physical device traffic.

**RAM.** The pool peaked at 31.91 MiB. No RAM brake activation.
Whole-tree median and peak rose 50.59 and 78.32 MiB from R10f.
The peak occurred during the loading burst, then the tree was down
to 1,848 MiB by 140 s. Flight peak fell from 2,122 to 2,101 MiB.
The separate worker sampler peaked at 1,946 MiB against 1,956.
R11's 15-minute medians reached 1,928 MiB, fell to 1,644 and stayed
near that value through landing. The last sample was 1,665 against
1,560 MiB. The last new hit was around minute 85. The larger end
working set exceeds the pool's capacity and remains unexplained.
No sustained upward trend on this trace. Recheck with adjacent runs.
Whole-tree threads, kernel CPU time and page faults remain higher than
on the competitor.

**Quality and stability.** No reported stand-ins, missing-colour reads,
timeouts or reads over a second. The worker trace recorded 12,985 real
reads and four headers. 62,288 reads had no worker event and four opens
were unmatched. The wanted-level denominators differ across products.
All 326 reads on the four earlier timeout textures finished within
23.57 ms each. All 54 saved levels matched R9c, both sets of 32 level 0
rows passed their manifests, and all 70 earlier missing-colour levels
matched. No degradation flags in 7,260 metadata files. Of those 7,260
saved level 4 tails, 7,250 matched R10f. The other ten matched earlier
cold flights by SHA-256, with level 0 identical to R10f in all ten.
These ten switched between in-place completion and a staged file.
End-state hashes do not verify every live response. The local build
lacked the native crash collector manifest, as on R10f. No crash occurred.

Local evidence under `p18` includes `ref1-metrics.csv`, `ref1-memory.csv`,
`ref1-ram.png`, `ref1-review.txt`, `ref1-quality.txt`, `ref1-levels.csv`,
`ref1-tails.csv`, `ref1-variants.txt`, `compare-r11m.json` and the scorecard.

### R11 memory and build diagnostics on 2026-12-17

**Recommendation.** Keep 32 MiB for release validation. No change to
image quality, build concurrency, defaults or release state. Confirm
on back-to-back flights and check frame times under memory pressure.
The original ref1 targets lead the saved 2.2.1 sample. Tree thread
count, total faults and kernel CPU still trail.

**Landing memory.** The last tree sample was 104.35 MiB higher than
R10f. The mount worker accounts for about 105 MiB. Closed tile buffers
account for 13.67 MiB of that. No open buffer or queued image bytes
remained. New admissions to the recent-read pool ended by 5,133 s.
The full flight recorded its 31.91 MiB peak, with no allocation trace
or final occupancy. The short checks below saw it return to zero.

Two events matter. Around worker second 5,557, both runs switched back
to a 4096-pixel staged build on the approach. The native builder replaces
its 8192-pixel RGBA image with a smaller one, releasing 192 MiB net
in isolation. Worker private resident memory fell by 279 MiB on R10f
and 181 MiB on R11 over five seconds. R9c and R10e fell 184 and 191 MiB.
The unusually large R10f drop started before the 4096 build. The logs
cannot identify every allocation released then.

Around second 5,678, two 4096 builds for tiles 111872_55792 and
111872_55808 ran about 37 ms apart on R10f. Their logged build
intervals overlapped by about 3 ms on R11. Worker private resident
memory rose 0.59 vs 92.03 MiB in those samples. Private commit rose
0.52 vs 92.20 MiB. The same pair ran sequentially on R9c and R10e.
The two events above are snapshots at different times. Their deltas
cannot be added as separate costs at landing.

An isolated native test of both frozen libraries reproduced the second
step. Reusing a builder for another 4096 build added essentially zero.
A second file builder added 92 MiB (64 RGBA, 16 + 4 for mipmaps and
8 for BC1 compression). Destroying it returned the memory. See
`aodds_builder_reset`, `aodds_builder_finalize_to_file` and
`StreamingBuilderPool._return_builder`. The pool keeps idle handles for
reuse. This is the strongest explanation for the roughly 91 MiB
remainder at landing. No per-handle trace proves its lifetime through
shutdown. The gap did not keep growing. If this repeats under pressure,
measure builder inventory and idle bytes before considering retirement
of surplus idle builders. Keep active builds and read quality intact.

**Texture variation.** Matched the ten changed tails to build logs and
the first level 1 request for each tile. On the in-place side the job
queued 16–42 s before that read. The tile went live 40–52 s after it.
On the staged side the tile went live at the level 1 demand and the
job queued 0.38–25.67 s later. A live tile bypasses the level 1 shortcut
in `_try_prefetch_level1`. The streaming builder writes a whole mip
chain. In-place completion preserves existing real levels. Eight
switched to in-place and two to staging. All 12 staged large builds
across both runs decoded 1,024 chunks each with zero fallback or
missing chunks. All ten level 0 hashes matched. The scheduling cause
upstream of the queue is unresolved. Avoid forcing one order.

Large staged files numbered 2 / 10 / 9 / 3 on R9c / R10e / R10f / R11.
At two 42.67 MiB reads per file, repeating R10f's count would add
about 0.50 GiB to R11, giving 18.253 GiB against 19.015 if everything
else stayed fixed. This sensitivity check is an estimate.

**Short instrumented replays.** D1 loaded R11 first, D2 reversed the
order. The affected segment ran R10f first. Each used a fresh cache.
All 42,884 reads completed without errors, reported substitutions
or one-second waits. Other load was 0.19–0.59 cores. Timing includes
instrumentation. Worker RSS is measured 20 seconds into the separate
idle period, before an experimental Python collection.

| Check | Build | Sum of waits, s | p99, ms | Tree peak, MiB | Idle worker, MiB | Faults, M | Hard |
|---|---|---:|---:|---:|---:|---:|---:|
| Loading D1 | R11 | 12.64 | 27.89 | 1,914 | 1,458 | 6.49 | 4 |
| Loading D1 | R10f | 9.85 | 17.71 | 2,261 | 1,443 | 6.09 | 4 |
| Flight D1 | R10f | 18.87 | 76.42 | 920 | 644 | 4.97 | 2 |
| Flight D1 | R11 | 18.17 | 76.44 | 900 | 650 | 5.02 | 2 |
| Loading D2 | R10f | 9.68 | 20.97 | 2,018 | 1,458 | 6.35 | 4 |
| Loading D2 | R11 | 10.30 | 19.91 | 2,145 | 1,437 | 6.41 | 4 |

Each R11 run ended with zero recent bytes. Collection did not reduce
RSS. Loading wait was higher on R11 in both pairs. Recheck loading
latency on the back-to-back flights. The instrumented R11 loading p99
exceeded the saved 2.2.1 full-flight loading p99 in D1 only.

Sampled the Windows process tree about every 0.26 s. Cumulative fault
and CPU deltas agreed with the replay sampler within 0.1%. R11 had
10 hard faults across 17.92 million faults. R10f also had 10. Hard
faults occurred in the first seven seconds. None of the 49 R11
loading reads over 100 ms overlapped a hard-fault interval. One of
22 on the flight segment did, as did one of 23 on R10f. Alignment
is approximate using ops file creation time and the sampler window.
Coincidence cannot establish a cause. No full-flight hard counts exist.

On R11, 99.66–99.82% of sampled thread states were waiting. The 95th
percentile of running plus ready threads was four on loading and two
in the flight segment. Short bursts can be missed. One-second CPU
peaks reached 5.27 cores. Full ref1 median threads were 139 in the main
worker and 183 across the tree, including the parent and four brokers.
Nearly 99.8% of faults came from the worker. R10f already had 128.12 M.
Kernel CPU cost was 298.14 s on R11 vs 121.58 s on 2.2.1. Total CPU was
1,164.70 vs 2,154.06 s. These replays cannot measure simulator stutter.

References include [Windows thread scheduling](https://learn.microsoft.com/en-us/windows/win32/procthread/context-switches),
[working sets](https://learn.microsoft.com/en-us/windows/win32/memory/working-set)
and the [process counter layout](https://ntdoc.m417z.com/system_process_information).
Local evidence in `p18` includes `diagnostic.jsonl`, `census-review.txt`,
`worker-ram.txt`, `builder-probe.txt`, `texture-timing.txt` and the
matching scripts. No product changes.

### Three cold ref1 flights on 2026-12-17

**Reopen timeout and memory work before release.** All three back-to-back
runs finished with zero read or scenery errors. Each matched 75,277 reads
and 25,865,326,472 returned bytes by scheduled time, path, offset and
length. Response contents are a separate check. The order was 3.5.0
(source `3216d2a9` plus released Windows DLLs), R11 (`0aa024c0`,
rebuilt Windows DLL and 32 MiB test profile), then OrthoStreamXP 2.2.1
Ultra. Same harness, fresh caches and live network. Other CPU load was
0.24, 0.27 and 0.33 cores. Both AutoOrtho smokes passed 7,671 reads.

| Measurement | 3.5.0 | 3.6.0 R11 | 2.2.1 |
|---|---:|---:|---:|
| CPU / kernel, s | 1,741 / 572 | 1,394 / 365 | 1,829 / 113 |
| Working set median / peak, GiB | 4.173 / 5.131 | 2.587 / 3.175 | 2.168 / 3.531 |
| Process reads / writes, GiB | 46.387 / 51.316 | 18.694 / 19.173 | 18.370 / 20.135 |
| Downloads, decimal GB | 10.277 | 9.304 | 9.558 |
| Loading / flight wait, s | 196.49 / 940.33 | 10.11 / 227.55 | 146.29 / 1,519.72 |
| Read p99 / max, ms | 82.84 / 841 | 15.76 / 6,037 | 443.74 / 6,288 |
| Reads over 100 ms / 1 s | 486 / 0 | 109 / 31 | 2,714 / 193 |
| Unread open p95, ms | 4.443 | 0.463 | 0.671 |
| Maximum harness lag, s | 1.732 | 14.845 | 6.290 |
| Median busiest process / tree threads | 111 / 251 | 142 / 186 | 139 / 139 |
| Faults, millions / observed hard faults | 206.81 / 8 | 127.99 / 5 | 36.52 / 71 |

**Slow reads and image recovery.** Of 31 R11 reads over one second,
30 served stand-ins. All 31 involved textures with substitutions. Those
31 reads contributed 156.06 s of 237.66 s total. The worker recorded 134
stand-in reads on 29 textures, 97 near and 37 middle. The separate
wanted-level counter reported five substitutions in 95 classified reads.
The scorecard had 62,060 reads without worker events and seven unmatched
opens. Older 3.5.0 traces lack equivalent served-kind labels.

There were 41 distinct images that exhausted three attempts. They map
to 28 of the 29 affected textures. The first timeout was around 18:31
local, well before reported brief browser use around 18:45. There was a
stall around 18:46 on `28512_14496_BI16`. The log reports zero-byte
transport timeouts before, during and after that period. Provider and
client effects cannot be separated by this run. Five sampled hard faults
on R11 all occurred before the first long read. Process state samples
were roughly 0.51 s apart. The fault totals agreed within 0.1% of the
replay counters. The R11 thread census was 99.88% waiting by observations.

The 41 probes recorded 12 early recoveries and six stretched levels
reopened. These counts have different units. Of 7,260 saved metadata
files none had degradation flags. However, 14 textures lacked complete
level 0 where the earlier R11 flight had it. All 25 missing manifest
rows matched the 25 exhausted ZL17 images exactly. Map image column
and row to the containing 32-by-32 grid, then use image row modulo 32.
The worker refused to cache 25 degraded rows. Only three of the 29
textures had a traced later real read at an identical substitute offset
and length. A later real read at another offset cannot prove repair.
Missing coverage must stay distinct from damaged saved bytes.

**Next reproducer.** On `28128_14400_BI16`, open 99272 at 3,175.85 s,
three waits of 6.017, 6.018 and 3.252 s pushed a following request
14.845 s late. Replay the original offsets and concurrent image failures.
Measure repeated waits across distinct rows and reopens, restore exact
bytes on recovery, and preserve served rows and persistence safeguards.
Do not shorten waits by accepting more substitutions.

**RAM and disk.** End-of-flight closed tile buffers reached 1,002 MiB vs
333 MiB in the earlier R11 run. Kept built buffers stayed near 255 MiB.
Check whether incomplete tiles excluded from `_drop_disk_backed` retain
large buffers after a failure. The earlier extra-builder explanation
alone cannot explain this run. Nine 8192 files were staged vs three
previously. Recent DDS data supplied 681.53 MiB. Profile paths and
traffic under the same failure pattern before changing the pool.

Local evidence in `p19` includes `accepted.jsonl`, `ref1-metrics.csv`,
`stalls.csv`, `quality-detail.csv`, `compare19.py`, `quality19.py`,
the census, both scorecards and draft charts in `release/`.
The bench's optional live monitor failed to start. Raw events and
independent process samples continued. The current scorer processed
the 3.5.0 trace offline because its old scorer lacked `--ops`.
The PR rebuild after testing changed only PE timestamps and checksum
in the Windows DLL. Its executable code matched the tested DLL.

### R12b short validation on 2026-12-18

**Decision.** Keep R12b (`0c7ac22e`) as the candidate for cold ref1.
Controlled tests verified timeout recovery, buffer release and staging
I/O. The short replays did not reproduce a sustained outage. Loading
wait and p99 still need watching. Keep the release decision open until
a full flight measures timeout behavior, saved detail, RAM and process
reads.
The comparison here is against R11, with the same 32 MiB recent DDS
limit, [internal switches](3.6.0-technical-debt.md#reproduction-record)
and Windows library (SHA-256 prefix `982d2e50`). There is no new
OrthoStreamXP result or change to the release defaults.

#### What changed and why

- **Flight timeouts.** At open 99272, offsets 5, 9 and 24 MiB needed
  BI17 images (28808, 56261), (28804, 56265) and (28814, 56280).
  Three 15 s attempts plus 1 s and 2 s backoffs can take 48 s against
  about 34 s of advance notice. Live reads then wait on successive rows.
  R12 (`08ef075e`) gives the first two eligible BI prefetch attempts
  3 s to connect and 4 s to read. The final attempt keeps 5 s and 10 s,
  for a nominal total of 32 s including backoff. Eligibility requires
  flight, at least 30 s predicted lead and 16 recent fast replies
  (under 1 s each within 12 s). Four timeouts in 15 s disable it.
  Live requests at dispatch retain the usual budget. A prefetch can
  become live after dispatch. Retries rotate the preferred active
  broker, subject to load, while keeping the provider URL.
- **Recovery.** After exhaustion, keep the five-minute expiry and
  the limit of 64 coordinates with one probe active. Try after 15 s.
  If that probe times out, allow a second one 45 s later. Keep bytes
  stable for a live open and repair on reopen. A downloaded replacement
  cannot make the simulator reload a texture already in GPU memory.
- **Closed tiles.** With idle buffer release enabled, an incomplete
  tile can drop its DDS buffer only if its real rows have
  matching persisted metadata and hashes, its coarser levels are
  backed by a pinned file and its gaps have timeout records. Active
  use, work in progress or a new generation prevent the drop. On
  reopen, validate the saved rows and fetch the missing coordinates.
- **Staged files.** Build and check the manifest against the same
  source bytes. Recheck file identity, size and modification time.
  Keep image classification, integrity checks and atomic publication.
- **Broker retirement.** A 300 ms drain timer fired at 296.56 ms on
  Windows. `1d65feb5` rechecks the monotonic deadline before retirement.
  The shortest of 30 repeats was 301.02 ms.
- **Coarse imagery.** Smoke passed on R12, then loading run L1 had
  a 38.907 s wait near trace second 16.66 on `29136_14368_BI16`,
  offset 44,564,480. Three 15 s attempts returned zero bytes for
  BI13 (1797, 3642). One requested level was substituted and three
  reads were flat. The same URL later returned a JPEG in 74 ms.
  The cause of the stall remains unknown. R12b can send the first
  BI13 or BI14 request to a second idle broker at 2 s if it has been
  on the wire at least 1.5 s and recent responses were fast with no
  recent timeout. It uses the same URL, allows one extra request at a
  time per stage and waits 15 s before allowing another. The original
  stays eligible if the extra request fails or returns unusable imagery.

#### Controlled checks

| Test | Evidence |
|---|---|
| Three concurrent zero-byte stalls on the original coordinates, loopback | R11 waited 15.019 s in total, R12 0.055 s. Both served three temporary substitutes and matched clean bytes on reopen. A valid 9 s reply in a separate mixed test took three attempts on R12 vs one on R11. |
| R12b coarse image stall, loopback | The second broker recovered the image after 2.07 s. The 65,536-byte read used real data. |
| Native recovery on R12b | All 41 historical coordinates passed each of three recovery cases with synthetic images. All 123 matched clean bytes after success on the first probe, second probe or expiry. |
| Scratch copies of the 14 incomplete textures | Releasing their DDS buffers freed 597.33 MiB of buffer capacity. Exactly 25 requests restored all 32 rows per texture. Another reopen needed none. The working-set change still needs full-flight measurement. |
| Staging 9 large and 19 small BC1 files | Process reads fell from 1,173.34 to 586.67 MiB with matching manifests and hashes. The full-flight saving depends on which files get staged. |

**Automated tests.** The focused R12b tests passed on Windows
(566) and Linux (313) with native libraries. The full Windows run
covered 198 files, with 3,710 passed, 45 skipped, 74 failed and
18 errors. All 92 failure and error names matched the R11 run.
Three were absent from the static known list. The two collection
errors are a missing `config_ui` in `test_aoconfig.py` and an
`autoortho` import collision in `test_qt_ui.py`. The omitted-level
rebuild test in `test_file_levels_live.py` failed intermittently.
All 78 tests in that file passed on each of three separate reruns.
The crash collector also logged process IDs caught by the runner's
error filter. These lines are separate from pytest failure names.

#### Short cold replays

Accepted 15 ordinary runs with matching schedules and returned lengths
within each pair. The interrupted F2 is excluded. Compare within each
pair because server speed changed between rounds. Wait is the sum of
read durations. The two high-rate RAM probes below are separate.

| Trace and first build | Reads per run | Wait R11 / R12b, s | Read p99 R11 / R12b, ms |
|---|---:|---:|---:|
| Smoke, R12b only | 7,671 | — / 6.453 | — / 12.79 |
| Loading B1, R11 | 9,098 | 14.573 / 19.630 | 25.43 / 43.95 |
| Loading B2, R12b | 9,098 | 21.067 / 17.482 | 42.32 / 45.24 |
| Loading B3, R12b | 9,098 | 10.206 / 10.973 | 19.96 / 18.80 |
| Open 99272 segment C1, R11 | 729 | 44.406 / 16.325 | 402.20 / 127.49 |
| Open 99272 segment C2, R12b | 729 | 13.401 / 14.825 | 92.97 / 119.70 |
| Earlier affected segment F1, R12b | 3,246 | 20.098 / 45.796 | 78.67 / 215.61 |
| Earlier affected segment F3, R11 | 3,246 | 19.291 / 19.054 | 70.26 / 73.25 |

**Loading.** Means of the three runs on each side follow. The p99
row averages per-run percentiles. R12b trailed on wait and p99 in
two of three pairs. B3 reproduced neither the large B1 delay nor the
higher p99. No loading run used the faster prefetch attempts or the
extra broker. This gives no evidence of a loading speedup.

| Loading metric | R11 | R12b |
|---|---:|---:|
| Summed wait, s | 15.282 | 16.028 |
| Read p99, ms | 29.24 | 36.00 |
| CPU, s | 95.50 | 95.37 |
| Median / peak working set, MiB | 1,097 / 2,028 | 1,094 / 1,932 |
| Process reads / writes, MiB | 741.93 / 1,309.67 | 749.43 / 1,307.22 |
| Downloaded, decimal MB | 552.08 | 552.05 |

Trace seconds 115–135 account for most of the wait difference. R11
and R12b respectively spent 12.18 / 17.15 s there in B1, 18.60 /
14.95 s in B2 and 8.41 / 9.09 s in B3. Mean HTTP time was 90.81 /
96.63, 97.53 / 87.79 and 71.22 / 71.37 ms. Mean queue time was 172 /
224, 247 / 153 and 89 / 83 ms. These observations cannot isolate
the effect of the code from the network and scheduling.

**Flight.** The three target offsets took under 10 ms on both sides.
The large C1 and F1 differences disappeared on reversing order. Time
in `image.compose` on R11 / R12b was 28.8 / 7.8 s for C1, 6.7 / 7.9 s
for C2 (209 calls each), 9.5 / 25.9 s for F1 and 9.9 / 9.8 s for F3
(246 calls each). F1 also had unequal background CPU use, 0.22 / 0.84
cores. Neither the version nor order alone explains these swings.
R12b used the shorter timeout on 124 attempts in F1 and 164 in F3.
None timed out. The separate failure tests exercise the retry paths.

**RAM.** C2 sampled tree peaks were 630 / 927 MiB despite medians
of 469 / 470 MiB and final values of 607 / 606 MiB. In two separate
runs the Windows worker peak working sets were 909.99 / 910.39 MiB.
Sampling at about 9 ms intervals during seconds 8–27 and 60–84 found
41 of 42 and 42 of 43 worker samples above 500 MiB in the native
mipmap build. Both builds briefly hold 256 MiB of decoded chunks
alongside the 256 MiB output tile. Ordinary polling can miss this
peak. Keep this separate from closed buffers and idle builders.
Long-flight retention remains unmeasured on R12b.

**Quality.** R12b completed 42,915 reads in eight ordinary runs.
There were no read or scenery errors, reported substitutions or
reads over one second. The slowest took 696.57 ms. Only 5,026 reads
had a worker label of real imagery. The worker trace cannot certify
every native response. All 1,920 saved level 0 rows passed source
and hash checks. All saved levels matched R11 on both flight segments.
Of 20,544 compared rows and levels per loading pair, 3 differed in
B1, 4 in B2 and none in B3. All seven differences were at level 2.
The logs show levels 1 and 2 stored together on one path and separately
on the other. Six textures had both variants in R11. For the seventh,
`28928_14496_z17`, the R12b variant (`06cc730267` prefix) also existed
in R10e and 3.5.0. Visual equivalence remains unverified.

**Next check.** On cold ref1 check all 75,277 reads, the 41 historical
coordinates, stalls on successive rows, timeouts, substitutes and
missing level 0 coverage. Compare median RAM and process reads with
the latest 2.2.1 measurements of 2.168 GiB and 18.370 GiB. Inspect
closed buffers, staging count, recovery traffic and the loading burst.
Keep the prior CPU, latency, download and write gains without lowering
detail. Short checks alone cannot establish the standings.

Local evidence in `p20` includes `shortb.py`, `valid-b.jsonl`,
`metrics-b.csv`, `verify_r12b.txt`, `variants20.txt`, `detail20.py`,
`timing-detail.csv`, `peak-detail.csv`, `peakcheck.py`,
the M1 allocation traces, and logs for `stall-final`, `slow`, `base`,
`nativeb`, `restore`, `stage` and `timer-final`.

### R12c cache-to-live investigation on 2026-12-18

**Decision.** Keep R12c (`aba4f6fd`) for the next ref1 review. The
change limits which downloads receive priority updates. It leaves the
requested level, wait policy, retry limits, memory budget and release
defaults unchanged. No full R12c flight has run.

#### Locating the wait

The B1–B3 replays put 89% of R12b's net extra wait in trace seconds
115–135. A read marked `partial_to_live` asked for detail its cache file
could not supply. Its duration covers opening the live tile, promoting
downloads, obtaining imagery and returning bytes. These reads accounted
for 0.534 s of the 0.747 s mean difference. The 40 MiB offset alone
accounted for 0.377 s. Neither the extra broker nor accelerated flight
attempts fired during loading.

On a tile's first live read, `Tile.mark_live` raised the priorities
of its queued and active images. The old `reprioritize_queue` then
walked every queued owner, re-keyed the deferred work and sent priority
updates for all active broker requests. Both R11 and R12b had this
behavior. Its cost varies with queue depth, active requests and
concurrent reads. The evidence identifies work on the critical path.
It cannot establish that R12b introduced the earlier timing gap.

The new `promote_live_chunks` updates just the images outstanding for
this tile. It resolves registered waiters to the download owner, moves
prefetch work to the live queue and updates the individual deferred or
in-flight request. A stale object with the same coordinates cannot
re-key its successor. Broker calls run outside the ownership lock.
Other callers that explicitly refresh the whole queue still do so.

A controlled test with 2,000 images (240 active, 1,560 deferred, 200
queued) moved the same 32 deferred and 28 queued images on both builds.
R12b sent 240 broker updates for four active images of interest. R12c
sent four. Unrelated work retained its priorities.

#### Instrumented pair

T1 and T2 did not yield a valid pair. The bench refused the R11 control
before one replay and after the other for excessive background load.
Exclude both attempts from performance comparisons. T3 ran R12b then
R12c with the same worker probes. Times below are sums over reads in
the worker. Nested operations overlap and cannot be added together.

| T3 measurement | R12b | R12c |
|---|---:|---:|
| Reads switching from a partial file | 54 | 53 |
| Time inside those worker reads, ms | 4,418 | 3,790 |
| Opening tiles, ms | 43 | 29 |
| Updating download priorities, ms | 1,482 | 61 |
| Priority work for the 22 switches at 40 MiB, ms | 442 | 6.8 |
| Background checks for releasing backed tiles, ms | 60 | 61 |
| Harness wait over all reads, s | 17.214 | 17.330 |
| Harness p99 / maximum, ms | 27.93 / 537.30 | 40.49 / 260.17 |

Tile opening, admission and the FUSE lock did not account for the long
promotion calls. Download reprioritization explains 1,482 of 1,487 ms
in R12b's `mark_live`. The trace does not split interpreter contention
from time inside individual broker operations. R12c reduced total
priority work by 96% in T3. Overall wait and p99 still increased in
this pair, so separate the measured mechanism from the ordinary runs.

#### Ordinary short comparisons

R12c smoke passed 7,671 reads with 6.006 s summed wait, 11.13 ms p99
and 298.97 ms maximum. Each loading run then replayed the same 9,098
requests with identical schedules and returned lengths. T4 ran R12c
first, T5 R12b first. No instrumentation was installed in these pairs.

| Measurement | T4 R12b / R12c | T5 R12b / R12c |
|---|---:|---:|
| All reads, summed wait in s | 18.685 / 13.683 | 18.878 / 13.537 |
| All partial-to-live reads, summed wait in s | 5.128 / 3.140 | 5.617 / 3.563 |
| Switches at 40 MiB, summed wait in s | 1.707 / 0.831 | 1.822 / 0.967 |
| Read p99, ms | 39.47 / 30.29 | 41.00 / 30.50 |
| Reads over 100 ms | 44 / 15 | 33 / 19 |
| Slowest read, ms | 307.14 / 317.72 | 518.05 / 235.64 |
| CPU, s | 100.97 / 104.71 | 104.45 / 105.61 |
| Median working set, MiB | 1,099 / 1,091 | 1,094 / 1,095 |
| Sampled peak working set, MiB | 2,295 / 2,140 | 2,126 / 1,889 |
| Process reads, MiB | 719.79 / 747.44 | 739.25 / 744.42 |
| Process writes, MiB | 1,309.05 / 1,309.12 | 1,310.34 / 1,304.43 |
| Downloads, decimal MB | 552.13 / 551.95 | 552.00 / 552.08 |
| Mean HTTP time, ms | 103.0 / 93.4 | 101.1 / 91.5 |
| Mean queue time, ms | 223.5 / 163.4 | 190.9 / 153.6 |
| Other cores, bench monitor | 0.32 / 0.89 | 0.39 / 0.42 |

Compare the same reads that switched on both sides. T4's 47 common
switches took 4.679 / 3.140 s. T5's 48 took 5.367 / 3.562 s. The
54 vs 53 switch counts in T3 also include 52 common reads that took
4.451 / 3.890 s in the harness. This checks whether changing which
reads needed live service alone explains the difference.

Across T4 and T5 the mean summed wait fell 27.5%, mean p99 fell
24.5% and reads over 100 ms fell from 77 to 34. Average HTTP time
also fell about 9%, limiting attribution. Summed read waits can
overlap. They do not measure the user's wall-clock loading time.
Mean CPU rose 2.45 s and process reads rose 16.41 MiB. The extra
process reads were in the mount worker. More returned bytes lacked a worker event
and the native recent-data hit volume was similar. Exact file-level
attribution remains open. Check both costs on ref1 before release.

#### Quality and failure checks

R12c completed 34,965 reads across smoke and three loading runs,
including the instrumented one. No read or scenery errors, reported
substitutions or reads over one second occurred. Of these reads, 2,072
had worker labels of real imagery. Worker labels do not cover the
entire native path. All 1,216 saved full-detail rows passed source
and SHA-256 checks. Each loading pair had 20,544 comparable rows and
levels with identical coverage. T3 and T5 matched everywhere. T4
differed only at level 2 of `115696_58080_z18`. The two hashes occur
in earlier builds. Logs show the known variation between storing levels
1 and 2 together and storing them separately. No rendered flight was
checked.

All 123 injected native recovery cases passed again. Under three
concurrent forced timeouts, three temporary substitutes remained
stable within their open. The next open returned the exact clean
bytes. The stalled coarse image was recovered via the second broker.
All 373 focused tests passed on Windows and all 373 passed on Linux
with the native library rebuilt. The full Windows suite ran 198 files,
with 3,714 passed, 45 skipped, 73 failed and 18 errors. Every failure
and error name also occurred on R12b. The intermittent omitted-level
rebuild test passed. The two legacy import errors remain outside the
static known list. The collector log lines with process IDs are not
test names.

#### Can level 2 be prepared earlier?

Both T3 runs had the same 22 transitions at offset 41,943,040. Three
were ready. Seven had background work under way and twelve had not
started in the focused plan. The idle pass had already created an
8-by-8 image grid for each of the 22 textures at least 50 s earlier.
A grid alone cannot prove its JPEGs are still resident. The first
requested data row needs eight source images and occupies 256 KiB
in BC1. Holding one row per early grid would cost 42.5 MiB for 170
grids, excluding scratch space and input images.

The scheduled open preceded the target read by at least 159 ms for
each of the 22 transitions. Simulate one build per unique warmed partial texture
on a native open after the first fine read. Sample native notes every
100 ms in ten phases, discard opens already released unread and assume
all inputs are available, a 25 ms build and one second of retention.
These are opportunity estimates. A real worker can have longer queues,
missing images or memory pressure.

| Row capacity | BC1 payload | Speculative builds | Of 19 unready target reads potentially covered |
|---:|---:|---:|---:|
| 4 | 1 MiB | 49–50 | 4–7 |
| 8 | 2 MiB | 86–87 | 10–12 |
| 16 | 4 MiB | 123–125 | 16–17 |
| 24 | 6 MiB | 133 | 19 |

**Defer earlier preparation.** Even the optimistic 24-row case builds
133 rows for 19 target reads. Some rows could serve other requests.
The extra work could divert build capacity from other tiles. If the remaining first-row wait warrants another trial,
use only ready exact source images, a bounded allocation within the
existing memory budget and cancellation under pressure. Measure extra
CPU, process reads, retained memory and source coverage before adoption.

Local evidence in `p20` includes `r12b-loading-breakdown.csv`,
`switch20/sitecustomize.py`, `candidate20.log`, `valid-c.jsonl`,
`promote20.py`, `metrics-c.csv`, `compare-c.txt`, `verify_r12c.txt`,
`variants-c.py`, `level2-lead.csv`, `head-opportunities.txt`,
`nativec.log`, `stallc.log` and `basec.log`.

### R12c cold ref1 on 2026-12-18

**Completed with quality issues to review.** R12c (`aba4f6fd`) closed
both the median memory and process read gaps against the saved 2.2.1
flight. Five reads still exceeded one second. Four textures were
involved. Nine textures served temporary substitutes. A repeated stall
moved to another open. Keep the 32 MiB profile for diagnosis and check
recovery before release.

The single cold run lasted 124.2 minutes, 10:27–12:31 local. It used
the validated smoke profile, internal switches and Windows library
from the [short comparisons](#r12c-cache-to-live-investigation-on-2026-12-18).
The harness recorded zero read and scenery errors, clean shutdown and
0.24 other cores. All 75,277 scheduled reads matched path, time, offset,
requested length and returned length against each of the three flights
on 2026-12-17. All returned 25,865,326,472 bytes. Request matching does
not establish identical pixel data.

**Historical context.** R12c ran a day later. The other three columns
are the [back-to-back runs](#three-cold-ref1-flights-on-2026-12-17).
Different response times and outages limit causal attribution. Check
all versions together before publishing charts. Wait means the sum
of read durations, which can overlap. It does not measure wall-clock
simulator loading time.

| Measurement | 3.5.0 | R11 | R12c | OrthoStreamXP 2.2.1 |
|---|---:|---:|---:|---:|
| CPU / kernel, s | 1,741 / 572 | 1,394 / 365 | 1,457 / 378 | 1,829 / 113 |
| Working set median / peak, GiB | 4.173 / 5.131 | 2.587 / 3.175 | 2.057 / 2.485 | 2.168 / 3.531 |
| Last five minutes, median GiB | 4.302 | 2.612 | 2.124 | 1.437 |
| Process reads / writes, GiB | 46.387 / 51.316 | 18.694 / 19.173 | 18.058 / 18.806 | 18.370 / 20.135 |
| Downloads, decimal GB | 10.277 | 9.304 | 9.272 | 9.558 |
| Summed read wait, s | 1,136.82 | 237.66 | 100.89 | 1,666.01 |
| Loading / flight wait, s | 196.49 / 940.33 | 10.11 / 227.55 | 11.37 / 89.52 | 146.29 / 1,519.72 |
| Loading p99, ms | 155.63 | 18.67 | 22.64 | 347.82 |
| All read p50 / p95 / p99, ms | 6.54 / 49.13 / 82.84 | 0.13 / 2.56 / 15.76 | 0.13 / 2.68 / 15.61 | 0.33 / 16.50 / 443.74 |
| Reads over 100 ms / 1 s | 486 / 0 | 109 / 31 | 70 / 5 | 2,714 / 193 |
| In-flight reads over 1 s | 0 | 31 | 5 | 147 |
| Slowest read, s | 0.841 | 6.037 | 6.018 | 6.288 |
| Unread open p95, ms | 4.443 | 0.463 | 0.526 | 0.671 |
| Maximum harness lag, s | 1.732 | 14.845 | 11.260 | 6.290 |
| Median busiest process / tree threads | 111 / 251 | 142 / 186 | 147 / 201 | 139 / 139 |
| Faults, millions / observed hard faults | 206.81 / 8 | 127.99 / 5 | 129.10 / 7 | 36.52 / 71 |

**RAM, I/O and scheduling.** Closed tile buffers ended at 413 MiB
against 1,002 MiB on R11. Two incomplete tiles released 85.3 MiB
of buffer capacity. Fewer images exhausted their retries, so the
release mechanism explains only part of the difference. The recent
DDS pool peaked at 31.91 MiB and supplied 698.78 MiB. There were ten
8192-wide and eighteen 4096-wide staged builds. The memory brake
did not activate. The independent process census recorded 99.88%
of thread observations waiting. None of the seven sampled hard
faults coincided with a read over one second. Kernel CPU, median
threads, total faults, late memory and maximum replay lag still
exceeded the saved 2.2.1 values.

#### What happened to the previous failures

- Open 99272 on `28128_14400_BI16` returned real imagery at 5, 9 and
  24 MiB in 2.119, 2.189 and 20.717 ms at the client, 25.025 ms in
  total against about 15.3 s on R11. None of R11's 41 exhausted
  coordinates logged a broker timeout this time. All 25 previous
  level 0 gaps had exact saved rows. This flight did not repeat the
  same network failure on those coordinates.
- At 2,851.28 s, open 90946 on `28176_14448_BI16` waited 5.102 s
  twice, at offsets 33,980,416 and 35,651,584. Both reads returned
  real imagery. The next scheduled read at 44,040,192 lagged by
  11.260 s. A later open served two substitutes. BI17 image
  (28927, 56376) exhausted three attempts and timed out on both probes.
  Check the wait at the requested level separately from the missing
  full-detail row. These timings alone do not identify a shared cause.
- The other three long reads took 1.391, 4.037 and 6.018 s and served
  substitutes. All five long reads contributed 21.65 s of total wait.
  The loading phase had no long read and peaked at 211.58 ms.
- Sixteen distinct images exhausted retries. There were 29 probe
  attempts, 12 reported recoveries and three stretched levels reopened.
  Four spare broker requests recovered one coarse image. The worker
  reported 43 stand-in reads on nine textures (37 near, six middle),
  down from 134 on 29 textures. Only three of the nine had a later
  traced real read at a previously substituted offset and length.
  The requested-level classifier counted one miss at level 3 in 77
  classified reads. The scorecard had 62,173 native reads without
  worker events and six unmatched opens. Coverage differs from 2.2.1.
- All 7,260 metadata files were free of degradation flags. All 9,128
  saved level 0 rows passed source and hash checks. The 9,112 shared
  with previously complete level 0 textures on the earlier R11 flight
  matched its hashes. Relative to those complete textures, eight rows
  were absent. Each maps to an exhausted BI17 coordinate. The missing
  rows are 24 on `28176_14448`, 3, 11 and 31 on `28112_14384`, and
  1, 2, 3 and 26 on `27904_14048`. Two other textures lacked a
  previously saved level 1 (`27936_13840` and `28064_14400`).
  Compare recovery on reopen with a clean control before claiming
  complete restoration.
- As in earlier source runs, the crash collector could not start
  without `native-build.json`. A worker exit with status zero was
  logged as an error at requested shutdown. The harness recorded a
  clean stop. Packaged crash collection remains untested here.

Local evidence in `p20` includes `flight20.py`, `flight20.log`,
`ref1-status.txt`, `runs/F1-ref1-R12c/scorecard.json`, the process
census, `compare20.py`, `ref1-metrics.csv`, `stalls.csv`,
`quality20.py`, `quality-detail.csv` and `flight-integrity.txt`.

### R12d short validation on 2026-12-18

R12d (`03bccefd`) keeps the R12c memory settings and the same native
library. These checks cover the affected reads. R12c remains the most
recent full flight.

#### Two waits on open 90946

At offsets 33,980,416 and 35,651,584, two separate first-attempt BI16
requests returned HTTP 200 after 5,094 and 5,091 ms. Each finished
within 10 ms of its read returning real imagery. The 29,144 and 29,262
byte responses were live downloads. The exhausted BI17 prefetch on
the same texture explains the later substitutes at 24 and 25 MiB.
The profile identifies the zoom and texture of the two live requests
but omits their individual image coordinates.

R12d lets a first live BI16 request in flight try the same URL and
headers on an idle second broker after 650 ms, with at least 500 ms
at the provider. The first request keeps its full time budget. Only
a complete, decodable 256 by 256 JPEG can win the second attempt.
The broker must have seen 16 fast BI responses in 12 seconds. Four
timeouts within 15 seconds suppress the extra work. There is one
alternate slot shared with base recovery and at most two live
alternates in 15 seconds. The spare request may cost network bytes
even when it loses. Application download counters can miss those bytes.

In a local HTTP test, two representative images covering the recorded
offsets each delayed their first response by 5.09 seconds. Two real
curl broker pools served the reads. R12c waited 5.097 and 5.100 s.
R12d waited 0.675 and 0.663 s. Both versions matched all eight read
hashes from the clean control. A truncated spare response or a stall
in both pools still led to two waits of about 5.1 seconds with exact
bytes. The alternate cannot guarantee a sub-second result.

#### Eight absent full-detail rows

The three partial textures had 88 exact rows. Each missing row needed
one of its 32 source images. Six probes recovered their JPEGs after
the last affected read. A probe cleared the hold and cached its image,
but nothing rebuilt the row after the tile was released. The other
two images remained absent. BI17 (28927, 56376) timed out twice in
recovery. BI17 (28100, 55810) timed out and then returned HTTP 504.

R12d remembers coordinates for a served gap while recovery is pending.
Only these rows qualify for a third probe after a further 90 seconds
on a timeout or 504. The five-minute hold is unchanged. A successful
probe uses the existing two-slot row builder and locally available
images. If both slots are busy the next cleaner pass can use the
saved JPEG. Missing or invalid neighbours prevent publication.
Under the file lock the writer requires an existing compatible partial
entry and a still absent row. No request can replace bytes already
served in an open. A later read can still use ordinary on-demand
recovery if the provider stays down or in-place writes are unavailable.

The controlled test used copies of the three R12c files, 254 original
JPEGs from R12c and the other two from the 3.5.0 replay cache. It
reproduced the recorded failures, with a successful final response
for the two exhausted images. Both versions released 128 MiB of tile
buffers before recovery. R12c left eight holes. R12d restored all eight
with hashes and reopened reads matching the complete R11 textures.
All 88 prior rows, headers and coarser levels stayed byte-identical.
The eight writes added 8 MiB of texture data plus metadata. The 248
neighbouring JPEGs held 5,405,832 bytes before storage overhead.

On the two R12c level 1 gaps, `27936_13840` had no request for that
level and the 3.6.0 comparison also saved only levels 2 and above.
On `28064_14400`, the last two reads touching level 1 served substitutes
after a BI16 timeout. Level 1 still relies on a later open for repair.
The native reopen tests covered all 16 R12c exhausted coordinates and
the 41 from the earlier release comparison. Across 171 checks, the
first probe, second probe or first request after expiry restored the
same bytes as the clean controls.

#### Tests and paired cold segments

Windows ran 198 files separately with 3,737 passed and 45 skipped.
The 73 failures and 18 errors match R12c by test name. The two legacy
collection errors outside the usual list were `test_aoconfig.py` and
`test_qt_ui.py`. The crash collector log entries include varying PIDs.
All 601 focused Linux tests passed with the rebuilt native library.
Smoke passed 7,671 reads with 4.696 s summed wait, 8.49 ms p99,
277.03 ms maximum and no substitutions. The recent-read cache stayed
within its 32 MiB cap.

The same balanced profile ran back to back with cold caches. The
windows below use seconds from the recorded ref1 trace. D4 reversed
the second pair and D5 added frequent memory sampling on both sides.
Wait is the sum of client read times. The RAM columns show the
process tree sampled once per second. Each cell lists R12c / R12d.

| Window and first build | Reads each | Wait, s | Longest, ms | Median RAM, MiB | Peak RAM, MiB |
|---|---:|---:|---:|---:|---:|
| D1, 2785–2930, R12c | 1,052 | 35.51 / 19.91 | 6,013 / 256 | 642 / 538 | 797 / 750 |
| D2, 3115–3265, R12d | 976 | 21.16 / 19.43 | 289 / 263 | 534 / 536 | 732 / 935 |
| D3, 4375–4520, R12c | 2,899 | 33.59 / 24.11 | 757 / 304 | 523 / 522 | 902 / 899 |
| D4, repeat D2, R12c | 976 | 19.69 / 17.51 | 296 / 257 | 538 / 532 | 858 / 934 |
| D5, repeat D2, R12d | 976 | 19.41 / 19.52 | 260 / 259 | 533 / 536 | 799 / 738 |

All schedules and returned lengths matched. Across 6,879 reads per
build including repeats, R12c / R12d accumulated 129.36 / 100.48 s
of waits. Pooled p99 was 239.75 / 105.09 ms and maximum replay lag
7.40 / 1.64 s. CPU time was 164.35 / 161.84 s, downloads
1,654.36 / 1,656.18 MB, process reads 115.74 / 115.95 MiB and
writes 2,557.94 / 2,565.38 MiB. The median of the five run medians
was 534.23 / 535.94 MiB. Repeats give the middle segment extra
weight. These totals cannot predict full-flight savings.

No read or scenery errors occurred. Five substituted reads and the
one read over a second were confined to R12c on `28208_14432` in
D1. Only R12d saved level 1 there. All 10,695 shared level and
row hashes matched, including full coverage on the original three
textures. R12d verified 1,184 full-detail rows in the pairs and
304 in smoke. Source builds again lacked `native-build.json` for
the crash collector and logged the requested status-zero exit as
an error. All runs ended cleanly.

The original delayed offsets in D1 took 32.7 and 58.3 ms on R12c
and 52.5 and 62.4 ms on R12d. All four reads were real. Neither
new recovery path activated on the live service. Provider conditions
varied, so the controlled failures are the evidence for the fix.

The D2 and D4 peaks fell back within the ten-second reporting
interval. D5 sampled the worker about every 30 ms. Both workers
peaked during a 250 ms native build of `28096_14416`, at 66.74
and 66.70 s, respectively. R12c reached 849 MiB and R12d 864 MiB.
Five of 5,108 and seven of 5,131 worker samples exceeded 700 MiB.
The process tree ended D5 at 632 / 633 MiB. The one-second sampler
can miss this burst. A longer run is needed to check peak and late
RAM, lag, traffic and the number of substitutions at flight scale.

Local evidence in `p20` includes `slowd.py`, `slowfaultd.py`,
`real8.py`, `natived.py`, `native16d.py`, `candidate-d.log`,
`metrics-d.csv`, `summary-d.txt`, `integrity-d.txt` and the two
D5 worker sampling files. Full ref1 has not run on R12d.

## Feasibility

*Written 2026-12-10 and before; the state is in the section above.*

- **Today (2026-12-10):**
  - **ahead:** total wait, wait in flight, p50, p99, the slowest read, reads over 1 s,
    peak memory, quality;
  - **tied:** memory median;
  - **behind:** the loading screen, p95, opens, CPU (4 %), writes, disk reads,
    downloads (10 %).
- **After the second round** (inference from the analysis):
  - **ahead:** p95, CPU (with the downloader), writes, disk reads, memory median;
  - **level with OrthoStreamXP:** opens and the loading screen;
  - **still behind:** downloads, about 10.2 GB with ZL12 dropped. With item 10's pieces
    it would be about 9.4 GB, which depends on the level-1 skip delivering 0.4 GB or
    more, so size it with its counter first.
- **The odds:** ahead on every row in 3.6.0 depends on three extra pieces, each needing
  a measurement or a decision first:
  - a faster burst (host rotation, after the user's check) or the idle-gap warm;
  - the level-1 skip;
  - something beyond the readlink fix for opens (the file-info timeout, or fewer
    callbacks per open).

  Ahead on at least 16 of about 20 rows is likely, and on every row about 35 to 45 %. That
  is up from 20 to 30 %, because the large rows (CPU, writes, disk reads, p95) now have
  measured causes and pieces that cover them.

### Before the replay of 2026-12-10

- **Today:** ahead on p99, memory and close times.
- **After the next replay** (inference): probably ahead on waits in flight, total wait, p99, the slowest read, unread-open p95 and memory. Still behind on:
  - the loading screen (about 25 to 90 s against 19);
  - p50 and p95;
  - open totals;
  - CPU, unless the downloader run is taken;
  - writes and reads from disk;
  - downloads.
- **For 3.6.0 to be ahead on every row**, four larger pieces must land:
  - the downloader as the default;
  - B1 and B2;
  - level 0 built whole or ahead with level 4 at least 80 % ready;
  - the start warm, checked at a second airport.
- **The odds:** each piece is feasible and backed by measurements. All of them landing and beating OrthoStreamXP on every ref1 row in one release is not likely (about 20 to 30 %). Ahead on at least 15 of about 20 sub-rows is likely.
- **The hardest rows:**
  - writes and reads from disk, which need B2;
  - p95 and p50, which need level 0 and the native path under load;
  - the loading screen, whose real bar is unknown until OrthoStreamXP is measured with the same harness.
