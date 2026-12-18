# In-place texture plan: one file per texture, built where it is served

Date: 2026-11-26. **Status: proposal. Nothing here is implemented.** T1 and T2 are in
3.6.0 (decided 2026-12-09): the only way under OrthoStreamXP's writes on ref1 (20.1 GB
against our 52.1 GB; roadmap, "3.6.0: ahead of OrthoStreamXP"). T1's design also settles
how to go under 20 GB: the images of a level saved as a texture not kept as well, or the
texture file compressed on disk.
Gates W, R and M were read on the reference flight of 2026-12-04 (one
route, so provisional): W open, R closed, M open, W and M on the cold
flight only (the third warm replay, 2026-12-05). Read again on the slow
reference flight of 2026-12-06: W closed, R closed, M open. See T0.

Related: [hybrid-read-path-plan.md](hybrid-read-path-plan.md) (closed: a
ready texture is read in C at close to the speed of a plain file),
[ready-share-plan.md](ready-share-plan.md) (keeps what was built; waits for
two flights), [prediction-plan.md](prediction-plan.md) (decides what is
built ahead; not started). The three plans answer three questions: what to
build (prediction), whether it is still there next time (ready share), and
how a texture is stored and served (this one). [roadmap.md](roadmap.md)
puts their stages in one sequence and holds their state.

## The idea in short

OrthoStudio XP builds the files X-Plane will read and steps aside. AutoOrtho
keeps the virtual disk, because only something between X-Plane and the file
can hold a read until the full-quality texture is there. This plan takes
OrthoStudio's other half: the texture exists once, as a file in the shape
X-Plane reads, and everything else works on that file.

| | Today | This plan |
|---|---|---|
| Where a texture being built lives | in the worker's memory, in Python buffers | in its cache file, from the first row |
| How it reaches the cache | copied there afterwards, by one of nine functions | it was built there; there is nothing to copy |
| Files per texture | `.dds`, `.ddm` (JSON), `.ddm.rows`, `.ddm.lock`, temporary files | one |
| What says which parts are valid | JSON rewritten on every change, SHA-256 per row | a small binary block in the file, one bit per row |
| A read of a part already built | Python, if the texture is still being built | C, from the file, whoever built it and whenever |
| A read of a part not built | Python decides: wait or stand-in | the same; the wait policy does not move |

## What this plan can and cannot buy

Read this before the design. The first version of the idea said "the round
trips are on the store side". The flight reports say otherwise for CPU.

- **Not CPU in the store step.** In the session of 2026-11-25 17:07
  (26.6 minutes, central Mexico, max zoom 17), `cache.dds_store` ran 116
  times at 46 ms: 5.4 s in all.
- **Not the time X-Plane waits for textures that are not ready.** That
  session's live reads took 1,197 s of X-Plane's loader threads. Nearly
  all of it is waiting for downloads and builds (`chunk.resolve` 38,682 s
  of thread time, `image.compose` 641 s, `dds.native_partial_build`
  289 s). That is the prediction plan's subject.
- **Not a faster read of a ready texture.** It is already within 20 % of
  the fastest a mounted file can be.

What is left, and what T0 has to measure before anything is built:

1. **Memory.** The worker's memory reached 3.58 GB in that session with up
   to 3,047 tiles held, of which X-Plane had at most 21 open at once. How
   much of that is texture bytes is not measured. Bytes in a file are held
   by the system's file cache: shared, given back under pressure, not
   AutoOrtho's.
2. **Disk writes.** The worker wrote 13.1 GB in those 26.6 minutes. It
   downloaded 125,223 chunks (about 1.1 GB at the chunk store's 9 KB
   average) and stored 116 complete textures (at most 5.2 GB). Level 0 is
   written twice today, once as row records and once in the complete file.
   The rest is not attributed.
3. **Reads of a texture that is still open as a live tile.** Every one is
   a Python call, also for bytes built seconds ago: 28,783 in that
   session. How many could have been answered from a file is not measured.
4. **One writer instead of nine.** Two defects of this month came from the
   spread: native builds stored 16 bytes short and never served
   (`fff86acd`), and levels completed by piecewise reads never stored
   (`782fad5f`, 2,227 levels in one replay pass).
5. **A simpler target for the prediction plan.** Its level builder (P3)
   and its texture table (P2) need exactly the file and the state this
   plan defines.

If T0 shows items 1 to 3 are small, the plan stops after T2 (one format,
one writer), which items 4 and 5 justify on their own.

## Terms

- **Texture, level, ready, stand-in**: as in the hybrid plan.
- **Row**: one row of 256 px chunks of a level. Level 0 of an 8,192 px
  texture has 32 rows of about 1 MB (BC1); level k has `max(1, 32 >> k)`.
- **Real**: built from the provider's imagery at that level's own zoom.
- **Substitute**: anything else in a row (imagery from a lower zoom, the
  missing colour).
- **Texture file**: the one cache file of a texture at one target zoom.
- **State block**: the part of the texture file that says what the file
  holds.
- **Writer**: the one module that changes texture files.

## Where AutoOrtho is now

### What a cache entry is

Per texture and target zoom, under
`dds_cache/<10° band>/<1° cell>/<maptype>/<row>_<col>_z<zoom>`:

| File | Holds | Written |
|---|---|---|
| `.dds` | the texture, sparse: unwritten levels cost no disk space | whole (temporary file, `fsync`, rename), or one level in place |
| `.ddm` | JSON: size, format, which levels are populated, a manifest per level-0 row with a SHA-256 | rewritten whole with `fsync` and a rename at every change |
| `.ddm.rows` | level-0 rows built so far, appended with a header and a SHA-256 | one `fsync` per row |
| `.ddm.lock` | a lock between processes | at each sidecar change |

The level-0 rows in `.ddm.rows` are not servable from disk: the entry is
kept out of `populated_mipmaps` until a live tile has every row and stores
the complete file.

### Who writes it

All in [dynamic_dds_cache.py](../../autoortho/aopipeline/dynamic_dds_cache.py):
`store` (a complete texture from memory), `store_incremental` (levels 1 and
coarser), `store_from_file` (a file the native builder staged elsewhere,
linked in and finished to 13 levels), `append_partial_row`, `_do_patch`
(healing), `upgrade_zl`, `downgrade_zl`, `_promote_uncompressed`,
`migrate_uncompressed`. Each has its own rules for the sidecar.

### How a texture built at read time reaches the cache

1. Chunks are decoded and compressed into `bytes`.
2. They are written into the tile's buffers
   ([pydds.py](../../autoortho/pydds.py)): `SparseMipmapBuffer` joins
   neighbouring segments by concatenation; `DenseMipmapBuffer.write_at`
   copies the whole level for every write.
3. Each real level-0 row is queued, hashed, appended to `.ddm.rows` and
   synced; the `.ddm` is rewritten and synced.
4. When the last row lands, the whole texture is read out of the buffers
   (44.7 MB at 8,192 px), checked against every row's SHA-256 again,
   written to a temporary file, synced and renamed; the `.ddm` is written
   again and `.ddm.rows` deleted.
5. The tile keeps its buffers until the cleaner drops it.
6. X-Plane's next open is served from the file, in C.

Until step 4 is done, and for as long as X-Plane keeps that open, every
read goes through the tile in Python.

### Measured

| Fact | Value | Source |
|---|---|---|
| Worker memory, tiles held, tiles open | 3.58 GB, up to 3,047, at most 21 | session 2026-11-25 17:07 |
| Written by the worker | 13.1 GB in 26.6 min | same |
| Complete stores | 116, 46 ms each | same |
| Live reads | 28,783, 1,197 s | same |
| Reads in all, imagery on disk but no textures | 147 s, 156 CPU s | replay of flight 3, pass "warm 1" |
| The same with the route in the cache | 6.8 s, 37 CPU s | pass "warm 2" |

That session ran before the ready-share fixes: the cache evicted
constantly and the worker had no aircraft position. Its numbers show the
size of the question, not the answer.

### Not measured

- How much of the worker's memory is texture bytes in tile buffers.
- Bytes written by kind (complete stores, row records, levels, sidecars,
  the chunk store, logs).
- What `store_incremental` and the row records cost. Found on the way:
  the profile stage `cache.dds_store_incremental` is attached to
  `_store_coarser_levels`, which never runs with default settings, so
  `store_incremental` itself is not in any report.
- How many live reads ask for bytes that were already built.

## What OrthoStudio does for the same things

From its sources (`live/texture.py`, `live/filesystem.py`):

- One sparse DDS per texture in the scenery pack, holding the levels from
  the one built down; finer levels are the neutral texture's, shared on
  disk.
- A build writes a temporary file and renames it over the old one
  (`write_sparse`). On a disk that clones files (APFS) the temporary file
  starts as a clone and only the new levels are written; on NTFS and ext4
  every level the file holds is written again each time it gets sharper.
- No state beside the file: the level a file is built to is kept in
  Live's own record of textures.
- It cannot replace a file X-Plane holds open on Windows, and cannot make
  X-Plane wait.

To take: one file in X-Plane's own format; sparse; what is built is what
is served. Not to take: rewrite and rename (AutoOrtho's file sits behind
the mount, so it can be changed in place while X-Plane reads it), and a
neutral colour for what is late.

## What we want

1. **One texture file is the only place a texture's bytes are kept.**
   Bytes at offset 0 onward are exactly the DDS X-Plane reads.
2. **Built in place.** A row is written into the file when it is built
   and is servable from that moment.
3. **One writer.** Every change to a texture file goes through one
   module with one set of rules.
4. **Any valid byte is served in C**, whether the texture is complete,
   partial, or being built right now.
5. **The wait stays AutoOrtho's.** A read of bytes that are not there
   goes to Python, which applies `texture_wait_policy` as today.
6. **Never the wrong bytes, never an I/O error to X-Plane.** As in the
   hybrid plan: on any doubt the read goes to Python.
7. **Existing caches keep working.** No user rebuilds tens of gigabytes.

Not goals:

- Removing the virtual disk, or reads that leave it (gate B of the hybrid
  plan stays closed).
- Changing what is built or when (the prediction plan).
- Storing stand-ins. A stand-in is made for one read and is not written.
- Moving the wait policy into C. Only if a later measurement asks for it
  (T6).

## Constraints

1. **A write error must be an error code, not a crash.** Writing through
   a memory mapping of a sparse file turns "disk full" into an access
   violation. Texture bytes are written with positional writes; only the
   state block, allocated when the file is created, is mapped.
2. **Windows does not update a file's time for mapped writes, and cannot
   delete a mapped file.** Nothing may identify a file's content by size
   and time (today `disk_texture`, `_direct_info` and `aofast_register`
   do); eviction must close the mapping first.
3. **NTFS allocates a sparse file in 64 KB pieces and reports its
   allocation late** (ready-share plan, K1). The cache's count is
   re-measured as it is today.
4. **Mapping offsets are aligned differently per system** (4 KB, 16 KB on
   Apple silicon, 64 KB on Windows). The writer hides it.
5. **macOS runs one worker per mount**, so two processes may open one
   texture file. One writes at a time; readers need no lock.
6. **Season colours are applied as bytes are served.** The file holds the
   photos as downloaded.
7. **X-Plane reads once.** Whatever a read was answered with stays on
   screen until X-Plane opens the texture again.
8. **A tile's buffers hold real bytes and substitutes alike today.** The
   file must hold only what its state block says.

## Design

### 1. The texture file

```
offset 0            128                                  size of the DDS
| DDS header | level 0 | level 1 | ... | 1x1 level | pad | state block |
```

The DDS part is byte for byte what `pydds.DDS` lays out (13 levels for
4,096 px). Unwritten ranges are holes. The state block follows, one
4 KB block:

| Field | Purpose |
|---|---|
| magic, version, checksum of the fixed fields | recognise the block; refuse what is not understood |
| tile row, column, map type, tile zoom, target zoom | the entry's identity, so a file names itself |
| width, height, format, compressor | what staleness checks today (`_is_stale`) |
| change counter | goes up at every change; replaces size and time as "has this file changed" |
| session mark: boot id, process id, clean flag | crash safety (part 6) |
| per level: a 64-bit set of valid rows | what may be served |
| per level-0 row: kind (absent, real, final substitute, substitute to heal), generation, checksum, one source byte per chunk | what the row manifests hold today, without the SHA-256 |
| per level: checksum, set when the level is complete | the crash check |

A "final substitute" is a row whose holes are chunks the provider has no
imagery for (hybrid plan, N4): building it again gives the same bytes.

The mount reports the DDS size and never serves the state block.

**State block at the end of the file, or a sidecar?** Recommended: at the
end. One file per texture (the cache is heading for tens of thousands of
entries, and each file costs a directory entry, an antivirus look and a
64 KB minimum when sparse), a file and its state cannot be separated, and
the DDS at offset 0 stays one any tool can open. The alternative is a
4 KB binary `.ddm` beside an untouched `.dds`: simpler mapping, and an
older AutoOrtho would overwrite what it cannot parse instead of leaving
files it does not see. T1 decides, on the three points under "Open
questions".

### 2. Rules for writers and readers

- **Write, then mark.** Bytes are written to the file, then the row's bit
  is set with one atomic operation on the mapped block. A reader that
  sees the bit sees the bytes.
- **Readers take no lock.** Read the bit; if set, read the bytes.
- **Replacing a row** (a substitute healed, a chunk patched): the row's
  generation is made odd, the bytes written, the generation made even. A
  reader that finds it odd, or changed across its read, reads again.
- **Removing** (eviction of level 0, a failed check): clear the bits,
  wait for the readers that hold the file, then give the range back to
  the file system.
- **One writing process at a time** per file: a byte-range lock on the
  state block, taken by the writer only.

### 3. One writer

`aotex`, in C beside `aofast` and `aodds` in the aopipeline library, with
a thin Python wrapper. It owns the format and nothing else:

```
create(path, identity, layout) / open(path) -> handle
write_rows(handle, level, first_row, bytes, kind, sources)
write_level(handle, level, bytes)
state(handle) -> levels, rows, kinds, change counter
read(handle, offset, length) -> bytes, or "not valid"
drop(handle, level)            give a level's space back
seed_from(handle, other, shift)   levels of another zoom's file
check(handle) -> rows and levels whose checksum fails
close(handle)
```

`DynamicDDSCache` keeps its public methods and calls these underneath, so
nothing outside the cache changes when the storage does. That is what lets
T2 land before or after the prediction plan's level builder.

### 4. Serving

`aofast` holds a pointer to the state block instead of the copy of
`verified` and `finest_level` it is given at open today.

- Every row a read touches is valid: answer from the file (season table
  as today).
- The read only touches missing bytes in passing (the header piece, the
  tail of the level before the wanted one): stand-in blocks, as today.
- The read wants bytes that are not valid: hand it to Python. Python
  applies the wait policy, raises the build's priority, and answers from
  the file when the rows appear, or with a stand-in when the policy says
  so. The handle stays native: the next read of that open is tried in C
  again.

An open no longer changes sides. Today a texture is served either from
its file or from a live tile for the whole open, a texture open as a live
tile refuses the file (`dds_direct_skip_live_tile`), and a file read that
needs a finer level moves the open to a tile
(`_switch_direct_to_live`). With one file there is one way.

### 5. Building into the file

- The native builders already write into a buffer the caller gives
  (`aodds_build_partial_mipmap`, `aodds_build_single_mipmap`): the output
  goes to a pooled buffer, then one positional write. The background
  builder writes into the final file: no staging path, no link, no
  finishing of short files.
- For live tiles, a third `MipmapBuffer` beside the dense and sparse
  ones: `FileMipmapBuffer`. Real rows go to the file through the writer.
  Substitutes stay in a small overlay in memory that a read uses only
  where the file has nothing. `coverage()` and `gaps()` answer from the
  state block. The tile's code keeps its shape.
- `_queue_partial_rows`, `_maybe_persist_complete_dds` and
  `_try_incremental_dds_store` have nothing left to do: a row is
  persisted by being built.
- A tile X-Plane has closed holds no texture bytes and is dropped at
  once. The tile memory limit then counts decode buffers and chunks only.

Constraint 8 is the hard part here. Every write into a tile's buffer has
to say whether it is real, and the paths that fill levels with coarser
imagery and mark them done (`_green_mipmaps`, the far-read fallbacks,
sealing) must be found and sent to the overlay. T4 starts with that
inventory.

### 6. Crash safety without a sync per row

Today's order is: sync the data, then publish it in a synced sidecar. Per
8,192 px texture that is about 66 syncs. Instead:

- Opening a file for writing sets its session mark (boot id, process id,
  not clean). Closing it cleanly clears the flag.
- AutoOrtho killed or crashed: the system still holds every written page.
  The mark is found with the same boot id; nothing is lost.
- The system crashed or lost power: the mark has another boot id. Rows
  written in that session may be marked and empty. `check` verifies their
  checksums in the background before the entry is served natively; rows
  that fail are cleared and built again.
- A checksum is CRC32C, computed when the row is written. No SHA-256, and
  no check on the read path.

### 7. Eviction and the budget

- The count stays the one the ready-share plan made true (allocated
  bytes, small entries last, re-measured after writes).
- New: an entry can shrink. Dropping level 0 of a far texture frees
  almost all of its space and keeps the levels X-Plane reads from a
  distance. This is item 9 of the prediction plan, and `drop` is its
  mechanism.
- Pins stay as they are: a file held by a reader is not evicted.

### 8. The texture table

Specified once, in the prediction plan (its design part 1, "The texture
table"), which lists every use and column. This plan adds no table of its
own. What it brings to that one: `ready_level` and `complete` are read
from the state block, the writer reports every change, and `drop` lets
eviction give back level 0 while a row stays.

### 9. Old caches

- A version-5 entry (`.dds` and JSON `.ddm`) is converted the first time
  it is opened: the state block is written from the JSON, the JSON is
  deleted. No texture bytes are rewritten.
- `.ddm.rows` of an unfinished level 0: the rows are written into the
  file in place, then the records deleted.
- zstd-compressed entries: decompressed on first use, as
  `_promote_uncompressed` does now. `dds_compression` is already ignored
  while textures are served from disk; it is retired with T7.
- Going back to an older AutoOrtho: its scan lists `.ddm` files, so it
  does not see converted entries. They stay on disk uncounted until the
  cache is cleared. The release note says so; "Clean cache" removes both
  kinds.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Real files in the scenery pack, no virtual disk (OrthoStudio) | Cannot wait for full quality, and a wrong prediction stays on screen. Decided in the hybrid plan. |
| Leave the mount for ready files (links, passthrough, projected files) | Gate B of the hybrid plan: about 3 s of loader time per flight to gain, and seasons, the paging model's samples and the wait to give up. This plan keeps the DDS at offset 0 clean, so the door is not closed. |
| Map the whole file and compress straight into it | Constraint 1: a full disk becomes a crash. One copy of a row costs about 0.1 ms. |
| Keep the JSON sidecar, only add in-place rows | Keeps the rewrite and sync at every change, and gives C nothing it can read while a build runs. |
| One database for all textures (chunks are in SQLite already) | A texture read would be a query, not a file read, and the DDS would no longer be a file X-Plane's format describes. |
| Rewrite the builder or the mount in another language | The hot paths are C already. What is left in Python is deciding, which is where the releases change. |
| Do nothing | Possible. T0 decides how much of this is worth building. |

## Implementation plan

Sizes as in the prediction plan (S under 200 lines, M under 600, L more).

| # | Stage | What it buys | Size | Risk | Depends on |
|---|---|---|---|---|---|
| T0 | Measure memory, writes and live reads by kind (done as part of P0 of the prediction plan) | the gates below | S | low | the ready-share flights flown |
| T1 | The state block and the writer, not wired in | the format, tested alone | M | low | T0 |
| T2 | The cache stores through the writer | one writer, one file, level 0 written once, rows servable | L | medium | T1 |
| T3 | `aofast` reads the live state | valid bytes in C during a build; an open has one way | M | medium | T2, native reads on by default (K5) |
| T4 | Tiles and the background builder build into the file | memory; no persistence step | L | high | T3, gate M |
| T5 | The texture table, shared | cheap open, the planner's `ready_level`, level-0 eviction | M | medium | T2; with P2 |
| T6 | Wait or open in C | only what a measurement asks for | M | medium | T3, its own gate |
| T7 | Retire the old writers, sidecars and settings | less code | S | low | T4, one release later |

### T0. Measure

Since 2026-11-29 this is not a stage of its own. Its measurements (bytes
written by kind, texture bytes in tile buffers, live reads split by
whether their bytes were already built, the store paths timed, the time
from "row built" to "servable") are listed and done in the prediction
plan, under "P0 in detail": the same replay and the same scorecard, one
"done when". No behaviour changes; counters and gauges only. Counting
writes where each is decided follows OrthoStudio's `writes.py`.

*2026-12-02:* the counters exist (STATS lines, per worker):
`cache_write_bytes_<kind>` and `cache_writes_<kind>` for `complete`,
`staging`, `level`, `rows`, `sidecar`, `promote`, `recompress` and `heal`,
plus `cache_write_bytes_chunks` and `cache_fsyncs`;
`tile_buffer_bytes_open` and `tile_buffer_bytes_closed` (also profile
gauges); `live_reads_header`, `live_reads_built` and `live_reads_waited`,
each with `live_read_us_<kind>_total`; the profile stages
`cache.dds_store_incremental` (moved to `store_incremental`),
`cache.dds_store_coarser`, `cache.dds_store_from_file` and
`cache.dds_store_row`; and `row_servable_ms_total`, `row_servable_count`
and `row_servable_over_1s`. `tools/bench/scorecard.py --log` reads the
gates below from them. They are still to be read on a replay or flight.

What stays here is what those numbers decide.

**Gates**, in absolute terms (the hybrid plan's lesson: a share of a
small number opens nothing useful):

- **W (build T1 and T2):** texture bytes written are more than 1.5 times
  the texture bytes kept, or more than 2 GB an hour above them. *Changed
  2026-12-01:* it no longer opens just because the prediction plan's
  level builder (P3) will be built. P3 is built whatever Gate 0 says, so
  that clause opened W every time and made T0's measurement decide
  nothing. Instead, if W is closed on today's flights, P3 is built on
  today's storage with its writes counted (bytes, sidecar rewrites and
  `fsync`s per level it stores), and W is read again on P3's first
  flights with the same thresholds. T1 and T2 follow only if it opens
  then.
- **R (build T3):** reads of bytes already built cost X-Plane more than
  30 s per 25 minutes of flight through Python.
- **M (build T4):** texture bytes in tile buffers are above 500 MB in
  steady flight, or above a quarter of the worker's memory.

**Done when** P0 is done and each gate is marked open or closed here,
with its numbers.

*Read 2026-12-04 on ref1* (the prediction plan's reference flight, cold,
131 minutes, and its two warm replays; `scorecard.py --log`, files in
`D:\ao-traces\ref1`). One route, so provisional: the rule asks for two.

| | Cold flight | Warm 1 | Warm 2 | Warm 3 | Gate |
|---|---|---|---|---|---|
| Texture written; kept | 23.2 GB; 16.7 GB | 3.7 GB; 17.1 GB | 2.1 GB; 17.2 GB | 0.07 GB; 17.2 GB | |
| Written above kept, per hour | 3.0 GB | none | none | none | **W open** (cold: above 2 GB an hour; 1.39 times what is kept) |
| Written by kind (cold) | rows 9.3 GB, whole textures 7.6 GB, levels 6.9 GB, sidecars 0.05 GB; 34,248 `fsync`s | | | | |
| Built reads through Python, per 25 minutes | 12.2 s | 4.3 s | 0.2 s | 0.0 s | **R closed** (30 s) |
| Tile buffers, median; share of the worker | 3.1 GB; 44 % | 1.2 GB; 46 % | 1.1 GB; 35 % | 0; 0 % | **M open** (500 MB, a quarter) |

Warm 3 is the replay of 2026-12-05, after the ready share plan's R17 fix:
no texture went to a live tile in flight. The warm passes before it wrote
3.3 and 2.0 GB of whole textures and held over 1 GB in tile buffers; on
warm 3 those were 0.04 GB and nothing, so both came from the live tiles
R17 opened. W and M open on the cold flight only, and both come down to
what a cold flight builds through tiles. By the roadmap's rule T1 and T2
come before P3. Nothing in this plan falls away on these numbers.

*Read 2026-12-06 on heli1* (the prediction plan's slow reference flight,
cold, a session of 74 minutes with 63 in the air and 96 km flown; code
`b189b34a`; `D:\ao-traces\heli1\scorecard.json`):

| | Cold flight | Gate |
|---|---|---|
| Texture written; kept | 2.98 GB; 2.63 GB | |
| Written above kept, per hour | 0.29 GB (1.13 times what is kept) | **W closed** |
| Written by kind | levels 1.27 GB, rows 1.11 GB, whole textures 0.67 GB, sidecars 0.007 GB; 5,982 `fsync`s | |
| Built reads through Python, per 25 minutes | 7.3 s (4,512 reads, 21.5 s) | **R closed** |
| Tile buffers, median; 90th percentile; share of the worker | 1.19 GB; 1.87 GB; 42 % | **M open** |
| Row built to servable | 1,249 rows, 20 ms at the mean, none over 1 s | |

Two routes are read now, as the rule asks. R is closed on both and M is
open on both, on cold flights. W disagrees: it opened on ref1, a jet
cruise that built 23 GB in two hours, and stayed closed on heli1, a slow
flight that builds little. So ref1's reading alone puts T1 and T2 before
P3; *decided 2026-12-06:* one route of two is not enough, P3 goes first on
today's storage and W is read again on its writes. Gate 0 passed the same day: the planner (P2,
P4) is not built, so T1 no longer runs beside P2, and what T3 and T4 wait
for is the prefetcher patches and P3 (roadmap steps 3a and 6).

### T1. The state block and the writer

`aopipeline/aotex.c` and `.h`, `AoTex.py`, added to the three Makefiles.
Nothing calls it yet.

**Tests.** A file written by `aotex` row by row equals, in its DDS part,
the file `store` writes from the same bytes. Sixteen readers against one
writer replacing rows: no reader returns a mix of two generations. A
write that fails (a full volume, simulated) returns an error and leaves
the bits unset. A file marked by another boot id with a damaged row:
`check` clears that row only. Sparse accounting on NTFS, ext4 and APFS.
Conversion of a version-5 entry, complete and partial. Built with
AddressSanitizer on Linux, and the readers-against-writer test also with
ThreadSanitizer: AddressSanitizer finds bad memory, not data races or
missing ordering, and the generation counter and the row bits are
exactly that kind of code (added 2026-12-01, from the outside review).
On Windows: eviction punching a hole (`FSCTL_SET_ZERO_DATA`) in a file
whose state block a reader has mapped, the reader then gets an error or
whole old bytes, never a mix (Constraint 2).

**Decides** the end-of-file block against the sidecar.

**Done when** the tests pass on Windows, the same tests run on Linux and
macOS (beta, decision of 2026-11-26: they run and are reported, and do
not hold the stage), and a converted copy of this PC's cache is
byte-equal in every DDS part.

### T2. The cache stores through the writer

`DynamicDDSCache` keeps its public methods; inside, the nine writers
become calls to `aotex`. `append_partial_row` writes the row into the
file. `store` of a complete texture writes only what the file lacks.
`open_direct` and `_direct_info` read the state block; "changed" is the
change counter. The start scan lists texture files. Tiles still build in
memory; `aofast` is still given a copy of the state at open.

**To check while implementing.** That the ready-share plan's counting
(`_record_store`, `remeasure_recent`, small entries evicted last) sees
every in-place growth. That K3 (`any_level`) and K4
(`partial_levels_kept`) behave the same. That a level-0 with some rows is
offered by `open_direct` only to a read that asks for those rows.

**Done when** the flight-3 replay's "warm 2" pass is no worse than on
2026-11-26 (95.8 % of textures from the file, reads p50 0.05 ms), texture
bytes written are at most 1.1 times the texture bytes kept, and every
read returns the bytes it returns today.

### T3. `aofast` reads the live state

Registration passes the mapped state block. The read path of part 4. The
texture tile and its file stop excluding each other: a tile, when one
exists, is the builder of the file.

**Tests.** The hybrid plan's byte-equality suite, plus: a texture read in
X-Plane's pattern while its rows are written in random order returns, for
every read answered in C, the bytes of the finished file. A row replaced
during a read. A level dropped while a handle is open.

**Done when** on the "warm 1" pass at least 90 % of the reads whose bytes
were built at the time are answered in C, with no native error.

### T4. Tiles build into the file

`FileMipmapBuffer`, behind `[pydds] build_in_place` for one release,
default off until a flight has run on it.

1. The inventory of constraint 8: every write into a tile buffer, marked
   real or substitute.
2. Level 0 first (it is nearly all the bytes), then the other levels.
3. The background builder finalizes into the texture file.
4. The persistence calls removed; closed tiles dropped at once; the
   memory limit and the live-admission weights recalculated.

**Done when** on the replay and on one flight the worker's memory in
steady flight is down by at least the texture bytes T0 measured in closed
tiles, CPU and read times are no worse, and byte equality holds.

### T5. The texture table

The table of the prediction plan's design part 1. If P2 is built first,
T5 is making that table the cache's own index and adding `drop` to
eviction (level 0 of far textures first). If T5 is first, it builds the
table as specified there and P2 starts from it.

### T6. Wait or open in C (gated)

Nothing is designed. Two candidates, each needing its own evidence from a
flight: a read that waits on a row's bit in C and is woken by the writer;
and the native open of the hybrid plan (S5), which with the texture table
is a lookup. The ready-share plan's K2 and K6 say today that neither is
needed.

### T7. Retire

The JSON writer, row records, staging paths, zstd storage and
`dds_compression`. The converter of part 9 stays one more release.

## How this fits the other two plans

| Their item | Effect of this plan |
|---|---|
| Ready share K1 (true sizes, eviction order) | Kept as is. T2 must feed the same count. |
| K3, K4 (partial entries on the loading screen, levels kept) | Same behaviour after T2. After T4, K4's store on the read path is gone: the level was built in the file. |
| K2, K6 (empty opens, native open) | Decided by the flights, not here. If either is built, it is built on T5's table. |
| K5 (native reads on by default) | Must be closed before T3. |
| The two pending flights | Flown on today's checkout. Nothing of this plan lands before them. |
| Prediction P0 (trace, simulator, scorecard) | T0 is part of it: one stage, listed under "P0 in detail" there. The gates stay here. |
| P2 (texture table) | The same table as T5, specified once in the prediction plan's design part 1. `ready_level` comes from the state block. |
| P3 (level builder) | Writes through the cache's public methods, so it works on either storage. Cheaper on T2. |
| P4 (planner on) | Changes the same parts of `getortho.py` as T4: one after the other, never together. |
| Design part 9 (eviction that knows the plan) | `drop` is how level 0 is evicted while coarse levels stay. |
| Risk "a level file written while X-Plane holds it open" | Covered by part 2's rules. |

## Order across the plans

Moved on 2026-11-29 to [roadmap.md](roadmap.md), the one place that holds
the order and the state of every open plan's stages. In short, for this
plan: T0 is measured with the prediction plan's P0; T1 runs beside P2; T2
comes before the level builder (P3) if gate W is open on today's flights,
otherwise P3 goes first on today's storage and W is read again on it; T3
before the planner is switched on (P4); T5 (which needs T2) with P5; T4
after P4, never together with it; T7 and T6 last. *2026-12-06:* Gate 0
passed and P2 and P4 are skipped: where this says P4, read the
prefetcher patches and P3 (roadmap steps 3a and 6), and T1 stands alone
in step 4.

## Risks

| Risk | What limits it |
|---|---|
| The gain is small | T0 and three gates in absolute terms; the plan can stop after T2. |
| A substitute ends up in the file as real | T4 starts with the inventory; the state records a kind per row; the byte-equality suite compares against today's files. |
| A defect in the writer damages many entries | One module, tested alone (T1) before anything calls it; checksums; a damaged row is rebuilt, not served. |
| The conversion breaks a user's cache | It rewrites no texture bytes, runs per entry at first open, and is tested on a copy of a real cache. |
| Downgrade leaves files the old version does not count | Release note; "Clean cache" handles both layouts. |
| Two plans changing `getortho.py` at once | The order above: P4 and T4 never overlap. |
| macOS, several workers on one file | One writer at a time by lock; macOS is beta for these plans. |
| A full disk in the middle of a row | Positional writes return the error; the bit is never set; the read is answered by Python as a build failure is today. |

## Definition of done

1. One file per texture in the cache; no JSON sidecar, row records or
   staging files are written.
2. Texture bytes written are at most 1.1 times the texture bytes kept.
3. Every read whose bytes are valid at the time is answered in C,
   whether or not the texture is being built (at least 90 % on the
   building replay pass).
4. A tile X-Plane has closed holds no texture bytes. The worker's memory
   in steady flight is down by what T0 measured there.
5. No read returns bytes that differ from today's.
6. Existing caches are served without a rebuild.
7. With `build_in_place` off, behaviour is as after T3.
8. The gates and their numbers are recorded here.

## Open questions

1. End-of-file block or sidecar (T1): the cost of a second file per entry
   at 50,000 entries (scan, antivirus), the mapping code on the three
   systems, and what an older AutoOrtho does with each.
2. Does anything read cache `.dds` files besides AutoOrtho (a user's
   viewer, a backup tool), and does a block after the DDS disturb it?
3. How many of a session's 3,000 held tiles hold texture bytes, and for
   how long after X-Plane closed them (T0).
4. Should a level-0 with only some real rows be offered at open, or only
   once complete? Today it never is.
5. Is CRC32C enough for the crash check, or should a full check of a
   cache be offered as a tool?
