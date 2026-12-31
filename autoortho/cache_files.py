"""File layouts written by the imagery cache. Never infer ownership from a suffix."""

import os
import re
import stat
import sys

if __package__:
    from . import provider_urls
else:
    import provider_urls


# The downloader also accepts mixed case (Arc, Firefly). "Null" was written
# into the chunk ID before the provider was changed to EOX.
_PROVIDERS = frozenset(provider_urls.TESTABLE) | {"APPLE"}
_NUMBER = r"(0|[1-9][0-9]{0,7})"
_CHUNK = re.compile(rf"{_NUMBER}_{_NUMBER}_{_NUMBER}_([A-Za-z0-9]+)\.jpg")


def known_provider(name):
    return name == "Null" or (name.isascii() and name.upper() in _PROVIDERS)


def legacy_key(name):
    match = _CHUNK.fullmatch(name)
    if not match or not known_provider(match[4]):
        return None
    col, row, zoom = map(int, match.groups()[:3])
    if zoom > 24 or max(col, row) >= 1 << zoom:
        return None
    return col, row, zoom, match[4]


# Resolve only the two locations users move. Below them, never follow a
# symbolic link or junction. Other reparse tags include regular cloud files.
_LINK_TAGS = (getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
              getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003))


def resolve_root(cache_dir):
    # An unset cache must never turn into the current working directory.
    return os.path.realpath(cache_dir) if cache_dir else ""


def dds_root(cache_dir):
    return resolve_root(os.path.join(cache_dir, "dds_cache")) if cache_dir else ""


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in _LINK_TAGS


def entry_stat(entry):
    try:
        info = entry.stat(follow_symlinks=False)
        if not _linked(info):
            return info
    except OSError:
        pass
    return None


def directory(path):
    try:
        info = os.lstat(path)
        return stat.S_ISDIR(info.st_mode) and not _linked(info)
    except OSError:
        return False


def regular(path, *, exact=False):
    """Use lstat for identity and for a fresh check before removal."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or _linked(info):
            return None
        # Generated paths can open a different spelling on a case-insensitive
        # volume. Directory listings already supplied the actual spelling.
        if exact and os.name == "nt":
            if os.path.basename(os.path.realpath(path, strict=True)) != os.path.basename(path):
                return None
        elif exact and sys.platform == "darwin":
            import fcntl
            with open(path, "rb") as handle:
                actual = fcntl.fcntl(handle, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
            if os.path.basename(actual) != os.fsencode(os.path.basename(path)):
                return None
        return info
    except OSError:
        return None


def database(path):
    # SQLite changes pages in place, so another name would see those writes.
    # Unlinking a JPEG or texture leaves other names intact.
    info = regular(path)
    return info if info is not None and info.st_nlink == 1 else None


def same_file(before, after):
    return (after is not None and os.path.samestat(before, after)
            and before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns)


def legacy_files(root):
    """Only immediate children. The sharded long-term cache has a separate owner."""
    if not directory(root):
        return
    for entry in entries_in(root):
        if legacy_key(entry.name) is not None:
            info = regular(entry.path)
            if info is not None:
                yield entry, info


def legacy_stat(root, path):
    name = os.path.basename(path)
    if (legacy_key(name) is not None
            and os.path.normcase(path) == os.path.normcase(os.path.join(root, name))
            and directory(root)):
        return regular(path, exact=True)
    return None


def remove_legacy(root, path, before):
    """A queued deletion must still refer to the exact file we inspected."""
    if same_file(before, legacy_stat(root, path)):
        os.remove(path)
        return True
    return False


# utils.cache_paths.get_dds_cache_path: dds_cache/<band>/<cell>/<provider>.
_CELL = re.compile(r"([+-][0-9]{2})([+-][0-9]{3,})")
_TEXTURE = re.compile(rf"{_NUMBER}_{_NUMBER}_z{_NUMBER}\.(?:dds|ddm(?:\.rows)?)")


def band_of(cell):
    match = _CELL.fullmatch(cell)
    if match:
        lat, lon = map(int, match.groups())
        if cell == f"{lat:+03d}{lon:+04d}":
            return f"{lat // 10 * 10:+03d}{lon // 10 * 10:+04d}"
    return None


def texture_name(name):
    match = _TEXTURE.fullmatch(name)
    return match is not None and int(match[3]) <= 24


def entries_in(folder):
    try:
        with os.scandir(folder) as entries:
            yield from entries
    except OSError:
        return


def dds_directories(root, cells=None):
    """Yield textures and sidecars below the resolved DDS root, grouped by folder."""
    if not directory(root):
        return
    for band in entries_in(root):
        if band_of(band.name) != band.name or not directory(band.path):
            continue
        for cell in entries_in(band.path):
            if cells is not None and cell.name not in cells:
                continue
            if band_of(cell.name) != band.name or not directory(cell.path):
                continue
            for provider in entries_in(cell.path):
                if not known_provider(provider.name) or not directory(provider.path):
                    continue
                files = {e.name: e for e in entries_in(provider.path)
                         if texture_name(e.name) and (info := entry_stat(e))
                         and stat.S_ISREG(info.st_mode)}
                if files:
                    yield provider.path, files


def texture_folder(root, folder):
    tile, provider = os.path.split(folder)
    band, cell = os.path.split(tile)
    parent, band_name = os.path.split(band)
    return parent == root and band_of(cell) == band_name and known_provider(provider)


def texture_directory(root, folder):
    tile = os.path.dirname(folder)
    return (texture_folder(root, folder)
            and all(directory(d) for d in (root, os.path.dirname(tile), tile, folder)))


def texture_stat(root, path, *, listed=False):
    folder, name = os.path.split(path)
    if texture_name(name) and texture_directory(root, folder):
        return regular(path, exact=not listed)
    return None


def remove_texture(root, path, *, listed=False):
    if texture_stat(root, path, listed=listed) is not None:
        os.remove(path)
        return True
    return False


def packed_name(name):
    band, separator, suffix = name.partition(".sqlite")
    return bool(separator) and band_of(band) == band and suffix in ("", "-wal", "-shm", "-journal")


def remove_empty_texture_dirs(root, folder):
    tile = os.path.dirname(folder)
    band = os.path.dirname(tile)
    if not texture_directory(root, folder):
        return
    for path in (folder, tile, band):
        try:
            if not directory(path):
                break
            os.rmdir(path)
        except OSError:
            break
