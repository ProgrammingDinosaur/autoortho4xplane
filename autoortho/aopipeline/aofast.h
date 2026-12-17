/**
 * aofast.h - Native reads of textures served from their cache file.
 *
 * Hybrid read path plan (docs/developer/hybrid-read-path-plan.md), stage S2.
 *
 * The mount's FUSE `read` callback is replaced by aofast_read. A read of a
 * texture Python registered (a complete cache file, no season colours, every
 * mipmap-0 row it touches already checked) is answered here from the file,
 * on the file system's own thread, without Python or its lock. Every other
 * read, and any read this code has a doubt about, is handed to the Python
 * callback it replaced, which answers it as before.
 *
 * The native open (ready share plan, step 1c) takes `getattr`, `open` and
 * `release` the same way. For a path Python put in the ready table, `open`
 * gives out a handle with no file behind it; the first read asks Python once
 * which file that is (the bind callback) and an open that never reads never
 * calls Python.
 *
 * Nothing here decides what a texture is: Python declares, at open, what a
 * handle may serve. The code includes no FUSE header; the offset of `fh` in
 * `struct fuse_file_info` is given at init.
 */
#ifndef AOFAST_H
#define AOFAST_H

#include <stddef.h>
#include <stdint.h>

#ifdef _WIN32
  #if defined(AOPIPELINE_EXPORTS) || defined(AOFAST_EXPORTS)
    #define AOFAST_API __declspec(dllexport)
  #else
    #define AOFAST_API
  #endif
#else
  #define AOFAST_API __attribute__((__visibility__("default")))
#endif

#define AOFAST_VERSION "1.5.0"

/* Optional recent partial DDS data. All data pointers are borrowed for
 * the duration of put only. fd is a HANDLE on Windows and a file descriptor
 * on POSIX. resident and peak count page-rounded allocations in bytes. */
typedef struct {
    const char *data;
    size_t size;
} aofast_piece;
typedef struct {
    int64_t puts, served, checked, mismatches, evictions, resident, peak;
} aofast_recent_stats;

AOFAST_API void aofast_recent_setup(int32_t limit, int32_t verify, int32_t ttl_ms);
AOFAST_API int32_t aofast_recent_put(intptr_t fd, int64_t start, int32_t count,
                                     const aofast_piece *pieces);
AOFAST_API void aofast_recent_forget(intptr_t fd);
AOFAST_API void aofast_recent_poll(aofast_recent_stats *out, int32_t clear);

/* Handles of registered textures carry this bit, the slot's generation and
 * its index: TAG | (generation << 16) | slot. */
#define AOFAST_TAG ((uint64_t)1 << 62)
#define AOFAST_SLOTS 4096
#define AOFAST_MAX_LEVELS 24
#define AOFAST_MAX_ROWS 64
/* Mounts one process may serve with native reads (shared workers serve
 * several, each with its own Python callback). */
#define AOFAST_MOUNTS 32
/* Season colour tables (65,536 RGB565 -> RGB565 entries) held at once. */
#define AOFAST_TABLES 32

/* The native open: rows of the ready table, the longest path it keeps
 * (terminator included), notes waiting for Python, the largest struct stat. */
#define AOFAST_ROWS 65536
#define AOFAST_PATH_MAX 128
#define AOFAST_NOTES 65536
#define AOFAST_STAT_MAX 256

/* The FUSE read callback signature (FUSE 2 and 3 alike). */
typedef int (*aofast_read_fn)(const char *path, char *buf, size_t size,
                              int64_t offset, void *fi);

/* One wanted-level sample for the paging model, drained by Python. */
typedef struct {
    int32_t slot;
    uint32_t generation;
    int32_t level;
    int32_t count;
} aofast_sample;

/* Counters since the start (Python works out differences). */
typedef struct {
    int64_t reads;           /* answered here */
    int64_t bytes;
    int64_t deferred;        /* tagged handle handed to Python, any reason */
    int64_t deferred_rows;   /* ... because a mipmap-0 row was not checked */
    int64_t deferred_io;     /* ... because the file read failed or was short */
    int64_t deferred_closed; /* ... because the slot was disabled or reused */
    int64_t past_end;        /* reads at or past the end: answered with 0 bytes */
    int64_t active_slots;
    int64_t deferred_level;  /* ... because a partial entry lacks the level wanted */
} aofast_stats;

AOFAST_API const char *aofast_version(void);

/* The byte offset of `fh` inside `struct fuse_file_info`. */
AOFAST_API void aofast_set_fh_offset(int32_t fh_offset);
/* One mount: `python_read` answers what this code does not. Returns the
 * mount's index, or -1 when every entry is taken. */
AOFAST_API int32_t aofast_attach(aofast_read_fn python_read);
/* The read callback to put in that mount's fuse_operations. */
AOFAST_API aofast_read_fn aofast_entry(int32_t mount);
/* After the mount's loop ended. */
AOFAST_API void aofast_detach(int32_t mount);
/* 0 hands every read to Python. */
AOFAST_API void aofast_set_enabled(int32_t enabled);

/* Put a season colour table in entry `id` (copied). Refused (0) while a
 * registered open uses that entry. */
AOFAST_API int32_t aofast_table_set(int32_t id, const uint16_t *table);

/* Register one open of a texture. `path` is UTF-8 (wide on Windows through
 * aofast_register_w). The file must have `size` bytes and the modification
 * time `mtime_ns` (nanoseconds since 1970). `level_starts` holds
 * `level_count + 1` offsets: the start of each mipmap and the end of the last.
 * Mipmap 0 is `rows` rows of `row_bytes` from `row_start`; `verified` has a
 * bit set for each row already checked against its manifest.
 * `finest_level` > 0 is a partial entry: the file holds that level and the
 * coarser ones; bytes of finer levels a read only touches are stand-in
 * blocks (the coarsest stored block repeated), a read that needs one goes to
 * Python. `block_size` is 8 (BC1) or 16 (BC3). `table` is a season table
 * entry (aofast_table_set) applied to every answer, or -1.
 * Returns the tagged handle, or 0 (the open stays with Python). */
AOFAST_API uint64_t aofast_register(const char *path, int64_t size,
                                    int64_t mtime_ns,
                                    const int64_t *level_starts,
                                    int32_t level_count, int64_t row_start,
                                    int64_t row_bytes, int32_t rows,
                                    uint64_t verified, int32_t finest_level,
                                    int32_t block_size, int32_t table);
#ifdef _WIN32
AOFAST_API uint64_t aofast_register_w(const wchar_t *path, int64_t size,
                                      int64_t mtime_ns,
                                      const int64_t *level_starts,
                                      int32_t level_count, int64_t row_start,
                                      int64_t row_bytes, int32_t rows,
                                      uint64_t verified, int32_t finest_level,
                                      int32_t block_size, int32_t table);
#endif

/* Rows Python checked since: answered here from now on. */
AOFAST_API int32_t aofast_mark_verified(uint64_t handle, uint64_t rows);
/* Every later read of this handle goes to Python (the open switched to a
 * live tile). Never waits. */
AOFAST_API int32_t aofast_disable(uint64_t handle);
/* At release: no new reads, waits for reads in flight, closes the file.
 * The handle's pending samples are written to `out` (up to `cap`); returns
 * how many, or -1 if the handle was not registered. */
AOFAST_API int32_t aofast_unregister(uint64_t handle, aofast_sample *out,
                                     int32_t cap);
/* aofast_unregister, and the reads answered here for this open (past-end
 * reads included, reads handed to Python not) in `*reads_out` when it is
 * not NULL: the read trace's count per open (ready share plan, R15). */
AOFAST_API int32_t aofast_unregister_counted(uint64_t handle, aofast_sample *out,
                                             int32_t cap, int32_t *reads_out);
/* Pending wanted-level samples of every slot, reset as they are read. */
AOFAST_API int32_t aofast_drain(aofast_sample *out, int32_t cap);
AOFAST_API void aofast_get_stats(aofast_stats *out);

/* The FUSE read callback of mount `mount` (what aofast_entry returns). */
AOFAST_API int aofast_read_mount(int32_t mount, const char *path, char *buf,
                                 size_t size, int64_t offset, void *fi);

/* read_pattern.classify, for the tests that keep the two equal.
 * cursor[0] = last_end, cursor[1] = header_chunk_end (-1: none).
 * out[0] = header chunk (0/1), out[1] = wanted (-1: none), out[2] = first
 * needed. */
AOFAST_API void aofast_classify(const int64_t *level_starts,
                                int32_t level_count, int64_t *cursor,
                                int64_t offset, int64_t length, int32_t *out);

/* colour_table.apply, for the tests that keep the two equal: recolours the
 * whole blocks of `data` (bytes of a DDS from `file_offset`) in place. */
AOFAST_API void aofast_recolour(const uint16_t *table, char *data, int64_t file_offset,
                                int64_t length, int32_t block_size);

/* ------------------------------------------------------------------------
 * The native open (ready share plan, step 1c)
 * ---------------------------------------------------------------------- */

/* FUSE 2's getattr; fgetattr (FUSE 2) and getattr (FUSE 3); open and release. */
typedef int (*aofast_getattr_fn)(const char *path, void *st);
typedef int (*aofast_fgetattr_fn)(const char *path, void *st, void *fi);
typedef int (*aofast_fi_fn)(const char *path, void *fi);
/* Python opens the texture behind a handle (aofast_bind or aofast_disable).
 * Called by the first read; a second read meanwhile calls it too, and Python
 * makes it wait. */
typedef int (*aofast_bind_fn)(const char *path, uint64_t handle);

enum { AOFAST_ENTRY_GETATTR = 0, AOFAST_ENTRY_FGETATTR = 1, AOFAST_ENTRY_OPEN = 2,
       AOFAST_ENTRY_RELEASE = 3 };

/* What C answered, in order, for Python to catch up on. */
enum {
    AOFAST_NOTE_OPEN = 1,      /* an open answered here */
    AOFAST_NOTE_RELEASE = 2,   /* a bound open was released: Python must finish
                                * it (aofast_unregister_counted), never dropped */
    AOFAST_NOTE_UNREAD = 3,    /* released here without a read (trace only) */
    AOFAST_NOTE_GETATTR = 4    /* answered here (trace only) */
};
typedef struct {
    int32_t kind;
    int32_t mount;
    uint32_t row_id;
    int32_t flags;
    uint64_t handle;
    int64_t tid;
    int64_t end_ns;   /* aofast_now_ns when it was answered */
    int64_t took_ns;
} aofast_note;

typedef struct {
    int64_t getattrs;         /* answered here */
    int64_t opens;            /* answered here */
    int64_t opens_unread;     /* of those, released here without a read */
    int64_t late_opens;       /* of those, whose first read asked Python */
    int64_t releases_queued;
    int64_t notes_dropped;
    int64_t rows;
    int64_t puts_refused;     /* table full or path too long */
    int64_t misses_dds;       /* opens of a .dds that is not in the table */
    int64_t no_slot;
} aofast_open_stats;

/* `mount` is what aofast_attach returned. `flags_offset` is the offset of
 * `flags` in struct fuse_file_info. A callback the FUSE version lacks is
 * NULL. Returns 1, or 0 (nothing changed). */
AOFAST_API int32_t aofast_open_attach(int32_t mount, int32_t flags_offset,
                                      aofast_getattr_fn getattr_fn,
                                      aofast_fgetattr_fn fgetattr_fn, aofast_fi_fn open_fn,
                                      aofast_fi_fn release_fn, aofast_bind_fn bind_fn);
/* The callbacks to put in that mount's fuse_operations (AOFAST_ENTRY_*). */
AOFAST_API void *aofast_open_entry(int32_t mount, int32_t which);
/* The struct stat of a texture as Python fills it, and where its size (8
 * bytes) and the seconds of its times (`time_width` bytes) are. Only while
 * the mount's native open is off. */
AOFAST_API int32_t aofast_open_template(int32_t mount, const void *st, int32_t st_size,
                                        int32_t size_offset, const int32_t *time_offsets,
                                        int32_t time_count, int32_t time_width);
/* Off: every path goes to Python. Handles given out before still work. */
AOFAST_API int32_t aofast_open_enable(int32_t mount, int32_t enabled);
/* On: getattrs and unread releases leave notes too. */
AOFAST_API void aofast_open_trace(int32_t enabled);

/* One row per path: the size getattr reports and an id of Python's (not 0).
 * A put of a known path replaces its row. 0: refused. */
AOFAST_API int32_t aofast_ready_put(const char *path, int64_t size, uint32_t id);
AOFAST_API int32_t aofast_ready_drop(const char *path);
AOFAST_API void aofast_ready_clear(void);
AOFAST_API int32_t aofast_ready_find(const char *path, int64_t *size, uint32_t *id);

/* The size an open reported, or -1 when the handle is not open here. */
AOFAST_API int64_t aofast_slot_size(uint64_t handle);
/* Put a file behind a handle the native open gave out: aofast_register for a
 * slot that exists. The size must be the one the open reported. Returns 1,
 * or 0 (then disable the handle: Python serves it). */
AOFAST_API int32_t aofast_bind(uint64_t handle, const char *path, int64_t size,
                               int64_t mtime_ns, const int64_t *level_starts,
                               int32_t level_count, int64_t row_start, int64_t row_bytes,
                               int32_t rows, uint64_t verified, int32_t finest_level,
                               int32_t block_size, int32_t table);
#ifdef _WIN32
AOFAST_API int32_t aofast_bind_w(uint64_t handle, const wchar_t *path, int64_t size,
                                 int64_t mtime_ns, const int64_t *level_starts,
                                 int32_t level_count, int64_t row_start, int64_t row_bytes,
                                 int32_t rows, uint64_t verified, int32_t finest_level,
                                 int32_t block_size, int32_t table);
#endif

/* The oldest notes, up to `cap`; returns how many. */
AOFAST_API int32_t aofast_notes(aofast_note *out, int32_t cap);
AOFAST_API void aofast_get_open_stats(aofast_open_stats *out);
/* The clock of the notes. */
AOFAST_API int64_t aofast_now_ns(void);

/* ------------------------------------------------------------------------
 * Folders (OrthoStreamXP gap plan, round 2, segment A; aofast 1.4.0)
 *
 * On some Windows volumes a file system filter opens the folder of every
 * file opened through the mount point, so every texture open also asks for
 * the getattr of its folder. A folder Python answered as a folder is put
 * here with the struct stat mfusepy filled for that answer; the mount's
 * getattr entries answer it from that copy, without Python, until `keep_ns`
 * has passed. Nothing else is answered from it: a path Python never put
 * here still goes to Python. The table belongs to one mount and is emptied
 * when that mount attaches or detaches.
 * ---------------------------------------------------------------------- */

/* Folders kept per mount; one more empties the mount's table first. */
#define AOFAST_FOLDERS 512

/* Keep `st` (`st_size` bytes, at most AOFAST_STAT_MAX) as the getattr of
 * folder `path` (UTF-8, as FUSE passes it) for `keep_ns`. Returns 1, or 0
 * (nothing kept: a bad argument, a path too long, or no memory). */
AOFAST_API int32_t aofast_folder_put(int32_t mount, const char *path, const void *st,
                                     int32_t st_size, int64_t keep_ns);
/* Copy what a getattr of `path` would answer to `st` (`st_size` bytes of
 * room): the bytes copied, or 0 (not kept, expired, or no room). */
AOFAST_API int32_t aofast_folder_find(int32_t mount, const char *path, void *st,
                                      int32_t st_size);
/* Forget every folder of the mount (a change through the mount). */
AOFAST_API void aofast_folder_clear(int32_t mount);
/* Folder getattrs answered here since the start, and folders kept now. */
AOFAST_API void aofast_folder_stats(int64_t *answered, int64_t *folders);

#endif /* AOFAST_H */
