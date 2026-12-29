"""
cache_cleanup.py - Remove AutoOrtho artifacts from the cache directory.

Only files and folders AutoOrtho itself writes are matched, so a cache
directory pointed at a shared location never loses unrelated user files.
"""

import os
import re
import shutil
from enum import Enum
from typing import Callable, Optional, Tuple

# Folders AutoOrtho creates directly under the cache directory ("chunks" is
# the packed chunk store, autoortho/chunk_store.py).
# Saved 3D has a separate lease and checked catalog. It must never be
# recursively removed along with imagery, even for Delete all.
CACHE_SUBDIRS = ("dds_cache", "terrain_index", "chunks")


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

# Interrupted atomic writes: ".{name}.{uuid}.tmp" (chunk downloads) and
# "{name}.tmp.{pid}" (DDS cache writes).
_TEMP_RE = re.compile(r"(^\..+\.tmp$)|(\.tmp\.\d+$)", re.IGNORECASE)

# Seasons index cache, e.g. "+24+049.si".
_SEASON_INDEX_RE = re.compile(r"^[+-]\d{2}[+-]\d{3}\.si$", re.IGNORECASE)

# Seasons DSF processing scratch files.
_SEASON_SCRATCH_RE = re.compile(
    r"^((ao|global)_.+\.dsf\.txt|temp_mesh_(7z_)?.+\.dsf)$", re.IGNORECASE
)

_IMAGE_EXTS = (".jpg", ".jpeg", ".dds")


def is_temp_file(name: str) -> bool:
    return bool(_TEMP_RE.search(name))


def is_cache_file(name: str) -> bool:
    """Return True if a top-level file name is an AutoOrtho cache artifact."""
    lower = name.lower()
    return (
        lower.endswith(_IMAGE_EXTS)
        or is_temp_file(name)
        or bool(_SEASON_INDEX_RE.match(name))
        or bool(_SEASON_SCRATCH_RE.match(name))
    )


def remove_stale_temp_files(cache_dir: str, cancel_event=None) -> int:
    """Delete leftover temp files from interrupted writes. Returns count."""
    removed = 0
    if not os.path.isdir(cache_dir):
        return 0
    for entry in os.scandir(cache_dir):
        if cancel_event is not None and cancel_event.is_set():
            break
        if entry.is_file() and is_temp_file(entry.name):
            try:
                os.remove(entry.path)
                removed += 1
            except OSError:
                pass
    return removed


def delete_all_cache_contents(
    cache_dir: str,
    progress_callback: Optional[Callable[[str], None]] = None,
) -> Tuple[int, int]:
    """Remove the imagery artifacts and ancillary files in ``cache_dir``.

    Returns ``(files_removed, failures)``. Files that cannot be removed
    (for example because another process holds them open) are counted as
    failures instead of raising.
    """
    emit = progress_callback or (lambda _msg: None)
    removed = 0
    failures = 0
    if not os.path.isdir(cache_dir):
        return 0, 0

    # This process's open chunk stores hold their files open (Windows cannot
    # delete them then); a store opened again later starts empty.
    try:
        try:
            from autoortho import chunk_store
        except ImportError:
            import chunk_store
        chunk_store.close_all()
    except Exception:
        pass

    for entry in os.scandir(cache_dir):
        try:
            if entry.is_dir(follow_symlinks=False):
                if entry.name in CACHE_SUBDIRS:
                    shutil.rmtree(entry.path, ignore_errors=True)
                    if os.path.exists(entry.path):
                        failures += 1
                    else:
                        removed += 1
            elif entry.is_file(follow_symlinks=False) and is_cache_file(entry.name):
                os.remove(entry.path)
                removed += 1
        except OSError:
            failures += 1

    emit(f"Deleted {removed} cache entries.")
    return removed, failures
