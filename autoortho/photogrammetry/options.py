"""Defaults and validation shared by settings, supervisor and mesh process.

Keep this module light. No XPLM, numpy, image or network imports on startup.
"""
from dataclasses import asdict, dataclass, replace


MiB = 1 << 20
MAX_MESH_MBPS = 1000  # Highest number that the settings accept. Automatic has no limit.
# Wire sanity check, enough for 4,096 rows of 64 MiB each, including exchanges.
# The operating budget comes from the card, see adaptive.Spare.
MOST_GRAPHICS_MB = 262144
# Where the automatic graphics budget starts. Half a gigabyte filled up within
# three minutes over a city and stopped all close detail. From there it follows
# the free memory of the card, see adaptive.Spare.
AUTO_GRAPHICS_MB = 3072
PRESETS = {
    # near, far, max level, target cells, graphics MiB or 0 for automatic
    "low": (2000, 8000, 16, 160, 256),
    "medium": (3000, 12000, 20, 400, 0),
    "high": (5000, 20000, 22, 800, 0),
}
LIMITS = {
    "near_m": (500, 6000),
    "far_m": (500, 30000),
    "max_cells": (50, 2000),
    "graphics_budget_mb": (0, MOST_GRAPHICS_MB),
    "storage_gb": (0, 100),
    "cache_gb": (0, 100_000),
    "max_mbps": (0, MAX_MESH_MBPS),
}


@dataclass(frozen=True, slots=True)
class Options:
    enabled: bool = False
    show_models: bool = True
    quality: str = "medium"
    near_m: int = 3000
    far_m: int = 12000
    max_level: int = 20
    max_cells: int = 400
    graphics_budget_mb: int = 0
    storage_gb: int = 0
    max_mbps: int = 0
    auto_buildings: bool = True
    cache_gb: int = 0  # Settings only. The worker uses the fixed launch budget.
    hide_roads: bool = False

    @property
    def exclusions(self):
        """Building and road choices for the next scenery load."""
        if self.enabled and self.show_models:
            return self.auto_buildings, self.hide_roads
        return False, False

    @classmethod
    def read(cls, section):
        if section is None:
            return cls()
        get = section.get if isinstance(section, dict) else lambda k, d: getattr(section, k, d)
        values = {}
        for name, default in asdict(cls()).items():
            raw = get(name, default)
            if isinstance(default, bool):
                value = str(raw).strip().lower() in ("true", "1", "yes", "on")
            elif isinstance(default, int):
                try:
                    value = int(raw)
                except (ValueError, TypeError, OverflowError):
                    value = default
                if name == "max_level":
                    value = value if value in (18, 19, 20, 21, 22) else 16
                else:
                    lower, upper = LIMITS[name]
                    value = min(upper, max(lower, value))
                    if name == "graphics_budget_mb" and 0 < value < 128:
                        value = 128
            else:
                value = str(raw).strip().lower()
                if value not in PRESETS and value != "custom":
                    value = default
            values[name] = value
        values["far_m"] = max(values["near_m"], values["far_m"])
        return cls(**values)

    def storage(self, spare):
        """Bytes for session files, with this many free on the drive.

        Every model on display keeps its files, half as large again as on the
        graphics card. Too little room here ends the detail while the card is
        still half empty. More room than that saves
        building again what comes back into view. Beyond 28 GiB a long flight
        over a large city got hardly sharper, at fewer frames per second.
        """
        return self.storage_gb << 30 or min(28 << 30, max(8 << 30, spare//5))

    @property
    def graphics_mb(self):
        return self.graphics_budget_mb or AUTO_GRAPHICS_MB

    def effective(self):
        if self.quality == "custom":
            return self
        near, far, level, cells, graphics = PRESETS[self.quality]
        return replace(self, near_m=near, far_m=far, max_level=level,
                       max_cells=cells, graphics_budget_mb=graphics)
