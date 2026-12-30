"""Build or verify a versioned photo data release from an explicit private input register.

The build has no network step. No private paths, source DSFs, DEMs, contact
details, keys or flight records are included in the generated inventory.
"""
from itertools import groupby
import gzip
import hashlib
import json
from pathlib import Path
import re
import struct
import zipfile

from autoortho.photogrammetry import building_dsf as dsf, building_pack
from autoortho.photogrammetry import index_catalog as cat, placement_index as pi
from autoortho.photogrammetry.install import plain
from autoortho.updater import ed25519
from autoortho.updater.signing import sign_manifest
from . import google_surface, surface_index, world_release

PART = 256 << 20


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def save(path, blob):
    with path.open("xb") as output:
        output.write(blob)


def _asset(folder, tag, name, blob):
    save(folder/name, blob)
    return dict(name=name, tag=tag, sha256=digest(blob), size=len(blob))


def _source(root, item, *, templates=False):
    """Read staged, physically copied sources only. No live simulator mounts."""
    if (item.get("redistribute_index") is not True
            or not isinstance(item.get("permission"), str) or not item["permission"].strip()
            or not isinstance(item.get("credit"), str) or not item["credit"].strip()
            or (templates and item.get("redistribute_templates") is not True)):
        raise ValueError("Missing source permission, redistribution scope or credit")
    name = item["file"]
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,150}", name):
        raise ValueError("Expected a staged file beside the private input register")
    path = root/name
    plain(root)
    plain(path, directory=False)
    return path


def _pack(folder, tag, kind, region, number, blocks):
    """Give the reader exact, signed compressed ranges independent of ZIP parsing."""
    name = f"{kind}-{region}-{number}.zip"
    path = folder/name
    members = []
    with zipfile.ZipFile(path, "x", allowZip64=False) as archive:
        for entry, raw in blocks:
            member = zipfile.ZipInfo(digest(raw)+".bin")
            member.create_system = 3
            archive.writestr(member, raw, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
            members.append((entry, member))
    with path.open("rb") as stream:
        for entry, member in members:
            stream.seek(member.header_offset+26)
            n, extra = struct.unpack("<HH", stream.read(4))
            start = member.header_offset+30+n+extra
            stream.seek(start)
            blob = stream.read(member.compress_size)
            entry[kind] = dict(name=name, tag=tag, offset=start, total=path.stat().st_size,
                               size=len(blob), sha256=digest(blob), length=member.file_size, crc=member.CRC)
            cat.Asset.parse(entry[kind], kind).unpack(blob)


def _layers(folder, tag, root, items, previous, credits):
    # The register is region-sorted. Flush each part as it fills so building
    # another continent never holds onto the previous one's placement tables.
    records = []
    for region, group in groupby(items, key=lambda item: item["region"]):
        _region(folder, tag, root, group, previous, credits, records, region)
    return records


def _region(folder, tag, root, items, previous, credits, records, region):
    chunks = {}
    sizes = {}
    parts = {}

    def flush(kind):
        number = parts.get(kind, 0)+1
        _pack(folder, tag, kind, region, number, chunks.pop(kind))
        sizes[kind], parts[kind] = 0, number

    def append(kind, record, data):
        if sizes.get(kind, 0)+len(data) > PART and chunks.get(kind):
            flush(kind)
        chunks.setdefault(kind, []).append((record, data))
        sizes[kind] = sizes.get(kind, 0)+len(data)

    for spec in items:
        if not re.fullmatch("[a-z0-9-]{1,48}", region):
            raise ValueError("Invalid region")
        recipes = spec.get("templates") is True
        path = _source(root, spec, templates=recipes)
        credits.add(spec["credit"].strip())
        tile, role, bounds = tuple(spec["tile"]), spec["role"], tuple(spec["bounds"])
        if not pi.valid_bounds(bounds) or role not in pi.ROLES:
            raise ValueError("Invalid placement request")
        stamp = building_pack._stamp(path)
        layer = pi.identify(tile, path, role, stamp, lambda: None)
        if layer.digest.hex() != spec["sha256"]:
            raise ValueError("The staged DSF does not match the input register")
        record = dict(tile=list(tile), role=role, bounds=list(bounds), source_sha256=layer.digest.hex())
        records.append(record)
        old = next((w for w in previous.get(layer, ()) if w.bounds == bounds), None)
        if old and (not recipes or old.rules):
            record["placements"] = _description(old.table)
            if recipes:
                record["rules"] = _description(old.rules)
            continue
        rows = dsf.placements(path, tile, role, bounds)
        pi.confirm(path, stamp)
        table = pi.encode(layer, bounds, rows)
        rules = pi.templates(table, rows) if recipes else None
        if rows != pi.decode(layer, bounds, table, lambda: None, rules):
            raise ValueError("Placement comparison failed")
        append("placements", record, table)
        if recipes:
            append("rules", record, rules)
    for kind in sorted(chunks):
        flush(kind)


def _description(a):
    return dict(name=a.name, tag=a.tag, sha256=a.digest, size=a.size,
                offset=a.offset, total=a.total, length=a.length, crc=a.crc)


def _signed(spec, catalog, secret):
    body = dict(schema=1, reader=1, channel=cat.CHANNEL_PATH, provider=cat.SOURCE,
                sequence=spec["sequence"], issued=spec["issued"], expires=spec["expires"],
                catalog=catalog)
    return cat.canonical(dict(signed=body, signature=sign_manifest(cat.canonical(body), secret)))+b"\n"


def build(register, output, secret, *, previous=None):
    """Only explicitly listed inputs are eligible. An incomplete build has no channel file."""
    root = register.parent
    spec = json.loads(register.read_bytes())
    tag = spec["tag"]
    if not cat.TAG.fullmatch(tag):
        raise ValueError("Expected a photo-v1-YYYYMMDD.N release tag")
    layers = sorted(spec["layers"], key=lambda x: (x["region"], x["role"], x["tile"],
                                                  x["bounds"], x["sha256"]))
    local_only = spec.get("mode") == "local-only"
    if ((not layers and not spec.get("surface")) != local_only
            or spec.get("mode") not in ("local-only", "indexed")):
        raise ValueError("Only an explicit local-only release can have no coverage or layers")
    keys = [ed25519.public_key(secret)]
    old = None
    if previous:
        old = open_catalog(previous, keys, expired=True)
        if spec["sequence"] <= old.head.sequence or old.head.catalog.tag == tag:
            raise ValueError("Use a new tag and higher sequence")
    output.mkdir(parents=True, exist_ok=False)
    credits = {"AutoOrtho photogrammetry data format v1"}
    surface = None
    world = False
    if source := spec.get("surface"):
        path = _source(root, source)
        world = source.get("format") == world_release.FORMAT
        if world:
            data = world_release.compile_world(path, source, spec["issued"])
        else:
            if "format" in source:
                raise ValueError("Unknown coverage input format")
            if path.stat().st_size > google_surface.LIMIT:
                raise ValueError("Oversized coverage export")
            doc = google_surface.normalize(path.read_bytes(), source)
            data = surface_index.build(doc)
        surface_index.SurfaceIndex(data, positive_only=world)
        credits.add(source["credit"].strip())
        if old and old.surface and old.surface.digest == digest(data):
            a = old.surface
            surface = dict(name=a.name, tag=a.tag, sha256=a.digest, size=a.size)
        else:
            surface = _asset(output, tag, "coverage.bin.gz", data)
    windows = _layers(output, tag, root, layers, old.layers if old else {}, credits)
    doc = dict(schema=1, provider=cat.SOURCE, surface=surface, windows=windows)
    if world:
        doc["surface_scope"] = cat.WORLD_HINTS
    packed = gzip.compress(cat.canonical(doc), compresslevel=6, mtime=0)
    asset = _asset(output, tag, "catalog.bin.gz", packed)
    message = _signed(spec, asset, secret)
    head = cat.Head.parse(message, spec["issued"], keys=keys)
    catalog = cat.Catalog(head, packed)
    cat.Revision.open(catalog, data if surface else b"")
    if local_only:
        credits.add("Local checks only. No global surface boundaries or building records are included.")
    save(output/"NOTICE.txt", ("\n".join(sorted(credits))+"\n").encode())
    report = dict(schema=1, tag=tag, sequence=head.sequence, mode=spec["mode"],
                  source_sha256=source["sha256"] if source else None,
                  layer_windows=len(windows), templates=sum("rules" in w for w in windows),
                  dependencies=sorted({a.tag for a in assets(catalog) if a.tag != tag}),
                  files={p.name: file_digest(p) for p in sorted(output.iterdir())})
    if len(report["files"])+2 > 1000:
        raise ValueError("Too many GitHub assets")
    save(output/"build-report.json", cat.canonical(report)+b"\n")
    save(output/"channel.json", message)
    return report


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def assets(catalog):
    if catalog.surface:
        yield catalog.surface
    for windows in catalog.layers.values():
        for window in windows:
            yield window.table
            if window.rules:
                yield window.rules


def open_catalog(folder, keys=None, *, expired=False):
    import time
    head = cat.Head.parse((folder/"channel.json").read_bytes(), time.time(),
                          keys=keys, expired=expired)
    return cat.Catalog(head, (folder/"catalog.bin.gz").read_bytes())


def check_inventory(folder, catalog):
    """Check the operator's upload list. Trust data through the signed catalog only."""
    plain(folder)
    tag = catalog.head.catalog.tag
    names = {"NOTICE.txt", "catalog.bin.gz"}
    refs = set()
    for asset in assets(catalog):
        if asset.tag == tag:
            names.add(asset.name)
        else:
            refs.add(asset.tag)
    if {p.name for p in folder.iterdir()} != names | {"channel.json", "build-report.json"}:
        raise ValueError("Unexpected or missing release files")
    for name in names | {"channel.json", "build-report.json"}:
        plain(folder/name, directory=False)
    report = json.loads((folder/"build-report.json").read_bytes())
    windows = [w for group in catalog.layers.values() for w in group]
    mode = "indexed" if windows or catalog.surface else "local-only"
    if (report.get("files") != {name: file_digest(folder/name) for name in names}
            or report.get("schema") != 1 or report.get("tag") != tag
            or report.get("sequence") != catalog.head.sequence
            or report.get("mode") != mode or report.get("dependencies") != sorted(refs)
            or report.get("layer_windows") != len(windows)
            or report.get("templates") != sum(w.rules is not None for w in windows)):
        raise ValueError("Release inventory does not match the catalog")


def verify(folder, keys=None, *, dependencies=(), online=None, active=False):
    """Verify every member from local release folders or the published immutable tags."""
    catalog = open_catalog(folder, keys)
    check_inventory(folder, catalog)
    if active:
        if not online or online.get()[0] != (folder/"channel.json").read_bytes():
            raise ValueError("Published pointer does not match the selected release")
    sources = {catalog.head.catalog.tag: folder}
    for dep in dependencies:
        prev = open_catalog(dep, keys, expired=True)
        if prev.head.catalog.tag in sources:
            raise ValueError("Duplicate release")
        sources[prev.head.catalog.tag] = dep

    def read(asset):
        if online:
            return online.get(asset)
        if asset.tag not in sources:
            raise ValueError("Missing dependent release "+asset.tag)
        path = sources[asset.tag]/asset.name
        if path.stat().st_size != (asset.total or asset.size):
            raise ValueError("Incorrect asset size")
        with path.open("rb") as stream:
            stream.seek(asset.offset)
            return asset.verify(stream.read(asset.size))

    if online:
        read(catalog.head.catalog)
    cat.Revision.open(catalog, read(catalog.surface) if catalog.surface else b"")
    for layer, windows in catalog.layers.items():
        for window in windows:
            raw = window.table.unpack(read(window.table))
            rules = window.rules.unpack(read(window.rules)) if window.rules else None
            pi.decode(layer, window.bounds, raw, lambda: None, rules)
    return catalog


def rollback(catalog, active, now, expires, secret):
    """Point at verified historical assets with a fresh, monotonically increasing version."""
    target = catalog.head
    if target.sequence >= active.sequence or not now < expires <= target.expires:
        raise ValueError("Expected a valid earlier data release")
    spec = dict(sequence=active.sequence+1, issued=now, expires=expires)
    desc = json.loads(target.body)["catalog"]
    return _signed(spec, desc, secret)
