"""Typed access to the ``[streaming]`` config section.

Values are read at call time so tests (and the settings UI) can change them
without reloading modules. A missing section or key falls back to the
packaged default.
"""

try:
    from autoortho.aoconfig import CFG
except ImportError:  # direct execution / PyInstaller layout
    from aoconfig import CFG

_TRUE = ("true", "1", "yes", "on")

DEFAULTS = {
    "read_classifier": True,
    "low_zoom_base": True,
    "low_zoom_base_max_zoom": 12,
    "paging_prefetch": True,
    "paging_k": 0.0,
    "paging_lead_seconds": 90.0,
    "ter_load_ahead": True,
    "wait_bands": True,
    "near_wait_seconds": 60.0,
    "band_max_wait_seconds": 6.0,
    "far_wait_seconds": 0.5,
    "band_priorities": True,
    "prefetch_during_live_reads": True,
    "prefetch_live_share": 0.25,
    "read_time_colours": True,
    "real_from_index": True,
    "partial_direct_reads": True,
    "texture_wait_policy": "balanced",
    # Ready share plan, K5 and step 1c. Both flown on Windows; on Linux and
    # macOS too since 2026-12-07 (the user's decision).
    "native_direct_reads": True,
    "native_open": True,
    # Prediction plan, P3: prefetched levels are built into the cache file.
    "build_ahead_levels": True,
    # Internal, not in the config file (OrthoStreamXP gap plan, IN-2): a
    # level of 16 images or fewer is built whole on its first partial read,
    # not row by row. False restores the row path.
    "small_level_whole_build": True,
}


def _raw(name):
    section = getattr(CFG, "streaming", None)
    if section is None:
        return DEFAULTS[name]
    return getattr(section, name, DEFAULTS[name])


def flag(name):
    value = _raw(name)
    if isinstance(value, str):
        return value.strip().lower() in _TRUE
    return bool(value)


def text(name):
    value = _raw(name)
    return str(DEFAULTS[name] if value is None else value).strip()


def number(name):
    value = _raw(name)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(DEFAULTS[name])
