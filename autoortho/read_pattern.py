"""Classify X-Plane's DDS reads by which mipmap they actually want.

X-Plane reads a texture in 64 KB chunks aligned to 64 KB:

* First the *header chunk*: the 128-byte DDS header plus the start of
  mipmap 0. It reads this for every texture it loads, near or far. It only
  reads on into mipmap 0 when the texture is next to the camera.
* Then, starting from the chunk that holds the start of the finest level it
  wants, it reads to the end of the file. Because chunks are 64 KB aligned,
  the read for level *k* usually starts with the last bytes of level *k-1*.

Only the level X-Plane wants should trigger downloads or waits. The header
chunk's piece of mipmap 0 and the tail of the finer level in front of the
wanted one are *incidental*: they are answered with whatever is at hand.

Only a read that starts on a 64 KB boundary can have such a tail. Windows also
reads the last 16 pages of the file ahead of the rest (seen 2026-12-08, for every
texture read from mipmap 2 or finer). That read starts inside a level too, but
those bytes are not read again, so the level is needed: answered from the base
level they showed as a pale band along the south edge of distant textures.

The functions here are pure (the cursor holds the only state) so the tile,
the tests and any diagnostics apply the same rules.
"""

from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

DDS_HEADER_SIZE = 128
# X-Plane's read size. FUSE layers may split one of its reads into smaller
# pieces (macFUSE uses 32 KB), so pieces that continue the header chunk up to
# this offset still belong to it.
XPLANE_CHUNK = 65536


@dataclass
class ReadCursor:
    """What one open of a texture has read so far."""

    last_end: int = -1
    header_chunk_end: Optional[int] = None

    def reset(self):
        self.last_end = -1
        self.header_chunk_end = None


def mip_at(mipmaps: Sequence, position: int) -> int:
    """Index of the mipmap holding byte ``position`` (the last one past the end)."""
    for mipmap in mipmaps:
        if position < mipmap.endpos:
            return mipmap.idx
    return mipmaps[-1].idx


def is_header_chunk(mipmaps: Sequence, offset: int, end: int) -> bool:
    """Whether a read is X-Plane's header chunk.

    It starts inside the DDS header, ends inside mipmap 0, and covers less
    than half of mipmap 0. Reading all of mipmap 0 from the start is a real
    request for it, not a header chunk.
    """
    if not mipmaps:
        return False
    mm0 = mipmaps[0]
    return (
        offset < mm0.startpos
        and end > mm0.startpos
        and mip_at(mipmaps, end - 1) == 0
        and (end - mm0.startpos) * 2 < mm0.length
    )


def needs_build_slot(
    mipmaps: Sequence,
    offset: int,
    length: int,
    base_mip: int,
) -> bool:
    """Whether a read may build or wait for a level finer than ``base_mip``.

    Live tile admission bounds the memory of detailed builds. These reads
    take none of it, so they should not queue behind the near reads that
    hold every slot while they wait for imagery (up to a minute while a
    flight loads):

    * the DDS header alone;
    * the header chunk, and the next FUSE piece of it, which are answered
      from the base level;
    * a read whose first wanted level is the base level or coarser (one
      low-zoom chunk, which never waits long).

    Pure and cursor-free, so it can run before the tile's own classifier.
    When unsure it answers True, which keeps today's behaviour.
    """
    if not mipmaps or length <= 0:
        return False
    end = offset + length
    mm0 = mipmaps[0]
    if end <= mm0.startpos:
        return False
    if is_header_chunk(mipmaps, offset, end):
        return False
    if (
        offset > mm0.startpos
        and end <= XPLANE_CHUNK
        and mip_at(mipmaps, end - 1) == 0
        and (end - mm0.startpos) * 2 < mm0.length
    ):
        # A later FUSE piece of the header chunk (macFUSE splits it). X-Plane
        # reads on into mipmap 0 only from where its 64 KB chunk ended.
        return False
    data_start = max(offset, mm0.startpos)
    first = mip_at(mipmaps, data_start)
    last = mip_at(mipmaps, end - 1)
    if data_start == mipmaps[first].startpos:
        level = first
    elif last > first and offset % XPLANE_CHUNK == 0:
        # Starts in the tail of a finer level: the coarser one is wanted.
        level = first + 1
    else:
        level = first
    return level < base_mip


def classify(
    mipmaps: Sequence,
    cursor: ReadCursor,
    offset: int,
    length: int,
) -> Tuple[bool, Optional[int], int]:
    """Classify one read and note it on ``cursor``.

    Returns ``(header_chunk, wanted, first_needed)``:

    * ``header_chunk``: the read is X-Plane's header chunk.
    * ``wanted``: the level this read shows X-Plane wants (None when the read
      only continues an earlier one or is incidental).
    * ``first_needed``: levels below this index are incidental for this read.
      They must not trigger downloads or waits, and must not be sealed as
      the served version of that level.

    This is deliberately more conservative than OrthoStreamXP's rules. FUSE
    can split, merge or read ahead, so a read that starts inside a level
    without crossing into the next one is still treated as needed.
    """
    end = offset + length
    if not mipmaps or length <= 0:
        return False, None, 0
    mm0 = mipmaps[0]
    if end <= mm0.startpos:
        cursor.last_end = end
        return False, None, len(mipmaps)

    header = is_header_chunk(mipmaps, offset, end) or (
        # The next FUSE piece of the same header chunk.
        cursor.header_chunk_end is not None
        and offset == cursor.header_chunk_end
        and end <= XPLANE_CHUNK
        and mip_at(mipmaps, end - 1) == 0
        and (end - mm0.startpos) * 2 < mm0.length
    )
    data_start = max(offset, mm0.startpos)
    first = mip_at(mipmaps, data_start)
    last = mip_at(mipmaps, end - 1)

    if header:
        wanted, first_needed = None, last + 1
        cursor.header_chunk_end = end
    elif data_start == mipmaps[first].startpos:
        wanted, first_needed = first, first
    elif first == 0 and data_start == (cursor.header_chunk_end or -1):
        # X-Plane reads on into mipmap 0 exactly where the header chunk
        # ended: the texture is next to the camera and it wants level 0.
        wanted, first_needed = 0, 0
    elif data_start == cursor.last_end:
        # The next piece of a read already in progress.
        wanted, first_needed = None, first
    elif last > first and offset % XPLANE_CHUNK == 0:
        # Starts in the tail of a finer level and runs into the next one:
        # the coarser level is the one X-Plane wants.
        wanted, first_needed = first + 1, first + 1
    else:
        wanted, first_needed = None, first

    cursor.last_end = end
    return header, wanted, first_needed


def tail_level(
    mipmaps: Sequence,
    header: bool,
    wanted: Optional[int],
    first_needed: int,
    end: int,
) -> Optional[int]:
    """The level a read of the file's end stands for, or None.

    Windows reads the last 16 pages of a texture ahead of X-Plane (see the
    module doc), and X-Plane's own read of a level inside those pages is
    then answered from Windows' cache: it never reaches the file system.
    A read :func:`classify` did not place (``wanted`` None), not the header
    chunk, that runs to the end of the file stands for the level after the
    one it starts in, ``first_needed``: the finest level X-Plane can have
    wanted without a read of its own reaching us (a finer one starts before
    those pages). For statistics only (download_ledger.py), never for
    builds or waits: which level X-Plane wanted is not known.
    """
    if header or wanted is not None or not mipmaps:
        return None
    if end < mipmaps[-1].endpos:
        return None
    level = int(first_needed) + 1
    return level if level < len(mipmaps) else None
