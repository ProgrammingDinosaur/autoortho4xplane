/* A capture only runs after an explicit click and a navigation to the map.
 * Never initiate or retry a request. Keep nothing after the panel closes.
 */
"use strict";

function createMapPanel(geo, network, render, save) {
    const limit = 30000;
    const maxBytes = 96 * 1024 * 1024;
    let state;

    function update() {
        const s = state;
        render({
            recording: s.armed, ready: s.ready, tiles: s.tiles.size,
            pending: s.pending, filled: s.filled, missing: s.missing.size,
            error: s.error, message: s.message,
            canSave: !s.error && !s.pending && s.filled > 0 && !s.armed
        });
    }

    function pause(message) {
        network.onRequestFinished.removeListener(receive);
        network.onNavigated.removeListener(navigate);
        state.armed = state.ready = false;
        state.message = message || "Paused. Save the current map or resume in this tab.";
        update();
    }

    function fail(message) {
        state.error = true;
        pause(message);
    }

    function reset() {
        if (state) pause();
        state = {
            armed: false, ready: false, tiles: new Map(), missing: new Map(),
            groups: new Map(), pending: 0, filled: 0, bytes: 0, error: false,
            message: "Ready. Start here, then reload the coverage map in this tab."
        };
        update();
    }

    function start() {
        if (state.error || state.armed || state.pending) return;
        state.armed = true;
        network.onNavigated.addListener(navigate);
        state.message = "Waiting for the map. Reload the published viewer in this tab.";
        update();
    }

    function navigate(url) {
        if (!state.armed) return;
        if (!geo.isViewer(url)) {
            pause("Stopped outside the viewer. Open the direct coverage map and start again.");
            return;
        }
        if (!state.ready) {
            state.ready = true;
            network.onRequestFinished.addListener(receive);
        }
        state.message = "Reading completed map responses. Pan or zoom in Firefox, then pause.";
        update();
    }

    function include(s, item, key, faces) {
        const id = item.cell.join("/");
        if (!s.groups.has(key)) s.groups.set(key, s.groups.size);
        const record = [...item.cell, item.when, s.groups.get(key), faces];
        if (faces === null) {
            if (!s.tiles.has(id)) s.missing.set(id, record);
        } else {
            const old = s.tiles.get(id);
            if (old && JSON.stringify(old[5]) !== JSON.stringify(faces)) {
                fail("Two versions of a tile disagree. Clear and start a fresh map.");
                return;
            }
            const edition = Math.floor((item.when - 39600) / 86400);
            if (s.edition !== undefined && s.edition !== edition) {
                fail("The capture crossed the daily map update. Clear and start again.");
                return;
            }
            s.edition = edition;
            s.missing.delete(id);
            if (old) {
                old[3] = Math.max(old[3], item.when);
            } else {
                s.bytes += JSON.stringify(record).length + 1;
                if (faces.length) ++s.filled;
                s.tiles.set(id, record);
            }
        }
        if (s.tiles.size + s.missing.size > limit || s.bytes > maxBytes) {
            fail("This map is too large. Clear and save smaller areas separately.");
        }
    }

    async function receive(entry) {
        const s = state;
        if (!s.armed || !s.ready || s.error) return;
        let item;
        try { item = geo.match(entry); }
        catch { fail("Unrecognized map coordinates. Clear and check the viewer version."); return; }
        if (!item) return;
        if ([401, 403, 429].includes(entry.response?.status)) {
            pause("The map service declined a request. Capture stopped. No retry was made.");
            return;
        }
        if (s.pending >= 96) {
            pause("Too many unfinished responses. Wait for the current map before resuming.");
            return;
        }
        ++s.pending;
        update();
        try {
            const [key, faces] = await Promise.all([geo.groupKey(item.group), geo.read(entry, item)]);
            if (state === s && !s.error) include(s, item, key, faces);
        } catch {
            if (state === s) fail("The map layer or its geometry could not be verified. Clear to restart.");
        } finally {
            --s.pending;
            if (state === s) update();
        }
    }

    function exportFile() {
        const s = state;
        if (s.error || s.armed || s.pending || !s.filled) return;
        const tiles = [...s.tiles.values(), ...s.missing.values()];
        const content = JSON.stringify({format: "ao-3d-surface-v1", dataset: geo.dataset, tiles});
        const file = new Blob([content], {type: "application/octet-stream"});
        const name = "autoortho-map-" + Date.now() + "-" + file.size + ".aomap";
        save(file, name);
        s.message = "Save " + name + " in the folder shown by the builder.";
        update();
    }

    reset();
    return {start, pause, reset, exportFile};
}

if (typeof module !== "undefined") module.exports = createMapPanel;
