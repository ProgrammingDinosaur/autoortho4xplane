"""Defaults and validation shared by settings, supervisor and mesh process.

Keep this module light. No XPLM, numpy, image or network imports on startup.
"""
from dataclasses import asdict, dataclass, replace


MiB = 1 << 20
MAX_MESH_MBPS = 16
PRESETS = {
    # near, far, max level, target cells, graphics MiB
    "low": (2000, 8000, 16, 160, 256),
    "medium": (3000, 12000, 18, 400, 512),
    "high": (5000, 20000, 18, 800, 1024),
}
LIMITS = {
    "near_m": (500, 6000),
    "far_m": (500, 30000),
    "max_cells": (50, 2000),
    "vram_budget_mb": (128, 8192),
    "storage_gb": (1, 100),
    "max_mbps": (0, MAX_MESH_MBPS),
}


@dataclass(frozen=True, slots=True)
class Options:
    enabled: bool = False
    show_models: bool = True
    quality: str = "medium"
    near_m: int = 3000
    far_m: int = 12000
    max_level: int = 18
    max_cells: int = 400
    vram_budget_mb: int = 512
    storage_gb: int = 8
    max_mbps: int = 0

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
                    value = 18 if value == 18 else 16
                else:
                    lower, upper = LIMITS[name]
                    value = min(upper, max(lower, value))
            else:
                value = str(raw).strip().lower()
                if value not in PRESETS and value != "custom":
                    value = default
            values[name] = value
        values["far_m"] = max(values["near_m"], values["far_m"])
        return cls(**values)

    def effective(self):
        if self.quality == "custom":
            return self
        near, far, level, cells, graphics = PRESETS[self.quality]
        return replace(self, near_m=near, far_m=far, max_level=level,
                       max_cells=cells, vram_budget_mb=graphics)
