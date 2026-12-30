# Windows photogrammetry flight checks

**Developer page.** For installation, streaming order, settings and troubleshooting, see
[3D scenery in X-Plane 12](photogrammetry.md). This page preserves the
Windows test routes and observations from the earlier flight builds.
Recorder instructions and measurements below refer to those builds.

## Saving 3D scenery between flights

See [setting up and managing Saved 3D](photogrammetry.md#saving-3d-scenery-between-flights).

## Reducing duplicate buildings

### Hiding X-Plane's own buildings

See [the building layer, startup order and limits](photogrammetry.md#original-buildings-and-night-lighting).

## Photogrammetry after dark

See [how night lighting works](photogrammetry.md#original-buildings-and-night-lighting).
Compare a steady view at dusk and in daylight, keeping the weather and
camera position the same.

## A five-minute first check

Use a region covered by your existing satellite scenery. The reference view is Midtown Manhattan, near **40.7484° N, 73.9857° W**, in daylight. A low, slow helicopter flight or free camera roughly 1,000–1,500 ft above ground works well. Stay outside airport boundaries. Keep the simulator running in real time. Pause and replay suspend new models.

| When | What to look for |
| --- | --- |
| First minute | Hold a steady view. In **Photogrammetry → Live status**, look for a connection, terrain sampling, network activity and a rising active count. Satellite loading can delay the first object. |
| Minutes 2–3 | Slowly pass the Empire State Building, turn toward a river and come back. Watch the bases of buildings, road and water levels, bridges, texture seams, overlap with default buildings, stutters and satellite sharpness. Coarse objects should remain until a replacement is ready. |
| Minute 4 | Clear **Show models while flying** and select **Apply**. The 3D models should disappear while imagery keeps working. Recheck it and select **Apply**. Watch the active and reused counts. |
| Minute 5 | Hold the same view again. Note the active count, any load failures, FPS, p95 frame time and what changed. A screenshot of the scene and the status panel helps locate issues. |

Watch for a change in building height as detail arrives. In the Manhattan test using the installed elevation raster, the estimated vertical error at the 95th percentile was **2.27 m at coarse detail** and **1.66 m at high detail**. The target is 2 m. The simulator's loaded terrain can differ from that raster. If a building floats or sinks, record the location and whether the problem changes when the sharper version arrives.

For a performance comparison, repeat the same route with the feature disabled. Match the aircraft, camera, graphics settings, weather and satellite cache state. An isolated frame-time number cannot establish the cost of the new feature.

## Repeat the MMMX check

If the first Google 3D request returns HTTP 403, the worker has not
reached the location lookup. Moving the camera, switching airports or
changing detail will not help that session. Keep the first message and
the flight report. Satellite streaming can continue. Wait for source
access to be resolved before another live comparison.

Use the revised Windows build and its matching plugin. Close X-Plane
and stop streaming. In **Settings → Photogrammetry**, update the plugin
only if prompted. For the selective detail flight, choose **Custom** and
set **Detail level** to **22** before streaming. Keep the other limits,
satellite source, scenery packs, daylight and screen resolution unchanged.
**Low** stops at level 16, **Medium** at 20 and **High** at 22.

Areas near the aircraft split into smaller models that sharpen step by
step, the closest first. Levels 21 and 22 appear within about 200 m. A
level 22 model can still include lower-detail areas. Watch the **Live status** counts as the camera approaches. Previously
loaded models can stay visible while you turn, when there is little coverage
or when satellite imagery needs the resources.

For a recorded run, start the recorder before streaming and leave it
open until you close AutoOrtho. A satellite trace contains local file
names and aircraft positions. Keep it private. It cannot reconstruct
where a free camera was pointing. Note the local time and keep
matching screenshots of the view and **Live status**. A few minutes
of steady flight after loading helps separate startup from steady
rendering.

1. Start at **MMMX, T2 Gate 71**. Let the satellite load finish. Leave the
   sim unpaused and use a free camera. The airport interior is protected.
2. Begin with the **whole district**. Put the free camera near
   **19.43251° N, 99.08642° W**, roughly **200 m above ground**.
   Face **020°**, looking **18° down**, with a horizontal field of view
   near 70°. Keep the Camino Real hotel (19.43544° N, 99.08530° W)
   low in the picture so the streets and hill behind it are visible.
   Hold for 30 seconds. Save an early screenshot and a settled one.
   Check the buildings on both sides for missing faces, floating panels
   and blurry walls. Turn roughly 90° away and back. Repeat after
   holding the new heading for a few seconds. Note any loss of detail.

   For the close-up, move to roughly **19.43458° N, 99.08572° W**, about
   **37 m above the ground** (120 ft in the recorded scene). Face **020°**,
   looking **20° down**, with about 70° horizontal field of view. Fit the
   base and roof in the same frame. Check the white storefronts on the left,
   the pink canopy on the right and the pavement below them. Keep the view
   steady for 20–30 seconds and save a screenshot after detail settles.
   Check whether the building moves vertically as it sharpens.

3. Move northwest to roughly **19.44357° N, 99.09119° W**, an area where
   the previous flight mixed coarse and detailed tiles. Cross back slowly.
   Watch for gaps and height jumps. The detail boundary can move with the
   camera. Note the local time of any defect.
4. From a fixed viewpoint, clear **Show models while flying** and select
   **Apply**. Take a matching screenshot, then restore the setting. This
   separates scenery already present from the streamed models. Return
   to the same view and check for temporary coarse replacements.
   Hiding the models leaves the worker running. Use a separate flight
   with the feature disabled for a performance control.
5. The MMMX25 recorder includes `district-samples.csv` with up to
   16 projected blocks per sample. A level of zero means the simulator
   had no acknowledged model for that block at that sample. A higher
   level describes the finest part of the acknowledged model. Use the
   screenshots to assess how much of it looked sharp.
6. If requests stop, record the first message and time. Leave satellite
   streaming alone. After shutdown preserve the current log and its
   rotations before another run. The revised diagnostics record the first
   provider refusal, request categories, startup timings and active texture
   sizes. There is no need to change the imagery cache or scenery order.

## Stopping or reverting

See [troubleshooting and returning to imagery alone](photogrammetry.md#if-something-looks-wrong).
Keep the original recording, logs and captures private.
