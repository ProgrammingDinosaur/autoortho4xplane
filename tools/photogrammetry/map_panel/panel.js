"use strict";

const el = id => document.getElementById(id);
let recording = false;
function render(state) {
    recording = state.recording;
    for (const name of ["tiles", "filled", "missing", "pending"]) {
        el(name).textContent = state[name].toLocaleString();
    }
    el("mode").textContent = state.error ? "Check map" : recording ?
        (state.ready ? "Reading" : "Waiting") : state.pending ? "Finishing" : state.tiles ? "Paused" : "Idle";
    el("mode").className = state.error ? "error" : recording ? "active" : "";
    el("status").textContent = state.message;
    el("status").className = state.error ? "error" : "";
    el("toggle").textContent = recording ? "Pause" : state.tiles ? "Resume" : "Start";
    el("toggle").disabled = state.error || (!recording && state.pending > 0);
    el("save").disabled = !state.canSave;
    el("reset").disabled = recording || !(state.tiles || state.pending || state.missing || state.error);
}

function saveMap(file, name) {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(file);
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 60000);
}

const capture = createMapPanel(MapGeometry, browser.devtools.network, render, saveMap);
el("toggle").onclick = () => recording ? capture.pause() : capture.start();
el("save").onclick = () => capture.exportFile();
el("reset").onclick = () => {
    if (window.confirm("Clear this map from memory? Saved files will stay on your PC.")) capture.reset();
};
window.stopMapCapture = () => {
    if (recording) capture.pause("Paused while this panel was hidden. Resume and reload to read more.");
};
document.addEventListener("visibilitychange", () => {
    if (document.hidden) window.stopMapCapture();
});
window.addEventListener("pagehide", window.stopMapCapture);
