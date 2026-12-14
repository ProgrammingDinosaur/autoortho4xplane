"""The low-zoom base: chunks at a coarse zoom kept on disk for good.

The base images are those a texture's base level is built from: the level
X-Plane's load read needs (``paging_model.load_level_for_width``), from
which every coarser level is made by halving. For a ZL16 texture those are
its four ZL13 images, whatever its size (OrthoStreamXP gap plan, item 7).
Until 3.6.0 the base was the one ZL12 image covering the texture; the
internal switch ``AO_ZL12_BASE=1`` brings that back (:func:`zl12_base`).
Images coarser than the base (the ZL12 of caches made before) stay kept.

Once on disk, the texture's base level and every placeholder stretched from
it are real imagery and never need the network again. These images are small
(10-25 KB) and few, so they are exempt from JPEG eviction. With the packed
chunk store they are rows marked kept (``chunk_store.FLAG_KEEP``), which
eviction skips; with one file per chunk they keep the normal naming
(``{col}_{row}_{zoom}_{maptype}.jpg``) and the disk budget skips them by name
(:func:`protector`).
"""

import os
import re

_CHUNK_NAME = re.compile(r"^-?\d+_-?\d+_(\d+)_[^.]+\.jpe?g$", re.IGNORECASE)

# Internal switch, no user option (OrthoStreamXP gap plan, item 7): 1 builds
# the base level from the one image covering the texture again (ZL12 for a
# ZL16 texture, ZL14 for a ZL18 one), downloaded for it, and keeps ZL12 and
# coarser only.
ZL12_BASE_ENV = "AO_ZL12_BASE"
# The finest zoom kept under that switch.
ZL12 = 12
# The zoom of the four images a ZL16 texture's base level is built from: the
# base keeps at least these, whatever the config says.
BASE_ZOOM = 13


def zl12_base():
    """Whether ``AO_ZL12_BASE`` asks for the one-image base level."""
    value = os.environ.get(ZL12_BASE_ENV, "")
    return value.strip().lower() in ("1", "true", "yes", "on")


def base_max_zoom(configured):
    """The finest zoom of the base images: ``[streaming]
    low_zoom_base_max_zoom``, never below 13 (:data:`BASE_ZOOM`, the four
    images a ZL16 texture's base level is built from); at most 12 under
    ``AO_ZL12_BASE``.

    The floor holds for configs that still say 12: the default until 3.6.0,
    written into every full config before 3.2.0 and never offered in the
    settings window, so a 12 there is not a choice. Below 13 the images the
    base is built from would be neither kept nor safe from consumption, and
    every base level would need the network again once its file was gone.
    """
    configured = int(configured)
    if zl12_base():
        return min(configured, ZL12)
    return max(configured, BASE_ZOOM)


def chunk_zoom(filename):
    """The zoom of a chunk JPEG's file name, or None if it is not a chunk."""
    match = _CHUNK_NAME.match(filename)
    return int(match.group(1)) if match else None


def is_base_chunk(filename, max_zoom):
    """Whether a cached chunk file belongs to the low-zoom base."""
    zoom = chunk_zoom(filename)
    return zoom is not None and zoom <= max_zoom


def protector(enabled, max_zoom):
    """A predicate for the disk budget manager, or None when the base is off."""
    if not enabled:
        return None
    max_zoom = int(max_zoom)
    return lambda filename: is_base_chunk(filename, max_zoom)
