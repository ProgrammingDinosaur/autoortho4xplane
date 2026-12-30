"""
cache_cleanup.py - Remove AutoOrtho artifacts from the cache directory.

Only files and folders AutoOrtho itself writes are matched, so a cache
directory pointed at a shared location never loses unrelated user files.
"""

import os
import re
from enum import Enum
from typing import Callable, Optional, Tuple

if __package__.startswith("autoortho."):
    from autoortho import cache_files, chunk_store
else:
    import cache_files, chunk_store


class Scope(str, Enum):
    JPEG = "jpeg"
    TRIM = "trim"
    IMAGERY = "delete-imagery"
    PHOTO = "delete-photo"
    ALL = "delete-all"


def require_stopped():
    if __package__.startswith("autoortho."):
        from autoortho.photogrammetry.install import _running
    else:
        from photogrammetry.install import _running
    if _running():
        raise RuntimeError("Close X-Plane before changing saved 3D scenery.")


def maintain(controller, cache_dir, scope, budget, *, cancel_event, progress,
             reviewed=None, allow_kept=False):
    """An explicit operation, path and allocation captured before dispatch."""
    if __package__.startswith("autoortho."):
        from autoortho.photogrammetry import cache_index as photo
    else:
        from photogrammetry import cache_index as photo
    scope = Scope(scope)
    if scope == Scope.JPEG:
        return controller.clean_jpegs_only(cache_dir, cancel_event=cancel_event, progress_callback=progress)
    messages = []
    if scope in (Scope.ALL, Scope.PHOTO):
        require_stopped()
        if reviewed is None:
            raise ValueError("Review the saved models first.")
        progress("Removing the selected saved 3D models…")
        report = photo.purge(cache_dir, reviewed, allow_kept=allow_kept, cancel=cancel_event.is_set)
        messages.append(f"Saved 3D freed {report.freed:,} bytes.")
        if report.failed or report.pending:
            return False, " ".join(messages)+f" {report.pending:,} bytes still pending removal.", False
    if scope in (Scope.TRIM, Scope.IMAGERY, Scope.ALL) and not cancel_event.is_set():
        ok, message, stopped = controller.clean_cache(
            cache_dir, budget.imagery >> 30, delete_imagery=scope != Scope.TRIM,
            cancel_event=cancel_event, progress_callback=progress)
        messages.append(message)
        if not ok or stopped:
            return ok, " ".join(messages), stopped
    if scope == Scope.TRIM and budget.photo and not cancel_event.is_set():
        try:
            require_stopped()
            progress("Checking saved 3D space and expiry…")
            report = photo.clean(cache_dir, budget.photo, cancel=cancel_event.is_set)
            messages.append(f"Saved 3D freed {report.freed:,} bytes.")
            if report.failed:
                return False, " ".join(messages)+f" {report.failed} files could not be removed.", False
        except (OSError, RuntimeError) as exc:
            return False, " ".join(messages)+f" Saved 3D cleanup skipped. {exc}", False
    return True, " ".join(messages), cancel_event.is_set()


# Older versions wrote these textures alongside the JPEGs in the cache root.
_OLD_DDS = re.compile(r"[0-9]{1,8}_[0-9]{1,8}_([A-Za-z0-9]+)_[0-9]{1,2}_[0-9]{1,2}\.dds")
_CHUNK_TEMP = re.compile(r"\.(.+\.jpg)\.[0-9a-f]{32}\.tmp|(.+\.jpg)\.[0-9]+\.[0-9]+\.tmp")
_DDS_TEMP = re.compile(r"(.+\.dds)\.tmp\.[0-9]+")
_SEASON = re.compile(r"(?:[+-][0-9]{2}[+-][0-9]{3}\.si|(?:ao|global)_[+-][0-9]{2}[+-][0-9]{3}\.dsf\.txt"
                     r"|temp_mesh_(?:7z_)?[+-][0-9]{2}[+-][0-9]{3}\.dsf)")
_TERRAIN = re.compile(r"[0-9a-f]{64}\.json")


def _old_dds(name):
    match = _OLD_DDS.fullmatch(name)
    return bool(match and cache_files.known_provider(match[1]))


def is_temp_file(name: str) -> bool:
    match = _CHUNK_TEMP.fullmatch(name)
    if match:
        return cache_files.legacy_key(match[1] or match[2]) is not None
    match = _DDS_TEMP.fullmatch(name)
    return bool(match and _old_dds(match[1]))


def is_cache_file(name: str) -> bool:
    """Return True if a top-level file name is an AutoOrtho cache artifact."""
    return (cache_files.legacy_key(name) is not None or _old_dds(name)
            or is_temp_file(name) or bool(_SEASON.fullmatch(name)))


def _remove_files(root, folder, matches, cancel_event=None):
    removed = failures = 0
    if not cache_files.directory(root) or not cache_files.directory(folder):
        return 0, 0
    with os.scandir(folder) as entries:
        for entry in entries:
            if cancel_event is not None and cancel_event.is_set():
                break
            if not matches(entry.name):
                continue
            try:
                if (cache_files.directory(root) and cache_files.directory(folder)
                        and cache_files.regular(entry.path)):
                    os.remove(entry.path)
                    removed += 1
            except OSError:
                failures += 1
    return removed, failures


def remove_stale_temp_files(cache_dir: str, cancel_event=None) -> int:
    """Delete leftover temp files from interrupted writes. Returns count."""
    cache_dir = cache_files.resolve_root(cache_dir)
    return _remove_files(cache_dir, cache_dir, is_temp_file, cancel_event)[0]


def remove_legacy_files(cache_dir, cancel_event=None):
    cache_dir = cache_files.resolve_root(cache_dir)
    return _remove_files(cache_dir, cache_dir, cache_files.legacy_key, cancel_event)[0]


def delete_all_cache_contents(
    cache_dir: str,
    progress_callback: Optional[Callable[[str], None]] = None,
) -> Tuple[int, int]:
    """Delete recognized imagery and ancillary files. Shared folders can contain anything."""
    cache_dir = cache_files.resolve_root(cache_dir)
    if not cache_files.directory(cache_dir):
        return 0, 0
    chunk_store.close_all()
    removed, failures = _remove_files(cache_dir, cache_dir, is_cache_file)
    root = cache_files.dds_root(cache_dir)
    for folder, files in cache_files.dds_directories(root):
        for entry in files.values():
            try:
                removed += cache_files.remove_texture(root, entry.path, listed=True)
            except OSError:
                failures += 1
        cache_files.remove_empty_texture_dirs(root, folder)

    def packed(name):
        return name == chunk_store.LEGACY_MARKER or cache_files.packed_name(name)

    for name, match in (("dds_cache", None), ("terrain_index", _TERRAIN.fullmatch),
                        (chunk_store.STORE_DIRNAME, packed)):
        folder = os.path.join(cache_dir, name)
        if match:
            count, errors = _remove_files(cache_dir, folder, match)
            removed += count
            failures += errors
        if cache_files.directory(folder):
            try:
                os.rmdir(folder)  # only if empty
            except OSError:
                pass

    if progress_callback:
        progress_callback(f"Deleted {removed} cache entries.")
    return removed, failures
