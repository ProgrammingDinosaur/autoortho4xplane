"""One persistent disk target. No imports of the config or cache owners.

Settings stores whole GiB. The public splitting function, catalog and disk
budget manager all count bytes. A generation identifies the launch snapshot,
including its directory, across any number of mounts and one mesh worker.
"""
from dataclasses import dataclass, replace
import hashlib
import os


GIB = 1 << 30
MAX_PHOTO_GB = 100_000


@dataclass(frozen=True, slots=True)
class Budget:
    total: int
    photo: int
    imagery: int
    dds: int
    jpeg: int
    dds_pct: int
    managed: bool = True
    problem: str = ""

    def generation(self, folder):
        root = os.path.normcase(os.path.abspath(folder))
        fields = root, self.total, self.photo, self.dds_pct, self.managed
        return hashlib.sha256(repr(fields).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def split_budget(total_bytes, photo_bytes=0, dds_pct=80):
    """Reject conflicts before writing settings or granting a writer a lease."""
    if type(total_bytes) is not int or total_bytes < 0:
        raise ValueError("Choose a non-negative total disk cache size.")
    if type(photo_bytes) is not int or photo_bytes < 0 or photo_bytes > MAX_PHOTO_GB * GIB:
        raise ValueError("Choose a valid saved 3D allowance.")
    if photo_bytes > max(0, total_bytes - GIB):
        raise ValueError("Leave at least 1 GiB of disk cache for satellite imagery.")
    pct = min(90, max(10, int(dds_pct)))
    imagery = total_bytes - photo_bytes
    dds = imagery * pct // 100
    return Budget(total_bytes, photo_bytes, imagery, dds, imagery-dds, pct)


def _setting(cfg, section, name, default):
    group = cfg.get(section) if isinstance(cfg, dict) else getattr(cfg, section, None)
    if isinstance(group, dict):
        return group.get(name, default)
    return getattr(group, name, default)


def from_config(cfg):
    """Handle inconsistent imports without erasing files or starting a photo writer."""
    managed = str(_setting(cfg, "autoortho", "disk_budget_enabled", True)).lower() in (
        "true", "1", "yes", "on")
    try:
        pct = int(_setting(cfg, "autoortho", "dds_budget_pct", 80))
    except (TypeError, ValueError, OverflowError):
        pct = 80
    total = 30 * GIB
    try:
        size = int(str(_setting(cfg, "cache", "file_cache_size", 30)).strip())
        if size < 0:
            raise ValueError
        total = size * GIB
        photo = int(str(_setting(cfg, "photogrammetry", "cache_gb", 0)).strip()) * GIB
        return replace(split_budget(total, photo, pct), managed=managed)
    except (TypeError, ValueError, OverflowError):
        return replace(split_budget(total, 0, pct), managed=managed,
                       problem="Saving 3D is paused. Check the disk cache sizes in Settings.")
