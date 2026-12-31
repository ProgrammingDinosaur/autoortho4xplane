/* Read only completed responses from the visible Google 3D coverage viewer.
 * This module has no network, tab control, browser storage or credential API.
 * Keep the layer and numeric fields in sync with coverage_map.py.
 */
"use strict";

const MapGeometry = (() => {
    const dataset = "bcf6598c-7603-4698-9493-9e927d8d3d38";
    const viewer = "https://maps-docs-team.web.app/samples/3d-coverage-map/dist/";
    const prefix = "https://maps.googleapis.com/maps/vt/pb=";
    const address = /^!1m4!1m3!1i(\d{1,2})!2i(\d{1,8})!3i(\d{1,8})!2m2!1e2!2s(ml:xs:c:[^!]{1,512})!/;
    const mime = "application/vnd.google.octet-stream-compressible";
    const maxTile = 4 * 1024 * 1024;
    const encoder = new TextEncoder();
    const id = encoder.encode(dataset);

    function check(condition) {
        if (!condition) throw new Error("Unexpected map data");
    }

    function isViewer(url) {
        return typeof url === "string" && url.split(/[?#]/, 1)[0] === viewer;
    }

    function match(entry) {
        if (entry.request?.method !== "GET") return null;
        const url = entry.request.url;
        if (typeof url !== "string" || !url.startsWith(prefix)) return null;
        const parts = address.exec(decodeURIComponent(url.slice(prefix.length).split(/[?#]/, 1)[0]));
        if (!parts) return null;
        const [z, x, y] = parts.slice(1, 4).map(Number);
        const when = Math.floor(Date.parse(entry.startedDateTime) / 1000);
        check(z <= 23 && x < 2 ** z && y < 2 ** z && when > 0 && when <= 0xffffffff);
        // The map's temporary group identifier never reaches the output file.
        return {cell: [z, x, y], when, group: parts[4]};
    }

    function unpack(text) {
        check(typeof text === "string" && text.length > 0 && text.length <= maxTile * 2);
        if (/[\uf780-\uf7ff]/.test(text)) {
            check(!/[^\x00-\x7f\uf780-\uf7ff]/.test(text));
        } else if (/[\x80-\xff]/.test(text)) {
            check(!/[^\x00-\xff]/.test(text));
        } else {
            text = atob(text);
        }
        check(text.length && text.length <= maxTile);
        return Uint8Array.from(text, c => (c.charCodeAt(0) & 255) ^ 0x9b);
    }

    // Minimal protobuf reader. Ignore labels and unrelated viewer metadata.
    function* fields(bytes) {
        let pos = 0;
        function number() {
            let value = 0;
            for (let i = 0; i < 10; ++i) {
                check(pos < bytes.length);
                const b = bytes[pos++];
                value += (b & 127) * 2 ** (7 * i);
                if (b < 128) return value;
            }
            throw new Error("Invalid field");
        }
        for (let count = 0; pos < bytes.length; ++count) {
            const key = number();
            check(count < 32768 && key >= 8 && key <= 0xffffffff);
            const tag = Math.floor(key / 8);
            const wire = key % 8;
            if (wire === 0) {
                yield [tag, number()];
            } else {
                const size = wire === 2 ? number() : wire === 1 ? 8 : wire === 5 ? 4 : -1;
                check(size >= 0 && pos + size <= bytes.length);
                const value = bytes.subarray(pos, pos + size);
                pos += size;
                yield [tag, value];
            }
        }
    }

    function one(bytes, tag, optional = false) {
        let result;
        for (const [key, value] of fields(bytes)) {
            if (tag !== key) continue;
            check(!result && value instanceof Uint8Array);
            result = value;
        }
        check(optional || result);
        return result || new Uint8Array();
    }

    function numbers(bytes, limit) {
        // Only packed 16-bit numbers may be exported. The Python reader checks
        // shape, triangle indices and the vertex bounds again before use.
        let size = 0, shift = 0;
        for (const b of bytes) {
            check(shift < 14 || (shift === 14 && b < 4));
            if (b & 128) shift += 7;
            else {shift = 0; ++size;}
        }
        check(!shift && size <= limit);
        let text = "";
        for (let p = 0; p < bytes.length; p += 8192) {
            text += String.fromCharCode(...bytes.subarray(p, p + 8192));
        }
        return btoa(text);
    }

    function geometry(cell, text) {
        const tile = unpack(text);
        const coords = Array.from(fields(one(tile, 1)));
        check(coords.length === 3 && coords.every(([k, v], i) => k === i + 1 && v === cell[i]));
        const meshes = [];
        for (const [kind, layer] of fields(tile)) {
            if (kind !== 7 && kind !== 8) continue;
            check(layer instanceof Uint8Array);
            for (const [key, feature] of fields(layer)) {
                check(key === 1 && feature instanceof Uint8Array);
                const attr = one(feature, kind === 8 ? 343593479 : 376862676);
                const source = one(one(attr, 1), 2);
                check(source.length === id.length && id.every((c, i) => c === source[i]));
                if (kind === 8) {
                    const face = one(feature, 1);
                    const vertices = one(face, 1);
                    check(vertices.length && meshes.length < 32768);
                    meshes.push([numbers(vertices, 131072), numbers(one(face, 2, true), 400000)]);
                }
            }
        }
        return meshes;
    }

    async function read(entry, target) {
        if (entry.response?.status !== 200) return null;
        const type = entry.response.content?.mimeType?.split(";")[0]?.toLowerCase();
        if (type) check(type === mime);
        let data;
        try {
            data = await entry.getContent();
        } catch {
            return null; // Evicted or unavailable never means empty coverage.
        }
        if (!data?.[0]) return null;
        return geometry(target.cell, data[0]);
    }

    async function groupKey(group) {
        const bytes = await crypto.subtle.digest("SHA-256", encoder.encode(group));
        return Array.from(new Uint8Array(bytes)).join(".");
    }

    return {dataset, isViewer, match, read, groupKey};
})();

if (typeof module !== "undefined") module.exports = MapGeometry;
