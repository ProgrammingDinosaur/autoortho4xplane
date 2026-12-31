"""Counters that size the next storage step (OrthoStreamXP gap plan, writes row).

B1 (image writes held about 120 s and forgotten once the level that uses them
is saved) needs two numbers the flight logs did not have: how old an image is
when a saved texture or level uses it, and what the image store writes and
reads. These helpers compute them; getortho publishes them as STATS. They are
kept out of getortho so they can be tested without it, and they never raise.

* ``consumption_counts(chunks, now)``: the images a saved texture or level
  used, by how long ago they were written to the image store
  (``chunk.saved_at``, a ``time.monotonic()`` stamp set by ``Chunk.save_cache``).
  ``chunk_consumed_age_<bucket>`` and ``chunk_consumed_bytes_age_<bucket>``;
  images with no stamp (read from the store, or never written in this session)
  are ``chunk_consumed_from_store`` and ``chunk_consumed_bytes_from_store``.
* ``chunk_store_deltas(stats, last)``: how much a ``ChunkStore``'s cumulative
  ``stats`` grew since the last call, as ``chunk_store_<name>`` counters.
"""

# Upper edges of the consumption age buckets, in seconds: a 30, 120 or 300 s
# write-behind window would drop the images used within it.
CONSUMED_AGE_EDGES_S = (10, 30, 120, 300)


def age_label(age_s, edges=CONSUMED_AGE_EDGES_S):
    """``lt<edge>s`` for the first edge above ``age_s``, else ``ge<last>s``."""
    for edge in edges:
        if age_s < edge:
            return f"lt{edge}s"
    return f"ge{edges[-1]}s"


def consumption_counts(chunks, now):
    """Counter increments for the images ``chunks`` (Chunk objects) a saved
    texture or level just used. Chunks without data are not counted."""
    counts = {}
    try:
        for chunk in chunks or ():
            data = getattr(chunk, "data", None)
            if not data:
                continue
            size = len(data)
            saved_at = getattr(chunk, "saved_at", None)
            if saved_at is None:
                suffix = "from_store"
            else:
                suffix = "age_" + age_label(max(0.0, float(now) - float(saved_at)))
            name = f"chunk_consumed_{suffix}"
            counts[name] = counts.get(name, 0) + 1
            name = f"chunk_consumed_bytes_{suffix}"
            counts[name] = counts.get(name, 0) + size
    except Exception:
        return {}
    return counts


def chunk_store_deltas(stats, last):
    """``chunk_store_<name>`` increments: what each integer in ``stats`` (a
    ChunkStore's cumulative counters) grew by since ``last``, which is updated
    in place. A value below the last one (a store opened again) counts whole."""
    deltas = {}
    try:
        for name, value in dict(stats).items():
            if not isinstance(value, int) or isinstance(value, bool):
                continue
            previous = last.get(name, 0)
            grown = value - previous if value >= previous else value
            last[name] = value
            if grown > 0:
                deltas[f"chunk_store_{name}"] = grown
    except Exception:
        return {}
    return deltas
