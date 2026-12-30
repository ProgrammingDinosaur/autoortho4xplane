"""Maintainer commands for signed photogrammetry data. No publication or app update."""
import argparse
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from autoortho.photogrammetry import index_catalog as cat, index_channel
from tools.photogrammetry import index_keys, index_release as release


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True, dest="action")
    coverage = actions.add_parser("coverage", help="Compile Google surface hints for local review")
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "coverage":
        # Keep geometry dependencies out of verification and rollback.
        from tools.photogrammetry import coverage_map
        coverage_map.add_arguments(coverage)
        return coverage_map.run(coverage, coverage.parse_args(argv[1:]))
    build = actions.add_parser("build", help="Build from a private JSON input register")
    build.add_argument("register", type=Path)
    build.add_argument("directory", type=Path)
    build.add_argument("--previous", type=Path)
    for action in ("verify", "rollback"):
        sub = actions.add_parser(action)
        sub.add_argument("directory", type=Path)
        sub.add_argument("--dependency", action="append", default=[], type=Path)
        sub.add_argument("--online", action="store_true", help="Also verify all live GitHub assets")
        if action == "verify":
            sub.add_argument("--active", action="store_true",
                             help="Also require the public pointer to match (implies --online)")
        if action == "rollback":
            sub.add_argument("active", type=Path, help="Currently published channel.json")
            sub.add_argument("output", type=Path, help="Write a new pointer without publishing it")
            sub.add_argument("--expires", required=True, type=int)
    args = parser.parse_args(argv)
    if args.action in ("build", "rollback"):
        key = index_keys.signing_key()
        if index_keys.public(key) not in cat.PUBLIC_KEYS:
            parser.error("The app does not trust this photo data key")
    if args.action == "build":
        report = release.build(args.register, args.directory, key, previous=args.previous)
        print(json.dumps(report, indent=2))
        return

    active = args.action == "verify" and args.active
    remote = index_channel.Transport(lambda n: None) if args.online or active else None
    catalog = release.verify(args.directory, dependencies=args.dependency, online=remote, active=active)
    print("Verified", catalog.head.catalog.tag, "sequence", catalog.head.sequence,
          "layers", len(catalog.layers), "surface", bool(catalog.surface))
    if args.action == "rollback":
        now = int(time.time())
        active = cat.Head.parse(args.active.read_bytes(), now, expired=True)
        pointer = release.rollback(catalog, active, now, args.expires, key)
        cat.Head.parse(pointer, now).follows(active)
        release.save(args.output, pointer)


if __name__ == "__main__":
    main()
