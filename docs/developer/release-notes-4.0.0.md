# AutoOrtho Continued 4.0.0

So, what happened to 3.6.0?

In 3.5.0 I mentioned that for 3.6.0 I was going to work on performance over areas you hadn't flown over before. Well, I did, but I figured being able to fly over your house and actually see your house in 3D deserved a version bump hehe.

**AutoOrtho can now stream photogrammetry from Google Earth into X-Plane 12!**

<img alt="A light aircraft flying over the Seine and the Eiffel Tower in X-Plane 12" src="https://raw.githubusercontent.com/ProgrammingDinosaur/autoortho4xplane/f372f2c4f7a7c6bef8b20e29cbc6f7451529b45e/docs/imgs/release-4.0.0/paris.jpg" />

*Paris at sunset. Flight screenshots in these notes are from 4.0.0 test builds using Google Earth 3D data.*

For those of you who mostly fly airliners and are wondering what good this does you at FL350, all the performance improvements I had planned for 3.6.0 are included in this release. You don't need to enable photogrammetry or install the plugin to get them.

## ⚠️ Important ⚠️

- **Photogrammetry is off by default.** This is the first version with photogrammetry, so expect some issues. I've only been able to fly with it on Windows. The Linux and macOS builds include it as well, so if you try it on either of them please let me know how it goes.
- **Please keep an eye on your data usage.** In 17 minutes flying over Mexico City I downloaded **25.7 GB** just for photogrammetry. If you have a data cap please check the **Download ceiling** setting before enabling it. By default there's no limit.
- It also writes quite a bit to disk. On an earlier build I had 21 GB of writes in a 15 minute flight. **Session storage** on Automatic uses 20% of the free space on your X-Plane drive, with a minimum of 8 GiB and a maximum of 28 GiB. That's how much space it can use at a time. It can write considerably more during a flight.
- **I can't guarantee how long this will work.** AutoOrtho requests the scenery the same way the Google Earth website does. Google can change this at any time. If Google returns a 403, AutoOrtho stops downloading 3D scenery for the rest of that session. Your orthos will continue to load normally. You don't need an API key. Requests to Google include the area you're looking at and may include your departure area.
- If you're updating from 3.4.3 or older please read the Important section of the [3.5.0 release notes](https://github.com/ProgrammingDinosaur/autoortho4xplane/releases/tag/3.5.0) regarding the cache migration.

## Main changes

### Photogrammetry

Up until now you could fly over a city with AutoOrtho, follow the streets you know, get to your house and find a generic X-Plane building on top of it. If the area has 3D coverage in Google Earth you can now see the actual buildings, bridges, trees, etc. as well.

**How do I enable it?**

1. With X-Plane closed and streaming stopped, check that you have the right **X-Plane folder** selected in **Settings > Essentials**.
2. Go to **Settings > Photogrammetry** and click **Install plugin**. If you've been testing photogrammetry please **update the plugin** as well. The plugin and AutoOrtho versions need to match.
3. Check **Enable photogrammetry on the next streaming start** and click **Apply**. I'd leave **Quality** on **Medium** for your first flight.
4. Click **Start Streaming** and wait for AutoOrtho to start **before opening X-Plane**.

<img alt="Photogrammetry enabled for the next streaming start with Medium quality and automatic storage" src="https://raw.githubusercontent.com/ProgrammingDinosaur/autoortho4xplane/f372f2c4f7a7c6bef8b20e29cbc6f7451529b45e/docs/imgs/release-4.0.0/settings.png" />

**Why do I have two sets of buildings?** X-Plane decides which buildings to load when it loads the scenery. The first time you run AutoOrtho the coverage map might still be downloading by then. Once it's ready, close X-Plane, restart AutoOrtho, start streaming and then open X-Plane again.

I'd suggest taking a Cessna or a helicopter for a spin over Mexico City. Fly a bit away from the airport and give it a few seconds unpaused. The buildings closest to you should start getting sharper and you'll see the rest of the city load progressively. You can see what's being downloaded and what's holding it up under **Photogrammetry > Live status**.

**What happens to my scenery?**

AutoOrtho hides the default buildings and trees where there's photogrammetry. Airports and helipads are left alone. I also wanted to keep X-Plane's custom landmarks. For example if you fly over Paris you'll still see X-Plane's Eiffel Tower, but the buildings around it come from Google Earth. In Rio, Christ the Redeemer comes from Google Earth as well.

<img alt="Christ the Redeemer above the forest and buildings of Rio de Janeiro" src="https://raw.githubusercontent.com/ProgrammingDinosaur/autoortho4xplane/f372f2c4f7a7c6bef8b20e29cbc6f7451529b45e/docs/imgs/release-4.0.0/rio.jpg" />

*Rio de Janeiro, looking towards Christ the Redeemer.*

This got a bit more complicated as some of X-Plane's landmark packages also include generic buildings. In cities like St. Louis and Los Angeles AutoOrtho replaces those wherever it can hide the whole building without affecting a nearby helipad.

Roads, street lamps and traffic are enabled by default. If you see cars driving through buildings, check **Show all settings** and go to **Advanced > Photogrammetry**. There you can **Hide roads, street lamps and traffic** or **Keep original buildings**.

If you want to temporarily hide the 3D scenery while flying, uncheck **Show models while flying** in the same section and click **Apply**. This also pauses 3D downloads. Check it again and apply to resume. You may need to restart X-Plane to get its original buildings back.

<img alt="The Advanced photogrammetry settings for model visibility, original buildings and roads" src="https://raw.githubusercontent.com/ProgrammingDinosaur/autoortho4xplane/f372f2c4f7a7c6bef8b20e29cbc6f7451529b45e/docs/imgs/release-4.0.0/advanced.png" />

**And at night?**

Google Earth's imagery is taken during the day so AutoOrtho adds lighting to windows, streets and landmarks, as well as the red lights on top of towers. Which windows are lit and what colour they are is an approximation.

<img alt="Lit windows and red tower lights over Lower Manhattan at night" src="https://raw.githubusercontent.com/ProgrammingDinosaur/autoortho4xplane/f372f2c4f7a7c6bef8b20e29cbc6f7451529b45e/docs/imgs/release-4.0.0/new-york-night.jpg" />

*New York City at night.*

### Performance with photogrammetry enabled

All of the following tests were done on my PC (Ryzen 9 9950X3D, 192 GB RAM, RTX 5090 32 GB, 1 Gbit/s internet). I'd be particularly interested in seeing how this runs on GPUs with 8 to 12 GB of VRAM.

Here's how long it took to load Mexico City on Medium with an empty 3D cache on an earlier test build. At level 19 you can already make out individual houses and trees.

| After | Within 1 km, level 19 or finer | 1 to 3 km, level 19 or finer | 3 to 6 km, any 3D | 6 to 12 km, any 3D |
|---|---|---|---|---|
| 15 s | 97% | 6% | 61% | 0% |
| 30 s | 100% | 39% | 97% | 69% |
| 60 s | 100% | 91% | 98% | 82% |
| 120 s | 100% | 100% | 98% | 95% |

On a separate 17 minute flight over Mexico City with the settings for this release I averaged **65 FPS** while recording the flight. From the second minute onwards, 98% of what I could see within 3 km was at level 19 or higher. I had 3 frames over 50 ms, 2 of them right at the start.

How much does that cost in FPS? On an earlier build I flew the same 10 minute flight twice. X-Plane averaged **15.4 ms per frame with its own buildings and 15.2 ms with photogrammetry**. That's pretty much the same on my PC. Of course your mileage will vary, especially with less VRAM or a slower connection.

AutoOrtho gives priority to your orthos. If it's falling behind downloading imagery or you're running out of CPU it'll slow down photogrammetry. It also tries to leave between 0.5 and 1 GB of VRAM free by removing detail further away from you first.

### Do I have to download the whole city every time I fly?

Check **Keep 3D scenery between flights** to see the **Cache limit** setting and choose how much of your disk cache to use for photogrammetry. Saving is off by default. You can see what you have saved, keep an area or remove it from the **Cache Map**. Models expire after a maximum of 7 days and you'll still need an internet connection.

<img alt="Cache Map showing saved 3D models in purple and kept areas with dashed outlines" src="https://raw.githubusercontent.com/ProgrammingDinosaur/autoortho4xplane/f372f2c4f7a7c6bef8b20e29cbc6f7451529b45e/docs/imgs/3d-cache-map.png" />

I flew each of these routes twice, starting with an empty 3D cache. Zermatt was on a build close to this release and Rio on an earlier one.

| Downloaded for 3D scenery | First visit | Second visit |
|---|---|---|
| Zermatt, about four minutes | 3.3 GB | 1.2 GB |
| Rio de Janeiro, about six minutes | 7.0 GB | 0.8 GB |

On my connection the second flight didn't load any faster. In fact in Zermatt I had fewer buildings for the first couple of minutes, although the highest detail loaded just as quickly. The biggest difference for me was downloading 800 MB instead of 7 GB flying over Rio a second time.

I've added a [photogrammetry guide](https://github.com/ProgrammingDinosaur/autoortho4xplane/blob/f372f2c4f7a7c6bef8b20e29cbc6f7451529b45e/docs/photogrammetry.md) with all the settings, how to use the Cache Map and what to check if you're having issues.

### What was supposed to be 3.6.0

In 3.5.0 if you flew from A to B, landed, turned around and flew back to A, the return flight was where you'd notice most of the performance improvements. On your way to B, assuming you hadn't flown there before, AutoOrtho still had to build most of the textures as X-Plane requested them.

AutoOrtho was already downloading imagery ahead of you. The problem was that even if I had all the images downloaded, X-Plane still had to wait for AutoOrtho to put them together and compress them into a DDS.

AutoOrtho now also **builds the texture levels ahead of the aircraft**. This is enabled by default.

I replayed the same texture requests from a recorded flight twice on each version, with the same settings, an empty cache and photogrammetry disabled.

**Loading screen and first few minutes at the gate**

| | 3.5.0 | 4.0.0 |
|---|---|---|
| Total wait across texture reads | 189 s and 904 s | 46 s and 52 s |
| CPU time | 110 s and 118 s | 77 s and 78 s |
| Written to disk | 2.2 GiB | 1.2 GiB |
| Longest single wait | 0.4 s and 1.0 s | 1.0 s and 1.1 s |

Before anyone asks, no, I didn't spend 904 seconds looking at the loading screen. X-Plane reads several textures at the same time and the table adds up the time spent waiting on each of those reads. The imagery server also seems to have been particularly slow on that run.

**Takeoff and climb to about 5,000 m (8 minutes)**

| | 3.5.0 | 4.0.0 |
|---|---|---|
| Median texture read | 24 and 26 ms | 1.6 and 1.7 ms |
| Total wait across texture reads | 62 s and 149 s | 42 s and 190 s |
| CPU time | 89 s and 98 s | 68 s and 80 s |
| Written to disk | 3.0 GiB | 1.1 GiB |

Here's where I noticed the biggest difference. In both runs with 4.0.0 AutoOrtho answered half of X-Plane's texture reads in under 2 ms. In 3.5.0 the median was 24 ms on one run and 26 ms on the other.

<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ProgrammingDinosaur/autoortho4xplane/f372f2c4f7a7c6bef8b20e29cbc6f7451529b45e/docs/imgs/release-4.0.0/climb-dark.png" /><img alt="During the climb, median texture reads and CPU time fell in both runs. Total wait fell in one run and rose in the other." src="https://raw.githubusercontent.com/ProgrammingDinosaur/autoortho4xplane/f372f2c4f7a7c6bef8b20e29cbc6f7451529b45e/docs/imgs/release-4.0.0/climb-light.png" /></picture>

**So why did the total wait go up to 190 seconds on the second run?** The imagery server took over 3 times as long per image as it did on the 42 second run. AutoOrtho can build the textures ahead of you as long as it has the imagery to do so.

CPU time and disk writes went down in both tests. The longest individual wait during loading didn't improve and in one comparison peak RAM usage went up from 1.7 to 2.1 GiB.

## Known limits

- **Photogrammetry was tuned for low and slow VFR flights.** Taking off in a jet you'll probably outrun the higher detail scenery, especially while AutoOrtho is busy loading your orthos.
- You can get stutters and occasionally a short freeze loading a new area over a large city. With the sun low behind you, buildings quite far behind the aircraft can still cast shadows into view. On longer test flights I saw about 5 frames over 50 ms every 10 seconds in those conditions.
- I haven't flown with photogrammetry in VR, with multiple X-Plane windows or on an 8 to 12 GB GPU yet. Expect a bigger performance hit in VR and with multiple views.
- Coverage depends on Google Earth. Some towns have no coverage and even in large cities there are blocks that are flat or blurry in Google Earth itself. In two areas in Paris, one right next to the Eiffel Tower, you'll see X-Plane buildings filling in those gaps.
- You may see X-Plane's terrain poking through on steep hills, seams along the water and rough looking bridges, piers and masts up close. In Washington the lawn west of the Washington Monument sits a few metres too high and with streamed scenery the Lincoln Memorial may float slightly.
- Buildings with rooftop helipads can be missing. Some generic towers in landmark packages are still there, for example the Bonaventure Hotel in Los Angeles.
- Distant buildings change detail as you fly. If you quickly look behind you some towers may appear grey for 1 to 3 seconds.

## Full Changelog

**Photogrammetry**

- Added Google Earth photogrammetry for X-Plane 12 and plugin installation, update and removal from AutoOrtho.
- Added Low (8 km), Medium (12 km), High (20 km) and Custom quality settings, Live status, session storage and a separate download limit.
- Added night lighting, handling of X-Plane landmarks and options to keep original buildings or hide roads, street lamps and traffic.
- Added optional 3D caching and support for managing it from the Cache Map.
- Combined smaller models so X-Plane has fewer objects to draw. Models outside your view are skipped when their shadows can't reach it either.

**Performance**

- Added texture building ahead of the aircraft and around the departure airport while X-Plane loads.
- Smaller mipmaps are built in one go. For the highest resolution mipmap AutoOrtho prepares a few rows ahead of what X-Plane is reading.
- Reduced disk writes by completing cached textures in place and avoiding duplicate copies of imagery already saved in finished mipmaps.
- Moved more file and folder lookups to the native library on Windows and reduced the amount of data read from streamed DSFs.
- Changed the base imagery kept for distant scenery from ZL12 to ZL13. Existing ZL12 settings are updated automatically.

**Fixes**

- Fixed AutoOrtho losing track of the aircraft for most of a flight if X-Plane split its replies into several packets. This also caused prefetch to stop working.
- Fixed textures staying blurry after an image download timed out. AutoOrtho now retries the download and repairs the texture.
- Fixed lower resolution imagery being stretched and saved to the cache when the requested imagery was late.
- Added checks for incomplete or incorrectly sized fallback images.
- Fixed changes to the CPU limit while flying being ignored by work already in progress and texture repairs.
- Added checks that files belong to AutoOrtho before moving or deleting them, including when you've moved your cache.

Thanks to everyone who's been sending in logs and performance reports. If you try photogrammetry I'd love to know where you flew, what hardware you're using and how it ran for you :)

*** If you run into any issues please open an issue and attach your `autoortho.log`, the performance report (Diagnostic tab) and any files under `.autoortho-data\crashes`. For photogrammetry issues please include a screenshot, the location, time of day, quality setting and what you see in Live status so I can try to reproduce it.
