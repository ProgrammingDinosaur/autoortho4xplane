# First Windows flight with photogrammetry

Use X-Plane 12 on Windows x64 and the matching AutoOrtho build. The feature starts **off**. No Google API key, Bing 3D, MSFS or XPME installation is needed. Keep your existing satellite source and settings for the first flight.

## Before the flight

1. Close X-Plane. Quit any other copy of AutoOrtho. Leave a running benchmark alone and wait until it finishes.
2. Open the **Open Settings** shortcut in the test folder. You can also launch `autoortho.exe --configure`. The application uses your normal AutoOrtho profile. Keep the executable beside its `ao_files` folder.
3. In **Settings → Essentials**, verify the X-Plane folder and your existing installed scenery. Go to **Settings → Photogrammetry** and check the displayed path. Select **Install plugin** or **Update plugin**. Only the separate `Resources/plugins/AutoOrthoPhoto` folder belongs to this feature.
4. Select **Enable photogrammetry on the next streaming start**. Leave **Show models while flying** checked and choose **Medium**. Select **Apply**.
5. On **Home**, choose **Start streaming**. Once the mounts are ready, start X-Plane. Keep other photogrammetry add-ons off for the comparison.

## A five-minute first check

Use a region covered by your existing satellite scenery. The reference view is Midtown Manhattan, near **40.7484° N, 73.9857° W**, in daylight. A low, slow helicopter flight or free camera roughly 1,000–1,500 ft above ground works well. Stay outside airport boundaries. Keep the simulator running in real time. Pause and replay suspend new models.

| When | What to look for |
| --- | --- |
| First minute | Hold a steady view. In **Photogrammetry → Live status**, look for a connection, terrain sampling, network activity and a rising visible count. Satellite loading can delay the first object. |
| Minutes 2–3 | Slowly pass the Empire State Building, turn toward a river and come back. Watch the bases of buildings, road and water levels, bridges, texture seams, overlap with default buildings, stutters and satellite sharpness. Coarse objects should remain until a replacement is ready. |
| Minute 4 | Clear **Show models while flying** and select **Apply**. The 3D models should disappear while imagery keeps working. Recheck it and select **Apply**. Watch the visible and reused counts. |
| Minute 5 | Hold the same view again. Note the visible count, any load failures, FPS, p95 frame time and what changed. A screenshot of the scene and the status panel helps locate issues. |

Watch for a change in building height as detail arrives. In the Manhattan test using the installed elevation raster, the estimated vertical error at the 95th percentile was **2.27 m at coarse detail** and **1.66 m at high detail**. The target is 2 m. The simulator's loaded terrain can differ from that raster. If a building floats or sinks, record the location and whether the problem changes when the sharper version arrives.

For a performance comparison, repeat the same route with the feature disabled. Match the aircraft, camera, graphics settings, weather and satellite cache state. An isolated frame-time number cannot establish the cost of the new feature.

## Stopping or reverting

Before ending the session, clear **Show models while flying**, select **Apply** and wait until the visible and loading counts reach zero. Then quit X-Plane and stop streaming. This lets the worker confirm file releases. Enable **Show models** again before the next 3D flight. If you exit unexpectedly, unconfirmed files can stay under `Output/AutoOrthoPhoto` until a later successful connection reconciles them.

To return to imagery only, disable photogrammetry and select **Apply**. With X-Plane closed and streaming stopped, select **Remove plugin**. The test build leaves other plugins, installed scenery and the imagery cache under their usual owners. No exclusion pack is required. Some existing buildings may overlap the models.

## If no detail appears

| Status | Check |
| --- | --- |
| Plugin required or update required | Verify the X-Plane folder, close the simulator, stop streaming and use the plugin button in this build. |
| Waiting for X-Plane | Confirm AutoOrtho Photogrammetry appears in X-Plane's Plugin Admin and the flight has finished loading. Check `Log.txt` for a loader or object error. |
| Waiting for imagery | Allow startup and pending satellite repairs to finish. A missing mount report, unsupported downloader or resource limit can also hold new work. |
| Protecting simulator frame time or approach | Let the frame rate settle or move clear of takeoff and landing. Try **Low** on the next comparison. |
| No coverage, protected airport, uncertain fit or missing terrain | Try the reference view. The worker skips unsafe geometry. A sparse terrain grid can miss narrow shorelines. |
| Google unavailable or requests stopped | Leave satellite streaming in place. A denial stops new Google 3D requests for this session. There is no key to fill in. |

Keep X-Plane's `Log.txt` and the latest AutoOrtho logs under `%USERPROFILE%\.autoortho-data\logs` available before another run rotates them. Diagnostics record timings and counts. Review logs for personal paths before sharing.

## Data and limits

The worker requests Google Earth cells corresponding to the camera area over HTTPS. Those requests reveal the area being viewed and your network address. This source is undocumented and can change. A working keyless request does not establish public-release or redistribution rights. See the [Google Earth additional terms](https://www.google.com/help/terms_maps-earth/). Use the source only where permitted.

New models share spare bandwidth up to 16 Mbit/s. Session storage defaults to a separate 8 GiB ceiling on the simulator drive. It grows as needed. The worker writes converted OBJ8 and DDS files for X-Plane and keeps raw provider responses in memory. No Google scenery ships in the build. The default Windows gate covers this manual flight test. Linux and macOS testing are deferred.
