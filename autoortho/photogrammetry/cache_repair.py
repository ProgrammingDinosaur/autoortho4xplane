"""Explicit stopped reset for a damaged v1 catalog. Never infer protection.

This path is separate from map edits, normal cleanup and worker startup.
It needs no codec, model parser or simulator. A healthy database, a newer
schema or an unrecognizable header cannot be reset through this path.
"""
from dataclasses import dataclass
import hashlib
import re
import sqlite3
import tempfile

from .cache_index import APP, SCHEMA, Catalog, Result, file_id
from .cache_paths import DB_FILES, Layout, SetupError, allocation, plain, read_file, shards

_NAME = re.compile(r"([0-9a-f]{64})\.(aopg|part)")


@dataclass(frozen=True)
class Reset:
    root: bytes
    digest: bytes
    files: int
    size: int


def _damaged(loc):
    if not plain(loc.db, directory=False, optional=True):
        if any((loc.version/name).exists() for name in DB_FILES):
            raise SetupError("A file beside the missing catalog prevents a safe reset.")
        return
    with read_file(loc.db) as stream:
        header = stream.read(100)
    if (header[:16] != b"SQLite format 3\x00" or int.from_bytes(header[60:64], "big") != SCHEMA
            or int.from_bytes(header[68:72], "big") != APP):
        raise SetupError("This catalog cannot be identified as an AutoOrtho v1 catalog.")
    try:
        with Catalog(loc.root.parent) as index, index.transaction():
            if index.db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                return
            index.totals()
            # A missing summary or model table is a damaged index.
            for table in ("overview", "model", "intent"):
                index.db.execute("SELECT 1 FROM "+table+" LIMIT 1").fetchone()
    except sqlite3.DatabaseError as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB) or (
                code == sqlite3.SQLITE_ERROR and "no such table" in str(exc)):
            return
        raise
    raise SetupError("This catalog is readable. Use the Cache Map or Delete Cache.")


def _pending(loc, path, name):
    """Use the same proof as Catalog.abandon for a part too short for a header."""
    if not loc.db.exists():
        return False
    try:
        with Catalog(loc.root.parent) as index:
            stamp = index.db.execute("SELECT stamp FROM intent WHERE id=?", (bytes.fromhex(name),)).fetchone()
            return stamp == (file_id(path.lstat()),)
    except (SetupError, sqlite3.DatabaseError):
        return False  # A damaged journal cannot authorize removal.


def _models(loc):
    for key in sorted(shards(loc.objects)):
        for shard in sorted(shards(key)):
            for path in sorted(shard.iterdir()):
                if not path.name.startswith(key.name+shard.name):
                    raise SetupError("A misplaced model prevents a safe reset.")
                yield path, "aopg"
    for path in sorted(loc.trash.iterdir()):
        yield path, "aopg"
    for path in sorted(loc.staging.iterdir()):
        yield path, "part"


def _stamp(path, info):
    # Even a read-only WAL transaction updates SQLite's shared memory.
    # Its identity and size remain stable, unlike the read marks.
    changed = 0 if path.name == "catalog.sqlite3-shm" else info.st_mtime_ns
    return f"{file_id(info)}-{info.st_size}-{changed}"


def _review(loc, records=None):
    loc.check_root()
    loc.check_database()
    _damaged(loc)
    digest = hashlib.sha256()
    files = size = 0

    def include(path):
        nonlocal files, size
        plain(path, directory=False)
        info = path.lstat()
        line = f"{path.relative_to(loc.version).as_posix()} {_stamp(path, info)}\n".encode("ascii")
        digest.update(line)
        if records is not None:
            records.write(line)
        files += 1
        size += allocation(path, info)

    for path, extension in _models(loc):
        match = _NAME.fullmatch(path.name)
        if not match or match[2] != extension:
            if extension == "part":
                continue
            raise SetupError("An unexpected file prevents a safe reset.")
        # Header magic, version and complete 256-bit identity must match the
        # derived filename. An interrupted, unidentifiable part is left alone.
        with read_file(path) as stream:
            head = stream.read(64)
        if head[:6] != b"AOPG\x01\x00" or head[32:64].hex() != match[1]:
            if extension != "part":
                raise SetupError("An unrecognized model prevents a safe reset.")
            if len(head) >= 64 or not _pending(loc, path, match[1]):
                continue
        include(path)
    if plain(loc.db, directory=False, optional=True):
        for suffix in ("-wal", "-shm", "-journal"):
            side = loc.db.with_name(loc.db.name + suffix)
            if plain(side, directory=False, optional=True):
                include(side)
        include(loc.db)  # Delete the damaged database last.
    if not files:
        raise SetupError("No recognized files to reset.")
    return Reset(loc.identity, digest.digest(), files, size)


def review(parent):
    loc = Layout(parent)
    with loc.writer():
        return _review(loc)


def reset(parent, approved, cancel=lambda: False):
    """Replay only the exact reviewed files. Memory stays bounded by one shard."""
    result = Result()
    loc = Layout(parent)
    with loc.writer(), tempfile.TemporaryFile() as records:
        if approved != _review(loc, records):
            raise SetupError("Saved 3D changed. Review the reset again.")
        records.seek(0)
        for line in records:
            if cancel():
                result.cancelled = True
                break
            relative, stamp = line.decode("ascii").rstrip().split(" ")
            path = loc.version/relative
            loc.check_root()
            for parent_path in path.parents:
                if parent_path == loc.version:
                    break
                plain(parent_path)
            plain(path, directory=False)
            info = path.lstat()
            if _stamp(path, info) != stamp:
                raise SetupError("A reviewed file changed during the reset.")
            amount = allocation(path, info)
            result.attempted += 1
            path.unlink()
            result.changed += 1
            result.freed += amount
        if not result.cancelled:
            for key in shards(loc.objects):
                for shard in shards(key):
                    if not any(shard.iterdir()):
                        shard.rmdir()
                if not any(key.iterdir()):
                    key.rmdir()
    return result
