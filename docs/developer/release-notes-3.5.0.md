# Release notes for 3.5.0 (draft)

Written 2026-12-06, last updated 2026-12-08. There is no beta (decided 2026-12-07):
this is the text of the stable 3.5.0. What must happen before it is in
[roadmap.md](roadmap.md), "What is left for 3.5.0". The text under the line is
what goes into the release pull request; its text becomes the release's
text. This part above the line does not.

**To settle before publishing:**

- *Settled 2026-12-07, chart added 2026-12-08:* the figures in the table and the
  chart. Medians of two runs at the default settings (performance plan, "B1 at
  `balanced`"). Neither side is a released version, and the text says so: "before"
  is `f315eab8` (3.4.2 and two fixes 3.4.3 does not have), "3.5.0" is
  `b189b34a`, without the new prefetch, the native open and R19's fix.
- *Settled 2026-12-08:* the chart stays as it is. Replaying 3.4.3 itself against the
  final 3.5.0 was proposed, and the user decided that the tests done are enough.
- **Images.** They are in `docs/imgs/release-3.5.0` and linked by relative paths, which
  work in this file only. In the pull request each path becomes
  `https://raw.githubusercontent.com/ProgrammingDinosaur/autoortho4xplane/<commit>/docs/imgs/release-3.5.0/...`,
  with a pushed commit. Keep the `/>` at the end of the tags, and give them no
  `width`: AutoOrtho's own "Release Notes" window drops all the text after an image tag
  without the `/`, and shows a large grey block for one with a width (tried
  2026-12-08). It never loads the images, so the table has every figure of the chart.
- *Settled 2026-12-07:* memory on an empty cache. 2.2 GB for all processes
  against 2.0 GB at the default setting; the 4.5 GB came with "Never wait in
  flight", and is under "Known limits".
- *Settled 2026-12-07:* the dark distant terrain fix (R18) is merged and flown. It
  is not listed, because the defect came with "Never wait in flight", which no
  release has yet.
- *Settled 2026-12-07:* the PYTHONPATH fix of 3.4.3 is merged in from
  `main`. It is not listed, because 3.4.3 users already have it.
- *Settled 2026-12-07:* the upgrade section, tested on a copy of an old cache
  (roadmap, "The upgrade test"). What it said about going back was wrong and is
  corrected: 3.4.3 uses few of the built textures.
- *Settled 2026-12-07:* the native open ships on, with native reads, on every
  system (the user's decision). Flown on Windows, mounted on Linux, never
  mounted on a Mac: only its native tests ran on one, at GitHub, and passed.
- *Settled 2026-12-08:* the pauses when memory is freed (R19) are gone in a replay
  too, and listed under "Fixes". Shorter pauses by Python itself stay, as in 3.4.3,
  and are under "Known limits". The text does not say that the reads over 1 s of
  the test flight are gone: the replay had none, with or without the fix.
- *Settled 2026-12-08:* the flight on Balanced (roadmap, "The flight on Balanced"). Memory
  reached 5.9 GB in 46 minutes, so "about 2 GB" under "Known limits" is corrected.
- *Settled 2026-12-08:* R20 (pale bands on distant textures) and R22 (the flight report's wrong verdict)
  were found on that flight. They are fixed, listed under "Fixes" and confirmed on a second flight
  the same day (roadmap, "The second flight on Balanced"). R21 (finished textures not saved while the old file is open) is fixed too
  but not listed: partly filled files are only opened for X-Plane since 3.5.0.
- *Settled 2026-12-08:* pull request 537 (self-updates that fail on Windows, issue
  531) is in, tested with packaged builds (roadmap, "The self-update test"), and
  listed under "Fixes" and "Important".
- *Settled 2026-12-08:* the screenshot of "When scenery is not ready" is in. One of Home while the
  imagery cache is being moved is left out: it shows only while an old cache is converted.
- *Settled 2026-12-08 (the user):* the opening says that this version is about cached areas, and that
  new areas, the live side, are what 3.6.0 is for. The upgrade notes are a section "Important" with a
  warning sign before and after its title, near the top. No emoji anywhere else.

---

# AutoOrtho Continued 3.5.0

This update is about performance **over areas you have already flown**. When a texture is already in your cache, AutoOrtho now hands it to X-Plane straight from the file. Over a cached area it used about a third of the CPU time and less than half the memory in my tests, and answered 95% of texture reads within 1.4 ms instead of 44 ms. It also packs your downloaded imagery into a few files, looks for new scenery along the path you are really flying, and lets you choose what happens when a texture isn't ready in time.

**New areas are not faster yet: that is what 3.6.0 is for.** Over scenery you haven't flown before, the live side, AutoOrtho still builds most textures at the moment X-Plane asks for them, and uses about as much CPU and memory as before. 3.6.0 will build them ahead of the aircraft (see "Coming in 3.6.0").

## ⚠️ Important ⚠️

**This version changes how your downloaded imagery is stored.** Please read this before you install it.

- **Your imagery cache is moved to the new format.** This runs in the background while AutoOrtho isn't streaming, and Home shows the progress. You can fly at any time: the move pauses for the flight and continues afterwards, and imagery that hasn't moved yet still works. On my PC it took about a minute for 176,000 images (3 GB) on an SSD.
- **Going back to 3.4.3 means downloading imagery again.** Older versions can't read the new files, and that includes imagery you downloaded on the map. They can't use most of the textures 3.5.0 has built either. **If you want to be able to go back, copy your cache folder before updating.**
- You can turn the new format off later in Settings > Setup & Storage: untick **Pack downloaded imagery into a few files** and click Apply. New imagery is then saved one file per image, as before, but imagery that is already packed isn't used and is downloaded again.
- The long-term cache folder keeps its old format.
- **Windows can show the cache folder as much bigger than it is.** Textures that are only partly filled are saved at their full length, but the empty part takes no disk space. In the folder's Properties, look at "Size on disk", not "Size". On my PC, a cache shown as 154 GB used 14 GB. Your cache limit counts the space that is really used. A normal copy of the folder writes the empty parts out too, so it can need the full size.
- **If the update from 3.4.3 fails on Windows because a file is in use**, close AutoOrtho, end every remaining `autoortho.exe` in Task Manager, and update again. 3.4.3 could leave a process behind after a crash. If you used the zip, 3.5.0 takes care of it by itself; if you used the installer, it will from the next update on.
- **Cached textures are now answered outside Python on every system.** I could only fly with this on Windows. If you get missing or broken textures, go to Settings > Advanced > **Cached Textures** (tick "Show all settings" to see Advanced), untick **Also answer texture opens in native code**, click Apply and start streaming again. If that doesn't help, untick **Read cached textures in native code** too. Either way, please open an issue.

## Main changes

### Scenery you already have is much cheaper

When a texture is already in the cache, AutoOrtho now hands it to X-Plane straight from the file instead of building it in memory again. This includes distant textures, where only the lower detail levels were ever downloaded. Most of those reads no longer go through Python at all, and neither do the many times X-Plane only opens a texture without reading it.

I replayed the same 20 minute cruise on the code before this work and on 3.5.0, once over an area that was already in the cache and once over a new area with an empty cache:

<picture><source media="(prefers-color-scheme: dark)" srcset="../imgs/release-3.5.0/versions-dark.png" /><img alt="Bar charts of CPU time, memory and texture read times before this work and with 3.5.0. Over a cached area all three are much lower with 3.5.0. Over a new area CPU time and memory are about the same, and the read times vary too much between runs to compare. The figures are in the table below." src="../imgs/release-3.5.0/versions-light.png" /></picture>

| | Cached area, before | Cached area, 3.5.0 | New area, before | New area, 3.5.0 |
|---|---|---|---|---|
| CPU time used by AutoOrtho | 346 s | **120 s** | 583 s | 598 s |
| Memory used by AutoOrtho (median) | 2.1 GB | **0.9 GB** | 2.0 GB | 2.2 GB |
| Texture reads (95% answered within) | 44 ms | **1.4 ms** | 95 ms | 127 ms |

These are medians of two runs on my Windows PC, at the default settings and with live Bing imagery. "Before" is 3.4.2 with two of the fixes listed below, which is close to 3.4.3 but not the same. "3.5.0" is a test build from 5 December, so the new prefetch and a few later changes aren't in it yet. Read times in a new area depend on how fast the imagery downloads. They were 49 and 141 ms before and 54 and 200 ms with 3.5.0, so I wouldn't read a difference into them.

In a replay of my test flight over a cache that already had the route, every texture X-Plane read in flight came from the cache.

### Downloaded imagery is packed into a few files

The imagery cache used to be one small file per image, easily a million files in one folder. It's now a few database files, one per 10 degree square of the map. Writing imagery takes at least ten times less CPU, your antivirus has far fewer new files to scan, and it takes less disk space.

Your current cache moves over by itself, and nothing is downloaded again.

### Prefetch follows your real path

- AutoOrtho now follows the track you fly over the ground. Before it used the magnetic heading, which was 3 to 10 degrees off on my test flights.
- It looks at every texture in a corridor around that path every few seconds and after a turn, and downloads first what X-Plane will need first.
- It learns at which distance X-Plane asks for each detail level with your window size and field of view, and remembers it.
- It keeps working while X-Plane is loading scenery, with a share of the download slots.
- It starts from about 10 knots, so helicopters and slow aircraft get it too.

### Choose what happens when scenery isn't ready

There is a new setting, **When scenery is not ready**, on Essentials and in Settings > Streaming:

<img alt="The setting When Scenery Is Not Ready, set to Balanced" src="../imgs/release-3.5.0/when-scenery-is-not-ready.png" />

- **Wait for full quality:** X-Plane waits for the sharp texture. It may pause on a slow connection.
- **Balanced** (default): waits a few seconds for nearby scenery and half a second for far scenery, like before.
- **Never wait in flight:** X-Plane gets the best imagery available right away. A blurry texture stays blurry until X-Plane loads that area again.

The loading screen always waits for nearby scenery, whatever you choose.

## Coming in 3.6.0: new areas

3.6.0 is about the live side. This version already downloads the right imagery ahead of you, but it is only turned into textures when X-Plane asks for them. 3.6.0 will build those textures ahead of time, so that new areas are ready when you get there, the way cached areas are now.

## Known limits

- **New areas are still mostly built when X-Plane asks for them**, and cost about as much CPU and memory as before. 3.6.0 will change that (see "Coming in 3.6.0").
- **Memory use grows on long flights over new areas.** AutoOrtho keeps textures in memory after X-Plane closes them, and only clears them out near your memory limit. With the limit at 8 GB, Balanced used about 2 GB after 15 minutes and 5.9 GB at most on a 46 minute flight. "Never wait in flight" went up to 7.8 GB, because textures that were shown with lower detail stay in memory too. If that's too much for your PC, lower the memory limit.
- **Building new textures can still pause briefly when a lot of scenery is loaded.** Python's own memory cleanup stops it for a moment. In a 20 minute replay over a new area with "Never wait in flight" that happened 13 times, for up to 0.4 seconds.

## Full Changelog

**Performance**

- Cached textures are served directly from their file, including textures that only have their lower detail levels, in flight and on the loading screen.
- Reads of cached textures are answered in native code (Settings > Advanced > Cached Textures).
- Native code also answers when X-Plane only opens a cached texture without reading it, which it does most of the time (same place). This needs the fixed maximum zoom level, which is the default.
- Downloaded imagery is kept in a packed store instead of one file per image (Settings > Setup & Storage). It also remembers for 30 days where the provider has no imagery, so open sea isn't requested again every session.
- AutoOrtho starts with one download process and adds more only under load (Settings > Advanced > Engine, Network and Memory), and the separate statistics process is gone.
- Diagnostics and statistics cost much less, and the window refreshes less often when it's hidden or minimized.
- The texture cache is scanned much faster at start: 20,000 textures take about a second instead of a minute.

**Prefetch**

- Prefetch looks at a corridor along the true track, ordered by when X-Plane will need each texture.
- The distances at which X-Plane asks for detail are measured and kept per window size and field of view.
- Prefetch keeps a share of the download slots while X-Plane is reading and works from about 10 knots.

**Fixes**

- Textures built ahead of the aircraft were not saved to the texture cache with the default settings, so they were built again the next time.
- Prefetch could rebuild the same finished 8192 px textures for a whole flight, using CPU and disk for nothing.
- Loading near a coast could wait up to a minute for imagery that doesn't exist.
- Mount workers could lose their connection to the main program for the rest of the flight, and with it the aircraft position and prefetch.
- The texture cache counted partly filled textures at their full size, so it could remove scenery you had just flown over while using a fraction of its limit.
- With a low memory limit, AutoOrtho could keep dropping and rebuilding textures without freeing any memory.
- Each time AutoOrtho freed memory, all texture reads could stop for up to 0.8 seconds.
- Distant textures could show a band of blurry, differently coloured imagery along their southern edge.
- Home and the flight report could count sharp textures as blurry, and call a good flight "Often blurry".
- Saving a texture twice at the same time could leave a cached texture with missing parts.
- When a texture read fails, X-Plane now gets the imagery AutoOrtho already has for it, if there is any, instead of a flat colour.
- The scenery list no longer asks GitHub for release information at every refresh, which could also end in a crash report.
- The config file is only written when something in it changed.
- Settings search now also finds options by the text of their check boxes.
- Updating on Windows could fail because a process of an AutoOrtho that had crashed, or was ended in Task Manager, was still running. The updater now ends it. If another AutoOrtho is still open, it says so and leaves it alone.

**Developers**

- A read trace (`AO_READ_TRACE`) and replay tools in `tools/bench` to measure a recorded flight again without X-Plane.
- `python -m autoortho` starts the app from the repository folder.

*** The new imagery storage and the new prefetch are the biggest changes in this version. If anything goes wrong, please open an issue and attach your `autoortho.log`, the performance report (Diagnostic tab) and any files under `.autoortho-data\crashes`.
