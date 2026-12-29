"""Count outcomes and requested mesh depths in one local, sanitized Earth HAR.

Use separate short exports for different camera movements. Do not log
locations, full URLs, headers, bodies, timestamps or browser error text.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import blake2b
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit


MAX_HAR = 512 * 1024 * 1024
MAX_SECTION = 8 * 1024 * 1024
CHUNK = 256 * 1024
ENTRIES = re.compile(r'(?<!\\)"entries"\s*:\s*\[')
RESOURCE = re.compile(r"/rt/earth/(PlanetoidMetadata|BulkMetadata|NodeData)(?:/|$)")
TEXTURE = re.compile(r"!2e([0-9]+)(?:!|$)")
NODE = re.compile(r"pb=!1m2!1s([0-7]{1,32})!2u[0-9]+(?:!|$)")


def _outcome(entry, response):
    for obj in (entry, response):
        if obj.get("_canceled") is True or obj.get("_cancelled") is True:
            return "cancelled"
        if obj.get("_error") in ("net::ERR_ABORTED", "NS_BINDING_ABORTED"):
            # The browser need not specify whether a turn caused this.
            return "aborted"
    if entry.get("_error") or response.get("_error"):
        return "other_error"
    status = response.get("status")
    if type(status) is not int or status <= 0:
        return "unknown"
    if not 200 <= status < 300:
        return "other_http"
    if any(obj.get("_fromCache") in (True, "disk", "memory") or
           obj.get("_fromDiskCache") is True or obj.get("_fromMemoryCache") is True
           for obj in (entry, response)):
        return "cached"
    size = response.get("_transferSize")
    if type(size) is not int or size < 0:
        return "http_2xx_size_unknown"
    return "http_2xx_with_bytes" if size else "http_2xx_zero_bytes"


def summarize(har):
    try:
        entries = har["log"]["entries"]
    except (TypeError, KeyError):
        raise ValueError("Invalid HAR structure") from None
    if not isinstance(entries, list):
        raise ValueError("Invalid HAR entries")
    return _summarize(entries)


def _summarize(entries):
    counts = defaultdict(Counter)
    depths = defaultdict(Counter)
    mesh = Counter()
    transfers = Counter()
    formats = Counter()
    with_content = 0
    branches = defaultdict(set)
    pending = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        request = entry.get("request")
        if not isinstance(request, dict) or request.get("method") != "GET":
            continue
        url = request.get("url")
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme != "https" or parsed.hostname != "kh.google.com":
            continue
        match = RESOURCE.match(parsed.path)
        if not match:
            continue
        response = entry.get("response")
        if not isinstance(response, dict):
            response = {}
        outcome = _outcome(entry, response)
        kind = match[1]
        counts[kind][outcome] += 1
        if kind == "NodeData":
            path = unquote(parsed.path[match.end():])
            node = NODE.match(path)
            # These are requested enums, never evidence of the returned codec.
            texture = TEXTURE.search(path) if node else None
            code = texture[1] if texture else "unknown"
            formats[code if code in ("1", "6", "unknown") else "other"] += 1
            content = response.get("content")
            if isinstance(content, dict) and isinstance(content.get("text"), str) and content["text"]:
                with_content += 1
            depth = str(len(node[1])) if node else "unknown"
            depths[depth][outcome] += 1
            mesh["entries"] += 1
            if node and len(node[1]) >= 16:
                branches[depth].add(node[1][:16])
            size = response.get("_transferSize")
            if type(size) is int and size >= 0:
                mesh["transfer_bytes"] += size
                transfers[depth] += size
            else:
                mesh["size_unknown"] += 1
            # Count recurrences in export order. No need to retain URLs
            # or distinguish why a resource was requested again.
            key = blake2b(url.encode("utf-8"), digest_size=16).digest()
            if key in pending:
                mesh["listed_again_after_abort"] += 1
                pending.remove(key)
            if outcome in ("aborted", "cancelled"):
                pending.add(key)
                if type(size) is int and size > 0:
                    mesh["aborts_with_bytes"] += 1
                    mesh["aborted_transfer_bytes"] += size
    result = {"resources": dict(counts), "requested_mesh_depths": dict(depths)}
    if mesh:
        result["mesh"] = dict(mesh, requested_texture_formats=dict(formats),
                              entries_with_content=with_content, transfer_bytes_by_depth=dict(transfers),
                              level16_prefixes_by_depth={d: len(keys) for d, keys in branches.items()})
    return result


def _entries(f):
    """Stream a UTF-8 HAR. Bound the envelope and each entry independently."""
    decoder = json.JSONDecoder()
    buf = f.read(CHUNK)
    while not (match := ENTRIES.search(buf)):
        if len(buf) >= MAX_SECTION or not (part := f.read(CHUNK)):
            raise ValueError("Missing HAR entries")
        buf += part
    if match.end() > MAX_SECTION:
        raise ValueError("Oversized HAR header")
    head = buf[:match.end()]
    pos = match.end()

    def advance():
        """Move to the next token, including across a chunk boundary."""
        nonlocal pos, buf
        while True:
            while pos < len(buf) and buf[pos] in " \t\r\n":
                pos += 1
            if pos < len(buf):
                return buf[pos]
            buf = f.read(CHUNK)
            if not buf:
                raise ValueError("Incomplete HAR")
            pos = 0

    first = True
    while advance() != "]":
        if not first:
            if buf[pos] != ",":
                raise ValueError("Missing HAR separator")
            pos += 1
            advance()
        if buf[pos] != "{":
            raise ValueError("Invalid HAR entry")
        while True:
            try:
                entry, end = decoder.raw_decode(buf, pos)
                break
            except json.JSONDecodeError:
                # A response may span several buffers. Grow geometrically
                # to avoid repeatedly parsing a large base64 string.
                length = len(buf) - pos
                if length >= MAX_SECTION or not (part := f.read(max(CHUNK, length))):
                    raise ValueError("Invalid or oversized HAR entry") from None
                buf, pos = buf[pos:] + part, 0
        if end - pos > MAX_SECTION:
            raise ValueError("Oversized HAR entry")
        yield entry
        first = False
        pos = end

    # Validate the enclosing document with a placeholder in the streamed
    # array. A truncated paste must never produce a partial report.
    tail = buf[pos:] + f.read(MAX_SECTION + 1)
    if len(tail) > MAX_SECTION:
        raise ValueError("Oversized HAR trailer")
    envelope = json.loads(head + "true" + tail)
    if not isinstance(envelope, dict) or not isinstance(envelope.get("log"), dict):
        raise ValueError("Invalid HAR structure")
    if envelope["log"].get("entries") != [True]:
        raise ValueError("Invalid HAR entries")


def read(path):
    if path.stat().st_size > MAX_HAR:
        raise ValueError("Oversized HAR")
    with path.open("r", encoding="utf-8-sig") as f:
        return _summarize(_entries(f))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("har", type=Path)
    args = parser.parse_args()
    try:
        result = read(args.har)
    except (OSError, ValueError, RecursionError):
        parser.error("Use a complete sanitized UTF-8 HAR under 512 MiB with entries under 8 MiB.")
    print(json.dumps(result, indent=2, sort_keys=True))
