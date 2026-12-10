# Prediction plan: every texture ready before X-Plane asks

Status: proposal (2026-11-24). P0's tools exist since 2026-12-02 (trace
fields, scorecard, simulator, the in-place plan's counters). The reference
flight ref1 was flown on 2026-12-04 and replayed warm three times: ready
in flight 10 % cold, 100 % warm on the third replay (2026-12-05, after the
ready share plan's R17 fix). Gate 0 passes on ref1 (2026-12-05: the
patched prefetcher 97.6 % in flight at this PC's line) as on flight A,
and on the slow flight heli1 (2026-12-06: 99 %), which makes it final:
the prefetcher is patched, and P2 and P4 are skipped. P1 and PF were built
the same day (see "P1 and PF status"): the simulator with the code's own rule
and constants keeps Gate 0's numbers. Replayed cold the same day: ref1
passes PF's exit; heli1 was over the limit as written, and PF's exit is
taken as met, its `done` misses going to P3's (decided 2026-12-06).
Flown 2026-12-07 over new ground with the same numbers ("PF flown").
B0's rounds 1 and 2 ran 2026-12-05, and B1's runs again at the packaged
wait policy 2026-12-07 (the performance plan, section 0).
See "P0 status" under "P0 in detail".
Related: [hybrid-read-path-plan.md](hybrid-read-path-plan.md) (how cheap a ready
texture is to serve), [governor-behind-detection-plan.md](governor-behind-detection-plan.md)
(the miss causes the governor reads today), [performance-gap-plan.md](performance-gap-plan.md),
[ready-share-plan.md](ready-share-plan.md) (2026-11-25: the cache could not hold a route and most
opens read nothing; do its K1 before P0, and F11 and F12 below are its K4 and K3),
[in-place-texture-plan.md](in-place-texture-plan.md) (2026-11-26: how a texture is stored;
see "With the in-place texture plan" below).

The hybrid read-path plan makes a ready texture cost almost nothing to serve.
This plan decides how many textures are ready. If prediction is wrong, the fast
path has nothing to serve and X-Plane waits for a build, so this plan matters
more than the other.

---

## The idea in short

X-Plane does not ask for textures at random. It asks for one detail level of
each texture when the aircraft comes within a fixed distance of it, and for the
next sharper level at the next, shorter distance. Given the list of textures
X-Plane has loaded and where the aircraft will be in the next minute or two,
its requests can be listed in advance, each with the moment it will arrive.

AutoOrtho does not use this today. It samples points on a straight line ahead
of the aircraft and queues the texture under each point at full detail. It
fetches the rest once, at whatever level looked right when X-Plane loaded the
area, and never revisits them. The result on your flights: about half of the
near reads are blurry, and very few opens find a finished file.

The plan replaces that with one planner:

1. Keep a table of every texture X-Plane has loaded, with the level that is
   ready on disk and the level X-Plane last read.
2. Every second, work out the next level X-Plane will read of each texture
   and when (the deadline), from the aircraft's position, track, turn rate and
   climb rate.
3. Build exactly that level as a finished file, earliest deadline first,
   early enough that it is done before the deadline.
4. Measure how long building takes and how often the plan was wrong or
   wasteful, and let the governor set the few numbers that remain.

A texture the plan misses is still built on demand at full quality, as today.
The pull path stays as the safety net. That is the advantage over OrthoStudio,
which shows a neutral colour when its prediction is late.

### With the in-place texture plan (added 2026-11-26)

[in-place-texture-plan.md](in-place-texture-plan.md) proposes one file per
texture, built in place, with one writer (its stages T0 to T7). It changes how
a level is stored, not what this plan builds or when. Four places meet:

| Here | There | What follows |
|---|---|---|
| P0 (trace, simulator, scorecard) | T0 (memory, writes and live reads by kind) | One stage since 2026-11-29: "P0 in detail" below holds both lists and the one "done when". |
| The texture table (design part 1, P2) | The texture table (its part 8, T5) | One structure, specified in design part 1 here. `ready_level` is read from the file's state block. Whichever stage comes first builds it for both. |
| The level builder (design part 5, P3) | The writer and the cache on it (T1, T2) | P3 calls the cache's public methods (`store_incremental` today), which T2 keeps, so P3 works on either storage. It is cheaper on T2: the planner multiplies level writes, and today each one rewrites and syncs a JSON sidecar. |
| Eviction that knows the plan (design part 9) | `drop` (its part 7) | Level 0 of a far texture is given back to the disk while its coarse levels stay. |

P4 and its stage T4 change the same parts of `getortho.py` and are never done
at the same time. The order of all stages of the open plans, and their state,
is in [roadmap.md](roadmap.md).

---

## Terms

- **Texture**: one `.dds` file X-Plane reads, 4096 px or 8192 px wide.
- **Level**: one mipmap of a texture. Level 0 is full size, each next level is
  half the width. A 4096 px texture needs 256 imagery chunks for level 0, then
  64, 16, 4 and 1 for levels 1 to 4.
- **Load level**: the coarse level X-Plane reads of every texture when it
  loads an area (level 4).
- **Ring**: the distance from the aircraft within which X-Plane reads a given
  level. One ring per level.
- **Deadline**: the moment a texture will cross its next ring, so the moment
  X-Plane will read its next level.
- **Lead**: how long before the deadline the plan wants the level finished.
- **Slack**: deadline minus the expected finish time. Negative slack means the
  level will be late.
- **Ready**: the level is in the DDS cache as a file `open` can serve directly,
  with no build.
- **Ready share**: the share of X-Plane's opens that found the wanted level
  ready. The number this plan exists to raise.
- **Waste**: levels built that X-Plane never read.

---

## What your flights show

Source: the governor's samples (`~/.autoortho-data/governor/samples-*.jsonl`),
the session reports and the `STATS` lines of the flights of 17 to 22 November.

### Blurry near reads, by what prefetch had done for the texture

"Near" is a read that wants level 0 or 1. "Sharp" is the share answered with
real imagery at that level, in flight (starts excluded).

| Flight | In flight | Sharp | Blurry reads | never predicted | coarse | late | ready yet blurry |
|---|---|---|---|---|---|---|---|
| 17 Nov 22:25 | 21 min | 48 % | 243 | 2 | 192 | 40 | 9 |
| 17 Nov 23:03 | 14 min | 68 % | 80 | 1 | 64 | 14 | 1 |
| 17 Nov 23:22 | 12 min | 71 % | 44 | 0 | 29 | 12 | 3 |
| 19 Nov 22:10 | 17 min | 65 % | 115 | 0 | 103 | 12 | 0 |
| 20 Nov 15:48 | 17 min | 62 % | 173 | 3 | 120 | 43 | 7 |
| 21 Nov 21:20 | 121 min | 51 % | 377 | 71 | 208 | 52 | 46 |
| 22 Nov 13:14 | 136 min | 56 % | 1,286 | 19 | 853 | 316 | 98 |

"Coarse" means prefetch had fetched the texture, but only at a coarser level
than X-Plane then asked for. It is the largest cause in every flight, 55 to
90 % of the misses. "Never predicted" is nearly absent: prefetch knows which
textures exist. It asks for too little of them, or too late.

### The flight of 22 November in detail

165 minutes, 748 nm, maximum zoom 17 (18 near airports), Bing imagery.

| | Measured |
|---|---|
| Texture reads by X-Plane | 67,086, taking 4,757 s in total (71 ms each on average) |
| Reads over 100 ms / over 1 s | 10.9 % / 0.7 % |
| Read calls that start in level 0 / in levels 1 to 5 | 9,052 / 46,316 (16 % / 84 %) |
| Opens served from a finished file | 488 of 96,632 |
| Full-detail textures prefetch chose | 2,671 |
| of which finished | 1,280 |
| of which dropped as no longer on the path | 1,145 |
| of which X-Plane opened first | 238, when prefetch still expected them 30 to 210 s later |
| Prefetch passes deferred because X-Plane was reading | 4,112 |
| Prefetch passes refused for lack of a free slot | 47,393 |
| "Ready ahead" distance published for Home | 2 km |
| Downloaded | 3.8 GB, 3.1 Mbit/s on average; the line measured 36 Mbit/s |
| Governor | pushed "prefetch lead time" to its maximum (180 s), then reported "the limit is how much detail prefetch asks for" |

The 4,757 s are thread time: X-Plane reads with 17 or more threads, so this is
not 79 minutes of frozen screen. It is the time its loader threads spent
waiting on AutoOrtho. The flight of 21 November shows the same: 4,875 s over
152 minutes. With finished files the same reads cost a few seconds in total.

### The line was not the limit

Rough demand at 450 kt and low altitude, zoom 16, a texture 7.5 km wide
(an estimate from the rings, not a measurement):

| Level | Ring | Textures crossing it per hour | Chunks per hour |
|---|---|---|---|
| 0 | 13.6 km | 400 | 104,000 (four times that at zoom 17) |
| 1 | 23.7 km | 700 | 45,000 |
| 2 | 42.9 km | 1,300 | 20,000 |
| 3 | 81.4 km | 2,400 | 10,000 |
| 4 (load) | every texture loaded | 5,000 | 5,000 |

That is about 1.5 Mbit/s for level 0 at zoom 16, 6 Mbit/s at zoom 17, and about
1 Mbit/s for all the other levels together. Your line carries 36. At cruise
altitude the rings reach less ground and demand drops further. The misses on
these flights are a prediction and scheduling problem, not a capacity problem.

Two more things follow from the table:

- Making every coarse level ready costs less than level 0 alone, yet levels 1
  to 5 are 84 % of X-Plane's reads.
- AutoOrtho's whole "predictive DDS" machinery aims at level 0.

### Limits of these numbers

- The flights ran before two fixes of 22 November: background builds are saved
  to the DDS cache again (`4cbe69ea`), and far textures can be served from a
  partly filled cache file (`3d91866d`). No flight has been flown since. The
  ready share of the current code is unknown and is the first thing to measure.
- Opens include ones X-Plane makes without reading a level, so "488 of 96,632"
  understates the share. The performance plan counted 476 of 4,330 opens that
  asked for a level in the first 73 minutes of the same session (11 %). Either
  way most opens were built on demand.
- "Sharp" understates level 0 slightly: level 0 counts as real only once every
  row is exact.
- One PC, one line, one provider.

### What was not checked

The findings below show the current prefetch logic is not optimal. They do not
show how far it is from optimal, or what the cheapest fix is.

- No experiment was run. The findings come from reading the code and from
  counters of past flights. No test lists which textures prefetch queued
  against which X-Plane read.
- Not read in depth: the coordinator's admission, priority and retry rules
  (`prefetch.py`), the background builder, the live-pressure controller and
  the SimBrief route path. The route path does collect textures within the
  radius, so F1 applies to flights without a route, as all of yours were.
- The alternative of patching the current prefetcher (F1, F2, F4, F8) and
  keeping its structure was not tested against the planner. Stage P0 does
  that, and Gate 0 stops the refactor if the patches are enough.

---

## Why prediction falls short today

Each finding names the code. None needs a new measurement to be believed,
except F7.

**F1. The "corridor" is a line of points.** `_do_velocity_prefetch_cycle`
(getortho.py) walks points along the heading and calls
`get_all_tiles_for_position(lat, lon)`, which returns the textures under that
one point. `prefetch_radius_nm` is used only as the spacing between points
(half the radius, at most 15 nm) and in the fallback without a terrain index.
With the default radius of 40 nm the points are 28 km apart: about one texture
in four on the centre line is queued at full detail, and none beside it. Your
governor shrank the radius to its minimum of 10 nm, which made the points
denser.

**F2. Textures beside the track are fetched once and never upgraded.** The
`.ter` load-ahead and the DSF prefetch fetch each texture at the level the
paging model gives at that moment, when the area loads and the texture is far
away. Nothing looks at it again as the aircraft approaches. X-Plane then asks
for level 3, 2, 1 and 0 in turn, and each is built on demand. This is the
"coarse" column above.

**F3. A predicted coarse level is chunks, not a file.**
`_prefetch_tile(first_mip=k)` downloads the JPEG chunks of level k and
coarser. No DDS is built. A coarse level becomes a servable file only after a
read has built it live once (`store_incremental`). On a first pass over an
area, every level-1-to-4 read is a live build in Python, even when prediction
was right.

**F4. Urgency is measured to the wrong place.** A candidate's ETA is its
distance divided by speed: the time until the aircraft is over it. X-Plane
reads it one ring earlier, 14 to 80 km before. The 238 textures X-Plane opened
while prefetch still held them had ETAs of 30 to 210 s. The order of work is
off by one to three minutes.

**F5. Full-detail work is chosen too far ahead and thrown away.** Lookahead is
10 to 30 minutes. 43 % of the full-detail candidates went stale before they
were finished. OrthoStudio measured the same and settled on two minutes.

**F6. Prefetch stops when X-Plane reads.** Live pressure defers every
prefetch pass. But X-Plane reads because prefetch was late, so prefetch is
stopped exactly when it is behind, and the next wave of reads is live too.

**F7. The level rule may be one level off for 8192 px textures (to verify).**
`paging_model` measures distance in the texture's own pixels, so it expects an
8192 px texture's level 0 at half the distance of a 4096 px one. OrthoStudio
traced X-Plane and found it counts levels from the top of the file whatever
its size: an 8192 px file is read whole at the same ring as a 4096 px file.
If that holds here, every zoom-17 texture is predicted one level too coarse
until the in-flight fit corrects it, and the fit is thrown away at the end of
each session (`paging_k` is not saved).

**F8. The path is extrapolated from magnetic heading.** The dataref read is
`mag_psi`, averaged over 60 s. The ground track differs by the magnetic
variation (over 15 degrees in Alaska or Greenland) and by wind drift, and the
average lags a turn by half a minute. Vertical speed is not read at all.

**F9. Nothing runs below 50 kt.** `MIN_SPEED_MPS = 25`. A helicopter, a slow
climb or a taxi gets no velocity prefetch. *2026-12-06: on the patch list
(Gate 0 on heli1): the limit goes down to about 5 m/s, together with a lead
of at most about two minutes, because today's lead grows as the aircraft
slows.*

**F10. The governor steers levers that do not control the outcome.** Radius
is a spacing (F1). Lead time changes a level guess that is made once (F2). And
there is no measure of waste, so evidence only ever pushes one way and the
levers end at their limits: lead 180 s, chunks per cycle 704, radius 10.


**F11. A live build of a coarse level is often not kept either (found
2026-11-25, hybrid read path replays).** F3 assumes a level becomes a file
once a read has built it live. On a synthetic cruise (Faroes, 239 textures
read from level 1), the warm pass found the stored entries starting at
level 4, the ZL12 imagery the `.ter` load-ahead warms, not at the level 1
the cold pass had built: 106 of 239 opens were refused as "partial entry
too coarse" (`dds_direct_skip_partial_coarse`). The likely cause:
`Tile._try_incremental_dds_store` persists only levels whose whole buffer
was built and skips prepopulated tiles, while those level-1 reads were
answered by row-range builds (`native_partial_strict_build`, about 800 per
pass) that never complete a whole level. To confirm in P0; P3's level
builder makes it moot for predicted textures, and live row builds that do
complete a level should be kept too.

**F12. Partial entries are not served while X-Plane loads.** A partial
entry is served only at the level the paging model names, and on the
loading screen there is no camera: `open_direct` gets no level and refuses
every partial entry (61 of 239 opens in the same replay,
`dds_direct_skip_partial_no_level`). Those textures are built live although
their coarse levels are on disk. Once the start position is known (item 8,
open question 2), the level can come from the distance to it; until then,
serving the entry from its finest level and letting a finer read fall back
to a live tile costs one extra open in the worst case.

---

## How X-Plane asks for textures

This is the rule the plan rests on. It comes from OrthoStudio's probe flights
(`live/rings.py`, `live/streamer.py`), from AutoOrtho's own read pattern
(`read_pattern.py`, `load_ahead.py`) and from the flights above.

- When X-Plane loads an area (130 to 230 km ahead), it opens every `.ter`
  file of it, then 20 to 45 s later reads the load level of every texture.
- As the aircraft approaches, X-Plane opens a texture again for each sharper
  level, at that level's ring. It reads from the start of that level to the
  end of the file, once, and keeps the result.
- Measured rings for a zoom-16 texture: level 3 within 81 km, level 2 within
  43 km, level 1 within 24 km, level 0 within 14 km. A zoom-18 texture follows
  the same rule four times closer.
- Distance is from the aircraft, in three dimensions. Camera views do not
  matter. At cruise a texture straight below is already 10 to 12 km away.
  *2026-12-02:* the flights of 2026-12-01 say otherwise. At cruise the rings
  double from level to level when measured over the ground to the texture's
  near edge (ratios 1.96 to 1.99), and not in three dimensions to its centre
  (1.54 to 1.93). The scorecard picks whichever distance doubles best, and
  the simulator uses it (P0 status below).
- The rings scale with the screen: a wider image or a narrower field of view
  moves every ring out.

So for each texture the next read is known: one level sharper than the last
one X-Plane read, at the moment the texture crosses that level's ring. The
only uncertainty is where the aircraft will be, and only over the next minute
or two, because nothing needs to be finished earlier than that.

---

## What OrthoStudio does, and what to take from it

| OrthoStudio | Verdict | Why |
|---|---|---|
| A planner that compares, for every texture within 300 km, the level needed soon with the level built, every 2 s | **Take** | This is the missing piece (F1, F2). AutoOrtho has producers that each queue a texture once. |
| Builds exactly the level that will be read, as a finished file | **Take** | F3. AutoOrtho already has the file format for it (partly filled cache files, served directly). |
| Urgency = distance left to the ring | **Take**, as time | F4. In seconds it works at any speed. |
| Every texture in the loaded area has at least its load level | **Take** | Up to 22,000 of the read calls on 22 November start at that level. |
| Rings by level index, scaled by screen width and field of view | **Check, then take** | F7. AutoOrtho's one-constant model is close; the file-size rule differs. |
| Two minutes of path, not ten | **Take** as the starting point | F5. AutoOrtho derives the lead from measured build times instead of fixing it. |
| Distance from the aircraft in 3-D, climb and descent anticipated | **Take** | F8. Add true track and vertical speed. |
| The airport's whole block at full detail before the flight starts | **Take** | Departure and arrival are the worst phase here (44 % sharp). |
| Pause work ahead while X-Plane loads scenery or its worker threads are all busy | **Take** | Costs one dataref. AutoOrtho only watches frame time today. |
| No full detail above 18,500 ft, where the screen cannot show it | **Take as an option** | Half of OrthoStudio's downloads at cruise. A quality choice, so the user or the governor decides. |
| Scripted test flights and probes | **Take** | The plan needs traces to tune and to prove itself. |
| Fixed constants (2 min, 4 encoders, 11 % margin) tuned on one Mac | **Leave** | The governor and measured times replace them. |
| Neutral colour when late; a plugin to hold the loading screen | **Leave** | AutoOrtho's pull path already waits or serves a stand-in, on every platform, with no plugin. |
| Real files swapped by rename | **Leave** | Decided in the hybrid plan. |

AutoOrtho keeps three things OrthoStudio lacks: a miss is repaired on demand
at full quality, the ring model calibrates itself to each user's screen, and
the governor tunes the rest per PC and line.

---

## Design

*2026-12-06: Gate 0 passed, so the planner of parts 1, 3, 4 and 6 is not
built (stages P2 and P4 are skipped). Today's prefetcher is patched instead
(stage PF in the implementation plan). The ring model (part 2), the level
builder (5), the floor (7), start and arrival (8) and eviction (9) stand.
The design is kept as written: it is what Gate B falls back to if the
patches do not reach in flight what the simulator gives them.*

The parts below are pure Python on top of builders and caches that exist.
Nothing is specific to an operating system.

### 1. The texture table

One row per texture X-Plane may read.

- **Where rows come from.** The `.ter` files X-Plane opens (an exact list, the
  hook exists: `note_terrain_opened`), and the terrain index for the 1-degree
  squares within load distance, so rows exist before X-Plane opens them.
- **What a row holds.** Centre position, ground size, file width, target zoom;
  `ready_level`, the sharpest level servable from disk (kept current by the DDS
  cache's store and evict hooks); `held_level`, the level X-Plane last read
  (from the read hook, forgotten when the area unloads); `building_level`.
- **Size.** About 3,000 zoom-16 textures lie within 230 km, plus airports:
  under 10,000 rows held as flat arrays. One pass over them takes a few
  milliseconds, so the planner runs every second at well under 1 % of a core.
  The prefetch loop it replaces used a quarter of a core while parked.

`ready_level` in memory is also what the hybrid plan needs for a cheap `open`
(its step N3) and later for a native `open`. Build it once and use it for both.

**This part is the one specification of the table** (2026-11-29, see
[roadmap.md](roadmap.md)). The other plans point here and add no table of
their own. What their uses add to a row:

| Column | For | Kept current by |
|---|---|---|
| `complete` (every level valid at the target zoom) | the cheap open; a native open if a flight reopens it (ready-share K2, K6) | the cache, at store and evict |
| bytes on disk, last use, pins | the cache's count and eviction, level 0 of far textures first (design part 9; in-place plan T5) | the cache |

A row exists for every texture X-Plane may read (the planner's need) and for
every texture file in the cache (the cache's need); most rows are both. With
the in-place texture plan, `ready_level` and `complete` are read from the
texture file's state block. Whether the table is also saved to disk is decided
by the start scan's time at 50,000 entries (0.9 s for 20,000 today, from the
directory listing alone). Whichever stage is built first, P2 or T5, builds the
table for every use listed here. *2026-12-06: P2 is skipped (Gate 0). The
first piece is the native open's table of ready textures (roadmap step 1c);
the rest is T5's, if the in-place plan is built.*

### 2. The ring model

- Start from one rule: the ring of level n is twice the ring of level n-1, and
  all rings scale with screen width and field of view. This is what
  `paging_model` holds today as the constant k.
- Learn it per user. Every open gives a sample (level, distance, file width).
  The fit that exists is kept, with two changes: file width is handled as the
  trace says it must be (F7), and the result is saved between sessions, keyed
  by window width and field of view. A flight then starts from what the last
  one measured, not from a guess.
- Be generous when unsure. Until a fit exists, use the larger of the guess and
  the shipped default. Building a level slightly early costs a little;
  building it late costs a wait.
- A margin on top (start 1.12, governed) covers what the fit cannot.

### 3. Where the aircraft will be

Inputs, all from X-Plane's datarefs over UDP: position, true ground track
(`hpath`, or derived from successive positions when X-Plane reports none),
ground speed, height above ground, vertical speed, and the turn rate taken
from the track's change over the last five seconds.

- **Central path.** Hold the current turn rate for the lead time, then fly
  straight. With a SimBrief route loaded and the aircraft on it, follow the
  route's legs instead. Height along the path follows the vertical speed, so
  a descent brings the rings down to the ground ahead of time.
- **What the aircraft could do.** In t seconds it cannot move more than
  speed times t, whatever the pilot does. Every texture whose next ring lies
  within that distance is "reachable". Reachable textures off the central
  path get a later, lower-priority deadline. If capacity covers them all, no
  manoeuvre can make X-Plane wait. A governed number (`plan_turn_cover`)
  sets how much of this set is built at the finest levels.
- **Slow or stopped.** Below 10 m/s there is no path, only the rings around
  the aircraft. That covers taxi and hover (F9).

### 4. The plan

For each row, every second:

1. The level needed is the sharpest level whose ring the texture is inside at
   any point of the path within the lead.
2. If `ready_level` is already that sharp, nothing to do.
3. Otherwise a job: build to the needed level, with the deadline of the first
   missing level (the moment the path first enters its ring).

Jobs whose deadline lies beyond the lead are not started. A job that has
started is finished unless the texture is by then two rings away, so a small
change of heading does not throw work away (F5).

### 5. The level builder

Prediction must end in a file, not in chunks (F3).

- **Levels 1 and coarser.** Download the chunks of that level's zoom (64 or
  fewer), encode the level, derive the coarser levels from it by halving when
  they are missing, and write them into the texture's cache file in the format
  `store_incremental` already writes. The direct open then serves the
  texture from the levels it holds, with no build (since 2026-12-04 in
  flight too, ready share plan R17). Partly filled files and their direct reads exist
  since `3d91866d`; what is new is that a background job fills them, not only
  a live read.
- **Level 0.** The existing full-quality path stays: `PrefetchCoordinator`
  and `BackgroundDDSBuilder`, with exact-row manifests and the
  `prefetch_quality_mode` rules. The plan feeds it; the velocity samples no
  longer do.
- **Hand-over.** If X-Plane opens a texture whose level is still being built,
  the open takes over the chunks already fetched, as promotion does today.
- **Cost.** Levels 3 and 4 together are five chunks and a few milliseconds of
  encoding. Level 1 is 64 chunks.

### 6. Order of work, and what happens under load

Three classes:

| Class | What | Runs |
|---|---|---|
| Due | slack at or below zero, or X-Plane is waiting on it | always, at live priority |
| Planned | deadline within the lead | earliest deadline first |
| Ahead | load levels of the next squares, the route beyond the lead | spare capacity only |

- **When the work due exceeds what the line or the CPU delivers**, the plan
  trims by level, not by area: every texture gets its coarse levels on time
  before any gets its finest. Under the `quality` wait policy X-Plane then
  waits only for the finest levels. Under `smooth` it never waits and shows
  one level less. No lever is needed for this; it is the order of the queue.
- **A floor for planned work.** While X-Plane reads, the plan keeps a small
  share of the download slots and one builder (F6). The governor sets the
  share.
- **Yielding.** While X-Plane loads scenery (one more dataref,
  `async_scenery_load_in_progress`), while frames are slow, or while the RAM
  brake is on: "ahead" stops, "planned" slows, "due" continues.

### 7. The load-level floor

- When X-Plane opens a square's `.ter` files, build the load level of all its
  textures at once. X-Plane reads them 20 to 45 s later. A square has about
  170 textures at one chunk each.
- Better, build it before that. X-Plane loads squares as the aircraft crosses
  degree lines, so the next row or column is known from the path. The terrain
  index lists its textures.
- Keep these coarse levels on disk longest. A second flight anywhere you have
  flown starts with every load-level read ready.

These reads come in bursts of hundreds across all of X-Plane's loader threads,
which is where AutoOrtho's serialised read path hurts most.

### 8. Start, pre-flight and arrival

- **Start.** X-Plane's loading screen already waits on AutoOrtho's reads. The
  plan runs as soon as the position is known: from the first dataref, or
  before that from the SimBrief origin or the last session's final position,
  confirmed when the first `.ter` opens fall in the same square. It builds the
  rings around the start and the whole block of zoom-18 textures of the
  airport at full detail.
- **Pre-flight.** With a SimBrief plan loaded and X-Plane not yet flying,
  AutoOrtho can prepare the origin block, the destination block and the load
  level along the route. Bounded by the disk budget and a polite download
  rate, with a setting to turn it off.
- **Arrival.** From the top of descent the destination's block is planned
  work, not spare-capacity work.

### 9. Eviction that knows the plan

The cache never evicts a level the plan lists within its horizon. It evicts
what lies behind the aircraft first and the coarse base levels last.

### 10. What is retired

The velocity point sampling, the `paging_split` warm-up, and the one-shot
level choices of DSF prefetch and `.ter` load-ahead. Their hooks stay as
sources of table rows. `SpatialPrefetcher` shrinks to the SimBrief route
provider. `PrefetchCoordinator` stays as the executor for level 0.

---

## The governor

You asked that the new settings work with the governor so each PC finds its
own best values. Three rules make that possible.

1. **Everything is in seconds or ratios.** No distances, no chunk counts. The
   same value means the same thing at 100 kt and at 500 kt, on 10 Mbit/s and
   on 1 Gbit/s.
2. **What can be measured is not tuned.** The lead is computed from how long
   this PC and line take to make a level ready. A slow line gets a longer lead
   by itself. The governor only trims a factor on top.
3. **Every lever has evidence in both directions.** Misses push a lever up,
   waste pushes it down. Today there is no waste signal, so levers ratchet to
   their limits (F10).

### New signals (in `governor.Sample`)

| Signal | Meaning |
|---|---|
| `ready_opens`, `built_opens` | opens served from a finished file / built on demand, by level class (0, 1 to 2, 3 and coarser) |
| `plan_slack_p10_s` | slack of the tightest tenth of planned jobs; negative means behind |
| `time_to_ready_p95_s` | measured time from job start to ready file, by level class |
| `plan_built_bytes`, `plan_unread_bytes` | what the plan built / what X-Plane never read before the texture fell behind |
| miss counters (below) | why an open was not ready |

### Miss causes

They replace `never_*`, `coarse` and `late` in `prefetch_ledger`. Each has one
cause and one owner.

| Cause | Meaning | Move |
|---|---|---|
| `ring` | the plan's level for the texture was coarser than X-Plane read | ring margin up; refit the model |
| `turn` | outside the central path because the aircraft manoeuvred | turn cover up |
| `late_lead` | planned and started, but started too close to the deadline | lead factor up |
| `late_capacity` | planned in time, then waited in the queue | the existing network and compute states; plan share up if it was starved by live reads |
| `paused` | the plan was paused (RAM, gate, yielding) | none; a notice names the pause |
| `evicted` | ready, then evicted | the existing memory rule |
| `not_served` | ready on disk, yet the open built live | none; a defect counter |
| `unknown` | the texture was not in the table | none; a defect counter |

Reads while a flight starts are excluded, as today.

### Levers

| Setting (`[streaming]`) | Meaning | Range | Start | Up on | Down on |
|---|---|---|---|---|---|
| `plan_lead_factor` | lead = factor x `time_to_ready_p95_s` + one planner period | 1.2 to 4 | 2 | `late_lead` | waste |
| `plan_ring_margin` | rings widened by this | 1.00 to 1.40 | 1.12 | `ring` | waste |
| `plan_turn_cover` | share of the reachable set built at the finest levels | 0 to 1 | 0.5 | `turn` | waste |
| `plan_share` | least share of download slots the plan keeps while X-Plane reads | 0.1 to 0.5 | 0.25 | `late_capacity` during live reads | near reads waiting longer |
| `plan_horizon_min` | how far along the path or route spare capacity is spent | 2 to 30 min | from the tuning plan | headroom | any pressure state |

Parallel downloads, builders and the memory levers stay as they are.

### Rules

- The plan states run only when the ready share is below target and no
  resource state (memory, network, compute, frame time) explains it, as the
  miss states do today.
- One lever, one step, keep or revert, as today. The judged metric is the
  ready share, and for downward moves the waste share.
- With the ready share at target and waste above 25 %, the governor eases the
  lever with the most unread bytes behind it. This is today's "headroom"
  easing, given a direction.
- When the line or CPU is the limit, no plan lever moves. The queue already
  trims by level (design part 6), and the governor reports what limits it,
  as it does now.
- Start values come from the tuning plan (line speed, cores, target zoom) and
  from the learned profile of earlier flights. The ring model is saved per
  screen.

### Retired settings

`prefetch_lookahead`, `prefetch_radius_nm`, `paging_lead_seconds` and
`prefetch_max_chunks` stop being governed. They are read for one more release:
a pinned lookahead maps to `plan_horizon_min`; the others are ignored with a
line in the log. `prefetch_enabled` and `predictive_dds_enabled` keep working
as the off switches.

---

## Proving it without flying every time

- **Trace.** Extend the opt-in read trace (`AO_READ_TRACE`) with, per open:
  time, texture, level wanted, how it was served (ready, partly ready, built),
  the wait, and the aircraft's position, track, speed and height. Add the
  aircraft's state once a second.
- **Simulator.** `tools/bench/predict_sim.py` replays a trace through a
  planner and a capacity model (downloads per second, builds per second) and
  prints the ready share by level, the lead each open would have needed, and
  the waste. Old and new planner run on the same traces. No network, no
  X-Plane, seconds per run.
- **Matrix.** The simulator runs each trace across line speeds (5, 20,
  100 Mbit/s), core counts (4, 8, 16) and zooms (16, 17, 18), with the
  governor in the loop. This is the check that the levers settle for every
  kind of user and not only on this PC.
- **Scorecard.** The flight report gains ready share by level and phase, miss
  causes, waste share and the measured rings.
- **Reference flights.** Three scripted flights (a jet leg with a turn, a low
  GA circuit, a helicopter hop), flown cold and warm. OrthoStudio's test pilot
  can fly them; its AutoOrtho runner is Mac-only today.
  *Decided 2026-12-02:* the jet leg and the circuit are one flight: take-off
  from an airport with zoom-18 textures in an area the cache does not hold,
  a climb, at least 20 minutes of cruise with a 45 to 90 degree turn, a
  descent to 450 to 900 m above the ground 40 to 50 km out, 10 to 15 minutes
  low, a full circuit and a landing at another airport with zoom-18
  textures. The scorecard and the simulator split it by segment
  (`scorecard.Segments`). Its warm pass is a replay of its trace against the
  cache it filled, not a second flight. The helicopter hop comes last.
  *Flown 2026-12-06* as heli1, with an ultralight in place of the
  helicopter: what the hop is for is flight below 25 m/s (F9), and a slow
  aeroplane gives it ("Gate 0 on heli1").

---

## Implementation plan

Each stage ships alone. Sizes: S under 200 lines, M under 600, L more.

| Stage | Content | Main files | Size | Gate or exit |
|---|---|---|---|---|
| P0 Measure | Trace fields, simulator, scorecard, three reference traces. Re-baseline the current branch. Settle F7 from the trace. Run the simulator on two candidates: the current prefetcher, and the current prefetcher with F1, F2, F4 and F8 patched. Both are scored with predicted levels counted as finished files, because the level builder (P3, which fixes F3) is needed whichever candidate wins. | `read_pattern.py`, `diagnostics.py`, new `tools/bench/predict_sim.py` | M | The baseline ready share and ring fit are recorded. **Gate 0:** if the patched prefetcher reaches the definition of done on the traces, ship the patches and P3, and skip P2 and P4. Otherwise its score is the bar the planner must beat at Gate A. |
| P1 Inputs | True track, vertical speed, turn rate, scenery-loading flag. Save the ring model per screen. Waste accounting in the ledger. | `datareftrack.py`, `paging_model.py`, `prefetch_ledger.py`, `governor.py` (profiles) | S | Path error on the traces under 5 degrees. **Built 2026-12-06, exit passes** (0.1 to 0.2 degrees at the median over the next 30 s). |
| PF Prefetcher patches (added 2026-12-06 by Gate 0; **built and replayed the same day, flown 2026-12-07**) | Today's prefetcher, patched. Every texture within the radius of the path, not only those under the centre line (F1). Looked at every cycle, so its level rises as the aircraft approaches (F2). Ordered by the moment it crosses the ring of the level it needs (F4). Along the true track (F8, from P1). Prefetch keeps a share while X-Plane's reads are built (F6). From about 5 m/s (F9). A lead of at most about 120 s. | new `prefetch_corridor.py`, `getortho.py` (`SpatialPrefetcher`), `prefetch.py`, `paging_model.py` | M | Proposed: the simulator, run again with the constants the code ends with, keeps Gate 0's numbers on the three traces (95 % ready, waste under 25 %); on a cold replay of ref1 and heli1 the session's miss causes other than `late` fall under 5 % of the asks. **Gate B** (80 % ready on a cold reference flight, CPU not above the baseline) is read on this stage and P3 together. |
| P2 Planner in shadow. **Skipped** (Gate 0, 2026-12-06) | Texture table and a pure planner module (no `getortho` import, injected clock, like `prefetch_ledger`). It acts on nothing; it logs what it would have had ready. | new `texture_table.py`, new `level_plan.py`, hooks in `getortho.py` | L | **Gate A:** on the reference traces the shadow plan names at least 95 % of X-Plane's opens (texture and level) a full lead ahead, with waste under 30 %. If not, fix the model before going on. |
| P3 Level builder | Background jobs that write levels 1 and coarser into cache files. (F11, keeping the levels live row builds complete, was built as K4 of the ready share plan.) | `getortho.py` (`BackgroundDDSBuilder`), `dynamic_dds_cache.py` | M | A level built in the background is served directly and returns the same bytes as a live build. |
| P4 Planner on. **Skipped** (Gate 0, 2026-12-06) | Setting `[streaming] planner = off / shadow / on`. The plan feeds the level builder and the level-0 coordinator. The old producers stop when it is on. | `getortho.py`, `prefetch.py`, `aoconfig.py`, `settings_registry.py` | L | **Gate B:** ready share at least 80 % on a cold reference flight, CPU not above the baseline. The old path stays the default until this passes. |
| P5 Floor | Load level at `.ter` open and for the next squares; base levels evicted last. | `load_ahead.py`, `disk_budget_manager.py` | S | Load-level reads ready: at least 95 %. |
| P6 Governor | Signals, miss causes, levers, rules, start values, texts for Home and Tuning, retired settings. | `governor.py`, `tuning_plan.py`, `settings_registry.py`, `home_snapshot.py` | M | Simulator matrix: the levers settle within range in every cell, and no cell ends with a lever at its limit while waste is above 25 %. |
| P7 Start and route | Start position, airport block, pre-flight preparation, arrival. (F12, a partial-entry level on the loading screen, was built as K3 of the ready share plan; P7 only picks the level from the distance to the start.) | `getortho.py`, `flighttrack.py`, UI | M | A start at a known airport waits for no near read after the loading screen. |
| P8 Yield and caps | Yield rules; the height-aware detail cap as a governed option. | `level_plan.py`, `governor.py` | S | No frame-time regression on the reference flights. |
| P9 Platforms | Reference flights on Linux and macOS. | none | S | Linux and macOS are beta for these plans (decision of 2026-11-26): the flights are recorded and their numbers published, and Windows decides the definition of done. |

Order, redrawn 2026-12-06 after Gate 0: P0 and P1 first, then PF, then P3;
P5 to P8 in any order after PF and P3. P2 and P4 are skipped. P6's levers
and P8's yield rules were written for the planner (`plan_*`,
`level_plan.py`) and are restated for the patched prefetcher when PF is
designed. (Before Gate 0: P2 and P3 side by side, P4 after both, P5 to P8
after P4.) The hybrid plan's step N3 (the in-memory index for a
cheap `open`) and P2's texture table are the same structure: whoever builds
one should build it for both. The in-place texture plan's table (T5) is that
structure too (design part 1 specifies it for all). The stages of every open
plan are placed in one sequence in [roadmap.md](roadmap.md).

### P0 in detail (one measurement stage for two plans)

Since 2026-11-29 P0 also carries the measurements the in-place texture plan
asked for as its T0: the two were the same replay and the same scorecard. One
stage, one "done when".

**For this plan** (as in the table above):

- The trace fields, the simulator, the scorecard, three reference traces.
- The current branch re-baselined on a cache that holds a route.
- F7 settled from the trace.
- The simulator run on the two candidates (Gate 0).

**For the in-place texture plan** (counters and gauges only, no behaviour
changes; read on the flight-3 replay's cold and "warm 1" passes, the ones that
build, and on one flight):

- Bytes written by kind, counted where each write is decided: complete
  stores, row records, single levels, sidecars, chunk store, logs.
- Texture bytes held in tile buffers (the sum of `allocated_bytes()` over
  every tile's levels), beside `process.memory_bytes`, split into tiles
  X-Plane has open and tiles it does not.
- Live reads split in two: the bytes were already built when the read
  arrived, or the read waited for a build. Count and time of each.
- The store paths timed: `store_incremental` (its profile stage
  `cache.dds_store_incremental` is attached to `_store_coarser_levels` and
  never fires; move it), the row-record worker, `store_from_file`.
- The time from "row built" to "servable from the file", per texture.

**For the performance plan** ([performance-gap-plan.md](performance-gap-plan.md),
added 2026-12-01; the roadmap counts its baseline in this stage, and until then
no list here named it):

- Its baseline B0 as that plan defines it ("A benchmark in the repo, and a
  fresh baseline"): the three scenarios three times each, one real flight,
  and the `py-spy record --gil` flame graphs of the worker, one broker and
  the parent.
- The gates that read B0, each marked open or closed with its numbers:
  item 5's (brokers on demand against four, on the `load` replay), item 6's
  (`native_teams_released`), and the cost of diagnostics.

These go on the same scorecard as the ready share, so one replay answers all
three plans. The replay harness is fixed first (ready share plan, R15): a pass
with read errors fails, and counters are read per run, not as differences of
log lines across restarts.

**Done when** the trace fields, simulator and scorecard exist, the reference
traces are recorded, the baseline is in this file (ready share by level and
phase, ring fit, and memory, writes and live reads by kind), and every gate
that reads it is marked open or closed with its numbers: Gate 0 here, and
gates W, R and M in [in-place-texture-plan.md](in-place-texture-plan.md),
which keeps their thresholds, and B0 with its gates in
[performance-gap-plan.md](performance-gap-plan.md).

### P0 status (2026-12-02)

**Built** (roadmap step 2's code; how to run the tools is in
[tools/bench/README.md](../../tools/bench/README.md)):

- Trace fields. Every open carries the file's size. A release of a natively
  served open carries the levels X-Plane read through `aofast` (`levels`;
  until now those opens had no level in the trace). Positions carry the
  window width and field of view (`w`, `fov`). `.ter` and `.dsf` opens are
  traced (step 1b).
- `tools/bench/scorecard.py`: ready share by level and phase, X-Plane's
  wait by level, the rings, which distance X-Plane measures, the ring
  constant, F7, miss causes from the session report, and with `--log` the
  in-place plan's gates W, R and M from the STATS counters.
- `tools/bench/predict_sim.py`: Gate 0's two candidates over a trace's
  demand, with a capacity model and the matrix (5, 20 and 100 Mbit/s; 4, 8
  and 16 cores; zoom shifts -1, 0 and +1).
- The in-place plan's counters (T0), listed there.

**Read from the flights of 2026-12-01** (flight A cold, flight B warm,
`D:\ao-traces\mx-a.trace` and `mx-b.trace`; recorded before the new fields):

- X-Plane measures over the ground. The 8192 px zoom-16 textures (9 km
  wide) were first asked for levels 0 to 3 at 8.4, 16.5, 32.6 to 32.8 and
  64.6 to 65.2 km from their near edge (medians, both flights): each ring
  twice the last (1.96 to 1.99). In 3-D to the centre the ratios are 1.54
  to 1.93.
- F7 holds. Counted from the top of the file, the ring constant is 3,696
  for 8192 px files and 3,786 for the 4096 px zoom-18 ones; counted in each
  file's own pixels, 7,393 against 3,786. Only 19 to 20 zoom-18 asks back
  it (no airport approach), so the reference flights should end with one.
- `paging_model.fit` lands √2 high on these samples (5,360 against 3,696).
  It treats a sample as anywhere inside its level's band and takes the
  band's geometric middle, but a first ask sits on the ring itself, the
  band's lower end. The fit P1 saves should read first asks as boundaries.
- Level 4 is the load level: read when an area loads, 197 to 306 km away,
  at no ring. The fits leave it out.
- The measured ready share by level is 0 at every level on both traces,
  which says nothing: those traces have a level only for opens served
  through Python, the misses. The baseline needs traces with `levels`.

**Gate 0, provisional, on flight A only.** The simulator at this PC's line
(36 Mbit/s) and 8 cores, zoom as flown, cold:

| | Current prefetcher | Patched (F1, F2, F4, F8) |
|---|---|---|
| Ready in flight | 68.9 % | 99.97 % |
| Misses | 949 never planned by the prefetcher, 65 planned too coarse, 1 late | 1 never planned |
| X-Plane's waits | 2,485 s | 1 s |
| Waste | 23 % | 16 % |
| Lead at level 0 (10th percentile) | 56 s | 112 s (4.7 s needed) |

- The patched prefetcher holds 99.97 % down to 9 Mbit/s and collapses below
  8 (10 % at 7 Mbit/s); the current one falls gradually (42 % at 9 Mbit/s).
  One zoom level finer (zoom 18 for these textures), the patched one needs
  more than 20 Mbit/s; one coarser, 5 Mbit/s is enough. Cores never limit.
- Below capacity both collapse because prefetch stops while X-Plane's reads
  are built (F6, kept in both candidates as the stage defines them): the
  live builds never catch up and nothing is prefetched again. So F6 belongs
  on the patch list, or the governor must shed detail before the line runs
  out.
- Flight B's demand is not usable: with only the misses carrying a level,
  its asks are a biased half of the flight.
- Limits (in the simulator's docstring): the textures are those X-Plane
  opened, so waste is a lower bound; area loads are taken 30 s before a
  texture's first ask (no `.ter` opens in these traces); asks keep their
  recorded times, where X-Plane would wait and ask later, which overstates
  how deep the collapse goes, not that it happens; the prefetch
  coordinator is not modelled.

Gate 0 is decided on the reference traces. On flight A the patched
prefetcher reaches the cold definition of done at this PC's capacity.

**Still to do for P0:** see the end of the next section.

### P0 status: the reference flight (2026-12-04)

**The flight.** ref1, cold: 11 minutes on the ground, a 3-minute departure,
a 9-minute climb, 66 minutes of cruise (691 km at 9.4 km above the ground,
with a turn), a 7-minute descent, 25 minutes low (145 km at 350 m), a
landing at an airport with zoom-18 textures. Its warm passes are replays
of its trace against the cache it filled. Files in `D:\ao-traces\ref1`;
the run itself is in the ready share plan ("Implementation status",
2026-12-04).

**Ready share by segment** (opens that read; the definition of done asks
for 95 % in flight cold and 99 % warm):

| | Cold | Warm 2 | Warm 3 (2026-12-05) |
|---|---|---|---|
| Loading screen | 0 % | 99.9 % | 100 % |
| Ground | 59 % | 86 % | 100 % |
| Departure | 3 % | 99 % | 100 % |
| Climb | 0 % | 92 % | 100 % |
| Cruise | 1 % | 85 % | 100 % |
| Descent | 38 % | 78 % | 100 % |
| Low | 47 % | 86 % | 100 % |
| **In flight** | **10 %** | **85.6 %** | **100 %** (9,319 of 9,319) |

- **The warm misses were not prediction's.** The open refused partial
  entries that held the level X-Plane read (ready share plan, R17). With
  the fix the third replay (roadmap step 2a) served every open that read
  in flight from the cache, at every level, and X-Plane waited 0.4 s on
  live tiles in all, on the loading screen. **This is the warm baseline:
  the warm definition of done (99 %) is met on ref1.** What is left for
  prediction is the cold flight.
- **The cold flight ran short.** The chunk budget ran out 208,303 times
  and 16,245 levels were built with missing colour, which are never
  stored (ready share plan, R18). This is the gap the prefetcher has to
  close. *Corrected 2026-12-05:* the 16,245 levels were not the
  prefetcher's gap but `smooth` giving the base-level build of each new
  texture no wait on the loading screen (R18; fixed, merged
  2026-12-07). The 208,303 exhausted budgets are
  `smooth` filling reads in flight from lower zooms, as designed.
- **The paging model decides less.** Until R17's fix it also decided which
  partial cache entries an open could serve. Now it decides only what is
  fetched ahead, so P1's ring model matters for prefetch alone.
- **The rings again.** The 8192 px textures were first asked for levels 0
  to 3 at 8.2, 16.2, 32.1 and 63.9 km from their near edge, over the
  ground; the 4096 px zoom-18 textures of the airport approach at 2.1,
  4.1, 8.1 and 16.0 km. Level 4 loads 202 to 219 km out (medians).
- **F7 holds** with 118 zoom-18 asks (19 to 20 on 2026-12-01). From the
  top of the file the ring constant is 3,687 for 8192 px and 3,748 for
  4096 px; in each file's own pixels 7,374 against 3,748. The in-flight
  fit still lands about √2 high (10,567 in own pixels for 8192 px).
- **The simulator on ref1** (36 Mbit/s, 8 cores, zoom as flown,
  `sim-36mbit-20kb.json`): in flight the current prefetcher 56 %, the
  patched one 97.6 %; X-Plane's waits 11,664 s against 333 s; waste 29 %
  against 14 %. Both count predicted levels as finished files (the level
  builder, P3), so "current" is not today's system, which measured 10 %.
  The patched prefetcher clears the cold 95 % on this one run.

### Gate 0 on ref1 (2026-12-05)

`predict_sim.py` on `ref1.trace` with 20 KB chunks: the cold flight
averaged 18.3 KB (10.1 GB in 541,508 chunks); the 9 KB default came from
the flights of 2026-12-01. The matrix is in `sim-matrix-20kb.json` beside
the trace.

**The check against the measured cold flight.** Today's system is not one
of the candidates (it builds no file from what it fetches, F3), so the
check compares what can be compared, ask by ask:

- **Downloads:** the current candidate fetched 521,255 chunks (10.4 GB);
  the flight downloaded 541,505 (10.1 GB).
- **What the flight had ready:** of the 935 opens ready in flight, the
  current candidate had 897 ready (96 %).
- **What X-Plane waited for:** of the 153 live builds that kept X-Plane
  1 to 5 s, the current candidate had 130 not ready.
- **What cannot be checked:** 5,793 of the 8,341 live opens in flight
  waited under 0.1 s, as many where the candidate had the level ready as
  where it did not (2,895 and 2,898). The wait policy caps the wait and
  fills missing chunks from coarser imagery (208,303 times, ready share
  plan R18), so a fast build does not say the chunks were there. For the
  same reason the simulator's waits are the time to full detail, not
  X-Plane's stall: 11,664 s for the current candidate against 887 s
  measured.

Nothing in the trace contradicts the model; its 56 % for the current
prefetcher is not confirmed either.

**The result** in flight, cold, zoom as flown, 8 cores:

| Line | Current | Patched | Patched at level 4 |
|---|---|---|---|
| 5 Mbit/s | 4.7 % | 1.0 % | |
| 20 Mbit/s | 21 % | 81.5 % | |
| 24 Mbit/s | 28.5 % | 90.4 % | 84.6 % |
| 28 Mbit/s | 38.4 % | 94.8 % | 91.8 % |
| 30 Mbit/s | 43.5 % | 95.7 % | 93.3 % |
| 32 Mbit/s | 47.0 % | 96.4 % | 94.4 % |
| **36 Mbit/s (this PC)** | 56.1 % | **97.6 %** | 96.4 % |
| 36 Mbit/s, 18.3 KB chunks | 60.1 % | 98.4 % | 97.7 % |
| 100 Mbit/s | 71.1 % | 99.8 % | |

- **Gate 0 passes on ref1** at this PC's line: 97.6 % (98.4 % with the
  measured chunk size), as on flight A (99.97 %). Here the patched
  prefetcher needs about 29 Mbit/s, against 9 on flight A (9 KB chunks
  then, 20 now, and a cruise that loads level 4 over a wider area).
- **Below that the load level runs short, not prediction.** Levels 0 to 3
  stay at 99.4 to 99.7 % from 24 Mbit/s up. The misses are level-4 asks
  not fetched in time by the load-ahead, which is the same in both
  candidates: X-Plane reads an area's load level 20 to 45 s after its
  `.ter` opens, and on a fast cruise those bursts outrun the line.
  Fetching the load level earlier (P5's "next squares") is what would
  lower the line this route needs.
- **F6 again.** At 5 Mbit/s both collapse, the patched one further:
  prefetch stops while X-Plane's reads are built. As on flight A, F6 goes
  on the patch list.
- **Zoom and cores.** One zoom level coarser, the patched prefetcher holds
  99.8 % at 20 Mbit/s (78 % at 5); one finer, it reaches 92 % only at
  100 Mbit/s. Cores never limit.
- **The loading screen** is 84 % ready in both: a cold start reads its
  first area before anything is predicted (P7).

**What it decides.** By the stage's rule: ship the patches (F1, F2, F4
and F8, with F6) and P3, and skip P2 and P4. Both fixed-wing traces pass.
The slow flight, the last reference trace, is next.

### Gate 0 on heli1, final (2026-12-06)

**The flight.** An ultralight in place of the helicopter, cold, from
Querétaro west: 63 minutes in the air, 96 km, 327 m above the ground at
the median, 42 minutes of it below 25 m/s. Three scenery squares loaded in
flight at 24.8 m/s (about 4,200 texture opens in 30 s). Code `b189b34a`,
`smooth`. Files in `D:\ao-traces\heli1`.

A first attempt the same morning was not traced (`D:\ao-traces\heli0-untraced`:
in `cmd`, `set AO_READ_TRACE = "..."` sets a variable whose name ends in a
space; `tools/bench/README.md` now gives the form).

**Measured** (`scorecard.json`; 21,706 texture opens, 3,015 of which read):

| Segment | Time | Opens that read | Ready | X-Plane's wait on live tiles |
|---|---|---|---|---|
| Loading screen | | 2,139 | 0 % | 406.5 s |
| Ground | 5.1 min | 34 | 2.9 % | 5.1 s |
| Low (25 m/s and above) | 21.5 min, 33 km | 524 | 1.7 % | 46.8 s |
| Slow (below 25 m/s) | 41.9 min, 61 km | 318 | 1.9 % | 52.0 s |
| **After loading** | | **876** | **1.8 %** (16) | 103.9 s |

- **Ready after loading: 1.8 %** (ref1 10 %), by level 3 of 33, 4 of 52,
  7 of 89, 2 of 197 and 0 of 505 for levels 0 to 4. It is as low above
  25 m/s as below it, so the speed limit is not what today's system lacks
  first: nothing it fetches becomes a file (F3).
- **No file call in flight took over 1 s**: 15 of 10,788 opens and reads
  took over 250 ms, the slowest 0.43 s (`smooth`).
- **The rings are ref1's.** 8192 px textures were first asked for levels 0
  to 3 at 8.2, 16.4, 32.8 and 65.5 km from their near edge; 4096 px ones
  at 2.1, 4.1, 8.2 and 16.4 km (18 asks). Level 4 loads 214 km out at the
  median and up to 291 km. **F7 holds** (366 samples; the ring constant
  from the top of the file is 3,665 and 3,670).
- **The session's own miss causes** (the governor's, 27 in all): 18
  `never_paused`, 4 `never_inside`, 4 `coarse`, 1 `late`. It downloaded
  1.29 GB in 84,122 chunks (16.4 KB each) and called itself "Often
  blurry".
- **On the loading screen** 1,742 new textures got their base level and
  every coarser one painted in missing colour, 15,678 levels (ready share
  plan, R18; this flight ran without its fix).
- **Gates** (in-place plan, T0): W closed (0.29 GB an hour written above
  what was kept), R closed (7.3 s per 25 minutes), M open (1.19 GB of
  tile buffers at the median, 42 % of the worker).

**The simulator** at 36 Mbit/s, 20 KB chunks, 8 cores. The check that can
be made: the current candidate fetched 75,109 chunks, the flight 84,122
(16.4 KB each).

| In flight, cold | Ready | Below 25 m/s | Waste | Chunks |
|---|---|---|---|---|
| Current | 63.1 % | 32.7 % | 13 % | 75,109 |
| Patched (F1, F2, F4, F8) | 99.0 % | 99.4 % | **39 %** | 115,765 |
| Patched, speed limit 5 m/s | 99.2 % | 99.7 % | **47 %** | 133,861 |
| Patched, lead at most 120 s | 97.4 % | 95.3 % | 6 % | 77,657 |
| **Patched, limit 5 m/s, lead at most 120 s** | **99.2 %** | 99.7 % | **9 %** | 79,497 |

- **The ready share passes** (95 %), as on flight A and ref1. The line it
  needs is about 31 Mbit/s with 20 KB chunks and 25 with the measured
  16.4 KB. Again the load level runs short first, when the three squares
  load at once.
- **The waste does not, as the patches were specified.** The definition of
  done asks for under 25 %. The candidate keeps today's lead
  (`paging_split`): the time to fly a quarter of the radius, the gap
  between two plans, which grows as the aircraft slows (13 minutes at
  25 m/s). With F2 patched there is no such gap. A lead of at most 120 s
  brings the waste under 25 % on all three flights and costs no ready
  share once the speed limit is lowered too:

| Limit 5 m/s, lead at most 120 s | Ready | Waste | Chunks (flown) |
|---|---|---|---|
| Flight A | 99.97 % | 15 % | 208,316 |
| ref1 | 97.6 % | 9 % | 556,251 (541,505) |
| heli1 | 99.2 % | 9 % | 79,497 (84,122) |

- **F9 goes on the patch list.** On this flight the limit of 25 m/s costs
  only 0.2 points, but only because the aircraft kept crossing it (93 %
  of its moving time was between 20 and 30 m/s). With the limit above its
  top speed, which is what an aircraft that never reaches 25 m/s gets
  today, the patched prefetcher falls to 61 % in flight and 30 % in the
  slow segment. The two changes belong together: a lower limit alone
  raises the waste, a shorter lead alone loses level 1 to 3 asks while
  the limit holds prefetch back.
- **Slow lines stay open.** The definition of done's 10 Mbit/s with four
  cores (90 % ready) holds on flight A (99.97 %), not on heli1 (42 %) nor
  ref1 (4 %). The misses are the load level and what F6 stops behind it.
  F6's patch is not in the simulator's candidates, so its effect is not
  known yet; the load level is P5's.
- **The speed limit alone**, patched, lead as today: 99.2 % at 0.5, 5 and
  15 m/s, 99.0 % at 25, 87 % at 30, 61 % from 35 up. Waste 47, 47, 43 and
  39 % at the first four.
- **The lead alone**, patched, limit 25 m/s: at most 300 s 99.0 % (waste
  17 %), 180 s 98.2 % (9 %), 120 s 97.4 % (6 %), 60 s 93.5 % (2 %). With
  the limit at 5 m/s every one of them gives 99.2 % (waste 23, 13, 9 and
  3 %), so the cap can go lower than 120 s here; ref1 and flight A lose
  nothing at 60 s either (97.6 % and 99.91 %).
- **The line**, patched as specified: 77 % at 20 Mbit/s, 89 % at 24, 93 %
  at 28, 95 % at 30, 96 % at 32, 99 % at 36; with 16.4 KB chunks 91 % at
  20, 94 % at 24, 98 % at 28. Levels 0 to 2 stay at 97 to 100 % from
  10 Mbit/s up; level 4 falls first (63 % at 20 Mbit/s, 9 % at 10).
- **Zoom and cores** (the matrix): one zoom level coarser, 99.8 % at
  20 Mbit/s and 63 % at 5; one finer, 92 % at 100 Mbit/s and 7 % at 20.
  Cores never limit the patched prefetcher.
- **The loading screen** is 83 % ready in both candidates, as on ref1
  (84 %): P7's.
- **Limits.** As before: waste is a lower bound (the textures are those
  X-Plane opened), predicted levels count as finished files (P3), and
  the rings are known exactly. F6's patch and the lead cap are not
  candidates of `predict_sim.py` itself: the cap and the limit were
  varied by the two scripts named below.

The runs are in `sim-36mbit-20kb.json`, `sim-matrix-20kb.json`,
`sim-speed-limit-20kb.json` and `sim-lead-cap.json` beside the trace, with
the two scripts that varied the limit and the lead (`heli_sim.py`,
`lead_sim.py`).

**Gate 0 is final: it passes at this PC's line.** Ship the patches and P3,
and skip P2 and P4. The patches are F1, F2, F4, F8, F6, F9 (the limit down
to about 5 m/s) and a lead of at most about 120 s.

### P1 and PF status (2026-12-06)

Built, with tests; replayed (PF's exit, below) and flown 2026-12-07 ("PF flown"). All 149 test files were run
one by one: the 91 tests that fail on this PC are the same ones that fail on
a clean checkout of `b189b34a`.

**P1.**

- **The path** comes from positions a few seconds apart
  (`datareftrack.PathEstimator`), not from a dataref, so a replay has it
  too. A baseline of at least 5 s and 40 m; a gap or a jump starts again.
  It gives the true track and the turn rate. Everything that extrapolates
  the path uses it (the prefetcher, the averager behind altitude-based
  quality, the DSF filter).
- **Path error on the traces**, the track against the direction flown over
  the next 30 s, median and 90th percentile. **The exit (under 5 degrees)
  passes** at the median; what is left is turns.

  | | Flight A | ref1 | heli1 |
  |---|---|---|---|
  | Magnetic heading (until now) | 10.5 / 11.3 | 9.3 / 13.9 | 3.3 / 5.5 |
  | True track | 0.1 / 3.0 | 0.1 / 7.8 | 0.2 / 4.4 |
  | True track, not turning | 0.1 / 0.2 | 0.1 / 2.4 | 0.2 / 0.8 |

- **The ring model** counts over the ground and from the top of the file
  (F7), and reads each first ask of a level as a point on its ring. Fed
  the traces' asks it lands at 3,685, 3,681 and 3,665, and has its first
  fit after 3, 7 and 15 minutes. The fit is kept per window width and
  field of view (`~/.autoortho-data/paging_rings.json`), so the next
  flight starts with it.
- **Found: the workers never had the window and the field of view.** The
  parent did not pass them on, so every worker's model started from 8,000
  in the texture's own pixels and no trace holds them. They are in the
  shared flight state now, with the track, turn rate, vertical speed and
  the scenery-loading flag. The last four are in the trace's position
  events (except the turn rate) and nothing acts on vertical speed or the
  flag yet.
- **Waste**: the ledger counts the chunks queued per level and, five
  minutes later (or three after they were due), whether X-Plane read that
  level or a sharper one: `prefetch_ledger_read_chunks` and
  `prefetch_ledger_unread_chunks`. The governor does not read them yet (P6).

**PF.** The rule is in `prefetch_corridor.py`, which the prefetcher and the
simulator's new candidate `shipped` both call, so the simulator scores the
code's rule and constants. What it does not run is the code around the rule
(the queues, the download gate, the coordinator's builds): that is for the
replays.

| | Patch | In the code |
|---|---|---|
| F1 | A corridor | Every texture of the scenery in it: files by name at zooms 14 to 17, the airport index, or the streamed package's list. A plan takes about 13 ms (150 ms the first) on the North America package, every 5 s |
| F2 | Looked at again | Every 5 s, and at once after a turn of 10 degrees |
| F4 | Urgency | The moment the aircraft crosses the ring of the level; it is the download priority too, and undated work (DSF, route) goes last |
| F8 | True track | From P1, with the speed of the moment, not a 60 s average |
| F6 | A share while X-Plane reads | Prefetch of what is due keeps `prefetch_live_share` (25 %) of the download slots; X-Plane's downloads are still admitted first. Until now any live download stopped all prefetch but a trickle |
| F9 | Slow flight | From 5 m/s |
| | The lead | `paging_lead_seconds` 90 (was 60, with a quarter of the radius flown and 30 s on top: 110 s at 170 m/s, six minutes at 40); the governor and the tuning plan stay within 30 to 120 |

**Constants, from a sweep on the three traces** (36 Mbit/s, 8 cores): rings
widened by 1.06 (1.12 is no readier and wastes 2 to 8 points more, 1.00
loses 0.2 points on ref1), lead 90 s (60, 90 and 120 s are equally ready;
waste grows by up to 4 points a step, and real builds need more room than
the simulator's).

**The numbers kept** (ready in flight, waste; cold, 36 Mbit/s):

| Candidate | Flight A | ref1 | heli1 |
|---|---|---|---|
| `current` | 68.9 %, 23 % | 56.1 %, 29 % | 63.1 %, 13 % |
| `patched` (Gate 0) | 99.97 %, 16 % | 97.6 %, 14 % | 99.0 %, 39 % |
| `shipped` | 100 %, 14 % | 97.8 %, 10 % | 99.2 %, 13 % |

Levels 0 to 3 are ready at 100 % on flight A and ref1 and at 97 to 100 % on
heli1; what is missing is the load level (P5). The loading screen is as it
was (P7).

**Found while building:**

- **The radius setting cut the corridor.** Gate 0 was scored at 40 nm, but
  the packaged radius is 30 and the tuning plan and governor go down to 15
  and 10. At 30 nm the same rule gives 97.3, 94.2 and 97.5 %; at 10 nm 84.5,
  80.1 and 73.4 %. X-Plane reads level 3 out to its ring wherever the setting
  ends (about 54 km for a zoom-16 texture at 47 degrees, 80 km at the
  equator), and covering it costs about 4 % more chunks. The corridor
  therefore always reaches that ring, and the setting can only widen it.
- **With a map chosen, the prefetcher found no textures.** It looked for
  terrain files named after the chosen map (`..._APPLE16.ter`), but a
  scenery's files keep the map they were made with (`BI`). It then guessed:
  at most 5 by 5 textures around each point, at the zoom set as the maximum,
  which need not be the scenery's. The corridor looks by the scenery's own
  names. The SimBrief route still guesses (P7).
- **A level skipped.** With a lead that spans two rings, a texture first
  seen close by was due at its sharpest level only, though X-Plane reads
  the coarser one first. A level due within 20 s is fetched on its own
  before the sharper one.

- **The batch per second.** One 8192 px texture at level 1 is 340 chunks, so
  a small batch would hold a cold start on a fast line to about one such
  texture a second. The corridor may queue 512 chunks a cycle, which is the
  most the download queue holds.

**Left to other stages:**

- P3: one background builder that keeps building while X-Plane reads (the
  other half of F6; it reworks `BackgroundDDSBuilder`), and coarse levels
  as files. Until then a predicted coarse level is downloaded, not built:
  X-Plane's read builds it from imagery at hand (F3).
- P6: the radius lever no longer narrows the corridor, so "behind, wide"
  and the network easing need other levers (the lead, the share); waste as
  the signal that pushes a lever down.
- P7: the route's textures from the scenery's list, as the corridor's.

**PF's exit** is a cold replay of ref1 and heli1 each (an idle PC): miss
causes other than `late` under 5 % of the asks, and the waste counters
beside the simulator's waste. Both were replayed 2026-12-06: ref1
passes, heli1 does not as the limit was written (below). *Decided the same
day by the user:* `done` misses (the imagery in, the level not built) are
judged at P3's exit, and PF's exit is met.

**ref1, cold replay of PF (2026-12-06, 124 minutes, code `d46a1656`,
`smooth`, empty cache).** Run folder `D:/ao-bench/pf/runs/01-ref1-cold-PF`.
The flight column is ref1 as flown on older code with X-Plane running, so
the waits are not a clean comparison; the replay has no X-Plane beside it.

| ref1, cold | As flown 2026-12-04 | Replay of PF |
|---|---|---|
| Blurry near reads, by cause: `late`, `done`, `coarse`, `never_*` | 204, 82, 376, 50 | 459, 15, 1, 0 |
| Causes other than `late` | 508 of 712 (71 %) | 16 of 475 (3.4 %); 2.8 % of the 581 near reads counted |
| Prefetched chunks never read (waste) | not counted | 12.2 % (simulator: 10 %) |
| Ready in flight, opens that read | 936 of 9,280 (10.1 %) | 1,083 of 9,275 (11.7 %) |
| The same, levels 0 to 3 | 13.5 % | 17.6 % |
| Live wait in flight | 886 s | 834 s |
| Downloaded | 10.1 GB | 10.3 GB |

- **PF passes its exit on ref1.** The plan names the textures X-Plane reads,
  at the right level, and wastes little.
- **The ready share hardly moved, as expected without P3.** Ready means
  served from a file, and nothing turns the corridor's downloads into files
  before X-Plane reads. The simulator's 97.8 % assumes a builder.
- **Two kinds of open are left for P3 and P5.** At levels 0 to 3, 2,508 of
  3,592 opens had a file with coarser levels and fell back to a live tile.
  At level 4, 5,233 of 5,683 opens were built live, 64 % of all the flight's
  opens that were not ready.
- **`late` does not say the download was late.** A coarse level is noted as
  done only when prefetch submits it again and finds every chunk there, and
  the corridor does not submit it again. So `late` holds both "still
  downloading" and "downloaded, not built". When a near or middle read gave
  up on chunks in flight, they came within 1 s in 3,796 of 3,838 cases
  (99 %; as flown 94 %), but that does not separate the two either. Before
  P3 is judged, the ledger must note when a coarse level's last chunk
  arrives.

**heli1, cold replay of PF (2026-12-06, 70 minutes, code `d46a1656`,
`smooth`, empty cache).** Run folder `D:/ao-bench/pf/runs/02-heli1-cold-PF`,
no read errors. The flight column ran on `b189b34a` with X-Plane beside it.

| heli1, cold | As flown 2026-12-06 | Replay of PF |
|---|---|---|
| Blurry near reads, by cause: `late`, `done`, `coarse`, `never_*` | 1, 0, 4, 22 | 65, 8, 0, 0 |
| Causes other than `late` | 26 of 27 (96 %) | **8 of 73 (11 %)**; 7.3 % of the 110 near reads counted |
| Prefetched chunks never read (waste) | not counted | 22.6 % (simulator: 13 %) |
| Ready after loading, opens that read | 16 of 876 (1.8 %) | 14 of 843 (1.7 %) |
| Live wait after loading | 103.9 s | 54.7 s |
| Gates W, R, M | closed, closed, open | closed (0.66 GB an hour), closed, open (0.86 GB) |

- **The exit is not met as written** (under 5 %), on a small count. All 8
  are `done`, with the reason `coarser_tile_state`: the imagery was in, and
  the tile's finest built level was coarser than X-Plane wanted. 15 of
  ref1's 16 are the same.
- **What PF decides is right on both flights.** Of the misses, none on heli1
  and one on ref1 was a texture never queued or queued too coarse. Building
  what was fetched is P3's work, so `done` is judged at P3's exit and
  PF's is taken as met (the user's decision, 2026-12-06).
- **The waste is under the definition of done's 25 %, and 1.7 times the
  simulator's.** The simulator cannot count textures X-Plane never opened,
  so its figure is a lower bound. 8,136 of the 9,106 unread chunks were
  judged in the first 35 minutes, while the aircraft was still turning; on
  the steady track after that 4 % were not read. That points to the
  corridor fetching along tracks the aircraft then left, which is not
  proven. The flight after this is where to look at it.
- `scorecard.py` first gave gate W as open with nothing kept: the worker
  had taken its cache gauge back before the last STATS line. It now reads
  the last line that has the gauge.

**PF flown 2026-12-07** (43 minutes over new ground under `smooth`, one turn of
70 degrees, then 12 minutes over the same ground; ready share plan, "Step 1c").
It holds in X-Plane what the replays showed:

- Causes other than `late`: 14 of 354 blurry near reads (4.0 %; limit 5 %), all
  of them `done`.
- Waste: 12.0 % of the prefetched chunks were never read.
- The turn cost nothing visible: 24 % of the near reads were sharp before it, 26 %
  in the turn and the 4 minutes after, 30 % from then on.
- Most near reads on new ground are still `late` (340 of 509 in the session).
  That is what P3 is for.

**P0 is done (2026-12-07).** B0 and its gates are in the performance plan,
section 0 (two rounds, B1 at `balanced`). The warm baseline is the third replay
(2026-12-05). Gates W,
R and M are read on ref1 (the in-place plan, T0).

### P3 design (proposal, 2026-12-09)

A proposal, with no code yet. It is step 6 of the roadmap and the main change of
3.6.0. It was written from the code of 3.5.0 (`80ad4717`).

**What happens today.**

- The corridor (levels 1 and coarser) and the load-ahead (the level a texture needs
  when X-Plane loads its scenery) both go through `SpatialPrefetcher._prefetch_tile`.
  It downloads the level's imagery and that of the coarser levels into the chunk
  store, and stops. The level is built when X-Plane reads it.
- Level 0 has its own path: the prefetch coordinator downloads it and
  `BackgroundDDSBuilder` builds it, but only while no read of X-Plane is building.
- What a build needs is already there. `Tile._try_native_mipmap_build` builds a level
  and every coarser one from their own imagery in one call, and
  `_try_incremental_dds_store` writes them into the texture's cache file, in place.
  An open is then served from the levels the file holds (ready share plan, R17), by
  native code when it is in the ready table (step 1c).
- On ref1's cold replay of PF, 8,192 opens that read were not ready. 5,233 of them
  wanted level 4, the load level, and 2,508 wanted levels 0 to 3 of a texture whose
  file held only coarser levels. So the load level is the larger part, and it is
  built by the same hook.

**The design.**

1. **A level job.** When `_prefetch_tile` has queued or found every chunk of a level
   from 1 up and of the levels coarser than it, it registers a job: the texture, the level, and when X-Plane is due to
   read it. The chunks' ready callbacks count down, and when the last one settles the
   job is queued. Nothing polls. The ledger notes that moment, which today's `late`
   cannot tell from "still downloading" (PF's replay of ref1).
2. **One queue per worker, ordered by when the level is due.** Jobs of the load-ahead
   are due now. The queue is bounded, and when it is full the job due last is dropped.
   A job is also dropped, and counted by its reason, when:
   - X-Plane holds the texture (the live path owns it),
   - the cache file already holds the level,
   - a chunk of these levels has no data (no imagery, or a failed download): the
     level is left to the live read and its stand-in rules, and no coarser level is
     made by halving, which the live build does when their imagery is missing,
   - the zoom the texture is built to has changed.
3. **The build is the live read's own.** The job calls a new
   `Tile.build_level_in_background(level)`, which checks that every chunk has data
   and then runs `_try_native_mipmap_build` and `_try_incremental_dds_store`. It never
   downloads, never waits, and never takes the Python path that paints missing
   imagery. The bytes are therefore the live build's bytes, and a level with missing
   imagery is never saved (as today).
4. **Hand-over.** A level has one build at a time (`MipmapBuildCoordinator`). A read of
   X-Plane that wants a level being built joins that build, and a job whose level a
   read is building is dropped.
5. **After the save the tile is let go** when X-Plane does not hold it, so its imagery
   and level buffers leave memory and the next open is served from the file. A job
   holds its tile with a mark that eviction respects and that does not count as
   X-Plane's open: `refs` stays X-Plane's, because the prefetcher and the reopen
   logic read it that way.
6. **It keeps building while X-Plane reads.** The builder has its own threads and does
   not wait for a moment without live reads, which is the other half of F6. To start:
   one job at a time, at most two native threads, and live builds first when both ask
   for native threads. Level 0's builder stays as it is in the first cut.
7. **Counted.** Jobs queued, built, saved and dropped by reason, build time and bytes
   written go to the STATS lines and the scorecard; the ledger gets `arrived` and
   `built` beside `queued` and `done`. Gate W is read on these writes.
8. **The setting, in the window** (decided 2026-12-09). That group already has
   "Enable predictive DDS building" (`predictive_dds_enabled`), which promises the same
   for full-detail textures, so there is no second switch beside it. It is renamed
   "Build textures ahead of the aircraft", and the new part is an indented option under
   it, "Also build the distant, less detailed levels" (`[streaming] build_ahead_levels`,
   on by default), greyed out while the first is off. New options go into the settings
   window (the user, 2026-12-08).

**What it costs.** The builds are not new work: X-Plane's reads do them today, and
they move earlier. What is added is the share of prefetched levels X-Plane never
reads (12 % flown, up to 23 % on heli1's replay) and one write per level. A save is
the level's bytes written in place and the sidecar rewritten; the cache stores
uncompressed whenever direct reads are on, which is the default. What the build
costs in CPU beside X-Plane is not known and is the first thing the replays measure.

**Stages.**

| Stage | Content | Size | Exit |
|---|---|---|---|
| 6a | The level job, the queue, `build_level_in_background`, the hold, the counters and ledger notes, the setting | M | Tests: the same bytes as a live build for every level from 1 up; no build and no save with a chunk missing; a read joins a running build; each drop reason. Cold replays of ref1 and heli1: `done` under 5 % of the blurry near reads; the bytes served compared with a replay without it |
| 6b | Level 0's builder keeps a share while X-Plane reads | S to M | Built only if 6a's replays still show level 0 late. Gate B |
| 6c | Gates W and M read again on 6a's replays; the notes for 3.6.0 | S | Decides steps 4, 5, 7 and 9 |

**Gate B** (prediction plan): at least 80 % of the opens ready on a cold reference
flight, with CPU not above PF's replay of the same flight. Then one flight by the user
over new ground.

**Risks.**

- **CPU beside X-Plane while it loads.** The cap on threads and the order behind live
  builds limit it; the replays have no X-Plane, so the flight decides.
- **More writes** (gate W). Counted from the first replay on.
- **A wrong level saved.** It would be served for as long as the file lives. The build
  and the test for missing imagery are the live path's, and the byte comparison of the
  replays checks it over a whole flight.
- **Holds that are not released** would keep tiles in memory. A hold ends in a
  `finally`, and the count of held tiles is a gauge in the STATS lines.

**Left out, on purpose.**

- Coarser levels by halving the level above instead of downloading them: about a
  quarter fewer chunks for a coarse level, but other bytes than a live build. After
  3.6.0, with its own comparison.
- A builder that reads the chunk store without a `Tile`: less memory, but a second
  copy of the build's rules. It is what the in-place plan's T4 would do, if gate M
  still asks for it after 6a.
- The governor's levers for the builder (P6) and the route's textures (P7).

**Decided (the user, 2026-12-09).**

1. The bar is the one that gives the best experience, for performance and for quality.
   So Gate B stays as written: at least 80 % of the opens ready on a cold reference
   flight, CPU not above PF's replay of it, and the bytes served the same as without
   the builder. 6a is not released on the `done` share alone.
2. The setting's place is right; its form is point 8 above.

**6a status (2026-12-09): built, not measured.** Commit `fdddfc01` on
`feature/build-ahead-levels`.

- `autoortho/level_builder.py` is the queue: jobs ordered by when the level is due,
  at most 256 queued, each drop counted by its reason
  (`level_jobs_dropped_<reason>`), an outcome remembered so that the next prefetch
  cycles do not bring the same level back.
- `SpatialPrefetcher._prefetch_tile` registers a job for a level from 1 up when every
  chunk of it and of the coarser levels is ready or on its way, after it has let the
  tile go. The path prefetch and the load-ahead both come through it.
- `Tile.build_level_in_background` and `_run_level_job` do points 2 to 5.
  `TileCacher._hold_tile_for_build` and `_release_build_hold` are the hold.
- The ledger has `note_arrived` and `note_built`. Arrival counts as `done`, so `late`
  now means "still downloading".
- The setting is `[streaming] build_ahead_levels`, with its checkbox.

What differs from the design above:

- **A read joins a build of the same level only.** Builds are serialized per level,
  so a read of level 4 while the builder builds level 2 (which makes 3 and 4 too)
  builds level 4 itself, as two reads of X-Plane do today. The bytes are the same.
- **"Held" is wider than X-Plane.** A tile the full-detail builder holds is left
  alone too: `refs` does not tell the two apart, as elsewhere in the prefetcher.
  The counter `level_jobs_dropped_held` shows how often.
- **The tile is let go only when nothing else needs it**: no open, no other job of
  the same texture, no download under way.
- A build the cache did not take is `not_saved`, not `built`.

Checked:

- 33 tests in `test_level_builder.py`: for levels 1 to 4 a background build has the
  bytes of a live build, in memory and in the file; nothing is built or saved with an
  image missing; a read joins a running build; a held tile is not evicted; each drop
  reason; the way from prefetch to file. 5 tests of the setting. The neighbouring
  test files pass.
- In a real mount worker the builder starts with the other services and stops
  cleanly.

Not checked: anything in flight. Prefetch runs only once X-Plane is in the flight, so
it takes a replay. A smoke replay was refused on 2026-12-09 because the PC was in use.
To run on an idle PC, about 3.5 hours: `D:/ao-bench/p3/run_p3.py` (the checkout is
frozen at `D:/ao-bench/autoortho-p3`). Its first question is the load level: X-Plane
opens some 4,500 textures in about 20 s when it loads scenery in flight, and one
builder thread has to keep up with that for Gate B to pass.

**Next steps for 6a (2026-12-09), in order.**

1. **The cold replays**, when the user says the PC is free (X-Plane and AutoOrtho
   closed, about 3.5 hours): `run_p3.py` runs ref1 (about 133 min), then heli1 (about
   75 min), each from an empty cache with a read trace.
2. **Read them**, against PF's replays of the same flights (`D:/ao-bench/pf/runs`):
   - the builder's counters: registered, arrived, built, and each drop reason. Does it
     keep up when scenery loads in flight (`queue_full`, `expired`)? How often is a
     texture `held`?
   - ready share by level and by segment (`scorecard.py`); Gate B asks for 80 % in
     flight. PF had 9 % on ref1 and 1.7 % on heli1.
   - the miss causes: `done` under 5 % of the blurry near reads (heli1 had 11 %).
   - CPU and memory against PF's replay; the mount worker's threads.
   - the bytes served, compared with PF's replay from the first byte of the finest
     level read.
   - gates W (writes) and M (tile buffers): stage 6c.
3. **What the result leads to.**
   - Gate B passes: one flight by the user over new ground, then the pull request
     into `develop`.
   - The builder does not keep up with the load level: more than one worker, or a
     cheaper job for a level of one image, measured again with the 21 min cruise
     replay (`run_p3.py cruise`) before another long run.
   - Levels 1 to 4 are ready and level 0 is late: stage 6b.
   - CPU above PF's: fewer threads, or the builder gives way while a flight loads.
4. **The pull request** is opened after the replays, not before: the branch is pushed
   (2026-12-09) so that it is not only on this PC, and it stays out of `develop` and
   the unstable build until it is measured.
5. **The notes for 3.6.0** get the option and what it does once the flight is flown.

**The ref1 replay of 6a (2026-12-09).** Cold, from `D:/ao-bench/autoortho-p3`
(fdddfc01), 123.8 min. Against PF's replay of 2026-12-06:

| | PF | 6a |
|---|---:|---:|
| ready share of what X-Plane read | 9.5 % | 37.9 % |
| CPU, all processes | 2,181 s | 2,058 s |
| mount worker working set, median | 7.06 GB | 1.66 GB |
| written | 43.6 GB | 52.1 GB |
| read time p50 / p95 / p99 | 5.5 / 49 / 95 ms | 0.6 / 102 / 227 ms |
| time X-Plane waited on reads | 1,079 s | 1,932 s |

Levels 1 to 3 were ready for 93 to 100 % of their reads, level 4 for 21 %. Gate B
(80 % in flight) is not met.

**heli1, the same day** (69.6 min; PF's replay in brackets): ready share 8.6 % (1.7 %);
in flight levels 1 to 3 were 81 to 85 % ready, level 0 36 %, level 4 none of its 406
reads. The builder built exactly 406 jobs of level 5, the base of those 8192 px
textures, and none of level 4: fault 1 below, seen whole. CPU 439 s (448 s), working
set median 1.49 GB (2.22 GB), written 7.5 GB (6.8 GB), X-Plane waited 505 s on reads
(293 s), 254 s of them on the loading screen. Gate W open (1.23 GB an hour over what
is kept), R closed, M open (tile buffers median 388 MB). The builder kept up when
scenery loaded in flight (558 jobs in two minutes, none dropped). All 1,117 `queue_full`
drops, and 855 of the 894 `in_file` ones, came in the minute after the loading screen:
the `.ter` load-ahead waits for the flight, so its jobs arrive when X-Plane has built
those textures live (see the comparison with OrthoStreamXP below).

The comparison is not clean, and the plan said so too late: PF's replay ran with
`texture_wait_policy = smooth` (stand-ins, no waits) and 6a's with `balanced`, the
default since 3.5.0, and 48 commits lie between them. The longer waits are the
policy's: the base level waits for its image (R18), and the start waits up to 60 s.
The lower memory is the policy's too (the 4.5 GB of cold memory was `smooth`'s).
What the builder alone buys needs the builder on and off with the same code and
settings: the overnight replay below.

Three faults of the builder and the reads showed in the logs, fixed on
`feature/rare-collections-stretched-levels` with R19's leftover and R23:

1. **The coarse prefetch built level 5 of 8192 px textures**, one image, which X-Plane
   never reads first: its first read of a texture it loads is level 4 however far away
   (first asked at a median of about 200 km for 8192 px textures in ref1's reads).
   4,190 of 8,503 jobs were level 5. The scenery-load prefetch
   (`prefetch_dsf`) and the `.ter` load-ahead (`load_ahead_warm`) took the paging
   level unbounded; they now stop at `paging_model.BASE_LEVEL`, as the corridor and
   the route split did already.
2. **A level already in the file sent its tile out of memory.** `_run_level_job` let
   the tile go on `in_file` as after a build, so 721 tiles the prefetch had just loaded
   left memory at once. The file is now asked before a tile is made, and a built tile
   stays (X-Plane often opens it soon after) unless memory is tight: above 70 % of the
   limit, or the RAM brake on, as the clean thread reads it (`memory_tight`).
3. **An image that timed out for good was waited for again.** After three broker
   timeouts (about 39 s) only that chunk object fails; the same image asked for again
   started from nothing, and one texture waited twice on the loading screen. The
   session now remembers such images for 5 minutes (`UnansweredChunks`): a request in
   that time settles at once (`chunk_unanswered_skipped`), and the fallbacks fill it.
   A level stretched from one is not saved (R23): the provider may answer next time.

**ref1 against OrthoStreamXP 2.1.1 (2026-12-09).** The same trace replayed against
OrthoStreamXP at Ultra (our texture sizes), cold, from a copy of the release, with its
waits at their defaults: up to 60 s while a flight starts and 6 s in flight, as our
`balanced` (`D:/ao-bench/osxp`, see `run_osxp.py` and `compare.py`).

| | 6a | OrthoStreamXP |
|---|---:|---:|
| CPU, all processes | 2,058 s | 1,865 s |
| working set median / peak | 1.66 / 2.66 GB | 2.2 / 4.03 GB |
| downloaded | 10.28 GB | 9.46 GB |
| written / read from disk | 52.1 / 55.1 GB | 20.1 / 18.9 GB |
| read time p50 / p95 / p99 / max | 0.6 / 102 / 227 ms / 39 s | 0.3 / 10 / 398 ms / 6.3 s |
| open of a texture never read, p95 (55,632 opens) | 6.2 ms | 0.8 ms |
| time X-Plane waited on reads | 1,932 s | 1,348 s |
| waits on the loading screen / in flight (each side's own log) | 873 / 1,012 s | 19 / 1,028 s |

Both served the real picture to nearly every read (OrthoStreamXP: 63,631 of 63,785 reads
of levels; we served 8.0 GB of level 0 exact and 229 KB from a coarser zoom). So in
flight the two wait about as long already, before fixes 1 and 3; the whole gap is the
loading screen, plus the writes, the opens and 10 % of CPU. (OrthoStreamXP's flight
report says 8.8 GB downloaded: binary gigabytes, 9.46 GB as counted here, 508,752
images; we fetched 9 % more, not 17 % as said on 2026-12-09 at first.) Our writes by
kind: chunks 10.3 GB, whole textures 12.4 GB, levels 8.3 GB, rows 9.4 GB.

*Decided by the user, 2026-12-09:* 3.6.0 must at least close the gap to OrthoStreamXP
on every row of this table, and should open one in our favour. The rows, what closes
each and how likely, are in the roadmap ("3.6.0: ahead of OrthoStreamXP"). For this
plan: the loading screen, the waits in flight, the 95th percentile and the slowest
read are step 6's (fixes 1, 3 and 4, and a wait cap on the loading screen).

Why the loading screen: OrthoStreamXP builds level 4 of each texture when X-Plane opens
its `.ter` file, from the first seconds (6,252 builds of level 4 from four ZL13 images,
40 to 60 ms each, 8 build threads), and X-Plane's 5,979 reads of levels 3 and 4 there
waited 0.0 s. Our `.ter` load-ahead waits for the flight (`load_ahead_warm` asks
`is_prefetch_runtime_allowed`, closed until the first position), so on ref1 its 1,968
jobs were registered in the minute after loading, when X-Plane had built them live:
1,248 `queue_full` and 715 `in_file`. Level 4 alone was 1,084 s of our waits.

4. **The `.ter` load-ahead now runs on the loading screen** (the user: "add the fix",
   2026-12-09). It is not a guess, so it no longer waits for the flight:
   `is_load_ahead_allowed` asks only that prefetch is switched on and, under live
   network pressure, takes the imminent share as in flight. Its downloads carry
   `prefetch_load_ahead`, which the chunk getter lets through before the flight (other
   prefetch still waits; queued guesses stay queued). Counter
   `ter_load_ahead_before_flight`. A second gap closed with it: the services, the
   load-ahead among them, started with the first texture open, so the `.ter` opens
   before it were dropped; a `.ter` open now starts them.

**Next replay: ref1 with the builder on and off**, later in the week (the user,
2026-12-09). `D:/ao-bench/p4/run_p4.py`, from a checkout to be frozen at the commit of
these fixes (`D:/ao-bench/autoortho-p4`), both runs `balanced`, ref1 cold, on first (a
second cold run downloads faster, which favours off), about 4.5 hours. What to read:
the waits on the loading screen against OrthoStreamXP's 19 s and in flight against
its 1,028 s; level 4 ready in flight; CPU; R19 (counters `gc_full_*`, memory over two
hours) and R23 (`dds_cache_stretched_level_left_out`). `D:/ao-bench/p4/stats.py` reads
the counters.

---

## Risks

| Risk | What limits it |
|---|---|
| The ring rule is wrong for some screen, setting or X-Plane version | The model is fitted per user and saved; `ring` misses raise the margin; a miss is still built on demand. |
| More background work costs frames | Planned work has a share, not the whole machine; yielding on scenery load and slow frames; the frame-time state already cuts builders. Gate B checks CPU. |
| Waste: levels built and never read | Jobs start only within the lead; waste is measured and pushes the levers down; target under 25 %. |
| A level file written while X-Plane holds it open | A finer level is written into its own range of the sparse file and the metadata is switched atomically, as `store_incremental` does now. Covered by a byte-identity test in P3. With the in-place texture plan, its "write, then mark" rule (design part 2) covers it. |
| Two planners during the transition | One setting chooses; the old producers are off when the plan is on. |
| Imagery servers see more requests | Total chunks drop (less far-ahead level-0 work thrown away, F5). Pre-flight preparation has its own rate cap. |
| The start position is guessed wrong | The guess must be confirmed by the first `.ter` opens before anything sharp is built. |
| Line slower than demand (fast jet, zoom 18) | No prediction fixes that. The queue trims by level and the governor says so. |

---

## Definition of done

On the reference flights on Windows (Linux and macOS are beta for these plans,
decision of 2026-11-26: their reference flights are recorded under P9 and do not
gate this list):

- At least 95 % of X-Plane's opens in flight find the wanted level ready, cold
  cache. At least 99 % warm.
- No texture read over 1 s in flight, starts excluded. (0.7 % of reads today.)
- With the hybrid read path in place, X-Plane's time in texture reads is under
  one minute per flight hour. (About 29 minutes per flight hour today.)
- Waste under 25 % of the bytes the plan built.
- Planner CPU under 1 % of a core. AutoOrtho's total CPU and download volume
  not above the P0 baseline.
- On a 10 Mbit/s line with four cores (a test setup still to build: a
  bandwidth limit and a CPU affinity mask on this PC, part of P0's
  simulator matrix): under `smooth`, no read waits and at
  least 90 % of opens are ready; under `quality`, only level 0 and 1 reads
  wait, and the governor names the limit.
- In the simulator matrix the governor settles every plan lever inside its
  range.

*Where it stands (2026-12-06).* Cold: 10 % measured on ref1 and 1.8 % on
heli1; the simulator gives the patched prefetcher with the level builder
97.6 to 99.97 % at 36 Mbit/s on the three traces. Warm: met on ref1
(100 %, third replay). No read over 1 s in flight: none on heli1. Waste:
9 to 15 % in the simulator with the lead capped. The 10 Mbit/s line: open
(Gate 0 on heli1: 42 % there and 4 % on ref1). Time in texture reads,
CPU and the governor's levers: not measured against this list yet; the
levers were the planner's and are restated with the patches (PF).

---

## Open questions

1. Does X-Plane count levels from the top of an 8192 px file here, as
   OrthoStudio found on a Mac (F7)? P0 answers it. *2026-12-02: yes on the
   flights of 2026-12-01, on few zoom-18 samples (P0 status); a reference
   flight ending with an airport approach confirms it.* *2026-12-04:
   confirmed on ref1 with 118 zoom-18 asks.*
2. Does X-Plane send position datarefs while the loading screen is up? If so
   the start needs no guess.
3. How many degree squares does X-Plane load ahead with your scenery-distance
   setting? The trace of `.ter` opens against position answers it.
4. Should pre-flight preparation run by default, or only when asked?
5. The height-aware detail cap lowers what is shown at cruise to what the
   screen can resolve. Is that acceptable as a default under `balanced`, or
   only under `smooth`?
