/* Replay only synthetic DevTools events. No browser or network. */
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const root = path.join(__dirname, "map_panel");
const source = name => fs.readFileSync(path.join(root, name), "utf8");
const input = JSON.parse(fs.readFileSync(0, "utf8"));

function event() {
    const listeners = new Set();
    return {
        addListener: fn => listeners.add(fn),
        removeListener: fn => listeners.delete(fn),
        async send(arg) {
            for (const fn of Array.from(listeners)) await fn(arg);
        },
        size: () => listeners.size
    };
}

const network = {onNavigated: event(), onRequestFinished: event()};
const panel = {onHidden: event(), onShown: event()};
const panels = {async create(name, icon, page) {
    assert.equal(name, "AutoOrtho");
    assert(source(icon) && source(page));
    return panel;
}};
const ui = {};
let file, name;
const doc = {
    getElementById(id) { return ui[id] ??= {}; },
    addEventListener() {},
    createElement(tag) {
        assert.equal(tag, "a");
        return {
            click() { name = this.download; }, remove() {}
        };
    },
    body: {appendChild() {}}
};
const window = {addEventListener() {}, confirm() { return true; }};
const ctx = vm.createContext({
    crypto: require("node:crypto").webcrypto, TextEncoder, Blob, atob, btoa,
    browser: {devtools: {network, panels}}, window, document: doc,
    URL: {createObjectURL(blob) { file = blob; return "blob:mock"; }, revokeObjectURL() {}},
    setTimeout(fn) { fn(); }
});

function response(item, extra = {}) {
    return {...item, getContent: async () => [item.response.content.text, item.response.content.mimeType],
            ...extra};
}

async function main() {
    const manifest = JSON.parse(source("manifest.json"));
    assert(!manifest.permissions && !manifest.host_permissions && !manifest.background);
    assert(manifest.content_security_policy.extension_pages.includes("connect-src 'none'"));
    for (const page of [manifest.devtools_page, "panel.html"]) {
        for (const [, filename] of source(page).matchAll(/<script\b[^>]*\bsrc="([a-z]+\.js)"/g)) {
            vm.runInContext(source(filename), ctx);
        }
    }
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(panel.onShown.size(), 1);
    await panel.onShown.send(window);
    const nav = network.onNavigated;
    const done = network.onRequestFinished;
    const click = id => { assert(!ui[id].disabled, id); ui[id].onclick(); };
    async function arm() {
        click("toggle");
        assert.equal(done.size(), 0);
        await nav.send(input.viewer);
        assert.equal(done.size(), 1);
    }
    assert.equal(done.size(), 0);
    click("toggle");
    await nav.send(input.viewer.replace(".app/", ".app.invalid/"));
    assert.equal(done.size(), 0);
    await arm();
    let reads = 0;
    const item = input.records[0];
    const blocked = {getContent: async () => { ++reads; }};
    await done.send(response(item, {...blocked, request: {method:"GET", url: "https://other.invalid/"}}));
    await done.send(response(item, {...blocked, request: {method:"POST", url: item.request.url}}));
    await done.send(response(item, {...blocked, request: {method:"GET", url: item.request.url.replace("!1e2!2s", "!1e0!2s")}}));
    await nav.send("https://other.invalid/");
    assert.equal(done.size(), 0);
    for (const status of [401, 403, 429]) {
        await arm();
        await done.send(response(item, {...blocked, response: {status}}));
        assert.equal(done.size(), 0);
    }
    assert.equal(reads, 0);
    await arm();
    await panel.onHidden.send();
    assert.equal(done.size(), 0);
    assert.equal(nav.size(), 0);
    await arm();
    // Clearing a paused capture discards late asynchronous responses.
    let finish;
    const late = done.send(response(item, {getContent: () => new Promise(resolve => { finish = resolve; })}));
    click("toggle");
    assert(ui.save.disabled);
    click("reset");
    finish([item.response.content.text]);
    await late;
    assert.equal(ui.tiles.textContent, "0");
    if (input.errors) {
        for (const bad of input.errors) {
            await arm();
            await done.send(response(item));
            await done.send(response(bad));
            assert.equal(done.size(), 0);
            assert(ui.save.disabled && ui.toggle.disabled);
            click("reset");
        }
    }
    await arm();
    for (const record of input.records) await done.send(response(record));
    assert.equal(ui.mode.textContent, "Reading");
    assert(ui.save.disabled);
    click("toggle");
    assert.equal(done.size(), 0);
    click("save");
    assert.equal(name, "autoortho-map-" + name.split("-")[2] + "-" + file.size + ".aomap");
    process.stdout.write(JSON.stringify({name, content: await file.text()}));
}
main().catch(error => { console.error(error); process.exitCode = 1; });
