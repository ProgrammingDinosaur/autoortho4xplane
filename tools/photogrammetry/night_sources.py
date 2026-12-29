"""Offline, local-only adapters for the night material comparison.

Rasterio and h5py are optional builder dependencies. Never import them in the
scenery worker. Accept only trusted data extracts (no URLs or VRT recipes).
"""
from collections import Counter
import json
import math
from pathlib import Path
import re

import numpy as np

from autoortho.photogrammetry.geo import Cell, axes, wrap
from autoortho.photogrammetry.night_context import MAX_EDGE_M


def _window(cell, west, north, dx, dy, width, height):
    x = (cell.lon - west) / dx
    y = (north - cell.lat) / dy
    rx, ry = cell.width/(2*dx), cell.height/(2*dy)
    i, j = max(0, math.floor(x-rx)), max(0, math.floor(y-ry))
    k, l = min(width, math.ceil(x+rx)), min(height, math.ceil(y+ry))
    if k <= i or l <= j:
        return None
    # Use physical overlap rather than counting touched samples. Longitude
    # scales by the cosine of latitude, including along a partial edge.
    a = np.arange(i, k)
    b = np.arange(j, l)
    ew = (np.minimum(a+1, x+rx)-np.maximum(a, x-rx))/(2*rx)
    rad = math.pi/180
    sn = np.sin((north-dy*np.maximum(b, y-ry))*rad) - np.sin((north-dy*np.minimum(b+1, y+ry))*rad)
    sn /= 2*math.cos(cell.lat*rad)*math.sin(cell.height*rad*.5)
    return np.s_[j:l, i:k], sn[:, None]*ew


def _sample(values, weight, quality, audit=None):
    ok = np.isfinite(values) & (values >= 0) & np.isfinite(quality) & (quality > 0)
    if not np.any(ok):
        return None
    weights = weight[ok]*np.broadcast_to(quality, values.shape)[ok]
    covered = float(weights.sum())
    if covered < 1/127:
        return None
    if audit is not None:
        audit.append((values[ok], weights, float(weight[ok].sum())))
    return float(np.dot(values[ok], weights)/covered), min(1., covered)


class WorldPop:
    """One annual, flare/volcano-filtered VIIRS VNL covariate (WP00772)."""
    product = "WorldPop/VNL-FVF"
    def __init__(self, path):
        import rasterio
        path = Path(path)
        m = re.fullmatch(r"[a-z]{3}_viirs_fvf_(20[0-9]{2})_100m_v1\.tif", path.name, re.I)
        if not m or not path.is_file():
            raise ValueError("Give a local WorldPop VIIRS-FVF annual GeoTIFF with its published filename")
        self.year = int(m[1])
        self.data = r = rasterio.open(path, mode="r", driver="GTiff")
        t = r.transform
        if (r.crs != rasterio.crs.CRS.from_epsg(4326) or r.count != 1 or t.b or t.d
                or abs(t.a-1/1200) > 1.e-8 or abs(t.e+1/1200) > 1.e-8
                or r.scales != (1.,) or r.offsets != (0.,) or r.nodata is None):
            r.close()
            raise ValueError("Unexpected WorldPop grid, scale or projection")
        self.grid = t.c, t.f, t.a, -t.e, r.width, r.height

    def sample(self, cell, audit=None):
        result = _window(cell, *self.grid)
        if not result:
            return None
        region, weight = result
        values = self.data.read(1, window=region, masked=True, out_dtype="float64").filled(np.nan)
        # Resampled annual field. No equivalent per-pixel observation
        # counts in this source. Never assign it the weight of full QA.
        return _sample(values, weight, .60, audit)

    def close(self):
        self.data.close()


class BlackMarble:
    """NASA VNP46A4 collection 002, all-angle, snow-free annual observations."""
    product = "NASA/VNP46A4.002"
    MAIN = "AllAngle_Composite_Snow_Free"

    def __init__(self, path):
        import h5py
        path = Path(path)
        m = re.fullmatch(r"VNP46A4\.A(\d{4})001\.h(\d\d)v(\d\d)\.002\.\d{13}\.h5", path.name)
        if not m or not path.is_file() or int(m[2]) >= 36 or int(m[3]) >= 18:
            raise ValueError("Expected an annual VNP46A4 collection 002 tile with its published filename")
        self.year = int(m[1])
        self.grid = int(m[2])*10-180, 90-int(m[3])*10, 1/240, 1/240, 2400, 2400
        self.data = h5py.File(path, "r")
        try:
            groups = self.data["HDFEOS/GRIDS"]
            found = [g["Data Fields"] for g in groups.values() if "Data Fields" in g
                     and self.MAIN in g["Data Fields"]]
            if len(found) != 1:
                raise ValueError("Ambiguous night-light product")
            fields = found[0]
            self.layers = [fields[k] for k in (self.MAIN, self.MAIN+"_Quality",
                           self.MAIN+"_Num", self.MAIN+"_Std", "Land_Water_Mask")]
            for layer in self.layers:
                if layer.shape != (2400, 2400) or layer.dtype.kind not in "fui":
                    raise ValueError("Unexpected Black Marble array")
            for layer in (self.layers[0], self.layers[3]):
                attrs = layer.attrs
                if (layer.dtype.kind != "f" or
                        float(np.asarray(attrs.get("scale_factor", 1.)).item()) != 1.
                        or float(np.asarray(attrs.get("add_offset", attrs.get("offset", 0.))).item()) != 0.):
                    raise ValueError("Unexpected Black Marble radiance scaling")
        except BaseException:
            self.data.close()
            raise

    def sample(self, cell, audit=None):
        result = _window(cell, *self.grid)
        if not result:
            return None
        region, weight = result
        r, qa, n, sd, land = [a[region].astype("f8") for a in self.layers]
        # Collection 2 guide tables 6, 11 and 12. Exclude reconstituted
        # pixels, snow, water and mixed coastlines. A real zero can pass.
        keep = ((qa == 0) & (n > 3) & (n < 65535) & (sd >= 0) &
                np.isfinite(sd) & ((land == 0) | (land == 1)))
        q = np.minimum(1., n/30.)/(1.+np.maximum(sd, 0)/(1.+np.maximum(r, 0)))
        return _sample(r, weight, np.where(keep, q, 0.), audit)

    def close(self):
        self.data.close()


def annual(path):
    return BlackMarble(path) if path.suffix == ".h5" else WorldPop(path)


# Only classes that actually say how a building is used. A residential or
# commercial district, a name or a point inside it is insufficient.
_CLASSES = (
    ("house", "detached", "bungalow", "semidetached_house", "dwelling_house", "terrace"),
    ("apartments", "dormitory"),
    ("office",), ("hotel",), ("hospital",), ("retail", "supermarket"),
    ("industrial", "factory", "warehouse"), ("school", "college", "university", "kindergarten"),
    ("parking",), ("mixed_use",),
)
KINDS = {label: i+1 for i, names in enumerate(_CLASSES) for label in names}


def footprint(item):
    """Reduce a single unambiguous building polygon to a modest oriented box.

    Avoid qualifying courtyards, broad civic complexes or disconnected parts
    as one facade. Position, dimension and orientation carry no permission to
    light the surface. The modeller must still find matching walls.
    """
    import shapely
    prop = item.get("properties") or {}
    geom = item.get("geometry") or {}
    if (item.get("type") != "Feature" or prop.get("is_underground")
            or prop.get("building:part") or prop.get("min_height") not in (None, 0, "0")
            or geom.get("type") != "Polygon"):
        return None
    kind = KINDS.get(prop.get("class") or prop.get("building"))
    rings = geom.get("coordinates")
    if not kind or not rings or len(rings) != 1 or not 4 <= len(rings[0]) <= 512:
        return None
    points = np.asarray(rings[0], dtype="f8")
    if (points.ndim != 2 or points.shape[1] not in (2, 3) or not np.isfinite(points).all()
            or np.max(np.abs(points[:, 0])) > 180 or np.max(np.abs(points[:, 1])) >= 85
            or not np.array_equal(points[0], points[-1])):
        return None
    lat = float(points[:, 1].mean())
    lon = float(points[0, 0])
    east, north = axes(lat)
    shape = shapely.Polygon(np.column_stack(((wrap(points[:, 0]-lon))*east, (lat-points[:, 1])*north)))
    if not shape.is_valid or shape.area < 12:
        return None
    box = shape.minimum_rotated_rectangle
    if box.geom_type != "Polygon" or box.area <= 0:
        return None
    ratio = min(1., shape.area / box.area)
    if ratio < .75:
        return None
    corners = np.array(box.exterior.coords)
    vectors = corners[1:3]-corners[0:2]
    edges = [(round(math.hypot(*v)*10), round(math.degrees(math.atan2(v[1], v[0]))*100) % 18000)
             for v in vectors]
    (width, angle), (depth, _) = sorted(edges, key=lambda p: (-p[0], p[1]))
    if depth < 20 or width > 10*MAX_EDGE_M:
        return None
    h = prop.get("height")
    height = float(h) if h is not None else 0.
    if not 0 <= height <= 1100:
        return None
    x, z = box.centroid.coords[0]
    lat7 = round((lat-z/north)*1.e7)
    lon7 = round(wrap(lon+x/east)*1.e7)
    if lon7 == 1800000000:
        lon7 = -1800000000
    confidence = min(.98, .45+.53*ratio)
    return lat7, lon7, width, depth, angle, round(10*height), kind, round(255*confidence)


def buildings(paths, stats=None):
    """Return deduplicated records by L16 cell. Shared extracted features can overlap."""
    import hashlib
    stats = Counter() if stats is None else stats
    seen = {}
    conflicts = set()
    for path in paths:
        if not path.is_file() or path.stat().st_size > 128 << 20:
            raise ValueError("Expected local building extracts up to 128 MiB each")
        doc = json.loads(path.read_bytes())
        if doc.get("type") != "FeatureCollection" or "crs" in doc:
            raise ValueError("Expected WGS84 GeoJSON features")
        for item in doc["features"]:
            stats["features"] += 1
            try:
                record = footprint(item)
                if record is not None:
                    key = item.get("id") or (item.get("properties") or {}).get("id")
                    token = str(key) if key else repr(record[:5])
                    if token in seen and seen[token] != record:
                        conflicts.add(token)
                    seen[token] = record
            except (ValueError, TypeError, OverflowError, AttributeError):
                stats["invalid"] += 1
    stats["conflicting_ids"] += len(conflicts)
    result = {}
    for token in sorted(seen.keys()-conflicts):
        record = seen[token]
        lat, lon = record[:2]
        key = Cell.at(lat*1.e-7, lon*1.e-7).ident
        stable = int.from_bytes(hashlib.sha256(token.encode()).digest()[:3], "little") or 1
        result.setdefault(key, []).append((*record, stable))
        stats["footprints"] += 1
    return result
