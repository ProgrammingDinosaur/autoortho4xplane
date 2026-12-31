"""Serve generated packets only on loopback, through the production curl transport."""
from contextlib import ExitStack, contextmanager
import gzip
import itertools
import json
import os
import shutil
import subprocess
import sys
from unittest.mock import patch

from autoortho.photogrammetry import rocktree
from autoortho.photogrammetry.fixtures import boxes
from autoortho.photogrammetry.geo import TOP_LEVEL, Cell
from tools.photogrammetry.loopback import Fixture, certificate
from tools.photogrammetry.packet_fixture import city_blocks, field, packet, var


class City:
    def __init__(self, centre, msl, refuse, *, blocks=False, packet_kib=0, closeup=False, radius=3,
                 charts=False):
        if type(radius) is not int or not 3 <= radius <= 18:
            raise ValueError("Invalid loopback city radius")
        if not 0 <= packet_kib <= 512:
            raise ValueError("Invalid loopback packet size")
        self.closeup = closeup and blocks
        self.charts = charts
        self.blocks, self.minimum = blocks, packet_kib*1024
        cell = Cell.at(*centre)
        self.cells = {}
        self.msl = msl
        self.tree = {}
        self.refuse = refuse
        self.calls = self.nodes = self.node_bytes = 0
        self.roots = self.pages = self.metadata_bytes = 0
        self.deny_nodes = False
        self.requested = None  # Optional distinct path counts for generated data only.
        self.jpg = boxes(cell, 16)[0].jpeg
        for a, b in itertools.product(range(-radius, radius+1), repeat=2):
            current = Cell(cell.row+a, cell.col+b)
            path = current.path()
            self.cells[path] = current
            for i in range(1, 17):
                self.tree[path[:i]] = 0 if i >= TOP_LEVEL else 8
            for level in range(TOP_LEVEL, 16):
                area = current.parent(level)
                self.cells[area.path()] = area

    def bulk(self, prefix):
        body = field(2, var(16)+var(1))
        if self.closeup and len(prefix) == 20 and prefix[:16] in self.cells:
            descendants = (("".join(digits), 4 if n == 2 else 0)
                           for n in (1, 2) for digits in itertools.product("0123", repeat=n)
                           # Each L21 quarter has all its walls in one L22 node.
                           if n == 1 or int(digits[0]) == int(digits[1]) ^ 3)
        elif len(prefix) == 16 and prefix in self.cells:
            descendants = (("".join(digits), 4 if n == 4 and not self.closeup else 0)
                           for n in range(1, 5) for digits in itertools.product("0123", repeat=n))
        else:
            descendants = ((k[len(prefix):], flags) for k, flags in self.tree.items()
                           if k.startswith(prefix) and 1 <= len(k)-len(prefix) <= 4)
        for suffix, flags in descendants:
            code = flags
            for digit in reversed(suffix):
                code = (code << 3) | int(digit)
            body += field(1, var(8)+var((code << 2) | (len(suffix)-1)))
        return body

    def respond(self, path):
        self.calls += 1
        if self.calls == self.refuse:
            return 403, b"local test refusal"
        if path == "PlanetoidMetadata":
            self.roots += 1
            body = field(1, var(40)+var(1))
        elif path.startswith("BulkMetadata/"):
            self.pages += 1
            body = self.bulk(path.split("!1s")[1].split("!")[0])
        elif path.startswith("NodeData/"):
            self.nodes += 1
            if self.requested is not None:
                self.requested.add(path)
            if self.deny_nodes:
                return 404, b"this repeat has metadata only"
            key = path.split("!1s")[1].split("!")[0]
            cell = self.cells.get(key[:16])
            if cell is None:
                return 404, b"outside test city"
            body = (city_blocks(cell, key[16:], self.jpg, self.msl,
                                closeup=self.closeup, charts=self.charts) if self.blocks else
                    packet(cell, key[16:], self.jpg, solid=True, msl=self.msl))
            # Unknown, ignorable protobuf field. Exercise the actual grant
            # accounting without adding more triangles or decoded JPEG cost.
            if len(body) < self.minimum:
                gap = self.minimum-len(body)
                pad = max(0, gap-1-len(var(gap)))
                body += field(15, bytes(max(0, gap-1-len(var(pad)))))
            self.node_bytes += len(body)
            return 200, body
        else:
            return 404, b"unexpected fixture path"
        compressed = gzip.compress(body, mtime=0)
        self.metadata_bytes += len(compressed)
        return 200, compressed


@contextmanager
def server(root, centre, msl, latency_ms, refuse, *, blocks=False, packet_kib=0, closeup=False,
           radius=3, arrival=None, charts=False, deny_nodes=False, inside=False):
    """Trust only this experiment's local certificate in the child. Never disable TLS checks."""
    from curl_cffi import Curl, CurlOpt

    openssl = shutil.which("openssl")
    if not openssl:
        raise FileNotFoundError("Loopback mode requires the OpenSSL CLI")
    tls = certificate(root, openssl)
    with ExitStack() as stack:
        # A process of its own. In this one it would hold the interpreter lock
        # that the worker needs, and stop everything at about 100 Mbit/s.
        args = dict(tls=[os.fspath(p) for p in tls], centre=centre, msl=msl, refuse=refuse, latency_ms=latency_ms,
                    blocks=blocks, packet_kib=packet_kib, closeup=closeup, radius=radius, arrival=arrival,
                    charts=charts, deny_nodes=deny_nodes)
        if inside:  # Slower, but the caller can read its counts.
            host, city = serve(args)
            stack.callback(host.close)
            url = host.url
        else:
            host = city = None
            process = subprocess.Popen([sys.executable, "-m", "tools.photogrammetry.simulator.packets", json.dumps(args)],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            stack.callback(process.wait, 5)
            stack.callback(process.stdin.close)
            url = process.stdout.readline().strip()
            if not url.startswith("https://127.0.0.1:"):
                raise RuntimeError("The loopback city did not start")

        def trust_local(handle):
            handle.setopt(CurlOpt.CAINFO, os.fsencode(tls[0]))

        stack.enter_context(patch.object(Curl, "_ensure_cacert", trust_local))
        stack.enter_context(patch.object(rocktree, "BASE", url))
        yield city


def serve(args):
    centre, msl, refuse = tuple(args["centre"]), args["msl"], args["refuse"]
    city = City(centre, msl, refuse, blocks=args["blocks"], packet_kib=args["packet_kib"],
                closeup=args["closeup"], radius=args["radius"], charts=args["charts"])
    city.deny_nodes = args["deny_nodes"]
    if args["arrival"] is not None:
        # Two separated local coverage islands, sharing the same provider epoch.
        other = City(tuple(args["arrival"]), msl, refuse, blocks=args["blocks"], radius=args["radius"])
        city.cells.update(other.cells)
        city.tree.update(other.tree)
    host = Fixture(args["tls"], city.respond)
    host.delay = args["latency_ms"]/1000.
    return host, city


def main():
    """The city itself, until the caller closes our input."""
    host, _ = serve(json.loads(sys.argv[1]))
    print(host.url, flush=True)
    sys.stdin.read()
    host.close()


if __name__ == "__main__":
    main()
