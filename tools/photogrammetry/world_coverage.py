"""Concurrent maintainer scan of an authorized Google 3D coverage tile layer.

All scheduling decisions use decoded surfaces. No browser session, HAR headers,
Google credentials or raw responses are ever read from or written to a checkpoint.
"""
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
import hashlib
from itertools import batched, chain
import json
import math
import os
from pathlib import Path
from queue import SimpleQueue
import sqlite3
import struct
import sys
import tempfile
from threading import Event, Thread
from time import perf_counter
import time
from urllib.parse import unquote, urlsplit

import shapely as sh

from . import coverage_map as cm, coverage_native

# Highest filled tile level observed in the December 2026 LA sample. Start
# with that known positive location so a missing layer can't look like an ocean.
OBSERVED = 20
CONTROL_XY = 179083, 418777
TEMPLATE = "AO_PHOTO_WORLD_TEMPLATE"
TOKEN = "AO_PHOTO_WORLD_TOKEN"
PREFIX = "https://maps.googleapis.com/maps/vt/pb="
VIEWER_ORIGIN = "https://maps-docs-team.web.app"
TILE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:162.0) Gecko/20100101 Firefox/162.0",
    "Accept": "*/*",
    "Accept-Language": "es-MX,es;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": VIEWER_ORIGIN,
    "Referer": VIEWER_ORIGIN+"/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "cross-site",
}
DEFAULT_PARALLEL = 100
MAX_PARALLEL = 350
MAX_CONNECTIONS = 12
DEFAULT_CONNECTIONS = 4
COMMIT_TILES = 64
DECODE_WORKERS = min(8, os.cpu_count() or 1)
BOUNDARY = 11 * 3600


class ScanError(Exception):
    """A message safe to show without a URL or an upstream exception."""


class TemporaryError(ScanError):
    """Only a short, explicit list of transient failures may be retried."""


@dataclass(frozen=True)
class Plan:
    zoom: int
    seed: int
    interior: int
    strategy: str

    @classmethod
    def select(cls, zoom=OBSERVED, seed=None, interior=None, strategy="edges"):
        if strategy not in ("edges", "positive", "exhaustive") or not 0 <= zoom <= 23:
            raise ScanError("Choose an available scan strategy and zoom 0 through 23.")
        if strategy == "exhaustive":
            if seed is not None:
                raise ScanError("Exhaustive mode always starts at the requested zoom.")
            seed = zoom
        elif seed is None:
            seed = min(5, zoom)
        if not 0 <= seed <= zoom:
            raise ScanError("The seed zoom must be between 0 and the target zoom.")
        if interior is not None and strategy != "edges":
            raise ScanError("Only the edges strategy uses --interior-zoom.")
        if interior is None:
            interior = max(seed, min(11, zoom)) if strategy == "edges" else zoom
        if not seed <= interior <= zoom:
            raise ScanError("Interior zoom must lie between seed zoom and target zoom.")
        return cls(zoom, seed, interior, strategy)

    def estimate(self, interval):
        first = 4**self.seed
        worst = sum(4**z for z in range(self.seed, self.zoom+1))
        return dict(**asdict(self), dataset=cm.DATASET, interval_seconds=interval,
                    first_pass_requests=first, worst_case_requests=worst,
                    first_pass_min_hours=round((first-1)*interval/3600, 3) if interval else None,
                    exhaustive_requests=4**self.zoom,
                    exhaustive_min_days=round((4**self.zoom-1)*interval/86400, 3) if interval else None,
                    grid_enumerated_at_target=self.seed == self.zoom,
                    positive_hints_only=True, highest_observed_zoom=OBSERVED)

    def first(self, n):
        # Swap the control tile with tile zero. Generate even an exhaustive
        # z20 grid lazily without allocating a trillion coordinates.
        width = 1 << self.seed
        x, y = ((v*2+1)*width >> (OBSERVED+1) for v in CONTROL_XY)
        control = y*width+x
        index = control if n == 0 else 0 if n == control else n
        return self.seed, index % width, index // width


def _template(value):
    """Accept only the authorized HTTPS tile route with literal address slots."""
    if not value:
        raise ScanError(f"Set {TEMPLATE} to your authorized coverage tile URL template.")
    if (not value.startswith(PREFIX) or not value.isascii() or len(value) > 8192
            or any(c in value for c in ("\\", "#")) or not value.isprintable() or " " in value
            or value.count("{") != 3 or value.count("}") != 3
            or any(value.count("{"+k+"}") != 1 for k in "zxy")):
        raise ScanError("Invalid coverage tile URL template. Check host, route and {z}, {x}, {y}.")
    path = unquote(urlsplit(value.format(z=7, x=31, y=62)).path)
    match = cm.TILE.match(path[12:])
    if not match or match.groups()[:3] != ("7", "31", "62") or "/.." in path:
        raise ScanError("Expected the coverage layer and its {z}, {x}, {y} address fields.")
    return value


class Layer:
    """Firefox-profile curl_cffi GETs. No redirects, cookies or retries."""

    def __init__(self, session, template, token):
        self.session = session
        self.template = _template(template)
        # Even a blank has to come from a layer verified in this edition.
        # As in the HAR reader, keep only the selector's one-way fingerprint.
        sample = urlsplit(template.format(z=7, x=31, y=62))
        selector = cm.TILE.match(unquote(sample.path[12:]))[4]
        self.identity = hashlib.sha256(selector.encode("ascii")).digest()
        self.headers = TILE_HEADERS.copy()
        if token:
            if len(token) > 8192 or not token.isascii() or not token.isprintable() or " " in token:
                raise ScanError("Invalid authorization value.")
            self.headers["Authorization"] = "Bearer "+token

    def request(self, tile):
        from curl_cffi import CurlHttpVersion

        z, x, y = tile
        return self.template.format(z=z, x=x, y=y), dict(
            headers=self.headers.copy(), timeout=(8, 30), default_headers=False,
            allow_redirects=False, discard_cookies=True, accept_encoding="gzip, deflate, br, zstd",
            http_version=CurlHttpVersion.V2TLS)

    @staticmethod
    def content(tile, reply):
        if reply.status_code != 200:
            status = int(reply.status_code)
            # A provider-directed delay requires operator review before resuming.
            retryable = status in (500, 502, 503, 504) and not reply.headers.get("Retry-After")
            error = TemporaryError if retryable else ScanError
            raise error(f"HTTP {status} at {tile}. Scan stopped.")
        mime = reply.headers.get("Content-Type", "").partition(";")[0].lower().strip()
        if mime != cm.MIME:
            raise ScanError(f"Unexpected tile format at {tile}. Scan stopped.")
        if len(reply.content) > cm.MAX_TILE:
            raise ScanError(f"Oversized map response at {tile}.")
        return reply.content

    def get(self, tile):
        url, options = self.request(tile)
        try:
            reply = self.session.get(url, **options)
        except TemporaryError:
            raise
        except Exception:
            # The backend can include the complete private URL in its errors.
            raise ScanError(f"Tile transfer failed at {tile}. Check access before resuming.") from None
        return self.content(tile, reply)


class _SharedSession:
    """One event loop with one independently reusable HTTP/2 connection per pool."""

    async def _open(self, options):
        from curl_cffi import CurlMOpt, ffi, lib, requests

        session = requests.AsyncSession(max_clients=MAX_PARALLEL, **options)
        try:
            for key, value in ((CurlMOpt.MAX_HOST_CONNECTIONS, 1),
                               (CurlMOpt.MAX_CONCURRENT_STREAMS, MAX_PARALLEL)):
                # As in CurlLane, pass the long itself through the variadic void* slot.
                if lib.curl_multi_setopt(session.acurl._curlm, key, ffi.cast("void *", value)):
                    raise ScanError("Cannot configure the coverage connection pool.")
            return session
        except BaseException:
            await session.close()
            raise

    def __init__(self, connections=1, **options):
        self.loop = asyncio.SelectorEventLoop()
        self.thread = Thread(target=self.loop.run_forever, name="coverage-http")
        self.thread.start()
        self.sessions = []
        self.turn = 0
        try:
            for _ in range(connections):
                self.sessions.append(self._run(self._open(options)))
        except BaseException:
            self.close()
            raise

    async def fetch(self, url, **options):
        index = self.turn % len(self.sessions)
        self.turn += 1
        return await self.sessions[index].get(url, **options)

    def submit(self, task):
        return asyncio.run_coroutine_threadsafe(task, self.loop)

    def _run(self, task):
        return self.submit(task).result()

    def get(self, url, **options):
        return self._run(self.sessions[0].get(url, **options))

    def _stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join()
        self.loop.close()

    def close(self):
        try:
            for session in self.sessions:
                self._run(session.close())
        finally:
            self._stop()


@contextmanager
def _provider(connections=1, *, native=False, width=DEFAULT_PARALLEL):
    template = _template(os.environ.get(TEMPLATE))
    try:
        from curl_cffi import CurlOpt, CurlInfo
        options = {CurlOpt.MAXFILESIZE_LARGE: cm.MAX_TILE, CurlOpt.PIPEWAIT: 1}
        infos = [CurlInfo.QUEUE_TIME_T, CurlInfo.TOTAL_TIME_T, CurlInfo.PRETRANSFER_TIME_T,
                 CurlInfo.STARTTRANSFER_TIME_T, CurlInfo.NUM_CONNECTS]
        if native:
            from .coverage_multi import Multi
            session = Multi(connections, width)
        else:
            session = _SharedSession(connections=connections, impersonate="firefox", trust_env=False,
                                     curl_options=options, curl_infos=infos)
        try:
            yield Layer(session, template, os.environ.get(TOKEN))
        finally:
            session.close()
    except ImportError:
        raise ScanError("Install curl_cffi in the maintainer environment first.") from None


# WKB starts with byte 0 or 1. This tag distinguishes deferred geometry
# from all previously written node polygons. Only geometry streams are kept.
MESH_TAG = b"AOmesh1"
LENGTHS = struct.Struct("<II")


def _pack_meshes(meshes):
    data = bytearray(MESH_TAG)
    for vertices, indices in meshes:
        data.extend(LENGTHS.pack(len(vertices), len(indices)))
        data.extend(vertices)
        data.extend(indices)
    return bytes(data)


def _restore(tile, data):
    if not data.startswith(MESH_TAG):
        return sh.from_wkb(data)
    pos = len(MESH_TAG)
    meshes = []
    while pos < len(data):
        if len(data)-pos < LENGTHS.size:
            raise ScanError("Truncated checkpoint geometry.")
        nv, ni = LENGTHS.unpack_from(data, pos)
        pos += LENGTHS.size
        if not nv or not ni or pos+nv+ni > len(data) or pos+nv+ni > cm.MAX_TILE+len(MESH_TAG):
            raise ScanError("Invalid checkpoint mesh.")
        meshes.append((data[pos:pos+nv], data[pos+nv:pos+nv+ni]))
        pos += nv+ni
    return _polygon(tile, meshes, Counter())


def _polygon(tile, meshes, counts):
    area = cm._tile(tile, meshes, counts)
    if area is None:
        raise ValueError("Invalid filled geometry")
    if not area.is_valid:
        joined = cm._polygonal(sh.make_valid(area))
        if not joined.is_valid or not math.isclose(joined.area, area.area, rel_tol=1e-12):
            raise ValueError("Coverage changed during projection")
        area = joined
    return area


def _python_tile(tile, blob):
    kinds = {key for key, _ in cm.fields(blob)}
    if not {1, 2, 13, 14, 16, 18, 28, 29}.issubset(kinds) or not kinds <= {
            1, 2, 3, 7, 8, 13, 14, 16, 18, 28, 29}:
        raise ValueError
    fields = []
    for mesh in cm._polygons(tile, blob):
        vertices, faces = cm._geometry(mesh)
        present = faces or any(k == 2 for k, _ in cm.fields(mesh))
        fields.append((vertices, faces if present else None))
    return 7 in kinds, 8 in kinds, fields


def _decode(tile, raw, plan=None):
    """A valid addressed blank differs from missing, truncated or alien data."""
    if not 0 < len(raw) <= cm.MAX_TILE:
        raise ScanError(f"Missing or oversized response at {tile}.")
    blob = raw.translate(cm.WIRE)
    try:
        parsed = coverage_native.parse_tile(tile, blob, cm.DATASET)
        has_lines, has_fill, fields = parsed if parsed is not None else _python_tile(tile, blob)
        counts = Counter()
        meshes = []
        for vertices, faces in fields:
            if faces is not None:
                meshes.append((vertices, faces))
                continue
            # The viewer can omit the triangle field on a small outline.
            # Validate its coordinates and refine the tile without inferring fill.
            deltas = tuple(cm._numbers(vertices))
            if not 6 <= len(deltas) <= 131072 or len(deltas) % 2:
                raise ValueError
            point = [0, 0]
            for i, delta in enumerate(deltas):
                point[i % 2] += -delta-1 if delta & 1 else delta
                if not -cm.PAD <= point[i % 2] <= cm.EXTENT+cm.PAD:
                    raise ValueError
            counts["no_fill"] += 1
        outline = counts["no_fill"] > 0
        # Address and envelope checks above still apply to empty tiles.
        if not meshes and not has_fill:
            return sh.Polygon(), has_lines, counts
        if has_fill and not meshes and not outline:
            raise ValueError
        if plan is not None and meshes:
            result = coverage_native.classify(meshes, cm.MAX_TRIANGLES)
            if result is not None:
                hit, full, upper, triangles = result
                # Only skip the union if the next decision is certain. The
                # summed triangle area is an upper bound even with overlap.
                if full or not hit:
                    counts.update(triangles=triangles, polygons=len(meshes))
                    return cm._box(tile) if full else sh.Polygon(), True, counts
                if tile[0] < plan.zoom and (tile[0] < plan.interior or upper < 2*cm.EXTENT**2):
                    counts.update(triangles=triangles, polygons=len(meshes))
                    return _pack_meshes(meshes), True, counts
        area = _polygon(tile, meshes, counts)
        return area, bool(meshes) or outline or has_lines, counts
    except (ValueError, TypeError, IndexError, KeyError, OverflowError, sh.errors.GEOSException):
        raise ScanError(f"Unverified tile at {tile}. Check the layer, address and schema.") from None


def _window(stamp):
    return (stamp-BOUNDARY)//86400


class Journal:
    """A lazy breadth-first quadtree. Each address and its children commit together."""

    def __init__(self, db, plan, *, read_only=False):
        self.db = db
        self.plan = plan
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema = OFF")
        if not read_only:
            db.execute("PRAGMA locking_mode = EXCLUSIVE")
            db.execute("BEGIN EXCLUSIVE")
        legacy = json.dumps(dict(version=1, dataset=cm.DATASET, **asdict(plan)), sort_keys=True)
        spec = json.dumps(dict(version=2, dataset=cm.DATASET, **asdict(plan)), sort_keys=True)
        self.premerge = None
        self.cached = False
        self.cache_spec = json.dumps(dict(version=3, dataset=cm.DATASET, **asdict(plan)), sort_keys=True)
        self.stats = None
        self.parents = {}
        self.gaps = set()
        if not read_only and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            db.execute("""CREATE TABLE scan(spec TEXT NOT NULL, identity BLOB, verified_at INTEGER,
                          rechecks INTEGER DEFAULT 0, gaps TEXT NOT NULL DEFAULT '[]')""")
            db.execute("INSERT INTO scan(spec) VALUES (?)", (spec,))
            db.execute("""CREATE TABLE levels(
                z INTEGER PRIMARY KEY, total INTEGER, done INTEGER DEFAULT 0,
                filled INTEGER DEFAULT 0, branches INTEGER DEFAULT 0, leaves INTEGER DEFAULT 0,
                bytes INTEGER DEFAULT 0,
                triangles INTEGER DEFAULT 0, no_fill INTEGER DEFAULT 0,
                first_at INTEGER, last_at INTEGER)""")
            db.executemany("INSERT INTO levels(z,total) VALUES (?,?)",
                           ((z, 4**z if z == plan.seed else 0)
                            for z in range(plan.seed, plan.zoom+1)))
            # Branch numbers are consecutive within a level. Missing tiles
            # never get a record or move the cursor. Blanks take no rows.
            db.execute("""CREATE TABLE nodes(
                z INTEGER, x INTEGER, y INTEGER, branch INTEGER, area BLOB,
                PRIMARY KEY(z, x, y), UNIQUE(z, branch)) WITHOUT ROWID""")
        else:
            old = db.execute("SELECT spec FROM scan").fetchone()[0]
            if old == legacy:
                if not read_only:
                    # An older writer must never treat a sparse pass as a contiguous prefix.
                    db.execute("ALTER TABLE scan ADD COLUMN gaps TEXT NOT NULL DEFAULT '[]'")
                    db.execute("UPDATE scan SET spec=?", (spec,))
            elif old in (spec, self.cache_spec):
                self.cached = old == self.cache_spec
                gaps = json.loads(db.execute("SELECT gaps FROM scan").fetchone()[0])
                if not isinstance(gaps, list) or any(type(n) is not int for n in gaps):
                    raise ScanError("Invalid checkpoint gaps.")
                self.gaps = set(gaps)
                if len(gaps) != len(self.gaps):
                    raise ScanError("Duplicate checkpoint gap.")
            else:
                raise ScanError("The checkpoint belongs to a different scan. Keep its original options.")
        db.commit()
        expected = 4**plan.seed
        levels = self.levels()
        if len(levels) != plan.zoom-plan.seed+1:
            raise ScanError("Invalid scan level count.")
        for z, row in enumerate(levels, plan.seed):
            if (row["z"] != z or row["total"] != expected
                    or not 0 <= row["branches"] <= row["done"] <= expected
                    or not 0 <= row["leaves"] <= row["filled"] <= row["done"]):
                raise ScanError("Invalid scan counters.")
            expected = 4*row["branches"]
        if self.gaps:
            row = next((r for r in levels if r["done"] < r["total"]), None)
            if (row is None or min(self.gaps) < 0 or
                    not max(self.gaps) < row["done"]+len(self.gaps) <= row["total"]):
                raise ScanError("Invalid checkpoint gap range.")

    @contextmanager
    def merging(self):
        """Opt in to the leaf cache, preserving original nodes for offline verification."""
        from .coverage_merge import Premerge

        if not self.cached:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute("ALTER TABLE nodes ADD COLUMN bundle INTEGER")
                self.db.execute("""CREATE TABLE unions(
                    z INTEGER, unit INTEGER, region INTEGER, n INTEGER, digest BLOB, area BLOB,
                    PRIMARY KEY(z,unit)) WITHOUT ROWID""")
                self.db.execute("CREATE INDEX spatial ON unions(region,z,unit)")
                self.db.execute("UPDATE scan SET spec=?", (self.cache_spec,))
            self.cached = True
        self.premerge = Premerge(self.db, self.plan.zoom)
        try:
            yield
        except BaseException:
            # Uncached source rows always fall back to the ordinary export.
            self.premerge.groups.clear()
            raise
        finally:
            builder, self.premerge = self.premerge, None
            builder.close()

    def levels(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM levels ORDER BY z")]

    def pending(self):
        row = self.db.execute("SELECT * FROM levels WHERE done < total ORDER BY z LIMIT 1").fetchone()
        if row is None:
            return None
        return self.address(row["z"], min(self.gaps, default=row["done"])), dict(row)

    def address(self, z, n):
        if z == self.plan.seed:
            return self.plan.first(n)
        parent = n//4
        if (z, parent) not in self.parents:
            started = perf_counter()
            first = parent//512*512
            rows = self.db.execute("""SELECT branch,x,y FROM nodes
                WHERE z=? AND branch>=? AND branch<? ORDER BY branch""", (z-1, first, first+512))
            self.parents = {(z, b): (x, y) for b, x, y in rows}
            if self.stats:
                self.stats.add("db_read", perf_counter()-started)
        try:
            x, y = self.parents[z, parent]
        except KeyError:
            raise ScanError("Missing parent in checkpoint.") from None
        return z, x*2+n%2, y*2+n%4//2

    def needs_control(self, identity, when):
        if identity is None:
            return False
        old, stamp = self.db.execute("SELECT identity,verified_at FROM scan").fetchone()
        return stamp is not None and (old != identity or _window(stamp) != _window(when))

    def control(self, decoded, identity, when):
        area, _, _ = decoded
        if area.is_empty:
            raise ScanError("The control no longer shows the expected layer. Check access.")
        with self.db:
            self.db.execute("UPDATE scan SET identity=?,verified_at=?,rechecks=rechecks+1",
                            (identity, when))

    def accept_many(self, row, batch, identity):
        """Commit a set of verified completions and its exact resume cursor together."""
        z = row["z"]
        done = row["done"]
        first_control = z == self.plan.seed and done == 0
        nodes = []
        filled_count = branches = leaves = size = triangles = no_fill = 0
        indices = set()
        first = last = batch[0][-1]
        high = done+len(self.gaps)
        for n, tile, decoded, length, when in batch:
            if (n in indices or not 0 <= n < row["total"] or tile[0] != z
                    or (n < high and n not in self.gaps)):
                raise ScanError("Invalid or repeated tile completion.")
            indices.add(n)
            area, detected, counts = decoded
            deferred = isinstance(area, bytes)
            filled = deferred or not area.is_empty
            if first_control and (n or not filled):
                raise ScanError("No surface at the known positive control. Check your layer.")
            refine = detected and z < self.plan.zoom
            if refine and not deferred and z >= self.plan.interior and filled and area.covers(cm._box(tile)):
                refine = False
            if refine or filled:
                geometry = area if deferred else sh.to_wkb(area) if filled else None
                nodes.append((*tile, row["branches"]+branches if refine else None, geometry))
            branches += refine
            filled_count += filled
            leaves += filled and not refine
            size += length
            triangles += counts["triangles"]
            no_fill += counts["no_fill"]
            first, last = min(first, when), max(last, when)

        # Only the first incomplete level can have holes. Its next fresh index
        # is done + len(gaps), including blanks for which nodes stores no row.
        gaps = self.gaps.union(range(high, max(indices)+1)) - indices
        saved = json.dumps(sorted(gaps), separators=(",", ":"))
        if self.premerge:
            nodes = self.premerge.prepare(nodes, done)
        started = perf_counter()
        with self.db:
            if first_control:
                self.db.execute("UPDATE scan SET identity=?,verified_at=?", (identity, first))
            if gaps != self.gaps:
                self.db.execute("UPDATE scan SET gaps=?", (saved,))
            if nodes:
                if self.premerge:
                    self.db.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?)", nodes)
                else:
                    self.db.executemany("INSERT INTO nodes(z,x,y,branch,area) VALUES (?,?,?,?,?)", nodes)
            if branches:
                self.db.execute("UPDATE levels SET total=total+? WHERE z=?", (4*branches, z+1))
            self.db.execute("""UPDATE levels SET done=done+?, filled=filled+?, branches=branches+?,
                leaves=leaves+?, bytes=bytes+?, triangles=triangles+?, no_fill=no_fill+?,
                first_at=min(coalesce(first_at,?),?), last_at=max(coalesce(last_at,?),?) WHERE z=?""",
                            (len(batch), filled_count, branches, leaves, size, triangles, no_fill,
                             first, first, last, last, z))
            executed = perf_counter()
        if self.stats:
            self.stats.add("db_commit", perf_counter()-executed)
            self.stats.add("db_write", executed-started)
        self.gaps = gaps
        row["done"] += len(batch)
        row["branches"] += branches
        if self.premerge:
            self.premerge.committed()

    def finish(self, *, snapshot=False):
        """Use a uniform completed pass. No parents under refined children."""
        levels = self.levels()
        last = next((r["z"]-1 for r in levels if r["done"] != r["total"]), self.plan.zoom)
        if last < self.plan.seed:
            raise ScanError("The first global pass is incomplete. Resume it before exporting.")
        if last != self.plan.zoom and not snapshot:
            raise ScanError("Incomplete scan. Resume before compiling.")
        used = [r for r in levels if r["z"] <= last and r["done"]]
        start, stop = used[0]["first_at"], used[-1]["last_at"]
        counts = Counter()
        lowest = last
        cached = None
        if self.cached:
            from .coverage_merge import Cached
            if self.premerge:
                self.premerge.committed(drain=True)
            cached = Cached(self.db, last)

        def rows():
            nonlocal lowest
            col = "bundle" if cached else "NULL"
            cursor = self.db.execute(f"""SELECT z,x,y,area,{col} FROM nodes
                WHERE z<=? AND (branch IS NULL OR z=?) AND area IS NOT NULL ORDER BY z,x,y""",
                                     (last, last))
            for z, x, y, data, unit in cursor:
                lowest = min(lowest, z)
                counts[z] += 1
                if unit is not None and cached.contains(z, unit, x, y, data):
                    continue
                yield (z, x, y), data

        def merge_batch(batch):
            shapes = []
            for tile, data in batch:
                shape = _restore(tile, data)
                box = cm._box(tile)
                if (shape.is_empty or not shape.is_valid or not box.covers(shape)
                        or (tile[0] < last and not shape.covers(box))):
                    raise ScanError("Invalid checkpoint geometry. No index written.")
                shapes.append(shape)
            return sh.union_all(shapes)

        # Keep the SQLite cursor on this thread. Merge spatially ordered
        # groups in parallel with bounded read-ahead, including snapshots.
        with ThreadPoolExecutor(DECODE_WORKERS, thread_name_prefix="coverage-merge") as pool:
            groups = pool.map(merge_batch, batched(rows(), 128), buffersize=DECODE_WORKERS)
            try:
                area = _merge(chain(groups, cached.areas()) if cached else groups)
            except ValueError as exc:
                raise ScanError("Invalid checkpoint geometry. No index written.") from exc
        for row in used:
            wanted = row["filled"] if row["z"] == last else row["leaves"]
            if counts[row["z"]] != wanted:
                raise ScanError("Checkpoint geometry missing. No index written.")
        report = dict(input="world", strategy=self.plan.strategy, seed_zoom=self.plan.seed,
                      interior_zoom=self.plan.interior, target_zoom=self.plan.zoom,
                      completed_zoom=last, highest_verified_zoom=used[-1]["z"],
                      lowest_used_zoom=lowest, highest_used_zoom=max(counts),
                      retained_by_zoom=dict(counts), levels=used, first_at=start, last_at=stop,
                      control_rechecks=self.db.execute("SELECT rechecks FROM scan").fetchone()[0],
                      tiles=sum(r["done"] for r in used), bytes=sum(r["bytes"] for r in used),
                      multiple_updates=_window(start) != _window(stop),
                      grid_enumerated_at_target=levels[-1]["done"] == 4**self.plan.zoom,
                      positive_hints_only=True)
        # The oldest observation dates a multi-day set. Never claim survey
        # bounds or replace an observed absence with a coarser blue parent.
        return cm._document(area, start, report)


def _merge(areas):
    """Bound temporary polygon batches, even when there are millions of leaves."""
    batches = [[]]
    for shape in areas:
        i = 0
        while True:
            if i == len(batches):
                batches.append([])
            batches[i].append(shape)
            if len(batches[i]) < 128:
                break
            shape = sh.union_all(batches[i])
            batches[i].clear()
            i += 1
    area = sh.union_all([sh.union_all(batch) for batch in batches if batch])
    if area.is_empty or not area.is_valid:
        raise ScanError("No valid surface at this detail. No index written.")
    return area


@contextmanager
def checkpoint(path, plan, *, read_only=False):
    if read_only:
        db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=0)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=0)
    try:
        yield Journal(db, plan, read_only=read_only)
    finally:
        db.close()


def _progress(journal):
    levels = journal.levels()
    done = sum(r["done"] for r in levels)
    queued = sum(r["total"] for r in levels)-done
    rechecks = journal.db.execute("SELECT rechecks FROM scan").fetchone()[0]
    return dict(done=done, control_rechecks=rechecks, queued=queued, levels=levels, complete=not queued)


def _check_edition(edition):
    if _window(time.time()) != edition:
        raise ScanError("Daily update before transfer. Resume from the checkpoint.")


def _received(edition):
    after = int(time.time())
    if _window(after) != edition:
        raise ScanError("Daily update during transfer. Tile discarded, checkpoint retained.")
    return after


class _Timings:
    """Bounded streaming measurements. Durations in seconds, report in milliseconds."""

    def __init__(self, width):
        self.width = width
        self.start = perf_counter()
        self.hist = {}
        self.total = Counter()
        self.connects = self.active = self.peak = 0
        self.last = None
        self.idle = self.empty = self.elapsed = 0.
        self.measured = (0., 0., 0.)

    def add(self, key, elapsed):
        # Each series has one owner (writer or HTTP loop).
        if key not in self.hist:
            self.hist[key] = Counter()
        self.hist[key][min(100000, round(elapsed*10000))] += 1
        self.total[key] += elapsed

    def stream(self, delta):
        # Integrate idle slots only through the final start in a scheduling
        # window. Exclude draining a pass, the control, and deliberate pauses.
        now = perf_counter()
        if self.last is not None:
            dt = now-self.last
            self.idle += dt*(self.width-self.active)
            self.empty += dt*(self.active == 0)
            self.elapsed += dt
        self.last = now
        self.active += delta
        self.peak = max(self.active, self.peak)
        if delta > 0:
            self.measured = (self.idle, self.empty, self.elapsed)
        return now

    def drained(self):
        self.last = None
        self.idle, self.empty, self.elapsed = self.measured

    def transfer(self, reply, elapsed):
        from curl_cffi import CurlInfo as I

        info = reply.infos
        self.connects += info[I.NUM_CONNECTS]
        queue = info[I.QUEUE_TIME_T]
        self.add("http", elapsed)
        self.add("pool_queue", queue/1e6)
        self.add("transfer", max(0, info[I.TOTAL_TIME_T]-queue)/1e6)
        self.add("first_byte", max(0, info[I.STARTTRANSFER_TIME_T]-info[I.PRETRANSFER_TIME_T])/1e6)

    def report(self):
        idle, empty, interval = self.measured
        report = dict(seconds=round(perf_counter()-self.start, 3), new_connections=self.connects,
                      peak_inflight=self.peak, empty_ms=round(empty*1000, 2),
                      measured_seconds=round(interval, 3),
                      idle_slots_pct=round(100*idle/(self.width*interval), 3) if interval else None)
        for key, bins in self.hist.items():
            count = sum(bins.values())
            target = math.ceil(count*.95)
            for bucket in sorted(bins):
                target -= bins[bucket]
                if target <= 0:
                    break
            total = 1000*self.total[key]
            report[key] = dict(count=count, total_ms=round(total, 3),
                               mean_ms=round(total/count, 4), p95_ms=bucket/10)
        return report


class _Pipeline:
    """Bound HTTP work independently of decoding and the single SQLite writer."""

    def __init__(self, layer, plan, width, workers, stats):
        self.stats = stats
        self.layer = layer
        self.plan = plan
        self.failed = Event()
        self.permanent = Event()
        self.session = getattr(layer, "session", None)
        self.slots = asyncio.Semaphore(width)
        self.workers = ThreadPoolExecutor(min(width, workers), thread_name_prefix="coverage")

    def submit(self, tile, edition):
        if hasattr(self.session, "submit_tile") and isinstance(self.layer, Layer):
            return self.session.submit_tile(self, tile, edition)
        if hasattr(self.session, "submit") and isinstance(self.layer, Layer):
            return self.session.submit(self._download(tile, edition))
        return self.workers.submit(self._blocking, tile, edition)

    def _parse(self, tile, raw, after, queued):
        started = perf_counter()
        try:
            decoded = _decode(tile, raw, self.plan)
            return decoded, len(raw), after, started-queued, perf_counter()-started
        except BaseException as exc:
            if not isinstance(exc, TemporaryError):
                self.permanent.set()
            self.failed.set()
            raise

    def _blocking(self, tile, edition):
        # Synchronous sources include saved-tile processing and injected readers.
        try:
            _check_edition(edition)
            raw = self.layer.get(tile)
            after = _received(edition)
            return self._parse(tile, raw, after, perf_counter())
        except BaseException as exc:
            if not isinstance(exc, TemporaryError):
                self.permanent.set()
            self.failed.set()
            raise

    async def _download(self, tile, edition):
        try:
            async with self.slots:
                if self.failed.is_set():
                    raise TemporaryError("Scan stopped after a failed tile.")
                _check_edition(edition)
                url, options = self.layer.request(tile)
                started = self.stats.stream(1)
                try:
                    reply = await self.session.fetch(url, **options)
                except Exception:
                    raise ScanError(f"Tile transfer failed at {tile}. Check access before resuming.") from None
                finally:
                    ended = self.stats.stream(-1)
                self.stats.transfer(reply, ended-started)
                raw = self.layer.content(tile, reply)
                after = _received(edition)
            # Release the stream before heavy geometry work. Other completed
            # tiles can decode immediately, even if an earlier stream is slow.
            return await asyncio.get_running_loop().run_in_executor(
                self.workers, self._parse, tile, raw, after, perf_counter())
        except BaseException as exc:
            if not isinstance(exc, TemporaryError):
                self.permanent.set()
            self.failed.set()
            raise

    def close(self, pending):
        self.failed.set()
        wait(pending)
        self.workers.shutdown(wait=True, cancel_futures=True)


def scan(journal, layer, *, interval, maximum, rolling, parallel=DEFAULT_PARALLEL,
         workers=DECODE_WORKERS, retries=0):
    """Drain a failed window before backoff. All attempts count against the budget."""
    if not 0 <= retries <= 3:
        raise ScanError("Choose between 0 and 3 retries.")
    remaining = maximum
    attempts = 0
    started = perf_counter()
    while True:
        try:
            complete = _scan_once(journal, layer, interval=interval, maximum=remaining,
                                  rolling=rolling, parallel=parallel, workers=workers)
            break
        except TemporaryError:
            if attempts >= retries or journal.permanent:
                raise
            if remaining is not None:
                remaining -= journal.scheduled
                if remaining <= 0:
                    complete = False
                    break
            delay = max(interval, 5*2**attempts)
            attempts += 1
            print(f"Temporary transfer failure. Resuming in {delay:g} s "
                  f"(retry {attempts}/{retries}).", file=sys.stderr, flush=True)
            time.sleep(delay)
    journal.performance.update(retries=attempts, wall_seconds=round(perf_counter()-started, 3))
    return complete


def _scan_once(journal, layer, *, interval, maximum, rolling, parallel, workers):
    """Consume any verified completion, with a single writer and bounded read-ahead."""
    if not 1 <= parallel <= MAX_PARALLEL:
        raise ScanError(f"Choose between 1 and {MAX_PARALLEL} parallel requests.")
    if not 1 <= workers <= 32:
        raise ScanError("Choose between 1 and 32 workers.")
    session = getattr(layer, "session", None)
    if hasattr(session, "submit_tile") and session.width != (1 if interval else parallel):
        raise ScanError("Transport pool and scheduler must share the same request limit.")
    width = 1 if interval else parallel
    start = journal.levels()[0]["first_at"]
    identity = getattr(layer, "identity", None)
    count = 0
    due = 0.
    window = 1 if width == 1 else width*2
    pending = {}
    ready = SimpleQueue()
    batch = []
    stats = journal.stats = _Timings(width)
    pipeline = _Pipeline(layer, journal.plan, width, workers, stats)

    def flush():
        nonlocal batch
        if batch:
            accepted, batch = batch, []
            journal.accept_many(row, accepted, identity)
            done = row["done"]
            if done == 1 or done//100 != (done-len(accepted))//100 or done == row["total"]:
                print(f"Zoom {z}  {done:,}/{row['total']:,} verified", file=sys.stderr, flush=True)

    try:
        while (current := journal.pending()) is not None:
            tile, row = current
            z = tile[0]
            if maximum is not None and count >= maximum:
                return False
            delay = due-time.monotonic()
            if delay > 0:
                time.sleep(delay)
            if rolling:
                now = time.time()
                remaining = (_window(now)+1)*86400+BOUNDARY-now
                if remaining <= 40:
                    time.sleep(remaining+.1)
            before = int(time.time())
            start = start or before
            edition = _window(before)
            if not rolling and edition != _window(start):
                raise ScanError("Daily update window changed. Restart in a new folder or allow --rolling.")
            due = time.monotonic()+interval
            if journal.needs_control(identity, before):
                control = journal.plan.first(0)
                count += 1
                raw = layer.get(control)
                after = _received(edition)
                journal.control(_decode(control, raw), identity, after)
                continue

            # Retry only uncommitted holes, then issue fresh indices lazily.
            # Parents are immutable before a child pass can start.
            high = row["done"]+len(journal.gaps)
            indices = chain(sorted(journal.gaps), range(high, row["total"]))
            single = interval or (z == journal.plan.seed and row["done"] == 0)
            exhausted = False
            while True:
                while not exhausted and len(pending) < window and not pipeline.failed.is_set():
                    now = time.time()
                    if ((maximum is not None and count >= maximum) or _window(now) != edition
                            or (rolling and (edition+1)*86400+BOUNDARY-now <= 40)):
                        exhausted = True
                        break
                    n = next(indices, None)
                    if n is None:
                        exhausted = True
                        break
                    address = journal.address(z, n)
                    future = pipeline.submit(address, edition)
                    pending[future] = (n, address)
                    future.add_done_callback(ready.put)
                    count += 1
                    if single:
                        exhausted = True
                if not pending:
                    break
                future = ready.get()
                n, address = pending.pop(future)
                decoded, size, after, queued, elapsed = future.result()
                stats.add("decode_queue", queued)
                stats.add("decode", elapsed)
                batch.append((n, address, decoded, size, after))
                if len(batch) >= COMMIT_TILES:
                    flush()
            flush()
            stats.drained()
        return True
    finally:
        try:
            flush()
        finally:
            pipeline.close(pending)
            journal.permanent = pipeline.permanent.is_set()
            journal.scheduled = count
            journal.performance = stats.report()
            journal.stats = None


def _export(journal, destination, snapshot):
    doc, report = journal.finish(snapshot=snapshot)
    # A failed compile or a full disk leaves the named output free to resume.
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".photo-map-") as stage:
        ready = Path(stage)/"result"
        cm.compile_map(doc, report, ready)
        if destination.exists():
            raise ScanError("Destination created by another process. Use a new folder.")
        ready.rename(destination)
    return report


def estimate_from(plan, path, interval):
    """Use a positive preview to budget a scan. It never directs the scan."""
    import numpy as np

    if not 0 < path.stat().st_size <= cm.MAX_DATA:
        raise ScanError("Use a local surface.geojson preview under 128 MiB.")
    doc = json.loads(path.read_bytes())
    if (doc.get("viewer_dataset") != cm.DATASET or doc.get("source") != cm.SOURCE
            or doc.get("layer") != "3d-surface" or len(doc["features"]) != 1):
        raise ScanError("Expected one surface.geojson from this coverage importer.")
    preview = sh.from_geojson(json.dumps(doc["features"][0]["geometry"], allow_nan=False))
    if preview.geom_type not in ("Polygon", "MultiPolygon") or not preview.is_valid or preview.is_empty:
        raise ScanError("Invalid preview geometry.")

    def project(xy):
        y = np.arcsinh(np.tan(np.radians(xy[:, 1])))
        return np.column_stack((.5+xy[:, 0]/360, .5-y/(2*np.pi)))

    shape = sh.transform(preview, project)
    if not shape.is_valid or shape.is_empty:
        raise ScanError("Cannot project this preview.")
    sh.prepare(shape)
    xy, ids = sh.get_coordinates(sh.get_parts(shape.boundary), return_index=True)
    # Sum projected horizontal and vertical grid crossings separately for
    # each ring. Never count a line from one island to another.
    length = np.abs(np.diff(xy, axis=0)[np.diff(ids) == 0]).sum()
    area = shape.area
    n = 4**plan.seed
    total = 0
    by_zoom = {}
    if n <= 65536:
        x, y = np.mgrid[:1 << plan.seed, :1 << plan.seed].reshape(2, -1)
    else:
        x = None
    for z in range(plan.seed, plan.zoom+1):
        by_zoom[z] = n
        total += n
        if z == plan.zoom:
            break
        width = 1 << z
        if x is not None and z <= 11 and n <= 100_000:
            cells = sh.box(x/width, y/width, (x+1)/width, (y+1)/width)
            keep = sh.intersects(shape, cells)
            if z >= plan.interior:
                keep &= ~sh.covers(shape, cells)
            n = 4*int(keep.sum())
            x = np.repeat(x[keep]*2, 4)+np.tile([0, 1, 0, 1], n//4)
            y = np.repeat(y[keep]*2, 4)+np.tile([0, 0, 1, 1], n//4)
        else:
            # Extrapolate beyond the affordable grid. Simplified edges and
            # zones absent in the preview can bias this estimate either way.
            x = None
            edge = length*width
            parents = edge if z >= plan.interior else area*width*width+edge/2
            n = 4*min(n, max(1, math.ceil(parents)))
    return dict(estimated_requests=total, estimated_hours=round((total-1)*interval/3600, 2) if interval else None,
                estimates_by_zoom=by_zoom, includes_transfer_delays=False,
                basis="Preview geometry, with area and boundary extrapolation for large grids")


def add_arguments(parser):
    group = parser.add_argument_group("Automatic maintainer coverage scan")
    group.add_argument("--world", action="store_true",
                       help="Scan an authorized Google 3D tile layer, resuming beside --output")
    group.add_argument("--strategy", choices=("edges", "positive", "exhaustive"),
                       help="Refine edges (default), all detected tiles or every target tile")
    group.add_argument("--zoom", type=int, metavar="N", help=f"Target tile zoom (default {OBSERVED})")
    group.add_argument("--seed-zoom", type=int, metavar="N", help="Initial global pass (default 5)")
    group.add_argument("--interior-zoom", type=int, metavar="N",
                       help="From this zoom retain full tiles in edges mode (default 11)")
    group.add_argument("--estimate-from", type=Path, metavar="SURFACE",
                       help="With --plan, estimate work from a local surface.geojson preview")
    group.add_argument("--parallel", type=int, metavar="N",
                       help=f"Maximum simultaneous tile requests (1 to {MAX_PARALLEL}, default {DEFAULT_PARALLEL})")
    group.add_argument("--connections", type=int, metavar="N",
                       help=f"HTTP/2 connections sharing the parallel cap (1 to {MAX_CONNECTIONS}, default {DEFAULT_CONNECTIONS})")
    group.add_argument("--premerge", action="store_true",
                       help="Merge settled leaf geometry in the background and verify it on export")
    group.add_argument("--native-multi", action="store_true",
                       help="Drive reusable Firefox handles directly with libcurl multi")
    group.add_argument("--retries", type=int, metavar="N",
                       help="Retry transient failures after backoff, 0 to 3 (default 0)")
    group.add_argument("--workers", type=int, metavar="N",
                       help=f"Tile decoding workers (1 to 32, default {DECODE_WORKERS})")
    group.add_argument("--interval", type=float, metavar="SECONDS",
                       help="Pace requests serially, at least 1 second between starts (default unpaced)")
    group.add_argument("--max-requests", type=int, metavar="COUNT",
                       help="Pause after this many requests, including layer checks, in this invocation")
    group.add_argument("--rolling", action="store_true",
                       help="Accept a mixture of daily editions, still positive hints only")
    offline = group.add_mutually_exclusive_group()
    offline.add_argument("--plan", action="store_true", help="Print costs and checkpoint progress offline")
    offline.add_argument("--snapshot", type=Path, metavar="FOLDER",
                         help="Offline export of the last fully completed zoom to a new folder")


def selected(args):
    return (args.world or args.plan or args.rolling or args.native_multi or args.premerge or args.retries is not None
            or any(v is not None for v in (args.snapshot, args.estimate_from, args.strategy, args.zoom, args.seed_zoom,
                                            args.interior_zoom, args.parallel, args.interval, args.max_requests,
                                            args.connections, args.workers)))


def run(parser, args):
    if (not args.world or args.check_viewer or args.live or args.captures or args.export or args.project
            or args.as_of is not None or args.min_zoom or args.require_zoom is not None):
        parser.error("Use scan options with --world alone. No other sources or viewer checks.")
    if args.estimate_from and not args.plan:
        parser.error("Use --estimate-from only with --world --plan.")
    if not args.output and not args.plan:
        parser.error("Choose a new --output folder. Reuse the name to resume a scan.")
    retries = 0 if args.retries is None else args.retries
    if not 0 <= retries <= 3:
        parser.error("Choose --retries from 0 to 3.")
    parallel = DEFAULT_PARALLEL if args.parallel is None else args.parallel
    if not 1 <= parallel <= MAX_PARALLEL:
        parser.error(f"Choose --parallel from 1 to {MAX_PARALLEL}.")
    connections = DEFAULT_CONNECTIONS if args.connections is None else args.connections
    workers = DECODE_WORKERS if args.workers is None else args.workers
    if not 1 <= connections <= MAX_CONNECTIONS or not 1 <= workers <= 32:
        parser.error(f"Choose --connections from 1 to {MAX_CONNECTIONS} and --workers from 1 to 32.")
    interval = args.interval if args.interval is not None else 0.
    if args.interval is not None and (not math.isfinite(interval) or not 1 <= interval <= 86400):
        parser.error("Choose a request interval of 1 to 86400 seconds.")
    if args.max_requests is not None and args.max_requests <= 0:
        parser.error("Choose a positive --max-requests.")
    connections = min(connections, 1 if interval else parallel)
    workers = min(workers, 1 if interval else parallel)
    try:
        plan = Plan.select(OBSERVED if args.zoom is None else args.zoom, args.seed_zoom,
                           args.interior_zoom, args.strategy or "edges")
        dest = args.output
        path = dest.with_name(dest.name+".scan.sqlite3") if dest else None
        if args.plan:
            details = plan.estimate(interval)
            details["parallel"] = 1 if interval else parallel
            details.update(connections=connections, workers=workers, retries=retries,
                           native_multi=args.native_multi, premerge=args.premerge)
            if args.estimate_from:
                details["preview_estimate"] = estimate_from(plan, args.estimate_from, interval)
            if path and path.is_file():
                with checkpoint(path, plan, read_only=True) as journal:
                    details.update(_progress(journal))
            print(json.dumps(details, indent=2))
            return
        if args.snapshot:
            if not path.is_file() or args.snapshot.resolve() == dest.resolve():
                raise ScanError("Use an existing scan and a separate --snapshot directory.")
            dest = args.snapshot
        if dest.exists():
            raise ScanError("Choose a new destination. Existing output is never replaced.")
        if not path.exists():
            _template(os.environ.get(TEMPLATE))
        with checkpoint(path, plan, read_only=bool(args.snapshot)) as journal:
            if not args.snapshot and journal.pending():
                with (journal.merging() if args.premerge else nullcontext(),
                      _provider(connections, native=args.native_multi, width=1 if interval else parallel) as layer):
                    complete = scan(journal, layer, interval=interval, maximum=args.max_requests,
                                    rolling=args.rolling, parallel=parallel, workers=workers, retries=retries)
                print("World metrics "+json.dumps(journal.performance), file=sys.stderr)
                if not complete:
                    print(json.dumps(dict(_progress(journal), performance=journal.performance), indent=2))
                    print("Paused at the tile budget. Repeat the command to resume.", file=sys.stderr)
                    return
            report = _export(journal, dest, bool(args.snapshot))
        print(json.dumps(report, indent=2))
        print(f"Saved local coverage files in {dest.resolve()}", file=sys.stderr)
    except KeyboardInterrupt:
        parser.exit(130, "Stopped. Repeat the command to resume verified tiles.\n")
    except ScanError as error:
        parser.error(str(error))
    except sqlite3.Error:
        parser.error("Cannot open or update the checkpoint. Check the path, free space and other scans.")
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError,
            RecursionError, sh.errors.GEOSException):
        if args.plan:
            parser.error("Cannot read the offline preview or scan checkpoint.")
        parser.error("Cannot compile a consistent coverage index. The scan checkpoint was retained.")
