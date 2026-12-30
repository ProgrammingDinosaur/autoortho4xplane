"""Import an authorized Google 3D surface export or locally reconstructed positives.

The optional official Maps Datasets download needs export permission in
the owner's Cloud project and an OAuth access token supplied by the operator.
This developer tool is never invoked from the app.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from .surface_index import SOURCE


VIEWER_DATASET = "bcf6598c-7603-4698-9493-9e927d8d3d38"
VIEWER = "https://maps-docs-team.web.app/samples/3d-coverage-map/dist/"
VIEWER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:162.0) Gecko/20100101 Firefox/162.0",
    "Accept-Language": "es-MX,es;q=0.9,en-US;q=0.8,en;q=0.7",
    "Alt-Used": "maps-docs-team.web.app",
    "Connection": "keep-alive",
}
LIMIT = 256 << 20
RESOURCE = re.compile(r"projects/[A-Za-z0-9_-]{1,80}/datasets/[a-zA-Z0-9_-]{1,128}")


class ExportUnavailable(ValueError):
    """Fixed messages only. Safe to show without disclosing transport credentials."""


@contextmanager
def _curl(url, *, headers, timeout, allow_redirects, stream):
    from curl_cffi import CurlHttpVersion, CurlOpt, requests
    # No browser state, implicit credentials, redirects or automatic retries.
    options = {CurlOpt.MAXFILESIZE_LARGE: LIMIT}
    try:
        with requests.Session(impersonate="firefox", trust_env=False, curl_options=options) as session:
            viewer = url.startswith(VIEWER)
            with session.stream("GET", url, headers=headers, allow_redirects=False,
                                default_headers=not viewer, accept_encoding="gzip, deflate, br, zstd",
                                http_version=CurlHttpVersion.V3 if viewer else None,
                                discard_cookies=True, timeout=timeout) as response:
                yield response
    except requests.RequestsError:
        raise ExportUnavailable("Coverage request failed. No output was written.") from None


def _read(url, limit, headers=None, get=None):
    content = bytearray()
    with (get or _curl)(url, headers=headers or {}, allow_redirects=False,
                        stream=True, timeout=(8, 30)) as response:
        if response.status_code != 200:
            raise ExportUnavailable(f"Coverage unavailable (HTTP {int(response.status_code)})")
        for part in response.iter_content(None):
            if len(content)+len(part) > limit:
                raise ValueError("Coverage export too large")
            content.extend(part)
    return bytes(content)


def verify_viewer(get=None):
    """Verify the public sample still names this dataset. Never execute its script."""
    # A conditional GET can return 304. We need the HTML to find the current script.
    document = {
        **VIEWER_HEADERS,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Priority": "u=0, i",
    }
    html = _read(VIEWER, 1 << 20, document, get)
    sources = re.findall(rb'<script\b[^>]*\bsrc=["\']\./(assets/index-[\w-]+\.js)["\']', html)
    if len(sources) != 1:
        raise ExportUnavailable("Coverage viewer changed. Review the public sample.")
    asset = {
        **VIEWER_HEADERS,
        "Accept": "*/*",
        "Referer": VIEWER,
        "Sec-Fetch-Dest": "script",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    script = _read(VIEWER+sources[0].decode("ascii"), 1 << 20, asset, get)
    # This is only a layer identity check. It cannot certify a complete survey.
    found = re.findall(rb"""getDatasetFeatureLayer\(\s*['"\x60]([a-f0-9-]+)['"\x60]\s*\)""", script)
    if found != [VIEWER_DATASET.encode("ascii")]:
        raise ExportUnavailable("Coverage layer changed. Review the public sample.")
    return VIEWER_DATASET


def download(resource, get=None):
    """Read a single operator-specified resource through the documented API."""
    if not RESOURCE.fullmatch(resource):
        raise ValueError("Expected projects/PROJECT/datasets/DATASET")
    token = os.environ.get("AO_GOOGLE_DATASET_TOKEN")
    if not token:
        raise ExportUnavailable("An authorized export token is required")
    url = f"https://mapsplatformdatasets.googleapis.com/download/v1/{resource}:download?alt=media"
    headers = {"Authorization": "Bearer "+token, "X-Goog-User-Project": resource.split("/")[1]}
    return _read(url, LIMIT, headers, get)


def _kml(text):
    # Only explicit polygons. No KMZ extraction, external links, XML includes
    # or non-polygon geometry that could silently leave an incomplete survey.
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("Unexpected KML declaration")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise ValueError("Malformed KML") from error
    for element in root.iter():
        element.tag = element.tag.split("}")[-1]
        if element.tag in {"NetworkLink", "Point", "LineString", "Model", "GroundOverlay", "Track"}:
            raise ValueError("Expected a self-contained polygon layer")
    features = []
    for polygon in root.iter("Polygon"):
        outer = polygon.findall("outerBoundaryIs")
        if len(outer) != 1:
            raise ValueError("Invalid KML boundary")
        rings = []
        for boundary in outer + polygon.findall("innerBoundaryIs"):
            coords = boundary.findall("LinearRing/coordinates")
            if len(coords) != 1 or not coords[0].text:
                raise ValueError("Missing KML coordinates")
            values = [pair.split(",") for pair in coords[0].text.split()]
            if any(len(pair) not in (2, 3) for pair in values):
                raise ValueError("Invalid KML coordinates")
            rings.append([[float(v[0]), float(v[1])] for v in values])
        features.append(dict(type="Feature", geometry=dict(type="Polygon", coordinates=rings)))
    return dict(type="FeatureCollection", features=features)


def normalize(raw, spec, *, original=False):
    """Preserve holes. Only an explicit exhaustive footprint permits negative cells."""
    if not 0 < len(raw) <= LIMIT or hashlib.sha256(raw).hexdigest() != spec["sha256"]:
        raise ValueError("The export does not match the registered edition")
    if spec.get("source") != SOURCE or spec.get("layer") != "3d-surface":
        raise ValueError("Expected the Google 3D surface source")
    text = raw.decode("utf-8-sig")
    data = _kml(text) if text.lstrip().startswith("<") else json.loads(text)
    if (not isinstance(data, dict) or data.get("type") != "FeatureCollection" or "crs" in data
            or data.get("layer", "3d-surface") != "3d-surface"
            or data.get("source", SOURCE) != SOURCE):
        raise ValueError("Expected WGS84 Google surface polygons")
    # The viewer can omit or simplify features. A recorded view can never
    # certify an empty cell, even if the register requests a full survey.
    if original and "viewer_dataset" in data:
        raise ValueError("Expected original data, received a viewer capture")
    if "viewer_dataset" in data and (
            data["viewer_dataset"] != VIEWER_DATASET or spec.get("complete_bounds") is not None
            or data.get("complete_bounds") is not None or data.get("as_of") != spec.get("as_of")):
        raise ValueError("Viewer coverage is positive-only and tied to its capture time")
    return dict(type="FeatureCollection", features=data["features"], source=SOURCE,
                layer="3d-surface", as_of=spec["as_of"], expires=spec["expires"],
                complete_bounds=spec.get("complete_bounds"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("resource")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    raw = download(args.resource)
    with args.output.open("xb") as stream:
        stream.write(raw)
    print("Local export SHA-256", hashlib.sha256(raw).hexdigest())


if __name__ == "__main__":
    main()
