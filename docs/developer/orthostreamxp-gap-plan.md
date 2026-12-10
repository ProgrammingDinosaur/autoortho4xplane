# Ahead of OrthoStreamXP: the plan for 3.6.0, row by row

Date: 2026-12-09. **Status: decided; the pieces for the next replay are being built.**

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

All of the above is on the local branch at 4ec9b278 (not pushed), in eight pieces built in parallel plus B1 and B2, each with its tests. The whole suite, run one file at a time, shows only the 89 known failures and two files that did not load before either. Two reviews read the merged code: eight reviewers by area, then five on B1 and B2.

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

## Feasibility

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
