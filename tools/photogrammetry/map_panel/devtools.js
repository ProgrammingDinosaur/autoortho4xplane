"use strict";

browser.devtools.panels.create("AutoOrtho", "map.svg", "panel.html").then(panel => {
    let visible;
    panel.onShown.addListener(win => { visible = win; });
    panel.onHidden.addListener(() => {
        visible?.stopMapCapture?.();
        visible = undefined;
    });
});
