# FAQ and Troubleshooting

## Why does 3D scenery say downloads stopped?

Google can refuse a request with HTTP 403. AutoOrtho then makes no more
3D requests in this streaming session. Loaded models and satellite imagery
stay available. Stop streaming after the flight, wait and try again later.
Avoid repeated restarts. Check for an AutoOrtho update.
See [Reading Live status](photogrammetry.md#reading-live-status).

## Will 3D scenery keep working?

There is no guarantee. Google does not support this use of the Google
Earth web service and can change it at any time. Saved models also need
an internet check. You can turn off 3D and keep satellite imagery.
Read [How long will it keep working?](photogrammetry.md#how-long-will-it-keep-working).

## Application File Structure

### Important: Do NOT delete the `ao_files` folder!

When you extract AutoOrtho (Windows zip or macOS app), you'll see a folder structure like this:

**Windows (zip extraction):**
```
autoortho_release/
├── autoortho.exe          ← Main executable
├── ao_files/              ← REQUIRED - Contains Python runtime and dependencies
│   ├── (many files...)
│   └── ...
└── ...
```

**macOS (app bundle):**
```
AutoOrtho.app/
└── Contents/
    ├── MacOS/
    │   ├── autoortho      ← Main executable
    │   └── ao_files/      ← REQUIRED - Contains Python runtime and dependencies
    └── ...
```

The `ao_files` folder contains the bundled Python interpreter and all required libraries. **If you delete this folder, AutoOrtho will not work!**

Common mistakes:
- Moving only the `.exe` file to another location (without `ao_files`)
- "Cleaning up" by deleting folders that look like temporary files
- Anti-virus software quarantining files from this folder

If AutoOrtho suddenly stops working after it previously worked, check that the `ao_files` folder is intact and in the same directory as the executable.

---

## General Issues

<a name="missing-color-tiles"></a>
### I see occasional blurry and/or green (missing color) tiles

Missing color tiles (typically green) occur when AutoOrtho cannot retrieve imagery within the time it may wait. This section explains why this happens and how to minimize it.

#### Why do missing color tiles happen?

1. **Time Budget Exhaustion:** Each tile request has a time limit. If chunks don't download in time, they may appear as missing color.
2. **Network Issues:** Slow or unreliable internet connections cause downloads to timeout.
3. **Server Issues:** The imagery servers may be slow or temporarily unavailable.
4. **CPU Limitations:** If your CPU can't decode images fast enough, chunks may not complete in time.

#### How to minimize missing color tiles

**Option 1 - Lower Zoom Level (Most Effective):**
Each zoom level requires 4× more resources. Lowering your max zoom dramatically reduces missing tiles:
1. Open AutoOrtho Settings
2. Lower "Max Zoom Level" from ZL17/18 to ZL16 or ZL15
3. This reduces chunks per tile from 1024/4096 down to 256/64

**Option 2 - Wait Longer for Nearby Imagery:**
1. Open AutoOrtho Settings → Streaming
2. Raise "Wait for nearby imagery in flight" to 8-10 seconds
3. This gives nearby textures more time to download (or set Auto-tuning to
   Auto, which raises it when nearby imagery keeps arriving just too late)

**Option 3 - Enable Full Fallbacks:**
1. Set "Fallback Level" to "Full (Best Quality)"
2. Enable "Allow fallbacks to extend time budget"
3. This allows AutoOrtho to download lower-detail alternatives when high-detail fails

**Recommended settings for minimal missing tiles:**
```ini
maptype_override_zoom = 16
band_max_wait_seconds = 10.0
near_wait_seconds = 120.0
fallback_level = full
fallback_extends_budget = True
```

**Trade-off Warning:** Longer waits and extended fallbacks may cause longer loading times and occasional stuttering. See the [Performance Tuning Guide](performance.md) for a detailed explanation of the quality vs. speed trade-off.

For ZL17, **Allow incomplete native partial builds** is an additional opt-in
trade-off. Disabled (the default) preserves strict quality and uses the normal
fallback path if any requested chunk misses its deadline. Enabled, it completes
the row with cache/lower-ZL imagery and finally the configured missing color, so
loading may finish sooner but X-Plane can retain a degraded patch for that
flight.

---

### Why are there so many missing tiles even with "Full" fallback enabled?

If you're seeing many missing tiles with `fallback_level = full`, check these:

1. **Budget still limiting fallbacks:** By default, even with "full" fallbacks, network fallbacks respect the time budget. Enable "Allow fallbacks to extend time budget" (`fallback_extends_budget = True`) to let fallbacks continue after the budget is exhausted.

2. **New area without cache:** The first time you fly over an area, there's no cached data for fallbacks to use. Fly the same route again and you should see fewer missing tiles.

3. **All fallbacks failing:** In rare cases (server issues, network problems), all fallback levels may fail. Check the AutoOrtho logs for error messages.

---

### How do I get the smoothest flying experience with minimal stutters?

Stuttering occurs when X-Plane waits for AutoOrtho to provide imagery. To minimize stutters:

1. **Keep the waits short:** "Wait for nearby imagery in flight" at the 6-second default or lower
2. **Let auto-tuning help:** Auto mode eases off background work when X-Plane's frame rate drops
3. **Use cache-only fallbacks:** Set `fallback_level = cache` to avoid network delays during fallbacks
4. **Enable prefetching:** Keep `prefetch_enabled = True` to download tiles ahead of your aircraft
5. **Increase prefetch lookahead:** Set `prefetch_lookahead = 30` or higher for faster aircraft

**Recommended settings for stutter-free flying:**
```ini
band_max_wait_seconds = 6.0
fallback_level = cache
fallback_extends_budget = False
prefetch_enabled = True
prefetch_lookahead = 30
# Keep the detail level you prefer; performance features apply through ZL17.
```

**Trade-off:** You may see occasional blurry or missing tiles, but your flight will be smoother.

---

### Why does loading take so long at startup?

At startup, X-Plane requests the initial scenery tiles. Loading time depends on:

1. **Zoom level (biggest factor):** Each zoom level increase requires **4× more resources**
2. **Number of tiles:** More tiles = more total work
3. **Network speed:** Slower connections = longer downloads
4. **CPU speed:** Slower CPUs = longer decode/compress times
5. **Time budget:** Higher budgets = more time spent per tile

**To speed up startup without lowering detail:**
- Keep the shared HTTP/2 downloader and DSF-driven prefetch enabled
- Use the 60-second tile-wide default unless you explicitly want longer waits
- Keep the persistent compiled DDS cache enabled for repeat visits
- Enable **Persist partial DDS rows** if you repeatedly load the same ZL17 areas;
  the first visit still downloads imagery, while later visits can reuse each
  validated row independently
- Choose the fallback policy that matches your initial-quality requirement

**Zoom Level Resource Scaling:**
| Zoom | Chunks/Tile | Relative Load Time |
|------|-------------|-------------------|
| ZL15 | 64 | 1× (baseline) |
| ZL16 | 256 | 4× |
| ZL17 | 1024 | 16× |
| ZL18 | 4096 | 64× |

See the [Performance Tuning Guide](performance.md#zoom-level-critical-performance-factor) for detailed zoom level recommendations.

---

### What do the Performance Tuning settings mean?

| Setting | What it controls |
|---------|-----------------|
| **Wait for nearby imagery** | Seconds a read of a nearby texture may wait for real imagery (longer while a flight loads) |
| **Fallback Level** | How aggressively to find replacement imagery for failed chunks |
| **Fallback Extends Budget** | Whether to continue network fallbacks after budget is exhausted |
| **Prefetch Enabled** | Whether to download tiles ahead of your aircraft |
| **Prefetch Lookahead** | How many seconds of flight time to prefetch ahead |

For detailed explanations, see the [Performance Tuning Guide](performance.md).

---

### What is the Native Pipeline and do I need it?

The **native pipeline** (`aopipeline`) is an optional high-performance component that dramatically speeds up DDS texture building (10-20x faster). It's written in C and uses true multi-threading via OpenMP.

**Do you need it?** 
- If it's available for your platform (included in releases), it's used automatically
- If not available, AutoOrtho falls back to the Python implementation
- All features work either way; native is just faster

**Benefit:** Significantly fewer stutters, especially during initial scenery load or when flying fast/low.

See the [Native Pipeline Architecture](performance.md#native-pipeline-architecture) for technical details.

---

### Why are Apple Maps downloads slower than other sources?

Apple Maps uses the shared HTTP/2 broker while retaining its specialized token
handling:

1. **Dynamic authentication**: Tokens must be fetched via DuckDuckGo proxy
2. **Token rotation**: On 403/410 errors, the token must be refreshed
3. **Special headers**: Requires `Authorization: Bearer` headers

Concurrent 403/410 responses share one token refresh, preventing refresh storms.
Provider-side throttling can still make Apple slower than another source.

---

### I changed the settings but nothing seems different

1. **Restart AutoOrtho:** Some settings require a restart to take effect
2. **Clear cache:** Old cached data may affect results. Try clearing the cache
3. **Fly a new route:** Cached areas will use existing data. Try an area you haven't visited
4. **Check config file:** Verify your `~/.autoortho` file has the expected values

---

### What happened to maxwait and tile_time_budget?

They were replaced by one wait policy, the wait bands: how long a read waits
depends on how near the texture is (see the
[Performance Tuning Guide](performance.md#wait-policy-wait-bands)).

| Old setting | Now |
|-------------|-----|
| `maxwait` (per chunk) | `band_max_wait_seconds` in flight, `near_wait_seconds` while a flight loads |
| `tile_time_budget` (per tile) | the longest of those two waits |
| `use_time_budget` | always on |
| `suspend_maxwait` | always on: the first load gets ten times the tile budget |

Old values in your config file are ignored and dropped the next time it is
saved.

### Time exclusion re-activated after scenery reload

**Symptom:** You have "Default to Exclusion" enabled, the exclusion correctly deactivated when sim time showed daytime, but after triggering "Reload Scenery" the exclusion incorrectly re-activated and you see global scenery instead of orthos.

**Solution:** This issue has been fixed. AutoOrtho now preserves the exclusion decision made based on actual sim time during temporary disconnections (like scenery reload).

If you're still experiencing this issue:
1. Make sure you're running the latest version of AutoOrtho
2. If the state seems "stuck", restart AutoOrtho to reset to the default behavior

**Technical details:** When X-Plane reloads scenery, the UDP connection temporarily disconnects, making sim time unavailable. AutoOrtho now remembers the last decision made with real sim time and uses it during these brief disconnections, rather than falling back to the `default_to_exclusion` setting.

See [Time Exclusion - Decision Preservation](performance.md#decision-preservation-during-scenery-reload) for more details.

### I see a messge in the logs, but otherwise things work fine.
The log will log various things, typically info and warnings can be ignored
unless other issues are seen.

### In XPlane I get an error like `Failed to find resource '../textures/22304_34976_BI16.dds', referenced from file 'Custom Scenery/z_eur_11/terrain/'.`

What's happening is that X-Plane has found a terrain file, but is not finding a linked texture.  This could be caused by a few issues:

  * AutoOrtho isn't running
  * You may have broken the links from your texture directories to the AutoOrtho mount location. Perhaps you manually moved around directories after downloading these from the configuration utility.
  * The directory AutoOrtho is configured to run from is now different from the directory links the scenery packs point to.
  * On Windows 11 try uninstalling Dokan (and reboot) and install WinFSP
    instead. Or vice versa.

First verify that AutoOrtho is running and there are no obvious errors shown in a log.  If it is running then verify that all the directory links are correct, and consider simply cleaning up and reinstalling scenery from scratch, keeping a consistent 'Custom Scenery' directory configured.

If in doubt, re-install the scenery packs.

### Something went wrong with scenery setup and I'd like to start again.  How do I reinstall?
AutoOrtho checks for metadata for installed scenery packs in `Custom Scenery/z_autoorth/**_info.json`  Where '**' is a shortname for each scenery pack installed.  You can delete the corresponding .json file, and re-run the configuration utility and should be able to reinstall the scenery pack

### Do I have to download whole scenery regions?
No. Tiles download the first time X-Plane needs them. To fly an area
offline or skip the wait, download it on the map: **Flight Plan & Map** >
**Scenery & Cache**, select tiles or a whole area in **Select a region…**, and
click **Download**. See [AutoOrtho scenery](scenery.md#autoortho-scenery).

### Where did the region installer go?
Regions are downloaded on the map now (see above): the same scenery, tile by
tile or a whole region at once, and you can choose any area, not just the
predefined regions. Regions you installed earlier are moved into AutoOrtho
scenery when this version first starts, without downloading anything again,
and show on the map as downloaded tiles. See
[Regions installed with earlier versions](scenery.md#regions-installed-with-earlier-versions).

### Which scenery set should I use, and should I keep my old regions?
On X-Plane 12, use the **X-Plane 12** set with tiles downloading
**Automatically as you fly**: it has seasons built in, 3D water and mesh
fixes, and tiles download in a second or two the first time you fly over
them. Your old regions became kept tiles of the X-Plane 11 legacy set; the
Scenery Library offers to replace them with the X-Plane 12 version or remove
them. See [Which set should I choose?](scenery.md#which-set-should-i-choose).

### Are tiles downloaded while flying deleted when I quit?
No. They stay on disk for next time, up to the disk limit you set in the
Scenery Library; above it, the ones you haven't flown over for longest are
removed. Tiles you download on the map are never removed.

### Can I fly only the tiles I downloaded, with nothing downloading while I fly?
Yes. Pick **Only tiles I download on the map** in the AutoOrtho scenery panel.
X-Plane then shows its default scenery outside the tiles you downloaded. See
[Using only downloaded tiles](scenery.md#using-only-downloaded-tiles).

### Can I download the imagery ahead too?
Yes. In the Download dialog, choose **Imagery** up to the zoom you fly
with. The imagery is kept: the cache limit doesn't remove it. See
[Downloading imagery ahead](scenery.md#downloading-imagery-ahead).

### I use simHeaven. Should I include overlays?
No. Untick **Include overlays** in the AutoOrtho scenery panel. simHeaven
already provides roads, forests and buildings, and AutoOrtho's overlays as
well would duplicate them. The XP12 set has no overlays, so the option is
off for it anyway.

### Do XP12 tiles need the Seasons patch?
No. The XP12 set's tiles already include X-Plane 12's seasons. For the XP11
set, tick **Add seasons to downloaded tiles**; see
[Seasons for the XP11 set](scenery.md#seasons-for-the-xp11-set). An
installed package that already has seasonal data shows Seasons as
**Included** and doesn't offer the patch.

### The Seasons patch says Applied, but I see no seasons
On X-Plane 12.1 and later the Seasons patch added only an elevation
reference and no seasons. That's fixed. Restore the region's default DSFs in
**Scenery Options** and apply Seasons again.

### Can I set terrain reflectivity for AutoOrtho scenery?
Yes. In the AutoOrtho scenery panel, tick **Set terrain reflectivity** and
pick a value. It applies to all tiles from the next start. See
[Terrain reflectivity](scenery.md#terrain-reflectivity).

### AutoOrtho scenery is on, but I see default X-Plane terrain in some places
Those tiles weren't downloaded, or couldn't be when X-Plane asked for them,
so X-Plane got them from its Global Scenery instead. Check that:

- **Automatically as you fly** is picked, or that you downloaded that area
  on the map.
- AutoOrtho was running before X-Plane started, and the scenery was set up
  before AutoOrtho started. Changes take effect on the next start.
- Your connection to GitHub works.

The log says which tiles fell back and why: look for
`not streamed yet; using Global Scenery` and
`Tile stream: host returned ..., pausing fetches`. The second means GitHub
throttled downloads; AutoOrtho tries again after a pause. Reload the scenery
or restart the flight once the tiles have downloaded.

### Why can't I change the AutoOrtho scenery settings or download tiles?
They're locked while AutoOrtho or X-Plane is running, because the scenery
folders are mounted when AutoOrtho starts. Stop AutoOrtho, make the change,
and start it again.

### I installed scenery, clicked "Start Streaming," but X-Plane did not automatically start
You have to start X-Plane separately from this tool.  It's also best to start X-Plane _after_ starting autoortho so that all new files and directories are picked up.

---

## Linux Issues

### IOError: [Errno 24] Too Many Open Files
On some Linux distributions they set the minimum open files limits. This is 1024. Since AutoOrtho is modifying and creating a large number of files at the same time, it can easily hit this limit.

*To confirm*
Run the following command and see if the result is in the 4,096 at a minimum.
'ulimit -n'

While doing this you can also check the hard limit thats system wide. This should be in the 100,000s or millions in most cases.
'ulimit -Hn'

*Fixing by setting a higher limit temporarily*
Open a new terminal window.

This command will set a filesystem max file limit just in case we are accidentally hitting  that limit too...
'sudo sysctl -w fs.inotify.max_user_watches=100000'

Now we will set our user/process limit to something more workable with generating ortho dynamically...
'ulimit -S -n 8192'

When you check your 'ulimit -n' you should now see it at 8k (8192). Now, in the same terminal window, we can launch our autoortho binary:
'./autoortho_lin_1.4.2.bin'

Note: when you close your terminal window that you entered these commands into (or start another) it will no longer have this raised limit. This is a python safeguard, not a flaw. It helps protect you against scenarios where touching a large number of files can indicate issues (e.g. resource exhaustion, ransomware attacks, bad code, etc).

### On Linux this does not start/gives a FUSE error
Make sure that your `/etc/fuse.conf` files is set to `user_allow_other`.  You may need to uncomment a line.

### WARNING - FallbackResolver: Could not import AoImage for disk cache fallback
This can happen when the prebuilt AoImage shared library provided in the installation package is incompatible with your Linux distribution.
The most likely incompatibility is the C runtime library and the easiest fix is to install autoortho from source and rebuild the AoImage library on your system.

You'll need to install basic tools like a C compiler and `make`.
On Debian-based systems, this may be something like:
```bash
sudo apt install build-essential make
```
On Arch/CachyOS:
```bash
sudo pacman -S --needed base-devel
```
Then:
```bash
git clone https://github.com/ProgrammingDinosaur/autoortho4xplane.git
cd autoortho4xplane
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
make aopipeline
```

Quick sanity check:
```bash
python -c "from autoortho.aoimage import AoImage; print('OK')"
```
Suggested start script:
```bash
#!/usr/bin/env bash
ulimit -n 524288
cd your_autoortho4xplane_directory
source .venv/bin/activate
python -m autoortho &
```
*(Do not set `PYTHONPATH=.../autoortho`: putting the inner `autoortho/` folder on `PYTHONPATH` shadows the `autoortho` package with `autoortho/autoortho.py` and prevents mount workers from starting.)*

Thanks to "clumsynick" for this fix!

### The program crashed and now I get an error when AutoOrtho attempts to mount
You can clear mounts manually with the command `sudo umount -f AutoOrtho`.
You may need to run this for each remaining mount.  The `mount` command will
list your current mount points.

---

## Windows Issues

### When using Windows I see an error using the run.bat file such as ` note: This error originates from a subprocess, and is likely not a problem with pip. error: legacy-install-failure`

This is likely due to having a very new version of Python and a package dependency that does not have a pre-built 'wheel' binary.  Further in that error you will see a link to visual studio build tools that can be installed.  You could also try downgrading your version of Python.  For instance try uninstalling Python 3.11 and install Python 3.10.

### Downloading and extracting files takes a very long time on Windows

This may be due to Windows Defender real time scanning be enabled.  You can
temporarily disable this, which should make a difference, but it will be
re-enabled automatically.

You can exclude directories, such as `C:\Users\.autoortho-data' or wherever
else you installed your download and cache directories.

### On Windows the executable/zip is detected as a malware/virus by Windows Defender
That is a false positive.  Unfortunately, Windows is very dev and opensource unfriendly.  You can choose to ignore this false positive or not, it's your computer.  Alternatively, you can run this directly via source.

### I get an error when running with scenery installed on a non-local drive or non-NTFS formatted drive when using Windows
This is not supported. Use a local NTFS formatted drive.

---

## MacOS issues

### Flight crashes during loading, X-Plane logs show no detailed errors.
AutoOrtho Tile Setup and imagery download can take up lots of time while loading the flight and X-Plane freezes in the meantime. MacOS doesn't like the app being frozen and if you click on it or change apps often the system might force close it. Crashing the Simulator. Disabling multithreaded FUSE helps in these cases.
Solution: 
1. Set FUSE Multithreading to disabled in the settings.
2. Retry loading and stay on the loading screen (be patient)

## I have an issue that is not here.

Please check the [issues page of the repository](https://github.com/ProgrammingDinosaur/autoortho4xplane/issues). 
*Before submitting an issue please search for already existing issues for yopur problem, as it may be duplicated.*
If your issue has not been reported please open a new one and include as much information as possible, for example:
- Screenshots
- Logs
- OS 
- Version of AO and X-Plane you are using

With more information the debugging process will be easier.

After the issue is opened I'll gladly check it out as soon as my time allows. Keep in mind that this is a side project for me, so support might not be immediate. 


## Base Mesh Packages Problems

### I have an issue with some part of the mesh offered in the scenery packages
Currently this fork still uses kubilus1 base mesh, as such support is not offered for it right now, this will change with the new custom mesh. For now refer to the [issues page of the kubilus scenery](https://github.com/kubilus1/autoortho-scenery/issues) to see if your issue has been reported and hopefully a community fix has been shared.

## About this fork

### What is the objective of this fork?

As the AutoOrtho Continued name suggests the main idea of this fork is to continue building upon kubilus1's codebase and to add more features while keeping the program updated with latest technologies, and offer active support to issues that may arise.

### What has been changed?

This fork currently adds a revamped new UI, more autoortho options such as overriding max zoom, and quality of life features such as new imagery servers and download retries.
For more detailed information of the changes of every release please refer to the [releases](https://github.com/ProgrammingDinosaur/autoortho4xplane/releases)  page as detailed changelongs of every release are detailed there.

### What's next?

While the scope of this fork may change over time and soem features might never see the light of day the main things in development right now are:
- MacOs Support 
- Completely rebuild the Base Mesh packages with newer Otho4XP versions to have newest mesh info and take advantage of new XP12 technologies such as 3D water.

Things in backlog that are planned be implemented later on (order does not matter):
- Predictive Tile caching with Simbrief integration: Have the program monitor your flight or via simbrief flightplan infer where you are heading to and start caching imagery from further tiles to speed up loading times and decrease stutters when you reach a new area.
- Tile caching monitoring: See what tiles have been loaded and cached by the software.
- Merge [hotbso changes](https://github.com/hotbso/autoortho) to this fork to support seasons with AutoOrtho

### When will those features be released?

There is no ETA. And there is also no guarantee of this changes being released at all.
Keep in mind this is a side project that is mostly fueled by my free time, autism and hyperfixation. So development times are not guaranteed and are subject to change. 

### Can I contribute to help?

Sure! This is a community open-source project after all, and the more contributions the better.
You can create your own fork and open a PR into this repo with code you would want implemented! I will review it and hopefully merge it to keep this project growing.

### Want some idea that you want implemented but can't code it?

You can still contribute!
Open a discussion with your feature suggestion and maybe someone or me will look at it and implement it if we find it useful or interesting!
