# 3D scenery in X-Plane 12

AutoOrtho can add buildings, bridges and other city landmarks to your satellite
imagery. It turns Google Earth 3D data into textured models that follow the
terrain in X-Plane. This is called **photogrammetry**. You can keep your
usual satellite source. **3D scenery is off by default.**

This is the first version, so expect some issues such as gaps, coarse
buildings or overlapping scenery in some places. We have flown it on Windows.
On Linux and macOS it should work and passes our automatic tests, but nobody
has flown with it there yet. It needs more testing before we can call it
stable on those systems. You can switch it off at any time. Satellite imagery
does not depend on it.

## How long will it keep working?

Do not rely on 3D scenery for the long term. AutoOrtho asks for 3D data
the way Google Earth's own web page does. This is not an official interface
for other programs. Google does not support this use. We cannot promise
long-term support. A change at Google could stop 3D scenery from working
from one day to the next.

We tested 3D scenery thoroughly over many cities. Google can still refuse
a request, for example with **HTTP 403**. In **Settings > Photogrammetry**,
scroll to **Live status**. You may see **Google HTTP 403** followed by
**3D downloads stopped for this session.** If this happens on the first
request, the message says so.

AutoOrtho stops new 3D requests for the rest of that streaming session.
It makes no further attempts, even if the 3D worker restarts. Models already
loaded stay in place. Satellite imagery keeps streaming.

You can finish the flight. Then stop streaming, wait and try again later.
Do not restart repeatedly. Check for a newer AutoOrtho version.
To fly without 3D, close X-Plane, stop streaming, clear **Enable
photogrammetry on the next streaming start** and select **Apply**.

## Before you start

- Set up [AutoOrtho scenery](scenery.md#autoortho-scenery) and check that
  streaming works with **X-Plane 12**. The release targets Windows, Linux and
  macOS. Flight tests so far cover Windows. You need a build with the
  **Photogrammetry** page and its matching X-Plane plugin.
- Leave free space on the X-Plane drive for working files. The plugin and
  scenery layer also need write access to `Resources/plugins`,
  `Custom Scenery` and `Output` in your X-Plane folder.
- Keep an internet connection, even for areas you save. Requests to Google
  Earth reveal the area around your view and may include your expected
  departure area. No API key is used. Coverage and access can change.
  Use the source only where permitted. See the [Google Earth additional
  terms](https://www.google.com/help/terms_maps-earth/).

## Your first flight

1. Close X-Plane and stop streaming. In **Settings → Essentials**, check
   **X-Plane folder**. Point it at the simulator you will fly.
2. Open **Settings → Photogrammetry**. If **X-Plane plugin** comes first,
   choose **Install plugin** or **Update plugin** as prompted. When the
   plugin is up to date, this group sits below **3D scenery**.
3. In **3D scenery**, tick **Enable photogrammetry on the next
   streaming start**. Leave **Quality** at **Medium**. Hover over **Quality** for details. Leave **Session storage**
   and **Download ceiling** on automatic for your first flight. Click **Apply**.
4. On **Home**, select **Start Streaming**. Wait for streaming to start,
   **then open X-Plane**. X-Plane decides which original buildings to show
   as it loads the scenery. On first use, the coverage map may still be
   downloading and you may see two sets of buildings. Once the map is
   ready, **close X-Plane and restart AutoOrtho**. Start streaming before
   reopening X-Plane.
5. Try a slow daylight flight over a city such as Mexico City, away from
   the airport. Let the flight run unpaused. Hold a steady view while the
   first buildings arrive. Coarse shapes can sharpen in several steps.

In **Photogrammetry → Live status**, look for **Connected**, the amount
received and the **active** model count. A model can cover several blocks,
contain more than one detail level or be behind you. A high count alone
cannot tell you how sharp the street ahead will look.

![Photogrammetry off by default with Medium quality, automatic session storage and no separate download limit](imgs/3d-settings.png)

## Choosing detail

Start with **Medium**. Try **Low** if X-Plane struggles over cities. Try
**High** if you have room for more detail and a longer initial load.

| Quality | Near detail | Outer radius | Detail level | Visible cells | Graphics ceiling |
| --- | ---: | ---: | ---: | ---: | ---: |
| Low | 2 km | 8 km | 16 | 160 | 256 MiB |
| Medium | 3 km | 12 km | 20 | 400 | Automatic |
| High | 5 km | 20 km | 22 | 800 | Automatic |

**Custom** lets you change those five settings individually. Enter
distances in metres. Select **Apply** to save or **Revert** to discard
edits. Restart streaming when the settings window asks you to.

- **Near detail** sets how far out AutoOrtho first tries to sharpen buildings.
  Choose 500 to 6,000 m. It favours the direction of travel and can reach
  farther when caught up.
- **Outer radius** sets the range for the wider scene, from **Near detail**
  up to 30,000 m. A longer range means more ground to load. Actual
  coverage can shrink when resources run low.
- **Detail level** sets the finest detail to request. Choose 16, 18, 19,
  20, 21 or 22. Levels 21 and 22 are for the closest streets at low
  speed. Some places have no finer model.
- **Visible cells** sets a starting target of 50 to 2,000 areas.
  The target can grow as more graphics memory becomes available. One area
  can split into several models and several neighbours can share one model.
- **Graphics ceiling** limits the estimated graphics memory for these
  models. Enter 128 to 262,144 MiB or use 0 for **Automatic**.
  Automatic aims to keep 512 to 1,024 MiB free. X-Plane, satellite
  textures and other applications also use memory.

Two settings apply to every quality choice.

- **Session storage** is working space on the X-Plane drive under
  `Output/AutoOrthoPhoto`. **Automatic** uses one fifth of free space,
  with a minimum budget of 8 GiB and a maximum of 28 GiB. Files grow as
  models arrive. Set 1 to 100 GiB yourself or use 0 for **Automatic**.
- **Download ceiling** sets a limit between 1 and 1,000 Mbit/s for 3D traffic.
  **Automatic (no limit)** sets no separate cap. Enter 0 to return to it.
  AutoOrtho's overall download limit still applies. 3D work can slow down
  to let satellite imagery catch up.

## Reading Live status

Scroll to the bottom of **Settings > Photogrammetry** while streaming.
Some lines appear only after X-Plane connects or the first models arrive.

| Line | What it means |
| --- | --- |
| Status message | This shows the current task, a reason for waiting, or a download stop. |
| Building layer notice | This tells you which original scenery AutoOrtho can hide and whether a restart is needed. |
| Connected or Waiting for X-Plane | This shows the plugin connection, the protocol version used to talk to it and the 3D source. |
| Active, loading, load failures | These count models in X-Plane, models waiting to finish loading and failed loads. |
| Level 19+, 20+, 21+ and 22 | Each count includes models with at least some detail at that level or higher, so do not add the counts together. |
| Received, stored, in use | These show 3D data received, disk space used for session files and the part protected from cleanup. |
| Worker | This is the memory used by the 3D worker. |
| Estimated graphics | The first number estimates graphics memory used by models and the second is the current budget. |
| Frames over 50 ms | These frames took longer than one twentieth of a second and may have felt uneven. |
| Models ready, reused, skipped, errors | These count completed work, reuse, skipped work such as unavailable detail and errors during preparation. |
| FPS, p95, Last placement | These show frames per second, the time within which 95% of frames finished and the time for the latest model placement. |
| Building layers | These counts show how many building layers AutoOrtho reused from the cache, downloaded or scanned locally. |
| GitHub index or Built-in 3D map | This gives a coverage hint for the area, which AutoOrtho checks locally. |
| Coverage map ready for the next start | Close X-Plane, restart AutoOrtho and start streaming before reopening X-Plane. |

A retry countdown means a temporary wait. A [session stop](#how-long-will-it-keep-working)
means there will be no retry. Here is an example with models already loaded.

![Live status showing Google HTTP 403 and a session download stop with active models](imgs/3d-live-status.png)

## Saving 3D scenery between flights

Saving is optional and starts off. AutoOrtho can reuse complete models on a
return visit after checking the source and terrain. A change in coverage,
airport boundaries, lighting or detail can require another download.

1. Close X-Plane, stop streaming and let any cache tasks finish.
2. In **Settings**, tick **Show all settings**. In **Setup & Storage**,
   set **Disk cache soft limit** to at least 2 GiB on a local drive.
   In **Photogrammetry**, tick **Keep 3D scenery between flights**.
3. Choose **Cache limit**, leaving at least 1 GiB for imagery.
   Check the split and click **Apply**. Saving starts with the next session.

A 30 GiB cache with 5 GiB for 3D leaves 25 GiB for imagery. To keep the full
30 GiB for imagery, raise the total to 35 GiB. Reducing the imagery allowance
can remove older imagery. The 3D allowance still applies if automatic imagery
cleanup is off. Session storage on the simulator drive is separate.

**Saved 3D scenery** shows the split, space used and the amount kept.
While streaming, it can also show how many models were restored this
flight. Select **Open Cache Map** to see [where models are saved](#cache-map-for-saved-3d),
even when saving is off. Your pending settings stay unchanged.

A second visit still needs an internet connection. AutoOrtho checks the
current source before reusing models. Saving does not make an offline
copy of a city.

**Saved models expire after at most seven days**, even if kept or reused.
Expired files may take space until cleanup. If kept models fill the
allowance, stop keeping some areas or increase the allowance.

Turning off photogrammetry leaves the saved models in place. Clearing
**Keep 3D scenery between flights** and applying with the same cache folder
can prompt you to remove them. Cancel to keep the previous setting. Changing
folders leaves files in the old folder.

## Cache Map for saved 3D

In **Settings > Photogrammetry**, select **Open Cache Map** under
**Saved 3D scenery**. This opens **Flight Plan & Map** in **Scenery & Cache**
with **Colour by** set to **Saved 3D**. You can also choose this view
from **Flight Plan & Map** in the sidebar.

**Show Stored** fits the map to saved areas. The map is empty if no models
have been saved yet. While streaming, you can view the map but cannot
change the cache.

### Read the colours

Darker purple means more space used. Colour does not tell you how sharp
the buildings are. The legend shows the ranges present on the map.

| From light to dark | Saved model size in that area |
| --- | --- |
| Palest purple | Under 1 MiB |
| Light purple | 1 to under 10 MiB |
| Purple | 10 to under 100 MiB |
| Dark purple | 100 MiB to under 1 GiB |
| Deepest purple | 1 GiB or more |

A dashed pink outline marks an area with kept models. A blue outline
marks your selection. In **What's stored**, purple hatching marks tiles
that also contain saved 3D. Hover over an area for the model count,
size, detail range, last display time and any kept or expired models.
For example, **L16–L20** gives the lowest and highest stored levels.
Some streets may only have the lower level.

![Saved 3D map with smaller areas, purple size ranges, dashed kept areas and one selected area](imgs/3d-cache-map.png)

### Select an area

- Click a one-degree tile or drag a box. Hold **Ctrl** or **Shift** to
  add to the selection. Right-drag to pan and use the wheel to zoom.
  **Clear** clears the selection only.
- Zoom in until **Smaller areas** becomes available. Tick it to select
  squares of 1/32 degree for 3D only. The centre of a model determines
  which square it belongs to. The model can extend outside that square.
- For keyboard selection, open **Manage 3D > Select areas by coordinates**.
  Filter by coordinates or a displayed level. Select rows with **Ctrl**
  or **Shift** and choose **OK**. Tick **Choose smaller areas within the
  selected tiles** before **OK** to see a second list.

### Keep or remove models

Stop streaming, close X-Plane and let other cache tasks finish before editing.
Check the model count and size in each preview.

| Action | Effect |
| --- | --- |
| **Manage 3D > Keep saved 3D** | Protects eligible models already on disk from cleanup for space. It does not fetch missing models or extend their expiry. |
| **Manage 3D > Stop keeping 3D** | Removes protection. Files stay until cleanup, expiry or deletion. |
| **Manage 3D > Remove finer models** | Choose a level from 15 to 22. The preview shows what will go at that level and above, and how many coarser models will remain. |
| **Delete** or **Delete saved 3D** | Leave only **Saved 3D** checked to remove models and keep satellite imagery and scenery tiles. Select **Review** and check the final list before deleting. |
| **Preview with related models** | Recalculates the preview to include models outside the selection that depend on a selected model. If left on disk, they may need a new parent model before reuse. |

Deleting kept models needs a second confirmation. **Cancel** leaves them
alone. Deleted models can download again on a later flight. The tile
**Download** and **Stop Keeping** buttons manage scenery tiles, separately
from **Manage 3D**.

To clear all saved models, use **Settings > Show all settings > Setup &
Storage > Delete Cache**. Clear **Delete satellite imagery and its cache
files** and select **Delete saved 3D**. Check the size before confirming.
This leaves the session files in X-Plane alone.

## Hiding models during a flight

In **Settings**, turn on **Show all settings** and open **Advanced >
Photogrammetry**. **Show models while flying** is checked by default.
Uncheck it and select **Apply** to hide models and pause new 3D downloads.
Check it again and apply to resume. X-Plane may need a restart to bring
back its original buildings.

## Original buildings and night lighting

By default, AutoOrtho adds a scenery layer to hide original buildings and
trees in mapped 3D areas. This needs a coverage map when streaming starts.
If the map arrives later, the change takes effect the next time you start
streaming with X-Plane closed. AutoOrtho backs up `scenery_packs.ini` under
`Output/AutoOrtho Building Backups` before changing the order. Airport
buildings are protected. Higher-priority landmarks can still overlap.
**You may see bare imagery** beyond the loaded range, before models
arrive or if the service is unavailable.

To keep the originals, close X-Plane and stop streaming. In **Settings**,
turn on **Show all settings**, then select **Advanced → Photogrammetry →
Keep original buildings** and **Apply**. Start streaming before X-Plane
again. You may see both sets of buildings.

**Hide roads, street lamps and traffic** is off by default. It is in the
same **Advanced** group. Turn it on to hide X-Plane's roads in mapped
areas. Moving cars and street lamps disappear with them. Bridges, railways
and power lines can also disappear. Streets, parks and buildings may look
darker at night. Building and road settings affect mapped areas beyond the
visible models. Apply them with streaming stopped and X-Plane closed.

Night lighting comes on with dusk in X-Plane. AutoOrtho estimates lit
windows from the building surfaces. Some light patterns change as detail
arrives, and a model can appear without extra lighting. Compare the same
view by day to check whether the building itself is present.

## Known limits

- 3D scenery is made for low and slow VFR flights. On fast departures and
  climbs, detail near the aircraft arrives late. Satellite imagery goes first.
- It has not been flown in VR, with several X-Plane windows or on a graphics
  card with 8 to 12 GB. In VR and with several windows it costs more performance.
- A low sun just behind the aircraft can cause short stutters.
- Night lighting is an estimate. It is not a night photograph.
- Some landmarks overlap models, especially in higher-priority scenery packs.

## If something looks wrong

| What you see in the simulator or Live status | What to try |
| --- | --- |
| Plugin required, update required or waiting for X-Plane | Check the X-Plane folder. With streaming stopped and X-Plane closed, use the plugin button. After startup, check Plugin Admin and X-Plane's `Log.txt`. |
| Waiting for imagery or protecting simulator frame time | Let satellite imagery load and keep the camera steady. Resume normal time if paused or in replay. If slow frames persist, try Low or a shorter outer radius. |
| Flat blocks, gaps or buildings that float or sink | Try another block outside the airport. Coverage, shorelines and steep terrain can cause gaps. Check whether the problem persists as sharper models arrive. |
| Duplicate buildings | Check **Live status**. Once the coverage map is ready, close X-Plane and restart AutoOrtho. Clear **Keep original buildings** if selected, then start streaming before reopening X-Plane. Some landmarks can still appear twice. |
| Google scenery temporarily unavailable | Wait for the retry shown in Live status. If it says **3D downloads stopped for this session**, a refusal such as HTTP 403 has stopped new 3D requests. Satellite streaming can continue. |
| No buildings after hiding models | Hiding pauses new 3D downloads after **Apply**. Turn **Show models while flying** back on under **Advanced > Photogrammetry** and apply. The original buildings may need a fresh start as described below. |

To return to satellite imagery alone, close X-Plane, stop streaming,
clear **Enable photogrammetry on the next streaming start** and click
**Apply**. Start streaming again before opening X-Plane. You can also
choose **Remove plugin** while both are stopped.

If you report a problem, note the location, time, view, quality setting and
first status message. Save a screenshot and the relevant log lines before
the next session. Review them for personal details and paths before sharing.
