#!/usr/bin/env python3
import logging
import atexit
import ctypes
import gc
import glob as glob_mod
import hashlib
import heapq
import itertools
import json
import errno
import os
import re
import sys
import time
import threading
import concurrent.futures
import uuid
import math
import tracemalloc
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional, Dict, Tuple, List

from io import BytesIO
from urllib.request import urlopen, Request
import queue
from queue import PriorityQueue, Empty, Full
from functools import wraps, lru_cache
from pathlib import Path
from collections import OrderedDict, deque

try:
    from autoortho.prefetch import (
        CandidateState,
        IndexedPriorityQueue,
        PrefetchBatchReason,
        PrefetchCapacitySnapshot,
        PrefetchCoordinator,
        PrefetchKey,
        PrefetchQualityMode,
        PrefetchSource,
        PrefetchSubmitStatus,
        QualityDeadlinePolicy,
    )
except ImportError:
    from prefetch import (
        CandidateState,
        IndexedPriorityQueue,
        PrefetchBatchReason,
        PrefetchCapacitySnapshot,
        PrefetchCoordinator,
        PrefetchKey,
        PrefetchQualityMode,
        PrefetchSource,
        PrefetchSubmitStatus,
        QualityDeadlinePolicy,
    )

# Handle imports for both frozen (PyInstaller) and direct Python execution
try:
    from autoortho import pydds
except ImportError:
    import pydds

try:
    from autoortho.dxt_upscale import painted_missing_chunks
except ImportError:
    from dxt_upscale import painted_missing_chunks

try:
    from autoortho import (
        load_ahead,
        low_zoom_base,
        paging_model,
        prefetch_corridor,
        read_pattern,
        streaming_options,
    )
except ImportError:
    import load_ahead
    import low_zoom_base
    import paging_model
    import prefetch_corridor
    import read_pattern
    import streaming_options

try:
    from autoortho import colour_table, prefetch_ledger, texture_plan, wait_bands
    from autoortho import wait_policy
except ImportError:
    import colour_table
    import prefetch_ledger
    import texture_plan
    import wait_bands
    import wait_policy

try:
    from autoortho import level_builder
except ImportError:
    import level_builder

try:
    from autoortho import disk_texture
except ImportError:
    import disk_texture

# Photo textures X-Plane holds (finest level read in the last 20 minutes):
# the graphics memory estimate auto-tuning watches for the texture cap.
held_textures = texture_plan.HeldTextures()

# What prefetch queued and finished per tile, to explain blurry near reads
# (prefetch_ledger.py). One per worker: each worker prefetches and reads its
# own scenery.
tile_ledger = prefetch_ledger.PrefetchLedger()


def _ledger_queued(row, col, zoom, mip, source, chunks=None, due_s=None):
    """``chunks``: how many chunks of each level were queued ({level: count})."""
    try:
        key = prefetch_ledger.ledger_key(row, col, zoom)
        now = time.monotonic()
        tile_ledger.note_queued(key, mip, source, now)
        if chunks:
            tile_ledger.note_chunks(key, chunks, now, due_s)
    except Exception as exc:  # statistics only
        log.debug(f"Prefetch ledger queue note failed: {exc}")


def _ledger_done(row, col, zoom, mip):
    try:
        tile_ledger.note_done(
            prefetch_ledger.ledger_key(row, col, zoom), mip, time.monotonic()
        )
    except Exception as exc:  # statistics only
        log.debug(f"Prefetch ledger done note failed: {exc}")


def _ledger_arrived(row, col, zoom, mip):
    """The last chunk of level ``mip`` and the coarser ones has settled."""
    try:
        tile_ledger.note_arrived(
            prefetch_ledger.ledger_key(row, col, zoom), mip, time.monotonic()
        )
    except Exception as exc:  # statistics only
        log.debug(f"Prefetch ledger arrival note failed: {exc}")


def _ledger_built(row, col, zoom, mip):
    """Level ``mip`` and the coarser ones were built ahead into the cache file."""
    try:
        tile_ledger.note_built(
            prefetch_ledger.ledger_key(row, col, zoom), mip, time.monotonic()
        )
    except Exception as exc:  # statistics only
        log.debug(f"Prefetch ledger build note failed: {exc}")


def _ledger_evicted(tile):
    """A tile left memory: tell the ledger, with its finest real level then."""
    try:
        key = prefetch_ledger.ledger_key(tile.row, tile.col, tile.tilename_zoom)
        if key not in tile_ledger:
            return
        done_mip = None
        dds = getattr(tile, "dds", None)
        if dds is not None and dds.mipmap_list:
            real = tile.real_from()
            if real < len(dds.mipmap_list):
                done_mip = real
        tile_ledger.note_evicted(key, time.monotonic(), done_mip=done_mip)
    except Exception as exc:  # statistics only
        log.debug(f"Prefetch ledger eviction note failed: {exc}")


def _ledger_coordinator_published(key, source):
    _ledger_queued(key.tile_row, key.tile_col, key.terrain_zoom, 0, source)


def _ledger_coordinator_complete(key):
    _ledger_done(key.tile_row, key.tile_col, key.terrain_zoom, 0)


def _ledger_coordinator_chunks(key, count, eta_s):
    tile_ledger.note_chunks(
        prefetch_ledger.ledger_key(key.tile_row, key.tile_col, key.terrain_zoom),
        {0: count}, time.monotonic(), eta_s,
    )

try:
    from autoortho.ram_brake import DiskBrake, RamBrake
except ImportError:
    from ram_brake import DiskBrake, RamBrake

try:
    from autoortho.eviction_guard import EvictionStallGuard
except ImportError:
    from eviction_guard import EvictionStallGuard

try:
    from autoortho import provider_urls
except ImportError:
    import provider_urls

try:
    from autoortho import kept_imagery
except ImportError:
    import kept_imagery

try:
    from autoortho import chunk_store
except ImportError:
    import chunk_store

try:
    from autoortho import hardware
    from autoortho import limits as limits_module
    from autoortho.live_settings import LiveSettings, ResizableGate
except ImportError:
    import hardware
    import limits as limits_module
    from live_settings import LiveSettings, ResizableGate

try:
    from autoortho.dds_manifest import (
        ComposedImageResult,
        CompressedRowResult,
        MipmapSource,
        RowBuildManifest,
        RowState,
        RowStateCoordinator,
        manifests_from_dict,
    )
except ImportError:
    from dds_manifest import (
        ComposedImageResult,
        CompressedRowResult,
        MipmapSource,
        RowBuildManifest,
        RowState,
        RowStateCoordinator,
        manifests_from_dict,
    )

import requests
import psutil

try:
    from autoortho.http2_broker import (
        HTTP2Broker,
        MultiBrokerClient,
        RequestTimeout as BrokerRequestTimeout,
        BrokerCancelledError,
        BrokerCapacityError,
        BrokerTimeoutError,
        BrokerQueueTimeoutError,
        BrokerTransportError,
        BrokerShutdownError,
        BrokerError,
    )
except ImportError:
    try:
        from http2_broker import (
            HTTP2Broker,
            MultiBrokerClient,
            RequestTimeout as BrokerRequestTimeout,
            BrokerCancelledError,
            BrokerCapacityError,
            BrokerTimeoutError,
            BrokerQueueTimeoutError,
            BrokerTransportError,
            BrokerShutdownError,
            BrokerError,
        )
    except ImportError:
        HTTP2Broker = None
        MultiBrokerClient = None
        BrokerRequestTimeout = None

        class BrokerError(Exception):
            """Placeholder used when the broker package is unavailable."""

        class BrokerTimeoutError(BrokerError):
            """Placeholder used when the broker package is unavailable."""

        class BrokerQueueTimeoutError(BrokerTimeoutError):
            """Placeholder used when the broker package is unavailable."""

        class BrokerCancelledError(BrokerError):
            """Placeholder used when the broker package is unavailable."""

        class BrokerCapacityError(BrokerError):
            """Placeholder used when the broker package is unavailable."""

        class BrokerTransportError(BrokerError):
            """Placeholder used when the broker package is unavailable."""

        class BrokerShutdownError(BrokerError):
            """Placeholder used when the broker package is unavailable."""

try:
    from autoortho.diagnostics import (
        profiled_stage,
        profile_gauge,
        profile_span,
        record_stage,
    )
except ImportError:
    from diagnostics import profiled_stage, profile_gauge, profile_span, record_stage

try:
    from autoortho.aoimage import AoImage
except ImportError:
    from aoimage import AoImage

try:
    from autoortho.aoconfig import CFG, resolve_provider_setting
except ImportError:
    from aoconfig import CFG, resolve_provider_setting

try:
    from autoortho.aostats import STATS, StatTracker, StatsBatcher, get_stat, inc_many, inc_stat, set_stat, update_process_memory_stat, clear_process_memory_stat, update_decode_pool_stats, _get_macos_phys_footprint
except ImportError:
    from aostats import STATS, StatTracker, StatsBatcher, get_stat, inc_many, inc_stat, set_stat, update_process_memory_stat, clear_process_memory_stat, update_decode_pool_stats, _get_macos_phys_footprint

try:
    from autoortho.utils.constants import (
        system_type, 
        CURRENT_CPU_COUNT,
        EARTH_RADIUS_M,
        PRIORITY_DISTANCE_WEIGHT,
        PRIORITY_DIRECTION_WEIGHT,
        PRIORITY_MIPMAP_WEIGHT,
        LOOKAHEAD_TIME_SEC,
    )
except ImportError:
    from utils.constants import (
        system_type, 
        CURRENT_CPU_COUNT,
        EARTH_RADIUS_M,
        PRIORITY_DISTANCE_WEIGHT,
        PRIORITY_DIRECTION_WEIGHT,
        PRIORITY_MIPMAP_WEIGHT,
        LOOKAHEAD_TIME_SEC,
    )

try:
    from autoortho.utils.apple_token_service import apple_token_service
except ImportError:
    from utils.apple_token_service import apple_token_service

try:
    from autoortho.utils.dynamic_zoom import DynamicZoomManager
except ImportError:
    from utils.dynamic_zoom import DynamicZoomManager

try:
    from autoortho.utils.altitude_predictor import predict_altitude_at_closest_approach
except ImportError:
    from utils.altitude_predictor import predict_altitude_at_closest_approach

try:
    from autoortho.utils.simbrief_flight import simbrief_flight_manager, PathPoint
except ImportError:
    from utils.simbrief_flight import simbrief_flight_manager, PathPoint

try:
    from autoortho.utils.custom_map import get_custom_map_config
except ImportError:
    from utils.custom_map import get_custom_map_config

try:
    from autoortho.datareftrack import dt as datareftracker
except ImportError:
    from datareftrack import dt as datareftracker

# ============================================================================
# NATIVE CACHE I/O (Optional)
# ============================================================================
# The aopipeline module provides native C implementations that bypass Python's
# GIL for true parallel I/O operations. This significantly improves performance
# when reading many cached JPEG files simultaneously.
# Falls back gracefully to Python implementation if native library not available.
# ============================================================================
_native_cache = None
_native_cache_checked = False

def _get_native_cache():
    """Lazily load and return native cache module, or None if unavailable."""
    global _native_cache, _native_cache_checked
    if _native_cache_checked:
        return _native_cache
    _native_cache_checked = True
    try:
        # Handle imports for both frozen (PyInstaller) and direct Python execution
        try:
            from autoortho.aopipeline import AoCache
        except ImportError:
            from aopipeline import AoCache
        if AoCache.is_available():
            _native_cache = AoCache
            log.info(f"Native cache I/O enabled: {AoCache.get_version()}")
        else:
            log.debug("Native cache library not available, using Python fallback")
    except ImportError as e:
        log.debug(f"Native cache import failed: {e}")
    except Exception as e:
        log.warning(f"Native cache initialization failed: {e}")
    return _native_cache

@profiled_stage("cache.jpeg_batch_read")
def _batch_read_cache_files(paths: list) -> dict:
    """Read many chunks by their cache paths.

    With the packed chunk store (``[cache] chunk_store``), a texture's chunks
    are one range scan per band; files of the old layout that remain are read
    through and moved into the store. Otherwise, one file per chunk.
    """
    if not paths:
        return {}
    if chunk_store.enabled():
        return chunk_store.read_chunk_paths(
            paths, legacy_reader=_batch_read_chunk_files
        )
    return _batch_read_chunk_files(paths)


def _batch_read_chunk_files(paths: list) -> dict:
    """
    Read multiple cache files in parallel.
    
    Uses native AoCache for parallel reads when available.
    Falls back to Python ThreadPoolExecutor when native unavailable.
    
    Args:
        paths: List of file paths to read
        
    Returns:
        Dict mapping path -> bytes for successfully read files.
        Missing/failed files are not included in the result.
    """
    if not paths:
        return {}
    
    native = _get_native_cache()
    
    # Try native batch read first (OpenMP parallel, fastest)
    if native is not None:
        try:
            # About two files a thread: a read of a few files needs no team
            # half the CPU wide (see _settle_native_team).
            with _native_build_context(cap=-(-len(paths) // 2)) as threads:
                results = native.batch_read_cache(paths, max_threads=threads, validate_jpeg=True)
            output = {}
            for path, (data, success) in zip(paths, results):
                if success:
                    output[path] = data
            return output
        except Exception as e:
            log.debug(f"Native batch cache read failed: {e}")
            # Fall through to Python fallback
    
    # Python fallback: ThreadPoolExecutor for parallel file reads
    # This is slower than native but still much faster than sequential reads
    return _batch_read_cache_files_python(paths)


def _batch_read_cache_files_python(paths: list) -> dict:
    """
    Python fallback for batch cache file reading.
    
    Uses ThreadPoolExecutor for parallel file I/O when native library unavailable.
    Python's open()/read() releases the GIL during syscalls, enabling true parallelism.
    
    Args:
        paths: List of file paths to read
        
    Returns:
        Dict mapping path -> bytes for successfully read files.
    """
    def read_single_file(path: str) -> tuple:
        """Read a single cache file. Returns (path, data) or (path, None) on failure."""
        try:
            with open(path, 'rb') as f:
                data = f.read()
            # Validate JPEG magic bytes (same as native)
            if len(data) >= 3 and data[0] == 0xFF and data[1] == 0xD8 and data[2] == 0xFF:
                return (path, data)
            return (path, None)  # Invalid JPEG
        except (FileNotFoundError, IOError, OSError):
            return (path, None)
    
    output = {}
    
    # Use limited workers to avoid resource exhaustion
    # 8 workers is a good balance: enough parallelism, not too many file handles
    max_workers = min(8, len(paths))
    
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(read_single_file, path): path for path in paths}
            
            for future in concurrent.futures.as_completed(futures, timeout=30.0):
                try:
                    path, data = future.result()
                    if data is not None:
                        output[path] = data
                except Exception:
                    pass  # Individual file failures are silent
    except Exception as e:
        log.debug(f"Python batch cache read failed: {e}")
        # Return whatever we got
    
    return output

# ============================================================================
# NATIVE DDS BUILDING (Optional)
# ============================================================================
# The aopipeline module provides native DDS building that bypasses the GIL
# for the entire pipeline: JPEG decoding, image composition, mipmap generation,
# and DXT compression - all in parallel native C code.
#
# PERFORMANCE INSIGHT (from benchmarks):
# - Native file I/O is SLOWER than Python for cached files (OpenMP overhead)
# - Native decode+compress is 3.4x FASTER (true parallelism)
# - OPTIMAL: Python reads files → Native decode+compress (HYBRID approach)
# ============================================================================
_native_dds = None
_native_dds_checked = False

def _get_native_dds():
    """Lazily load and return native DDS module, or None if unavailable."""
    global _native_dds, _native_dds_checked
    if _native_dds_checked:
        return _native_dds
    _native_dds_checked = True
    try:
        # Handle imports for both frozen (PyInstaller) and direct Python execution
        try:
            from autoortho.aopipeline import AoDDS
        except ImportError:
            from aopipeline import AoDDS
        if AoDDS.is_available():
            _native_dds = AoDDS
            
            # Respect user's compressor preference from config
            use_ispc = CFG.pydds.compressor.upper() == "ISPC"
            AoDDS.set_use_ispc(use_ispc)
            _sync_decode_memory_limit()
            
            # Check if hybrid function is available (preferred)
            has_hybrid = hasattr(AoDDS, 'build_from_jpegs')
            log.info(f"Native DDS building enabled: {AoDDS.get_version()} "
                     f"[hybrid: {'yes' if has_hybrid else 'no'}]")
        else:
            log.debug("Native DDS library not available, using Python fallback")
    except ImportError as e:
        log.debug(f"Native DDS import failed: {e}")
    except Exception as e:
        log.warning(f"Native DDS initialization failed: {e}")
    return _native_dds


# ============================================================================
# PIPELINE MODE SELECTION
# ============================================================================
# Determines which pipeline to use based on config and platform.
# Modes: native (C I/O), hybrid (Python I/O + C decode), python (fallback)
# ============================================================================
_pipeline_mode = None
_pipeline_mode_determined = False

# Valid pipeline modes
PIPELINE_MODE_NATIVE = 'native'
PIPELINE_MODE_HYBRID = 'hybrid'
PIPELINE_MODE_PYTHON = 'python'


def get_pipeline_mode() -> str:
    """
    Determine the optimal pipeline mode based on config and platform.
    
    The result is cached after first call.
    
    Returns:
        One of: 'native', 'hybrid', 'python'
    
    Logic:
        - If config is 'auto': detect platform (Windows→native, others→hybrid)
        - If config specifies a mode: use it (with fallback if unavailable)
        - Always falls back to 'python' if native not available
    """
    global _pipeline_mode, _pipeline_mode_determined
    
    if _pipeline_mode_determined:
        return _pipeline_mode
    _pipeline_mode_determined = True
    
    # Get configured mode
    config_mode = getattr(CFG.autoortho, 'pipeline_mode', 'auto').lower().strip()
    
    # Check native availability
    native = _get_native_dds()
    native_available = native is not None
    hybrid_available = native_available and hasattr(native, 'build_from_jpegs')
    
    if config_mode == 'auto':
        # ═══════════════════════════════════════════════════════════════════════
        # AUTO PIPELINE SELECTION (Updated January 2026)
        # ═══════════════════════════════════════════════════════════════════════
        # 
        # With buffer pool optimization (Phase 1-3), the performance picture changed:
        # 
        # BENCHMARK RESULTS (4096x4096 tile):
        #   Without buffer pool:
        #     - Native (C I/O):     140ms
        #     - Hybrid (Python I/O): 149ms
        #     - Native wins by ~6%
        # 
        #   WITH buffer pool:
        #     - Buffer pool build:   55ms (2.54x faster!)
        #     - Allocation overhead: 83ms saved
        #     - Python file read:    10ms (OS cache optimized)
        #     - C file read:         21ms (OpenMP overhead)
        # 
        # OPTIMAL PATH:
        #   Hybrid + buffer pool = 10ms read + 55ms build = ~65ms
        #   Native + buffer pool = 21ms read + 55ms build = ~76ms
        # 
        # Both modes now have direct-to-disk optimization which is even faster
        # for predictive builds (~55ms, no copy overhead).
        # 
        # RECOMMENDATION: Prefer HYBRID on all platforms when buffer pool available
        # because Python file reads are faster than C file reads (OS cache).
        # ═══════════════════════════════════════════════════════════════════════
        
        if hybrid_available:
            # Hybrid is optimal when buffer pool available (all platforms)
            selected = PIPELINE_MODE_HYBRID
        elif native_available:
            selected = PIPELINE_MODE_NATIVE
        else:
            selected = PIPELINE_MODE_PYTHON
        
        log.info(f"Pipeline mode: {selected} (auto-detected for {sys.platform}, buffer pool optimized)")
    
    elif config_mode == PIPELINE_MODE_NATIVE:
        if native_available:
            selected = PIPELINE_MODE_NATIVE
            log.info(f"Pipeline mode: native (explicitly configured)")
        else:
            selected = PIPELINE_MODE_PYTHON
            log.warning(f"Pipeline mode 'native' requested but unavailable, using 'python'")
    
    elif config_mode == PIPELINE_MODE_HYBRID:
        if hybrid_available:
            selected = PIPELINE_MODE_HYBRID
            log.info(f"Pipeline mode: hybrid (explicitly configured)")
        elif native_available:
            selected = PIPELINE_MODE_NATIVE
            log.warning(f"Pipeline mode 'hybrid' requested but unavailable, using 'native'")
        else:
            selected = PIPELINE_MODE_PYTHON
            log.warning(f"Pipeline mode 'hybrid' requested but unavailable, using 'python'")
    
    elif config_mode == PIPELINE_MODE_PYTHON:
        selected = PIPELINE_MODE_PYTHON
        log.info("Pipeline mode: python (explicitly configured)")
    
    else:
        # Unknown mode - use auto logic
        log.warning(f"Unknown pipeline_mode '{config_mode}', using auto")
        if native_available:
            selected = PIPELINE_MODE_NATIVE if sys.platform == 'win32' else PIPELINE_MODE_HYBRID
        else:
            selected = PIPELINE_MODE_PYTHON
    
    _pipeline_mode = selected
    return _pipeline_mode


# Global buffer pool for zero-copy DDS building (unified for live + prefetch)
# Uses priority queue: live tiles (PRIORITY_LIVE=0) are served first,
# prefetch tiles (PRIORITY_PREFETCH=100) are served when idle.
_dds_buffer_pool = None
_dds_buffer_pool_initialized = False

# Tile queue manager for bank-queue style processing
_tile_queue_manager = None
_tile_queue_initialized = False

# Priority constants for buffer pool acquisition
# Import from AoDDS when available, or use local fallbacks
PRIORITY_LIVE = 0       # Live tiles requested by X-Plane (premium, front of queue)
# Rows of a level X-Plane has started reading but not reached yet: after every
# read X-Plane is waiting on (near 0, middle 10+, far 30), before prefetch.
PRIORITY_READ_AHEAD = 50
PRIORITY_PREFETCH = 100 # Prefetch/pre-built tiles (low priority, back of queue)
PRIORITY_BACKGROUND_DDS = PRIORITY_PREFETCH
PRIORITY_CACHE_REPAIR = 500
# Chunks a degraded row may submit for repair even while prefetch admission is
# saturated, and how many starved rows a tile remembers for a later retry.
_HEALING_RESERVED_CHUNKS = 8
_MAX_DEFERRED_HEALING_ROWS = 64
PRIORITY_NETWORK_HEALING = 600
def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _jpeg_decodes(data):
    """True if ``data`` decodes as an image (cheap check on suspects only)."""
    if not data:
        return False
    try:
        img = AoImage.load_from_memory(data)
    except Exception:
        return False
    if not img:
        return False
    img.close()
    return True


def _staged_mm0_reader(tile, path):
    """Callable returning mipmap 0's compressed bytes from a staged DDS."""
    def read():
        mm0 = tile.dds.mipmap_list[0]
        with open(path, "rb") as staged:
            staged.seek(mm0.startpos)
            return staged.read(mm0.length)
    return read


def _dds_mm0_reader(tile, dds_bytes):
    """Callable returning mipmap 0's compressed bytes from DDS bytes."""
    def read():
        mm0 = tile.dds.mipmap_list[0]
        return dds_bytes[mm0.startpos:mm0.endpos]
    return read


def _covered_chunk_columns(covered, chunks_per_row):
    """Chunk columns of a mipmap-0 chunk row whose blocks are all covered.

    ``covered`` holds one flag per 4x4 block of the row, row-major.
    """
    if covered is None or chunks_per_row <= 0:
        return []
    width_blocks = chunks_per_row * 64  # 256 px chunks, 4 px blocks
    if len(covered) % width_blocks:
        return []
    per_column = covered.reshape(-1, chunks_per_row, 64).all(axis=(0, 2))
    return [int(column) for column in per_column.nonzero()[0]]


_FALLBACK_RESOLVER_CLASS = None


def _fallback_resolver_class():
    global _FALLBACK_RESOLVER_CLASS
    if _FALLBACK_RESOLVER_CLASS is None:
        try:
            from autoortho.aopipeline.fallback_resolver import FallbackResolver
        except ImportError:
            try:
                from aopipeline.fallback_resolver import FallbackResolver
            except ImportError:
                return None
        _FALLBACK_RESOLVER_CLASS = FallbackResolver
    return _FALLBACK_RESOLVER_CLASS


# Local lower-ZL lookups for one partial row, after its target wait expired.
_PARTIAL_FALLBACK_RESOLVE_SECONDS = 1.0


# Longest a live row waits for lower-zoom downloads with fallback_level=full.
_PARTIAL_NETWORK_FALLBACK_SECONDS = 2.0


def _partial_network_fallback_seconds():
    try:
        fallback_timeout = float(
            getattr(CFG.autoortho, "fallback_timeout", 30.0)
        )
    except (TypeError, ValueError):
        fallback_timeout = 30.0
    return max(0.0, min(_PARTIAL_NETWORK_FALLBACK_SECONDS, fallback_timeout))


def _partial_fallback_resolve_seconds():
    try:
        fallback_timeout = float(
            getattr(CFG.autoortho, "fallback_timeout", 30.0)
        )
    except (TypeError, ValueError):
        fallback_timeout = 30.0
    return max(0.01, min(_PARTIAL_FALLBACK_RESOLVE_SECONDS, fallback_timeout))


def reset_dds_buffer_pool():
    """
    Reset the DDS buffer pool so it will be recreated on next access.
    
    Call this when zoom-related settings change (max_zoom, max_zoom_near_airports,
    max_zoom_mode, dynamic_zoom_steps, or using_custom_tiles) to ensure the buffer
    pool is sized correctly for the new configuration.
    
    The pool will be lazily recreated with the new settings on next use.
    
    Note: The unified buffer pool serves both live and prefetch tiles using a
    priority queue system. Live tiles are always served first (premium clients).
    """
    global _dds_buffer_pool, _dds_buffer_pool_initialized
    global _tile_queue_manager, _tile_queue_initialized
    
    if _dds_buffer_pool is not None:
        log.info("Resetting DDS buffer pool (zoom settings changed)")
    
    _dds_buffer_pool = None
    _dds_buffer_pool_initialized = False
    
    # Shutdown tile queue if it was initialized
    if _tile_queue_manager is not None:
        try:
            _tile_queue_manager.shutdown()
        except Exception as e:
            log.debug(f"Error shutting down tile queue: {e}")
    _tile_queue_manager = None
    _tile_queue_initialized = False


def _calc_required_buffer_size():
    """
    Calculate the required DDS buffer size based on user configuration.
    
    For standard AutoOrtho scenery (using_custom_tiles=False):
        - Fixed mode: Check if max_zoom/max_zoom_near_airports require 8K
        - Dynamic mode: Parse dynamic_zoom_steps to find max configured zoom levels
    
    For custom tiles (using_custom_tiles=True):
        - Unknown tile zoom levels, assume worst case (8K)
    
    8K buffers (~43MB) are needed when:
        - max_zoom > 16 (ZL16 tiles building at ZL17)
        - max_zoom_near_airports > 18 (ZL18 tiles building at ZL19)
        - Any dynamic zoom step has zoom_level > 16 or zoom_level_airports > 18
        - Custom tiles are enabled
    
    Returns:
        Tuple of (buffer_size, size_name) where size_name is for logging
    """
    native = _get_native_dds()
    if native is None or not hasattr(native, 'DDSBufferPool'):
        return None, None
    
    # Default to 4K (16×16 chunks = 4096×4096)
    SIZE_4K = native.DDSBufferPool.SIZE_4096x4096_BC1
    SIZE_8K = native.DDSBufferPool.SIZE_8192x8192_BC1
    
    # Custom tiles: unknown zoom levels, assume worst case (8K)
    using_custom_tiles = getattr(CFG.autoortho, 'using_custom_tiles', False)
    if isinstance(using_custom_tiles, str):
        using_custom_tiles = using_custom_tiles.lower() in ('true', '1', 'yes', 'on')
    
    if using_custom_tiles:
        log.debug("Custom tiles enabled: using 8K buffer size (worst case)")
        return SIZE_8K, "8K (custom tiles)"
    
    # Standard AutoOrtho scenery: calculate based on config
    max_zoom_mode = str(getattr(CFG.autoortho, 'max_zoom_mode', 'fixed')).lower()
    
    if max_zoom_mode == "dynamic":
        # Dynamic zoom mode: check the actual configured zoom steps
        # Parse dynamic_zoom_steps to find maximum zoom levels
        max_step_zoom = 16  # Default if no steps configured
        max_step_zoom_airports = 18
        
        try:
            steps_config = getattr(CFG.autoortho, 'dynamic_zoom_steps', [])
            if steps_config and steps_config != "[]":
                # Parse steps if it's a list of dicts
                if isinstance(steps_config, list):
                    for step in steps_config:
                        if isinstance(step, dict):
                            zoom = int(step.get('zoom_level', 16))
                            zoom_airports = int(step.get('zoom_level_airports', 18))
                            max_step_zoom = max(max_step_zoom, zoom)
                            max_step_zoom_airports = max(max_step_zoom_airports, zoom_airports)
        except Exception as e:
            log.debug(f"Failed to parse dynamic_zoom_steps: {e}, assuming max ZL17")
            max_step_zoom = 17  # Safe default for dynamic mode
        
        # Check if any step requires 8K
        # ZL16 tiles can build at step zoom (up to ZL17 = 8K)
        # ZL18 airport tiles can build at step zoom_airports (up to ZL19 = 8K)
        needs_8k = (max_step_zoom > 16) or (max_step_zoom_airports > 18)
        
        if needs_8k:
            log.debug(f"Dynamic zoom requires 8K buffers (max_step_zoom={max_step_zoom}, max_step_zoom_airports={max_step_zoom_airports})")
            return SIZE_8K, f"8K (dynamic ZL{max(max_step_zoom, max_step_zoom_airports)})"
        else:
            log.debug(f"Dynamic zoom allows 4K buffers (max_step_zoom={max_step_zoom}, max_step_zoom_airports={max_step_zoom_airports})")
            return SIZE_4K, "4K (dynamic)"
    
    # Fixed mode: check configured zoom levels
    try:
        max_zoom = int(getattr(CFG.autoortho, 'max_zoom', 16))
        max_zoom_airports = int(getattr(CFG.autoortho, 'max_zoom_near_airports', 18))
    except (ValueError, TypeError):
        max_zoom = 16
        max_zoom_airports = 18
    
    # Standard AutoOrtho has:
    # - ZL16 tiles (regular scenery): can build at max_zoom (up to ZL17 = 8K)
    # - ZL18 tiles (near airports): can build at max_zoom_near_airports (up to ZL19 = 8K)
    #
    # If max_zoom > 16, ZL16 tiles will build at ZL17 → 8K needed
    # If max_zoom_airports > 18, ZL18 tiles will build at ZL19 → 8K needed
    needs_8k = (max_zoom > 16) or (max_zoom_airports > 18)
    
    if needs_8k:
        log.debug(f"Config requires 8K buffers (max_zoom={max_zoom}, max_zoom_airports={max_zoom_airports})")
        return SIZE_8K, f"8K (ZL{max(max_zoom, max_zoom_airports)})"
    else:
        log.debug(f"Config allows 4K buffers (max_zoom={max_zoom}, max_zoom_airports={max_zoom_airports})")
        return SIZE_4K, "4K"


def _get_dds_buffer_pool():
    """
    Get or create the unified DDS buffer pool with priority queue.
    
    This single pool serves both live tiles and prefetch tiles using a
    priority queue system:
    - Live tiles (PRIORITY_LIVE=0): Premium clients, always served first
    - Prefetch tiles (PRIORITY_PREFETCH=100): Low priority, served when idle
    
    Pool size is configured via CFG.autoortho.buffer_pool_size (2-64).
    Buffer size is calculated dynamically based on configuration:
        - 4K (~11MB) when max_zoom <= 16 and max_zoom_near_airports <= 18
        - 8K (~43MB) when higher zoom levels are configured or custom tiles enabled
    
    Only created if pipeline mode is 'native' or 'hybrid'.
    
    Returns:
        DDSBufferPool instance, or None if unavailable/disabled
    """
    global _dds_buffer_pool, _dds_buffer_pool_initialized
    if _dds_buffer_pool_initialized:
        return _dds_buffer_pool
    _dds_buffer_pool_initialized = True
    
    # Only create pool for native/hybrid modes
    mode = get_pipeline_mode()
    if mode == PIPELINE_MODE_PYTHON:
        log.debug("Buffer pool not needed for python pipeline mode")
        return None
    
    try:
        native = _get_native_dds()
        if native is not None and hasattr(native, 'DDSBufferPool'):
            # Calculate buffer size based on configuration
            buffer_size, size_name = _calc_required_buffer_size()
            if buffer_size is None:
                log.debug("Could not determine buffer size, using default 4K")
                buffer_size = native.DDSBufferPool.SIZE_4096x4096_BC1
                size_name = "4K (default)"

            # One buffer per build slot (background + live builders, which
            # the governor moves live), within the RAM share for buffers.
            pool_size = _buffer_pool_target(buffer_size)
            log.debug(f"DDS buffer pool sizing: {pool_size} buffers")

            _dds_buffer_pool = native.DDSBufferPool(
                buffer_size=buffer_size,
                pool_size=pool_size,
                queue_enabled=_is_tile_queue_enabled(),
                max_waiters=_get_tile_queue_max_size(),
            )
            
            total_mb = (pool_size * buffer_size) / (1024 * 1024)
            log.info(f"DDS buffer pool (unified): {pool_size} × {size_name} buffers "
                     f"({buffer_size/1024/1024:.1f}MB each) = {total_mb:.1f}MB total "
                     f"(priority queue enabled: live tiles first)")
    except Exception as e:
        log.debug(f"DDS buffer pool init failed: {e}")
    
    return _dds_buffer_pool




# Share of the RAM limit the DDS buffers may take (they are allocated up front).
BUFFER_RAM_SHARE = 0.25


def _build_slots(setting: str, default: int) -> int:
    try:
        try:
            from autoortho.aopipeline.AoDDS import build_slot_count
        except ImportError:
            from aopipeline.AoDDS import build_slot_count
        return build_slot_count(CFG, setting, default)
    except Exception:
        return default


def _buffer_pool_target(buffer_size: int) -> int:
    """DDS buffers for the current build slots.

    The user's own ``buffer_pool_size`` is kept as set. Otherwise one buffer
    per build slot, capped to BUFFER_RAM_SHARE of the RAM limit.
    """
    size = _build_slots("buffer_pool_size", 10)
    try:
        custom = bool(CFG.is_custom("autoortho", "buffer_pool_size"))
    except Exception:
        custom = False
    limit = globals().get("_ram_limit_bytes")
    if not custom and limit and buffer_size:
        size = min(size, max(2, int(limit * BUFFER_RAM_SHARE // buffer_size)))
    return max(2, min(64, int(size)))


def _resize_build_pools() -> None:
    """Builder counts changed while streaming: resize the build pools."""
    pool = _dds_buffer_pool
    if pool is not None and hasattr(pool, "resize"):
        try:
            pool.resize(_buffer_pool_target(pool.buffer_size))
        except Exception as exc:
            log.debug(f"DDS buffer pool resize failed: {exc}")
    try:
        try:
            from autoortho.aopipeline import AoDDS
        except ImportError:
            from aopipeline import AoDDS
        builders = getattr(AoDDS, "_default_builder_pool", None)
        if builders is not None and hasattr(builders, "resize"):
            builders.resize(_build_slots("streaming_builder_pool_size", 4))
    except Exception as exc:
        log.debug(f"Streaming builder pool resize failed: {exc}")


def note_build_slot(wait_ms: float, timed_out: bool = False) -> None:
    """A live build asked for a build slot (DDS buffer or streaming builder).

    The governor's signal that live tiles queue for build slots, which a
    higher live-tile admission cannot fix.
    """
    bump("live_build_slots")
    if timed_out or wait_ms > 10:
        bump("live_build_slot_waits")
    if timed_out:
        bump("live_build_slot_timeouts")


def _is_tile_queue_enabled() -> bool:
    """Check if tile queue system is enabled in config."""
    try:
        enabled = getattr(CFG.autoortho, 'tile_queue_enabled', True)
        if isinstance(enabled, str):
            return enabled.lower() in ('true', '1', 'yes', 'on')
        return bool(enabled)
    except Exception:
        return True  # Default to enabled


def _get_tile_queue_max_size() -> int:
    """Get the max queue size from config."""
    try:
        max_size = int(getattr(CFG.autoortho, 'tile_queue_max_size', 100))
        return max(10, min(500, max_size))
    except Exception:
        return 100


def _build_dds_hybrid(chunks: list, dxt_format: str,
                      missing_color: tuple,
                      buffer_priority: int = PRIORITY_LIVE) -> bytes:
    """
    Build DDS using HYBRID approach: chunks already in memory + native decode.
    
    This is the OPTIMAL approach based on benchmarks:
    - Avoids file I/O entirely (chunks already have .data)
    - Uses native parallel JPEG decode (3.4x faster)
    - Uses native ISPC/STB compression
    - Zero-copy output when buffer pool available (~80ms saved)
    
    Args:
        chunks: List of Chunk objects (must have .data attribute)
        dxt_format: "BC1" or "BC3"
        missing_color: RGB tuple for missing chunks
    
    Returns:
        DDS bytes on success, None on failure
    
    Performance: ~30-40ms with buffer pool vs ~112ms pure Python (3-4x faster)
    """
    native = _get_native_dds()
    if native is None or not hasattr(native, 'build_from_jpegs'):
        return None
    
    try:
        # Extract JPEG data from chunks
        # TOCTOU safety: capture data references atomically
        jpeg_datas = []
        valid_count = 0
        for chunk in chunks:
            # Callers may pass an immutable JPEG snapshot or a Chunk.
            data = (
                chunk
                if isinstance(chunk, (bytes, bytearray))
                else chunk.data
            )
            if data and len(data) > 0:
                jpeg_datas.append(data)
                valid_count += 1
            else:
                jpeg_datas.append(None)
        
        if valid_count == 0:
            log.debug("Hybrid DDS build: no valid chunks")
            return None
        
        # Acquire buffer from pool (blocking with priority queue)
        # Live builds are high priority, prefetch is low priority
        pool = _get_dds_buffer_pool()
        if pool is None or not hasattr(native, 'build_from_jpegs_to_buffer'):
            log.debug("Hybrid DDS build: buffer pool not available")
            return None
        
        try:
            # No fallback to allocation - wait for buffer to be available.
            buffer, buffer_id = pool.acquire(timeout=30.0, priority=buffer_priority)
        except TimeoutError:
            log.debug("Hybrid DDS build: buffer pool timeout (queue full)")
            bump('hybrid_buffer_pool_timeout')
            return None
        
        try:
            with _native_build_context(priority=buffer_priority) as threads:
                result = native.build_from_jpegs_to_buffer(
                    buffer,
                    jpeg_datas,
                    format=dxt_format,
                    missing_color=missing_color,
                    max_threads=threads
                )

            if result.success and result.bytes_written >= 128:
                dds_bytes = result.to_bytes()
                if log.isEnabledFor(logging.DEBUG):
                    active, total_threads = _native_thread_load()
                    log.debug(f"Hybrid DDS build: {valid_count}/{len(chunks)} chunks, "
                              f"{len(dds_bytes)} bytes, {threads} threads "
                              f"({active} concurrent, {total_threads}/{CURRENT_CPU_COUNT} threads in flight)")
                return dds_bytes
            else:
                log.debug("Hybrid DDS build: compression failed")
                return None
        finally:
            pool.release(buffer_id)

    except Exception as e:
        log.debug(f"Hybrid DDS build exception: {e}")
        return None


def _build_dds_native(cache_dir: str, tile_row: int, tile_col: int,
                       maptype: str, zoom: int, chunks_per_side: int,
                       dxt_format: str, missing_color: tuple) -> bytes:
    """
    Build a complete DDS tile using native code (reads from disk).
    
    NOTE: This is the LEGACY approach. For optimal performance, prefer
    _build_dds_hybrid() when chunk data is already in memory.
    
    This function uses the native aopipeline library for the entire
    DDS building pipeline. Falls back to None if native not available.
    
    Args:
        cache_dir: Directory containing cached JPEG chunks
        tile_row: Tile row coordinate
        tile_col: Tile column coordinate
        maptype: Map source identifier
        zoom: Zoom level
        chunks_per_side: Number of chunks per side
        dxt_format: "BC1" or "BC3"
        missing_color: RGB tuple for missing chunks
    
    Returns:
        DDS bytes on success, None on failure or if native unavailable
    """
    native = _get_native_dds()
    if native is None:
        return None
    
    try:
        # This legacy ABI uses the OpenMP default instead of max_threads.
        with _native_build_context(threads=_native_cpu_budget()):
            result = native.build_tile_native_detailed(
                cache_dir=cache_dir,
                row=tile_row,
                col=tile_col,
                maptype=maptype,
                zoom=zoom,
                chunks_per_side=chunks_per_side,
                format=dxt_format,
                missing_color=missing_color
            )
        
        if result.success:
            if log.isEnabledFor(logging.DEBUG):
                active, total_threads = _native_thread_load()
                log.debug(f"Native DDS build: {result.chunks_decoded}/{result.chunks_found} chunks, "
                          f"{result.mipmaps} mipmaps, {result.elapsed_ms:.1f}ms "
                          f"({active} concurrent, {total_threads}/{CURRENT_CPU_COUNT} threads in flight)")
            return result.data
        else:
            log.debug(f"Native DDS build failed: {result.error}")
            return None
    except Exception as e:
        log.debug(f"Native DDS build exception: {e}")
        return None


MEMTRACE = False

# Per-read and per-chunk debug lines (several per 64 KB read) only when
# AO_TRACE_READS=1. At the default DEBUG level they cost more than the reads
# themselves once many textures load at once.
TRACE_READS = os.environ.get("AO_TRACE_READS") == "1"

log = logging.getLogger(__name__)


def create_http_session(pool_size=10):
    """
    Factory function to create an HTTP session with connection pooling.
    
    Returns a requests session configured with connection pooling.
    """
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(
        pool_connections=pool_size,
        pool_maxsize=pool_size,
        max_retries=0,
        pool_block=True,
    )
    session.mount('https://', adapter)
    session.mount('http://', adapter)
    log.debug(f"Created requests session (pool_size={pool_size})")
    return session


_http2_client = None
_http2_client_lock = threading.Lock()
_http2_client_failed = False


def _get_http2_client():
    global _http2_client, _http2_client_failed
    if _http2_client is not None:
        return _http2_client
    if _http2_client_failed or HTTP2Broker is None:
        return None
    if os.environ.get("AO_DOWNLOADER", "").strip().lower() == "in_process":
        return _get_in_process_downloader()
    address = os.getenv("AO_HTTP2_BROKER_ADDR")
    token = os.getenv("AO_HTTP2_BROKER_TOKEN")
    if not address or not token:
        return None
    with _http2_client_lock:
        if _http2_client is not None:
            return _http2_client
        try:
            client_kwargs = dict(
                max_pending=resolve_provider_setting("provider_max_in_flight"),
                queue_timeout=resolve_provider_setting(
                    "provider_queue_timeout"
                ),
                live_queue_timeout=_live_queue_timeout_seconds(),
            )
            addresses = [a for a in address.split(",") if a]
            dynamic = os.environ.get("AO_HTTP2_BROKER_DYNAMIC") == "1"
            if (len(addresses) > 1 or dynamic) and MultiBrokerClient is not None:
                # Several broker processes (provider_broker_processes), or
                # a group that starts and retires brokers with the load: the
                # client follows the routing table the parent publishes.
                _http2_client = MultiBrokerClient.connect(
                    addresses, token.split(","), **client_kwargs
                )
                if dynamic:
                    _http2_client.watch_routing(
                        lambda: STATS.get("broker_routing")
                    )
            else:
                _http2_client = HTTP2Broker.connect(
                    address, token, **client_kwargs
                )
        except Exception as exc:
            _http2_client_failed = True
            log.error("Could not connect to shared HTTP/2 broker: %s", exc)
            return None
        return _http2_client


def _get_in_process_downloader():
    """This worker's own downloader (AO_DOWNLOADER=in_process, a bench A/B).

    One libcurl thread replaces the broker processes (curl_downloader.py).
    Off by default: without the variable nothing of it is imported.
    """
    global _http2_client, _http2_client_failed
    with _http2_client_lock:
        if _http2_client is not None:
            return _http2_client
        try:
            try:
                from autoortho import curl_downloader
            except ImportError:
                import curl_downloader
            _http2_client = curl_downloader.create_downloader(
                resolve_provider_setting,
                live_queue_timeout=_live_queue_timeout_seconds(),
                bump_many=bump_many,
                set_stat=set_stat,
                live_settings=live_settings,
            )
        except Exception as exc:
            _http2_client_failed = True
            log.error("Could not start the in-process downloader: %s", exc)
            return None
        return _http2_client


def _live_queue_timeout_seconds():
    """How long a live request may wait in the broker queue before a retry.

    Twice the in-flight near-read wait (at least 10 s): longer and the read
    that asked for it has already given up, while a lost request held its
    chunk for the whole provider queue timeout (60 s by default).
    """
    try:
        near = wait_bands.configured_wait_seconds(wait_bands.NEAR, False)
    except Exception:
        near = 6.0
    return max(10.0, 2.0 * float(near))


def _provider_has_no_imagery(response):
    """True when the provider said it has no imagery for this tile."""
    headers = getattr(response, "headers", None) or {}
    try:
        items = headers.items()
    except AttributeError:
        return False
    for name, value in items:
        if str(name).lower() == "x-ve-tile-info":
            return str(value).strip().lower() == "no-tile"
    return False


def _broker_timeout_of(error):
    """The broker timeout behind ``error`` (raised or wrapped), else None."""
    for candidate in (error, getattr(error, "__cause__", None)):
        if isinstance(candidate, BrokerTimeoutError):
            return candidate
    return None


def _close_http2_client():
    global _http2_client
    with _http2_client_lock:
        client, _http2_client = _http2_client, None
    if client is not None:
        client.stop()


def _reset_http2_client(failed_client=None):
    """Discard a dead attached client so the next request can reconnect."""
    global _http2_client, _http2_client_failed
    with _http2_client_lock:
        if failed_client is not None and _http2_client is not failed_client:
            return
        client, _http2_client = _http2_client, None
        _http2_client_failed = False
    if client is not None:
        try:
            client.stop()
        except Exception:
            log.debug("Failed closing dead HTTP/2 broker client", exc_info=True)


def _broker_env_configured():
    """True when this process is meant to download through the shared broker.

    Checked without connecting: it stays true while the client is being
    (re)established, which is what the worker-pool sizing needs to know.
    """

    if HTTP2Broker is None:
        return False
    if os.environ.get("AO_DOWNLOADER", "").strip().lower() == "in_process":
        return True    # the in-process downloader takes the broker's place
    return bool(
        os.getenv("AO_HTTP2_BROKER_ADDR") and os.getenv("AO_HTTP2_BROKER_TOKEN")
    )


def _broker_timeout(timeout):
    """Convert a requests-style timeout into a broker RequestTimeout."""

    if isinstance(timeout, tuple):
        connect_timeout = float(timeout[0])
        read_timeout = float(timeout[1])
    else:
        connect_timeout = read_timeout = float(timeout)
    return BrokerRequestTimeout(
        connect=connect_timeout,
        read=read_timeout,
        write=connect_timeout,
        pool=connect_timeout,
    )


def _http_span_details(chunk):
    return {
        "maptype": getattr(chunk, "maptype", None),
        "zoom": getattr(chunk, "zoom", None),
        "attempt": getattr(chunk, "attempt", None),
        "prefetch": bool(getattr(chunk, "prefetch", False)),
    }


def _profiled_http_get(session, url, headers, timeout, chunk):
    tile_id = getattr(chunk, "tile_id", None) or getattr(chunk, "chunk_id", None)
    with profile_span(
        "network.http_request",
        tile_id=tile_id,
        details=_http_span_details(chunk),
    ) as span:
        broker = _get_http2_client()
        if broker is not None:
            request_id = uuid.uuid4().hex
            chunk._broker_request_id = request_id
            _stamp_chunk_sent(chunk, request_id)
            try:
                response = broker.get(
                    url,
                    headers=headers,
                    priority=int(getattr(chunk, "priority", 0)),
                    timeout=_broker_timeout(timeout),
                    request_id=request_id,
                )
            except BrokerCancelledError:
                # Cancellation is an intentional outcome, not a transport
                # failure: keep the typed error so callers skip retry/backoff.
                raise
            except BrokerTimeoutError as exc:
                raise requests.exceptions.Timeout(str(exc)) from exc
            except BrokerError as exc:
                raise requests.exceptions.ConnectionError(str(exc)) from exc
            finally:
                chunk._broker_request_id = None
        else:
            response = session.get(url, headers=headers, timeout=timeout)
        span.annotate(
            status_code=response.status_code,
            response_bytes=len(response.content or b""),
        )
        if response.status_code >= 400:
            span.outcome = "failed"
        return response


# JPEG decode concurrency: auto-tuned for optimal performance
# Decode is memory-bound, not CPU-bound, so we can safely exceed CPU count
# Each decode uses ~256KB RAM, so even 64 concurrent = only ~16MB
_MAX_DECODE = min(CURRENT_CPU_COUNT * 4, 64)
_decode_sem = threading.Semaphore(_MAX_DECODE)

# Persistent thread pool for progressive tile building (avoids per-tile executor overhead)
_progressive_executor = None
_progressive_executor_lock = threading.Lock()

# Track concurrent native builds for OpenMP thread budget coordination.
# Shared across background builder, live builder, and streaming builder.
# `_active_native_thread_count` is the SUM of per-build OpenMP thread budgets
# currently in flight; comparing it against CURRENT_CPU_COUNT measures actual
# CPU oversubscription (peak captured separately for periodic reporting).
_active_native_builds = 0
_active_native_thread_count = 0
_peak_native_thread_count = 0
_active_native_builds_lock = threading.Lock()
_native_build_condition = threading.Condition(_active_native_builds_lock)
_native_build_waiters = deque()


_live_cpu_threads = 0   # set live from limits.cpu_threads


def _cpu_thread_total():
    """Threads AutoOrtho may build on: [limits] cpu_cores, else every CPU."""
    if _live_cpu_threads > 0:
        return min(CURRENT_CPU_COUNT, _live_cpu_threads)
    try:
        limit = int(os.getenv("AO_CPU_THREAD_LIMIT") or 0)
    except ValueError:
        limit = 0
    if limit <= 0:
        active = globals().get("_limits")
        limit = (active.cpu_threads if active is not None else 0) or 0
    return min(CURRENT_CPU_COUNT, limit) if limit > 0 else CURRENT_CPU_COUNT


def _native_cpu_budget():
    """Divide CPU capacity between the independently spawned scenery workers."""
    try:
        workers = max(1, int(os.getenv("AO_MOUNT_WORKER_COUNT", "1")))
    except ValueError:
        workers = 1
    return max(1, _cpu_thread_total() // workers)


def _native_thread_load() -> tuple:
    """Snapshot of (active_builds, total_threads_in_flight) under the lock."""
    with _active_native_builds_lock:
        return (_active_native_builds, _active_native_thread_count)


def native_thread_load_peak_and_reset() -> tuple:
    """Return ``(active_builds, total_threads, peak_threads)`` and reset peak.

    Intended for periodic reporting (e.g. stats loop). Resetting on read gives
    a windowed peak between calls.
    """
    global _peak_native_thread_count
    with _active_native_builds_lock:
        snap = (_active_native_builds, _active_native_thread_count, _peak_native_thread_count)
        _peak_native_thread_count = _active_native_thread_count
    return snap

class LivePressureController:
    """Worker-local event source for live demand and bounded imminent sharing."""

    def __init__(
        self,
        *,
        build_threshold=6,
        clearance_hysteresis=0.35,
        imminent_share=0.08,
        token_capacity=8.0,
        clock=time.monotonic,
    ):
        self._condition = threading.Condition()
        self._clock = clock
        self._build_threshold = max(1, int(build_threshold))
        self._clearance_hysteresis = max(
            0.25, min(0.5, float(clearance_hysteresis))
        )
        self._imminent_share = max(0.05, min(0.10, float(imminent_share)))
        self._token_capacity = max(1.0, float(token_capacity))
        self._tokens = self._token_capacity
        self._live_reads = 0
        self._download_live_pressure = False
        # Prefetch downloads in flight, and the slots they share with live
        # ones (0: not known, only tokens then).
        self._prefetch_in_flight = 0
        self._download_slots = 0
        self._network_pressure = False
        self._build_pressure = False
        self._network_clear_since = self._clock()
        self._build_clear_since = self._clock()
        self._generation = 0
        self._listeners = []

    @property
    def generation(self):
        with self._condition:
            return self._generation

    @property
    def live_reads(self):
        with self._condition:
            return self._live_reads

    def add_listener(self, callback):
        with self._condition:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback):
        with self._condition:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    def _update_locked(self):
        if streaming_options.flag("prefetch_during_live_reads"):
            # Prefetch already waits in a lower-priority queue: only live
            # downloads actually queued or in flight hold it back, not every
            # read (most are answered from memory or disk).
            network = self._download_live_pressure
        else:
            network = self._live_reads > 0 or self._download_live_pressure
        build = self._live_reads >= self._build_threshold
        if (network, build) == (
            self._network_pressure,
            self._build_pressure,
        ):
            return ()
        now = self._clock()
        if network != self._network_pressure:
            self._network_clear_since = None if network else now
        if build != self._build_pressure:
            self._build_clear_since = None if build else now
        self._network_pressure = network
        self._build_pressure = build
        self._generation += 1
        self._condition.notify_all()
        return tuple(self._listeners)

    @staticmethod
    def _notify(listeners, generation):
        for callback in listeners:
            try:
                callback(generation)
            except Exception:
                log.exception("Live-pressure listener failed")

    def live_read_start(self):
        with self._condition:
            self._live_reads += 1
            listeners = self._update_locked()
            generation = self._generation
        self._notify(listeners, generation)

    def live_read_end(self):
        with self._condition:
            self._live_reads = max(0, self._live_reads - 1)
            listeners = self._update_locked()
            generation = self._generation
        self._notify(listeners, generation)

    def update_download_pressure(self, active, *, prefetch_in_flight=None, slots=None):
        with self._condition:
            self._download_live_pressure = bool(active)
            if slots is not None:
                self._download_slots = max(0, int(slots))
            if prefetch_in_flight is not None:
                self._prefetch_in_flight = max(0, int(prefetch_in_flight))
            listeners = self._update_locked()
            generation = self._generation
        self._notify(listeners, generation)

    def is_under_pressure(self, kind="network"):
        with self._condition:
            if kind == "build":
                return self._build_pressure
            return self._network_pressure

    def note_provider_completion(self):
        with self._condition:
            previous = int(self._tokens + 1e-9)
            self._tokens = min(
                self._token_capacity,
                self._tokens + self._imminent_share,
            )
            if int(self._tokens + 1e-9) <= previous:
                return
            self._generation += 1
            generation = self._generation
            listeners = tuple(self._listeners)
            self._condition.notify_all()
        self._notify(listeners, generation)

    def imminent_tokens(self):
        with self._condition:
            return int(self._tokens + 1e-9)

    def _prefetch_share_free_locked(self):
        if self._download_slots <= 0:
            return False
        share = min(0.5, max(0.1, streaming_options.number("prefetch_live_share")))
        return self._prefetch_in_flight < max(1, int(self._download_slots * share))

    def allow_imminent(self, *, consume=False):
        """Whether prefetch X-Plane needs soon may download now.

        While X-Plane's own downloads run it keeps ``prefetch_live_share`` of
        the download slots (live work is still admitted first): a pause would
        only turn the next textures into live downloads. Beyond that share it
        goes by tokens earned from finished downloads.
        """
        with self._condition:
            if not self._network_pressure or self._prefetch_share_free_locked():
                return True
            if self._tokens + 1e-9 < 1.0:
                return False
            if consume:
                self._tokens = max(0.0, self._tokens - 1.0)
            return True

    def refund_imminent(self):
        with self._condition:
            self._tokens = min(self._token_capacity, self._tokens + 1.0)
            self._condition.notify_all()

    def wait_until_clear(self, stop_event, *, kind="build"):
        with self._condition:
            while not stop_event.is_set():
                pressure = (
                    self._build_pressure
                    if kind == "build"
                    else self._network_pressure
                )
                if pressure:
                    self._condition.wait()
                    continue
                clear_since = (
                    self._build_clear_since
                    if kind == "build"
                    else self._network_clear_since
                ) or self._clock()
                remaining = (
                    clear_since + self._clearance_hysteresis - self._clock()
                )
                if remaining <= 0:
                    return True
                self._condition.wait(remaining)
            return False

    def notify_state_change(self):
        with self._condition:
            self._condition.notify_all()


try:
    _pressure_capacity = max(
        1,
        int(resolve_provider_setting("provider_max_in_flight") * 0.10),
    )
except Exception:
    _pressure_capacity = 8
live_pressure_controller = LivePressureController(
    token_capacity=_pressure_capacity
)
_live_reads_lock = threading.Lock()
_live_reads_in_progress = 0
try:
    _live_tile_admission_limit = max(
        1,
        min(
            128,
            int(getattr(CFG.autoortho, "live_tile_admission", 16)),
        ),
    )
except (TypeError, ValueError):
    _live_tile_admission_limit = 16


def _live_build_memory_bytes(cache_mem_gb=None):
    """Byte budget of live builds admitted at once.

    ``[autoortho] live_build_memory_mb``; 0 (default) derives it from
    ``[cache] cache_mem_limit``: a quarter of it, between 256 MB and 2 GB.
    """
    try:
        explicit = float(getattr(CFG.autoortho, "live_build_memory_mb", 0) or 0)
    except (TypeError, ValueError):
        explicit = 0
    if explicit > 0:
        return int(explicit * 1048576)
    try:
        if cache_mem_gb is None:
            cache_mem_gb = float(getattr(CFG.cache, "cache_mem_limit", 4))
        derived = int(float(cache_mem_gb) * 1024 ** 3 / 4)
    except (TypeError, ValueError):
        derived = 1024 ** 3
    return max(256 * 1048576, min(2 * 1024 ** 3, derived))


# Longest a read fallback waits for a tile's lock before serving the flat
# placeholder instead of the tile's own bytes (Tile.standin_bytes).
STANDIN_LOCK_WAIT_S = 0.25


def live_build_weight(width, height, mip):
    """Memory a live build of level ``mip`` holds while it runs.

    The RGBA image plus its BC data and resize buffers: about 4.5 bytes per
    pixel (75 MB for a 4096 px level, 1.2 MB for 512 px).
    """
    w = max(1, int(width) >> int(mip))
    h = max(1, int(height) >> int(mip))
    return w * h * 9 // 2


# Resizable so the governor can widen or narrow live admission while
# streaming (live_settings.py), and weighted by each build's memory.
_live_tile_admission = ResizableGate(
    _live_tile_admission_limit,
    byte_budget=_live_build_memory_bytes(),
)

_read_ahead_executor = None
_read_ahead_executor_lock = threading.Lock()
_read_ahead_capacity = threading.BoundedSemaphore(2)
_exact_row_executor = None
_exact_row_executor_lock = threading.Lock()
_exact_row_capacity = threading.BoundedSemaphore(2)

_shutdown_requested = threading.Event()


def begin_shutdown(reason="shutdown"):
    """Signal shutdown and unblock queued/waiting chunk work immediately."""
    global _exact_row_executor
    _shutdown_requested.set()
    with _native_build_condition:
        _native_build_condition.notify_all()
    live_pressure_controller.notify_state_change()
    try:
        flight_runtime_gate.stop()
    except NameError:
        pass
    try:
        # Its jobs end ("shutdown") at once rather than at the next sweep.
        row_ahead_scheduler.wake()
    except NameError:
        pass
    with _exact_row_executor_lock:
        executor, _exact_row_executor = _exact_row_executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)
    try:
        chunk_getter.cancel_all_work(reason)
    except Exception:
        pass


def clear_shutdown_request():
    """Clear shutdown state for a subsequent run in the same process."""
    _shutdown_requested.clear()


def is_shutdown_requested() -> bool:
    return _shutdown_requested.is_set()


def _live_read_start():
    """Signal that a live tile read has started."""
    global _live_reads_in_progress
    with _live_reads_lock:
        _live_reads_in_progress += 1
    live_pressure_controller.live_read_start()


def _live_read_end():
    """Signal that a live tile read has finished."""
    global _live_reads_in_progress
    with _live_reads_lock:
        _live_reads_in_progress = max(0, _live_reads_in_progress - 1)
    live_pressure_controller.live_read_end()


def acquire_live_tile_slot(timeout: float, weight: int = 0) -> bool:
    """Bound complete live tile work before expensive tile state is created.

    ``weight`` is the memory the build will hold (:func:`live_build_weight`);
    pass the same value to :func:`release_live_tile_slot`.
    """
    started = time.monotonic()
    acquired = _live_tile_admission.acquire(blocking=False, weight=weight)
    if not acquired:
        # The governor's compute signal: live tiles queueing for admission.
        bump("live_admission_waits")
        acquired = _live_tile_admission.acquire(
            timeout=max(0.0, timeout), weight=weight
        )
    waited_ms = (time.monotonic() - started) * 1000.0
    record_stage(
        "tile.admission_wait",
        waited_ms,
        outcome="ok" if acquired else "timeout",
        details={"limit": _live_tile_admission.limit},
    )
    bump("live_admissions")
    return acquired


def release_live_tile_slot(weight: int = 0) -> None:
    try:
        _live_tile_admission.release(weight=weight)
    except ValueError:
        log.error("Live tile admission released without a matching acquire")


def is_live_building() -> bool:
    """Return True if live read pressure is high enough to pause prefetching."""
    return live_pressure_controller.is_under_pressure("build")


def has_live_pressure() -> bool:
    return live_pressure_controller.is_under_pressure("network")


_shared_flight_state_lock = threading.Lock()
_shared_flight_state_last_poll = 0.0
_shared_flight_state_allowed = False
_shared_flight_state_timestamp = 0.0
# Why the worker has no flight position, for the log (one line a minute
# while it lasts) and the flight_state_<reason> counters. A flight on
# 2026-11-25 had none for 25 minutes with nothing in the log to say why.
_FLIGHT_STATE_LOG_SECONDS = 60.0
_flight_state_reason = None
_flight_state_reason_logged_at = 0.0


def _note_flight_state(reason, state=None, now=None):
    """Record the outcome of a flight state sync: None when usable."""
    global _flight_state_reason, _flight_state_reason_logged_at
    now = time.monotonic() if now is None else now
    if reason is None:
        if _flight_state_reason is not None:
            log.info("Flight position from the parent available again")
        _flight_state_reason = None
        return
    try:
        bump(f"flight_state_{reason}")
    except Exception:
        pass
    if (
        reason != _flight_state_reason
        or now - _flight_state_reason_logged_at >= _FLIGHT_STATE_LOG_SECONDS
    ):
        detail = ""
        if isinstance(state, dict):
            try:
                age = time.time() - float(state.get("timestamp", 0.0))
                detail = (
                    f" (age {age:.1f} s, connected={state.get('connected')}, "
                    f"data_valid={state.get('data_valid')}, "
                    f"has_ever_connected={state.get('has_ever_connected')})"
                )
            except (TypeError, ValueError):
                pass
        log.info(f"No flight position from the parent: {reason}{detail}")
        _flight_state_reason_logged_at = now
    _flight_state_reason = reason


def _flight_state_problem(state, fresh):
    """Why a parent flight state cannot be used, or None."""
    if not isinstance(state, dict):
        return "missing"
    if not fresh:
        return "stale"
    if not state.get("connected"):
        return "not_connected"
    if not state.get("data_valid"):
        return "invalid"
    if not state.get("has_ever_connected"):
        return "never_connected"
    return None


def _sync_shared_flight_state() -> bool:
    """Refresh the worker-local tracker from the parent stats snapshot."""
    global _shared_flight_state_last_poll
    global _shared_flight_state_allowed
    global _shared_flight_state_timestamp

    if (
        getattr(datareftracker, "running", False)
        and
        getattr(datareftracker, "has_ever_connected", False)
        and getattr(datareftracker, "connected", False)
        and getattr(datareftracker, "data_valid", False)
    ):
        return True

    now = time.monotonic()
    with _shared_flight_state_lock:
        if now - _shared_flight_state_last_poll < 0.5:
            return _shared_flight_state_allowed
        _shared_flight_state_last_poll = now
        state = get_stat("flight_state")
        if not isinstance(state, dict):
            _shared_flight_state_allowed = False
            _note_flight_state("missing", state, now)
            return False
        try:
            state_timestamp = float(state.get("timestamp", 0.0))
            fresh = time.time() - state_timestamp <= 3.0
            _note_flight_state(_flight_state_problem(state, fresh), state, now)
            connected = bool(state.get("connected")) and fresh
            data_valid = bool(state.get("data_valid")) and fresh
            has_connected = bool(state.get("has_ever_connected"))
            with datareftracker._lock:
                datareftracker.has_ever_connected = (
                    datareftracker.has_ever_connected or has_connected
                )
                datareftracker.connected = connected
                datareftracker.data_valid = data_valid
                if connected and data_valid:
                    for name in (
                        "lat",
                        "lon",
                        "alt",
                        "hdg",
                        "spd",
                        "local_time_sec",
                        "pressure_alt",
                        "sun_pitch",
                    ):
                        setattr(datareftracker, name, float(state[name]))
                    track = state.get("track")
                    datareftracker.track = None if track is None else float(track)
                    for name in (
                        "turn_rate", "vertical_speed", "window_width", "fov_deg",
                    ):
                        if state.get(name) is not None:
                            setattr(datareftracker, name, float(state[name]))
                    datareftracker.scenery_loading = bool(
                        state.get("scenery_loading")
                    )
            if (
                connected
                and data_valid
                and state_timestamp > _shared_flight_state_timestamp
            ):
                datareftracker.flight_averager.add_sample(
                    lat=float(state["lat"]),
                    lon=float(state["lon"]),
                    alt_ft=float(state["alt"]) * 3.28084,
                    hdg=datareftracker.path_track(),
                    spd=float(state["spd"]),
                )
                _shared_flight_state_timestamp = state_timestamp
            _shared_flight_state_allowed = bool(
                connected and data_valid and has_connected
            )
        except (KeyError, TypeError, ValueError) as exc:
            _shared_flight_state_allowed = False
            _note_flight_state(f"malformed_{type(exc).__name__.lower()}", state, now)
        return _shared_flight_state_allowed


class FlightRuntimeGate:
    """One condition and one watcher for all speculative flight-start waits."""

    def __init__(self, state_reader, poll_interval=0.5):
        self._state_reader = state_reader
        self._poll_interval = max(0.1, float(poll_interval))
        self._condition = threading.Condition()
        self._allowed = False
        self._generation = 0
        self._stop = threading.Event()
        self._watcher = None

    @property
    def generation(self):
        with self._condition:
            return self._generation

    def _ensure_started(self):
        allowed = bool(self._state_reader())
        with self._condition:
            if allowed != self._allowed:
                self._allowed = allowed
                self._generation += 1
            if self._watcher is not None and self._watcher.is_alive():
                return
            self._stop.clear()
            self._watcher = threading.Thread(
                target=self._watch,
                name="FlightRuntimeGate",
                daemon=True,
            )
            self._watcher.start()

    def _watch(self):
        while not self._stop.is_set() and not is_shutdown_requested():
            self.notify_state_change()
            self._stop.wait(self._poll_interval)
        with self._condition:
            self._condition.notify_all()

    def is_allowed(self):
        self._ensure_started()
        with self._condition:
            return self._allowed

    def wait_until_allowed(self, stop_event):
        self._ensure_started()
        with self._condition:
            while (
                not self._allowed
                and not stop_event.is_set()
                and not self._stop.is_set()
                and not is_shutdown_requested()
            ):
                self._condition.wait()
            return bool(self._allowed and not stop_event.is_set())

    def notify_state_change(self):
        allowed = bool(self._state_reader())
        with self._condition:
            if allowed != self._allowed:
                self._allowed = allowed
                self._generation += 1
            self._condition.notify_all()

    def stop(self):
        self._stop.set()
        with self._condition:
            self._condition.notify_all()


flight_runtime_gate = FlightRuntimeGate(_sync_shared_flight_state)


def _prefetch_switched_on() -> bool:
    enabled = getattr(CFG.autoortho, "prefetch_enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.lower().strip() in ("true", "1", "yes", "on")
    return bool(enabled)


def is_flight_runtime_allowed() -> bool:
    return bool(_prefetch_switched_on() and flight_runtime_gate.is_allowed())


def is_load_ahead_allowed(consume_token=False) -> bool:
    """The ``.ter`` load-ahead (``load_ahead_warm``), on the loading screen too.

    Other prefetch guesses where the aircraft goes, so it waits for the
    flight. This is not a guess: X-Plane opened the ``.ter`` files of the
    scenery it is loading and reads their textures 20 to 45 s later. Held
    back until the flight, its jobs on ref1 arrived after the loading screen,
    when X-Plane had built those textures itself (873 s of waits there;
    OrthoStreamXP, which builds them on the ``.ter`` open, 19 s; 2026-12-09).
    Live reads still go first: under network pressure it takes the same
    share as imminent prefetch in flight.
    """
    return bool(
        _prefetch_switched_on()
        and (
            not live_pressure_controller.is_under_pressure("network")
            or live_pressure_controller.allow_imminent(consume=consume_token)
        )
    )


def is_prefetch_runtime_allowed(imminent=False, consume_token=False) -> bool:
    """Allow speculative work only after X-Plane has entered the flight."""
    return bool(
        is_flight_runtime_allowed()
        and (
            not live_pressure_controller.is_under_pressure("network")
            or (
                imminent
                and live_pressure_controller.allow_imminent(
                    consume=consume_token
                )
            )
        )
    )


def _prefetch_allowed_for(obj, *, consume_token=False):
    if getattr(obj, "prefetch_load_ahead", False) is True and not is_flight_runtime_allowed():
        return is_load_ahead_allowed(consume_token=consume_token)
    imminent = bool(getattr(obj, "prefetch_imminent", False))
    try:
        return is_prefetch_runtime_allowed(
            imminent=imminent,
            consume_token=consume_token,
        )
    except TypeError:
        return is_prefetch_runtime_allowed()


def _thread_budget_for(active: int) -> int:
    """Per-build OpenMP thread count given the number of active builds (including self).

    Divides CPU cores across active concurrent builds so total threads ~ cpu_count.
    Leave capacity for a second build. Explicit settings are capped by the
    worker's share; reservations enforce the sum, not only each call's size.
    """
    try:
        explicit = int(getattr(CFG.autoortho, 'native_pipeline_threads', 0))
        if explicit > 0:
            return min(explicit, _native_cpu_budget())
    except (ValueError, TypeError, AttributeError):
        pass

    return max(1, _native_cpu_budget() // max(2, active))


def _partial_build_threads_supported(native_dds) -> bool:
    check = getattr(native_dds, "partial_mipmap_supports_threads", None)
    try:
        return bool(check and check())
    except Exception:
        return False


def _partial_build_threads(chunk_count: int) -> int:
    """Threads one partial mm0 build reserves.

    A partial build covers a band of rows (32 chunks per 8192 px row), too
    little work for a full team: reserving the whole CPU let only one band
    build at a time, so every texture being read at full resolution queued
    behind the others. About eight chunks per thread keeps one band fast
    while several textures build side by side.
    """
    budget = _native_cpu_budget()
    override = os.environ.get("AO_PARTIAL_BUILD_THREADS")
    if override:
        try:
            return max(1, min(budget, int(override)))
        except ValueError:
            pass
    return max(1, min(budget // 2 or 1, -(-chunk_count // 8)))


class _BackgroundBuildDeferred(Exception):
    """Raised when speculative DDS work should yield to live X-Plane requests."""


class _native_build_context:
    """``__enter__`` returns the per-build OpenMP thread budget under the same lock
    that increments the active-build counter, so each build sees itself in the count."""
    def __init__(self, threads=None, *, priority=PRIORITY_LIVE, cap=None, urgent=None):
        self._requested_threads = threads
        self._priority = priority
        # An upper bound on the threads granted that, unlike ``threads``,
        # never makes the build wait for them.
        self._cap = cap
        # An Event: once set, the build waits as a live one (a read waits
        # for it: the row scheduler's builds).
        self._urgent = urgent

    def __enter__(self):
        global _active_native_builds, _active_native_thread_count, _peak_native_thread_count
        with _native_build_condition:
            budget = _native_cpu_budget()
            required = min(budget, max(1, self._requested_threads or 1))
            ticket = [self._priority, object()]
            urgent = self._urgent
            raised = False
            _native_build_waiters.append(ticket)
            _native_build_condition.notify_all()
            try:
                # Live reads precede speculative work. Equal priorities stay
                # FIFO so small builds cannot starve a full-team reservation.
                while True:
                    if (
                        urgent is not None
                        and ticket[0] > PRIORITY_LIVE
                        and urgent.is_set()
                    ):
                        ticket[0] = PRIORITY_LIVE
                        raised = True
                    if (
                        min(_native_build_waiters, key=lambda item: item[0]) is ticket
                        and budget - _active_native_thread_count >= required
                    ):
                        break
                    if is_shutdown_requested():
                        raise _BackgroundBuildDeferred("shutdown requested")
                    _native_build_condition.wait(0.1)
                if is_shutdown_requested():
                    raise _BackgroundBuildDeferred("shutdown requested")
                _active_native_builds += 1
                self._threads = min(
                    self._requested_threads or _thread_budget_for(_active_native_builds),
                    budget - _active_native_thread_count,
                )
                if self._cap:
                    self._threads = max(1, min(self._threads, int(self._cap)))
                _active_native_thread_count += self._threads
                if _active_native_thread_count > _peak_native_thread_count:
                    _peak_native_thread_count = _active_native_thread_count
            finally:
                _native_build_waiters.remove(ticket)
                _native_build_condition.notify_all()
        if raised:
            bump("native_build_slot_raised_for_read")
        return self._threads

    def __exit__(self, *exc):
        global _active_native_builds, _active_native_thread_count
        with _native_build_condition:
            _active_native_builds -= 1
            _active_native_thread_count -= self._threads
            _native_build_condition.notify_all()
        released = _settle_native_team(self._threads)
        _count_native_build(self._threads, self._priority, released)
        return False


# OpenMP worker threads that calling threads keep (see _settle_native_team).
_native_team_lock = threading.Lock()
# ``workers``: what this thread keeps. Not a table by thread id: an id is used
# again once its thread has exited, and the new thread passed for the keeper.
_native_team_mine = threading.local()
_native_team_kept = 0


def _settle_native_team(threads):
    """Free this thread's OpenMP team unless it is one of the few that keep one.

    libgomp keeps a team of worker threads for every thread that ran a
    parallel region, until that thread exits (on Windows, not even then).
    Builds run on many long-lived threads, so each kept a team: the mount
    worker grew from about 160 threads to 634 while a flight loaded and
    stayed near 470. Threads keep teams of up to a quarter of the CPU budget,
    since a new team costs 0.3 to 1 ms a build, until the kept teams add up
    to one budget; every other thread frees its team when its build ends.
    The cap keeps one wide build from taking the whole share. A keeper's
    share is handed on only when its team is freed: the teams of keepers
    that exit are not freed on Windows.

    Returns how many worker threads the freed team had (0: none freed).

    The row scheduler's threads (RowAheadScheduler) always keep theirs:
    there are a few of them, they live as long as the process, and they
    build row after row, so a freed team was made again a moment later.
    Their teams count in the kept total, so the other threads keep fewer.
    """
    global _native_team_kept
    workers = max(0, int(threads or 1) - 1)
    budget = _native_cpu_budget()
    kept = getattr(_native_team_mine, "workers", None)
    if kept is not None and workers <= kept:
        return 0
    if getattr(_native_team_mine, "always_keep", False):
        with _native_team_lock:
            _native_team_kept += workers - (kept or 0)
            _native_team_mine.workers = workers
        return 0
    with _native_team_lock:
        grow = workers - (kept or 0)
        if workers <= max(1, budget // 4) and _native_team_kept + grow <= budget:
            _native_team_mine.workers = workers
            _native_team_kept += grow
            return 0
        if kept is not None:
            # Freed below, so its share can go to another thread.
            del _native_team_mine.workers
            _native_team_kept -= kept
    native = _get_native_dds()
    release = getattr(native, "release_thread_team", None)
    try:
        if release is not None and release():
            bump("native_teams_released")
            bump("native_team_workers_released", workers)
            return workers
    except Exception as exc:
        log.debug(f"Releasing this thread's OpenMP team failed: {exc}")
    return 0


# Native builds get no more threads than the images they build (the CPU row
# of the OrthoStreamXP gap plan). AO_NATIVE_THREADS_BY_WORK=0: off.
NATIVE_THREADS_BY_WORK = os.environ.get("AO_NATIVE_THREADS_BY_WORK", "1").strip() != "0"


def _threads_for_work(cap, chunk_count):
    """The thread cap of a native build of ``chunk_count`` images.

    ``cap``: the caller's own cap (None or 0: none). A thread decodes whole
    images, so threads beyond the image count only cost a team: on ref1
    7,046 builds of 16 images or fewer ran on 14 threads, 5,685 of them
    single-image builds, and many teams were freed and made again.
    """
    if not NATIVE_THREADS_BY_WORK:
        return cap
    try:
        work = max(1, int(chunk_count))
    except (TypeError, ValueError):
        return cap
    limit = int(cap) if cap else _native_cpu_budget()
    if work >= limit:
        return cap
    try:
        bump("native_threads_capped_by_work")
    except Exception:  # statistics only
        pass
    return work


def _count_native_build(threads, priority, released):
    """Native builds and their threads (the average team size), and the
    teams freed after them by the build's priority: live (X-Plane waits for
    it, read-ahead included) or background (prefetch, the level builder,
    repairs)."""
    try:
        counts = {
            "native_builds": 1,
            "native_build_threads_total": max(1, int(threads or 1)),
        }
        if released:
            lane = "live" if priority < PRIORITY_PREFETCH else "background"
            counts[f"native_teams_released_{lane}"] = 1
        bump_many(counts)
    except Exception as exc:  # statistics only
        log.debug(f"Native build count failed: {exc}")


def _defer_background_build_if_live(tile=None):
    if (
        live_pressure_controller.is_under_pressure("build")
        and not getattr(tile, '_is_live', False)
    ):
        raise _BackgroundBuildDeferred("live read active")


def _get_progressive_executor(max_workers=None):
    """Get or create the shared progressive tile executor.

    Pool size is based on system capabilities (CPU count and decode limit),
    not on the first caller's chunk count. The max_workers parameter is
    accepted for API compatibility but only used as a fallback.
    """
    global _progressive_executor, _read_ahead_executor
    if _progressive_executor is None:
        with _progressive_executor_lock:
            if _progressive_executor is None:
                workers = min(CURRENT_CPU_COUNT, _MAX_DECODE)
                _progressive_executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=workers,
                    thread_name_prefix="ao-progressive"
                )
    return _progressive_executor


def _get_read_ahead_executor():
    global _read_ahead_executor
    if _read_ahead_executor is None:
        with _read_ahead_executor_lock:
            if _read_ahead_executor is None:
                _read_ahead_executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=2,
                    thread_name_prefix="ao-row-ahead",
                )
    return _read_ahead_executor


def _env_int(name, default, low, high):
    try:
        value = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        value = default
    return max(low, min(high, value))


# ---------------------------------------------------------------------------
# Windows timer tick and the GIL (OrthoStreamXP gap plan, second round, item 3)
# ---------------------------------------------------------------------------
# Windows ends a wait with a timeout on its timer tick, 15.6 ms unless the
# process asks for a finer one. Python hands the GIL over that way: a thread
# back from a native call (a row build, a lock or image wait, an image store
# read) that finds another thread running Python waits for the GIL in steps
# of the 5 ms switch interval, each rounded up to the tick. Measured on the
# user's PC (2026-12-14, Python 3.14, a 1.5 ms call that releases the GIL,
# one other thread running Python): 15.5 ms at the default tick, 6.5 ms with
# a 1 ms tick, 2.0 ms with a 1 ms tick and a 1 ms switch interval; with two
# such threads and four callers, p50 32 / p90 110 ms against 6 / 14 ms with
# a 1 ms tick and a 2 ms switch interval. On ref1 (2026-12-10) the reads that
# built a row had a floor at 15.5 ms and a second bump at 34.5 to 36 ms.
# AO_WINDOWS_TIMER_MS: the tick asked for (default 1; 0 leaves Windows'
# default). AO_GIL_SWITCH_MS: the GIL switch interval (default 2; 0 leaves
# Python's 5 ms). Both only on Windows. AO_GIL_PROBE=0 stops the probe below.
WINDOWS_TIMER_MS = _env_int("AO_WINDOWS_TIMER_MS", 1, 0, 15)
GIL_SWITCH_MS = _env_int("AO_GIL_SWITCH_MS", 2, 0, 50)
GIL_PROBE = os.environ.get("AO_GIL_PROBE", "1").strip() != "0"
_windows_timer_applied = False
_gil_probe_thread = None

# Upper bounds (ms) of the buckets of the row build and GIL histograms: 1 ms
# wide from 2 to 26 ms, so 17 ms tells from 24.
_MS_BUCKETS = (
    0.25, 0.5, 1, 1.5, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16,
    17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 28, 30, 32, 34, 36, 38, 40, 45,
    50, 60, 75, 100, 150, 250, 500, 1000,
)
_MS_BUCKET_LABELS = tuple(
    "lt" + (f"{bound:g}".replace(".", "_")) for bound in _MS_BUCKETS
)


def _ms_bucket(ms):
    """The histogram bucket of ``ms``: ``lt<bound>`` (``ge1000`` past the last)."""
    for bound, label in zip(_MS_BUCKETS, _MS_BUCKET_LABELS):
        if ms < bound:
            return label
    return "ge1000"


def _keep_timer_resolution_when_throttled():
    """Windows 11 may ignore the timer request of a process it throttles for
    power; ask it not to, for the timer only (PROCESS_POWER_THROTTLING_
    IGNORE_TIMER_RESOLUTION in the control mask, clear in the state)."""

    class _PowerThrottlingState(ctypes.Structure):
        _fields_ = [
            ("Version", ctypes.c_ulong),
            ("ControlMask", ctypes.c_ulong),
            ("StateMask", ctypes.c_ulong),
        ]

    kernel32 = ctypes.windll.kernel32
    state = _PowerThrottlingState(1, 0x4, 0)
    set_info = kernel32.SetProcessInformation
    set_info.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
    ]
    set_info.restype = ctypes.c_int
    # 4: ProcessPowerThrottling.
    return bool(set_info(
        kernel32.GetCurrentProcess(), 4, ctypes.byref(state),
        ctypes.sizeof(state),
    ))


def apply_windows_timer_settings():
    """Ask Windows for the finer tick and set the GIL switch interval (see
    above). Once per process, Windows only; called when the tile cache
    starts. Returns True when the tick was raised."""
    global _windows_timer_applied
    if _windows_timer_applied or sys.platform != "win32":
        return False
    _windows_timer_applied = True
    raised = False
    if WINDOWS_TIMER_MS > 0:
        try:
            _keep_timer_resolution_when_throttled()
        except Exception as exc:
            log.debug(f"Power throttling opt-out for the timer failed: {exc}")
        try:
            raised = ctypes.windll.winmm.timeBeginPeriod(WINDOWS_TIMER_MS) == 0
        except Exception as exc:
            log.debug(f"timeBeginPeriod({WINDOWS_TIMER_MS}) failed: {exc}")
    if GIL_SWITCH_MS > 0:
        sys.setswitchinterval(GIL_SWITCH_MS / 1000.0)
    log.info(
        "Windows timer tick %s, GIL switch interval %.1f ms",
        f"{WINDOWS_TIMER_MS} ms" if raised else "left at the default",
        sys.getswitchinterval() * 1000.0,
    )
    bump("windows_timer_raised" if raised else "windows_timer_default")
    if GIL_PROBE:
        _start_gil_probe()
    return raised


def _start_gil_probe():
    """Ten times a second, time one trivial native call that releases the
    GIL: the wait to get it back is what every thread back from a native
    call waits at that moment. Published as ``gil_probe_n``,
    ``gil_probe_us_total`` and ``gil_probe_hist_<bucket>`` (see
    ``_ms_bucket``): the next replay shows whether the tick fix held."""
    global _gil_probe_thread
    if _gil_probe_thread is not None or sys.platform != "win32":
        return
    probe = ctypes.windll.kernel32.GetCurrentThreadId

    def run():
        while not is_shutdown_requested():
            time.sleep(0.1)
            started = time.perf_counter()
            probe()
            seconds = time.perf_counter() - started
            try:
                bump_many({
                    "gil_probe_n": 1,
                    "gil_probe_us_total": int(seconds * 1e6),
                    f"gil_probe_hist_{_ms_bucket(seconds * 1000.0)}": 1,
                })
            except Exception:  # statistics only
                pass

    _gil_probe_thread = threading.Thread(target=run, name="ao-gil-probe", daemon=True)
    _gil_probe_thread.start()


# ---------------------------------------------------------------------------
# Sub-stage times of a mipmap-0 row build (_try_native_partial_mipmap_build)
# ---------------------------------------------------------------------------
# Stages (seconds summed per build):
#   join     waiting for another build of the same rows (begin_partial)
#   store    making the row's images: what is not in memory is read from the
#            image store here (ChunkGrid.ensure_rows)
#   queue    asking for missing images, the fallback warm and the rest of
#            the level (_read_ahead_level)
#   wait     waiting for the images
#   resolve  fallbacks for images that did not come
#   slot     waiting for a native build slot (_native_build_context)
#   native   the native call, as Python sees it: it includes taking the GIL
#            back afterwards
#   check    the painted-missing check (corrupt JPEGs)
#   commit   row results, manifests and the install into the texture
#   finish   the level made dense when complete, the complete-texture save
#   total    the whole call; work = total - join - wait - resolve - slot
_ROW_BUILD_HIST_STAGES = ("total", "native", "work")


class _RowBuildTimer:
    """The stage times of one row build, published once as STATS counters:

    * ``row_build_<lane>_n`` and ``row_build_<lane>_n_<outcome>``: builds;
    * ``row_build_<lane>_us_<stage>``: microseconds summed, and
      ``row_build_<lane>_n_<stage>``: builds that had the stage;
    * for builds that reached the native call,
      ``row_build_<lane>_hist_<stage>_<bucket>`` for the stages in
      ``_ROW_BUILD_HIST_STAGES`` (buckets: ``_ms_bucket``).

    Lanes: ``live`` (an X-Plane read builds its row), ``ahead`` (the row
    scheduler), ``background`` (prefetch and exact-row builds).
    """

    __slots__ = ("lane", "stages", "_started")

    def __init__(self, lane):
        self.lane = lane
        self.stages = {}
        self._started = time.perf_counter()

    def add(self, stage, seconds):
        self.stages[stage] = self.stages.get(stage, 0.0) + max(0.0, seconds)

    def publish(self, outcome):
        stages = dict(self.stages)
        total = time.perf_counter() - self._started
        stages["total"] = total
        stages["work"] = max(0.0, total - sum(
            stages.get(name, 0.0) for name in ("join", "wait", "resolve", "slot")
        ))
        prefix = f"row_build_{self.lane}"
        counts = {f"{prefix}_n": 1, f"{prefix}_n_{outcome}": 1}
        reached_native = "native" in stages
        for stage, seconds in stages.items():
            counts[f"{prefix}_us_{stage}"] = int(seconds * 1e6)
            counts[f"{prefix}_n_{stage}"] = 1
            if reached_native and stage in _ROW_BUILD_HIST_STAGES:
                counts[f"{prefix}_hist_{stage}_{_ms_bucket(seconds * 1000.0)}"] = 1
        try:
            bump_many(counts)
        except Exception as exc:  # statistics only
            log.debug(f"Row build timers failed: {exc}")


def _row_build_lane(priority, lane=None):
    if lane:
        return lane
    return "live" if priority == PRIORITY_LIVE else "background"


# ---------------------------------------------------------------------------
# Level rows built ahead of X-Plane's reads (OrthoStreamXP gap plan, second
# round, item 3)
# ---------------------------------------------------------------------------
# X-Plane reads mipmap 0 of an 8192 px texture in 1 MB pieces, one 32-image
# row a read, and asks for the next row about 0.1 ms after the last one is
# answered. Built one row per read, every read paid a row build: on ref1
# (2026-12-10) 9,858 flight reads at about 18 ms, 71 % of the flight reads
# over 10 ms. From an open's first read of the level, RowAheadScheduler
# builds the rest of it a few rows at a time, in read order, so the reads
# find their rows built or being built. Reads never wait for more than the
# one row they need (MipmapBuildCoordinator), so no read waits for a level.
#
# AO_ROW_AHEAD=0: off (one row built per read, with the one-row read-ahead
# of _maybe_schedule_read_ahead). AO_ROW_AHEAD_DEPTH: builds in flight per
# level (default 3). AO_ROW_AHEAD_MAX_LEAD: rows past X-Plane's last read a
# read's job builds (default 8, what is thrown away if X-Plane closes the
# texture there). AO_ROW_AHEAD_WINDOW: rows past the build whose images are
# asked for at the job's priority (default depth + 2; the rest of the level
# waits at PRIORITY_READ_AHEAD as before). AO_ROW_AHEAD_WORKERS: threads
# (default half the native CPU budget in row builds, 2 to 8; 4 on 32 CPUs).
# AO_ROW_AHEAD_KEEP_TEAMS=0: the threads free their OpenMP team after each
# build like any other. AO_ROW_TRIM=0: a read rebuilds the rows it spans that
# are built already (see MipmapBuildCoordinator.uncovered_span).
ROW_AHEAD = os.environ.get("AO_ROW_AHEAD", "1").strip() != "0"
ROW_AHEAD_DEPTH = _env_int("AO_ROW_AHEAD_DEPTH", 3, 1, 8)
ROW_AHEAD_MAX_LEAD = _env_int("AO_ROW_AHEAD_MAX_LEAD", 8, 1, 64)
ROW_AHEAD_WINDOW = _env_int("AO_ROW_AHEAD_WINDOW", ROW_AHEAD_DEPTH + 2, 1, 64)
ROW_AHEAD_KEEP_TEAMS = os.environ.get("AO_ROW_AHEAD_KEEP_TEAMS", "1").strip() != "0"
ROW_TRIM_COVERED = os.environ.get("AO_ROW_TRIM", "1").strip() != "0"
# Native build slots: after X-Plane's own reads, before everything else.
PRIORITY_ROW_AHEAD = PRIORITY_LIVE + 1
# A job a read started ends when X-Plane has not read the level for this long.
ROW_AHEAD_IDLE_S = 30.0
# The live download queue the one-row read-ahead may add to (images of this
# many rows): it gave up on any queued live work and never ran.
_READ_AHEAD_LIVE_QUEUE_ROWS = 4


def _read_sequence_step(state, startrow, endrow, now):
    """``(direction, sequential)`` after a read of rows ``startrow`` ..
    ``endrow``, given the last state of the level (a dict or None).

    Forward: the read ends past the last one and starts no later than the
    row after its end. X-Plane's 1 MB reads overlap one row (level 0 starts
    128 bytes into the file), so a read starting on the last one's end row
    counts; the old check wanted the row after it and never matched. A read
    inside the last one's rows (FUSE pieces of one read) keeps the count.
    """
    if state is None or now - state["timestamp"] > 2.0:
        return 0, 1
    last_start, last_end = state["start"], state["end"]
    if last_start <= startrow <= last_end + 1 and endrow > last_end:
        direction = 1
    elif last_start - 1 <= endrow <= last_end and startrow < last_start:
        direction = -1
    elif last_start <= startrow and endrow <= last_end:
        return state["direction"], state["sequential"]
    else:
        return 0, 1
    if direction == state["direction"]:
        return direction, state["sequential"] + 1
    return direction, 2


class LevelBuildJob:
    """One level of one tile built ahead by the RowAheadScheduler.

    For its owner: ``done`` (an Event, set when the job ends), ``wait()``,
    ``cancel()``, ``active``, ``end_reason`` and ``result()`` (rows by
    outcome: built, covered, taken, unbuilt, cancelled, ...). Everything
    else belongs to the scheduler and changes under its lock.
    """

    PENDING = 0    # its images not asked for at the job's priority yet
    FETCHING = 1   # asked for; not all settled
    READY = 2      # every image settled: can be built
    BUILDING = 3
    DONE = 4

    def __init__(self, scheduler, tile, mipmap, rows, *, seq, priority,
                 chunk_priority, rest_priority, depth, window, max_lead,
                 follow_reads, reason, bytes_per_row, read_front, wait_seconds,
                 timeout_seconds=None):
        self._scheduler = scheduler
        self.tile = tile
        self.mipmap = int(mipmap)
        self.seq = seq
        self.priority = priority
        self.chunk_priority = chunk_priority
        self.rest_priority = rest_priority
        self.depth = max(1, int(depth))
        self.window = max(1, int(window))
        self.max_lead = max_lead
        self.follow_reads = bool(follow_reads)
        self.reason = reason
        self.bytes_per_row = bytes_per_row
        self.wait_seconds = wait_seconds
        self.order = list(rows)
        self.cursor = 0  # rows before it in ``order`` are all done
        self.state = dict.fromkeys(self.order, self.PENDING)
        self.left = len(self.order)
        self.outcome = {}
        self.fetch_left = {}
        self.fetch_chunks = {}
        self.in_flight = 0
        self.prepared = self.mipmap != 0
        self.read_front = read_front if read_front is not None else -1
        self.read_rows = set()
        self.last_read = time.monotonic()
        self.expires_at = (
            self.last_read + float(timeout_seconds) if timeout_seconds else None
        )
        self.end_reason = None
        self.done = threading.Event()
        # Rows being built: set when a read waits for the build, which then
        # takes a native build slot as a live read would.
        self.urgent = {}

    def urgent_event(self, row):
        with self._scheduler._cond:
            return self.urgent.get(row)

    @property
    def active(self):
        return not self.done.is_set()

    def wait(self, timeout=None):
        """Wait for the job to end; True once it has."""
        return self.done.wait(timeout)

    def cancel(self, reason="cancelled"):
        """Stop building: builds under way finish, the rest are dropped."""
        self._scheduler.cancel(self, reason)

    def result(self):
        with self._scheduler._cond:
            counts = {}
            for outcome in self.outcome.values():
                counts[outcome] = counts.get(outcome, 0) + 1
            return counts

    def __repr__(self):
        return (
            f"LevelBuildJob({getattr(self.tile, 'id', self.tile)}, mm{self.mipmap}, "
            f"{self.reason}, left={self.left}, in_flight={self.in_flight}, "
            f"end={self.end_reason})"
        )


class RowAheadScheduler:
    """Builds levels of tiles ahead of X-Plane, a few row builds at a time.

    One job per tile and level (``LevelBuildJob``). Its threads take, from
    the most urgent job with fewer than ``depth`` builds in flight (equal
    priorities: the one with fewest in flight, then the oldest), either a
    request for the images of the next rows of its window or the first row
    whose images have all settled. Rows are built in read order as their
    images allow; a row whose images are still coming holds no thread. A row
    a read builds first, or is building, is skipped. Builds commit exact
    rows only (as prefetch does): a row with an image missing is left to
    the read, which has the fallbacks. A job ends when its rows are done,
    its tile is closed or evicted, the level is complete, it is cancelled,
    and for a job a read started, when X-Plane closes the texture or stops
    reading it (``ROW_AHEAD_IDLE_S``).

    Entry points: ``build_level_ahead`` (a whole level, for the start warm),
    and the read path (``Tile._row_ahead_on_read``).
    """

    SWEEP_S = 0.25

    def __init__(self, workers=None):
        self._cond = threading.Condition()
        self._jobs = []
        self._threads = []
        self._workers = workers
        self._seq = itertools.count()
        self._stopped = False

    # -- public ---------------------------------------------------------

    def worker_count(self):
        if self._workers:
            return int(self._workers)
        override = _env_int("AO_ROW_AHEAD_WORKERS", 0, 0, 16)
        if override > 0:
            return override
        per_build = max(1, _partial_build_threads(32))
        return max(2, min(8, (_native_cpu_budget() // 2) // per_build))

    def start(self, tile, mipmap, *, priority, first_row=0, chunk_priority=None,
              rest_priority=PRIORITY_READ_AHEAD, depth=None, window=None,
              max_lead=None, follow_reads=False, reason="level",
              read_front=None, wait_seconds=None, timeout_seconds=None):
        """The job building ``mipmap`` of ``tile`` from ``first_row``: a new
        one, or the one under way (made as urgent as this request). None
        when there is nothing to build or it cannot be built ahead."""
        if self._stopped or is_shutdown_requested():
            return None
        dds = getattr(tile, "dds", None)
        if (
            getattr(tile, "_closed", False)
            or dds is None
            or not 0 <= int(mipmap) < len(dds.mipmap_list)
            or dds.mipmap_list[mipmap].retrieved
        ):
            return None
        if mipmap == 0:
            native = _get_native_dds()
            if native is None or not hasattr(native, "build_partial_mipmap"):
                return None
            coordinator = tile._get_mipmap_build_coordinator(0)
            covered = coordinator.covered_snapshot()
            total = coordinator.total_rows
            rows = [
                row for row in range(max(0, int(first_row)), total)
                if row not in covered
            ]
            bytes_per_row = dds.mipmap_list[0].length // total
        else:
            rows = [0]  # one unit: the whole level, by get_mipmap
            bytes_per_row = 0
        if not rows:
            return None
        if chunk_priority is None:
            chunk_priority = priority
        with self._cond:
            existing = self._jobs_of(tile).get(mipmap)
            if existing is not None and existing.end_reason is None:
                self._merge_locked(existing, priority, chunk_priority, follow_reads, max_lead)
                return existing
        if mipmap == 0:
            # The job queues the rest of the level from its own thread: the
            # read that started it does not read ~1,000 images from the
            # image store first (_read_ahead_level).
            grid = tile._get_chunk_grid(tile.max_zoom)
            with tile._lock:
                tile._read_ahead_zooms.add(grid.zoom)
        with self._cond:
            existing = self._jobs_of(tile).get(mipmap)
            if existing is not None and existing.end_reason is None:
                self._merge_locked(existing, priority, chunk_priority, follow_reads, max_lead)
                return existing
            job = LevelBuildJob(
                self, tile, mipmap, rows,
                seq=next(self._seq),
                priority=priority,
                chunk_priority=chunk_priority,
                rest_priority=rest_priority,
                depth=depth or ROW_AHEAD_DEPTH,
                window=window or ROW_AHEAD_WINDOW,
                max_lead=max_lead,
                follow_reads=follow_reads,
                reason=reason,
                bytes_per_row=bytes_per_row,
                read_front=read_front,
                wait_seconds=wait_seconds,
                timeout_seconds=timeout_seconds,
            )
            self._jobs_of(tile)[mipmap] = job
            self._jobs.append(job)
            self._ensure_workers_locked()
            self._cond.notify_all()
        bump_many({
            "row_ahead_jobs_started": 1,
            f"row_ahead_jobs_started_{reason}": 1,
            "row_ahead_rows_scheduled": len(rows),
            # The one-row read-ahead's counter, for scorecards that read it.
            "partial_rows_extra_scheduled": len(rows),
        })
        return job

    def note_read(self, tile, mipmap, startrow, endrow):
        """A live read of rows ``startrow`` .. ``endrow`` of ``mipmap``.

        None without a job under way. Otherwise how the read found the job's
        rows it is the first to read: ``ready`` (built ahead), ``waited``
        (being built: the read waits for that build), ``unbuilt`` (not
        built yet: the read builds it, and the job leaves it), the worst of
        them, or ``""`` when none of its rows are the job's.
        """
        counts = {}
        found = set()
        raised = False
        with self._cond:
            job = self._jobs_of(tile).get(mipmap)
            if job is None or job.end_reason is not None:
                return None
            job.last_read = time.monotonic()
            for row in range(int(startrow), int(endrow) + 1):
                state = job.state.get(row)
                if state is None or row in job.read_rows:
                    continue
                job.read_rows.add(row)
                if state == job.DONE:
                    if job.outcome.get(row) == "built":
                        found.add("ready")
                        counts["row_ahead_rows_read_ready"] = counts.get("row_ahead_rows_read_ready", 0) + 1
                elif state == job.BUILDING:
                    found.add("waited")
                    counts["row_ahead_rows_read_waited"] = counts.get("row_ahead_rows_read_waited", 0) + 1
                    urgent = job.urgent.get(row)
                    if urgent is not None and not urgent.is_set():
                        urgent.set()
                        raised = True
                else:
                    found.add("unbuilt")
                    counts["row_ahead_rows_read_unbuilt"] = counts.get("row_ahead_rows_read_unbuilt", 0) + 1
                    job.state[row] = job.DONE
                    job.outcome[row] = "read"
                    job.left -= 1
                    job.fetch_left.pop(row, None)
                    job.fetch_chunks.pop(row, None)
            if endrow > job.read_front:
                job.read_front = int(endrow)
            lead = 0
            row = int(endrow) + 1
            while job.outcome.get(row) == "built":
                lead += 1
                row += 1
            if job.left <= 0 and job.in_flight == 0:
                self._end_locked(job, "finished", counts)
            self._cond.notify_all()  # the lead may let more rows go
        if raised:
            # The build may be waiting for a slot behind live reads.
            with _native_build_condition:
                _native_build_condition.notify_all()
        if found:
            counts["row_ahead_lead_rows_total"] = lead
            counts["row_ahead_lead_samples"] = 1
            counts[f"row_ahead_lead_b{min(lead, 8)}"] = 1
            if "ready" in found:
                counts["partial_read_ahead_rows_consumed"] = counts.get(
                    "row_ahead_rows_read_ready", 0
                )
        if counts:
            bump_many(counts)
        for kind in ("unbuilt", "waited", "ready"):
            if kind in found:
                return kind
        return ""

    def job_for(self, tile, mipmap):
        """The job under way for ``mipmap`` of ``tile``, or None."""
        with self._cond:
            job = self._jobs_of(tile).get(mipmap)
            return job if job is not None and job.end_reason is None else None

    def cancel(self, job, reason="cancelled"):
        counts = {}
        with self._cond:
            if job.end_reason is None:
                self._end_locked(job, reason, counts)
            self._cond.notify_all()
        if counts:
            bump_many(counts)

    def cancel_tile(self, tile, reason="closed"):
        with self._cond:
            jobs = [job for job in self._jobs_of(tile).values() if job.end_reason is None]
        for job in jobs:
            self.cancel(job, reason)

    def active_jobs(self, reason=None):
        """Jobs under way (of one ``reason`` only, when given)."""
        with self._cond:
            return sum(
                1 for job in self._jobs
                if job.end_reason is None and (reason is None or job.reason == reason)
            )

    def wake(self):
        """Let the threads look at their jobs now (shutdown, a tile gone)."""
        with self._cond:
            self._cond.notify_all()

    def stop(self):
        """End every job and the threads, for good (tests)."""
        with self._cond:
            self._stopped = True
            for job in list(self._jobs):
                if job.end_reason is None:
                    self._end_locked(job, "shutdown", {})
            self._cond.notify_all()
        for thread in list(self._threads):
            if thread is not threading.current_thread():
                thread.join(timeout=2.0)

    # -- under the lock ---------------------------------------------------

    @staticmethod
    def _jobs_of(tile):
        jobs = getattr(tile, "_row_ahead_jobs", None)
        if jobs is None:
            jobs = tile._row_ahead_jobs = {}
        return jobs

    @staticmethod
    def _merge_locked(job, priority, chunk_priority, follow_reads, max_lead):
        job.priority = min(job.priority, priority)
        job.chunk_priority = min(job.chunk_priority, chunk_priority)
        if not follow_reads:
            # A whole-level request: no lead behind X-Plane's reads.
            job.follow_reads = False
            job.max_lead = max_lead

    def _ensure_workers_locked(self):
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        while len(self._threads) < self.worker_count():
            thread = threading.Thread(
                target=self._run,
                name=f"ao-level-rows-{len(self._threads)}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def _end_reason_locked(self, job, now):
        if self._stopped or is_shutdown_requested():
            return "shutdown"
        tile = job.tile
        dds = getattr(tile, "dds", None)
        if getattr(tile, "_closed", False) or dds is None:
            return "closed"
        if job.left <= 0 and job.in_flight == 0:
            return "finished"
        try:
            if dds.mipmap_list[job.mipmap].retrieved:
                return "level_done"
        except (AttributeError, IndexError):
            return "closed"
        if job.follow_reads:
            if getattr(tile, "refs", 0) <= 0:
                return "released"
            if now - job.last_read > ROW_AHEAD_IDLE_S:
                return "idle"
        if job.expires_at is not None and now > job.expires_at:
            return "timeout"
        return None

    def _end_locked(self, job, reason, counts):
        job.end_reason = reason
        dropped = 0
        for row, state in job.state.items():
            if state != job.DONE and state != job.BUILDING:
                job.state[row] = job.DONE
                job.outcome[row] = "cancelled"
                job.left -= 1
                dropped += 1
        job.fetch_chunks.clear()
        job.fetch_left.clear()
        if reason != "finished":
            counts[f"row_ahead_jobs_ended_{reason}"] = 1
        if dropped:
            counts["row_ahead_rows_cancelled"] = dropped
        if job.in_flight == 0:
            self._retire_locked(job, counts)

    def _retire_locked(self, job, counts):
        if job in self._jobs:
            self._jobs.remove(job)
            counts["row_ahead_jobs_finished" if job.end_reason == "finished"
                   else "row_ahead_jobs_cancelled"] = 1
        jobs = self._jobs_of(job.tile)
        if jobs.get(job.mipmap) is job:
            del jobs[job.mipmap]
        job.done.set()

    def _pick_locked(self, now, counts):
        """The next task, or None: ``("request", job, rows, prepare)`` or
        ``("build", job, row)``. Ends the jobs that should end."""
        for job in list(self._jobs):
            if job.end_reason is None:
                reason = self._end_reason_locked(job, now)
                if reason is not None:
                    self._end_locked(job, reason, counts)
        candidates = sorted(
            (job for job in self._jobs
             if job.end_reason is None and job.in_flight < job.depth),
            key=lambda job: (job.priority, job.in_flight, job.seq),
        )
        for job in candidates:
            task = self._task_for_locked(job)
            if task is not None:
                job.in_flight += 1
                counts["row_ahead_dispatches"] = counts.get("row_ahead_dispatches", 0) + 1
                counts["row_ahead_inflight_total"] = (
                    counts.get("row_ahead_inflight_total", 0) + job.in_flight
                )
                return task
        return None

    def _task_for_locked(self, job):
        if job.mipmap != 0:
            row = job.order[0]
            if job.state[row] == job.PENDING:
                job.state[row] = job.BUILDING
                return ("build", job, row)
            return None
        limit = job.read_front + job.max_lead if job.max_lead else None
        request = []
        ready = None
        seen = 0
        order = job.order
        while job.cursor < len(order) and job.state[order[job.cursor]] == job.DONE:
            job.cursor += 1
        for index in range(job.cursor, len(order)):
            row = order[index]
            state = job.state[row]
            if state == job.DONE:
                continue
            if (limit is not None and row > limit) or seen >= job.window:
                break
            seen += 1
            if state == job.PENDING:
                request.append(row)
            elif state == job.FETCHING and self._settled_locked(job, row):
                job.state[row] = state = job.READY
            if state == job.READY and ready is None:
                ready = row
        if request or not job.prepared:
            for row in request:
                job.state[row] = job.FETCHING
            prepare = not job.prepared
            job.prepared = True
            return ("request", job, request, prepare)
        if ready is not None:
            job.state[ready] = job.BUILDING
            job.urgent[ready] = threading.Event()
            job.fetch_chunks.pop(ready, None)
            job.fetch_left.pop(ready, None)
            return ("build", job, ready)
        return None

    @staticmethod
    def _settled_locked(job, row):
        """A backstop for images whose ready event cannot call back."""
        chunks = job.fetch_chunks.get(row)
        return chunks is not None and all(chunk.ready.is_set() for chunk in chunks)

    # -- threads ----------------------------------------------------------

    def _run(self):
        if ROW_AHEAD_KEEP_TEAMS:
            _native_team_mine.always_keep = True
        while True:
            counts = {}
            with self._cond:
                if self._stopped:
                    return
                task = self._pick_locked(time.monotonic(), counts)
                if task is None and not counts:
                    self._cond.wait(self.SWEEP_S if self._jobs else 5.0)
                    continue
            if counts:
                bump_many(counts)
            if task is not None:
                self._execute(task)

    def _execute(self, task):
        kind, job = task[0], task[1]
        outcome = None
        try:
            if kind == "request":
                self._request(job, task[2], task[3])
            else:
                outcome = job.tile._build_level_unit(job, task[2])
        except _BackgroundBuildDeferred:
            outcome = "deferred"
        except Exception as exc:
            log.debug(f"Row ahead {kind} for {job} failed: {exc}")
            outcome = "error"
        counts = {}
        with self._cond:
            job.in_flight -= 1
            if kind == "request" and outcome == "error":
                # Not asked again (that could fail for good): the reads
                # build these rows.
                for row in task[2]:
                    if job.state.get(row) == job.FETCHING:
                        job.state[row] = job.DONE
                        job.outcome[row] = "error"
                        job.left -= 1
                counts["row_ahead_request_errors"] = 1
            if kind == "build":
                row = task[2]
                job.urgent.pop(row, None)
                if job.state.get(row) == job.BUILDING:
                    job.state[row] = job.DONE
                    job.outcome[row] = outcome or "unbuilt"
                    job.left -= 1
                counts[f"row_ahead_rows_{outcome or 'unbuilt'}"] = 1
            if job.end_reason is not None:
                if job.in_flight == 0:
                    self._retire_locked(job, counts)
            elif job.left <= 0 and job.in_flight == 0:
                self._end_locked(job, "finished", counts)
            self._cond.notify_all()
        if counts:
            bump_many(counts)

    def _request(self, job, rows, prepare):
        """Ask for the images of ``rows`` at the job's priority and watch
        them; on the job's first request, the rest of the level too."""
        tile = job.tile
        grid = tile._get_chunk_grid(tile.max_zoom - job.mipmap)
        if grid.closed:
            return
        asked = 0
        for row in rows:
            chunks = grid.ensure_rows(row, row)
            asked += tile._request_row_images(chunks, job.chunk_priority)
            self._watch(job, row, chunks)
        if prepare and job.order:
            after = max(rows) + 1 if rows else job.order[0]
            if after < grid.height:
                tile._queue_level_rows(grid, after, job.rest_priority)
        if asked:
            bump("row_ahead_images_asked", asked)

    def _watch(self, job, row, chunks):
        pending = [chunk for chunk in chunks if not chunk.ready.is_set()]
        with self._cond:
            if job.state.get(row) != job.FETCHING:
                return
            if not pending:
                job.state[row] = job.READY
                self._cond.notify()
                return
            job.fetch_left[row] = len(pending)
            job.fetch_chunks[row] = chunks
        for chunk in pending:
            add_callback = getattr(chunk.ready, "add_callback", None)
            if add_callback is not None:
                add_callback(lambda _event=None, row=row: self._settled(job, row))

    def _settled(self, job, row):
        """An image of ``row`` settled (on the thread that settled it)."""
        with self._cond:
            left = job.fetch_left.get(row)
            if left is None or job.state.get(row) != job.FETCHING:
                return
            left -= 1
            job.fetch_left[row] = left
            if left <= 0:
                job.state[row] = job.READY
                job.fetch_left.pop(row, None)
                job.fetch_chunks.pop(row, None)
                self._cond.notify()


row_ahead_scheduler = RowAheadScheduler()


def build_level_ahead(tile, mipmap, *, priority, chunk_priority=None,
                      first_row=0, depth=None, rest_priority=PRIORITY_READ_AHEAD,
                      wait_seconds=None, timeout_seconds=None, reason="level"):
    """Build all of ``mipmap`` of ``tile`` ahead of X-Plane's reads, in
    parallel, at ``priority``. For the start warm (second round, item 5).

    Returns the ``LevelBuildJob`` (its ``done`` event is set when it ends;
    ``wait()``, ``cancel()``, ``result()``), or None when the level is built
    already, the tile is closed, or the level cannot be built ahead.
    Asking again for a level under way returns its job, made as urgent as
    the new request.

    * Mipmap 0: its rows from ``first_row``, ``depth`` builds in flight
      (default ``ROW_AHEAD_DEPTH``), in row order as their images allow;
      the images of the next rows at ``chunk_priority`` (default
      ``priority``), the rest of the level's at ``rest_priority``. Rows
      with an image that did not come are left to the reads.
    * A coarser level: one ``Tile.get_mipmap`` call on a scheduler thread,
      with ``wait_seconds`` for its images (default the tile's maxwait).
      It builds from images, whatever the tile's cache file holds.

    ``timeout_seconds``: the job ends (``end_reason`` ``timeout``) when it
    is not done by then; rows whose images never settled are otherwise
    waited for as long as the tile stays.

    ``priority`` orders native build slots (PRIORITY_LIVE: X-Plane's reads
    go first at equal priority; PRIORITY_ROW_AHEAD: just after them) and
    the scheduler's jobs (lower first). The scheduler bounds the builds in
    flight over all jobs (``worker_count``); the caller bounds how many
    jobs it holds (``active_jobs(reason)``), e.g. about 8 heavy textures.
    The tile must stay in memory meanwhile: hold it (TileCacher.
    _hold_tile_for_build) and release it once ``done`` is set; the job ends
    by itself when the tile is closed or evicted.
    """
    return row_ahead_scheduler.start(
        tile,
        mipmap,
        priority=priority,
        first_row=first_row,
        chunk_priority=chunk_priority,
        rest_priority=rest_priority,
        depth=depth,
        follow_reads=False,
        reason=reason,
        wait_seconds=wait_seconds,
        timeout_seconds=timeout_seconds,
    )


# Track average fetch times
tile_stats = StatTracker(20, 12)
mm_stats = StatTracker(0, 5)
partial_stats = StatTracker()

# Track FULL tile creation duration (download + compose + compress)
# This is the key metric for tuning tile_time_budget
tile_creation_stats = StatTracker(0, 5, default=0, maxlen=50)

stats_batcher = None


def _ensure_stats_batcher():
    global stats_batcher
    if stats_batcher is None:
        try:
            # Create when a remote store is bound (either via env or parent bind)
            if getattr(STATS, "_remote", None) is not None or os.getenv("AO_STATS_ADDR"):
                # One flush a second (performance plan, item 2): the readers of these
                # counters (governor every 2 s, STATS log every 10 s, the Home
                # page) need nothing fresher, and a full buffer still flushes.
                stats_batcher = StatsBatcher(flush_interval=1.0, max_items=200)
                atexit.register(stats_batcher.stop)
        except Exception:
            stats_batcher = None


def bump(key, n=1):
    _ensure_stats_batcher()
    if stats_batcher:
        stats_batcher.add(key, n)
    else:
        inc_stat(key, n)


def bump_many(d: dict):
    _ensure_stats_batcher()
    if stats_batcher:
        stats_batcher.add_many(d)
    else:
        inc_many(d)


def _on_ram_brake_change(engaged, _free, _total):
    if engaged:
        bump("ram_brake_activations")


def _ram_brake_enabled():
    value = getattr(getattr(CFG, "guards", None), "ram_brake", True)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


# Pauses prefetch and background builds and shrinks the memory cache while
# the system is very low on free RAM (see ram_brake.py).
ram_brake = RamBrake(enabled=_ram_brake_enabled(), on_change=_on_ram_brake_change)


def _resolve_limits():
    try:
        return limits_module.from_config(CFG, hardware.basic())
    except Exception as exc:
        log.debug(f"Limits unavailable: {exc}")
        return None


_limits = _resolve_limits()


def _on_disk_brake_change(engaged, _free):
    if engaged:
        bump("disk_brake_activations")


def _disk_margin_bytes():
    try:
        margin_gb = float(getattr(CFG.scenery, "storage_safety_margin_gb", 2))
    except (TypeError, ValueError):
        margin_gb = 2.0
    return int(max(2.0, margin_gb) * 1024 ** 3)


# Lever values the parent publishes while streaming (live_settings.py).
live_settings = LiveSettings(CFG)


def _live_int(value, low, high):
    try:
        return max(low, min(high, int(float(value))))
    except (TypeError, ValueError):
        return None


def _on_live_admission(value):
    limit = _live_int(value, 1, 256)
    if limit is not None:
        _live_tile_admission.resize(limit)


def _on_live_background_workers(value):
    workers = _live_int(value, 1, 16)
    if workers is not None and background_dds_builder is not None:
        background_dds_builder.set_max_workers(workers)
    _resize_build_pools()


def _on_live_builders(value):
    if _live_int(value, 1, 32) is not None:
        _resize_build_pools()


def _on_live_build_interval(value):
    interval = _live_int(value, 50, 2000)
    if interval is not None and background_dds_builder is not None:
        background_dds_builder.set_build_interval(interval / 1000.0)


def _on_live_predictive_memory(value):
    megabytes = _live_int(value, 64, 65536)
    if megabytes is not None and background_dds_builder is not None:
        background_dds_builder.set_byte_budget_mb(megabytes)


def _on_live_cache_limit(value):
    try:
        TileCacher.cache_mem_lim = int(float(value) * 1024 ** 3)
        _live_tile_admission.set_byte_budget(_live_build_memory_bytes(value))
        _sync_decode_memory_limit()
    except (TypeError, ValueError):
        pass


def _sync_decode_memory_limit():
    """Match the native decode pool's limit to the live build memory budget.

    Builds hold their decoded chunks until they compose them, so a limit
    below what live admission lets in made builds wait at the pool, holding
    buffers and a build gate slot, and then allocate past it anyway.
    """
    native = _get_native_dds()
    setter = getattr(native, "set_decode_build_memory", None)
    if setter is None:
        return
    try:
        setter(_live_tile_admission.byte_budget)
    except Exception as exc:
        log.debug(f"Setting the decode pool's limit failed: {exc}")


def _on_live_prefetch(_value):
    spatial_prefetcher._load_config()


def _on_live_cpu_threads(value):
    global _live_cpu_threads
    threads = _live_int(value, 0, 4096)
    if threads is not None:
        _live_cpu_threads = threads


def _on_live_ram_gb(value):
    global _ram_limit_bytes
    try:
        gb = float(value)
    except (TypeError, ValueError):
        return
    _ram_limit_bytes = (
        int((gb - limits_module.APP_OVERHEAD_GB) * 1024 ** 3) if gb > 0 else None
    )
    _resize_build_pools()     # the buffers' RAM share changed


for _name, _hook in (
    ("autoortho.live_tile_admission", _on_live_admission),
    ("autoortho.background_builder_workers", _on_live_background_workers),
    ("autoortho.live_builder_concurrency", _on_live_builders),
    ("autoortho.predictive_dds_build_interval_ms", _on_live_build_interval),
    ("autoortho.predictive_dds_memory_mb", _on_live_predictive_memory),
    ("cache.cache_mem_limit", _on_live_cache_limit),
    ("autoortho.prefetch_lookahead", _on_live_prefetch),
    ("autoortho.prefetch_radius_nm", _on_live_prefetch),
    ("autoortho.prefetch_max_chunks", _on_live_prefetch),
    ("autoortho.prefetch_interval", _on_live_prefetch),
    ("limits.cpu_threads", _on_live_cpu_threads),
    ("limits.ram_gb", _on_live_ram_gb),
):
    live_settings.on_change(_name, _hook)


# Stops new cache writes while the cache drive is nearly full (ram_brake.py).
disk_brake = DiskBrake(
    getattr(getattr(CFG, "paths", None), "cache_dir", ""),
    _disk_margin_bytes(),
    enabled=_ram_brake_enabled(),
    on_change=_on_disk_brake_change,
)
# AutoOrtho's workers may use the RAM limit minus the app's own share.
_ram_limit_bytes = (
    int((_limits.ram_gb - limits_module.APP_OVERHEAD_GB) * 1024 ** 3)
    if _limits is not None and _limits.ram_gb
    else None
)


def get_tile_creation_stats():
    """
    Get tile creation statistics for monitoring and tuning.
    
    Returns a dictionary with:
    - count: Number of tiles created
    - avg_time_s: Average creation time in seconds
    - avg_time_by_mipmap: Dict of mipmap level -> average time in seconds
    - averages: Rolling averages from tile_creation_stats (last 50 samples per mipmap)
    
    This is useful for tuning tile_time_budget - the average creation time
    gives a good baseline for how long tiles actually take to create.
    """
    result = {
        'count': 0,
        'avg_time_s': 0.0,
        'avg_time_by_mipmap': {},
        'averages': {},
    }
    
    try:
        # Get rolling averages from StatTracker (recent samples)
        result['averages'] = dict(tile_creation_stats.averages)
        
    except Exception as e:
        log.debug(f"get_tile_creation_stats error: {e}")
    
    return result


def log_tile_creation_summary():
    """Log a summary of tile creation statistics."""
    stats = get_tile_creation_stats()
    if stats['count'] > 0:
        log.info(f"TILE CREATION STATS: {stats['count']} tiles created, "
                f"avg time: {stats['avg_time_s']:.2f}s")
        if stats['avg_time_by_mipmap']:
            mm_str = ", ".join(f"MM{k}: {v:.2f}s" for k, v in sorted(stats['avg_time_by_mipmap'].items()))
            log.info(f"  Per-mipmap averages: {mm_str}")
        if stats['averages']:
            recent_str = ", ".join(f"MM{k}: {v:.2f}s" for k, v in sorted(stats['averages'].items()) if v > 0)
            if recent_str:
                log.info(f"  Recent averages (last 50): {recent_str}")


seasons_enabled = CFG.seasons.enabled

if seasons_enabled:
    try:
        from autoortho.aoseasons import AoSeasonCache
    except ImportError:
        from aoseasons import AoSeasonCache
    ao_seasons = AoSeasonCache(CFG.paths.cache_dir)

    # Per-DSF tile locks to serialize .si generation across threads
    _season_lock_map = {}
    _season_lock_map_lock = threading.Lock()

    def _season_tile_key_from_rc(row: int, col: int, zoom: int) -> str:
        # Compute DSF base name used by AoDsfSeason (e.g., +37-122)
        lon = col / pow(2, zoom) * 360 - 180
        n = math.pi - 2 * math.pi * row / pow(2, zoom)
        lat = 180 / math.pi * math.atan(0.5 * (math.exp(n) - math.exp(-n)))
        lat_i = math.floor(lat)
        lon_i = math.floor(lon)
        return f"{lat_i:+03d}{lon_i:+04d}"

    def _get_season_lock(key: str) -> threading.Lock:
        with _season_lock_map_lock:
            lock = _season_lock_map.get(key)
            if lock is None:
                lock = threading.Lock()
                _season_lock_map[key] = lock
            return lock

    def season_saturation_locked(row: int, col: int, zoom: int, day: Optional[int] = None) -> float:
        key = _season_tile_key_from_rc(row, col, zoom)
        lock = _get_season_lock(key)
        with lock:
            return ao_seasons.saturation(row, col, zoom, day)


def _seasons_at_build():
    """Seasons are baked into built images only when not applied at read time."""
    return seasons_enabled and not streaming_options.flag("read_time_colours")


def season_colour_table(row, col, zoom):
    """The RGB565 table that applies this tile's season as it is read, or None."""
    if not seasons_enabled or not streaming_options.flag("read_time_colours"):
        return None
    saturation = 0.01 * season_saturation_locked(row, col, zoom)
    if saturation >= 1.0:
        return None
    # Rounded so nearby days share one cached table.
    return colour_table.saturation_table(round(saturation, 3))


def _is_jpeg(dataheader):
    # FFD8FF identifies image as a JPEG
    if dataheader[:3] == b'\xFF\xD8\xFF':
        return True
    else:
        return False


def _gtile_to_quadkey(til_x, til_y, zoomlevel):
    """
    Translates Google coding of tiles to Bing Quadkey coding. 
    """
    quadkey=""
    temp_x=til_x
    temp_y=til_y    
    for step in range(1,zoomlevel+1):
        size=2**(zoomlevel-step)
        a=temp_x//size
        b=temp_y//size
        temp_x=temp_x-a*size
        temp_y=temp_y-b*size
        quadkey=quadkey+str(a+2*b)
    return quadkey


def _chunk_to_latlon(row: int, col: int, zoom: int) -> tuple:
    """
    Convert tile row/col/zoom to center lat/lon coordinates.
    Returns (lat, lon) in degrees.
    
    Uses official OSM/Web Mercator formula:
    n = 2 ^ zoom
    lon_deg = xtile / n * 360.0 - 180.0
    lat_rad = arctan(sinh(π * (1 - 2 * ytile / n)))
    lat_deg = lat_rad * 180.0 / π
    
    Note: Adds 0.5 to row/col to get tile CENTER instead of top-left corner.
    """
    n = 2.0 ** zoom
    # Use tile center by adding 0.5 to both coordinates
    lon = (col + 0.5) / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * (row + 0.5) / n)))
    lat = math.degrees(lat_rad)
    return (lat, lon)


def _haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Calculate great-circle distance between two points in meters using Haversine formula.
    """
    # Convert to radians
    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    
    # Haversine formula
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(dlon / 2) ** 2
    c = 2 * math.asin(math.sqrt(a))
    return EARTH_RADIUS_M * c


def _get_bool_config(section, name: str, default: bool) -> bool:
    """Read a boolean config value that may be stored as a string."""
    value = getattr(section, name, default)
    if isinstance(value, str):
        return value.lower().strip() in ('true', '1', 'yes', 'on')
    return bool(value)


def _calculate_spatial_priority(chunk_row: int, chunk_col: int, chunk_zoom: int, base_mipmap_priority: int) -> float:
    """
    Calculate priority based on:
    1. Distance from player
    2. Direction relative to movement vector (predictive)
    3. Base mipmap priority (detail level)
    
    Lower priority number = more urgent (fetched first).
    Returns priority as float.
    """
    # If no valid flight data, fall back to mipmap-only priority
    if not datareftracker.data_valid or not datareftracker.connected:
        return float(base_mipmap_priority)
    
    try:
        # Get player position and velocity
        player_lat = datareftracker.lat
        player_lon = datareftracker.lon
        player_hdg = datareftracker.hdg  # degrees, 0=N, 90=E, 180=S, 270=W
        player_spd = datareftracker.spd  # m/s

        chunk_lat, chunk_lon = _chunk_to_latlon(chunk_row, chunk_col, chunk_zoom)
        
        distance_m = _haversine_distance(player_lat, player_lon, chunk_lat, chunk_lon)
        
        distance_priority = min(100, distance_m / 100)  # 100m per priority point, max 100
        
        if player_spd > 5:  # Only use predictive if moving
            lat1_rad = math.radians(player_lat)
            lat2_rad = math.radians(chunk_lat)
            dlon_rad = math.radians(chunk_lon - player_lon)
            
            x = math.sin(dlon_rad) * math.cos(lat2_rad)
            y = math.cos(lat1_rad) * math.sin(lat2_rad) - math.sin(lat1_rad) * math.cos(lat2_rad) * math.cos(dlon_rad)
            bearing = math.degrees(math.atan2(x, y))
            bearing = (bearing + 360) % 360
            
            angle_diff = abs(player_hdg - bearing)
            if angle_diff > 180:
                angle_diff = 360 - angle_diff
            

            direction_priority = (angle_diff / 180) * 100 - 50
            
            predicted_distance = player_spd * LOOKAHEAD_TIME_SEC
            if distance_m < predicted_distance and angle_diff < 45:
                direction_priority -= 30
        else:
            direction_priority = 0
        

        total_priority = (
            base_mipmap_priority * PRIORITY_MIPMAP_WEIGHT +
            distance_priority * PRIORITY_DISTANCE_WEIGHT +
            direction_priority * PRIORITY_DIRECTION_WEIGHT
        )
        
        return max(0, total_priority)
        
    except Exception as e:
        # On any error, fall back to mipmap-only priority
        log.debug(f"Spatial priority calculation failed: {e}")
        return float(base_mipmap_priority)


def _safe_paste(dest_img, chunk_img, start_x, start_y, defer_cleanup=False):
    """
    Paste chunk_img into dest_img at (start_x, start_y) with coordinate validation.
    
    Args:
        dest_img: Destination AoImage
        chunk_img: Source chunk AoImage to paste
        start_x, start_y: Position to paste at
        defer_cleanup: If True, don't free chunk_img (caller will batch-free later)
    
    Returns True if paste succeeded, False if skipped due to invalid coordinates.
    """
    if start_x < 0 or start_y < 0:
        log.warning(f"GET_IMG: Skipping chunk with invalid coordinates ({start_x},{start_y})")
        if not defer_cleanup:
            try:
                chunk_img.close()
            except Exception:
                pass
        return False
    
    if not dest_img.paste(chunk_img, (start_x, start_y)):
        log.warning(f"GET_IMG: paste() failed for chunk at ({start_x},{start_y})")
        if not defer_cleanup:
            try:
                chunk_img.close()
            except Exception:
                pass
        return False
    
    # Free native buffer immediately unless deferred
    if not defer_cleanup:
        try:
            chunk_img.close()
        except Exception:
            pass
    
    return True


def _batch_close_images(images):
    """Batch-close multiple AoImage objects to free native memory."""
    for img in images:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass


def locked(fn):
    @wraps(fn)
    def wrapped(self, *args, **kwargs):
        #result = fn(self, *args, **kwargs)
        with self._lock:
            result = fn(self, *args, **kwargs)
        return result
    return wrapped


class TimeBudget:
    """
    Track elapsed wall-clock time for a single X-Plane tile request.
    
    This class solves the per-chunk vs per-request timeout problem:
    - Previously, each chunk had its own maxwait timeout, leading to
      serialized chunks taking N * maxwait total time
    - Now, all chunks share a single time budget, ensuring the total
      wall-clock time stays close to the configured limit
    
    Usage:
        budget = TimeBudget(max_seconds=2.0)
        while not budget.exhausted:
            chunk_ready = budget.wait_with_budget(chunk.ready)
            if not chunk_ready:
                break  # Budget exhausted or event not set
    
    Thread-safety: Uses time.monotonic() which is thread-safe and immune
    to system clock adjustments.
    """
    
    # Minimum wait granularity - how often we check if budget is exhausted
    # during a wait. Smaller = more responsive but slightly more CPU.
    # 50ms is a good balance: responsive enough for UI, not too chatty.
    WAIT_GRANULARITY_SEC = 0.05
    
    def __init__(self, max_seconds: float):
        """
        Initialize a time budget.
        
        Args:
            max_seconds: Maximum wall-clock time allowed for this request.
                        This should be the value the user expects X-Plane
                        to actually wait, not a per-chunk timeout.
        """
        self.max_seconds = max_seconds
        self.start_time = time.monotonic()
        self._exhausted = False
        self._chunks_processed = 0
        self._chunks_skipped = 0
    
    @property
    def remaining(self) -> float:
        """Return remaining time in seconds (never negative)."""
        return max(0.0, self.max_seconds - self.elapsed)
    
    @property 
    def elapsed(self) -> float:
        """Return elapsed time since budget creation in seconds."""
        return time.monotonic() - self.start_time
    
    @property
    def exhausted(self) -> bool:
        """
        Check if the time budget is exhausted.
        
        Once exhausted, always returns True (sticky flag for efficiency).
        """
        if self._exhausted:
            return True
        if self.elapsed >= self.max_seconds:
            self._exhausted = True
            return True
        return False
    
    def wait_with_budget(self, event: threading.Event, max_single_wait: float = None) -> bool:
        """
        Wait on an event while respecting both the time budget AND an optional per-chunk maxwait.
        
        This combines two timeout mechanisms:
        1. Time budget: Total wall-clock time for the entire tile
        2. Max single wait: Per-chunk timeout (like the old maxwait parameter)
        
        Args:
            event: A threading.Event to wait on (e.g., chunk.ready)
            max_single_wait: Optional per-chunk timeout in seconds. If provided,
                           the wait will not exceed this time even if budget remains.
                           This corresponds to the old "maxwait" config setting.
        
        Returns:
            True if the event was set (success)
            False if budget exhausted or max_single_wait exceeded before event was set
        
        Behavior:
            - If event is already set, returns immediately with True
            - If budget is already exhausted, returns event.is_set() immediately
            - Otherwise, waits up to min(remaining_budget, max_single_wait)
        """
        # Fast path: already set
        if event.is_set():
            return True
        
        # Fast path: budget already gone
        if self.exhausted:
            return event.is_set()
        
        # Track start time for max_single_wait
        single_wait_start = time.monotonic() if max_single_wait else None
        
        # Poll with granularity until event set or budget/maxwait exhausted
        while not self.exhausted:
            # Check max_single_wait limit
            if max_single_wait is not None:
                single_elapsed = time.monotonic() - single_wait_start
                if single_elapsed >= max_single_wait:
                    log.debug(f"max_single_wait ({max_single_wait:.2f}s) exceeded")
                    break
                single_remaining = max_single_wait - single_elapsed
            else:
                single_remaining = float('inf')
            
            # Wait the minimum of: budget remaining, single wait remaining, granularity
            wait_time = min(self.remaining, single_remaining, self.WAIT_GRANULARITY_SEC)
            if wait_time <= 0:
                break
            if event.wait(timeout=wait_time):
                return True
        
        # Final check after loop exits
        return event.is_set()
    
    def record_chunk_processed(self):
        """Record that a chunk was successfully processed."""
        self._chunks_processed += 1
    
    def record_chunk_skipped(self):
        """Record that a chunk was skipped due to budget exhaustion."""
        self._chunks_skipped += 1
    
    @property
    def chunks_processed(self) -> int:
        """Number of chunks successfully processed within budget."""
        return self._chunks_processed
    
    @property
    def chunks_skipped(self) -> int:
        """Number of chunks skipped due to budget exhaustion."""
        return self._chunks_skipped
    
    def __repr__(self):
        return (f"TimeBudget(max={self.max_seconds:.2f}s, "
                f"elapsed={self.elapsed:.2f}s, "
                f"remaining={self.remaining:.2f}s, "
                f"exhausted={self.exhausted})")


class ReadActiveTimeBudget(TimeBudget):
    """Tile budget that only advances while X-Plane is blocked reading it.

    A wall-clock budget started at the first read (usually the header) kept
    running while X-Plane was busy with other tiles, so later mipmap-zero
    reads of the same tile often found it exhausted and were built at once
    from whatever had arrived (striped rows). Counting only time spent inside
    reads keeps the "one budget per tile load" contract without billing a
    tile for time nobody was waiting on it. Overlapping reads count once.
    """

    def __init__(self, max_seconds: float):
        super().__init__(max_seconds)
        self._active_lock = threading.Lock()
        self._active_reads = 0
        self._accrued = 0.0
        self._active_since = None

    def begin_read(self) -> None:
        with self._active_lock:
            if self._active_reads == 0:
                self._active_since = time.monotonic()
            self._active_reads += 1

    def end_read(self) -> None:
        with self._active_lock:
            if self._active_reads <= 0:
                return
            self._active_reads -= 1
            if self._active_reads == 0 and self._active_since is not None:
                self._accrued += time.monotonic() - self._active_since
                self._active_since = None

    @property
    def elapsed(self) -> float:
        with self._active_lock:
            elapsed = self._accrued
            if self._active_since is not None:
                elapsed += time.monotonic() - self._active_since
            return elapsed


class _AsyncDownload(object):
    """Bookkeeping for one chunk download owned by :class:`_BrokerDownloadStage`."""

    __slots__ = ("obj", "args", "kwargs", "idx", "request", "request_id",
                 "started_at")

    def __init__(self, obj, args, kwargs, idx, request):
        self.obj = obj
        self.args = args
        self.kwargs = kwargs
        self.idx = idx
        self.request = request
        self.request_id = None
        self.started_at = 0.0


class _DeferredDispatch(object):
    """A chunk accepted by the stage but still waiting for an admission slot.

    Holds no network state at all: `begin_network_attempt` has not run yet, so
    a deferred chunk has not consumed one of its retry attempts and can be
    handed back to the work queue unchanged.
    """

    __slots__ = ("obj", "args", "kwargs", "idx")

    def __init__(self, obj, args, kwargs, idx):
        self.obj = obj
        self.args = args
        self.kwargs = kwargs
        self.idx = idx


class _BrokerDownloadStage(object):
    """Bounded asynchronous network stage backed by the shared HTTP/2 broker.

    Worker threads hand a chunk to :meth:`dispatch` and go straight back to the
    queue, so the number of outstanding provider requests is bounded by the
    broker's pending budget instead of by the size of the downloader pool.

    Three cooperating pieces, none of which ever sleeps on a backoff:

    * the broker dispatcher thread settles futures and only pushes them onto
      ``_completions`` (it must never run chunk logic inline),
    * a small pool of completion threads applies responses to chunks,
    * one scheduler thread owns every timed action (pre-request backoff, retry
      backoff, capacity re-admission).

    Admission mirrors the broker: background/prefetch work may only use
    ``max_outstanding - reserved_live`` slots, so prefetch can never starve
    live requests.  A chunk that finds the stage full is **not** handed back
    to the worker for a synchronous download -- that would silently exceed
    ``provider_max_in_flight`` and burn the reserved live capacity.  It is
    parked in a bounded, priority-ordered deferred queue instead and admitted
    by :meth:`_release` as soon as a slot frees.  Only when that queue is also
    full does the calling worker block (bounded by
    ``_BACKPRESSURE_TIMEOUT``); if capacity still has not appeared the chunk is
    quietly requeued, which throttles the feeders without ever bypassing the
    admission bound.

    :meth:`dispatch` therefore returns False only when this stage cannot serve
    the request at all (no broker, shutting down, or a legacy call signature).
    """

    _CAPACITY_RETRY_DELAY = 0.05
    # How long a worker thread may block when even the deferred queue is full.
    _BACKPRESSURE_TIMEOUT = 0.25
    _BACKPRESSURE_POLL = 0.05

    def __init__(self, getter, max_outstanding, workers, live_priority_threshold=PRIORITY_PREFETCH,
                 max_deferred=None):
        self._getter = getter
        self._max_outstanding = max(1, int(max_outstanding))
        self._reserved_live = max(1, self._max_outstanding // 4)
        self._live_priority_threshold = live_priority_threshold
        self._lock = threading.Lock()
        self._admit_cv = threading.Condition(self._lock)
        self._outstanding = 0
        self._background_outstanding = 0
        self._peak_outstanding = 0
        self._active = {}
        self._stopping = threading.Event()

        # Deferred admission queue: bounded so a stalled provider cannot grow
        # the backlog without limit, ordered so live work overtakes prefetch.
        if max_deferred is None:
            max_deferred = min(4096, max(64, 4 * self._max_outstanding))
        self._max_deferred = max(1, int(max_deferred))
        self._deferred = IndexedPriorityQueue(
            maxsize=self._max_deferred,
            key=lambda pending: (
                getattr(pending.obj, "chunk_id", None) or id(pending.obj)
            ),
            priority=lambda pending: int(
                getattr(pending.obj, "priority", 0)
            ),
            on_compact=lambda count: bump(
                "download_stage_heap_compactions"
            ),
        )
        self._drain_scheduled = False

        self._completions = queue.Queue()
        self._sched_cv = threading.Condition()
        self._sched_heap = []
        self._sched_seq = itertools.count()

        self._threads = []
        self._scheduler = threading.Thread(
            target=self._scheduler_loop,
            name="ao-dl-sched",
            daemon=True,
        )
        self._scheduler.start()
        self._threads.append(self._scheduler)
        for i in range(max(1, int(workers))):
            t = threading.Thread(
                target=self._completion_loop,
                name=f"ao-dl-complete-{i}",
                daemon=True,
            )
            t.start()
            self._threads.append(t)

    # -- admission ---------------------------------------------------------

    def _is_background(self, obj):
        if getattr(obj, "prefetch", False):
            return True
        return int(getattr(obj, "priority", 0)) >= self._live_priority_threshold

    def _try_admit(self, obj):
        background = self._is_background(obj)
        with self._lock:
            admitted = self._try_admit_locked(background)
            if admitted:
                obj._stage_background_admitted = background
        self._publish_live_pressure()
        return admitted

    def _try_admit_locked(self, background):
        if self._stopping.is_set():
            return False
        limit = self._max_outstanding
        if background:
            limit -= self._reserved_live
        if self._outstanding >= limit:
            bump(
                "download_stage_full_background"
                if background
                else "download_stage_full_live"
            )
            return False
        self._outstanding += 1
        if self._outstanding > self._peak_outstanding:
            self._peak_outstanding = self._outstanding
        if background:
            self._background_outstanding += 1
        return True

    def _release(self, obj):
        background = getattr(obj, "_stage_background_admitted", None)
        if background is None:
            background = self._is_background(obj)
        obj._stage_background_admitted = None
        with self._admit_cv:
            self._outstanding = max(0, self._outstanding - 1)
            if background:
                self._background_outstanding = max(
                    0, self._background_outstanding - 1
                )
            has_deferred = not self._deferred.empty()
            self._admit_cv.notify()
        self._publish_live_pressure()
        if has_deferred:
            self._request_drain()

    def _publish_live_pressure(self):
        with self._lock:
            background = self._background_outstanding
            live_outstanding = max(0, self._outstanding - background)
        live_deferred = any(
            not self._is_background(pending.obj)
            for pending in self._deferred.items()
        )
        live_queue = getattr(self._getter, "live_queue", None)
        live_queued = bool(live_queue.qsize()) if live_queue is not None else False
        live_pressure_controller.update_download_pressure(
            bool(live_outstanding or live_deferred or live_queued),
            prefetch_in_flight=background,
            slots=self._max_outstanding,
        )

    def outstanding(self):
        with self._lock:
            return self._outstanding

    def peak_outstanding(self):
        with self._lock:
            return self._peak_outstanding

    def deferred_depth(self):
        return self._deferred.qsize()

    def prefetch_capacity_snapshot(self, queue_available, live_queued):
        with self._lock:
            outstanding = self._outstanding
            background_outstanding = self._background_outstanding
        deferred = self._deferred.items()
        live_deferred = sum(
            not self._is_background(pending.obj) for pending in deferred
        )
        stage_available = max(
            0,
            self._max_outstanding - self._reserved_live - outstanding,
        )
        broker_live = 0
        broker_background = 0
        broker_available = stage_available
        broker = _get_http2_client()
        if broker is not None:
            try:
                stats = broker.stats()
                pending = int(stats.get("pending", 0))
                broker_live = int(stats.get("pending_live", 0))
                broker_background = int(
                    stats.get(
                        "pending_background",
                        max(0, pending - broker_live),
                    )
                )
                max_pending = int(
                    stats.get("max_pending", broker.max_pending)
                )
                reserved = int(
                    stats.get(
                        "reserved_live_slots",
                        broker.reserved_live_slots,
                    )
                )
                broker_available = max(
                    0, max_pending - reserved - pending
                )
            except Exception:
                broker_available = stage_available
        return PrefetchCapacitySnapshot(
            queue_available=max(0, int(queue_available)),
            stage_available=stage_available,
            deferred_available=max(
                0, self._max_deferred - self._deferred.qsize()
            ),
            live_queued=max(0, int(live_queued)),
            live_deferred=live_deferred,
            live_outstanding=max(
                0, outstanding - background_outstanding
            ),
            background_outstanding=background_outstanding,
            broker_live_pending=broker_live,
            broker_background_pending=broker_background,
            broker_background_available=broker_available,
        )

    # -- dispatch ----------------------------------------------------------

    def dispatch(self, obj, args, kwargs, idx):
        """Take ownership of ``obj``'s download, or return False.

        Returning True means this stage is responsible for eventually calling
        ``Getter._finalize_attempt`` for the chunk (possibly after deferring
        or requeueing it); the worker must not touch it again.  False is
        returned only when the stage cannot serve this request at all, never
        merely because it is at capacity.
        """

        if self._stopping.is_set():
            return False
        if args:
            # Unknown positional arguments belong to the legacy sync path.
            return False
        if set(kwargs) - {"timeout", "max_attempts"}:
            return False
        if _get_http2_client() is None:
            return False
        if self._try_admit(obj):
            self._start(obj, args, kwargs, idx)
            return True
        return self._defer(_DeferredDispatch(obj, args, kwargs, idx))

    def _defer(self, pending):
        """Park a chunk until a slot frees, applying backpressure if needed."""

        deadline = time.monotonic() + self._BACKPRESSURE_TIMEOUT
        pending_is_background = self._is_background(pending.obj)
        while True:
            stopping = False
            evicted_background = None
            with self._admit_cv:
                if self._stopping.is_set():
                    stopping = True
                    queued = False
                    expired = False
                elif self._deferred.qsize() < self._max_deferred:
                    self._deferred.put_nowait(
                        pending,
                        item_key=(
                            getattr(pending.obj, "chunk_id", None)
                            or id(pending.obj)
                        ),
                        item_priority=int(
                            getattr(pending.obj, "priority", 0)
                        ),
                    )
                    bump("download_stage_deferred")
                    queued = True
                elif not pending_is_background:
                    evicted_background = self._deferred.pop_worst(
                        lambda item: self._is_background(item.obj)
                    )
                    if evicted_background is not None:
                        self._deferred.put_nowait(
                            pending,
                            item_key=(
                                getattr(pending.obj, "chunk_id", None)
                                or id(pending.obj)
                            ),
                            item_priority=int(
                                getattr(pending.obj, "priority", 0)
                            ),
                        )
                        bump("download_stage_live_displaced_prefetch")
                        queued = True
                    else:
                        queued = False
                        expired = time.monotonic() >= deadline
                        if not expired:
                            self._admit_cv.wait(self._BACKPRESSURE_POLL)
                else:
                    # Deferred queue is full too: hold this worker briefly so
                    # the feeders slow down instead of the bound being ignored.
                    queued = False
                    bump("download_stage_backpressure")
                    expired = time.monotonic() >= deadline
                    if not expired:
                        self._admit_cv.wait(self._BACKPRESSURE_POLL)
            if stopping:
                # Shutdown raced this dispatch.  Retire the chunk instead of
                # letting the worker open a synchronous connection while the
                # process is tearing down.
                self._retire_deferred(pending)
                return True
            if evicted_background is not None:
                self._requeue_deferred(evicted_background)
            if queued:
                # A slot may have been freed between the failed admission and
                # the push above, so make sure someone looks at the queue.
                self._request_drain()
                self._publish_live_pressure()
                return True
            if expired:
                self._requeue_deferred(pending)
                return True
            if _get_http2_client() is None:
                # The broker went away: the legacy synchronous path is now the
                # only way this chunk can still be fetched.
                return False

    def _start(self, obj, args, kwargs, idx):
        """Begin one network attempt for an already-admitted chunk."""

        try:
            prepared = obj.begin_network_attempt(
                idx=idx,
                timeout=kwargs.get("timeout"),
                max_attempts=kwargs.get("max_attempts"),
            )
        except Exception as err:
            self._release(obj)
            self._getter._settle_attempt(obj, args, kwargs, False, err)
            return

        if isinstance(prepared, _AttemptOutcome):
            self._release(obj)
            if prepared.resolved:
                self._record_chunk_resolve(obj)
            self._getter._settle_attempt(obj, args, kwargs, prepared.resolved)
            return

        state = _AsyncDownload(obj, args, kwargs, idx, prepared)
        try:
            if prepared.delay > 0:
                delay, prepared.delay = prepared.delay, 0.0
                self._schedule(delay, self._send, state)
            else:
                self._send(state)
        except Exception as err:
            self._release(obj)
            self._getter._settle_attempt(
                obj,
                args,
                kwargs,
                False,
                err,
            )

    # -- deferred admission ------------------------------------------------

    def _request_drain(self):
        """Ask the scheduler thread to admit whatever deferred work fits.

        Draining happens on the single scheduler thread so completion threads
        never recurse into `_start`, and a flag keeps at most one drain
        callback queued -- the scheduler heap cannot accumulate one entry per
        completed download.
        """

        with self._lock:
            if self._drain_scheduled or self._deferred.empty():
                return
            self._drain_scheduled = True
        self._schedule(0.0, self._drain_deferred)

    def _drain_deferred(self):
        while True:
            with self._admit_cv:
                self._drain_scheduled = False
                pending = self._take_admissible_locked()
                if pending is None:
                    return
                self._admit_cv.notify()
            self._publish_live_pressure()
            if self._stopping.is_set() or getattr(pending.obj, "cancelled", False):
                self._release(pending.obj)
                self._retire_deferred(pending)
                continue
            self._start(pending.obj, pending.args, pending.kwargs, pending.idx)

    def _take_admissible_locked(self):
        """Pop and admit the highest-priority deferred chunk that fits.

        The caller must hold ``_admit_cv``.  When the head of the queue is
        background work that no longer fits its (smaller) budget, the queue is
        scanned once for live work: the reserved live slots must stay usable
        even while prefetch saturates the stage.
        """

        if self._deferred.empty():
            return None
        head = self._deferred.peek()
        if head is None:
            return None
        head_background = self._is_background(head.obj)
        if self._try_admit_locked(head_background):
            pending = self._deferred.get_nowait()
            self._deferred.task_done()
            pending.obj._stage_background_admitted = head_background
            return pending
        if not head_background:
            return None
        live = self._deferred.peek(
            lambda pending: not self._is_background(pending.obj)
        )
        if live is None or not self._try_admit_locked(False):
            return None
        pending = self._deferred.get_nowait(
            predicate=lambda item: not self._is_background(item.obj)
        )
        self._deferred.task_done()
        pending.obj._stage_background_admitted = False
        return pending

    def _requeue_deferred(self, pending):
        """Hand a still-unstarted chunk back to the work queue, quietly."""

        bump("download_stage_requeued")
        self._getter._settle_attempt(
            pending.obj, pending.args, pending.kwargs, False, quiet=True
        )

    def _retire_deferred(self, pending):
        """Settle a deferred chunk that will never run (shutdown/cancel)."""

        abandon = getattr(self._getter, "_abandon_duplicate_waiters", None)
        if abandon is not None:
            abandon(pending.obj)
        else:
            cancel = getattr(pending.obj, "cancel", None)
            if cancel is not None:
                cancel()
        self._getter._settle_attempt(
            pending.obj, pending.args, pending.kwargs, False, quiet=True
        )

    def _send(self, state):
        broker = _get_http2_client()
        if broker is None:
            self._finish(state, _AttemptOutcome(requeue_delay=0.0))
            return
        if self._stopping.is_set() or getattr(state.obj, "cancelled", False):
            self._finish(state, _AttemptOutcome(resolved=True))
            return

        request = state.request
        if getattr(state.obj, "maptype", "").upper() == "APPLE":
            _token, _version, generation, ready = (
                apple_token_service.snapshot(wait=False)
            )
            if not ready:
                self._schedule(
                    self._CAPACITY_RETRY_DELAY,
                    self._send,
                    state,
                )
                return
            if request.apple_token_generation != generation:
                url, headers, server, generation = (
                    state.obj._build_tile_url(request.idx)
                )
                request = _NetworkRequest(
                    url=url,
                    headers=headers,
                    timeout=request.timeout,
                    delay=0.0,
                    server=server,
                    idx=request.idx,
                    apple_token_generation=generation,
                    apple_retried=request.apple_retried,
                )
                state.request = request
                bump("apple_queued_request_generation_rebuilt")
        request_id = uuid.uuid4().hex
        state.request_id = request_id
        state.obj._broker_request_id = request_id
        _stamp_chunk_sent(state.obj, request_id)
        state.started_at = time.monotonic()
        try:
            future = broker.submit_async(
                request.url,
                headers=request.headers,
                priority=int(getattr(state.obj, "priority", 0)),
                timeout=_broker_timeout(request.timeout),
                request_id=request_id,
            )
        except BrokerCapacityError:
            # Another client filled the shared pending budget; re-offer soon
            # instead of failing the chunk. Our own outstanding counter caps
            # how many states can ever be waiting here.
            state.obj._broker_request_id = None
            bump("download_broker_capacity_deferred")
            self._schedule(self._CAPACITY_RETRY_DELAY, self._send, state)
            return
        except BrokerError as err:
            state.obj._broker_request_id = None
            self._finish(state, state.obj.finish_network_attempt(request, None, err))
            return

        with self._lock:
            self._active[request_id] = state
        future.add_done_callback(self._on_future_done)

    def _on_future_done(self, future):
        # Runs on the broker dispatcher thread: never do chunk work here.
        with self._lock:
            state = self._active.pop(future.request_id, None)
        if state is None:
            return
        self._completions.put((state, future))

    # -- completion --------------------------------------------------------

    def _completion_loop(self):
        while True:
            item = self._completions.get()
            try:
                if item is None:
                    return
                state, future = item
                self._apply_result(state, future)
            except Exception:
                log.exception("Unhandled error in download completion worker")
            finally:
                self._completions.task_done()

    def _apply_result(self, state, future):
        obj = state.obj
        obj._broker_request_id = None
        error = future.exception()
        response = None if error is not None else future.result()

        duration_ms = (time.monotonic() - state.started_at) * 1000.0
        details = _http_span_details(obj)
        if error is None:
            details["status_code"] = response.status_code
            details["response_bytes"] = len(response.content or b"")
            outcome_label = "ok" if response.status_code < 400 else "failed"
        else:
            outcome_label = (
                "cancelled"
                if isinstance(error, BrokerCancelledError)
                else "failed"
            )
        record_stage(
            "network.http_request",
            duration_ms,
            tile_id=getattr(obj, "tile_id", None) or getattr(obj, "chunk_id", None),
            outcome=outcome_label,
            details=details,
        )

        try:
            try:
                outcome = obj.finish_network_attempt(
                    state.request,
                    response,
                    error,
                )
            finally:
                if response is not None:
                    response.close()
        except Exception as err:
            self._release(obj)
            self._getter._settle_attempt(
                obj,
                state.args,
                state.kwargs,
                False,
                err,
            )
            return

        if outcome.retry_request is not None:
            state.request = outcome.retry_request
            try:
                self._send(state)
            except Exception as err:
                self._release(obj)
                self._getter._settle_attempt(
                    obj,
                    state.args,
                    state.kwargs,
                    False,
                    err,
                )
            return
        self._finish(state, outcome)

    def _finish(self, state, outcome):
        if outcome.requeue_delay > 0:
            # Backoff must not consume network admission while no request is
            # active. Resubmission will pass through normal priority admission.
            self._release(state.obj)
            if self._stopping.is_set():
                state.obj.cancel()
                self._getter._settle_attempt(
                    state.obj,
                    state.args,
                    state.kwargs,
                    True,
                    quiet=True,
                )
                return
            self._schedule(
                outcome.requeue_delay,
                self._getter._settle_attempt,
                state.obj,
                state.args,
                state.kwargs,
                outcome.resolved,
                None,
                True,
            )
            return
        self._release(state.obj)
        state.obj._broker_request_id = None
        if outcome.resolved:
            self._record_chunk_resolve(state.obj)
        self._getter._settle_attempt(
            state.obj, state.args, state.kwargs, outcome.resolved
        )

    def _record_chunk_resolve(self, obj):
        started = getattr(obj, "starttime", None)
        if not started:
            return
        record_stage(
            "chunk.resolve",
            max(0.0, time.time() - started) * 1000.0,
            tile_id=getattr(obj, "tile_id", None)
            or getattr(obj, "chunk_id", None),
            outcome=(
                "cancelled"
                if getattr(obj, "cancelled", False)
                else "failed"
                if getattr(obj, "permanent_failure", False)
                else "ok"
            ),
            details={
                "attempts": getattr(obj, "attempt", 0),
                "prefetch": bool(getattr(obj, "prefetch", False)),
            },
        )

    # -- scheduler ---------------------------------------------------------

    def _schedule(self, delay, fn, *args):
        when = time.monotonic() + max(0.0, float(delay))
        with self._sched_cv:
            heapq.heappush(
                self._sched_heap, (when, next(self._sched_seq), fn, args)
            )
            self._sched_cv.notify()

    def _scheduler_loop(self):
        while True:
            with self._sched_cv:
                while True:
                    if self._stopping.is_set() and not self._sched_heap:
                        return
                    if not self._sched_heap:
                        self._sched_cv.wait(0.25)
                        continue
                    when = self._sched_heap[0][0]
                    remaining = when - time.monotonic()
                    if remaining <= 0:
                        _, _, fn, args = heapq.heappop(self._sched_heap)
                        break
                    self._sched_cv.wait(min(remaining, 0.25))
            try:
                fn(*args)
            except Exception:
                log.exception("Unhandled error in download scheduler")

    # -- lifecycle ---------------------------------------------------------

    def stop(self, timeout=5.0):
        self._stopping.set()
        broker = _get_http2_client()
        with self._admit_cv:
            active = list(self._active.keys())
            deferred = self._deferred.drain()
            self._admit_cv.notify_all()
        self._publish_live_pressure()
        if broker is not None:
            for request_id in active:
                try:
                    broker.cancel(request_id)
                except BrokerError:
                    log.debug("Broker cancel failed during stage shutdown",
                              exc_info=True)
        # Deferred chunks never started an attempt, so nothing else will ever
        # finalize them: retire them here or their waiters block forever.
        for pending in deferred:
            try:
                self._retire_deferred(pending)
            except Exception:
                log.exception("Failed to retire deferred chunk during shutdown")
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            with self._lock:
                active_count = len(self._active)
            if active_count == 0 and self._completions.unfinished_tasks == 0:
                break
            time.sleep(0.01)
        with self._sched_cv:
            self._sched_cv.notify_all()
        for _ in range(len(self._threads) - 1):
            self._completions.put(None)
        for t in self._threads:
            t.join(timeout=timeout)
            if t.is_alive():
                log.warning("Download stage thread %s did not stop in time", t.name)
        with self._lock:
            remaining_active = list(self._active.values())
            self._active.clear()
        for state in remaining_active:
            self._release(state.obj)
            state.obj.cancel()
            self._getter._settle_attempt(
                state.obj,
                state.args,
                state.kwargs,
                True,
                quiet=True,
            )

    def cancel_deferred(self, prefetch_only=True):
        """Remove deferred work before it reaches provider admission."""
        with self._admit_cv:
            removed = self._deferred.drain(
                lambda pending: (not prefetch_only)
                or self._is_background(pending.obj)
            )
            self._admit_cv.notify_all()
        self._publish_live_pressure()
        for pending in removed:
            self._retire_deferred(pending)
        return len(removed)

    def cancel_deferred_chunks(self, chunk_ids):
        chunk_ids = set(chunk_ids)
        with self._admit_cv:
            removed = self._deferred.drain(
                lambda pending: getattr(
                    pending.obj, "chunk_id", None
                )
                in chunk_ids
                and self._is_background(pending.obj)
            )
            self._admit_cv.notify_all()
        self._publish_live_pressure()
        for pending in removed:
            self._retire_deferred(pending)
        return len(removed)

    def promote(self, chunk, priority) -> bool:
        """Raise one chunk in the deferred queue, or its request at the broker."""
        key = getattr(chunk, "chunk_id", None) or id(chunk)
        moved = bool(self._deferred.reprioritize(key, int(priority)))
        request_id = getattr(chunk, "_broker_request_id", None)
        if request_id:
            broker = _get_http2_client()
            if broker is not None:
                try:
                    moved = bool(broker.reprioritize(request_id, int(priority))) or moved
                except BrokerError:
                    pass
        return moved

    def reprioritize_deferred(self):
        for pending in self._deferred.items():
            key = getattr(pending.obj, "chunk_id", None) or id(pending.obj)
            self._deferred.reprioritize(
                key,
                int(getattr(pending.obj, "priority", 0)),
            )
        broker = _get_http2_client()
        if broker is None:
            return
        with self._lock:
            active = tuple(self._active.items())
        for request_id, state in active:
            try:
                broker.reprioritize(
                    request_id,
                    int(getattr(state.obj, "priority", 0)),
                )
            except BrokerError:
                log.debug(
                    "Broker reprioritization failed for %s",
                    request_id,
                    exc_info=True,
                )


class Getter(object):
    queue = None
    workers = None
    WORKING = None
    session = None

    def __init__(self, num_workers):
        self.count = 0
        try:
            provider_connections = int(
                resolve_provider_setting("provider_max_connections")
            )
        except Exception:
            try:
                provider_connections = int(
                    resolve_provider_setting("provider_max_in_flight")
                )
            except Exception:
                provider_connections = 32
        self._prefetch_queue_capacity = max(
            64, min(512, 2 * max(1, provider_connections))
        )

        def work_key(item):
            obj = item[0]
            return getattr(obj, "chunk_id", None) or id(obj)

        def work_priority(item):
            obj = item[0]
            return int(getattr(obj, "priority", 0))

        # Active capacity is independent from the user-facing admission burst.
        # Tombstoned queue revisions do not consume this bound.
        self.live_queue = IndexedPriorityQueue(
            key=work_key,
            priority=work_priority,
        )
        self.prefetch_queue = IndexedPriorityQueue(
            maxsize=self._prefetch_queue_capacity,
            key=work_key,
            priority=work_priority,
        )
        # Compatibility alias for diagnostics that inspect the live lane.
        self.queue = self.live_queue
        self.workers = []
        self.WORKING = threading.Event()
        self.WORKING.set()
        self.localdata = threading.local()
        self._inflight_objs = set()
        self._inflight_objs_lock = threading.Lock()
        # Broker-backed downloads are dispatched here instead of blocking a
        # worker thread for the whole request/response round trip.
        self._async_stage = self._create_async_stage()
        # Thread-local sessions created in worker() to avoid shared-state contention

        for i in range(num_workers):
            t = threading.Thread(target=self.worker, args=(i,), daemon=True)
            t.start()
            self.workers.append(t)

        #self.stat_t = t = threading.Thread(target=self.show_stats, daemon=True)
        #self.stat_t.start()

    def _create_async_stage(self):
        """Subclasses return a `_BrokerDownloadStage`, or None to stay sync."""
        return None

    def stop(self):
        self.WORKING.clear()

        stage, self._async_stage = self._async_stage, None
        if stage is not None:
            stage.stop()

        for work_queue in (self.live_queue, self.prefetch_queue):
            work_queue.drain()
        
        # Join workers with timeout to prevent hanging on shutdown
        for t in self.workers:
            t.join(timeout=5.0)
            if t.is_alive():
                log.warning(f"Worker thread {t.name} did not terminate within 5s")
        
        # If a stats thread was started, join it as well
        stat_thread = getattr(self, 'stat_t', None)
        if stat_thread is not None:
            stat_thread.join(timeout=2.0)

    def worker(self, idx):
        global STATS
        self.localdata.idx = idx
        
        # A session is retained as an explicit HTTP/1.1 fallback. Each worker
        # issues at most one request at a time, so a huge per-thread pool only
        # wastes metadata and fragments connection reuse.
        try:
            self.localdata.session = create_http_session(pool_size=2)
        except Exception as _e:
            log.warning(f"Failed to initialize thread-local session: {_e}")
            self.localdata.session = requests.Session()
        
        while self.WORKING.is_set():
            work_queue, work_item = self._get_next_work()
            if work_item is None:
                continue
            obj, args, kwargs = work_item

            try:
                queued_at = getattr(obj, '_profile_queued_at', None)
                if queued_at is not None:
                    record_stage(
                        "chunk.queue_wait",
                        (time.monotonic() - queued_at) * 1000.0,
                        tile_id=getattr(obj, 'tile_id', None) or getattr(obj, 'chunk_id', None),
                        details={
                            "priority": getattr(obj, 'priority', None),
                            "prefetch": bool(getattr(obj, 'prefetch', False)),
                        },
                    )
                    obj._profile_queued_at = None

                # Mark chunk as in-flight (Chunk always has these attributes).
                # Set in_flight first so no observer sees an idle chunk that
                # could be revived and submitted twice.
                obj.in_flight = True
                obj.in_queue = False
                with self._inflight_objs_lock:
                    self._inflight_objs.add(obj)

                if self._dispatch_async(obj, args, kwargs, idx):
                    # Ownership moved to the async stage: it now owns the
                    # in-flight bookkeeping and the eventual finalisation.
                    continue

                try:
                    resolved = self.get(obj, *args, **kwargs)
                    error = None
                except Exception as err:
                    resolved = False
                    error = err
                self._finalize_attempt(obj, args, kwargs, resolved, error)
            except Exception as err:
                log.exception("Unhandled chunk dispatch failure for %s", obj)
                self._finalize_attempt(
                    obj,
                    args,
                    kwargs,
                    False,
                    err,
                )
            finally:
                work_queue.task_done()
        
        # Worker loop ended - cleanup thread-local HTTP session
        try:
            session = getattr(self.localdata, 'session', None)
            if session is not None:
                session.close()
                self.localdata.session = None
        except Exception:
            pass

    def _dispatch_async(self, obj, args, kwargs, idx) -> bool:
        """Hand the download to the async stage; True means ownership moved."""
        return False

    def _settle_chunk(self, obj, resolved):
        """Release per-chunk coalescing state. Overridden by ChunkGetter."""
        return resolved

    def _settle_attempt(self, obj, args, kwargs, resolved, error=None, quiet=False):
        """Terminal bookkeeping for an asynchronously dispatched attempt.

        Mirrors what the synchronous worker path does after `self.get()`:
        release coalescing state first (so a resubmit is not mistaken for a
        duplicate), then resubmit/finalize.  ``quiet`` marks an unstarted
        attempt being handed back (capacity backpressure or shutdown), which
        is expected flow control rather than a download failure.
        """
        try:
            self._settle_chunk(obj, resolved)
        except Exception:
            log.exception("Failed to settle chunk state for %s", obj)
        return self._finalize_attempt(obj, args, kwargs, resolved, error, quiet=quiet)

    def _finalize_attempt(self, obj, args, kwargs, resolved, error=None, quiet=False):
        """Resubmit or retire one finished attempt and clear in-flight state."""
        did_resubmit = False
        try:
            if error is not None:
                log.error(f"ERROR {error} getting: {obj} {args} {kwargs}, re-submit.")
            if not resolved:
                if obj.permanent_failure:
                    log.debug(f"Chunk {obj} permanently failed ({obj.failure_reason}), not re-submitting")
                elif getattr(obj, 'cancelled', False):
                    log.debug(f"Chunk {obj} cancelled, not re-submitting")
                else:
                    if error is None and not quiet:
                        log.warning(f"Failed getting: {obj} {args} {kwargs}, re-submit.")
                    # CRITICAL: Clear in_flight BEFORE re-submitting, otherwise
                    # submit() sees in_flight=True and silently drops the chunk!
                    obj.in_flight = False
                    bump('worker_resubmit')
                    did_resubmit = bool(self.submit(obj, *args, **kwargs))
                    if not did_resubmit:
                        bump("worker_resubmit_dropped")
                        abandon = getattr(
                            self, "_abandon_duplicate_waiters", None
                        )
                        if abandon is not None:
                            abandon(obj)
        finally:
            if not did_resubmit:
                # Normal completion — we still own in_flight and _inflight_objs
                obj.in_flight = False
                with self._inflight_objs_lock:
                    self._inflight_objs.discard(obj)
            # If did_resubmit: in_flight was already cleared before submit(), and
            # _inflight_objs will be managed by whichever worker picks it up next.
        if not quiet:
            live_pressure_controller.note_provider_completion()
        return did_resubmit

    @staticmethod
    def _is_imminent_item(item):
        return bool(getattr(item[0], "prefetch_imminent", False))

    @staticmethod
    def _is_load_ahead_item(item):
        return getattr(item[0], "prefetch_load_ahead", False) is True

    def _get_prefetch_nowait(self):
        if is_prefetch_runtime_allowed():
            return self.prefetch_queue.get_nowait()
        # Before the flight only the .ter load-ahead may run
        # (is_load_ahead_allowed); in flight, under live pressure, all
        # imminent prefetch takes its share.
        predicate = (
            self._is_imminent_item
            if is_flight_runtime_allowed()
            else self._is_load_ahead_item
        )
        imminent = self.prefetch_queue.peek(predicate=predicate)
        if (
            imminent is not None
            and _prefetch_allowed_for(imminent[0])
        ):
            if _prefetch_allowed_for(
                imminent[0],
                consume_token=True,
            ):
                try:
                    return self.prefetch_queue.get_nowait(
                        predicate=predicate
                    )
                except Empty:
                    live_pressure_controller.refund_imminent()
                    raise
        raise Empty

    def _get_next_work(self):
        """Always service live work first; never spin on paused prefetch."""
        try:
            return self.live_queue, self.live_queue.get_nowait()
        except Empty:
            pass

        try:
            return self.prefetch_queue, self._get_prefetch_nowait()
        except Empty:
            pass

        try:
            return self.live_queue, self.live_queue.get(timeout=0.05)
        except Empty:
            try:
                return self.prefetch_queue, self._get_prefetch_nowait()
            except Empty:
                pass
        return None, None

    def _enqueue(self, obj, args, kwargs) -> bool:
        if getattr(obj, "prefetch", False):
            if not _prefetch_allowed_for(obj):
                bump("prefetch_skipped_until_flight")
                return False
            target = self.prefetch_queue
        else:
            target = self.live_queue
        try:
            target.put_nowait(
                (obj, args, kwargs),
                item_key=getattr(obj, "chunk_id", None) or id(obj),
                item_priority=int(getattr(obj, "priority", 0)),
            )
            return True
        except Full:
            # Only the prefetch lane is bounded.
            bump("prefetch_queue_full")
            return False

    def queue_depths(self):
        return {
            "live": self.live_queue.qsize(),
            "prefetch": self.prefetch_queue.qsize(),
        }

    def prefetch_capacity_snapshot(self):
        stage = self._async_stage
        if stage is not None:
            snapshot = stage.prefetch_capacity_snapshot(
                queue_available=self.prefetch_queue.available(),
                live_queued=self.live_queue.qsize(),
            )
        else:
            queue_available = self.prefetch_queue.available()
            snapshot = PrefetchCapacitySnapshot(
                queue_available=queue_available,
                stage_available=queue_available,
                deferred_available=queue_available,
                live_queued=self.live_queue.qsize(),
                broker_background_available=queue_available,
            )
        live_pressure_controller.update_download_pressure(
            snapshot.live_pressure
        )
        if (
            live_pressure_controller.is_under_pressure("network")
            and not snapshot.live_pressure
        ):
            snapshot = replace(snapshot, live_outstanding=1)
        return snapshot

    @staticmethod
    def add_pressure_listener(callback):
        live_pressure_controller.add_listener(callback)

    @staticmethod
    def remove_pressure_listener(callback):
        live_pressure_controller.remove_listener(callback)

    def get(obj, *args, **kwargs):
        raise NotImplementedError

    def submit(self, obj, *args, **kwargs):
        # Don't queue permanently failed or cancelled chunks
        if obj.permanent_failure:
            bump('submit_skip_permanent_failure')
            return
        if getattr(obj, 'cancelled', False):
            bump('submit_skip_cancelled')
            return
        # Coalesce duplicate chunk submissions
        if obj.ready.is_set():
            bump('submit_skip_already_ready')
            return  # Already done
        if obj.in_queue:
            bump('submit_skip_already_queued')
            return  # Already queued
        if obj.in_flight:
            bump('submit_skip_in_flight')
            return  # Currently downloading
        obj.in_queue = True
        if self._enqueue(obj, args, kwargs):
            return True
        else:
            obj.in_queue = False
            return False

    def submit_prefetch(self, obj, *args, **kwargs):
        if not self.WORKING.is_set():
            return PrefetchSubmitStatus.STOPPING
        if not _prefetch_allowed_for(obj):
            return PrefetchSubmitStatus.DISABLED
        if getattr(obj, "cancelled", False) or obj.permanent_failure:
            return PrefetchSubmitStatus.CANCELLED
        if obj.ready.is_set():
            return PrefetchSubmitStatus.ALREADY_READY
        if obj.in_queue:
            return PrefetchSubmitStatus.ALREADY_QUEUED
        if obj.in_flight:
            return PrefetchSubmitStatus.ALREADY_ACTIVE
        return (
            PrefetchSubmitStatus.ACCEPTED
            if self.submit(obj, *args, **kwargs)
            else PrefetchSubmitStatus.NO_CAPACITY
        )

def _revive_for_request(chunk) -> bool:
    """Re-arm *chunk* for a caller that needs its pixels now.

    See ``Chunk.revive_if_abandoned``. Call before any ``ready`` check that
    decides whether to submit, because a cancelled chunk is marked ready.
    """
    if not getattr(chunk, "cancelled", False) or is_shutdown_requested():
        return False
    revive = getattr(chunk, "revive_if_abandoned", None)
    if revive is None or not revive():
        return False
    bump("chunk_revived_after_cancel")
    return True


class ChunkGetter(Getter):
    # Track in-progress chunk_ids GLOBALLY to prevent queueing duplicates
    _queued_chunk_ids = set()
    _queued_chunk_objs = {}
    _queued_chunk_waiters = {}
    _queued_lock = threading.Lock()

    def promote(self, chunk, priority) -> bool:
        """Raise one queued or in-flight chunk to ``priority`` (lower is sooner).

        A chunk queued ahead of need (read-ahead, prefetch) that a read now
        waits for must not stay behind other work. Returns True if it moved.
        """
        priority = int(priority)
        if int(getattr(chunk, "priority", priority)) <= priority:
            return False
        chunk.priority = priority
        chunk_id = getattr(chunk, "chunk_id", None)
        if chunk_id is None:
            return False
        moved = False
        if getattr(chunk, "prefetch", False) and priority < PRIORITY_PREFETCH:
            chunk.prefetch = False
            item = self.prefetch_queue.remove(chunk_id)
            if item is not None:
                self.live_queue.put_nowait(item, item_key=chunk_id, item_priority=priority)
                moved = True
        if not moved:
            moved = bool(self.live_queue.reprioritize(chunk_id, priority))
        stage = self._async_stage
        if stage is not None:
            try:
                moved = stage.promote(chunk, priority) or moved
            except Exception:
                log.debug("Download stage promotion failed for %s", chunk, exc_info=True)
        if moved:
            bump("chunk_promoted")
        return moved

    def reprioritize_queue(self) -> None:
        """Re-key queued work and move promoted prefetch into the live lane."""
        with self._queued_lock:
            queued = tuple(self._queued_chunk_objs.items())
        for chunk_id, obj in queued:
            priority = int(getattr(obj, "priority", 0))
            if getattr(obj, "prefetch", False):
                self.prefetch_queue.reprioritize(chunk_id, priority)
            else:
                item = self.prefetch_queue.remove(chunk_id)
                if item is not None:
                    self.live_queue.put_nowait(
                        item,
                        item_key=chunk_id,
                        item_priority=priority,
                    )
                else:
                    self.live_queue.reprioritize(chunk_id, priority)
        stage = self._async_stage
        if stage is not None:
            stage.reprioritize_deferred()

    def _cancel_work(self, reason="", prefetch_only=True,
                     include_inflight=False) -> int:
        """Cancel queued downloads so live/shutdown work can drain.

        In-flight HTTP requests cannot be interrupted safely, but removing the
        queued tail prevents prefetch from keeping the worker pool busy after a
        flight stops or while AutoOrtho is unmounting.  During shutdown we also
        mark in-flight chunks cancelled so any thread waiting on their ready
        event unblocks immediately.
        """
        cancelled = []
        stage = self._async_stage
        if stage is not None:
            stage.cancel_deferred(prefetch_only=prefetch_only)

        queues = (
            (self.prefetch_queue,)
            if prefetch_only
            else (self.live_queue, self.prefetch_queue)
        )
        for work_queue in queues:
            removed = work_queue.drain(
                lambda item: (not prefetch_only)
                or getattr(item[0], "prefetch", False)
            )
            cancelled.extend(item[0] for item in removed)

        for obj in cancelled:
            try:
                obj.in_queue = False
                chunk_id = getattr(obj, 'chunk_id', None)
                waiters = []
                if chunk_id:
                    with self._queued_lock:
                        self._queued_chunk_ids.discard(chunk_id)
                        self._queued_chunk_objs.pop(chunk_id, None)
                        waiters = self._queued_chunk_waiters.pop(
                            chunk_id, [])
                obj.cancel()
                mark_settled = getattr(obj, "mark_settled", None)
                if mark_settled is not None:
                    mark_settled()
                for waiter in waiters:
                    try:
                        waiter.in_queue = False
                        waiter.cancel()
                        mark_waiter_settled = getattr(
                            waiter, "mark_settled", None
                        )
                        if mark_waiter_settled is not None:
                            mark_waiter_settled()
                    except Exception:
                        pass
            except Exception:
                pass

        if include_inflight:
            try:
                with self._inflight_objs_lock:
                    inflight = list(self._inflight_objs)
                for obj in inflight:
                    if prefetch_only and not getattr(obj, 'prefetch', False):
                        continue
                    try:
                        obj.cancel()
                        cancelled.append(obj)
                    except Exception:
                        pass
            except Exception:
                pass

        if cancelled:
            msg = f" ({reason})" if reason else ""
            work_type = "prefetch" if prefetch_only else "chunk"
            log.info(f"Cancelled {len(cancelled)} {work_type} work items{msg}")
            bump(f'{work_type}_cancelled', len(cancelled))
        return len(cancelled)

    def cancel_prefetch_work(self, reason="") -> int:
        return self._cancel_work(reason, prefetch_only=True,
                                 include_inflight=False)

    def cancel_chunks(self, chunks, reason="") -> int:
        """Cancel a specific queued/deferred background set, not active I/O."""
        by_id = {
            chunk.chunk_id: chunk
            for chunk in chunks
            if getattr(chunk, "chunk_id", None)
        }
        if not by_id:
            return 0
        stage = self._async_stage
        if stage is not None:
            stage.cancel_deferred_chunks(by_id)
        cancelled = []
        for chunk_id, chunk in by_id.items():
            item = self.prefetch_queue.remove(chunk_id)
            if item is None:
                continue
            chunk.in_queue = False
            with self._queued_lock:
                self._queued_chunk_ids.discard(chunk_id)
                self._queued_chunk_objs.pop(chunk_id, None)
                waiters = self._queued_chunk_waiters.pop(chunk_id, [])
            chunk.cancel()
            mark_settled = getattr(chunk, "mark_settled", None)
            if mark_settled is not None:
                mark_settled()
            for waiter in waiters:
                waiter.in_queue = False
                waiter.cancel()
                mark_waiter_settled = getattr(
                    waiter, "mark_settled", None
                )
                if mark_waiter_settled is not None:
                    mark_waiter_settled()
            cancelled.append(chunk)
        if cancelled:
            bump("prefetch_cancelled", len(cancelled))
            log.debug(
                "Cancelled %d stale prefetch chunks%s",
                len(cancelled),
                f" ({reason})" if reason else "",
            )
        return len(cancelled)

    def cancel_all_work(self, reason="") -> int:
        return self._cancel_work(reason, prefetch_only=False,
                                 include_inflight=True)

    def submit(self, obj, *args, **kwargs):
        """Submit chunk for download with duplicate prevention."""
        became_foreground = False
        if getattr(obj, 'prefetch', False) and getattr(obj, 'priority', 0) < PRIORITY_PREFETCH:
            obj.prefetch = False
            became_foreground = True
        revived = False
        if not getattr(obj, 'prefetch', False):
            # A live request for rows whose earlier download was cancelled
            # at a deadline: retry it instead of serving a permanent hole.
            revived = _revive_for_request(obj)
        if (
            not obj.permanent_failure
            and not obj.ready.is_set()
            and unanswered_chunks.holds(obj)
        ):
            obj._settle_unanswered()
        if obj.permanent_failure:
            bump('submit_skip_permanent_failure')
            return False
        if getattr(obj, 'cancelled', False):
            bump('submit_skip_cancelled')
            return False
        
        # Per-object coalescing checks
        if obj.ready.is_set():
            bump('submit_skip_already_ready')
            return False
        if obj.in_queue:
            if became_foreground:
                self.reprioritize_queue()
            bump('submit_skip_already_queued')
            return False
        if obj.in_flight:
            bump('submit_skip_in_flight')
            return False

        chunk_id = getattr(obj, 'chunk_id', None)

        # Check if an equivalent chunk is already queued or in flight.  Keep this
        # chunk as a waiter so it receives the downloaded bytes and completion
        # notification instead of waiting forever on a skipped duplicate.
        if chunk_id:
            reprioritize = False
            duplicate_queued = False
            with self._queued_lock:
                if chunk_id in self._queued_chunk_ids:
                    duplicate_queued = True
                    queued_obj = self._queued_chunk_objs.get(chunk_id)
                    if queued_obj is not None:
                        incoming_priority = getattr(obj, 'priority', PRIORITY_PREFETCH)
                        if incoming_priority < getattr(queued_obj, 'priority', incoming_priority):
                            queued_obj.priority = incoming_priority
                            reprioritize = True
                        if not getattr(obj, 'prefetch', False) and getattr(queued_obj, 'prefetch', False):
                            queued_obj.prefetch = False
                            reprioritize = True
                            bump('background_chunk_promoted_live')
                    obj.in_queue = True
                    self._queued_chunk_waiters.setdefault(chunk_id, []).append(obj)
                    bump('submit_skip_id_already_queued')
            if duplicate_queued:
                if reprioritize:
                    self.reprioritize_queue()
                return True

        _begin_download_cycle(obj, revived)
        obj.in_queue = True
        
        # Add to queue
        if chunk_id:
            with self._queued_lock:
                self._queued_chunk_ids.add(chunk_id)
                self._queued_chunk_objs[chunk_id] = obj
        
        obj._profile_queued_at = time.monotonic()
        if not self._enqueue(obj, args, kwargs):
            obj.in_queue = False
            obj._profile_queued_at = None
            if chunk_id:
                with self._queued_lock:
                    self._queued_chunk_ids.discard(chunk_id)
                    self._queued_chunk_objs.pop(chunk_id, None)
            return False
        return True

    def submit_prefetch(self, obj, *args, **kwargs):
        """Typed prefetch admission preserving duplicate coalescing semantics."""
        if not self.WORKING.is_set():
            return PrefetchSubmitStatus.STOPPING
        if not _prefetch_allowed_for(obj):
            return PrefetchSubmitStatus.DISABLED
        if obj.permanent_failure or getattr(obj, "cancelled", False):
            return PrefetchSubmitStatus.CANCELLED
        if obj.ready.is_set():
            return PrefetchSubmitStatus.ALREADY_READY
        if obj.in_queue:
            return PrefetchSubmitStatus.ALREADY_QUEUED
        if obj.in_flight:
            return PrefetchSubmitStatus.ALREADY_ACTIVE
        if unanswered_chunks.holds(obj):
            # As a failure, not as no capacity: the rest of the texture's
            # images are still asked for.
            obj._settle_unanswered()
            return PrefetchSubmitStatus.CANCELLED

        chunk_id = getattr(obj, "chunk_id", None)
        queued_obj = None
        if chunk_id:
            with self._queued_lock:
                queued_obj = self._queued_chunk_objs.get(chunk_id)
                if queued_obj is not None:
                    status = (
                        PrefetchSubmitStatus.ALREADY_ACTIVE
                        if getattr(queued_obj, "in_flight", False)
                        else PrefetchSubmitStatus.ALREADY_QUEUED
                    )
            if queued_obj is not None:
                # The compatibility path registers the waiter and re-keys it.
                self.submit(obj, *args, **kwargs)
                return status

        return (
            PrefetchSubmitStatus.ACCEPTED
            if self.submit(obj, *args, **kwargs)
            else PrefetchSubmitStatus.NO_CAPACITY
        )

    def _complete_duplicate_waiters(self, obj, waiters):
        """Fan out one downloaded chunk result to duplicate Chunk objects."""
        if not waiters:
            return
        for waiter in waiters:
            if waiter is obj or waiter.ready.is_set():
                continue
            waiter.data = obj.data
            waiter.permanent_failure = obj.permanent_failure
            waiter.failure_reason = obj.failure_reason
            waiter.fetchtime = obj.fetchtime
            waiter.url = getattr(obj, 'url', None)
            waiter.in_queue = False
            waiter.in_flight = False
            waiter.ready.set()
            mark_settled = getattr(waiter, "mark_settled", None)
            if mark_settled is not None:
                mark_settled()
            try:
                if tile_completion_tracker is not None and waiter.tile_id:
                    tile_completion_tracker.notify_chunk_ready(waiter.tile_id, waiter)
            except Exception:
                pass

    def _abandon_duplicate_waiters(self, obj):
        chunk_id = getattr(obj, "chunk_id", None)
        if not chunk_id:
            return
        with self._queued_lock:
            waiters = self._queued_chunk_waiters.pop(chunk_id, [])
        obj.cancel()
        mark_settled = getattr(obj, "mark_settled", None)
        if mark_settled is not None:
            mark_settled()
        for waiter in waiters:
            try:
                waiter.in_queue = False
                waiter.in_flight = False
                waiter.cancel()
                mark_waiter_settled = getattr(
                    waiter, "mark_settled", None
                )
                if mark_waiter_settled is not None:
                    mark_waiter_settled()
            except Exception:
                pass

    def show_stats(self):
        while self.WORKING.is_set():
            log.info(f"{self.__class__.__name__} got: {self.count}")
            time.sleep(10)
        log.info(f"Exiting {self.__class__.__name__} stat thread.  Got: {self.count} total")

    def get(self, obj, *args, **kwargs):
        if obj.ready.is_set():
            log.debug(f"{obj} already retrieved.  Exit")
            bump('chunk_get_already_ready')
            return True

        kwargs['idx'] = self.localdata.idx
        kwargs['session'] = getattr(self.localdata, 'session', None) or requests
        result = obj.get(*args, **kwargs)
        self._settle_chunk(obj, result)
        return result

    def _settle_chunk(self, obj, result):
        """Release chunk_id coalescing state and fan out to duplicate waiters."""
        chunk_id = getattr(obj, 'chunk_id', None)
        waiters = []
        if chunk_id:
            with self._queued_lock:
                self._queued_chunk_ids.discard(chunk_id)
                if self._queued_chunk_objs.get(chunk_id) is obj:
                    self._queued_chunk_objs.pop(chunk_id, None)
                if result:
                    waiters = self._queued_chunk_waiters.pop(chunk_id, [])
                    bump('chunk_download_completed')

        if result:
            self._complete_duplicate_waiters(obj, waiters)

        if result:
            mark_settled = getattr(obj, "mark_settled", None)
            if mark_settled is not None:
                mark_settled()

        return result

    def _create_async_stage(self):
        if HTTP2Broker is None:
            return None
        try:
            max_outstanding = resolve_provider_setting("provider_max_in_flight")
            workers = resolve_provider_setting("download_dispatch_workers")
        except Exception:
            log.exception("Falling back to synchronous downloads")
            return None
        return _BrokerDownloadStage(self, max_outstanding, workers)

    def _dispatch_async(self, obj, args, kwargs, idx) -> bool:
        stage = self._async_stage
        if stage is None:
            return False
        if obj.ready.is_set():
            # Matches the fast path in get(); cheap enough to run inline.
            return False
        return stage.dispatch(obj, args, kwargs, idx)


def _create_chunk_getter(num_workers: int):
    """
    Factory function to create the chunk getter.
    
    Uses Python ChunkGetter with per-thread connection pooling via requests.Session.
    Each worker thread maintains its own HTTP session for connection reuse.
    
    Native aopipeline components (AoCache, AoDDS) are used for cache I/O and
    DDS building where parallel native processing provides clear benefits.
    """
    log.info(f"Using ChunkGetter ({num_workers} workers)")
    return ChunkGetter(num_workers)


def _resolve_getter_workers():
    """Size the chunk worker pool for this process.

    With the broker configured the workers no longer own a socket for the
    whole round trip: they only hand chunks to the async stage, which caps
    real network concurrency at ``provider_max_in_flight``.  A handful of
    coordination threads (``download_dispatch_workers``) is therefore enough,
    and a large ``fetch_threads`` value would only add context switching.
    Without a broker the legacy sizing still applies, because each worker
    then blocks on its own synchronous request.
    """

    if _broker_env_configured():
        try:
            workers = max(1, int(resolve_provider_setting("download_dispatch_workers")))
        except Exception:
            log.exception(
                "Could not resolve download_dispatch_workers; using legacy sizing"
            )
        else:
            log.info(
                "Broker configured: using %d coordination workers "
                "(network concurrency is provider_max_in_flight)",
                workers,
            )
            return workers

    requested = max(1, int(getattr(CFG.autoortho, "fetch_threads", 32)))
    max_concurrent = resolve_provider_setting("provider_max_in_flight")
    if os.getenv("AO_RUN_MODE") not in ("mount_worker", "macfuse_worker"):
        max_concurrent = min(max_concurrent, 8)
    workers = min(
        requested,
        max_concurrent,
        max(8, min(64, CURRENT_CPU_COUNT * 2)),
    )
    if workers != requested:
        log.warning(
            "Clamping fetch_threads from %d to %d for this process "
            "(in-flight budget: %d)",
            requested,
            workers,
            max_concurrent,
        )
    return workers


class LazyChunkGetter:
    def __init__(self):
        self._instance = None
        self._lock = threading.Lock()

    @property
    def initialized(self):
        return self._instance is not None

    def _get(self):
        if self._instance is None:
            with self._lock:
                if self._instance is None:
                    self._instance = _create_chunk_getter(
                        _resolve_getter_workers()
                    )
        return self._instance

    def submit(self, *args, **kwargs):
        return self._get().submit(*args, **kwargs)

    def reprioritize_queue(self):
        if self._instance is not None:
            return self._instance.reprioritize_queue()

    def cancel_all_work(self, *args, **kwargs):
        if self._instance is not None:
            return self._instance.cancel_all_work(*args, **kwargs)

    def cancel_prefetch_work(self, *args, **kwargs):
        if self._instance is not None:
            return self._instance.cancel_prefetch_work(*args, **kwargs)

    def stop(self):
        if self._instance is not None:
            self._instance.stop()
            self._instance = None

    def __getattr__(self, name):
        return getattr(self._get(), name)


chunk_getter = LazyChunkGetter()

#class TileGetter(Getter):
#    def get(self, obj, *args, **kwargs):
#        log.debug(f"{obj}, {args}, {kwargs}")
#        return obj.get(*args)
#
#tile_getter = TileGetter(8)

log.info(f"chunk_getter: {chunk_getter}")

# ============================================================================
# NATIVE PIPELINE WARMUP
# ============================================================================
# Pre-warm the native decode pipeline for optimal first-tile performance.
# This initializes persistent TurboJPEG handles, OpenMP thread pool, and
# pre-faults buffer pool memory pages to eliminate cold-start latency.
# ============================================================================

def _warmup_native_pipeline():
    """Pre-warm native pipeline for optimal first-tile performance.

    Early init: creates persistent decoder handles and warms the OpenMP
    thread pool.  If a real buffer pool is available later (via
    ``start_predictive_dds``), ``warmup_full`` is called again with it
    to pre-fault the pool's memory pages.
    """
    try:
        try:
            from autoortho.aopipeline import AoDecode
        except ImportError:
            try:
                from aopipeline import AoDecode
            except ImportError:
                return  # Native not available

        if not AoDecode.is_available():
            return

        # Initialize persistent decoders (one per OpenMP thread) and warm
        # the OpenMP thread pool.  No buffer pool needed at this stage.
        AoDecode.init_persistent_decoders()
        AoDecode.warmup_full()  # pool=None — just warms decoders + OpenMP
        log.info("Native decode pipeline pre-warmed (decoders + OpenMP)")
    except Exception as e:
        log.debug(f"Native decode warmup failed: {e}")

    # Also warm the native cache I/O thread pool
    try:
        try:
            from autoortho.aopipeline import AoCache
        except ImportError:
            try:
                from aopipeline import AoCache
            except ImportError:
                return

        if AoCache.is_available():
            AoCache.warmup_threads()
            log.info("Native cache I/O thread pool pre-warmed")
    except Exception as e:
        log.debug(f"Native cache warmup failed: {e}")

# Call warmup during module init if native pipeline is being used
if get_pipeline_mode() != PIPELINE_MODE_PYTHON:
    _warmup_native_pipeline()
#log.info(f"tile_getter: {tile_getter}")


# ============================================================================
# ASYNC CACHE WRITER
# ============================================================================
# A lightweight executor for background cache writes. This allows downloaded
# chunks to be marked as "ready" immediately after download, rather than
# waiting for disk I/O to complete. Cache writes are fire-and-forget since
# a failed write only affects future cache hits, not current processing.
#
# Using 2 workers: cache writes are I/O-bound, not CPU-bound, so a small pool
# is sufficient. More workers would just contend on disk I/O.
# ============================================================================
_cache_write_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="cache_writer"
)

_cache_write_pending_bytes = 0
_cache_write_pending_lock = threading.Lock()
_lt_cache_write_pending_bytes = 0
_lt_cache_write_pending_lock = threading.Lock()


def _cache_write_limit_bytes() -> int:
    try:
        value = int(
            float(getattr(CFG.autoortho, "cache_write_buffer_mb", 256))
            * 1048576
        )
    except (TypeError, ValueError):
        value = 256 * 1048576
    return max(16 * 1048576, value)


def _configure_chunk_store() -> None:
    """Turn the packed chunk store on or off from ``[cache] chunk_store``.

    Imported legacy chunks of the low-zoom base and of kept tiles stay out
    of eviction, as their files were.
    """
    enabled = _get_bool_config(getattr(CFG, "cache", None), "chunk_store", True)
    chunk_store.configure(enabled, max_pending_bytes=_cache_write_limit_bytes())
    if enabled:
        try:
            chunk_store.set_legacy_keep(
                kept_imagery.protector(
                    str(CFG.paths.cache_dir),
                    low_zoom_base.protector(
                        streaming_options.flag("low_zoom_base"),
                        _base_max_zoom(),
                    ),
                )
            )
        except Exception as exc:
            log.debug(f"Chunk store keep predicate unavailable: {exc}")


def _lt_cache_write_limit_bytes() -> int:
    try:
        value = int(
            float(
                getattr(
                    CFG.autoortho,
                    "long_term_cache_write_buffer_mb",
                    128,
                )
            )
            * 1048576
        )
    except (TypeError, ValueError):
        value = 128 * 1048576
    return max(16 * 1048576, value)


def _release_pending_bytes(kind: str, byte_count: int) -> None:
    global _cache_write_pending_bytes, _lt_cache_write_pending_bytes
    if kind == "local":
        with _cache_write_pending_lock:
            _cache_write_pending_bytes = max(
                0, _cache_write_pending_bytes - byte_count
            )
            profile_gauge(
                "cache_write.pending_bytes",
                _cache_write_pending_bytes,
            )
    else:
        with _lt_cache_write_pending_lock:
            _lt_cache_write_pending_bytes = max(
                0, _lt_cache_write_pending_bytes - byte_count
            )
            profile_gauge(
                "lt_cache_write.pending_bytes",
                _lt_cache_write_pending_bytes,
            )


def _submit_bounded_cache_write(
    executor,
    function,
    *args,
    byte_count: int,
    kind: str,
) -> bool:
    global _cache_write_pending_bytes, _lt_cache_write_pending_bytes
    byte_count = max(0, int(byte_count))
    if not disk_brake.writes_allowed():
        bump(f"{kind}_cache_write_disk_brake")
        return False
    if kind == "local":
        lock = _cache_write_pending_lock
        limit = _cache_write_limit_bytes()
    else:
        lock = _lt_cache_write_pending_lock
        limit = _lt_cache_write_limit_bytes()

    with lock:
        pending = (
            _cache_write_pending_bytes
            if kind == "local"
            else _lt_cache_write_pending_bytes
        )
        if pending + byte_count > limit:
            bump(f"{kind}_cache_write_backpressure")
            return False
        if kind == "local":
            _cache_write_pending_bytes += byte_count
            current = _cache_write_pending_bytes
        else:
            _lt_cache_write_pending_bytes += byte_count
            current = _lt_cache_write_pending_bytes
        gauge_prefix = "cache_write" if kind == "local" else "lt_cache_write"
        profile_gauge(f"{gauge_prefix}.pending_bytes", current)

    try:
        future = executor.submit(function, *args)
    except Exception:
        _release_pending_bytes(kind, byte_count)
        return False
    future.add_done_callback(
        lambda _future: _release_pending_bytes(kind, byte_count)
    )
    return True


_configure_chunk_store()


# --------------------------------------------------- images of saved levels
# The user's decision (2026-12-09; orthostreamxp-gap-plan.md, B1 and B2): once
# a texture level is saved to its cache file, the downloaded images it was
# built from are not kept on disk. Kept: the low-zoom base and kept imagery
# (FLAG_KEEP), and the images of textures partly built. An image waits
# SAVED_IMAGE_WINDOW_S in the chunk store's memory; a saved level consumes
# it before it is ever written. AO_KEEP_SAVED_IMAGES=1 (read once) keeps
# every image as before: no hold, nothing consumed, nothing dropped.


def _env_switch(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


_forget_saved_images = not _env_switch("AO_KEEP_SAVED_IMAGES")
SAVED_IMAGE_WINDOW_S = 180.0


def _release_jpeg_budget(nbytes):
    """Bytes charged to the JPEG budget at put that will not stay on disk:
    forgotten, dropped, or deleted rows of saved levels."""
    manager = disk_budget_manager
    if manager is not None and nbytes > 0:
        try:
            manager.account_jpeg(-int(nbytes))
        except Exception as exc:
            log.debug(f"JPEG budget release failed: {exc}")


def _parse_tile_id(tile_id):
    """``"{row}_{col}_{maptype}_{zoom}"`` -> ``(row, col, maptype, zoom)``, or None."""
    try:
        row, col, rest = str(tile_id).split("_", 2)
        maptype, zoom = rest.rsplit("_", 1)
        return int(row), int(col), maptype, int(zoom)
    except (TypeError, ValueError):
        return None


def _texture_in_progress(tile_id):
    """Whether a prefetched image nothing consumed is kept at the end of its
    window: its texture has partial progress.

    That is: X-Plane has the texture open now (the tile cache's ``refs``),
    or read it in the last 20 minutes (the prefetch ledger's reads, which
    outlive the tile in memory), or a build of it is still to come: a level
    job, a whole-texture build waiting for its images (the completion
    tracker) or queued (the background builder). A build reads the images
    from the store once the tile has left memory. A texture with none of
    these was fetched for a read that did not come: its images are dropped.
    Plain lookups, no locks: a stale answer costs one image kept or fetched.
    """
    parsed = _parse_tile_id(tile_id)
    if parsed is None:
        return True
    row, col, maptype, zoom = parsed
    tiles = getattr(getattr(spatial_prefetcher, "_tile_cacher", None), "tiles", None)
    if tiles is not None:
        tile = tiles.get(tile_id)
        if tile is not None and (getattr(tile, "refs", 0) or 0) > 0:
            return True
    for pending in (
        getattr(tile_completion_tracker, "_tracked_tiles", None),
        getattr(background_dds_builder, "_requests", None),
    ):
        if pending is not None and tile_id in pending:
            return True
    if tile_ledger.read_level(
        prefetch_ledger.ledger_key(row, col, zoom), time.monotonic()
    ) is not None:
        return True
    has_jobs = getattr(level_build_queue, "has_jobs_for", None)
    if has_jobs is not None and has_jobs((row, col, maptype, zoom)):
        return True
    # Partly built: the cache file holds some levels but not level 0 (a live
    # open rebuilds those levels from their images).
    cache = dynamic_dds_cache
    cacher = getattr(spatial_prefetcher, "_tile_cacher", None)
    if cache is not None and cacher is not None:
        try:
            target = cacher._get_target_zoom_level(zoom, row=row, col=col)
            finest = cache.finest_level(row, col, maptype, zoom, target)
            if finest is not None and finest > 0:
                return True
        except Exception:
            return True
    return False


def _configure_saved_image_policy():
    """The chunk store holds downloaded images before writing them (B1)."""
    if not _forget_saved_images:
        return
    chunk_store.configure_write_policy(
        delay_s=SAVED_IMAGE_WINDOW_S,
        max_pending_bytes=_cache_write_limit_bytes(),
        keep_predicate=_texture_in_progress,
        on_released=_release_jpeg_budget,
        # No counter callback: the store's stats reach STATS as
        # chunk_store_<name> through _publish_chunk_store_stats, which
        # would count them a second time.
    )


def _base_max_zoom():
    """The finest zoom of the low-zoom base (low_zoom_base.base_max_zoom)."""
    return low_zoom_base.base_max_zoom(
        streaming_options.number("low_zoom_base_max_zoom")
    )


def _is_base_zoom(zoom):
    """A zoom of the low-zoom base: its images feed the base levels and are
    kept for good (FLAG_KEEP). ZL13 and coarser by default: the four ZL13
    images a ZL16 texture's base level is built from (low_zoom_base.py)."""
    return streaming_options.flag("low_zoom_base") and int(zoom) <= _base_max_zoom()


def _level_chunk_keys(tile, zoom):
    """The ``(col, row)`` of a texture's images at ``zoom``, or None when one
    image covers more than this texture (neighbours use it too)."""
    zoom = int(zoom)
    diff = int(tile.tilename_zoom) - zoom
    if diff >= 0:
        width, height = int(tile.width) >> diff, int(tile.height) >> diff
        if width < 1 or height < 1:
            return None
        col, row = int(tile.col) >> diff, int(tile.row) >> diff
    else:
        width, height = int(tile.width) << -diff, int(tile.height) << -diff
        col, row = int(tile.col) << -diff, int(tile.row) << -diff
    return [(c, r) for r in range(row, row + height) for c in range(col, col + width)]


def _texture_footprint_rows(row, col, size, zoom, at):
    """Inclusive (row0, row1, col0, col1) at zoom ``at`` of a texture of
    ``size`` x ``size`` images at ``zoom`` whose first image is (col, row)."""
    if at <= zoom:
        shift = zoom - at
        return row >> shift, (row + size - 1) >> shift, col >> shift, (col + size - 1) >> shift
    shift = at - zoom
    return row << shift, ((row + size) << shift) - 1, col << shift, ((col + size) << shift) - 1


def _shared_with_other_zooms(tile):
    """What ``tile`` shares with textures of another tile-name zoom over its
    ground, as a test ``shared(zoom, col, row)``; None when it cannot tell
    (the terrain index is not ready yet): then nothing is consumed.

    An airport texture (tile-name zoom 18 and finer) lies inside a texture of
    zoom 16 or 17, which uses the same images at its own zooms: those are
    shared everywhere. A texture of zoom 17 or coarser shares the images
    under the airport textures the terrain index places inside it.
    """
    z = int(tile.tilename_zoom)
    row, col = int(tile.row), int(tile.col)
    size = max(int(getattr(tile, "width", 16) or 16), int(getattr(tile, "height", 16) or 16))
    if z >= 18:
        cacher = getattr(spatial_prefetcher, "_tile_cacher", None)
        coarsest_finest = None
        for zl in (16, 17):
            shift = z - zl
            r = ((row >> shift) // 16) * 16
            c = ((col >> shift) // 16) * 16
            try:
                mz = int(cacher._get_target_zoom_level(zl, row=r, col=c)) if cacher else None
            except Exception:
                mz = None
            if mz is None:
                return None
            coarsest_finest = mz if coarsest_finest is None else max(coarsest_finest, mz)
        return lambda zoom, c, r, upto=coarsest_finest: int(zoom) <= upto
    with _terrain_lookups_lock:
        lookups = list(_terrain_lookups)
    if not lookups:
        return lambda zoom, c, r: False
    if not all(getattr(lookup, "is_ready", False) for lookup in lookups):
        return None
    lat, lon = TerrainTileLookup._tile_to_latlon(row, col, z)
    # Half the texture's diagonal in nautical miles, and an airport texture's.
    radius_nm = size / float(2 ** z) * 360.0 * 60.0 * 0.75 + 1.0
    rects = []
    for r_u, c_u, _maptype, z_u in get_highzoom_tiles_near(lat, lon, radius_nm):
        z_u = int(z_u)
        if z_u <= z:
            continue
        r0, r1, c0, c1 = _texture_footprint_rows(int(r_u), int(c_u), 16, z_u, z)
        if r1 < row or r0 >= row + size or c1 < col or c0 >= col + size:
            continue
        rects.append((int(r_u), int(c_u), z_u))
    if not rects:
        return lambda zoom, c, r: False

    def shared(zoom, c, r):
        for r_u, c_u, z_u in rects:
            r0, r1, c0, c1 = _texture_footprint_rows(r_u, c_u, 16, z_u, int(zoom))
            if r0 <= r <= r1 and c0 <= c <= c1:
                return True
        return False

    return shared


def _consume_saved_level_images(tile, levels=None, mm0_manifest=None):
    """Levels of ``tile`` landed in its cache file: their images are not kept.

    ``levels`` None means the whole texture (a complete store). Images of
    level 0 go only where its row manifests say the file holds the
    provider's image there; while any row of level 0 holds something else,
    the texture is not finished and the coarser levels keep their images
    (the lower-zoom fallbacks of its holes read them).
    Base zooms (kept for good), zooms outside the store and images shared
    with neighbouring textures are left alone. Returns the images handed to
    the store. Never raises: a failure keeps the images.
    """
    if not _forget_saved_images:
        return 0
    if levels is not None:
        # A level store: the texture is partly built, and a live open does
        # not read the levels a partial file holds (it rebuilds them from
        # their images), nor do the level-0 fallbacks: its images are kept.
        return 0
    try:
        if str(getattr(CFG.autoortho, "max_zoom_mode", "fixed")).lower() == "dynamic":
            # The target zoom moves with altitude and the file is per target:
            # the other target's build needs these images.
            return 0
        store = chunk_store.store_for(getattr(tile, "cache_dir", None))
        if store is None:
            return 0
        shared = _shared_with_other_zooms(tile)
        if shared is None:
            return 0
        protect = getattr(disk_budget_manager, "protect_jpeg", None) if disk_budget_manager else None
        max_zoom = int(tile.max_zoom)
        max_mipmap = int(tile.max_mipmap)
        min_zoom = max(int(getattr(tile, "min_zoom", 0) or 0), 0)
        complete = levels is None
        wanted = range(max_mipmap + 1) if complete else levels
        # A level stretched from a coarser one was not built from its images.
        stretched = set(getattr(tile, "_standin_mipmaps", None) or ())
        wanted = sorted({
            int(level) for level in wanted
            if 0 <= int(level) <= max_mipmap and int(level) not in stretched
        })
        exact_mm0 = None
        if 0 in wanted:
            manifests = dict(mm0_manifest or {})
            rows = int(getattr(tile, "chunks_per_col", 0) or 0)
            if not manifests or set(manifests) != set(range(rows)):
                if complete:
                    return 0  # finished or not, it cannot tell: all kept
                wanted.remove(0)
            else:
                exact_mm0 = {
                    (row, column)
                    for row, manifest in manifests.items()
                    for column, source in enumerate(manifest.sources)
                    if source == int(MipmapSource.TARGET_PROVIDER)
                }
                if complete and not all(m.is_exact for m in manifests.values()):
                    # Not served as it is (healing rebuilds level 0 from
                    # images): all kept.
                    return 0
        handed = 0
        for level in wanted:
            zoom = max_zoom - level
            if zoom < min_zoom or zoom > 24 or _is_base_zoom(zoom):
                continue
            keys = _level_chunk_keys(tile, zoom)
            if not keys:
                continue
            if level == 0:
                first_col, first_row = keys[0]
                keys = [
                    (c, r) for c, r in keys
                    if (r - first_row, c - first_col) in exact_mm0
                ]
                if not keys:
                    continue
            keys = [
                (c, r) for c, r in keys
                if not shared(zoom, c, r)
                and not (protect and protect(f"{c}_{r}_{zoom}_{tile.maptype}.jpg"))
            ]
            if not keys:
                continue
            store.consume(tile.maptype, zoom, keys)
            handed += len(keys)
        return handed
    except Exception as exc:
        log.debug(f"Images of saved levels of {getattr(tile, 'id', '?')} kept: {exc}")
        return 0


def _saved_levels_callback(tile, levels=None, mm0_manifest=None):
    """For a store handed to the DDS cache: consume the images once it lands."""
    if not _forget_saved_images:
        return None
    levels = None if levels is None else tuple(levels)
    return lambda: _consume_saved_level_images(tile, levels, mm0_manifest)


def _store_callback_kwargs(cache, callback):
    """``on_stored`` for a DDS cache that runs it (fakes in tests may not)."""
    # ``is True``: a mock's attribute is truthy too.
    if callback is None or getattr(cache, "stored_callbacks", False) is not True:
        return {}
    return {"on_stored": callback}


def _publish_chunk_store():
    """The chunk store's bytes held in memory (B1), for the flight logs."""
    try:
        pending = delayed = 0
        for store in chunk_store.open_stores():
            pending += int(store.pending_bytes)
            delayed += int(store.delayed_bytes)
        pid = os.getpid()
        set_stat(f"chunk_store_pending_bytes:{pid}", pending)
        set_stat(f"chunk_store_delayed_bytes:{pid}", delayed)
        profile_gauge("chunk_store.pending_bytes", pending)
    except Exception as exc:  # statistics only
        log.debug(f"Chunk store gauges failed: {exc}")


_configure_saved_image_policy()

_lt_cache_write_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="lt_cache_writer"
)

# LT cache I/O is offloaded to a small bounded pool so a hung backing FS
# (e.g. NFS) can't block FUSE threads or stack up unbounded probe threads.
_lt_io_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="lt_io"
)

_lt_cache_available = True
_lt_cache_retry_after = 0.0
_lt_cache_state_lock = threading.Lock()
_LT_CACHE_TIMEOUT = 3.0
_LT_CACHE_RETRY_INTERVAL = 30.0


def _lt_chunk_shard(chunk_id: str) -> str:
    """1-byte shard key (256 buckets) for LT cache fan-out."""
    return hashlib.blake2b(chunk_id.encode(), digest_size=1).hexdigest()


def _lt_chunk_path(lt_dir: str, chunk_id: str) -> str:
    return os.path.join(lt_dir, _lt_chunk_shard(chunk_id), f"{chunk_id}.jpg")


_LT_CACHE_DIR_RESOLVED: tuple = (False, None)  # (initialized, value)


def _resolve_lt_cache_dir() -> str | None:
    """Read ``CFG.paths.long_term_cache_dir`` once and cache the normalized value.

    Per-chunk Chunk.__init__ used to repeat this getattr+str+strip; cache it so
    chunk creation stays cheap when LT cache is disabled (the common case).
    """
    global _LT_CACHE_DIR_RESOLVED
    initialized, value = _LT_CACHE_DIR_RESOLVED
    if initialized:
        return value
    raw = str(getattr(CFG.paths, 'long_term_cache_dir', '') or '').strip()
    value = raw if raw else None
    _LT_CACHE_DIR_RESOLVED = (True, value)
    return value


def _lt_call_with_timeout(fn, *args, on_timeout=None, default=False):
    """Run ``fn(*args)`` on the LT executor and return its result, or ``default``
    on timeout/error. Calls ``on_timeout()`` (if given) when the deadline fires."""
    try:
        return _lt_io_executor.submit(fn, *args).result(timeout=_LT_CACHE_TIMEOUT)
    except concurrent.futures.TimeoutError:
        if on_timeout:
            on_timeout()
        return default
    except Exception:
        return default


def _lt_probe_dir(dir_path: str) -> bool:
    return _lt_call_with_timeout(os.path.isdir, dir_path)


def _lt_available(dir_path: str | None = None) -> bool:
    global _lt_cache_available, _lt_cache_retry_after
    with _lt_cache_state_lock:
        if _lt_cache_available:
            return True
        if time.monotonic() < _lt_cache_retry_after:
            return False
    # Probe outside the lock — _lt_probe_dir blocks on the executor.
    if dir_path and not _lt_probe_dir(dir_path):
        with _lt_cache_state_lock:
            _lt_cache_retry_after = time.monotonic() + _LT_CACHE_RETRY_INTERVAL
        log.debug("LT cache dir still unreachable, retrying in 30s")
        return False
    with _lt_cache_state_lock:
        _lt_cache_available = True
    return True


def _lt_mark_unavailable(retry_interval: float = _LT_CACHE_RETRY_INTERVAL):
    global _lt_cache_available, _lt_cache_retry_after
    with _lt_cache_state_lock:
        _lt_cache_available = False
        _lt_cache_retry_after = time.monotonic() + retry_interval
    log.warning(f"LT cache unavailable, skipping for {retry_interval:.0f}s")


def _lt_read_bytes(path: str):
    """Read a file via the LT executor with timeout. Returns bytes or None."""
    return _lt_call_with_timeout(
        Path(path).read_bytes,
        on_timeout=_lt_mark_unavailable,
        default=None,
    )


def _cleanup_temp(path: str):
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception as e:
        log.debug(f"_cleanup_temp({path}): {e}")


# Tracks the errno from the most recent failed _atomic_write per write directory.
# Keyed by parent dir (not full path) to bound size to O(dirs) not O(chunks).
# Consulted by _save_to_dir to choose the right LT cache backoff interval.
_atomic_write_last_errno: dict[str, int] = {}

# Write directories _atomic_write has already created. os.makedirs costs three
# file-system calls (about 0.1 ms on Windows) and ran once per chunk written; a
# directory removed later (cache cleanup) is dropped from here on the failed
# write and created again.
_known_write_dirs: set[str] = set()
_MAX_KNOWN_WRITE_DIRS = 65_536


def _atomic_write(target_path: str, data: bytes) -> bool:
    """Atomically write ``data`` to ``target_path`` via tempfile + ``os.replace``.

    Creates the parent dir, retries on transient Windows file-lock errors
    (WinError 5/32/33). Returns True on success or already-exists; False on
    failure. Bookkeeping (disk budget, stats) is the caller's responsibility.
    """
    write_dir = os.path.dirname(target_path)
    dir_was_known = write_dir in _known_write_dirs
    if not dir_was_known:
        try:
            os.makedirs(write_dir, exist_ok=True)
        except OSError as e:
            log.debug(f"_atomic_write: makedirs failed for {write_dir}: {e}")
            return False
        if len(_known_write_dirs) >= _MAX_KNOWN_WRITE_DIRS:
            _known_write_dirs.clear()
        _known_write_dirs.add(write_dir)

    if os.path.exists(target_path):
        try:
            _chunk_cache_index.mark_present(target_path)
        except NameError:
            pass
        return True

    temp_filename = os.path.join(
        write_dir, f".{os.path.basename(target_path)}.{uuid.uuid4().hex}.tmp"
    )
    try:
        with open(temp_filename, 'wb') as h:
            h.write(data)
    except FileNotFoundError:
        _known_write_dirs.discard(write_dir)
        if dir_was_known:
            # The directory went away after it was created: create it again.
            return _atomic_write(target_path, data)
        try:
            _chunk_cache_index.invalidate(target_path)
        except NameError:
            pass
        return False
    except OSError as e:
        _known_write_dirs.discard(write_dir)
        _atomic_write_last_errno[write_dir] = e.errno
        _cleanup_temp(temp_filename)
        log.warning(f"_atomic_write: failed to write temp for {target_path}: {e}")
        return False
    except Exception as e:
        _cleanup_temp(temp_filename)
        log.warning(f"_atomic_write: failed to write temp for {target_path}: {e}")
        return False

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            if os.path.exists(target_path):
                _cleanup_temp(temp_filename)
                try:
                    _chunk_cache_index.mark_present(target_path)
                except NameError:
                    pass
                return True
            os.replace(temp_filename, target_path)
            try:
                _chunk_cache_index.mark_present(target_path)
            except NameError:
                pass
            return True
        except FileExistsError:
            _cleanup_temp(temp_filename)
            try:
                _chunk_cache_index.mark_present(target_path)
            except NameError:
                pass
            return True
        except OSError as e:
            if getattr(e, 'winerror', None) in (5, 32, 33) and attempt < max_attempts:
                time.sleep(0.05 * attempt)
                continue
            _known_write_dirs.discard(write_dir)
            _cleanup_temp(temp_filename)
            log.warning(f"_atomic_write: failed to replace {target_path}: {e}")
            return False
    return False


def _async_cache_write(chunk, data):
    """Fire-and-forget cache write. Errors are logged but don't affect processing."""
    try:
        # Check if cache directory still exists (may have been cleaned up by temp directory)
        # This prevents errors when diagnose() temp directories are deleted before async write
        if not os.path.exists(chunk.cache_dir):
            log.debug(f"Cache dir gone for {chunk}, skipping async write")
            return
        chunk.save_cache(data=data)
    except (FileNotFoundError, OSError) as e:
        # Directory may have been deleted between check and write (race condition)
        # This is expected for temporary directories, so just log at debug level
        log.debug(f"Async cache write skipped for {chunk}: {e}")
    except Exception as e:
        log.debug(f"Async cache write failed for {chunk}: {e}")


def shutdown_cache_writer():
    """Shut down the cache write executors. Local writes block to flush; LT writes
    drop in flight (the LT path may be on a slow/hung backing FS at exit time)."""
    try:
        _cache_write_executor.shutdown(wait=True)
    except Exception as e:
        log.debug(f"shutdown_cache_writer: local executor shutdown failed: {e}")
    try:
        # Commits what the chunk store still holds, then closes its files.
        chunk_store.close_all()
    except Exception as e:
        log.debug(f"shutdown_cache_writer: chunk store close failed: {e}")
    try:
        _lt_cache_write_executor.shutdown(wait=False)
    except Exception as e:
        log.debug(f"shutdown_cache_writer: LT executor shutdown failed: {e}")
    try:
        _lt_io_executor.shutdown(wait=False)
    except Exception as e:
        log.debug(f"shutdown_cache_writer: LT IO executor shutdown failed: {e}")


def flush_cache_writer(timeout=30.0):
    """Wait for all pending cache writes to complete.
    
    This is useful for tests that need to verify cache contents after
    get_img() returns. Since cache writes are asynchronous, you need to
    call this before checking for cached files.
    
    This function shuts down the executor and recreates it to ensure
    all pending tasks complete. This is the only reliable way to guarantee
    all writes are flushed on all platforms (especially Windows).
    
    Args:
        timeout: Maximum time to wait in seconds (default: 30.0)
    """
    global _cache_write_executor
    try:
        # Shutdown with wait=True ensures ALL pending tasks complete
        _cache_write_executor.shutdown(wait=True)
    except Exception:
        pass
    try:
        chunk_store.flush_all(timeout)
    except Exception:
        pass
    finally:
        # Recreate the executor for subsequent operations
        _cache_write_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="cache_writer"
        )


# ============================================================================
# TERRAIN TILE LOOKUP
# ============================================================================
# Provides on-demand lookup of .ter files to discover actual zoom levels.
# Uses lazy file existence checks instead of pre-indexing to handle
# sceneries with millions of .ter files efficiently.
#
# Critical for predictive DDS generation: Without this, the prefetcher might
# guess ZL16 based on altitude, but if the .ter file says ZL18 (airport tile),
# the prefetched DDS would be at the wrong zoom level - a complete miss!
#
# Design for scale:
# - NO pre-indexing (avoids 600MB+ RAM for 5M tiles)
# - NO startup delay (avoids 30-60s scan)
# - Lazy os.path.exists() checks (~0.1ms each, only when needed)
#
# Maptype handling:
# - .ter files are always "BI" in standard AutoOrtho sceneries
# - Custom Ortho4XP tiles may use other maptypes (EOX, Arc, etc.)
# - We default to checking only "BI" for efficiency
# - When X-Plane requests a DDS with a different maptype, we add it to
#   the known maptypes set and check it in future lookups
# ============================================================================

# Module-level set of discovered maptypes from actual X-Plane requests
# Starts with just "BI", grows if custom tiles use other providers
_discovered_maptypes: set = {"BI"}
_discovered_maptypes_lock = threading.Lock()


def register_discovered_maptype(maptype: str) -> None:
    """
    Register a maptype discovered from an actual X-Plane DDS request.
    
    Called from FUSE layer when X-Plane requests a DDS with a maptype
    other than "BI". This adapts the terrain lookup to also check
    for custom tile maptypes.
    """
    global _discovered_maptypes
    with _discovered_maptypes_lock:
        if maptype not in _discovered_maptypes:
            _discovered_maptypes.add(maptype)
            log.info(f"TerrainTileLookup: Discovered custom maptype '{maptype}', "
                    f"will now check for it in terrain lookups")


def get_discovered_maptypes() -> set:
    """Get the current set of discovered maptypes."""
    with _discovered_maptypes_lock:
        return _discovered_maptypes.copy()


class TerrainTileLookup:
    """
    Lazy lookup of .ter files in scenery terrain folders.
    
    Instead of pre-indexing millions of files (which would use 600MB+ RAM
    and take 30-60s at startup), this class performs on-demand file
    existence checks when tiles are needed.
    
    Maptype strategy:
    - Default: Check only "BI" (standard for AutoOrtho sceneries)
    - Adaptive: When X-Plane requests a DDS with a different maptype,
      it gets registered and future lookups will also check for it
    - This handles custom Ortho4XP tiles without upfront I/O penalty
    
    Cost per prefetch cycle:
    - 1 maptype × 6 zooms × os.path.exists() = ~0.6ms (uncached)
    - Additional maptypes only added when evidence of custom tiles
    
    File format checked:
    - {row}_{col}_{maptype}{zoom}.ter
    
    Example: 10880_10432_BI16.ter → row=10880, col=10432, maptype=BI, zoom=16
    """
    
    INDEX_SCHEMA_VERSION = 1

    def __init__(
        self,
        terrain_folder: str,
        scenery_name: str,
        *,
        build_async: bool = True,
        index_cache_dir: Optional[str] = None,
    ):
        """
        Args:
            terrain_folder: Path to the terrain folder (e.g., .../z_ao_na/terrain)
            scenery_name: Human-readable name for logging (e.g., "z_ao_na")
        """
        self._terrain_folder = terrain_folder
        self._scenery_name = scenery_name
        self._folder_exists = os.path.isdir(terrain_folder)
        
        # Simple LRU cache for recent lookups to avoid repeated fs checks
        # Key: (row, col, maptype, zoom) → Value: bool (exists)
        self._cache: Dict[Tuple[int, int, str, int], bool] = {}
        # The prefetch corridor holds some thousands; a smaller cache would
        # drop them between two looks at it.
        self._cache_max_size = 40000  # ~4MB max
        self._cache_lock = threading.Lock()
        
        # Stats
        self._lookups = 0
        self._cache_hits = 0
        self._files_found = 0

        # Sparse spatial index for high-zoom tiles (ZL18, ZL19)
        # These are airport tiles — sparse but important for prefetching.
        # Bucketed by 1° lat/lon cells for O(1) lookup.
        # Built once at mount time via glob (typically <50ms for a few hundred files).
        self._highzoom_index: Dict[Tuple[int, int], List[Tuple[int, int, str, int]]] = {}
        self._highzoom_count = 0
        self._index_lock = threading.Lock()
        # Tiles known from streamed DSFs, which have no .ter files on disk.
        self._virtual: set = set()
        self._virtual_highzoom: Dict[Tuple[int, int], List[Tuple[int, int, str, int]]] = {}
        # All of them by 1 degree cell of their centre: (tile, lat, lon).
        self._virtual_cells: Dict[
            Tuple[int, int], List[Tuple[Tuple[int, int, str, int], float, float]]
        ] = {}
        self._index_ready = threading.Event()
        self._index_cancel = threading.Event()
        self._index_error = None
        self._index_thread = None
        cache_root = index_cache_dir or os.path.join(
            str(CFG.paths.cache_dir), "terrain_index"
        )
        cache_key = hashlib.sha256(
            os.path.normcase(os.path.abspath(terrain_folder)).encode("utf-8")
        ).hexdigest()
        self._index_cache_path = os.path.join(cache_root, f"{cache_key}.json")

        if self._folder_exists:
            if build_async:
                self._index_thread = threading.Thread(
                    target=self._load_or_build_highzoom_index,
                    name=f"TerrainIndex-{scenery_name}",
                    daemon=True,
                )
                self._index_thread.start()
            else:
                self._load_or_build_highzoom_index()
        else:
            streaming = os.path.isfile(
                os.path.join(os.path.dirname(terrain_folder), "ao_stream.json")
            )
            # A streaming package generates its .ter files; its tiles arrive
            # through add_virtual_tiles instead.
            (log.debug if streaming else log.warning)(
                f"TerrainTileLookup: Folder not found: {terrain_folder}"
            )
            self._index_ready.set()
    
    def get_tiles_for_position(self, lat: float, lon: float,
                               maptype_filter: Optional[str] = None,
                               zoom_range: Tuple[int, int] = (14, 19)
                               ) -> List[Tuple[int, int, str, int]]:
        """
        Find all .ter files that exist at a geographic position.
        
        Performs lazy file existence checks for each zoom level.
        
        Args:
            lat: Latitude in degrees
            lon: Longitude in degrees
            maptype_filter: Maptype to check (e.g., "BI"). If None, checks common types.
            zoom_range: (min_zoom, max_zoom) to check (default 14-19 for perf)
        
        Returns:
            List of (row, col, maptype, zoom) tuples for tiles that exist.
        """
        if not self._folder_exists and not self._virtual:
            return []
        
        results = []
        
        # Get maptypes to check:
        # 1. If specific maptype requested, use only that
        # 2. Otherwise, use all discovered maptypes (starts with just "BI",
        #    grows if X-Plane requests DDS files with other maptypes)
        if maptype_filter:
            maptypes_to_check = [maptype_filter]
        else:
            maptypes_to_check = list(get_discovered_maptypes())
        
        for zoom in range(zoom_range[0], zoom_range[1] + 1):
            # Convert lat/lon to tile coords at this zoom
            row, col = self._latlon_to_tile(lat, lon, zoom)
            
            for maptype in maptypes_to_check:
                if self._tile_exists(row, col, maptype, zoom):
                    results.append((row, col, maptype, zoom))
                    # Found a tile at this zoom, no need to check other maptypes
                    break
        
        return results
    
    def _tile_exists(self, row: int, col: int, maptype: str, zoom: int) -> bool:
        """
        Check if a specific .ter file exists.
        
        Uses a small cache to avoid repeated filesystem checks for the same tile.
        """
        cache_key = (row, col, maptype, zoom)
        self._lookups += 1

        # Check cache first
        with self._cache_lock:
            if cache_key in self._virtual:
                return True
            if cache_key in self._cache:
                self._cache_hits += 1
                return self._cache[cache_key]
        
        # Build path and check filesystem
        ter_filename = f"{row}_{col}_{maptype}{zoom}.ter"
        ter_path = os.path.join(self._terrain_folder, ter_filename)
        exists = os.path.exists(ter_path)
        
        if exists:
            self._files_found += 1
        
        # Cache the result
        with self._cache_lock:
            # Simple eviction: clear half when full
            if len(self._cache) >= self._cache_max_size:
                # Keep most recent half (arbitrary, but simple)
                keys_to_remove = list(self._cache.keys())[:self._cache_max_size // 2]
                for key in keys_to_remove:
                    del self._cache[key]
            self._cache[cache_key] = exists
        
        return exists
    
    def has_tile(self, row: int, col: int, maptype: str, zoom: int) -> bool:
        """Check if a specific tile exists."""
        return self._tile_exists(row, col, maptype, zoom)

    def add_virtual_tiles(self, tiles) -> None:
        """Record textures used by a streamed DSF.

        Streaming packages generate their .ter files on demand, so there is
        nothing on disk to find; the DSF's terrain list stands in for them.
        """
        new_highzoom = []
        new_tiles = []
        with self._cache_lock:
            for tile in tiles:
                key = (int(tile[0]), int(tile[1]), str(tile[2]), int(tile[3]))
                if key in self._virtual:
                    continue
                self._virtual.add(key)
                new_tiles.append(key)
                row_val, col_val, maptype, zoom = key
                if (
                    zoom in (18, 19)
                    and maptype.upper() not in ("ZL", "")
                    and row_val % self.TILE_GRID_STEP == 0
                    and col_val % self.TILE_GRID_STEP == 0
                ):
                    new_highzoom.append(key)
        if new_tiles:
            with self._index_lock:
                for key in new_tiles:
                    lat, lon = self._tile_to_latlon(key[0], key[1], key[3])
                    cell = (int(math.floor(lat)), int(math.floor(lon)))
                    self._virtual_cells.setdefault(cell, []).append((key, lat, lon))
                for key in new_highzoom:
                    lat, lon = self._tile_to_latlon(key[0], key[1], key[3])
                    bucket = (int(math.floor(lat)), int(math.floor(lon)))
                    self._virtual_highzoom.setdefault(bucket, []).append(key)

    def get_tiles_for_bounds(
        self,
        lat_min: float,
        lon_min: float,
        lat_max: float,
        lon_max: float,
        *,
        maptype_filter: Optional[str] = None,
        tile_zooms=(16, 18),
    ) -> List[Tuple[int, int, str, int]]:
        """Return terrain tiles intersecting geographic bounds."""
        if not self._folder_exists and not self._virtual:
            return []
        maptypes = (
            [maptype_filter]
            if maptype_filter
            else list(get_discovered_maptypes())
        )
        results = []
        for zoom in tile_zooms:
            north_row, west_col = self._latlon_to_tile(
                lat_max, lon_min, zoom
            )
            south_row, east_col = self._latlon_to_tile(
                lat_min, lon_max, zoom
            )
            row_start, row_end = sorted((north_row, south_row))
            col_start, col_end = sorted((west_col, east_col))
            for row in range(row_start, row_end + 1, self.TILE_GRID_STEP):
                for col in range(
                    col_start, col_end + 1, self.TILE_GRID_STEP
                ):
                    for maptype in maptypes:
                        if self._tile_exists(row, col, maptype, zoom):
                            results.append((row, col, maptype, zoom))
                            break
        return results
    
    # Zooms found by asking for each file. High-zoom (airport) textures are
    # few and come from the index.
    CORRIDOR_ZOOMS = (14, 15, 16, 17)

    def get_tiles_in_corridor(self, corridor_for) -> Dict[
        Tuple[int, int, str, int], Tuple[float, float]
    ]:
        """Every texture whose centre lies in the prefetch corridor.

        ``corridor_for(zoom)`` is the :class:`prefetch_corridor.Corridor` for
        the textures of one zoom. Returns tile -> centre (lat, lon).
        """
        found = {}
        if self._folder_exists:
            maptypes = list(get_discovered_maptypes())
            for zoom in self.CORRIDOR_ZOOMS:
                for row, col, lat, lon in self.corridor_grid(corridor_for(zoom), zoom):
                    for maptype in maptypes:
                        if self._tile_exists(row, col, maptype, zoom):
                            found[(row, col, maptype, zoom)] = (lat, lon)
                            break
            with self._index_lock:
                index = self._highzoom_index if self._index_ready.is_set() else {}
                entries = [
                    (tile, *self._tile_to_latlon(tile[0], tile[1], tile[3]))
                    for cell in self._corridor_cells(corridor_for(18))
                    for tile in index.get(cell, ())
                ]
            for tile, lat, lon in entries:
                if corridor_for(tile[3]).covers(lat, lon):
                    found[tile] = (lat, lon)
        if self._virtual_cells:
            # The coarsest zoom has the widest corridor.
            with self._index_lock:
                entries = [
                    entry
                    for cell in self._corridor_cells(corridor_for(self.CORRIDOR_ZOOMS[0]))
                    for entry in self._virtual_cells.get(cell, ())
                ]
            for tile, lat, lon in entries:
                if corridor_for(tile[3]).covers(lat, lon):
                    found[tile] = (lat, lon)
        return found

    @staticmethod
    def _corridor_cells(corridor):
        lat_min, lon_min, lat_max, lon_max = corridor.bounds()
        for lat in range(math.floor(lat_min), math.floor(lat_max) + 1):
            for lon in range(math.floor(lon_min), math.floor(lon_max) + 1):
                yield lat, (lon + 180) % 360 - 180

    @classmethod
    def corridor_grid(cls, corridor, zoom):
        """(row, col, lat, lon) of every grid place of ``zoom`` in a corridor."""
        lat_min, lon_min, lat_max, lon_max = corridor.bounds()
        north, west = cls._latlon_to_tile(lat_max, lon_min, zoom)
        south, east = cls._latlon_to_tile(lat_min, lon_max, zoom)
        n = 2 ** zoom
        step = cls.TILE_GRID_STEP
        for row in range(north, south + 1, step):
            lat = cls._tile_to_latlon(row, 0, zoom)[0]
            for col in range(west, east + 1, step):
                col %= n  # beyond 180 degrees
                lon = (col + step / 2) / n * 360.0 - 180.0
                if corridor.covers(lat, lon):
                    yield row, col, lat, lon

    # Tile grid alignment: .ter files are placed every 16 slippy coordinates
    # because each tile covers a 16×16 chunk grid
    TILE_GRID_STEP = 16
    
    @staticmethod
    def _latlon_to_tile(lat: float, lon: float, zoom: int) -> Tuple[int, int]:
        """
        Convert lat/lon to tile coordinates at a specific zoom level.
        
        Uses Web Mercator (Slippy Map) convention, then aligns to tile grid.
        
        IMPORTANT: .ter files are placed every 16 slippy coordinates because
        each tile covers a 16×16 chunk grid. Example:
        - 144224_260256_BI18.ter covers slippy coords 260256-260271
        - 144224_260272_BI18.ter covers slippy coords 260272-260287
        
        So we round DOWN to the nearest multiple of 16 to get the .ter filename.
        
        Returns:
            (row, col) tuple aligned to 16-tile grid - NOTE: row is Y, col is X
        """
        n = 2 ** zoom
        raw_col = int((lon + 180) / 360 * n)
        
        # Clamp latitude to valid Mercator range
        lat_clamped = max(-85.0511, min(85.0511, lat))
        lat_rad = math.radians(lat_clamped)
        raw_row = int((1 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2 * n)
        
        # Align to tile grid (every 16 slippy coordinates)
        step = TerrainTileLookup.TILE_GRID_STEP
        row = (raw_row // step) * step
        col = (raw_col // step) * step
        
        return (row, col)

    @staticmethod
    def _tile_to_latlon(row: int, col: int, zoom: int) -> Tuple[float, float]:
        """
        Convert tile grid coordinates back to approximate center lat/lon.

        Inverse of _latlon_to_tile. Used to bucket high-zoom tiles into
        1° lat/lon cells for the sparse spatial index.

        Returns:
            (lat, lon) in degrees for the center of the 16×16 tile block.
        """
        n = 2 ** zoom
        step = TerrainTileLookup.TILE_GRID_STEP
        center_col = col + step / 2
        center_row = row + step / 2
        lon = center_col / n * 360 - 180
        lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * center_row / n)))
        lat = math.degrees(lat_rad)
        return (lat, lon)

    def _terrain_signature(self) -> int:
        return int(os.stat(self._terrain_folder).st_mtime_ns)

    def _load_or_build_highzoom_index(self) -> None:
        t0 = time.time()
        try:
            if not self._load_cached_highzoom_index():
                index, count = self._scan_highzoom_index()
                if self._index_cancel.is_set():
                    return
                with self._index_lock:
                    self._highzoom_index = index
                    self._highzoom_count = count
                self._write_cached_highzoom_index(index, count)
            elapsed_ms = (time.time() - t0) * 1000
            log.info(
                "TerrainTileLookup: Ready for %s at %s "
                "(%d high-zoom tiles, %.0fms)",
                self._scenery_name,
                self._terrain_folder,
                self._highzoom_count,
                elapsed_ms,
            )
        except Exception as exc:
            self._index_error = exc
            log.error(
                "TerrainTileLookup: failed to index %s: %s",
                self._scenery_name,
                exc,
            )
        finally:
            self._index_ready.set()

    def _scan_highzoom_index(self):
        index: Dict[
            Tuple[int, int], List[Tuple[int, int, str, int]]
        ] = {}
        count = 0
        with os.scandir(self._terrain_folder) as entries:
            for entry in entries:
                if self._index_cancel.is_set():
                    break
                if not entry.is_file(follow_symlinks=False):
                    continue
                basename = entry.name
                if not basename.endswith(".ter"):
                    continue
                name = basename[:-4]
                try:
                    tokens = name.split("_", 2)
                    row_val = int(tokens[0])
                    col_val = int(tokens[1])
                    maptype_zoom = tokens[2]
                    maptype = maptype_zoom[:-2]
                    file_zoom = int(maptype_zoom[-2:])
                except (ValueError, IndexError):
                    continue
                if file_zoom not in (18, 19) or maptype.upper() in ("ZL", ""):
                    continue
                if (
                    row_val % self.TILE_GRID_STEP != 0
                    or col_val % self.TILE_GRID_STEP != 0
                ):
                    continue
                lat, lon = self._tile_to_latlon(row_val, col_val, file_zoom)
                bucket_key = (int(math.floor(lat)), int(math.floor(lon)))
                index.setdefault(bucket_key, []).append(
                    (row_val, col_val, maptype, file_zoom)
                )
                count += 1
        return index, count

    def _load_cached_highzoom_index(self) -> bool:
        try:
            with open(self._index_cache_path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            if (
                payload.get("schema_version") != self.INDEX_SCHEMA_VERSION
                or payload.get("terrain_folder")
                != os.path.normcase(os.path.abspath(self._terrain_folder))
                or int(payload.get("terrain_signature", -1))
                != self._terrain_signature()
            ):
                return False
            index = {}
            count = 0
            for cell in payload.get("cells", []):
                if not isinstance(cell, list) or len(cell) != 3:
                    return False
                entries = [
                    (int(row), int(col), str(maptype), int(zoom))
                    for row, col, maptype, zoom in cell[2]
                ]
                index[(int(cell[0]), int(cell[1]))] = entries
                count += len(entries)
            if count != int(payload.get("tile_count", -1)):
                return False
            with self._index_lock:
                self._highzoom_index = index
                self._highzoom_count = count
            return True
        except (FileNotFoundError, OSError, TypeError, ValueError, json.JSONDecodeError):
            return False

    def _write_cached_highzoom_index(self, index, count) -> None:
        payload = {
            "schema_version": self.INDEX_SCHEMA_VERSION,
            "terrain_folder": os.path.normcase(
                os.path.abspath(self._terrain_folder)
            ),
            "terrain_signature": self._terrain_signature(),
            "tile_count": count,
            "cells": [
                [lat, lon, entries]
                for (lat, lon), entries in sorted(index.items())
            ],
        }
        data = json.dumps(
            payload, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
        os.makedirs(os.path.dirname(self._index_cache_path), exist_ok=True)
        if not _atomic_write(self._index_cache_path, data):
            log.warning(
                "TerrainTileLookup: failed to persist index for %s",
                self._scenery_name,
            )

    def wait_until_ready(self, timeout: Optional[float] = None) -> bool:
        if not self._index_ready.wait(timeout):
            return False
        return self._index_error is None

    def get_highzoom_tiles_near(self, lat: float, lon: float,
                                 radius_nm: float = 40.0,
                                 maptype_filter: Optional[str] = None
                                 ) -> List[Tuple[int, int, str, int]]:
        """
        Find all indexed high-zoom (ZL18/19) tiles within radius of a position.

        Uses the bucketed spatial index for O(1) cell lookup, then filters
        by approximate distance. No filesystem calls — purely in-memory.

        Args:
            lat, lon: Query position in degrees
            radius_nm: Search radius in nautical miles
            maptype_filter: Optional maptype to filter by (e.g., "BI")

        Returns:
            List of (row, col, maptype, zoom) tuples for matching tiles
        """
        with self._index_lock:
            highzoom_index = self._highzoom_index if self._index_ready.is_set() else {}
            if self._virtual_highzoom:
                merged = {k: list(v) for k, v in highzoom_index.items()}
                for key, entries in self._virtual_highzoom.items():
                    merged.setdefault(key, []).extend(entries)
                highzoom_index = merged
        if not highzoom_index:
            return []

        results = []
        # 1° latitude ≈ 60nm
        radius_deg = radius_nm / 60.0
        lon_deg = radius_nm / (60.0 * max(0.1, math.cos(math.radians(lat))))

        # Check all 1° cells that could contain tiles within radius
        lat_min = int(math.floor(lat - radius_deg))
        lat_max = int(math.floor(lat + radius_deg))
        lon_min = int(math.floor(lon - lon_deg))
        lon_max = int(math.floor(lon + lon_deg))

        for blat in range(lat_min, lat_max + 1):
            for blon in range(lon_min, lon_max + 1):
                bucket = highzoom_index.get((blat, blon))
                if not bucket:
                    continue
                for entry in bucket:
                    row_val, col_val, maptype, zoom = entry
                    if maptype_filter and maptype != maptype_filter:
                        continue
                    # Approximate distance check using tile center
                    tile_lat, tile_lon = self._tile_to_latlon(row_val, col_val, zoom)
                    dlat = (tile_lat - lat) * 60  # convert degrees to nm
                    dlon = (tile_lon - lon) * 60 * math.cos(math.radians(lat))
                    dist_sq = dlat * dlat + dlon * dlon
                    if dist_sq <= radius_nm * radius_nm:
                        results.append(entry)

        return results

    def clear_cache(self) -> None:
        """Clear the lookup cache and spatial index."""
        self._index_cancel.set()
        if self._index_thread and self._index_thread.is_alive():
            self._index_thread.join(timeout=1.0)
        with self._cache_lock:
            self._cache.clear()
        with self._index_lock:
            self._highzoom_index.clear()
            self._highzoom_count = 0

    @property
    def is_ready(self) -> bool:
        return self._folder_exists and self._index_ready.is_set()
    
    @property
    def stats(self) -> dict:
        """Return lookup statistics."""
        hit_rate = (self._cache_hits / self._lookups * 100) if self._lookups > 0 else 0
        return {
            'scenery': self._scenery_name,
            'lookups': self._lookups,
            'cache_hits': self._cache_hits,
            'hit_rate_pct': hit_rate,
            'files_found': self._files_found,
            'cache_size': len(self._cache),
            'folder_exists': self._folder_exists,
            'highzoom_tiles_indexed': self._highzoom_count,
            'highzoom_cells': len(self._highzoom_index),
            'index_ready': self._index_ready.is_set(),
            'index_error': str(self._index_error) if self._index_error else None,
        }


# Module-level terrain lookup management
_terrain_lookups: List[TerrainTileLookup] = []
_terrain_lookups_lock = threading.Lock()


def register_terrain_index(
    terrain_folder: str, scenery_name: str
) -> TerrainTileLookup:
    """
    Register a terrain lookup for a scenery.
    
    Called from autoortho_fuse.py when mounting a scenery.
    No async indexing needed - lookups are lazy.
    """
    global _terrain_lookups
    with _terrain_lookups_lock:
        lookup = TerrainTileLookup(terrain_folder, scenery_name)
        _terrain_lookups.append(lookup)
        log.info(f"Registered terrain lookup for {scenery_name}")
        return lookup


def get_highzoom_tiles_near(lat: float, lon: float,
                            radius_nm: float = 40.0,
                            maptype_filter: Optional[str] = None
                            ) -> List[Tuple[int, int, str, int]]:
    """
    Query all terrain lookups for high-zoom (ZL18/19) tiles near a position.

    This uses the pre-built sparse spatial index — no filesystem calls.

    Args:
        lat, lon: Position in degrees
        radius_nm: Search radius in nautical miles
        maptype_filter: Optional maptype to filter by

    Returns:
        List of (row, col, maptype, zoom) tuples from all sceneries
    """
    results = []
    with _terrain_lookups_lock:
        for lookup in _terrain_lookups:
            results.extend(lookup.get_highzoom_tiles_near(
                lat, lon, radius_nm, maptype_filter
            ))
    return results


def get_tiles_in_corridor(corridor_for):
    """The textures of every mounted scenery in the prefetch corridor.

    tile -> centre (lat, lon), or None when no scenery is registered.
    """
    with _terrain_lookups_lock:
        lookups = list(_terrain_lookups)
    if not lookups:
        return None
    found = {}
    for lookup in lookups:
        found.update(lookup.get_tiles_in_corridor(corridor_for))
    return found


def get_tiles_for_dsf(
    dsf_path: str,
    maptype_filter: Optional[str] = None,
) -> List[Tuple[int, int, str, int]]:
    match = re.search(r"([+-]\d{2,3})([+-]\d{3})\.dsf$", dsf_path)
    if not match:
        return []
    lat = int(match.group(1))
    lon = int(match.group(2))
    results = []
    seen = set()
    with _terrain_lookups_lock:
        lookups = list(_terrain_lookups)
    for lookup in lookups:
        for tile in lookup.get_tiles_for_bounds(
            lat,
            lon,
            lat + 1.0,
            lon + 1.0,
            maptype_filter=maptype_filter,
        ):
            if tile not in seen:
                seen.add(tile)
                results.append(tile)
    return results


def unregister_terrain_index(scenery_name: str) -> bool:
    """
    Unregister a terrain lookup for a specific scenery.
    
    Called when unmounting a scenery to free associated memory.
    
    Args:
        scenery_name: Name of the scenery to unregister
        
    Returns:
        True if the scenery was found and removed, False otherwise
    """
    global _terrain_lookups
    with _terrain_lookups_lock:
        for i, lookup in enumerate(_terrain_lookups):
            if lookup._scenery_name == scenery_name:
                lookup.clear_cache()
                _terrain_lookups.pop(i)
                log.info(f"Unregistered terrain lookup for {scenery_name}")
                return True
    log.debug(f"Terrain lookup for {scenery_name} not found")
    return False


def clear_terrain_indices() -> None:
    """Clear all terrain lookups (for shutdown)."""
    global _terrain_lookups
    with _terrain_lookups_lock:
        for lookup in _terrain_lookups:
            lookup.clear_cache()
        count = len(_terrain_lookups)
        _terrain_lookups.clear()
        log.info(f"Cleared {count} terrain lookups")


def get_terrain_index_stats() -> List[dict]:
    """Get statistics from all terrain lookups."""
    with _terrain_lookups_lock:
        return [lookup.stats for lookup in _terrain_lookups]


# ============================================================================
# SPATIAL PREFETCHER
# ============================================================================
# Proactively downloads tile chunks ahead of the aircraft based on position
# and heading. This reduces in-flight stutters by having tiles ready before
# X-Plane requests them.
#
# Key design principles:
# 1. Low priority: Prefetched chunks don't compete with immediate requests
# 2. Configurable: Users can enable/disable and tune parameters
# 3. Conservative: Doesn't overwhelm network or CPU resources
# 4. Non-blocking: Runs in background, never blocks main processing
# ============================================================================

prefetch_coordinator = None


def _prefetch_v2_enabled():
    value = getattr(CFG.autoortho, "prefetch_pipeline_v2", True)
    if isinstance(value, str):
        return value.lower().strip() in ("true", "1", "yes", "on")
    return bool(value)


def _prefetch_quality_mode():
    value = str(
        getattr(
            CFG.autoortho,
            "prefetch_quality_mode",
            PrefetchQualityMode.RESPONSIVE.value,
        )
    ).lower()
    # [streaming] texture_wait_policy = quality makes it strict_target
    # unless the mode was set by hand (wait_policy.py).
    value = wait_policy.quality_mode(value)
    try:
        return PrefetchQualityMode(value)
    except ValueError:
        return PrefetchQualityMode.RESPONSIVE


def _active_mount_worker_count():
    """Best-effort shared worker count with a conservative local fallback."""
    now = time.time()
    try:
        active = sum(
            1
            for key in STATS
            if (
                isinstance(key, str)
                and key.startswith("proc_alive_ts:")
                and now - float(get_stat(key)) <= 30.0
            )
        )
        return max(1, active)
    except Exception:
        return 1

# ============================================================================
# LATE ARRIVALS: how long imagery took after a read stopped waiting for it
# ============================================================================


class LateArrivals:
    """Counts how long a level's chunks took after a read gave up on them.

    When a near or middle read is answered without real imagery while some
    of the level's chunks are still downloading, those chunks are watched
    until they arrive. The time from the start of the read is counted in
    ``wait_bands.LATE_BUCKETS_S`` (separately while a flight starts). The
    governor raises a wait only when most of them came soon after the wait
    ended; otherwise waiting longer would only hold X-Plane up.
    """

    MAX_WATCHED = 512
    POLL_S = 0.5

    def __init__(self, clock=time.monotonic, count=None, auto_start=True):
        self._clock = clock
        self._count = count or bump
        self._auto_start = auto_start
        self._lock = threading.Lock()
        self._watched = {}   # (tile id, level) -> (chunks, started, starting)
        self._thread = None
        self._stop = threading.Event()

    def note(self, tile_id, level, chunks, started, starting):
        """Watch ``chunks`` (those not yet arrived). Returns whether it does."""
        pending = tuple(c for c in chunks if not c.ready.is_set())
        if not pending:
            return False
        key = (tile_id, int(level))
        with self._lock:
            if key in self._watched or len(self._watched) >= self.MAX_WATCHED:
                return False
            self._watched[key] = (pending, float(started), bool(starting))
            start = self._auto_start and (
                self._thread is None or not self._thread.is_alive()
            )
        if start:
            self._start()
        return True

    def watched(self):
        with self._lock:
            return len(self._watched)

    def check(self):
        """Count the levels that arrived or ran out of time. Returns how many."""
        now = self._clock()
        with self._lock:
            items = list(self._watched.items())
        finished = []
        for key, (chunks, started, starting) in items:
            elapsed = max(0.0, now - started)
            if all(c.ready.is_set() for c in chunks):
                finished.append(key)
                if any(getattr(c, "permanent_failure", False) for c in chunks):
                    continue   # failed, not late: no wait would have helped
                index = wait_bands.late_bucket(elapsed)
            elif elapsed > wait_bands.LATE_GIVE_UP_S:
                finished.append(key)
                index = len(wait_bands.LATE_BUCKETS_S)
            else:
                continue
            try:
                self._count(wait_bands.late_stat_key(starting, index))
            except Exception:
                pass
        if finished:
            with self._lock:
                for key in finished:
                    self._watched.pop(key, None)
        return len(finished)

    def _start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="late-arrivals", daemon=True
            )
            self._thread.start()

    def _run(self):
        while not self._stop.wait(self.POLL_S):
            try:
                self.check()
            except Exception as exc:  # statistics only
                log.debug(f"Late arrival check failed: {exc}")
            with self._lock:
                if not self._watched:
                    self._thread = None
                    return

    def stop(self):
        self._stop.set()


late_arrivals = LateArrivals()


# ============================================================================
# PAGING MODEL: which mipmap X-Plane will want of a tile (see paging_model.py)
# ============================================================================
_paging_model_instance = None
_paging_model_lock = threading.Lock()


def get_paging_model():
    """The session's paging model, its first guess refreshed from X-Plane."""
    global _paging_model_instance
    with _paging_model_lock:
        if _paging_model_instance is None:
            k = streaming_options.number("paging_k")
            _paging_model_instance = paging_model.PagingModel(
                k if k > 0 else None, store=paging_model.RingStore()
            )
        model = _paging_model_instance
    width = getattr(datareftracker, "window_width", 0) or 0
    fov = getattr(datareftracker, "fov_deg", 0) or 0
    if width and fov:
        model.use_screen(width, fov)
    return model


def current_camera():
    """(lat, lon, height_agl_m, track_deg, speed_mps), or None without a fresh position.

    ``track_deg`` is the true track, the direction of the path.
    """
    if not getattr(datareftracker, "data_valid", False) or not getattr(
        datareftracker, "connected", False
    ):
        return None
    return (
        datareftracker.lat,
        datareftracker.lon,
        max(0.0, float(datareftracker.alt or 0.0)),
        _path_track(),
        datareftracker.spd,
    )


def _path_track():
    track = getattr(datareftracker, "track", None)
    return getattr(datareftracker, "hdg", 0.0) if track is None else track


_flight_start = wait_bands.StartTracker()
_flight_start_lock = threading.Lock()


def _publish_graphics_memory():
    """This worker's gauges for Home: photo textures' graphics memory, builds."""
    pid = os.getpid()
    try:
        fmt = str(getattr(CFG.pydds, "format", "BC1"))
        set_stat(f"graphics_memory_bytes:{pid}", held_textures.bytes(fmt))
        set_stat(f"building_now:{pid}", int(_live_tile_admission.held))
        queue = terrain_load_ahead
        if queue is not None:
            # How many textures X-Plane's .ter opens queued, and the peak:
            # the size the load-ahead search works over (flight logs).
            set_stat(f"load_ahead_waiting:{pid}", queue.waiting())
            set_stat(f"load_ahead_waiting_max:{pid}", queue.max_waiting)
    except Exception as exc:  # statistics only
        log.debug(f"Home gauges failed: {exc}")


def tile_buffer_bytes(tiles):
    """(open, closed): texture bytes held in the buffers of these tiles'
    levels (``allocated_bytes``), split by whether X-Plane has the tile open
    (in-place texture plan, gate M)."""
    open_bytes, closed_bytes, _kept = _tile_buffer_totals(tiles)
    return open_bytes, closed_bytes


def _tile_buffer_totals(tiles):
    """One pass over the tiles: (open bytes, closed bytes, [(tile, bytes)]
    of the tiles kept after a build)."""
    held = [0, 0]
    kept_sizes = []
    is_kept = level_builder.KeptTiles.is_kept
    for tile in tiles:
        total = _tile_level_bytes(tile)
        if is_kept(tile):
            kept_sizes.append((tile, total))
        if total:
            held[0 if getattr(tile, "refs", 0) > 0 else 1] += total
    return held[0], held[1], kept_sizes


def _publish_tile_buffers(tiles):
    """Gauges and STATS of the texture bytes in tile buffers, beside
    ``process.memory_bytes`` (prediction plan, "P0 in detail")."""
    try:
        open_bytes, closed_bytes, kept_sizes = _tile_buffer_totals(tiles)
        profile_gauge("tile_buffers.open_bytes", open_bytes)
        profile_gauge("tile_buffers.closed_bytes", closed_bytes)
        pid = os.getpid()
        set_stat(f"tile_buffer_bytes_open:{pid}", open_bytes)
        set_stat(f"tile_buffer_bytes_closed:{pid}", closed_bytes)
        # Tiles left in memory after a level build (the guard on fix 2).
        set_stat(
            f"tile_buffer_bytes_kept_built:{pid}",
            sum(nbytes for _tile, nbytes in kept_sizes),
        )
        set_stat(f"tile_count_kept_built:{pid}", len(kept_sizes))
    except Exception as exc:
        log.debug(f"Tile buffer gauge failed: {exc}")
        return
    try:
        # The budget holds what the buffers hold now, not at the build.
        kept_built_tiles.refresh(kept_sizes)
    except Exception as exc:  # the guard only
        log.debug(f"Kept-tile refresh failed: {exc}")


def _publish_dds_cache():
    """This worker's count of the DDS cache, for the flight logs.

    Entries and the disk space they use (ready share plan, K0); entries
    evicted are the counter ``dds_cache_evicted``. Also where entries stored
    in the last minute are measured again: the file system reports what a
    sparse file uses some seconds after the write.
    """
    cache = dynamic_dds_cache
    if cache is None:
        return
    pid = os.getpid()
    try:
        cache.remeasure_recent()
        stats = cache.stats
        set_stat(f"dds_cache_entries:{pid}", int(stats["entries"]))
        set_stat(f"dds_cache_bytes:{pid}", int(stats["disk_usage_mb"] * 1024 * 1024))
        # Rows waiting for their texture's complete store (A1): memory.
        set_stat(f"partial_row_queue_bytes:{pid}",
                 int(stats.get("partial_row_queue_bytes", 0)))
        set_stat(f"partial_row_queue_peak_bytes:{pid}",
                 int(stats.get("partial_row_queue_peak_bytes", 0)))
    except Exception as exc:  # statistics only
        log.debug(f"DDS cache gauges failed: {exc}")
    _publish_chunk_store_stats()


# What each image store's counters stood at when last published (by store).
_chunk_store_published = {}


def _publish_chunk_store_stats():
    """The image store's own counters as STATS ``chunk_store_<name>``: bytes,
    touches and commits written, hits from the pending map and from the
    database by age, evictions (OrthoStreamXP gap plan: they size B1). Each
    publication adds what the counters grew by since the last one."""
    try:
        try:
            from autoortho import storage_stats
        except ImportError:
            import storage_stats
        store = chunk_store.store_for(str(CFG.paths.cache_dir))
        if store is None:
            return
        last = _chunk_store_published.setdefault(id(store), {})
        deltas = storage_stats.chunk_store_deltas(store.stats, last)
        if deltas:
            bump_many(deltas)
    except Exception as exc:  # statistics only
        log.debug(f"Chunk store counters failed: {exc}")


def _count_consumed_chunks(tile, zoom):
    """How long ago the images a saved texture or level used were written
    to the image store (storage_stats.consumption_counts): the window a
    write-behind of image writes (B1) would need."""
    try:
        try:
            from autoortho import storage_stats
        except ImportError:
            import storage_stats
        with tile._lock:
            grid = tile.chunks.get(zoom)
            if grid is None:
                return
            chunks = list(grid.materialized() if isinstance(grid, ChunkGrid) else grid)
        counts = storage_stats.consumption_counts(chunks, time.monotonic())
        if counts:
            bump_many(counts)
    except Exception as exc:  # statistics only
        log.debug(f"Image consumption counters failed: {exc}")


def _initial_load():
    """X-Plane is loading the first flight: it has never connected yet."""
    return not getattr(datareftracker, "has_ever_connected", False)


def flight_is_starting(near_read=False):
    """Whether X-Plane is starting a flight or loading another place."""
    connected = bool(
        getattr(datareftracker, "data_valid", False)
        and getattr(datareftracker, "connected", False)
    )
    with _flight_start_lock:
        return _flight_start.update(
            connected,
            getattr(datareftracker, "lat", 0.0),
            getattr(datareftracker, "lon", 0.0),
            getattr(datareftracker, "spd", 0.0),
            time.monotonic(),
            near_read=near_read,
        )


def tile_distance_m(row, col, tilename_zoom, camera):
    """(distance over the ground, tile centre lat, lon, ground size) of a tile."""
    lat, lon = paging_model.tile_centre(row, col, tilename_zoom, Tile.width)
    size_m = paging_model.tile_size_m(lat, tilename_zoom, Tile.width)
    distance = paging_model.ground_distance_m(camera[0], camera[1], lat, lon)
    return distance, lat, lon, size_m


def paging_target_mip(row, col, tilename_zoom, camera=None, lead_s=None):
    """The mipmap X-Plane will want of a tile ``lead_s`` from now, or None.

    None when there is no fresh aircraft position.
    """
    camera = camera if camera is not None else current_camera()
    if camera is None:
        return None
    distance, lat, lon, size_m = tile_distance_m(row, col, tilename_zoom, camera)
    if lead_s is None:
        lead_s = streaming_options.number("paging_lead_seconds")
    soon = paging_model.soon_distance_m(
        distance, camera[0], camera[1], lat, lon, camera[3], camera[4], lead_s
    )
    return get_paging_model().mip_for(soon, size_m)


class SpatialPrefetcher:
    """
    Background prefetcher that anticipates tile needs based on aircraft movement.
    
    The prefetcher periodically checks aircraft position and heading, calculates
    which tiles will be needed, and submits low-priority download requests.
    """
    
    # Priority offset for prefetched chunks (higher = lower priority)
    # This ensures prefetch doesn't compete with immediate X-Plane requests
    PREFETCH_PRIORITY_OFFSET = 100
    
    # Minimum speed (m/s) to trigger prefetching - don't prefetch when taxiing
    MIN_SPEED_MPS = prefetch_corridor.MIN_SPEED_MPS
    
    def __init__(self):
        """Initialize the prefetcher with configuration from aoconfig."""
        self._thread = None
        self._stop_event = threading.Event()
        self._running = False
        self._prefetch_count = 0
        self._tile_cacher = None
        self._coordinator = None
        self._velocity_generation = 0
        self._simbrief_generation = 0
        # The corridor's plan (_plan_corridor): when it was made and along
        # which track, the path named to the coordinator, and the coarse
        # levels still to queue as (due time, level, tile).
        self._corridor_plan_at = None
        self._corridor_track = 0.0
        self._corridor_path = None
        self._corridor_queue = deque()
        # The finest level fetched of a texture, and the finest one the DDS
        # cache holds (inf: none), each with the time until it counts.
        self._fetched_levels = OrderedDict()
        self._cached_levels = OrderedDict()
        self._waste_settled_at = 0.0
        self._last_simbrief_signature = None
        self._shared_simbrief_generation = None
        self._last_skip_at = None   # last skipped cycle (prefetch ledger)

        # Track recently prefetched to avoid duplicates
        # Use an LRU-like structure with max size
        self._recently_prefetched = set()
        self._max_recent = 500
        
        # Load configuration
        self._load_config()
        
    def _load_config(self):
        """Load prefetch configuration from aoconfig."""
        self.enabled = getattr(CFG.autoortho, 'prefetch_enabled', True)
        # Lookahead is now configured in MINUTES, convert to seconds
        # 0 = Unlimited (use very large lookahead, effectively infinite)
        lookahead_min = float(getattr(CFG.autoortho, 'prefetch_lookahead', 10))
        self.lookahead_unlimited = (lookahead_min <= 0)
        if self.lookahead_unlimited:
            # Use 24 hours as "unlimited" - effectively infinite for flight purposes
            self.lookahead_sec = 24 * 60 * 60  # 86400 seconds
        else:
            self.lookahead_sec = lookahead_min * 60  # Convert minutes to seconds
            # Clamp to reasonable range (1-60 minutes = 60-3600 seconds)
            self.lookahead_sec = max(60, min(3600, self.lookahead_sec))
        
        self.interval_sec = float(getattr(CFG.autoortho, 'prefetch_interval', 1.0))
        self.max_chunks = int(getattr(CFG.autoortho, 'prefetch_max_chunks', 512))

        # Unified prefetch radius (used by both velocity and SimBrief methods)
        # This replaces the old simbrief-specific route_prefetch_radius_nm
        self.prefetch_radius_nm = float(getattr(CFG.autoortho, 'prefetch_radius_nm', 40))
        self.prefetch_radius_nm = max(10, min(150, self.prefetch_radius_nm))

        self.interval_sec = max(0.5, min(10.0, self.interval_sec))
        self.max_chunks = max(32, min(4096, self.max_chunks))
        
    def set_tile_cacher(self, tile_cacher):
        """Set the tile cacher reference for accessing tiles."""
        self._tile_cacher = tile_cacher

    def set_coordinator(self, coordinator):
        self._coordinator = coordinator
        
    def start(self):
        """Start the background prefetcher thread."""
        if self._running:
            return
            
        if not self.enabled:
            log.info("Spatial prefetcher disabled by configuration")
            return
            
        self._stop_event.clear()
        self._running = True
        self._thread = threading.Thread(
            target=self._prefetch_loop,
            name="SpatialPrefetcher",
            daemon=True
        )
        self._thread.start()
        lookahead_str = "Unlimited" if self.lookahead_unlimited else f"{self.lookahead_sec/60:.0f}min"
        log.info(f"Spatial prefetcher started (lookahead={lookahead_str}, "
                f"interval={self.interval_sec}s, max_chunks={self.max_chunks})")
        
    def stop(self):
        """Stop the background prefetcher thread."""
        if not self._running:
            return
            
        self._stop_event.set()
        self._running = False
        if self._thread:
            self._thread.join(timeout=5.0)
            self._thread = None
        try:
            chunk_getter.cancel_prefetch_work("prefetcher stopped")
        except Exception:
            pass
        log.info(f"Spatial prefetcher stopped (prefetched {self._prefetch_count} chunks total)")
        bump('prefetch_total', self._prefetch_count)
        
    def _prefetch_loop(self):
        """Main prefetch loop - runs in background thread."""
        while not self._stop_event.is_set() and not is_shutdown_requested():
            try:
                self._do_prefetch_cycle()
            except Exception as e:
                log.debug(f"Prefetch cycle error: {e}")
            
            # Wait before next cycle, but allow early exit on stop
            self._stop_event.wait(timeout=self.interval_sec)
    
    def _do_prefetch_cycle(self):
        """
        Execute one prefetch cycle.

        The corridor along the current path is what X-Plane asks for next.
        With SimBrief flight data loaded and enabled, the route is prefetched
        too: it knows the turns, and works while parked.
        """
        camera = current_camera()
        if camera is not None:
            tile_ledger.note_track(time.monotonic(), camera[3])
        self._settle_waste()

        # Legacy submission has no admission coordinator and must fully yield.
        if is_live_building() and self._coordinator is None:
            self._note_pause("live")
            return

        # Very low free RAM: prefetch would only add to the pressure.
        if ram_brake.engaged:
            bump("prefetch_cycles_ram_brake")
            self._note_pause("ram")
            return

        # The runtime gate (X-Plane not in the flight yet) or live pressure
        # refuses every queue this cycle; the cycle still runs, as before.
        if not is_flight_runtime_allowed():
            self._note_pause("gate")
        elif not is_prefetch_runtime_allowed(imminent=True):
            self._note_pause("live")

        # Check if tile_cacher is available
        if self._tile_cacher is None:
            return

        # Always use instantaneous position (that's where we actually are)
        if not datareftracker.data_valid or not datareftracker.connected:
            return
            
        lat = datareftracker.lat
        lon = datareftracker.lon

        # Validate position data
        if lat < -90 or lat > 90 or lon < -180 or lon > 180:
            return

        self._sync_shared_simbrief()

        self._do_velocity_prefetch_cycle(lat, lon)

        # Check if SimBrief flight path prefetching should be used
        if self._should_use_simbrief_prefetch(lat, lon):
            chunks_submitted = self._prefetch_along_flight_plan(lat, lon)
            if chunks_submitted > 0:
                self._prefetch_count += chunks_submitted
                log.debug(f"Prefetched {chunks_submitted} chunks along flight plan (total: {self._prefetch_count})")
                bump('prefetch_chunk_count', chunks_submitted)

    SETTLE_WASTE_EVERY_S = 10.0

    def _settle_waste(self):
        """Count the prefetched chunks X-Plane read and the ones it did not."""
        now = time.monotonic()
        if now - self._waste_settled_at < self.SETTLE_WASTE_EVERY_S:
            return
        self._waste_settled_at = now
        _settle_download_ledger(now)
        try:
            read, unread = tile_ledger.settle(now)
        except Exception as exc:  # statistics only
            log.debug(f"Prefetch waste count failed: {exc}")
            return
        if read:
            bump("prefetch_ledger_read_chunks", read)
        if unread:
            bump("prefetch_ledger_unread_chunks", unread)

    def _note_pause(self, reason):
        """A cycle was skipped: blurry tiles never queued may be why."""
        now = time.monotonic()
        self._last_skip_at = now
        try:
            tile_ledger.note_paused(now, reason)
        except Exception:  # statistics only
            pass

    def _sync_shared_simbrief(self):
        generation = get_stat("simbrief_route_generation")
        if not generation or generation == self._shared_simbrief_generation:
            return
        self._shared_simbrief_generation = generation
        snapshot = get_stat("simbrief_route_snapshot")
        if snapshot:
            if not simbrief_flight_manager.load_flight_data(snapshot):
                log.warning("Worker rejected shared SimBrief route snapshot")
        else:
            simbrief_flight_manager.clear()
    
    def _should_use_simbrief_prefetch(self, lat: float, lon: float) -> bool:
        """
        Check if SimBrief flight path prefetching should be used.
        
        Returns True if:
        - SimBrief flight data is loaded
        - use_flight_data toggle is enabled
        - Aircraft is on-route (within deviation threshold) OR
        - prefetch_while_parked is enabled AND aircraft is near origin airport
        """
        # Check if SimBrief integration is enabled
        if not hasattr(CFG, 'simbrief'):
            return False
        
        shared_enabled = get_stat("simbrief_route_enabled")
        use_flight_data = (
            shared_enabled
            if shared_enabled in (True, False)
            else getattr(CFG.simbrief, 'use_flight_data', False)
        )
        if isinstance(use_flight_data, str):
            use_flight_data = use_flight_data.lower() in ('true', '1', 'yes', 'on')
        
        if not use_flight_data:
            return False
        
        # Check if flight data is loaded
        if not simbrief_flight_manager.is_loaded:
            return False
        
        # Get deviation threshold from config
        deviation_threshold = float(getattr(CFG.simbrief, 'route_deviation_threshold_nm', 40))
        
        # Check if aircraft is on-route
        if simbrief_flight_manager.is_on_route(lat, lon, deviation_threshold):
            return True
        
        # If prefetch_while_parked is enabled, allow prefetching when near origin
        # This lets us start prefetching the route even before takeoff
        prefetch_while_parked = getattr(CFG.simbrief, 'prefetch_while_parked', True)
        if isinstance(prefetch_while_parked, str):
            prefetch_while_parked = prefetch_while_parked.lower() in ('true', '1', 'yes', 'on')
        
        if prefetch_while_parked:
            # Check if aircraft is near the origin airport (within 50nm)
            # This allows prefetching to start while parked at the gate
            origin_distance = simbrief_flight_manager.get_distance_from_origin(lat, lon)
            if origin_distance is not None and origin_distance < 50:
                log.debug(f"SimBrief prefetch: Aircraft near origin ({origin_distance:.1f}nm), enabling parked prefetch")
                return True
        
        return False
    
    def _prefetch_along_flight_plan(self, lat: float, lon: float) -> int:
        """
        Prefetch tiles along the SimBrief flight plan path with time-based priority.
        
        This method interpolates points along the entire flight path (not just at
        waypoints) and prioritizes tiles by time-to-encounter. Tiles the aircraft
        will reach sooner are prefetched first.
        
        The path is interpolated at regular intervals to ensure uniform coverage
        even when waypoints are far apart.
        
        Uses the flight plan altitude at each position to determine the
        appropriate zoom level, matching what will actually be displayed.
        
        Skips tiles that are already opened by X-Plane (on-demand logic handles those).
        
        Returns number of chunks submitted.
        """
        chunks_submitted = 0
        
        # Use unified prefetch radius from config
        prefetch_radius_nm = self.prefetch_radius_nm
        
        # Get interpolated path points with time-to-encounter. Unlimited route
        # discovery is incremental: retain only a bounded near-term horizon.
        # Uses SimBrief's pre-calculated times (accounts for winds, climb/descent, etc.)
        # Spacing determines how frequently we sample the path
        # Smaller spacing = more uniform coverage, but more computation
        spacing_nm = min(prefetch_radius_nm / 2, 15.0)  # Sample at half the radius or 15nm
        
        route_horizon = self.lookahead_sec
        if self.lookahead_unlimited and self._coordinator is not None:
            route_horizon = 30 * 60
        path_points = simbrief_flight_manager.get_path_points_with_time(
            aircraft_lat=lat,
            aircraft_lon=lon,
            lookahead_sec=route_horizon,
            spacing_nm=spacing_nm
        )
        
        if not path_points:
            # Fall back to waypoint-based prefetching if path generation fails
            return self._prefetch_along_flight_plan_waypoints(lat, lon)
        
        # Get maptype for checking if tiles are opened
        maptype_filter = self._get_maptype_filter()
        default_maptype = maptype_filter or "EOX"
        
        # Collect tiles along the path with their time-to-encounter
        # Use a dict to track earliest time for each tile (key = (row, col, zoom))
        tile_times: Dict[Tuple[int, int, int], Tuple[float, int]] = {}  # key -> (time, altitude_agl)
        
        for point in path_points:
            # Get zoom level for this point's altitude
            zoom_level = self._get_zoom_for_altitude(point.altitude_agl_ft)
            
            # Get tiles within radius of this path point
            tiles = self._get_tiles_in_radius(
                point.lat, point.lon, prefetch_radius_nm, zoom_level
            )
            
            # Track each tile with its earliest encounter time
            for (row, col) in tiles:
                tile_key = (row, col, zoom_level)
                
                # Skip if already in recently prefetched
                if tile_key in self._recently_prefetched:
                    continue
                
                # Keep the earliest time for each tile
                if tile_key not in tile_times:
                    tile_times[tile_key] = (point.time_to_reach_sec, point.altitude_agl_ft)
                elif point.time_to_reach_sec < tile_times[tile_key][0]:
                    tile_times[tile_key] = (point.time_to_reach_sec, point.altitude_agl_ft)

        # ADDITIONAL: Query sparse index for high-zoom airport tiles (ZL18/19)
        # along the flight path. Point-sampling misses these because ZL18 tiles
        # are ~1.4nm wide but sample points are ~15-20nm apart.
        for point in path_points:
            highzoom_tiles = get_highzoom_tiles_near(
                point.lat, point.lon,
                radius_nm=prefetch_radius_nm,
                maptype_filter=maptype_filter
            )
            for row, col, _maptype, hz_zoom in highzoom_tiles:
                tile_key = (row, col, hz_zoom)
                if tile_key in self._recently_prefetched:
                    continue
                if tile_key not in tile_times:
                    tile_times[tile_key] = (point.time_to_reach_sec, point.altitude_agl_ft)
                elif point.time_to_reach_sec < tile_times[tile_key][0]:
                    tile_times[tile_key] = (point.time_to_reach_sec, point.altitude_agl_ft)

        # Sort tiles by time-to-encounter (earliest first = nearest in time)
        sorted_tiles = sorted(tile_times.items(), key=lambda x: x[1][0])
        if streaming_options.flag("paging_prefetch"):
            near = {
                (row, col, zoom)
                for (row, col, _maptype, zoom), _eta in self.paging_split(
                    [
                        ((row, col, default_maptype, zoom), eta)
                        for (row, col, zoom), (eta, _alt) in sorted_tiles
                    ]
                )
            }
            sorted_tiles = [item for item in sorted_tiles if item[0] in near]

        if self._coordinator is not None:
            evidence = []
            max_candidates = self._coordinator.max_candidates
            for (row, col, zoom), (time_sec, _alt_agl) in sorted_tiles[
                :max_candidates
            ]:
                target_zoom = self._tile_cacher._get_target_zoom_level(
                    zoom, row=row, col=col
                )
                key = self._coordinator.make_key(
                    row,
                    col,
                    zoom,
                    target_zoom,
                    default_maptype,
                )
                evidence.append(
                    {
                        "key": key,
                        "eta_seconds": time_sec,
                        "distance_meters": max(0.0, time_sec) * max(
                            self.MIN_SPEED_MPS, float(datareftracker.spd)
                        ),
                        "quality_class": 2 if time_sec <= 600 else 3,
                        "source_confidence": 1.0,
                        "path_start": (lat, lon),
                        "path_end": (
                            path_points[-1].lat,
                            path_points[-1].lon,
                        ),
                    }
                )
            signature = tuple(item["key"] for item in evidence)
            if signature == self._last_simbrief_signature:
                return 0
            self._last_simbrief_signature = signature
            self._simbrief_generation += 1
            self._coordinator.replace_generation(
                PrefetchSource.SIMBRIEF,
                self._simbrief_generation,
                evidence,
            )
            return len(evidence)
        
        log.debug(f"Path prefetch: {len(path_points)} path points, {len(sorted_tiles)} unique tiles to prefetch")
        
        tiles_prefetched = 0
        
        # Prefetch tiles in order of encounter time
        for (row, col, zoom), (time_sec, alt_agl) in sorted_tiles:
            if chunks_submitted >= self.max_chunks:
                break
            
            tile_key = (row, col, zoom)
            
            # Skip if tile is already opened by X-Plane (on-demand logic handles it)
            if self._tile_cacher and self._tile_cacher.is_tile_opened_by_xplane(row, col, default_maptype, zoom):
                log.debug(f"Skipping prefetch for {row},{col}@ZL{zoom} - already opened by X-Plane")
                continue
            
            # Prefetch this tile
            submitted, complete = self._prefetch_tile(
                row, col, zoom, source="simbrief"
            )
            chunks_submitted += submitted

            if submitted > 0:
                tiles_prefetched += 1
                log.debug(f"Prefetch tile ({row},{col}) ZL{zoom}: ETA={time_sec/60:.1f}min, alt={alt_agl}ft AGL")

            # Only mark as recently prefetched if ALL chunks were submitted
            if complete:
                self._recently_prefetched.add(tile_key)
                if len(self._recently_prefetched) > self._max_recent:
                    try:
                        self._recently_prefetched.pop()
                    except KeyError:
                        pass

        return chunks_submitted
    
    def _prefetch_along_flight_plan_waypoints(self, lat: float, lon: float) -> int:
        """
        Fallback: Prefetch tiles around waypoints only (legacy behavior).
        
        Used when path interpolation fails or for compatibility.
        Skips tiles already opened by X-Plane.
        
        Returns number of chunks submitted.
        """
        chunks_submitted = 0
        
        # Use unified prefetch radius from config
        prefetch_radius_nm = self.prefetch_radius_nm
        
        # Get upcoming fixes (limited number to avoid overwhelming)
        upcoming_fixes = simbrief_flight_manager.get_upcoming_fixes(lat, lon, count=15)
        
        if not upcoming_fixes:
            return 0
        
        if self._coordinator is not None:
            evidence = {}
            default_maptype = self._get_maptype_filter() or "EOX"
            for fix_index, fix in enumerate(upcoming_fixes):
                zoom_level = self._get_zoom_for_altitude(
                    fix.altitude_agl_ft
                )
                eta = float(getattr(fix, "time_to_reach_sec", fix_index * 300))
                for row, col in self._get_tiles_in_radius(
                    fix.lat,
                    fix.lon,
                    prefetch_radius_nm,
                    zoom_level,
                ):
                    target_zoom = self._tile_cacher._get_target_zoom_level(
                        zoom_level, row=row, col=col
                    )
                    key = self._coordinator.make_key(
                        row,
                        col,
                        zoom_level,
                        target_zoom,
                        default_maptype,
                    )
                    previous = evidence.get(key)
                    if previous is None or eta < previous["eta_seconds"]:
                        evidence[key] = {
                            "key": key,
                            "eta_seconds": eta,
                            "distance_meters": eta
                            * max(
                                self.MIN_SPEED_MPS,
                                float(datareftracker.spd),
                            ),
                            "quality_class": 3,
                            "source_confidence": 0.8,
                            "path_start": (lat, lon),
                            "path_end": (fix.lat, fix.lon),
                        }
            ordered = sorted(
                evidence.values(),
                key=lambda item: item["eta_seconds"],
            )[: self._coordinator.max_candidates]
            signature = tuple(item["key"] for item in ordered)
            if signature == self._last_simbrief_signature:
                return 0
            self._last_simbrief_signature = signature
            self._simbrief_generation += 1
            self._coordinator.replace_generation(
                PrefetchSource.SIMBRIEF,
                self._simbrief_generation,
                ordered,
            )
            return len(ordered)

        # Legacy rollback path directly submits around upcoming fixes.
        for fix in upcoming_fixes:
            if chunks_submitted >= self.max_chunks:
                break
            
            # Determine zoom level based on the AGL altitude at this waypoint
            zoom_level = self._get_zoom_for_altitude(fix.altitude_agl_ft)
            
            log.debug(f"Prefetch fix {fix.ident}: MSL={fix.altitude_ft}ft, "
                     f"GND={fix.ground_height_ft}ft, AGL={fix.altitude_agl_ft}ft -> ZL{zoom_level}")
            
            # Prefetch tiles around this waypoint at the appropriate zoom level
            submitted = self._prefetch_waypoint_area(
                fix.lat, fix.lon, prefetch_radius_nm, zoom_level
            )
            chunks_submitted += submitted
        
        return chunks_submitted
    
    # Tile grid alignment: .ter files are placed every 16 slippy coordinates
    TILE_GRID_STEP = 16
    
    def _get_tiles_in_radius(self, center_lat: float, center_lon: float,
                              radius_nm: float, zoom: int) -> List[Tuple[int, int]]:
        """
        Get all tile coordinates (row, col) within a radius of a center point.
        
        IMPORTANT: Tiles are aligned to a 16-coordinate grid (each .ter covers
        16×16 slippy tiles). We step through the grid in increments of 16.
        
        Args:
            center_lat, center_lon: Center point coordinates
            radius_nm: Radius in nautical miles
            zoom: Zoom level for tile coordinates
            
        Returns:
            List of (row, col) tuples for tiles within the radius (grid-aligned)
        """
        tiles = []
        step = self.TILE_GRID_STEP
        
        # Convert radius to degrees (approximate)
        # 1 nm ≈ 1/60 degree latitude
        radius_deg_lat = radius_nm / 60.0
        radius_deg_lon = radius_nm / (60.0 * max(0.1, math.cos(math.radians(center_lat))))
        
        # Calculate tile coordinates
        n = 2 ** zoom
        
        def latlon_to_tile(lat, lon):
            """Convert lat/lon to grid-aligned tile coordinates."""
            raw_x = int((lon + 180) / 360 * n)
            lat_clamped = max(-85.0511, min(85.0511, lat))
            lat_rad = math.radians(lat_clamped)
            raw_y = int((1 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2 * n)
            # Align to tile grid (every 16 slippy coordinates)
            return ((raw_x // step) * step, (raw_y // step) * step)
        
        # Get tile range for the area (already grid-aligned)
        col_center, row_center = latlon_to_tile(center_lat, center_lon)
        col_min, row_min = latlon_to_tile(
            center_lat + radius_deg_lat,
            center_lon - radius_deg_lon
        )
        col_max, row_max = latlon_to_tile(
            center_lat - radius_deg_lat,
            center_lon + radius_deg_lon
        )
        
        # Limit the area to prevent too many tiles
        # Note: max_tiles_per_dim now counts actual tiles (each covers 16×16 area)
        max_tiles_per_dim = 5
        tiles_in_row = (row_max - row_min) // step + 1
        tiles_in_col = (col_max - col_min) // step + 1
        
        if tiles_in_row > max_tiles_per_dim:
            half_tiles = (max_tiles_per_dim // 2) * step
            row_min = row_center - half_tiles
            row_max = row_center + half_tiles
        if tiles_in_col > max_tiles_per_dim:
            half_tiles = (max_tiles_per_dim // 2) * step
            col_min = col_center - half_tiles
            col_max = col_center + half_tiles
        
        # Collect tiles in the area, stepping by 16 (tile grid)
        for row in range(row_min, row_max + 1, step):
            for col in range(col_min, col_max + 1, step):
                tiles.append((row, col))
        
        return tiles

    def corridor_half_width_m(self, size_m):
        """How far beside the path textures of this ground size are looked at."""
        return prefetch_corridor.half_width_m(
            get_paging_model().k * prefetch_corridor.RING_MARGIN,
            size_m,
            self.prefetch_radius_nm * 1852.0,
        )

    def tile_in_projected_corridor(self, row, col, zoom):
        """Reject broad DSF discoveries outside the current flight corridor."""
        camera = current_camera()
        if camera is None:
            return True
        try:
            lat, lon = paging_model.tile_centre(row, col, zoom, Tile.width)
            radius = self.prefetch_radius_nm * 1852.0
            corridor = prefetch_corridor.Corridor(
                lat=float(camera[0]),
                lon=float(camera[1]),
                track_deg=float(camera[3]),
                speed_mps=max(self.MIN_SPEED_MPS, float(camera[4])),
                radius_m=radius,
                lookahead_s=self.lookahead_sec,
            )
            along, across = corridor.offsets(lat, lon)
            return (
                corridor.holds(along, across)
                and along >= -min(radius, 10.0 * 1852.0)
            )
        except Exception:
            return True
    
    def _prefetch_waypoint_area(self, waypoint_lat: float, waypoint_lon: float,
                                  radius_nm: float, zoom: int) -> int:
        """
        Prefetch tiles within a radius around a waypoint.
        Skips tiles already opened by X-Plane.

        Uses _get_tiles_in_radius for correct 16-tile grid alignment.

        Returns number of chunks submitted.
        """
        chunks_submitted = 0

        # Get maptype for checking if tiles are opened
        maptype_filter = self._get_maptype_filter()
        default_maptype = maptype_filter or "EOX"

        # Get grid-aligned tiles within radius
        tiles = self._get_tiles_in_radius(waypoint_lat, waypoint_lon, radius_nm, zoom)

        for row, col in tiles:
            if chunks_submitted >= self.max_chunks:
                return chunks_submitted

            tile_key = (row, col, zoom)

            # Skip if recently prefetched
            if tile_key in self._recently_prefetched:
                continue

            # Skip if tile is already opened by X-Plane
            if self._tile_cacher and self._tile_cacher.is_tile_opened_by_xplane(row, col, default_maptype, zoom):
                log.debug(f"Skipping prefetch for {row},{col}@ZL{zoom} - already opened by X-Plane")
                continue

            # Prefetch this tile
            submitted, complete = self._prefetch_tile(
                row, col, zoom, source="simbrief"
            )
            chunks_submitted += submitted

            # Only mark as recently prefetched if ALL chunks were submitted
            if complete:
                self._recently_prefetched.add(tile_key)
                if len(self._recently_prefetched) > self._max_recent:
                    try:
                        self._recently_prefetched.pop()
                    except KeyError:
                        pass

        return chunks_submitted
    
    def _get_zoom_for_altitude(self, altitude_ft: int) -> int:
        """
        Get the appropriate zoom level for a given altitude.
        
        Uses the TileCacher's dynamic zoom manager if available and in dynamic mode.
        Falls back to fixed max_zoom otherwise.
        
        Args:
            altitude_ft: Altitude in feet
            
        Returns:
            Appropriate zoom level for the altitude
        """
        # Check if we have access to the tile cacher and it's in dynamic mode
        if self._tile_cacher is not None:
            max_zoom_mode = getattr(CFG.autoortho, 'max_zoom_mode', 'fixed')
            if max_zoom_mode == 'dynamic' and hasattr(self._tile_cacher, 'dynamic_zoom_manager'):
                zoom = self._tile_cacher.dynamic_zoom_manager.get_zoom_for_altitude(altitude_ft)
                log.debug(f"Dynamic zoom for altitude {altitude_ft}ft: ZL{zoom}")
                return zoom
        
        # Fall back to fixed max_zoom
        return int(getattr(CFG.autoortho, 'max_zoom', 16))
    
    HORIZON_EVERY_S = 10.0
    HORIZON_MAX_TILES = 80
    _horizon_at = 0.0

    def _tile_ready(self, row, col, maptype, zoom):
        """The tile is sharp at its target already (in memory or cached)."""
        cacher = self._tile_cacher
        target = cacher._get_target_zoom_level(zoom, row=row, col=col)
        tile_id = cacher._to_tile_id(row, col, maptype, zoom)
        tile = cacher.tiles.get(tile_id)
        if tile is not None and getattr(tile, "dds", None) is not None:
            try:
                if tile.max_zoom == target and tile.real_from() == 0:
                    return True
            except Exception:
                pass
        if dynamic_dds_cache is None:
            return False
        from types import SimpleNamespace

        probe = SimpleNamespace(row=row, col=col, maptype=maptype, tilename_zoom=zoom)
        return dynamic_dds_cache.contains(tile_id, target, probe)

    def _note_horizon(self, sorted_tiles):
        """Prefetch horizon for Home: how far ahead everything is already sharp.

        Walks the predicted path's tiles nearest first (at most every 10 s,
        at most 80 tiles) and publishes the distance of the last ready one
        before the first that is not.
        """
        now = time.monotonic()
        if now - self._horizon_at < self.HORIZON_EVERY_S:
            return
        self._horizon_at = now
        horizon = 0.0
        try:
            for (row, col, maptype, zoom), distance in sorted_tiles[: self.HORIZON_MAX_TILES]:
                if not self._tile_ready(row, col, maptype, zoom):
                    break
                horizon = max(horizon, float(distance))
            set_stat(f"prefetch_horizon_m:{os.getpid()}", int(horizon))
        except Exception as exc:  # statistics only
            log.debug(f"Prefetch horizon failed: {exc}")

    # A plan is also made anew when the aircraft turned this much.
    REPLAN_TURN_DEG = 10.0
    # Chunks of coarse levels the corridor may queue per cycle, whatever
    # prefetch_max_chunks says: they are ordered by deadline and the queue is
    # bounded (512 at most), so a small limit would only hold back what is next.
    MIN_CORRIDOR_CHUNKS = 512
    # How long a texture counts as fetched before it is looked at again, and
    # how long an answer of the DDS cache holds.
    FETCHED_FOR_S = 900.0
    CACHED_FOR_S = 60.0
    # Textures the download queue may refuse before a batch ends.
    MAX_REFUSED = 3
    MAX_KNOWN_LEVELS = 20000

    def _do_velocity_prefetch_cycle(self, lat: float, lon: float):
        """Fetch what X-Plane will ask for along the current path.

        Every few seconds the corridor along the true track is planned: each
        texture in it, the level it will need within the lead time and when
        (see prefetch_corridor.py). Level 0 goes to the prefetch coordinator,
        which downloads and builds it; the coarser levels are queued here, the
        soonest needed first, a batch per cycle.
        """
        speed = float(datareftracker.spd or 0.0)
        if speed < self.MIN_SPEED_MPS:  # parked, taxiing
            self._corridor_plan_at = None
            self._corridor_queue.clear()
            return 0
        track = float(_path_track())
        now = time.monotonic()
        planned = 0
        if (
            self._corridor_plan_at is None
            or now - self._corridor_plan_at >= prefetch_corridor.PLAN_EVERY_S
            or abs((track - self._corridor_track + 180.0) % 360.0 - 180.0)
            > self.REPLAN_TURN_DEG
        ):
            self._corridor_plan_at = now
            self._corridor_track = track
            planned = self._plan_corridor(lat, lon, track, speed, now)
        return planned + self._submit_corridor(now)

    def _corridor_tiles(self, corridor_for):
        """The textures in the corridor: tile -> centre (lat, lon)."""
        tiles = get_tiles_in_corridor(corridor_for)
        override = self._get_maptype_filter()
        if tiles is None:
            # No scenery registered its terrain: guess the zoom from the
            # height, and that every texture of it exists.
            zoom = self._get_zoom_for_altitude(
                int(getattr(datareftracker, "alt_agl_ft", 0) or 0)
            )
            maptype = override or "EOX"
            return {
                (row, col, maptype, zoom): (tile_lat, tile_lon)
                for row, col, tile_lat, tile_lon in TerrainTileLookup.corridor_grid(
                    corridor_for(zoom), zoom
                )
            }
        if override is None:
            return tiles
        # The .ter files name the map the scenery was made with; the textures
        # are served from the chosen one.
        return {
            (row, col, override, zoom): centre
            for (row, col, _maptype, zoom), centre in tiles.items()
        }

    def _plan_corridor(self, lat, lon, track, speed, now):
        """Plan the corridor; returns how many textures were handed over."""
        lookahead = self.lookahead_sec
        if self.lookahead_unlimited:
            lookahead = 30 * 60
        corridors = {}

        def corridor_for(zoom):
            if zoom not in corridors:
                size_m = paging_model.tile_size_m(lat, zoom, Tile.width)
                corridors[zoom] = prefetch_corridor.Corridor(
                    lat=lat, lon=lon, track_deg=track, speed_mps=speed,
                    radius_m=self.corridor_half_width_m(size_m),
                    lookahead_s=lookahead,
                )
            return corridors[zoom]

        tiles = self._corridor_tiles(corridor_for)
        lead_s = max(1.0, streaming_options.number("paging_lead_seconds"))
        k = get_paging_model().k * prefetch_corridor.RING_MARGIN
        by_level = streaming_options.flag("paging_prefetch")
        ahead = []
        needs = []
        for tile, (tile_lat, tile_lon) in tiles.items():
            along, across = corridor_for(tile[3]).offsets(tile_lat, tile_lon)
            size_m = paging_model.tile_size_m(tile_lat, tile[3], Tile.width)
            if along >= 0.0 and abs(across) <= size_m:
                ahead.append((tile, along))
            wanted = prefetch_corridor.needs(along, across, size_m, speed, lead_s, k)
            if not by_level:
                wanted = (prefetch_corridor.Need(0, wanted[-1].when_s),)
            for need in wanted:
                if not self._level_at_hand(tile, need.level, now):
                    needs.append((need.when_s, need.level, tile))
        self._note_horizon(sorted(ahead, key=lambda item: item[1]))
        needs.sort(key=lambda item: (item[0], item[1]))

        sharp = []
        if self._coordinator is not None:
            sharp = [item for item in needs if item[1] <= 0]
            needs = [item for item in needs if item[1] > 0]
            self._publish_sharp(sharp, lat, lon, track, speed, lookahead)
        self._corridor_queue = deque(
            (now + when_s, level, tile) for when_s, level, tile in needs
        )
        bump("prefetch_corridor_plans")
        if needs:
            bump("paging_prefetch_coarse_tiles", len(needs))
        return len(sharp)

    def _publish_sharp(self, sharp, lat, lon, track, speed, lookahead):
        """Hand the textures needed at full detail to the coordinator."""
        # The order of a texture's chunks follows the path. The same path is
        # named until it changes: another one starts every texture's order
        # from the beginning.
        path = self._corridor_path
        if path is not None:
            turned = abs((track - path[2] + 180.0) % 360.0 - 180.0)
            flown = paging_model.ground_distance_m(*path[0], lat, lon)
        if (
            path is None
            or turned > self.REPLAN_TURN_DEG
            or flown > self.prefetch_radius_nm * 1852.0 * 0.25
        ):
            reach = min(speed * lookahead, 200_000.0)
            end_lat = lat + reach * math.cos(math.radians(track)) / 111320.0
            end_lon = lon + reach * math.sin(math.radians(track)) / (
                111320.0 * max(0.01, math.cos(math.radians(lat)))
            )
            path = self._corridor_path = (
                (lat, lon), (max(-85.0, min(85.0, end_lat)), end_lon), track
            )
        evidence = []
        for when_s, _level, (row, col, maptype, zoom) in sharp[
            : self._coordinator.max_candidates
        ]:
            target_zoom = self._tile_cacher._get_target_zoom_level(
                zoom, row=row, col=col
            )
            evidence.append(
                {
                    "key": self._coordinator.make_key(
                        row, col, zoom, target_zoom, maptype
                    ),
                    "eta_seconds": when_s,
                    "distance_meters": when_s * speed,
                    "quality_class": 2,
                    "source_confidence": 0.9,
                    "path_start": path[0],
                    "path_end": path[1],
                }
            )
        self._velocity_generation += 1
        self._coordinator.replace_generation(
            PrefetchSource.VELOCITY,
            self._velocity_generation,
            evidence,
        )

    def _submit_corridor(self, now):
        """Queue the next batch of the plan's coarse levels."""
        budget = max(self.max_chunks, self.MIN_CORRIDOR_CHUNKS)
        submitted = refused = 0
        while self._corridor_queue and submitted < budget:
            due_at, level, tile = self._corridor_queue[0]
            row, col, maptype, zoom = tile
            if self._tile_cacher.is_tile_opened_by_xplane(row, col, maptype, zoom):
                self._corridor_queue.popleft()  # the live path owns it
                continue
            count, complete = self._prefetch_tile(
                row, col, zoom, maptype,
                max_chunks=budget - submitted,
                first_mip=level,
                source="paging" if level > 0 else "velocity",
                due_s=max(0.0, due_at - now),
                imminent=True,
            )
            submitted += count
            if not complete and submitted >= budget:
                break  # the batch is full: the rest of it next cycle
            self._corridor_queue.popleft()
            if complete:
                self._know_level(
                    self._fetched_levels, self._target_key(tile), level,
                    now + self.FETCHED_FOR_S,
                )
                continue
            # Refused (a full queue, live downloads): the next plan has it
            # again. Going on keeps one bad texture from blocking the rest.
            refused += 1
            if refused >= self.MAX_REFUSED:
                break
        if submitted:
            bump("paging_prefetch_coarse_chunks", submitted)
            bump("prefetch_chunk_count", submitted)
            self._prefetch_count += submitted
        return submitted

    def _target_key(self, tile):
        """A texture at the zoom it is built to now: a level of another
        target (altitude-based quality, the texture cap) is other imagery."""
        row, col, _maptype, zoom = tile
        return (*tile, self._tile_cacher._get_target_zoom_level(zoom, row=row, col=col))

    @staticmethod
    def _known_level(known, key, level, now):
        finest, until = known.get(key, (math.inf, 0.0))
        return now < until and finest <= level

    def _know_level(self, known, key, level, until):
        known.pop(key, None)
        known[key] = (level, until)
        while len(known) > self.MAX_KNOWN_LEVELS:
            known.popitem(last=False)

    def _level_at_hand(self, tile, level, now):
        """X-Plane has this level already, or it was fetched or built."""
        row, col, _maptype, zoom = tile
        read = tile_ledger.read_level(
            prefetch_ledger.ledger_key(row, col, zoom), now
        )
        if read is not None and read <= level:
            return True
        key = self._target_key(tile)
        if self._known_level(self._fetched_levels, key, level, now):
            return True
        if now >= self._cached_levels.get(key, (0, 0.0))[1]:
            cached = self._cached_level(*key)
            self._know_level(
                self._cached_levels, key,
                math.inf if cached is None else cached, now + self.CACHED_FOR_S,
            )
        return self._known_level(self._cached_levels, key, level, now)

    def _cached_level(self, row, col, maptype, zoom, target_zoom):
        """The finest level the DDS cache can serve of a texture, or None."""
        cache = dynamic_dds_cache
        if cache is None:
            return None
        maptype = self._tile_cacher._resolve_maptype(row, col, maptype, zoom)
        level = cache.finest_level(row, col, maptype, zoom, target_zoom)
        if level and not _partial_direct_reads():
            return None
        return level
    
    def _get_maptype_filter(self) -> Optional[str]:
        """
        Get the maptype to filter by when querying terrain index.

        Returns:
            Maptype string (e.g., "BI", "EOX") if override is set, None otherwise.
            When None, all maptypes are accepted from the terrain index.
            Returns None for "Custom Map" since different cells may use different providers.
        """
        if self._tile_cacher is not None:
            override = getattr(self._tile_cacher, 'maptype_override', None)
            if override and override != "Use tile default" and override != "Custom Map":
                return override
        return None  # Accept any maptype from terrain index
    
    def paging_split(self, tiles, budget=None):
        """Fetch far tiles only to the level X-Plane will want; return the near ones.

        For the textures along a SimBrief route. ``tiles`` is a list of
        ``((row, col, maptype, zoom), eta)``, the ETA in seconds.
        Tiles the paging model puts at full detail (mipmap 0) are returned
        for the normal full-quality prefetch. Every other tile gets only the
        chunks of its predicted level and coarser here: a far tile costs one
        low-zoom chunk instead of every chunk of every level.
        """
        if not streaming_options.flag("paging_prefetch") or self._tile_cacher is None:
            return list(tiles)
        camera = current_camera()
        if camera is None:
            return list(tiles)
        budget = self.max_chunks if budget is None else max(0, int(budget))
        now = time.monotonic()
        near = []
        submitted = 0
        coarse_tiles = 0
        for tile, eta in tiles:
            row, col, maptype, zoom = tile
            mip = paging_target_mip(row, col, zoom, camera)
            if mip is None or mip <= 0:
                near.append((tile, eta))
                continue
            coarse_tiles += 1
            mip = min(mip, paging_model.BASE_LEVEL)
            if submitted >= budget or self._level_at_hand(tile, mip, now):
                continue
            if self._tile_cacher.is_tile_opened_by_xplane(row, col, maptype, zoom):
                continue
            count, complete = self._prefetch_tile(
                row,
                col,
                zoom,
                maptype,
                max_chunks=budget - submitted,
                first_mip=mip,
                source="paging",
                # The route's ETA is to the texture itself: after the
                # corridor's work, which knows when each level is read.
                due_s=math.inf,
            )
            submitted += count
            if complete:
                self._know_level(
                    self._fetched_levels, self._target_key(tile), mip,
                    now + self.FETCHED_FOR_S,
                )
        if coarse_tiles:
            bump("paging_prefetch_coarse_tiles", coarse_tiles)
        if submitted:
            bump("paging_prefetch_coarse_chunks", submitted)
            self._prefetch_count += submitted
        return near

    def _prefetch_tile(
        self,
        row,
        col,
        zoom,
        maptype: Optional[str] = None,
        max_chunks: Optional[int] = None,
        first_mip: int = 0,
        source: str = "velocity",
        due_s: Optional[float] = None,
        imminent: bool = False,
    ):
        """
        Submit prefetch requests for a tile's chunks at ALL mipmap levels.

        With ``first_mip`` > 0 only that level and the coarser ones are
        fetched: the paging model says X-Plane will not want finer ones yet.

        ``source`` names the prefetch path for the prefetch ledger
        (velocity, simbrief, paging, ter, dsf or start). The ter, dsf and
        start sources start at ``first_mip`` or at the texture's load level
        (paging_model.load_level), whichever is finer.

        ``due_s``: in how many seconds X-Plane will read it, which orders the
        downloads; ``math.inf`` for work without a deadline, which goes last.
        None: at once. ``imminent`` work keeps a share of the download slots
        while X-Plane's own downloads run (``prefetch_live_share``).

        Args:
            row: Tile row coordinate
            col: Tile column coordinate
            zoom: Zoom level (max zoom for this tile)
            maptype: Optional maptype (e.g., "BI", "EOX"). If None, uses config.

        Returns (submitted, complete) tuple:
            submitted: Number of chunks submitted to the queue
            complete: True if all submittable chunks were submitted (or none needed)

        Downloads chunks for all mipmap levels (ZL16, ZL15, ZL14, etc.) to ensure
        the prebuilt DDS matches on-demand behavior where X-Plane may request
        any mipmap level first and get native-resolution chunks.

        IMPORTANT: Uses _open_tile()/_close_tile() pair to properly manage refs.
        This ensures prefetched tiles can be evicted when no longer needed.

        If X-Plane has also opened this tile (refs > 1 after our open), we drop
        it and let the on-demand tile build logic handle it instead, except
        for the ter and start sources (see _fetch_while_xp_holds).
        """
        load_ahead = source in LOAD_AHEAD_SOURCES
        if not (
            is_load_ahead_allowed()
            if load_ahead
            else is_prefetch_runtime_allowed(imminent=imminent)
        ):
            return 0, False

        # Get maptype from parameter or config
        if maptype is None:
            maptype = getattr(CFG.autoortho, 'maptype_override', None)
            if not maptype or maptype in ("Use tile default", "Custom Map"):
                maptype = "EOX"
        
        tile = None
        level_job = None
        try:
            # Use _open_tile() to properly increment refs (balanced with _close_tile below)
            # This ensures prefetched tiles don't accumulate refs and block eviction.
            opener = getattr(self._tile_cacher, "_open_tile_background", None)
            if not callable(opener):
                opener = self._tile_cacher._open_tile
            tile = opener(row, col, maptype, zoom)
            if not tile:
                return 0, True
            
            # If tile has refs > 1, X-Plane has also opened it - drop and let on-demand handle
            # Our _open_tile incremented refs to 1 (new) or +1 (existing). If refs > 1 now,
            # it means X-Plane is actively using this tile. The load-ahead
            # sources go on unless their level is at hand (_fetch_while_xp_holds).
            if tile.refs > 1 and not _fetch_while_xp_holds(tile, source, first_mip):
                log.debug(f"Tile {row},{col}@ZL{zoom} has refs={tile.refs}, X-Plane is using it - dropping prefetch")
                return 0, True
            
            submitted = 0
            total_submittable = 0
            truncated = False
            all_ready = True
            queued_chunks = {}
            # For the level builder: every chunk of these levels, and whether
            # each is ready or on its way (see level_builder.py).
            job_chunks = []
            job_complete = True
            # Levels down to the base level only: the coarser ones are
            # halved from it (_base_level), so no image is fetched for them.
            base = _base_level(tile)
            start_mip = min(max(0, int(first_mip)), base)
            start_mip = _load_ahead_start_level(tile, start_mip, source)
            # =========================================================================
            # Download chunks for every mipmap level from start_mip to the base
            # This ensures prebuilt DDS matches on-demand behavior where X-Plane
            # may request any mipmap first and get native-resolution chunks.
            #
            # Mipmap levels and their zoom (8192 px ZL16 texture, max zoom 17):
            #   mipmap 0 → max_zoom (ZL17) → 1024 chunks (highest detail)
            #   mipmap 1 → max_zoom-1 (ZL16) → 256 chunks
            #   mipmap 2 → max_zoom-2 (ZL15) → 64 chunks
            #   mipmap 3 → max_zoom-3 (ZL14) → 16 chunks
            #   mipmap 4 → max_zoom-4 (ZL13) → 4 chunks (the base level)
            #   mipmap 5 and coarser: halved from the base, never fetched
            # =========================================================================

            # Levels the texture's cache file holds are not fetched again: their
            # images were not kept once saved (B2). Under AO_ZL12_BASE the
            # base zooms still are, as before.
            held_from = (
                self._cached_level(row, col, tile.maptype, zoom, tile.max_zoom)
                if _forget_saved_images else None
            )
            refetch_held_base = low_zoom_base.zl12_base()
            levels_skipped = 0
            for mipmap in range(start_mip, base + 1):
                if truncated:
                    break
                mipmap_zoom = tile.max_zoom - mipmap

                # Don't go below minimum zoom
                if mipmap_zoom < tile.min_zoom:
                    break

                if (
                    held_from is not None
                    and mipmap >= held_from
                    and not (refetch_held_base and _is_base_zoom(mipmap_zoom))
                ):
                    levels_skipped += 1
                    continue

                # Create chunks for this zoom level if they don't exist
                tile._create_chunks(mipmap_zoom)

                mipmap_chunks = tile.chunks.get(mipmap_zoom, [])
                if not mipmap_chunks:
                    continue

                if mipmap == 0 and tile_completion_tracker is not None:
                    tile_completion_tracker.start_tracking(tile, zoom)

                for chunk in mipmap_chunks:
                    if max_chunks is not None and submitted >= max_chunks:
                        truncated = True
                        break
                    job_chunks.append(chunk)
                    # Skip if already ready, in flight, or failed
                    if chunk.ready.is_set():
                        continue
                    all_ready = False
                    if chunk.in_queue or chunk.in_flight:
                        continue
                    if chunk.permanent_failure:
                        job_complete = False
                        continue

                    total_submittable += 1

                    # Priority: mipmap 0 = most important, higher mipmaps = less important
                    # Lower priority number = more urgent
                    chunk.priority = (
                        self.PREFETCH_PRIORITY_OFFSET + mipmap
                        if due_s is None
                        else prefetch_corridor.deadline_priority(due_s, mipmap)
                    )
                    chunk.prefetch = True
                    chunk.prefetch_imminent = imminent
                    chunk.prefetch_load_ahead = load_ahead
                    chunk.fetch_purpose = source

                    # Submit to chunk getter with shorter prefetch timeouts
                    # Prefetch chunks should fail fast to keep the pipeline flowing;
                    # the healing system handles any permanently failed chunks later
                    if chunk_getter.submit(chunk, timeout=(5, 10), max_attempts=8):
                        submitted += 1
                        queued_chunks[mipmap] = queued_chunks.get(mipmap, 0) + 1
                    else:
                        job_complete = False
            if levels_skipped:
                bump("prefetch_levels_skipped_cached", levels_skipped)

            if (
                start_mip > 0
                and (held_from is None or start_mip < held_from)  # else in the file
                and job_complete
                and not truncated
                and job_chunks
                and level_build_queue is not None
            ):
                level_job = (tile.maptype, tile.max_zoom, job_chunks)

            complete = not truncated and (
                (total_submittable == 0) or (submitted == total_submittable)
            )
            if submitted > 0 or (not truncated and total_submittable == 0):
                _ledger_queued(
                    row, col, zoom, start_mip, source, queued_chunks, due_s
                )
                if all_ready and not truncated:
                    _ledger_done(row, col, zoom, start_mip)
            return submitted, complete
            
        except Exception as e:
            log.debug(f"Prefetch error for tile {row},{col}: {e}")
            return 0, False
        finally:
            # Always close the tile to decrement refs - this balances _open_tile() above.
            # The tile stays in the cache (enable_cache=True) but with refs decremented,
            # allowing eviction to work properly when the tile is no longer needed.
            if tile is not None:
                try:
                    self._tile_cacher._close_tile(row, col, maptype, zoom)
                except Exception:
                    pass  # Don't let close errors mask the original exception
            # After the close: a job whose imagery is all at hand may run at
            # once, and it leaves a texture that anything else holds.
            if level_job is not None:
                _register_level_job(row, col, zoom, start_mip, due_s, *level_job)

    def prefetch_tiles(
        self,
        tiles: List[Tuple[int, int, str, int]],
        max_chunks: Optional[int] = None,
        source: str = "dsf",
    ) -> int:
        """Queue an explicit ordered set of terrain tiles."""
        if not is_prefetch_runtime_allowed():
            return 0
        limit = self.max_chunks if max_chunks is None else max(1, max_chunks)
        submitted_total = 0
        for row, col, maptype, zoom in tiles:
            if submitted_total >= limit or is_shutdown_requested():
                break
            key = (row, col, maptype, zoom)
            if key in self._recently_prefetched:
                continue
            submitted, complete = self._prefetch_tile(
                row,
                col,
                zoom,
                maptype,
                max_chunks=limit - submitted_total,
                source=source,
            )
            submitted_total += submitted
            if complete:
                self._recently_prefetched.add(key)
                if len(self._recently_prefetched) > self._max_recent:
                    self._recently_prefetched.pop()
        if submitted_total:
            self._prefetch_count += submitted_total
            bump("dsf_prefetch_chunk_count", submitted_total)
        return submitted_total


# Global prefetcher instance
spatial_prefetcher = SpatialPrefetcher()


def start_prefetcher(tile_cacher, scenery_id="default"):
    """Start the spatial prefetcher with the given tile cacher."""
    global prefetch_coordinator
    clear_shutdown_request()
    spatial_prefetcher.set_tile_cacher(tile_cacher)
    if _prefetch_v2_enabled() and spatial_prefetcher.enabled:
        if prefetch_coordinator is None:
            try:
                memory_limit = int(
                    float(getattr(CFG.cache, "cache_mem_limit", 4))
                    * 1024
                    * 1024
                    * 1024
                    * 0.125
                ) // _active_mount_worker_count()
            except (TypeError, ValueError):
                memory_limit = 512 * 1024 * 1024
            try:
                provider_capacity = int(
                    resolve_provider_setting("provider_max_in_flight")
                )
            except Exception:
                provider_capacity = 64
            prefetch_coordinator = PrefetchCoordinator(
                tile_cacher=tile_cacher,
                chunk_getter=chunk_getter,
                scenery_id=scenery_id,
                admission_burst=int(
                    getattr(CFG.autoortho, "prefetch_admission_burst", 64)
                ),
                max_candidates=256,
                max_tile_leases=min(96, max(16, provider_capacity)),
                max_materialized_chunks=max(
                    64, min(512, 2 * provider_capacity)
                ),
                max_jpeg_bytes=max(
                    64 * 1024 * 1024,
                    min(512 * 1024 * 1024, memory_limit),
                ),
                metric=bump,
                gauge=profile_gauge,
                on_publish=_ledger_coordinator_published,
                on_complete=_ledger_coordinator_complete,
                on_chunks=_ledger_coordinator_chunks,
            )
            prefetch_coordinator.start()
        spatial_prefetcher.set_coordinator(prefetch_coordinator)
    else:
        spatial_prefetcher.set_coordinator(None)
    spatial_prefetcher.start()
    live_settings.start()
    _start_terrain_load_ahead()


def prefetch_dsf(
    dsf_path: str,
    max_chunks: Optional[int] = None,
    cursor: Optional[int] = None,
):
    if not is_prefetch_runtime_allowed():
        return {
            "submitted": 0,
            "complete": False,
            "pressure": True,
            "cursor": cursor,
        }
    tiles = get_tiles_for_dsf(dsf_path)
    maptype_override = spatial_prefetcher._get_maptype_filter()
    if maptype_override:
        tiles = [
            (row, col, maptype_override, zoom)
            for row, col, _terrain_maptype, zoom in tiles
        ]
    if prefetch_coordinator is not None:
        start = max(0, int(cursor or 0))
        batch_size = max(1, min(64, int(max_chunks or 64)))
        end = min(len(tiles), start + batch_size)
        submitted = 0
        next_cursor = start
        pressure = False
        generation = os.path.normcase(os.path.abspath(dsf_path))
        camera = (
            current_camera()
            if streaming_options.flag("paging_prefetch")
            else None
        )
        for row, col, maptype, zoom in tiles[start:end]:
            target_zoom = spatial_prefetcher._tile_cacher._get_target_zoom_level(
                zoom, row=row, col=col
            )
            if camera is not None:
                # Paging prefetch: a tile X-Plane will not want at full
                # detail gets only its level and coarser, wherever it is.
                mip = paging_target_mip(row, col, zoom, camera)
                if mip is not None and mip > 0:
                    # X-Plane's first read of a texture it loads is level 4
                    # however far away it is: a coarser one would be built
                    # ahead for nothing (the base only, 4,190 of 8,503 level
                    # jobs on ref1, 2026-12-09).
                    mip = min(mip, paging_model.BASE_LEVEL)
                    if not spatial_prefetcher._tile_cacher.is_tile_opened_by_xplane(
                        row, col, maptype, zoom
                    ):
                        count, _complete = spatial_prefetcher._prefetch_tile(
                            row, col, zoom, maptype, first_mip=mip, source="dsf",
                            due_s=math.inf,
                        )
                        bump("dsf_paging_coarse_chunks", count)
                    next_cursor += 1
                    continue
            if not spatial_prefetcher.tile_in_projected_corridor(
                row, col, zoom
            ):
                bump("dsf_candidates_outside_corridor")
                next_cursor += 1
                continue
            key = prefetch_coordinator.make_key(
                row,
                col,
                zoom,
                target_zoom,
                maptype,
            )
            created = prefetch_coordinator.publish(
                key,
                source=PrefetchSource.DSF,
                generation=generation,
                quality_class=4,
                source_confidence=0.7,
            )
            if not created and not prefetch_coordinator.is_known(key):
                pressure = True
                break
            submitted += int(created)
            next_cursor += 1
        complete = next_cursor >= len(tiles)
        return {
            "submitted": submitted,
            "complete": complete,
            "pressure": pressure,
            "cursor": None if complete else next_cursor,
        }
    return spatial_prefetcher.prefetch_tiles(
        tiles, max_chunks=max_chunks
    )


# ============================================================================
# TERRAIN LOAD-AHEAD: warm textures as X-Plane opens their .ter files
# ============================================================================
terrain_load_ahead = None


def load_ahead_warm(row, col, maptype, zoom):
    """Fetch what a texture X-Plane is about to load needs.

    Its paging level with a known aircraft position, else level 4;
    _prefetch_tile lowers either to the texture's load level, which is its
    base level too (_base_level): no coarser level is fetched. A texture
    X-Plane holds open is warmed too, unless its cache file has that level
    already. Returns False when nothing could be queued now.
    """
    if not is_load_ahead_allowed():
        return False
    cacher = spatial_prefetcher._tile_cacher
    if cacher is None:
        return True
    held = cacher.is_tile_opened_by_xplane(row, col, maptype, zoom)
    mip = paging_target_mip(row, col, zoom)
    if mip is None:
        mip = paging_model.BASE_LEVEL  # no position yet: the base level of every texture
    # Never coarser than the level X-Plane reads first when it loads a
    # texture, however far away it is (see the DSF load-ahead above).
    mip = min(mip, paging_model.BASE_LEVEL)
    if held and _load_level_in_file(cacher, row, col, maptype, zoom, mip):
        bump("load_ahead_skipped_xp_open")
        return True  # X-Plane reads it from a file that has the level
    submitted, complete = spatial_prefetcher._prefetch_tile(
        row, col, zoom, maptype, first_mip=mip, source="ter", imminent=True
    )
    bump("ter_load_ahead_chunks", submitted)
    if not is_flight_runtime_allowed():
        bump("ter_load_ahead_before_flight")
    return complete or submitted > 0


# ---------------------------------------------------------------------------
# The loading screen (orthostreamxp-gap-plan.md, "Waits on the loading
# screen"): the load level by texture width, warming textures X-Plane holds
# open, and the start focus.
# ---------------------------------------------------------------------------
try:
    from autoortho import start_focus
except ImportError:  # direct execution / PyInstaller layout
    import start_focus

# Prefetch of the loading screen: runs before the flight (is_load_ahead_allowed)
# and still warms a texture X-Plane holds open.
LOAD_AHEAD_SOURCES = ("ter", "start")
# Prefetch that fetches a texture's load level, which follows its width.
LOAD_LEVEL_SOURCES = ("ter", "dsf", "start")


def _dds_block_bytes():
    return 16 if str(CFG.pydds.format).upper() in ("BC3", "DXT5") else 8


def _base_level(tile):
    """The base level of ``tile``: the coarsest level built from its own
    images. Every coarser one is made by halving it, so no image is fetched
    for those (OrthoStreamXP gap plan, item 7; OrthoStreamXP builds its
    coarsest levels from mip 4 the same way).

    The texture's load level (``paging_model.load_level_for_width``), whose
    images the load-ahead fetches anyway: level 4 of an 8192 px ZL16 texture
    and level 3 of a 4096 px one (four ZL13 images each), level 3 of a ZL18
    airport texture (four ZL15 images). Before, the base was the one image
    covering the texture (``max_mipmap``: ZL12, ZL14 for ZL18), downloaded
    only for the header chunk and the levels coarser than the load level;
    ``AO_ZL12_BASE=1`` brings that back.
    """
    max_mipmap = int(tile.max_mipmap)
    if low_zoom_base.zl12_base():
        return max_mipmap
    try:
        dds = tile.dds
        if dds is not None:
            width, block = int(dds.width), int(getattr(dds, "blocksize", 8) or 8)
        else:
            width, block = int(tile.chunks_per_row) * 256, _dds_block_bytes()
        level = paging_model.load_level_for_width(width, block)
    except Exception:
        return max_mipmap
    return max(0, min(max_mipmap, int(level)))


def _load_ahead_start_level(tile, start_mip, source, count=True):
    """The level a prefetch of ``source`` starts at on ``tile``.

    For the ter, dsf and start sources, ``start_mip`` or the texture's load
    level, whichever is finer: level 3 of a 4096 px texture, whose last 16
    pages lie there (R20), where the callers' cap gave level 4 to every
    texture. Counted as ``load_ahead_level_{n}`` (levels 1 and coarser:
    full-detail DSF prefetch is not a load-level job).
    """
    if source not in LOAD_LEVEL_SOURCES:
        return start_mip
    try:
        dds = tile.dds
        if dds is not None:
            width, block = int(dds.width), int(getattr(dds, "blocksize", 8) or 8)
        else:
            width, block = int(tile.chunks_per_row) * 256, _dds_block_bytes()
        level = min(int(start_mip), paging_model.load_level_for_width(width, block))
    except Exception:
        return start_mip
    if count and level > 0:
        try:
            bump(f"load_ahead_level_{level}")
        except Exception:
            pass
    return level


def _level_at_hand(tile, level):
    """Whether ``level`` and the coarser levels of ``tile`` are built in
    its buffers, or its cache file holds them."""
    try:
        dds = tile.dds
        if dds is not None and dds.mipmap_list:
            last = min(int(tile.max_mipmap), len(dds.mipmap_list) - 1)
            if level <= last and all(
                dds.mipmap_list[i].retrieved for i in range(level, last + 1)
            ):
                return True
        cache = dynamic_dds_cache
        if cache is None:
            return False
        finest = cache.finest_level(
            tile.row, tile.col, tile.maptype, tile.tilename_zoom, tile.max_zoom
        )
        return finest is not None and finest <= level
    except Exception:
        return False


def _fetch_while_xp_holds(tile, source, first_mip):
    """Whether a prefetch goes on with a texture X-Plane holds open.

    The load-ahead sources do, unless the level they fetch is at hand: the
    chunk getter skips images queued or in flight, and X-Plane's read joins
    the downloads in flight. The level job follows the builder's own rules.
    Other prefetch leaves the texture to the read, as before. Counted as
    ``load_ahead_xp_open_fetched`` or ``prefetch_dropped_xp_open:{source}``.
    """
    fetch = False
    try:
        if source in LOAD_AHEAD_SOURCES:
            level = _load_ahead_start_level(
                tile, min(max(0, int(first_mip)), _base_level(tile)), source,
                count=False,
            )
            fetch = not _level_at_hand(tile, level)
    except Exception:
        fetch = False
    try:
        bump(
            "load_ahead_xp_open_fetched" if fetch
            else f"prefetch_dropped_xp_open:{source}"
        )
    except Exception:
        pass
    return fetch


def _load_level_in_file(cacher, row, col, maptype, zoom, mip):
    """Whether the cache file of a texture has its load level (``mip`` or
    the load level, whichever is finer) and every coarser one."""
    cache = dynamic_dds_cache
    if cache is None:
        return False
    try:
        target_zoom = cacher._get_target_zoom_level(zoom, row=row, col=col)
        width, _height = _tile_dimensions(zoom, target_zoom)
        level = min(int(mip), paging_model.load_level_for_width(width, _dds_block_bytes()))
        resolve = getattr(cacher, "_resolve_maptype", None)
        resolved = resolve(row, col, maptype, zoom) if resolve is not None else maptype
        finest = cache.finest_level(row, col, resolved, zoom, target_zoom)
        return finest is not None and finest <= level
    except Exception:
        return False


# Where the aircraft is before X-Plane sends it, from the first sharp reads,
# and one pass of warming around it (start_focus.py). AO_START_FOCUS=0: off.
start_focus_state = start_focus.StartFocus()


def _note_start_focus(row, col, tilename_zoom, width, mip):
    """The first step of note_texture_wanted, until the first real position.

    Python and native reads both report their wanted level there. Never
    raises into the read.
    """
    state = start_focus_state
    if state.done:
        return
    try:
        camera = current_camera()
        if camera is not None:
            error_km = state.note_position(camera[0], camera[1])
            if error_km is not None:
                log.info(f"Start focus handed over: start_focus_error_km={error_km:.1f}")
            return
        if row is None or col is None or tilename_zoom is None:
            return
        if mip is None or int(mip) > start_focus.SHARP_LEVEL:
            return
        focus = state.note_read(
            row, col, tilename_zoom, width, mip, _dds_block_bytes()
        )
        if focus is None:
            return
        bump("start_focus_set")
        log.info(
            f"Start focus at {focus[0]:.4f}, {focus[1]:.4f} from the first "
            f"sharp reads: warming the textures around it"
        )
        state.start_ring(_start_ring_textures, _start_ring_prefetch, metric=bump)
    except Exception as exc:
        log.debug(f"Start focus failed: {exc}")


def _start_ring_textures():
    """The textures whose .ter X-Plane opened (the load-ahead's)."""
    queue = terrain_load_ahead
    if queue is None or spatial_prefetcher._tile_cacher is None:
        return []
    return queue.textures()


def _start_ring_prefetch(texture, level):
    row, col, maptype, zoom = texture[:4]
    return spatial_prefetcher._prefetch_tile(
        row, col, zoom, maptype, first_mip=level, source="start",
        imminent=True, due_s=start_focus.RING_DUE_S.get(level),
    )


def _load_ahead_aircraft():
    camera = current_camera()
    return None if camera is None else (camera[0], camera[1])


def note_terrain_opened(row, col, maptype, zoom):
    """FUSE hook: X-Plane opened the .ter of a texture."""
    if terrain_load_ahead is not None:
        terrain_load_ahead.note_terrain(row, col, maptype, zoom)


def note_texture_requested(row, col, zoom):
    """FUSE hook: X-Plane opened a texture."""
    if terrain_load_ahead is not None:
        terrain_load_ahead.note_texture_request(row, col, zoom)


def note_texture_wanted(tile_id, row, col, tilename_zoom, width, mip):
    """X-Plane wants level ``mip`` of a texture now: evidence for the paging model.

    ``width`` is the texture's level-0 width in pixels.
    """
    _note_start_focus(row, col, tilename_zoom, width, mip)
    try:
        held_textures.note(tile_id, max(1, int(width) >> int(mip)))
        tile_ledger.note_read(
            prefetch_ledger.ledger_key(row, col, tilename_zoom), mip, time.monotonic()
        )
    except Exception:  # statistics only
        pass
    _note_download_wanted(row, col, tilename_zoom, width, mip)
    camera = current_camera()
    # A level asked for while parked was not asked for at its ring.
    if camera is None or float(camera[4] or 0.0) < prefetch_corridor.MIN_SPEED_MPS:
        return
    try:
        distance, _lat, _lon, size_m = tile_distance_m(
            row, col, tilename_zoom, camera
        )
        get_paging_model().note_read(
            (row, col, tilename_zoom), mip, distance, size_m
        )
    except Exception as exc:  # statistics only
        log.debug(f"Paging sample for {tile_id} failed: {exc}")


def _expected_dds_size(width, height):
    """Size of a DDS of ``width`` x ``height`` in the configured format."""
    block = 16 if str(CFG.pydds.format).upper() in ("BC3", "DXT5") else 8
    size = 128
    w, h = int(width), int(height)
    while w >= 1 and h >= 1:
        size += max(1, (w * h) >> 4) * block
        w >>= 1
        h >>= 1
    return size


def _tile_dimensions(tilename_zoom, max_zoom, width=16, height=16):
    """Pixel size of a tile's DDS, as ``Tile.__init__`` derives it."""
    diff = int(tilename_zoom) - int(max_zoom)
    if diff >= 0:
        cols, rows = width >> diff, height >> diff
    else:
        cols, rows = width << (-diff), height << (-diff)
    return max(1, cols) * 256, max(1, rows) * 256


def open_disk_texture(tile_cacher, row, col, map_type, zoom):
    """A :class:`disk_texture.DiskTexture` for this texture, or None.

    Only when the DDS cache holds its finished, exact DDS at the tile's
    current target zoom ([pydds] serve_from_disk). A texture X-Plane already
    has open as a live tile stays live, so one texture is never served two
    ways at once.
    """
    cache = dynamic_dds_cache
    if cache is None or not getattr(cache, "serve_from_disk", False):
        return None
    if is_shutdown_requested():
        return None
    try:
        maptype = tile_cacher._resolve_maptype(row, col, map_type, zoom)
        tile_id = f"{row}_{col}_{maptype}_{zoom}"
        with tile_cacher.tc_lock:
            live = tile_cacher.tiles.get(tile_id)
            if live is not None and live.refs > 0:
                bump("dds_direct_skip_live_tile")
                return None
        max_zoom = tile_cacher._get_target_zoom_level(zoom, row=row, col=col)
        width, height = _tile_dimensions(zoom, max_zoom)
        entry = cache.open_direct(
            row, col, maptype, zoom, max_zoom,
            _expected_dds_size(width, height),
            any_level=_partial_direct_reads(),
        )
        if entry is None:
            return None
        if entry["width"] != width or entry["height"] != height:
            cache.unpin(entry["key"])
            return None
        partial = bool(entry.get("finest_level"))
        # A partial entry opened on the loading screen (no aircraft position),
        # counted apart: most textures are read there.
        loading = partial and current_camera() is None
        no_imagery = bool(entry.get("no_imagery_chunks"))

        dxt_format = CFG.pydds.format
        block_bytes = colour_table.block_bytes(dxt_format)

        def recolour(data, offset):
            try:
                table = season_colour_table(row, col, zoom)
            except Exception as exc:
                log.debug(f"Season lookup for {tile_id} failed: {exc}")
                return data
            if table is None:
                return data
            return colour_table.apply(data, offset, block_bytes, table)

        def note_wanted(mip, _level_width):
            note_texture_wanted(tile_id, row, col, zoom, width, mip)

        def metric(name, *args, **kwargs):
            if name == "dds_direct_partial_fallbacks" and loading:
                bump("dds_direct_loading_fallbacks")
            bump(name, *args, **kwargs)

        texture = disk_texture.DiskTexture(
            entry,
            unpin=cache.unpin,
            invalidate=cache.invalidate,
            recolour=recolour,
            note_wanted=note_wanted,
            metric=metric,
        )
        def colour_table_now():
            # The same lookup recolour() makes on every read.
            return season_colour_table(row, col, zoom)

        texture.colour_table_now = colour_table_now
        texture.colour_block_bytes = block_bytes
    except disk_texture.DiskTextureFailed as exc:
        log.debug(f"Direct read unavailable for {row}_{col}_{zoom}: {exc}")
        return None
    except Exception as exc:
        log.debug(f"Direct read open failed for {row}_{col}_{zoom}: {exc}")
        return None
    bump("dds_direct_opens")
    if no_imagery:
        # Holes where the provider has no imagery, filled from a lower zoom.
        bump("dds_direct_no_imagery_opens")
    if partial:
        bump("dds_direct_partial_opens")
        if loading:
            bump("dds_direct_loading_opens")
    return texture


def _partial_direct_reads():
    """Whether a partial entry is served from whatever levels it holds.

    On the loading screen and in flight alike. A read of a finer level than
    the entry holds moves that open to a live tile, which then costs what
    the open would have cost without direct reads (ready share plan, K3).

    In flight the paging model used to name the level an entry must start
    at, one finer while partial opens fell back often. On the warm replays
    of the reference flight (2026-12-04) that refused 1,292 of the 1,339
    opens in flight that went to a live tile, though the entry held the
    level X-Plane then read; the live tile builds only that level, so the
    entry never grew finer and the same opens were refused in every pass.
    Partial opens fell back 4 times in 58,522 (ready share plan, K4).
    """
    return bool(streaming_options.flag("partial_direct_reads"))


def _start_terrain_load_ahead():
    global terrain_load_ahead
    if not streaming_options.flag("ter_load_ahead") or not spatial_prefetcher.enabled:
        return
    if terrain_load_ahead is None:
        terrain_load_ahead = load_ahead.LoadAhead(
            load_ahead_warm, aircraft=_load_ahead_aircraft
        )
    terrain_load_ahead.start()


def _stop_terrain_load_ahead():
    global terrain_load_ahead
    if terrain_load_ahead is not None:
        terrain_load_ahead.stop()
        terrain_load_ahead = None


def stop_prefetcher():
    """Stop the spatial prefetcher."""
    global prefetch_coordinator
    _stop_terrain_load_ahead()
    spatial_prefetcher.stop()
    tile_ledger.clear()
    spatial_prefetcher.set_coordinator(None)
    if prefetch_coordinator is not None:
        prefetch_coordinator.stop()
        prefetch_coordinator = None


# ============================================================================
# PREDICTIVE DDS GENERATION
# ============================================================================
# Pre-builds DDS textures in the background after tiles are prefetched.
# This eliminates the decode+compress stutter when X-Plane reads new tiles.
#
# Components:
# 1. TileCompletionTracker - Monitors chunk downloads, detects when all ready
# 2. DynamicDDSCache - Stores pre-built DDS for instant serving
# 3. BackgroundDDSBuilder - Builds DDS from completed tiles in background
# ============================================================================

class _TrackedTile:
    """Internal tracking state for a tile being prefetched."""
    __slots__ = ('tile', 'zoom', 'expected_chunks', 'completed_chunks',
                 'start_time', 'completed_chunk_ids', 'build_triggered')

    def __init__(self, tile, zoom: int, expected_chunks: int):
        self.tile = tile
        self.zoom = zoom
        self.expected_chunks = expected_chunks
        self.completed_chunks = 0
        self.start_time = time.monotonic()
        self.completed_chunk_ids = set()  # Track which chunks reported complete
        self.build_triggered = False  # True once threshold build was fired


class TileCompletionTracker:
    """
    Tracks chunk downloads and notifies when all chunks for a tile are ready.
    
    Thread-safe: chunks complete on ChunkGetter threads, notifications are
    processed to avoid blocking download threads.
    
    Memory-bounded: Only tracks tiles that are actively being prefetched.
    Tiles are removed from tracking once build is triggered or on timeout.
    """
    
    def __init__(self, on_tile_complete=None):
        """
        Args:
            on_tile_complete: Callback when chunks are ready.
                             Called with (tile_id, tile, partial, healing).
                             partial=True means threshold reached but not 100%.
                             healing=True means remaining chunks arrived after partial build.
                             If None, no callback is made.
        """
        self._lock = threading.Lock()
        self._tracked_tiles: Dict[str, _TrackedTile] = {}
        self._on_tile_complete = on_tile_complete
        self._max_tracked = 400  # Limit memory usage
        self._timeout_sec = 600  # Stop tracking after 10 minutes
        self._last_cleanup = time.monotonic()
        self._cleanup_interval = 60  # Cleanup every 60 seconds
        # Build threshold: trigger DDS build when this fraction of chunks is ready.
        # build_from_jpegs handles None entries for missing chunks; healing fills gaps later.
        self._build_threshold = 1.0  # Always require all chunks for quality
    
    def start_tracking(self, tile, zoom: int, submitted_count: int = 0) -> None:
        """
        Begin tracking a tile's native mipmap-0 chunk resolution.

        Called by SpatialPrefetcher when it starts prefetching a tile.
        If tile is already being tracked, this is a no-op.

        Args:
            tile: Tile object to track
            zoom: Max zoom level for this tile (tile.max_zoom)
            submitted_count: Deprecated compatibility argument. Completion is
                             now based on all native mipmap-0 chunks resolving,
                             not on a submitted subset.
        """
        if tile is None:
            return

        tile_id = tile.id
        tile_to_callback = None

        required_chunks = list(tile.chunks.get(tile.max_zoom, []))
        if not required_chunks:
            return

        with self._lock:
            # Already tracking this tile
            if tile_id in self._tracked_tiles:
                return

            total_expected = len(required_chunks)
            if total_expected == 0:
                return  # Nothing to track

            completed_ids = {
                chunk.chunk_id
                for chunk in required_chunks
                if chunk.ready.is_set()
            }

            if len(completed_ids) >= total_expected:
                tile_to_callback = tile
            else:
                # Enforce max tracked limit (evict oldest if needed)
                if len(self._tracked_tiles) >= self._max_tracked:
                    self._evict_oldest_unlocked()

                tracked = _TrackedTile(tile, zoom, total_expected)
                tracked.completed_chunk_ids = completed_ids
                tracked.completed_chunks = len(completed_ids)
                self._tracked_tiles[tile_id] = tracked
                log.debug(f"TileCompletionTracker: Started tracking {tile_id} "
                         f"(expecting {total_expected} native chunks, "
                         f"{len(completed_ids)} already ready)")

            # Periodic cleanup of stale entries
            self._maybe_cleanup_unlocked()

        if tile_to_callback is not None and self._on_tile_complete is not None:
            try:
                self._on_tile_complete(tile_id, tile_to_callback,
                                       partial=False,
                                       healing=False)
            except Exception as e:
                log.warning(f"TileCompletionTracker: Callback error for {tile_id}: {e}")
    
    def notify_chunk_ready(self, tile_id: str, chunk) -> None:
        """
        Called when a chunk download completes.
        
        Thread-safe: may be called from any ChunkGetter thread.
        Non-blocking: uses fire-and-forget pattern.
        
        Args:
            tile_id: ID of the parent tile
            chunk: The chunk that just completed
        """
        if not tile_id:
            return
        
        tile_to_callback = None
        callback_partial = False
        callback_healing = False

        with self._lock:
            tracked = self._tracked_tiles.get(tile_id)
            if tracked is None:
                # Not tracking this tile (not prefetched, or already completed)
                return

            # Avoid double-counting the same chunk
            chunk_key = chunk.chunk_id if chunk else None
            if chunk is None:
                return
            if chunk_key and chunk_key in tracked.completed_chunk_ids:
                return

            if chunk_key:
                tracked.completed_chunk_ids.add(chunk_key)
            tracked.completed_chunks += 1

            log.debug(f"TileCompletionTracker: {tile_id} chunk complete "
                     f"({tracked.completed_chunks}/{tracked.expected_chunks})")

            # Threshold-based triggering: fire early build at _build_threshold,
            # then fire healing when remaining chunks arrive.
            ratio = tracked.completed_chunks / tracked.expected_chunks if tracked.expected_chunks > 0 else 0
            if tracked.completed_chunks >= tracked.expected_chunks:
                # 100% complete
                tile_to_callback = tracked.tile
                del self._tracked_tiles[tile_id]
                if tracked.build_triggered:
                    # Already built at threshold — remaining chunks trigger healing
                    callback_healing = True
                    log.debug(f"TileCompletionTracker: {tile_id} COMPLETE - healing pass")
                else:
                    log.debug(f"TileCompletionTracker: {tile_id} COMPLETE - all chunks ready")
            elif ratio >= self._build_threshold and not tracked.build_triggered:
                # Threshold reached — trigger early build
                tracked.build_triggered = True
                tile_to_callback = tracked.tile
                callback_partial = True
                log.debug(f"TileCompletionTracker: {tile_id} THRESHOLD ({ratio:.0%}) - early build")
                # Keep tracking for healing when remaining chunks arrive

        # Call callback OUTSIDE the lock to avoid deadlocks
        if tile_to_callback is not None and self._on_tile_complete is not None:
            try:
                self._on_tile_complete(tile_id, tile_to_callback,
                                       partial=callback_partial,
                                       healing=callback_healing)
            except Exception as e:
                log.warning(f"TileCompletionTracker: Callback error for {tile_id}: {e}")
    
    def stop_tracking(self, tile_id: str) -> None:
        """Stop tracking a tile (e.g., tile was evicted from cache)."""
        with self._lock:
            self._tracked_tiles.pop(tile_id, None)
    
    def _evict_oldest_unlocked(self) -> None:
        """Evict the oldest tracked tile. Must hold _lock."""
        if not self._tracked_tiles:
            return
        
        oldest_id = None
        oldest_time = float('inf')
        
        for tid, tracked in self._tracked_tiles.items():
            if tracked.start_time < oldest_time:
                oldest_time = tracked.start_time
                oldest_id = tid
        
        if oldest_id:
            del self._tracked_tiles[oldest_id]
            log.debug(f"TileCompletionTracker: Evicted oldest tile {oldest_id}")
    
    def _maybe_cleanup_unlocked(self) -> None:
        """Cleanup stale entries if enough time has passed. Must hold _lock."""
        now = time.monotonic()
        if now - self._last_cleanup < self._cleanup_interval:
            return
        
        self._last_cleanup = now
        cutoff = now - self._timeout_sec
        
        stale = [tid for tid, tracked in self._tracked_tiles.items()
                 if tracked.start_time < cutoff]
        
        for tid in stale:
            del self._tracked_tiles[tid]
            log.debug(f"TileCompletionTracker: Cleaned up stale tile {tid}")
    
    @property
    def tracked_count(self) -> int:
        """Number of tiles currently being tracked."""
        with self._lock:
            return len(self._tracked_tiles)



class _DDSBuildState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_LIVE_CLEAR = "waiting_for_live_clear"
    WAITING_FOR_MEMORY = "waiting_for_memory"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class _DDSBuildRequest:
    tile: object
    priority: tuple
    estimated_bytes: int
    exact_target: bool = False
    callbacks: list = field(default_factory=list)
    active: bool = False
    state: _DDSBuildState = _DDSBuildState.QUEUED
    waiting_since: float = 0.0
    resumed_at: float = 0.0


class BackgroundDDSBuilder:
    
    # Maximum queue depth (prevents unbounded memory growth)
    MAX_QUEUE_SIZE = 500
    
    def __init__(self, dds_cache,
                 build_interval_sec: float = 0.5,
                 max_workers: int = 2):
        """
        Args:
            dds_cache: DynamicDDSCache instance for persistent DDS storage
            build_interval_sec: Minimum time between submissions (rate limiting)
            max_workers: Number of parallel build workers
        """
        self._queue = IndexedPriorityQueue(
            maxsize=self.MAX_QUEUE_SIZE,
            key=lambda request: request.tile.id,
            priority=lambda request: request.priority,
            on_compact=lambda count: bump(
                "background_dds_heap_compactions"
            ),
        )
        self._dds_cache = dds_cache
        self._build_interval = build_interval_sec
        self._max_workers = max_workers
        try:
            configured_mb = int(
                getattr(
                    CFG.autoortho,
                    "predictive_dds_memory_mb",
                    512,
                )
            )
        except (TypeError, ValueError):
            configured_mb = 512
        configured_mb = max(
            64, configured_mb // _active_mount_worker_count()
        )
        self._byte_budget = configured_mb * 1024 * 1024
        self._queued_bytes = 0
        self._active_bytes = 0
        self._requests = {}
        self._waiting_live = OrderedDict()
        self._waiting_memory = OrderedDict()
        
        # Worker pool for parallel builds
        self._executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._coordinator_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        
        # Event to wake coordinator when work is available or a slot frees up
        self._work_event = threading.Event()

        # Stats (thread-safe via atomic operations)
        self._builds_completed = 0
        self._builds_failed = 0
        self._active_builds = 0
        self._active_lock = threading.Lock()
    
    # The pool is created at this ceiling; _max_workers (live) gates how many
    # builds the coordinator dispatches.
    MAX_WORKERS_CEILING = 16

    def set_max_workers(self, workers: int) -> None:
        self._max_workers = max(1, min(self.MAX_WORKERS_CEILING, int(workers)))
        self._work_event.set()

    def set_build_interval(self, seconds: float) -> None:
        self._build_interval = max(0.05, min(2.0, float(seconds)))
        self._work_event.set()

    def set_byte_budget_mb(self, megabytes: int) -> None:
        per_worker = max(64, int(megabytes) // _active_mount_worker_count())
        self._byte_budget = per_worker * 1024 * 1024
        self._work_event.set()

    def start(self) -> None:
        """Start the background builder."""
        if self._coordinator_thread is not None and self._coordinator_thread.is_alive():
            return
        live_pressure_controller.add_listener(self._on_pressure_change)
        
        self._stop_event.clear()
        
        # Create worker pool
        # Threads start on demand, up to the ceiling; see set_max_workers.
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(self.MAX_WORKERS_CEILING, self._max_workers),
            thread_name_prefix="BackgroundDDS"
        )
        
        # Start coordinator thread
        self._coordinator_thread = threading.Thread(
            target=self._coordinator_loop,
            name="BackgroundDDSCoordinator",
            daemon=True
        )
        self._coordinator_thread.start()
        log.info(f"BackgroundDDSBuilder started "
                f"(workers={self._max_workers}, interval={self._build_interval*1000:.0f}ms)")
    
    def stop(self) -> None:
        """Stop the background builder gracefully."""
        self._stop_event.set()
        self._work_event.set()  # Wake coordinator so it sees stop_event

        pending = self._queue.drain()
        with self._active_lock:
            pending.extend(self._waiting_live.values())
            pending.extend(self._waiting_memory.values())
            self._waiting_live.clear()
            self._waiting_memory.clear()
            for request in pending:
                request.state = _DDSBuildState.CANCELLED
                self._queued_bytes = max(
                    0, self._queued_bytes - request.estimated_bytes
                )
                self._requests.pop(request.tile.id, None)
        for request in pending:
            self._notify_build_callbacks(request, False)
        live_pressure_controller.notify_state_change()
        live_pressure_controller.remove_listener(self._on_pressure_change)

        # Stop coordinator
        if self._coordinator_thread is not None:
            self._coordinator_thread.join(timeout=2.0)
            self._coordinator_thread = None

        # Shutdown executor — don't wait for in-flight builds since they are
        # speculative background work.  cancel_futures=True prevents queued
        # futures from starting; wait=False avoids blocking on builds that
        # may be stuck on network I/O or holding the native build semaphore.
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        
        log.info(f"BackgroundDDSBuilder stopped "
                f"(built={self._builds_completed}, failed={self._builds_failed})")
    
    @staticmethod
    def _priority_tuple(priority):
        return priority if isinstance(priority, tuple) else (priority,)

    @staticmethod
    def _estimate_working_set(tile):
        grid = tile.chunks.get(tile.max_zoom)
        chunk_count = getattr(grid, "logical_length", 0)
        if not chunk_count:
            chunk_count = len(grid or ())
        return max(32 * 1024 * 1024, int(chunk_count) * 256 * 1024)

    @staticmethod
    def _target_is_exact(tile):
        if BackgroundDDSBuilder._has_complete_persisted_mm0(tile):
            return True
        grid = tile.chunks.get(tile.max_zoom)
        if grid is None:
            return False
        chunks = (
            grid.materialized()
            if hasattr(grid, "materialized")
            else tuple(grid)
        )
        logical_length = getattr(grid, "logical_length", len(chunks))
        return (
            len(chunks) == logical_length
            and bool(chunks)
            and all(
                chunk.ready.is_set() and bool(chunk.data)
                for chunk in chunks
            )
        )

    @staticmethod
    def _has_complete_persisted_mm0(tile):
        rows = set(getattr(tile, "_persisted_exact_rows", ()) or ())
        expected = max(0, int(getattr(tile, "chunks_per_col", 0)))
        dds = getattr(tile, "dds", None)
        return bool(
            expected
            and len(rows) == expected
            and dds is not None
            and dds.mipmap_list
            and dds.mipmap_list[0].retrieved
        )

    def submit(
        self,
        tile,
        priority: float = PRIORITY_BACKGROUND_DDS,
        completion_callback=None,
        exact_target: bool = False,
    ) -> bool:
        """
        Submit a tile for background DDS building.
        
        Args:
            tile: Tile with all chunks downloaded
            priority: Queue priority (lower runs first; values here are
                background priority and yield to live builds)
            
        Returns:
            True if queued, False if queue is full or tile already cached
        """
        if tile is None:
            return False

        if not exact_target and not self._target_is_exact(tile):
            bump("degraded_dds_builds_rejected")
            return False
        
        # Skip if already in DDS cache (allow through if healing needed)
        if self._dds_cache is not None and self._dds_cache.contains(tile.id, tile.max_zoom, tile):
            if not getattr(tile, '_dds_needs_healing', False):
                log.debug(f"BackgroundDDSBuilder: Skipping {tile.id} - already cached")
                if completion_callback is not None:
                    completion_callback(True)
                    return True
                return False
            log.debug(f"BackgroundDDSBuilder: healing tile {tile.id} passed through")
        
        normalized_priority = self._priority_tuple(priority)
        estimated_bytes = self._estimate_working_set(tile)
        with self._active_lock:
            existing = self._requests.get(tile.id)
            if existing is not None:
                if completion_callback is not None:
                    existing.callbacks.append(completion_callback)
                if normalized_priority < existing.priority:
                    existing.priority = normalized_priority
                    if not existing.active:
                        self._queue.reprioritize(
                            tile.id,
                            normalized_priority,
                        )
                return True
            memory_wait = (
                self._queued_bytes
                + self._active_bytes
                + estimated_bytes
                > self._byte_budget
                and (self._queued_bytes + self._active_bytes) > 0
            )
            if len(self._requests) >= self.MAX_QUEUE_SIZE:
                bump("background_dds_queue_full")
                return False
            request = _DDSBuildRequest(
                tile=tile,
                priority=normalized_priority,
                estimated_bytes=estimated_bytes,
                exact_target=bool(exact_target),
                callbacks=(
                    [completion_callback]
                    if completion_callback is not None
                    else []
                ),
            )
            self._requests[tile.id] = request
            if memory_wait:
                request.state = _DDSBuildState.WAITING_FOR_MEMORY
                request.waiting_since = time.monotonic()
                self._waiting_memory[tile.id] = request
                bump("background_build_waiting_memory")
                profile_gauge(
                    "background_build_waiting_count",
                    len(self._waiting_live) + len(self._waiting_memory),
                )
                return True
            self._queued_bytes += estimated_bytes
        try:
            self._queue.put_nowait(
                request,
                item_key=tile.id,
                item_priority=normalized_priority,
            )
            self._work_event.set()  # Wake coordinator immediately
            log.debug(f"BackgroundDDSBuilder: Queued {tile.id} "
                     f"(queue size: {self._queue.qsize()})")
            return True
        except Full:
            with self._active_lock:
                self._requests.pop(tile.id, None)
                self._queued_bytes = max(
                    0, self._queued_bytes - estimated_bytes
                )
            log.debug(f"BackgroundDDSBuilder: Queue full, skipping {tile.id}")
            return False

    def reprioritize(self, tile, priority) -> bool:
        with self._active_lock:
            request = self._requests.get(tile.id)
            if request is None or request.active:
                return False
            request.priority = self._priority_tuple(priority)
            if request.state in {
                _DDSBuildState.WAITING_FOR_LIVE_CLEAR,
                _DDSBuildState.WAITING_FOR_MEMORY,
            }:
                return True
            return self._queue.reprioritize(
                tile.id, request.priority
            )

    def _on_pressure_change(self, *args, **kwargs):
        self._work_event.set()

    def _resume_waiting_requests(self):
        with self._active_lock:
            has_live_waiters = bool(self._waiting_live)
        if has_live_waiters:
            if not live_pressure_controller.wait_until_clear(
                self._stop_event,
                kind="build",
            ):
                return
        now = time.monotonic()
        resumable = []
        failed = []
        with self._active_lock:
            for tile_id, request in tuple(self._waiting_live.items()):
                if (
                    getattr(request.tile, "_closed", False)
                    or self._stop_event.is_set()
                ):
                    self._waiting_live.pop(tile_id, None)
                    self._requests.pop(tile_id, None)
                    request.state = _DDSBuildState.CANCELLED
                    failed.append(request)
                    bump("background_build_stale_while_waiting")
                    continue
                if now - request.waiting_since < 0.25:
                    continue
                self._waiting_live.pop(tile_id, None)
                request.state = _DDSBuildState.WAITING_FOR_MEMORY
                self._waiting_memory[tile_id] = request

            for tile_id, request in tuple(self._waiting_memory.items()):
                if (
                    getattr(request.tile, "_closed", False)
                    or self._stop_event.is_set()
                ):
                    self._waiting_memory.pop(tile_id, None)
                    self._requests.pop(tile_id, None)
                    request.state = _DDSBuildState.CANCELLED
                    failed.append(request)
                    continue
                if (
                    self._queued_bytes
                    + self._active_bytes
                    + request.estimated_bytes
                    > self._byte_budget
                    and (self._queued_bytes + self._active_bytes) > 0
                ):
                    continue
                self._waiting_memory.pop(tile_id, None)
                self._queued_bytes += request.estimated_bytes
                request.state = _DDSBuildState.QUEUED
                request.resumed_at = now
                resumable.append(request)
            profile_gauge(
                "background_build_waiting_count",
                len(self._waiting_live) + len(self._waiting_memory),
            )
        for request in failed:
            self._notify_build_callbacks(request, False)
        for request in resumable:
            try:
                self._queue.put_nowait(
                    request,
                    item_key=request.tile.id,
                    item_priority=request.priority,
                )
                bump("background_build_resumed")
                if request.waiting_since:
                    bump(
                        "background_build_wait_duration_ms",
                        int((now - request.waiting_since) * 1000),
                    )
            except Full:
                with self._active_lock:
                    self._queued_bytes = max(
                        0, self._queued_bytes - request.estimated_bytes
                    )
                    request.state = _DDSBuildState.WAITING_FOR_MEMORY
                    self._waiting_memory[request.tile.id] = request
    
    def _coordinator_loop(self) -> None:
        """
        Event-driven coordinator loop - dispatches tiles to worker pool.

        Wakes immediately when:
        - A tile is submitted to the queue (submit() signals _work_event)
        - A worker finishes and frees a slot (_build_tile_wrapper signals _work_event)

        Fills ALL available worker slots each cycle instead of rate-limiting
        to half the workers, maximizing CPU utilization for background builds.
        """
        while not self._stop_event.is_set() and not is_shutdown_requested():
            # Wait for work signal or timeout as fallback
            self._work_event.wait(timeout=self._build_interval)
            self._work_event.clear()

            if self._stop_event.is_set() or is_shutdown_requested():
                break
            # Very low free RAM: hold queued builds until it recovers.
            if ram_brake.engaged:
                continue
            self._resume_waiting_requests()

            # Fill all available worker slots
            with self._active_lock:
                available = self._max_workers - self._active_builds
            if available <= 0:
                continue

            batch_submitted = 0
            while batch_submitted < available:
                try:
                    item = self._queue.get_nowait()
                except Empty:
                    break  # Queue exhausted

                request = item
                self._queue.task_done()
                tile = request.tile

                # Drop evicted tiles early to avoid holding
                # references longer than necessary
                if getattr(tile, '_closed', False):
                    bump('prebuilt_dds_skip_closed')
                    with self._active_lock:
                        self._queued_bytes = max(
                            0,
                            self._queued_bytes - request.estimated_bytes,
                        )
                        self._requests.pop(tile.id, None)
                    self._notify_build_callbacks(request, False)
                    continue

                if self._executor is not None:
                    with self._active_lock:
                        request.active = True
                        request.state = _DDSBuildState.RUNNING
                        self._queued_bytes = max(
                            0,
                            self._queued_bytes - request.estimated_bytes,
                        )
                        self._active_bytes += request.estimated_bytes
                        self._active_builds += 1
                    self._executor.submit(
                        self._build_tile_wrapper, request
                    )
                    batch_submitted += 1
    
    def _build_tile_wrapper(self, request) -> None:
        """Wrapper for _build_tile_dds that handles exceptions and stats."""
        tile = request.tile
        deferred = False
        success = False
        try:
            if is_shutdown_requested():
                bump('prebuilt_dds_skip_shutdown')
                return

            # Skip if tile was evicted while queued/waiting
            if getattr(tile, '_closed', False):
                log.debug(
                    "BackgroundDDSBuilder: Skipping closed tile "
                    f"{tile.id}"
                )
                bump('prebuilt_dds_skip_closed')
                return
            _defer_background_build_if_live(tile)
            if request.exact_target:
                if self._has_complete_persisted_mm0(tile):
                    bump("predictive_dds_exact_rows_complete")
                    success = True
                    return
                tile._get_chunk_grid(tile.max_zoom).ensure_all()
                if not self._target_is_exact(tile):
                    bump("degraded_dds_builds_rejected")
                    return
            self._build_tile_dds(tile)
            success = bool(
                not getattr(tile, "_dds_needs_healing", False)
                and not getattr(tile, "_dds_missing_indices", ())
                and not getattr(tile, "_dds_fallback_indices", ())
                and (
                    getattr(tile, "_dds_persisted", False)
                    or getattr(tile, "_dds_persistence_accepted", False)
                    or (
                        self._dds_cache is not None
                        and self._dds_cache.contains(
                            tile.id, tile.max_zoom, tile
                        )
                    )
                )
            )
        except _BackgroundBuildDeferred:
            bump('background_build_deferred_live')
            deferred = True
        except Exception:
            log.exception(
                "BackgroundDDSBuilder failed for %s",
                getattr(tile, "id", tile),
            )
        finally:
            with self._active_lock:
                request.active = False
                self._active_bytes = max(
                    0, self._active_bytes - request.estimated_bytes
                )
                self._active_builds -= 1
                if not deferred:
                    self._requests.pop(tile.id, None)
                    request.state = (
                        _DDSBuildState.COMPLETE
                        if success
                        else _DDSBuildState.FAILED
                    )
            if deferred and not self._stop_event.is_set():
                with self._active_lock:
                    request.state = _DDSBuildState.WAITING_FOR_LIVE_CLEAR
                    request.waiting_since = time.monotonic()
                    self._waiting_live[tile.id] = request
                    profile_gauge(
                        "background_build_waiting_count",
                        len(self._waiting_live) + len(self._waiting_memory),
                    )
                bump("background_build_pressure_transitions")
            elif deferred:
                with self._active_lock:
                    self._requests.pop(tile.id, None)
                    request.state = _DDSBuildState.CANCELLED
                deferred = False
            if success:
                tile._predictive_complete_at = time.monotonic()
            if not deferred:
                self._notify_build_callbacks(request, success)
            self._work_event.set()  # Signal coordinator a slot freed up

    @staticmethod
    def _notify_build_callbacks(request, success):
        callbacks, request.callbacks = request.callbacks, []
        for callback in callbacks:
            try:
                callback(bool(success))
            except Exception:
                log.exception("Background DDS completion callback failed")

    @staticmethod
    def _manifest_rows_for_dds(tile, dds_bytes, sources):
        generation = tile._mm0_rows.next_generation()
        results = tile._make_mm0_results_from_dds(
            dds_bytes,
            sources,
            generation=generation,
        )
        return {
            result.manifest.row_index: result.manifest
            for result in results
        }

    @classmethod
    def _manifest_rows_for_file(cls, tile, path, sources):
        with open(path, "rb") as dds_file:
            dds_bytes = dds_file.read()
        return cls._manifest_rows_for_dds(tile, dds_bytes, sources)
    
    def _try_streaming_prefetch_build(self, tile, tile_id: str, build_start: float) -> bool:
        """
        Build DDS for prefetch using streaming builder with fallback support.
        
        Key difference from live: NO TIME BUDGET.
        Takes as long as needed to apply all fallbacks for quality.
        
        Args:
            tile: Tile to build
            tile_id: Tile ID string
            build_start: Monotonic time when build started
        
        Returns:
            True if build succeeded, False to fall back to other methods
        """
        # Handle imports for both frozen (PyInstaller) and direct Python execution
        try:
            from autoortho.aopipeline.AoDDS import get_default_builder_pool
            from autoortho.aopipeline.fallback_resolver import FallbackResolver
        except ImportError:
            try:
                from aopipeline.AoDDS import get_default_builder_pool
                from aopipeline.fallback_resolver import FallbackResolver
            except ImportError as e:
                log.debug(f"BackgroundDDSBuilder: Streaming builder imports failed: {e}")
                return False
        
        builder_pool = get_default_builder_pool()
        if builder_pool is None:
            log.debug(f"BackgroundDDSBuilder: Streaming builder pool not available")
            return False
        
        # Get configuration
        dxt_format = CFG.pydds.format.upper()
        if dxt_format in ("DXT1", "BC1"):
            dxt_format = "BC1"
        else:
            dxt_format = "BC3"
        
        missing_color = tuple(CFG.autoortho.missing_color[:3]) if hasattr(CFG.autoortho, 'missing_color') else (66, 77, 55)
        # Get fallback level - prefetch uses same settings as live
        use_fallbacks = getattr(CFG.autoortho, 'predictive_dds_use_fallbacks', True)
        if use_fallbacks:
            fallback_level_str = str(getattr(CFG.autoortho, 'fallback_level', 'cache')).lower()
            if fallback_level_str == 'none':
                fallback_level = 0
            elif fallback_level_str == 'full':
                fallback_level = 2
            else:
                fallback_level = 1
        else:
            fallback_level = 0  # No fallbacks for prefetch if disabled
        
        # Network fallback is handled separately.
        resolver = tile._new_fallback_resolver(fallback_level)
        
        # Acquire streaming builder (blocking OK for background thread)
        config = {
            'chunks_per_side': tile.chunks_per_row,
            'format': dxt_format,
            'missing_color': missing_color
        }
        
        builder = builder_pool.acquire(config=config, timeout=30.0)
        if not builder:
            log.warning(f"BackgroundDDSBuilder: Failed to acquire streaming builder for {tile_id}")
            return False

        # Setup transition tracking
        tile._live_transition_event = threading.Event()
        tile._active_streaming_builder = builder

        # Keep references alive for zero-copy mode (cleared after finalize)
        jpeg_refs_for_nocopy = []

        try:
            _defer_background_build_if_live(tile)

            # Get chunks for max zoom
            chunks = tile.chunks.get(tile.max_zoom, [])
            if not chunks:
                log.debug(f"BackgroundDDSBuilder: No chunks for {tile_id}")
                return False
            
            # Import fallback TimeBudget for use during transition
            # Handle imports for both frozen (PyInstaller) and direct Python execution
            try:
                from autoortho.aopipeline.fallback_resolver import TimeBudget as FBTimeBudget
            except ImportError:
                from aopipeline.fallback_resolver import TimeBudget as FBTimeBudget
            
            # Phase 1: Batch add all ready chunks at once
            ready_chunks = []
            pending_indices = []
            prefetch_mm0_missing = []
            prefetch_mm0_fallback = []
            prefetch_sources = bytearray(
                [int(MipmapSource.MISSING_COLOR)] * len(chunks)
            )
            for i, chunk in enumerate(chunks):
                if chunk.ready.is_set() and chunk.data:
                    ready_chunks.append((i, chunk.data))
                    prefetch_sources[i] = int(
                        MipmapSource.TARGET_PROVIDER
                    )
                else:
                    pending_indices.append(i)
            
            # ZERO-COPY: Batch add chunks using nocopy mode
            # C stores pointers directly, we keep references in jpeg_refs_for_nocopy
            if ready_chunks:
                builder.add_chunks_batch_nocopy(ready_chunks, jpeg_refs_for_nocopy)
            
            # Phase 2: Process remaining chunks with transition handling
            # Key difference from live: NO initial time budget, but may get one on transition
            # The tile budget only advances during X-Plane reads, so this
            # thread also keeps a wall-clock deadline once the tile is live.
            live_wall_deadline = None

            def live_budget_spent(budget):
                nonlocal live_wall_deadline
                if budget is None:
                    return False
                if live_wall_deadline is None:
                    live_wall_deadline = time.monotonic() + budget.remaining
                return (
                    budget.exhausted
                    or time.monotonic() >= live_wall_deadline
                )

            for i in pending_indices:
                chunk = chunks[i]
                _defer_background_build_if_live(tile)
                
                # === TRANSITION CHECK ===
                # If tile became live, use its time budget for remaining work
                time_budget = tile._tile_time_budget if tile._is_live else None
                
                if tile._is_live and live_budget_spent(time_budget):
                    builder.mark_missing(i)
                    prefetch_mm0_missing.append(i)
                    continue
                
                # Wait for chunk - but check for live transition periodically
                while not chunk.ready.is_set():
                    # Short wait to allow transition detection
                    chunk.ready.wait(timeout=0.1)
                    _defer_background_build_if_live(tile)
                    
                    # Check for live transition
                    if tile._is_live:
                        time_budget = tile._tile_time_budget
                        if live_budget_spent(time_budget):
                            break  # Budget exhausted, move on
                
                # Determine fallback budget (None if prefetching, from tile if live)
                fb_budget = None
                if tile._is_live and time_budget and not time_budget.exhausted:
                    remaining = time_budget.remaining
                    if remaining > 0:
                        fb_budget = FBTimeBudget(remaining)
                
                if chunk.data:
                    if not builder.add_chunk(i, chunk.data):
                        # Decode failed - try fallback
                        chunk_col, chunk_row = tile._max_zoom_chunk_coords(i)
                        
                        resolved = resolver.resolve_with_source(
                            chunk_col, chunk_row, tile.max_zoom,
                            target_mipmap=0,
                            time_budget=fb_budget
                        )
                        if resolved is None:
                            fallback_rgba, source_name = None, None
                        else:
                            fallback_rgba, source_name = resolved
                        
                        if fallback_rgba:
                            builder.add_fallback_image(i, fallback_rgba)
                            prefetch_mm0_fallback.append(i)
                            prefetch_sources[i] = int(
                                tile._provenance_from_name(source_name)
                            )
                        else:
                            builder.mark_missing(i)
                            prefetch_mm0_missing.append(i)
                    else:
                        prefetch_sources[i] = int(
                            MipmapSource.TARGET_PROVIDER
                        )
                else:
                    # Chunk failed to download - apply full fallback chain
                    chunk_col, chunk_row = tile._max_zoom_chunk_coords(i)
                    
                    resolved = resolver.resolve_with_source(
                        chunk_col, chunk_row, tile.max_zoom,
                        target_mipmap=0,
                        time_budget=fb_budget
                    )
                    if resolved is None:
                        fallback_rgba, source_name = None, None
                    else:
                        fallback_rgba, source_name = resolved
                    
                    if fallback_rgba:
                        builder.add_fallback_image(i, fallback_rgba)
                        prefetch_mm0_fallback.append(i)
                        prefetch_sources[i] = int(
                            tile._provenance_from_name(source_name)
                        )
                    else:
                        builder.mark_missing(i)
                        prefetch_mm0_missing.append(i)
            
            # Finalize directly to disk via DynamicDDSCache staging path
            if self._dds_cache is not None:
                _defer_background_build_if_live(tile)
                staging_path = self._dds_cache.get_staging_path(tile_id, tile.max_zoom, tile)
                if not staging_path:
                    return False
                with _native_build_context(priority=PRIORITY_PREFETCH) as threads:
                    success, bytes_written = builder.finalize_to_file(
                        staging_path, max_threads=threads
                    )
                
                if success and bytes_written >= 128:
                    tile._mark_painted_chunks_missing(
                        builder,
                        _staged_mm0_reader(tile, staging_path),
                        prefetch_sources,
                        missing_color,
                    )
                    manifests = self._manifest_rows_for_file(
                        tile,
                        staging_path,
                        prefetch_sources,
                    )
                    stored = self._dds_cache.store_from_file(
                        tile_id, tile.max_zoom, staging_path, tile,
                        mm0_manifest=manifests)

                    build_time = (time.monotonic() - build_start) * 1000
                    status = builder.get_status()
                    if not stored:
                        # The texture was built, so no other builder is
                        # tried, but nothing reached the cache: the caller
                        # sees the build as failed.
                        self._note_build_not_stored(tile_id, "Streaming")
                        return True
                    _consume_saved_level_images(tile, None, manifests)
                    self._builds_completed += 1
                    log.debug(f"BackgroundDDSBuilder: Streaming built {tile_id} in {build_time:.0f}ms "
                              f"(decoded={status['chunks_decoded']}, fallback={status['chunks_fallback']}, "
                              f"missing={status['chunks_missing']})")
                    bump('prebuilt_dds_builds_streaming')

                    return True
            
            log.debug(f"BackgroundDDSBuilder: Streaming finalize failed for {tile_id}")
            return False

        except _BackgroundBuildDeferred:
            raise
        except Exception as e:
            log.debug(f"BackgroundDDSBuilder: Streaming build failed for {tile_id}: {e}")
            return False
        
        finally:
            # Clear JPEG refs to release memory held for zero-copy mode
            jpeg_refs_for_nocopy.clear()
            # Clear transition tracking
            tile._active_streaming_builder = None
            tile._live_transition_event = None
            builder.release()

    @staticmethod
    def _note_build_not_stored(tile_id, builder_name) -> None:
        """A background build finished but the DDS cache did not take it."""
        log.debug(
            "BackgroundDDSBuilder: %s build of %s was not stored in the "
            "DDS cache",
            builder_name,
            tile_id,
        )
        bump('prebuilt_dds_store_failed')

    def _build_tile_dds(self, tile) -> None:
        """
        Build DDS for a single tile and store in prebuilt cache.
        
        Builds EACH mipmap from native-resolution chunks to match on-demand
        behavior. This ensures prebuilt tiles are visually identical to tiles
        that X-Plane requests directly.
        
        Uses the tile's existing infrastructure to get the composed image
        for each mipmap level, then compresses each into the DDS.
        
        Lock Contention Avoidance:
        - Attempts non-blocking lock acquisition before starting build
        - If tile is locked (X-Plane is building it), skips to avoid stalling
        - Holds lock for entire build to prevent concurrent builds
        
        Native Pipeline:
        - If native aopipeline is available, uses optimized C code for the
          entire pipeline (cache read, JPEG decode, compose, compress)
        - Falls back to Python implementation if native unavailable or fails
        """
        tile_id = tile.id
        build_start = time.monotonic()
        mipmap_images = []  # Track images for cleanup
        lock_acquired = False
        _defer_background_build_if_live(tile)
        
        # ═══════════════════════════════════════════════════════════════════════
        # TRY STREAMING BUILDER FIRST (if enabled)
        # ═══════════════════════════════════════════════════════════════════════
        # Streaming builder allows:
        # - Incremental chunk processing as they download
        # - Full fallback chain support (disk cache, mipmap scaling)
        # - No time budget for prefetch (takes as long as needed for quality)
        # ═══════════════════════════════════════════════════════════════════════
        if getattr(CFG.autoortho, 'streaming_builder_enabled', True):
            if self._try_streaming_prefetch_build(tile, tile_id, build_start):
                return
            _defer_background_build_if_live(tile)
        
        # ═══════════════════════════════════════════════════════════════════════
        # TRY OPTIMAL HYBRID DDS BUILDING FIRST
        # ═══════════════════════════════════════════════════════════════════════
        # PERFORMANCE INSIGHT (from benchmarks):
        # - Native file I/O is 3x SLOWER than Python for cached files
        # - Native decode+compress is 3.4x FASTER than Python
        # - OPTIMAL: Use chunk.data (already in memory) + native decode
        #
        # Pipeline mode determines which approach to use:
        # - native: C handles file I/O + decode + compress (fastest on Windows)
        # - hybrid: Python I/O + C decode + compress (fastest on macOS/Linux)
        # - python: Pure Python fallback (most compatible)
        # ═══════════════════════════════════════════════════════════════════════
        pipeline_mode = get_pipeline_mode()
        _defer_background_build_if_live(tile)
        
        # Skip native attempts if explicitly in python mode
        if pipeline_mode != PIPELINE_MODE_PYTHON:
            native_dds = _get_native_dds()
            if native_dds is not None:
                # Get tile parameters
                dxt_format = CFG.pydds.format.upper()
                if dxt_format in ("DXT1", "BC1"):
                    dxt_format = "BC1"
                else:
                    dxt_format = "BC3"
                
                missing_color = tuple(CFG.autoortho.missing_color[:3]) if hasattr(CFG.autoortho, 'missing_color') else (66, 77, 55)
                
                # ───────────────────────────────────────────────────────────────────
                # HYBRID MODE: Python reads files, C does decode+compress
                # Best for macOS/Linux due to efficient Python I/O caching
                # ───────────────────────────────────────────────────────────────────
                if pipeline_mode in (
                    PIPELINE_MODE_HYBRID,
                    PIPELINE_MODE_NATIVE,
                ):
                    chunks_for_hybrid = tile.chunks.get(tile.max_zoom, [])
                    hybrid_jpeg_snapshot = tuple(
                        chunk.data if chunk.data else None
                        for chunk in chunks_for_hybrid
                    )
                    if chunk_store.enabled() and any(
                        data is None for data in hybrid_jpeg_snapshot
                    ):
                        # The native file mode below would read chunk files
                        # the store replaced: take what is not in memory from
                        # the store here, one range scan per band.
                        stored = _batch_read_cache_files([
                            chunk.cache_path
                            for chunk, data in zip(
                                chunks_for_hybrid, hybrid_jpeg_snapshot
                            )
                            if data is None
                        ])
                        hybrid_jpeg_snapshot = tuple(
                            data if data is not None
                            else stored.get(chunk.cache_path)
                            for chunk, data in zip(
                                chunks_for_hybrid, hybrid_jpeg_snapshot
                            )
                        )
                    hybrid_sources = bytearray(
                        int(
                            MipmapSource.TARGET_PROVIDER
                            if data is not None
                            else MipmapSource.MISSING_COLOR
                        )
                        for data in hybrid_jpeg_snapshot
                    )
                    hybrid_mm0_missing = [
                        i for i, data in enumerate(hybrid_jpeg_snapshot)
                        if data is None
                    ]
                    if chunks_for_hybrid:
                        # ═══════════════════════════════════════════════════════════════
                        # DIRECT-TO-DISK OPTIMIZATION (Phase 1: ~65ms copy eliminated)
                        # ═══════════════════════════════════════════════════════════════
                        # Build directly to disk file via DynamicDDSCache staging path.
                        # Eliminates Python memory copy entirely.
                        # Flow: JPEG data → C decode → C compress → fwrite to disk
                        #
                        # This saves ~65ms per tile by avoiding:
                        # - Buffer → Python bytes copy
                        # - Python bytes → disk write
                        # ═══════════════════════════════════════════════════════════════
                        if (self._dds_cache is not None and
                            hasattr(native_dds, 'build_from_jpegs_to_file')):
                            try:
                                # Extract JPEG data from chunks
                                jpeg_datas = list(hybrid_jpeg_snapshot)
                                valid_count = sum(
                                    data is not None for data in jpeg_datas
                                )

                                if valid_count > 0:
                                    _defer_background_build_if_live(tile)
                                    staging_path = self._dds_cache.get_staging_path(
                                        tile_id, tile.max_zoom, tile)
                                    if not staging_path:
                                        return
                                    
                                    with _native_build_context(priority=PRIORITY_PREFETCH) as threads:
                                        result = native_dds.build_from_jpegs_to_file(
                                            jpeg_datas,
                                            staging_path,
                                            format=dxt_format,
                                            missing_color=missing_color,
                                            max_threads=threads
                                        )

                                    if result.success and result.bytes_written >= 128:
                                        tile._mark_painted_chunks_missing(
                                            None,
                                            _staged_mm0_reader(tile, staging_path),
                                            hybrid_sources,
                                            missing_color,
                                        )
                                        manifests = self._manifest_rows_for_file(
                                            tile,
                                            staging_path,
                                            hybrid_sources,
                                        )
                                        if not self._dds_cache.store_from_file(
                                            tile_id, tile.max_zoom, staging_path, tile,
                                            mm0_manifest=manifests,
                                        ):
                                            self._note_build_not_stored(
                                                tile_id, "Direct-to-disk"
                                            )
                                            return
                                        _consume_saved_level_images(tile, None, manifests)
                                        build_time = (time.monotonic() - build_start) * 1000
                                        self._builds_completed += 1
                                        log.debug(f"BackgroundDDSBuilder: Direct-to-disk built {tile_id} "
                                                  f"in {build_time:.0f}ms ({result.bytes_written} bytes)")
                                        bump('prebuilt_dds_builds_direct')

                                        return
                                    else:
                                        log.debug(f"BackgroundDDSBuilder: Direct-to-disk failed for "
                                                  f"{tile_id}: {result.error}, trying buffer path")
                            except _BackgroundBuildDeferred:
                                raise
                            except Exception as e:
                                log.debug(f"BackgroundDDSBuilder: Direct-to-disk failed for {tile_id}: "
                                          f"{e}, trying buffer path")

                        # ═══════════════════════════════════════════════════════════════
                        # BUFFER PATH FALLBACK
                        # Used when direct-to-disk unavailable or fails
                        # ═══════════════════════════════════════════════════════════════
                        try:
                            dds_bytes = _build_dds_hybrid(
                                chunks=hybrid_jpeg_snapshot,
                                dxt_format=dxt_format,
                                missing_color=missing_color,
                                buffer_priority=PRIORITY_PREFETCH,
                            )

                            if dds_bytes and len(dds_bytes) >= 128:
                                # Hybrid build succeeded - store in DDS cache
                                if self._dds_cache is not None:
                                    try:
                                        tile._mark_painted_chunks_missing(
                                            None,
                                            _dds_mm0_reader(tile, dds_bytes),
                                            hybrid_sources,
                                            missing_color,
                                        )
                                        manifests = self._manifest_rows_for_dds(
                                            tile,
                                            dds_bytes,
                                            hybrid_sources,
                                        )
                                        if self._dds_cache.store(
                                            tile_id, tile.max_zoom, dds_bytes, tile,
                                            mm0_manifest=manifests):
                                            _consume_saved_level_images(tile, None, manifests)
                                    except Exception:
                                        pass
                                build_time = (time.monotonic() - build_start) * 1000
                                self._builds_completed += 1
                                log.debug(f"BackgroundDDSBuilder: Hybrid built {tile_id} in "
                                          f"{build_time:.0f}ms ({len(dds_bytes)} bytes)")
                                bump('prebuilt_dds_builds_hybrid')

                                return
                            else:
                                log.debug(f"BackgroundDDSBuilder: Hybrid build returned no data "
                                          f"for {tile_id}, trying native file I/O")
                        except Exception as e:
                            log.debug(f"BackgroundDDSBuilder: Hybrid build failed for {tile_id}: "
                                      f"{e}, trying native file I/O")

                if chunk_store.enabled():
                    # The native modes below read chunk files by name; with
                    # the packed store there are none to read (the hybrid
                    # build above took its chunks from the store).
                    bump('prebuilt_dds_native_file_skipped')
                    return

                # ───────────────────────────────────────────────────────────────────
                # NATIVE MODE: C handles file I/O + decode + compress
                # Best for Windows, also serves as fallback for hybrid
                # ───────────────────────────────────────────────────────────────────
                
                # ═══════════════════════════════════════════════════════════════
                # NATIVE DIRECT-TO-DISK OPTIMIZATION (Phase 3)
                # ═══════════════════════════════════════════════════════════════
                # Same optimization as hybrid mode:
                # - C reads cache files + decodes + compresses + writes to disk
                # - Eliminates ~65ms Python copy overhead
                # ═══════════════════════════════════════════════════════════════
                native_coords = tile._native_tile_coords()
                if (self._dds_cache is not None and
                    native_coords is not None and
                    hasattr(native_dds, 'build_tile_to_file')):
                    try:
                        _defer_background_build_if_live(tile)
                        native_sources = tile._cached_chunk_sources()
                        staging_path = self._dds_cache.get_staging_path(
                            tile_id, tile.max_zoom, tile)
                        if not staging_path:
                            return

                        with _native_build_context(
                            threads=_native_cpu_budget(),
                            priority=PRIORITY_PREFETCH,
                        ):
                            result = native_dds.build_tile_to_file(
                                cache_dir=tile.cache_dir,
                                row=native_coords[0],
                                col=native_coords[1],
                                maptype=tile.maptype,
                                zoom=tile.max_zoom,
                                output_path=staging_path,
                                chunks_per_side=tile.chunks_per_row,
                                format=dxt_format,
                                missing_color=missing_color
                            )

                        if result.success and result.bytes_written >= 128:
                            tile._mark_painted_chunks_missing(
                                None,
                                _staged_mm0_reader(tile, staging_path),
                                native_sources,
                                missing_color,
                            )
                            manifests = self._manifest_rows_for_file(
                                tile,
                                staging_path,
                                native_sources,
                            )
                            if not self._dds_cache.store_from_file(
                                tile_id, tile.max_zoom, staging_path, tile,
                                mm0_manifest=manifests,
                            ):
                                self._note_build_not_stored(
                                    tile_id, "Native direct-to-disk"
                                )
                                return
                            _consume_saved_level_images(tile, None, manifests)
                            build_time = (time.monotonic() - build_start) * 1000
                            self._builds_completed += 1
                            log.debug(f"BackgroundDDSBuilder: Native direct-to-disk built {tile_id} "
                                      f"in {build_time:.0f}ms ({result.bytes_written} bytes)")
                            bump('prebuilt_dds_builds_native_direct')

                            return
                        else:
                            log.debug(f"BackgroundDDSBuilder: Native direct-to-disk failed for "
                                      f"{tile_id}: {result.error}, trying buffer path")
                    except _BackgroundBuildDeferred:
                        raise
                    except Exception as e:
                        log.debug(f"BackgroundDDSBuilder: Native direct-to-disk failed for {tile_id}: "
                                  f"{e}, trying buffer path")
                
                # ═══════════════════════════════════════════════════════════════
                # NATIVE BUFFER POOL PATH (with priority queue)
                # ═══════════════════════════════════════════════════════════════
                # Uses unified buffer pool with PRIORITY_PREFETCH (low priority).
                # Prefetch tiles wait in the back of the queue and only get
                # buffers when all live tiles have been served (system is idle).
                # No fallback allocation - always wait for buffer (bank queue).
                # ═══════════════════════════════════════════════════════════════
                pool = _get_dds_buffer_pool()
                native_coords = tile._native_tile_coords()
                if native_coords is None:
                    log.debug(f"BackgroundDDSBuilder: {tile_id} grid is not tile aligned")
                    pool = None
                if pool is None or not hasattr(native_dds, 'build_tile_to_buffer'):
                    log.debug(f"BackgroundDDSBuilder: Buffer pool not available for {tile_id}")
                    bump('prefetch_pool_unavailable')
                    return
                _defer_background_build_if_live(tile)
                
                # BLOCKING ACQUIRE: Wait for buffer (low priority - back of queue)
                # Prefetch tiles yield to live tiles automatically via priority queue
                wait_start = time.monotonic()
                try:
                    buffer, buffer_id = pool.acquire(timeout=60.0, priority=PRIORITY_PREFETCH)
                    wait_time_ms = (time.monotonic() - wait_start) * 1000
                    if wait_time_ms > 10:
                        bump('prefetch_queue_wait_count')
                except TimeoutError:
                    log.debug(f"BackgroundDDSBuilder: Prefetch queue timeout for {tile_id}")
                    bump('prefetch_queue_timeout')
                    return
                
                try:
                    _defer_background_build_if_live(tile)
                    native_sources = tile._cached_chunk_sources()
                    with _native_build_context(
                        threads=_native_cpu_budget(),
                        priority=PRIORITY_PREFETCH,
                    ):
                        result = native_dds.build_tile_to_buffer(
                            buffer,
                            cache_dir=tile.cache_dir,
                            row=native_coords[0],
                            col=native_coords[1],
                            maptype=tile.maptype,
                            zoom=tile.max_zoom,
                            chunks_per_side=tile.chunks_per_row,
                            format=dxt_format,
                            missing_color=missing_color
                        )
                    
                    if result.success and result.bytes_written >= 128:
                        dds_bytes = result.to_bytes()
                        if self._dds_cache is not None:
                            try:
                                tile._mark_painted_chunks_missing(
                                    None,
                                    _dds_mm0_reader(tile, dds_bytes),
                                    native_sources,
                                    missing_color,
                                )
                                manifests = self._manifest_rows_for_dds(
                                    tile,
                                    dds_bytes,
                                    native_sources,
                                )
                                if self._dds_cache.store(
                                    tile_id, tile.max_zoom, dds_bytes, tile,
                                    mm0_manifest=manifests):
                                    _consume_saved_level_images(tile, None, manifests)
                            except Exception:
                                pass
                        build_time = (time.monotonic() - build_start) * 1000
                        self._builds_completed += 1
                        log.debug(f"BackgroundDDSBuilder: Native built {tile_id} "
                                  f"in {build_time:.0f}ms ({len(dds_bytes)} bytes)")
                        bump('prebuilt_dds_builds_native_buffered')
                        
                        return
                    else:
                        log.debug(f"BackgroundDDSBuilder: Native build failed for {tile_id}")
                        bump('prefetch_native_build_failed')
                finally:
                    pool.release(buffer_id)
        
        # ═══════════════════════════════════════════════════════════════════════
        # PYTHON FALLBACK PATH
        # ═══════════════════════════════════════════════════════════════════════
        
        try:
            _defer_background_build_if_live(tile)
            # ═══════════════════════════════════════════════════════════════════
            # LOCK CONTENTION AVOIDANCE
            # ═══════════════════════════════════════════════════════════════════
            # Try to acquire the tile's lock non-blocking. If X-Plane is currently
            # building this tile (holding the lock), we skip rather than stall the
            # background builder thread. The tile will be built by X-Plane anyway.
            #
            # Using non-blocking acquire prevents scenarios where:
            # 1. X-Plane requests tile -> FUSE acquires _tile_locks[key] -> get_mipmap() acquires tile._lock
            # 2. BackgroundDDSBuilder tries to build same tile -> blocks on tile._lock
            # 3. Builder thread stalls for potentially 300+ seconds
            #
            # By skipping locked tiles, we keep the background builder responsive
            # and avoid wasting thread time on tiles that are already being built.
            if hasattr(tile, '_lock'):
                if not tile._lock.acquire(blocking=False):
                    log.debug(f"BackgroundDDSBuilder: {tile_id} - tile is locked (in-use), skipping")
                    bump('prebuilt_dds_skipped_locked')
                    return
                lock_acquired = True
            # ═══════════════════════════════════════════════════════════════════
            
            # Verify tile is still valid
            if tile.dds is None:
                log.debug(f"BackgroundDDSBuilder: {tile_id} - tile.dds is None, skipping")
                return
            
            # Skip if already in cache (race condition check, allow healing tiles)
            if self._dds_cache is not None and self._dds_cache.contains(tile_id, tile.max_zoom, tile):
                if not getattr(tile, '_dds_needs_healing', False):
                    log.debug(f"BackgroundDDSBuilder: {tile_id} - already in cache, skipping")
                    return
            
            # Step 1: Verify chunks are ready for every level to the base
            # We need native chunks at each zoom level for proper mipmap building
            # (the levels coarser than the base are halved from it).
            total_chunks = 0
            total_resolved = 0
            total_with_data = 0
            base = _base_level(tile)
            
            for mipmap in range(base + 1):
                mipmap_zoom = tile.max_zoom - mipmap
                if mipmap_zoom < tile.min_zoom:
                    break
                
                chunks = tile.chunks.get(mipmap_zoom, [])
                if not chunks:
                    # Chunks not created for this mipmap - can't build natively
                    log.debug(f"BackgroundDDSBuilder: {tile_id} - no chunks for mipmap {mipmap} (zoom {mipmap_zoom})")
                    continue
                
                total_chunks += len(chunks)
                resolved = sum(1 for c in chunks if c.ready.is_set())
                with_data = sum(1 for c in chunks if c.ready.is_set() and c.data)
                total_resolved += resolved
                total_with_data += with_data
            
            if total_resolved < total_chunks:
                # Some chunks still downloading - not ready for prebuild yet
                log.debug(f"BackgroundDDSBuilder: {tile_id} - only {total_resolved}/{total_chunks} chunks resolved")
                return
            
            if total_with_data == 0:
                # ALL chunks failed - nothing to build from
                log.debug(f"BackgroundDDSBuilder: {tile_id} - all chunks failed, skipping")
                return
            
            # Determine fallback behavior for prebuilds
            use_fallbacks = getattr(CFG.autoortho, 'predictive_dds_use_fallbacks', True)
            if isinstance(use_fallbacks, str):
                use_fallbacks = use_fallbacks.lower() in ('true', '1', 'yes', 'on')
            
            fallback_override = None if use_fallbacks else 0
            
            failed_count = total_chunks - total_with_data
            if failed_count > 0:
                if use_fallbacks:
                    log.debug(f"BackgroundDDSBuilder: {tile_id} - {failed_count}/{total_chunks} chunks failed, "
                             f"will apply fallbacks")
                else:
                    log.debug(f"BackgroundDDSBuilder: {tile_id} - {failed_count}/{total_chunks} chunks failed, "
                             f"will use missing color (fallbacks disabled)")
            
            # Step 2: Get mipmap 0 image to determine DDS dimensions
            _defer_background_build_if_live(tile)
            composed0 = tile.get_img(
                0,
                startrow=0,
                endrow=None,
                maxwait=30,
                fallback_level_override=fallback_override,
                with_source_manifest=True,
            )
            if isinstance(composed0, ComposedImageResult):
                img0 = composed0.image
                mm0_sources = composed0.source_manifest
            else:
                img0 = composed0
                mm0_sources = bytes(
                    [int(MipmapSource.UNKNOWN)]
                    * (tile.chunks_per_row * tile.chunks_per_col)
                )
            
            if img0 is None:
                log.debug(f"BackgroundDDSBuilder: {tile_id} - mipmap 0 get_img returned None")
                self._builds_failed += 1
                return
            
            mipmap_images.append(img0)
            width, height = img0.size
            
            # Step 3: Create DDS and compress mipmap 0
            use_ispc = CFG.pydds.compressor.upper() == "ISPC"
            dxt_format = CFG.pydds.format
            
            temp_dds = pydds.DDS(width, height, ispc=use_ispc, dxt_format=dxt_format)
            
            # Compress mipmap 0 only (not generating lower mipmaps from it)
            temp_dds.gen_mipmaps(img0, startmipmap=0, maxmipmaps=1)
            
            # Step 4: Build each subsequent mipmap from its native chunks
            # This matches on-demand behavior where X-Plane might request
            # any mipmap first and get native-resolution chunks
            green_levels = []
            for mipmap in range(1, base + 1):
                _defer_background_build_if_live(tile)
                mipmap_zoom = tile.max_zoom - mipmap
                if mipmap_zoom < tile.min_zoom:
                    break
                
                # Get native image for this mipmap level
                level_missing = []
                img = tile.get_img(mipmap, startrow=0, endrow=None, maxwait=30,
                                  fallback_level_override=fallback_override,
                                  missing_out=level_missing)
                
                if img is None:
                    # Fall back to generating remaining mipmaps by downscaling
                    log.debug(f"BackgroundDDSBuilder: {tile_id} - mipmap {mipmap} get_img failed, "
                             f"will generate by downscaling")
                    # Generate remaining mipmaps from what we have
                    temp_dds.gen_mipmaps(img0, startmipmap=mipmap, maxmipmaps=99)
                    break
                
                mipmap_images.append(img)
                if level_missing and level_missing[-1]:
                    green_levels.append(mipmap)

                # Compress this mipmap from its native image; the base
                # level gives every coarser one by halving.
                temp_dds.gen_mipmaps(
                    img, startmipmap=mipmap, maxmipmaps=99 if mipmap == base else 1
                )
            
            # Step 5: Read out the complete DDS as bytes
            _defer_background_build_if_live(tile)
            dds_bytes = temp_dds.read(temp_dds.total_size)
            
            if not dds_bytes or len(dds_bytes) < 128:
                log.debug(f"BackgroundDDSBuilder: {tile_id} - DDS read failed")
                self._builds_failed += 1
                return
            
            # Step 6: Store in DDS cache. Lower mipmaps with missing color
            # would be served in later sessions with no rebuild.
            if green_levels:
                bump("dds_persist_skipped_green_lower_mipmap")
            elif self._dds_cache is not None:
                try:
                    manifests = self._manifest_rows_for_dds(
                        tile,
                        dds_bytes,
                        mm0_sources,
                    )
                    if self._dds_cache.store(
                        tile_id,
                        tile.max_zoom,
                        dds_bytes,
                        tile,
                        mm0_manifest=manifests,
                    ):
                        _consume_saved_level_images(tile, None, manifests)
                except Exception:
                    pass
            
            build_time = (time.monotonic() - build_start) * 1000
            self._builds_completed += 1
            
            log.debug(f"BackgroundDDSBuilder: Built {tile_id} in {build_time:.0f}ms "
                     f"({len(dds_bytes)} bytes, {len(mipmap_images)} native mipmaps)")
            bump('prebuilt_dds_builds')
            
        except _BackgroundBuildDeferred:
            raise
        except Exception as e:
            log.warning(f"BackgroundDDSBuilder: Failed to build {tile_id}: {e}")
            self._builds_failed += 1
        finally:
            # Release tile lock if we acquired it
            # This MUST come before image cleanup to avoid holding the lock
            # longer than necessary
            if lock_acquired:
                try:
                    tile._lock.release()
                except Exception:
                    pass  # Lock may have been released elsewhere (shouldn't happen)
            
            # Clean up all mipmap images
            for img in mipmap_images:
                try:
                    img.close()
                except Exception:
                    pass
    
    @property
    def queue_size(self) -> int:
        """Current number of tiles waiting to be built."""
        with self._active_lock:
            return (
                self._queue.qsize()
                + len(self._waiting_live)
                + len(self._waiting_memory)
            )
    
    @property
    def stats(self) -> dict:
        """Return builder statistics."""
        with self._active_lock:
            queued_bytes = self._queued_bytes
            active_bytes = self._active_bytes
            waiting_live = len(self._waiting_live)
            waiting_memory = len(self._waiting_memory)
        return {
            'queue_size': self._queue.qsize() + waiting_live + waiting_memory,
            'builds_completed': self._builds_completed,
            'builds_failed': self._builds_failed,
            'interval_ms': self._build_interval * 1000,
            'queued_bytes': queued_bytes,
            'active_bytes': active_bytes,
            'byte_budget': self._byte_budget,
            'waiting_live': waiting_live,
            'waiting_memory': waiting_memory,
        }


# Global instances for predictive DDS generation (initialized in start_predictive_dds)
background_dds_builder: Optional[BackgroundDDSBuilder] = None
tile_completion_tracker: Optional[TileCompletionTracker] = None

# Persistent DDS cache (cross-session) and disk budget manager
dynamic_dds_cache = None       # type: ignore[assignment]  # DynamicDDSCache instance
disk_budget_manager = None     # type: ignore[assignment]  # DiskBudgetManager instance
_cache_init_thread = None
_persist_partial_dds: bool = False

# Levels 1 and coarser built ahead of the aircraft into the textures' cache
# files (level_builder.py; prediction plan, P3). None: off.
level_build_queue: Optional[level_builder.LevelBuildQueue] = None
# Native threads of one such build. Live builds go first when both ask.
LEVEL_BUILD_THREADS = 2


def _register_level_job(row, col, zoom, level, due_s, maptype, target_zoom, chunks):
    """Hand a prefetched level to the level builder. ``due_s`` as in
    ``_prefetch_tile``; ``chunks``: those of the level and the coarser ones."""
    queue = level_build_queue
    if queue is None:
        return False
    try:
        now = time.monotonic()
        due_at = now if due_s is None else now + min(
            float(due_s), level_builder.NO_DEADLINE_S
        )
        return queue.register(
            (int(row), int(col), maptype, int(zoom)), level, target_zoom,
            due_at, chunks,
        )
    except Exception as exc:
        log.debug(f"Level job for {row},{col}@ZL{zoom} mm{level} not taken: {exc}")
        return False


def _level_job_arrived(job):
    row, col, _maptype, zoom = job.key
    _ledger_arrived(row, col, zoom, job.level)


def _run_level_job(tile_cacher, job):
    """Build a prefetched level into the texture's cache file.

    The level builder's build function: returns ``level_builder.BUILT`` or
    the reason nothing was built. The tile is held against eviction without
    counting as an open. After a build it stays in memory, as X-Plane often
    opens it soon after, unless memory is tight; it was let go after every
    job before, and 721 tiles just loaded left memory at once on ref1
    (2026-12-09). It stays while the kept tiles' bytes are within their
    budget, a load level before a finer one (``kept_built_tiles``).
    """
    cache = dynamic_dds_cache
    if cache is None or not _persist_partial_dds or is_shutdown_requested():
        return "disabled"
    row, col, maptype, zoom = job.key
    # Asked before a tile is made for it: most of these are already there.
    finest = cache.finest_level(row, col, maptype, zoom, job.target_zoom)
    if finest is not None and finest <= job.level:
        return "in_file"
    tile = tile_cacher._hold_tile_for_build(row, col, maptype, zoom)
    if tile is None:
        return "held"
    built = False
    try:
        if tile.max_zoom != job.target_zoom:
            return "zoom_changed"
        outcome = tile.build_level_in_background(
            job.level, thread_cap=LEVEL_BUILD_THREADS
        )
        if outcome == level_builder.BUILT:
            built = True
            bump(f"level_jobs_built_mm{job.level}")
            _ledger_built(row, col, zoom, job.level)
            _count_consumed_chunks(tile, tile.max_zoom - job.level)
        return outcome
    finally:
        queue = level_build_queue
        tight = getattr(tile_cacher, "memory_tight", None)
        tile_cacher._release_build_hold(
            tile,
            evict=built and not (
                queue is not None and queue.has_other_jobs(job)
            ) and (
                (tight is not None and tight())
                or not _may_keep_built_tile(job, tile)
            ),
            built=built,
            level=job.level,
        )


# Tiles left in memory after a level build (see level_builder.KeptTiles).
kept_built_tiles = level_builder.KeptTiles()


def _level_jobs_before_flight():
    """For the level builder: X-Plane has not entered the flight yet."""
    return not is_flight_runtime_allowed()


def _tile_level_bytes(tile):
    """Texture bytes held in the buffers of this tile's levels."""
    dds = getattr(tile, "dds", None)
    levels = getattr(dds, "mipmap_list", None) if dds is not None else None
    total = 0
    for level in levels or ():
        try:
            total += int(level.allocated_bytes())
        except Exception:
            pass
    return total


def _may_keep_built_tile(job, tile):
    """The guard on fix 2: a tile stays after a build while it fits in the
    kept tiles' budget once the less useful kept tiles have left."""
    try:
        kept = kept_built_tiles
        if job.level >= kept.keep_level_min and not kept.trim:
            return True
        if kept.may_keep(job.level, tile, _tile_level_bytes(tile)):
            return True
        bump("level_build_kept_over_budget")
        return False
    except Exception as exc:  # the guard only: keep, as before it
        log.debug(f"Kept-tile budget check failed: {exc}")
        return True


def _kept_tile_opened(tile):
    """Something opened a tile kept after a build (``_open_tile``)."""
    try:
        if kept_built_tiles.release(tile):
            bump("level_build_kept_opened")
    except Exception as exc:  # statistics only
        log.debug(f"Kept-tile open count failed: {exc}")


def _kept_tile_evicted(tile):
    """A tile kept after a build left memory without an open."""
    try:
        if kept_built_tiles.release(tile):
            bump("level_build_kept_evicted_unopened")
    except Exception as exc:  # statistics only
        log.debug(f"Kept-tile eviction count failed: {exc}")


def _collect_healing_jpegs(tile, missing_indices):
    """Collect JPEG bytes for missing chunk indices from memory or disk cache.

    Returns dict mapping chunk index → JPEG bytes, or None if not all available.
    """
    max_zoom = getattr(tile, 'max_zoom', None)
    if max_zoom is None:
        return None
    grid = tile.chunks.get(max_zoom)
    chunks = grid if grid is not None else ()
    chunk_jpegs = {}
    for idx in missing_indices:
        if idx < len(chunks) and chunks[idx].data:
            chunk_jpegs[idx] = chunks[idx].data
        elif idx < len(chunks):
            if chunks[idx].get_cache() and chunks[idx].data:
                chunk_jpegs[idx] = chunks[idx].data
            else:
                return None
        else:
            return None
    return chunk_jpegs


def _dispatch_healing(tile):
    """Dispatch in-place healing for a tile with missing or fallback chunks.

    Missing chunks (showing missing_color) are collected first so they are
    patched even when fallback-chunk JPEGs are not yet available.
    """
    missing = getattr(tile, '_dds_missing_indices', [])
    fallback = getattr(tile, '_dds_fallback_indices', [])
    if (not missing and not fallback) or dynamic_dds_cache is None:
        return

    chunk_jpegs = {}

    # Phase 1: missing chunks (high priority -- these show missing_color)
    if missing:
        missing_jpegs = _collect_healing_jpegs(tile, missing)
        if missing_jpegs is not None:
            chunk_jpegs.update(missing_jpegs)
        else:
            log.debug(f"Healing: not all missing-chunk JPEGs available for {tile.id}, deferring missing")

    # Phase 2: fallback chunks (lower priority -- these have low-res data)
    if fallback:
        fallback_jpegs = _collect_healing_jpegs(tile, fallback)
        if fallback_jpegs is not None:
            chunk_jpegs.update(fallback_jpegs)
        else:
            log.debug(f"Healing: not all fallback-chunk JPEGs available for {tile.id}, skipping fallback healing")

    if not chunk_jpegs:
        return

    t = threading.Thread(
        target=dynamic_dds_cache.patch_missing_chunks,
        args=(tile.id, tile.max_zoom, tile, chunk_jpegs),
        daemon=True)
    t.start()


# ═══════════════════════════════════════════════════════════════════
# Network Healing: re-download missing/fallback chunks on tile reopen
# ═══════════════════════════════════════════════════════════════════

# Semaphore to limit concurrent network healing threads
_network_healing_semaphore = threading.Semaphore(2)


def _dispatch_network_healing(tile, indices_to_heal):
    """Dispatch background network healing for specific chunk indices.

    Called by DynamicDDSCache.load() when disk-only healing cannot cover
    all missing/fallback chunks.  Spawns a daemon thread that downloads
    the chunks through the normal pipeline (download → fallback → patch).
    """
    if not indices_to_heal or dynamic_dds_cache is None:
        # Clean up the in-progress guard since we won't actually heal
        if dynamic_dds_cache is not None:
            dynamic_dds_cache.clear_network_healing(tile.id, tile.max_zoom)
        return
    if getattr(tile, '_closed', False):
        dynamic_dds_cache.clear_network_healing(tile.id, tile.max_zoom)
        return
    if chunk_getter is None:
        dynamic_dds_cache.clear_network_healing(tile.id, tile.max_zoom)
        return

    t = threading.Thread(
        target=_do_network_healing,
        args=(tile, list(indices_to_heal)),
        daemon=True,
        name=f"net_heal_{tile.id}")
    t.start()


def _do_network_healing(tile, indices_to_heal):
    """Background thread: download missing chunks and patch the cached DDS.

    Follows the same flow as the streaming pipeline:
    1. Create Chunk objects for each missing index
    2. Submit to chunk_getter for download
    3. Wait with generous timeout (background — no urgency)
    4. Run fallback resolver for any that failed
    5. Patch the DDS via dynamic_dds_cache.patch_missing_chunks()
    """
    tile_id = tile.id
    max_zoom = tile.max_zoom

    if not _network_healing_semaphore.acquire(timeout=10.0):
        log.debug(f"Network healing: semaphore timeout for {tile_id}, deferring")
        if dynamic_dds_cache is not None:
            dynamic_dds_cache.clear_network_healing(tile_id, max_zoom)
        return

    try:
        if is_live_building():
            bump('network_healing_deferred_live')
            return

        if getattr(tile, '_closed', False):
            return

        chunks_per_row = getattr(tile, 'chunks_per_row', 0)
        if not chunks_per_row:
            return

        # Background healing uses a generous timeout — no frame deadline
        healing_timeout = 10.0

        # ── Step 1: Create Chunk objects and submit for download ──
        heal_chunks = {}  # idx -> Chunk
        for idx in indices_to_heal:
            if getattr(tile, '_closed', False):
                return
            col, row = tile._max_zoom_chunk_coords(idx)
            chunk = Chunk(col, row, tile.maptype, max_zoom,
                          priority=PRIORITY_NETWORK_HEALING,
                          cache_dir=tile.cache_dir,
                          tile_id=None)  # No completion tracking for healing chunks
            chunk.prefetch = True
            chunk.fetch_purpose = "healing"
            heal_chunks[idx] = chunk

        # Submit chunks that aren't already cached
        if chunk_getter is None:
            return
        for idx, chunk in heal_chunks.items():
            if not chunk.ready.is_set():
                chunk_getter.submit(chunk)

        # ── Step 2: Wait for downloads ──
        deadline = time.monotonic() + healing_timeout
        for idx, chunk in heal_chunks.items():
            if getattr(tile, '_closed', False):
                for c in heal_chunks.values():
                    c.cancelled = True
                return
            remaining = max(0.05, deadline - time.monotonic())
            chunk.ready.wait(timeout=remaining)

        # ── Step 3: Collect results, run fallback for failures ──
        chunk_jpegs = {}
        chunk_sources = {}  # substitutes; unlisted chunks are exact
        failed_indices = []

        for idx, chunk in heal_chunks.items():
            if chunk.ready.is_set() and chunk.data:
                chunk_jpegs[idx] = chunk.data
            else:
                failed_indices.append(idx)

        if failed_indices and not getattr(tile, '_closed', False):
            try:
                from autoortho.aopipeline.fallback_resolver import FallbackResolver, TimeBudget as FBTimeBudget
            except ImportError:
                try:
                    from aopipeline.fallback_resolver import FallbackResolver, TimeBudget as FBTimeBudget
                except ImportError:
                    FallbackResolver = None

            if FallbackResolver is not None:
                fallback_level_str = str(getattr(CFG.autoortho, 'fallback_level', 'cache')).lower()
                if fallback_level_str == 'none':
                    fb_level = 0
                elif fallback_level_str == 'full':
                    fb_level = 2
                else:
                    fb_level = 1

                resolver = (
                    tile._new_fallback_resolver(fb_level)
                    if fb_level > 0 else None
                )
                if resolver is not None:

                    fallback_timeout = float(getattr(CFG.autoortho, 'fallback_timeout', 30.0))
                    from concurrent.futures import ThreadPoolExecutor, as_completed

                    def _resolve_one(idx):
                        chunk_col, chunk_row = tile._max_zoom_chunk_coords(idx)
                        rgba = resolver.resolve(
                            chunk_col, chunk_row, max_zoom,
                            target_mipmap=0,
                            time_budget=FBTimeBudget(fallback_timeout))
                        return idx, rgba

                    max_workers = min(4, len(failed_indices))
                    try:
                        with ThreadPoolExecutor(max_workers=max_workers) as executor:
                            futures = {executor.submit(_resolve_one, i): i for i in failed_indices}
                            for future in as_completed(futures, timeout=fallback_timeout):
                                try:
                                    idx, rgba = future.result(timeout=1.0)
                                    if rgba:
                                        # patch_missing_chunks takes the
                                        # substitute's RGBA pixels directly.
                                        chunk_jpegs[idx] = rgba
                                        chunk_sources[idx] = int(
                                            MipmapSource.LOWER_ZL_CACHE
                                        )
                                except Exception:
                                    pass
                    except Exception:
                        pass
                    finally:
                        resolver.close()

        if getattr(tile, '_closed', False):
            return

        # ── Step 4: Patch the DDS ──
        if chunk_jpegs and dynamic_dds_cache is not None:
            healed_count = len(chunk_jpegs)
            total_count = len(indices_to_heal)
            log.info(f"Network healing: patching {healed_count}/{total_count} chunks for {tile_id}")
            dynamic_dds_cache.patch_missing_chunks(
                tile_id, max_zoom, tile, chunk_jpegs, chunk_sources
            )
        else:
            log.debug(f"Network healing: no chunks recovered for {tile_id}")

    except Exception as e:
        log.debug(f"Network healing: failed for {tile_id}: {e}")
    finally:
        _network_healing_semaphore.release()
        if dynamic_dds_cache is not None:
            dynamic_dds_cache.clear_network_healing(tile_id, max_zoom)


def _on_tile_complete_callback(tile_id: str, tile,
                               partial: bool = False,
                               healing: bool = False) -> None:
    """
    Callback invoked when chunks reach the build threshold or all complete.

    Args:
        tile_id: Tile identifier
        tile: Tile object
        partial: True when threshold reached but not 100% — build with available chunks
        healing: True when remaining chunks arrived after a partial build — patch the DDS
    """
    if not partial and tile is not None:
        # Every native (mipmap 0) chunk is in: the prefetch ledger counts the
        # tile as complete at full detail.
        _ledger_done(tile.row, tile.col, tile.tilename_zoom, 0)
    if healing:
        # Remaining chunks arrived after partial build — dispatch healing
        _dispatch_healing(tile)
    elif getattr(tile, '_dds_needs_healing', False) and dynamic_dds_cache is not None:
        _dispatch_healing(tile)
    elif background_dds_builder is not None:
        background_dds_builder.submit(tile)


def start_predictive_dds(tile_cacher=None) -> None:
    """
    Initialize and start the predictive DDS generation system.
    
    Pre-builds DDS textures in the background and stores them on disk.
    When X-Plane requests tiles, they're served from disk cache (~1-2ms)
    instead of being built on-demand (~100-500ms), eliminating stutters.
    
    Note: Uses disk-only caching because:
    - SSD read latency (1-2ms) is negligible compared to build time (100-500ms)
    - OS file cache naturally keeps hot files in RAM
    - Simplifies memory management and reduces RAM usage
    
    Should be called after start_prefetcher().
    
    Args:
        tile_cacher: TileCacher instance (for future use)
    """
    global background_dds_builder, tile_completion_tracker
    global dynamic_dds_cache, disk_budget_manager
    global _cache_init_thread

    # Prevent duplicate initialization (Windows/Linux: all mounts share one process)
    if background_dds_builder is not None:
        log.debug("Predictive DDS already initialized, skipping")
        return

    # Check if enabled. Predictive DDS is fed by spatial prefetch; keep the
    # runtime dependency explicit so a disabled prefetch setting really means
    # no speculative DDS work.
    prefetch_enabled = getattr(CFG.autoortho, 'prefetch_enabled', True)
    if isinstance(prefetch_enabled, str):
        prefetch_enabled = prefetch_enabled.lower() in ('true', '1', 'yes', 'on')
    if not prefetch_enabled:
        if prefetch_coordinator is not None:
            prefetch_coordinator.set_builder(False)
        log.info("Predictive DDS generation disabled because spatial prefetching is disabled")
        return

    enabled = getattr(CFG.autoortho, 'predictive_dds_enabled', True)
    if isinstance(enabled, str):
        enabled = enabled.lower() in ('true', '1', 'yes', 'on')
    
    if not enabled:
        if prefetch_coordinator is not None:
            prefetch_coordinator.set_builder(False)
        log.info("Predictive DDS generation disabled by configuration")
        return
    
    build_interval_ms = int(getattr(CFG.autoortho, 'predictive_dds_build_interval_ms', 250))
    build_interval_ms = max(50, min(2000, build_interval_ms))
    build_interval_sec = build_interval_ms / 1000.0

    background_builder_workers = int(getattr(CFG.autoortho, 'background_builder_workers', 8))
    background_builder_workers = max(1, min(16, background_builder_workers))  # 1-16 workers
    
    live_builder_concurrency = int(getattr(CFG.autoortho, 'live_builder_concurrency', 8))
    live_builder_concurrency = max(1, min(32, live_builder_concurrency))  # 1-32 workers
    
    total_builders = background_builder_workers + live_builder_concurrency
    
    # Initialize decoder pool sized for coordinated thread budget
    # With dynamic thread coordination, total OpenMP threads ~ cpu_count
    try:
        from autoortho.aopipeline import AoDDS
        # Decoders are created on demand (~2 KB idle): size for the most
        # builders the governor may run (16 background + 32 live).
        decoder_pool_size = AoDDS.calculate_decoder_pool_size(max(total_builders, 48))
        if AoDDS.init_decoder_pool(decoder_pool_size):
            log.info(f"Decoder pool initialized: {decoder_pool_size} decoders "
                    f"(cpu×1.5={CURRENT_CPU_COUNT}×1.5, min={total_builders} builders)")
        else:
            log.debug("Decoder pool already initialized (using existing size)")
    except ImportError:
        log.debug("AoDDS not available, using default decoder pool")
    except Exception as e:
        log.warning(f"Failed to initialize decoder pool: {e}")
    
    # ═══════════════════════════════════════════════════════════════════
    # Initialize persistent Dynamic DDS Cache (cross-session)
    # Must be created before BackgroundDDSBuilder which depends on it.
    # ═══════════════════════════════════════════════════════════════════
    persistent_dds_mb = int(getattr(CFG.autoortho, 'persistent_dds_cache_mb', 0))
    try:
        try:
            from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
        except ImportError:
            from aopipeline.dynamic_dds_cache import DynamicDDSCache

        cache_dir = str(CFG.paths.cache_dir)
        try:
            from autoortho.aopipeline import dynamic_dds_cache as _ddc_module
        except ImportError:
            from aopipeline import dynamic_dds_cache as _ddc_module
        _ddc_module.writes_allowed = disk_brake.writes_allowed
        _ddc_module.bump_stat = bump
        dynamic_dds_cache = DynamicDDSCache(
            cache_dir=cache_dir,
            max_size_mb=persistent_dds_mb,
            enabled=True,
            cleanup_source_jpegs_after_store=_get_bool_config(
                CFG.autoortho, "cleanup_source_jpegs_after_dds", False
            ),
            maintenance_workers=int(
                getattr(CFG.autoortho, "dds_cache_maintenance_workers", 2)
            ),
        )

        # Wire network healing callback so cache can trigger downloads
        dynamic_dds_cache._network_heal_callback = _dispatch_network_healing
        dynamic_dds_cache.real_only = streaming_options.flag("real_from_index")
        try:
            from autoortho.aopipeline import dynamic_dds_cache as _ddc_module
        except ImportError:
            from aopipeline import dynamic_dds_cache as _ddc_module
        _cache_dir = str(CFG.paths.cache_dir)
        _ddc_module.protect_jpeg = kept_imagery.protector(
            _cache_dir,
            low_zoom_base.protector(
                streaming_options.flag("low_zoom_base"),
                _base_max_zoom(),
            ),
        )
        _ddc_module.protect_dds = kept_imagery.dds_protector(_cache_dir)

        if persistent_dds_mb > 0:
            size_desc = f"max={persistent_dds_mb}MB"
        elif _get_bool_config(
            CFG.autoortho,
            "disk_budget_enabled",
            True,
        ):
            size_desc = "shared-disk-budget managed"
        else:
            size_desc = "unlimited"
        log.info(f"Dynamic DDS cache initialized ({size_desc})")
    except Exception as e:
        log.warning(f"Failed to initialize Dynamic DDS cache: {e}")
    
    background_dds_builder = BackgroundDDSBuilder(
        dds_cache=dynamic_dds_cache,
        build_interval_sec=build_interval_sec,
        max_workers=background_builder_workers
    )
    
    tile_completion_tracker = TileCompletionTracker(
        on_tile_complete=_on_tile_complete_callback
    )
    
    # ═══════════════════════════════════════════════════════════════════
    # Initialize Disk Budget Manager
    # ═══════════════════════════════════════════════════════════════════
    budget_enabled = getattr(CFG.autoortho, 'disk_budget_enabled', True)
    if isinstance(budget_enabled, str):
        budget_enabled = budget_enabled.lower() in ('true', '1', 'yes', 'on')
    
    if budget_enabled:
        try:
            try:
                from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
            except ImportError:
                from aopipeline.disk_budget_manager import DiskBudgetManager
            
            total_budget_gb = int(getattr(CFG.cache, 'file_cache_size', 30))
            total_budget_mb = total_budget_gb * 1024  # GB -> MB
            dds_pct = int(getattr(CFG.autoortho, 'dds_budget_pct', 80))
            
            cache_dir = str(CFG.paths.cache_dir)
            disk_budget_manager = DiskBudgetManager(
                cache_dir=cache_dir,
                total_budget_mb=total_budget_mb,
                dds_budget_pct=dds_pct,
                dds_cache=dynamic_dds_cache
            )
            
            disk_budget_manager.protect_jpeg = kept_imagery.protector(
                cache_dir,
                low_zoom_base.protector(
                    streaming_options.flag("low_zoom_base"),
                    _base_max_zoom(),
                ),
            )

            if dynamic_dds_cache is not None:
                dynamic_dds_cache._budget_manager = disk_budget_manager
            log.info(f"Disk budget manager initialized (total={total_budget_gb}GB, dds_pct={dds_pct}%)")
        except Exception as e:
            log.warning(f"Failed to initialize Disk Budget Manager: {e}")
            disk_budget_manager = None
    else:
        log.info("Disk budget enforcement disabled by config")

    def _initialize_disk_caches():
        if dynamic_dds_cache is not None:
            dynamic_dds_cache.scan_existing()
            dynamic_dds_cache.migrate_uncompressed()
        if disk_budget_manager is not None:
            disk_budget_manager.initial_scan()

    _cache_init_thread = threading.Thread(
        target=_initialize_disk_caches,
        daemon=True,
        name="dds-cache-init",
    )
    _cache_init_thread.start()

    global _persist_partial_dds
    _persist_partial_dds = _get_bool_config(
        CFG.autoortho, 'persist_partial_dds_cache', False)

    global level_build_queue
    if (
        tile_cacher is not None
        and _persist_partial_dds
        and dynamic_dds_cache is not None
        and streaming_options.flag("build_ahead_levels")
    ):
        level_build_queue = level_builder.LevelBuildQueue(
            lambda job: _run_level_job(tile_cacher, job),
            count=bump,
            on_arrived=_level_job_arrived,
            before_flight=_level_jobs_before_flight,
        )
        level_build_queue.start()
        log.info("Level builder started: prefetched levels are built ahead")

    # Start the builder thread
    background_dds_builder.start()
    if prefetch_coordinator is not None:
        prefetch_coordinator.set_builder(background_dds_builder)
    
    size_desc = (
        f"{persistent_dds_mb}MB"
        if persistent_dds_mb > 0
        else "disk-budget managed"
    )
    log.info(
        "Predictive DDS generation started "
        f"(persistent_cache={size_desc}, interval={build_interval_ms}ms)"
    )


def stop_predictive_dds() -> None:
    """Stop the predictive DDS generation system and cleanup disk cache."""
    global background_dds_builder, tile_completion_tracker
    global dynamic_dds_cache, disk_budget_manager
    global _cache_init_thread
    global level_build_queue

    if level_build_queue is not None:
        # Before the cache closes: a running job saves into it.
        level_build_queue.stop()
        level_stats = level_build_queue.stats()
        log.info(
            "Level builder: %s levels built ahead of %s registered",
            level_stats.get("level_jobs_built", 0),
            level_stats.get("level_jobs_registered", 0),
        )
        level_build_queue = None

    if background_dds_builder is not None:
        stats = background_dds_builder.stats
        background_dds_builder.stop()
        log.info(f"BackgroundDDSBuilder: {stats['builds_completed']} tiles built, "
                f"{stats['builds_failed']} failed")

    if _cache_init_thread is not None and _cache_init_thread.is_alive():
        _cache_init_thread.join(timeout=10.0)
        if _cache_init_thread.is_alive():
            log.warning("DDS cache initialization did not stop within 10 seconds")
    
    # Log dynamic DDS cache stats on shutdown
    if dynamic_dds_cache is not None:
        try:
            stats = dynamic_dds_cache.stats
            log.info(f"Dynamic DDS cache: {stats['hits']} hits, {stats['misses']} misses, "
                    f"{stats['hit_rate']:.1f}% hit rate, {stats['disk_usage_mb']:.1f}MB used, "
                    f"{stats['entries']} entries, {stats['upgrades']} ZL upgrades")
        except Exception:
            pass
        try:
            dynamic_dds_cache.close()
        except Exception as exc:
            log.warning("Dynamic DDS cache shutdown failed: %s", exc)
    
    # Log disk budget stats on shutdown
    if disk_budget_manager is not None:
        try:
            report = disk_budget_manager.usage_report
            log.info(f"Disk budget: DDS={report['dds_usage_mb']:.0f}/{report['dds_budget_mb']:.0f}MB, "
                    f"JPEGs={report['jpeg_usage_mb']:.0f}/{report['jpeg_budget_mb']:.0f}MB")
        except Exception:
            pass
    
    # Clear references
    background_dds_builder = None
    tile_completion_tracker = None
    dynamic_dds_cache = None
    disk_budget_manager = None
    _cache_init_thread = None


# HTTP status codes that indicate permanent failure (no retry)
PERMANENT_FAILURE_CODES = {400, 401, 404, 405, 406, 410, 451}
# A chunk's failure_reason when the provider has nothing there (Bing's
# no-tile answer, or not found), as opposed to a refused or broken request.
_PROVIDER_LACKS = frozenset({"no_imagery", "404", "410"})

# HTTP status codes that need special handling
TRANSIENT_FAILURE_CODES = {408, 429, 500, 502, 503, 504}

# Max retries for transient failures before giving up
MAX_TRANSIENT_RETRIES = {
    408: 3,   # Request timeout - network issue
    429: 10,  # Rate limit - needs backoff
    500: 15,  # Internal error - might recover
    502: 8,   # Bad gateway - infrastructure
    503: 8,   # Service unavailable - infrastructure  
    504: 5,   # Gateway timeout - infrastructure
}

# Maximum total attempts (including initial + all retries) before giving up
# This prevents infinite retry loops for persistent failures (e.g., network issues,
# invalid responses) that don't return specific HTTP error codes
MAX_TOTAL_ATTEMPTS = 15
MAX_BROKER_TIMEOUT_ATTEMPTS = 3


class UnansweredChunks:
    """Images the provider did not answer a moment ago, for the session.

    A chunk fails for good after MAX_BROKER_TIMEOUT_ATTEMPTS timeouts of
    12 s: about 39 s with the backoffs, which a read waits on X-Plane's
    loading screen (up to near_wait_seconds). That ends only that chunk
    object: the same image asked for again, by another open of the texture
    or a prefetch, started from nothing and waited 39 s more (twice for one
    texture in the ref1 replay of 2026-12-09). Now it settles at once and
    the lower-zoom fallbacks fill it, until ``hold_s`` has passed; then it is
    tried again, as the provider may answer by then.
    """

    MAX_ENTRIES = 20000

    def __init__(self, hold_s=300.0, clock=time.monotonic):
        self.hold_s = float(hold_s)
        self._clock = clock
        self._until = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(chunk):
        # The image, whichever texture's chunk object asks for it.
        return getattr(chunk, "chunk_id", None)

    def note(self, chunk):
        key = self._key(chunk)
        if key is None:
            return
        now = self._clock()
        with self._lock:
            if len(self._until) >= self.MAX_ENTRIES:
                self._until = {k: t for k, t in self._until.items() if t > now}
                if len(self._until) >= self.MAX_ENTRIES:
                    self._until.pop(next(iter(self._until)))
            self._until[key] = now + self.hold_s

    def holds(self, chunk):
        key = self._key(chunk)
        if key is None or not self._until:
            return False
        with self._lock:
            until = self._until.get(key)
            if until is None:
                return False
            if until <= self._clock():
                del self._until[key]
                return False
            return True

    def clear(self):
        with self._lock:
            self._until.clear()


unanswered_chunks = UnansweredChunks()

# Maptypes whose URL embeds a rotating server number; used only for logging.
MAPTYPES_WITH_SERVER = ("YNDX", "EOX", "GO2")


class _NetworkRequest(object):
    """A single provider HTTP request prepared by :meth:`Chunk.begin_network_attempt`.

    ``delay`` is the backoff the caller must observe *before* issuing the
    request.  It is reported instead of slept so async dispatchers can schedule
    it without occupying a thread.
    """

    __slots__ = (
        "url", "headers", "timeout", "delay", "server", "idx",
        "apple_token_generation", "apple_retried",
    )

    def __init__(self, url, headers, timeout, delay, server, idx,
                 apple_token_generation, apple_retried=False):
        self.url = url
        self.headers = headers
        self.timeout = timeout
        self.delay = delay
        self.server = server
        self.idx = idx
        self.apple_token_generation = apple_token_generation
        self.apple_retried = apple_retried


class _AttemptOutcome(object):
    """Result of applying one HTTP result to a chunk.

    ``resolved`` mirrors the legacy ``Chunk.get()`` return value: True means
    the chunk reached a terminal state and the worker must stop retrying.
    """

    __slots__ = ("resolved", "retry_request", "requeue_delay")

    def __init__(self, resolved=False, retry_request=None, requeue_delay=0.0):
        self.resolved = resolved
        self.retry_request = retry_request
        self.requeue_delay = requeue_delay


class CacheProbeCoordinator:
    """Bounded process-local hint index for cache path probes."""

    UNKNOWN = "unknown"
    PRESENT = "present"
    MISSING = "missing"
    WRITE_PENDING = "write_pending"

    def __init__(self, max_entries=16384, negative_ttl=2.0):
        self._max_entries = max(128, int(max_entries))
        self._negative_ttl = max(0.05, float(negative_ttl))
        self._entries = OrderedDict()
        self._probing = {}
        self._recent_results = OrderedDict()
        self._recent_result_ttl = 0.25
        self._recent_result_limit = 64
        self._lock = threading.Lock()

    def _set(self, path, state, expires=0.0):
        self._entries[path] = (state, expires)
        self._entries.move_to_end(path)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def mark_present(self, path):
        with self._lock:
            self._set(path, self.PRESENT)

    def mark_write_pending(self, path):
        with self._lock:
            self._set(path, self.WRITE_PENDING)

    def mark_missing(self, path):
        with self._lock:
            self._set(
                path,
                self.MISSING,
                time.monotonic() + self._negative_ttl,
            )

    def invalidate(self, path):
        with self._lock:
            self._entries.pop(path, None)

    def probe(self, path, reader):
        """Return reader bytes or ``None`` while coalescing concurrent misses."""
        waited = False
        with self._lock:
            while path in self._probing:
                waited = True
                self._probing[path].wait()
            if waited:
                bump("cache_probe_coalesced")
                recent = self._recent_results.get(path)
                if (
                    recent is not None
                    and recent[1] > time.monotonic()
                ):
                    self._recent_results.move_to_end(path)
                    return recent[0]

            now = time.monotonic()
            state, expires = self._entries.get(
                path,
                (self.UNKNOWN, 0.0),
            )
            if state == self.MISSING and expires > now:
                self._entries.move_to_end(path)
                bump("cache_index_negative_hit")
                return None
            if state == self.PRESENT:
                bump("cache_index_positive_hit")
            elif state == self.WRITE_PENDING:
                bump("cache_index_write_pending_hit")

            condition = threading.Condition(self._lock)
            self._probing[path] = condition

        data = None
        error = None
        try:
            bump("cache_paths_probed")
            data = reader()
        except Exception as exc:
            error = exc

        with self._lock:
            self._recent_results[path] = (
                data,
                time.monotonic() + self._recent_result_ttl,
            )
            self._recent_results.move_to_end(path)
            while len(self._recent_results) > self._recent_result_limit:
                self._recent_results.popitem(last=False)
            if data:
                self._set(path, self.PRESENT)
            else:
                self._set(
                    path,
                    self.MISSING,
                    time.monotonic() + self._negative_ttl,
                )
            condition = self._probing.pop(path)
            condition.notify_all()
        if error is not None:
            raise error
        return data


_chunk_cache_index = CacheProbeCoordinator()


class _ChunkReadyEvent(threading.Event):
    def __init__(self, condition=None):
        super().__init__()
        self._condition = condition
        self._callbacks = []
        self._callbacks_lock = threading.Lock()

    def set(self):
        was_set = self.is_set()
        super().set()
        if self._condition is not None:
            with self._condition:
                self._condition.notify_all()
        if was_set:
            return
        with self._callbacks_lock:
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            try:
                callback(self)
            except Exception:
                log.exception("Chunk completion callback failed")

    def add_callback(self, callback):
        run_now = False
        with self._callbacks_lock:
            if self.is_set():
                run_now = True
            else:
                self._callbacks.append(callback)
        if run_now:
            callback(self)


# Backstop for chunks whose ready event cannot call back (a plain Event in a
# test double, or a ready event replaced after the wait began): re-check this
# often instead of a hundred times a second.
_SETTLED_WAIT_BACKSTOP_SECONDS = 0.25


def wait_for_chunks_settled(chunks, deadline):
    """Wait until every chunk in ``chunks`` is ready, or ``deadline`` passes.

    A chunk counts once its ``ready`` event is set, whether it holds data or
    not: a provider with no imagery for it, a permanent failure or a
    cancellation all settle it. Waiting wakes on the chunks' ready callbacks
    instead of polling. Returns True when every chunk settled in time.
    """
    pending = [c for c in chunks if c is not None and not c.ready.is_set()]
    if not pending:
        return True
    woke = threading.Event()

    def on_ready(_event=None):
        woke.set()

    callbacks_ok = True
    for chunk in pending:
        add_callback = getattr(chunk.ready, "add_callback", None)
        if add_callback is None:
            callbacks_ok = False
            continue
        add_callback(on_ready)
    backstop = None if callbacks_ok else _SETTLED_WAIT_BACKSTOP_SECONDS
    while True:
        pending = [c for c in pending if not c.ready.is_set()]
        if not pending:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        woke.wait(remaining if backstop is None else min(remaining, backstop))
        woke.clear()


# ----------------------------------------------------------------------------
# Download accounting (download_ledger.py): statistics only, never raises.
# ----------------------------------------------------------------------------
try:
    from autoortho import download_ledger
except ImportError:
    import download_ledger

# One per worker, for the session: kept across flights so an image that comes
# down again after a flight is still seen as a refetch.
dl_ledger = download_ledger.DownloadLedger()
# Each download's counters, summed and sent every 5 s (and at each settle).
_dl_counts = download_ledger.CounterBuffer(every_s=5.0)
# Purposes only a request that waits for the pixels sets: kept when such a
# request revives a cancelled chunk (ChunkGetter.submit).
_WAITING_PURPOSES = frozenset(("live", "read_ahead", "fallback"))
_dl_pending_published = None


def _download_phase():
    """``load`` until X-Plane first connects (its first flight), then ``flight``."""
    return "load" if _initial_load() else "flight"


def _download_lane(chunk):
    """The download lane of ``chunk`` now, as _BrokerDownloadStage sees it."""
    if getattr(chunk, "prefetch", False):
        return "prefetch"
    priority = int(getattr(chunk, "priority", 0) or 0)
    return "prefetch" if priority >= PRIORITY_PREFETCH else "live"


def _default_fetch_purpose(chunk):
    """The purpose of a download whose call site named none."""
    if getattr(chunk, "prefetch_load_ahead", False) is True:
        return "ter"
    priority = int(getattr(chunk, "priority", 0) or 0)
    if getattr(chunk, "prefetch", False):
        if priority == PRIORITY_CACHE_REPAIR:
            return "repair"
        if priority == PRIORITY_NETWORK_HEALING:
            return "healing"
        return "prefetch"
    if priority == PRIORITY_READ_AHEAD:
        return "read_ahead"
    return "live"


def _begin_download_cycle(chunk, revived=False):
    """``chunk`` is about to be queued for download (ChunkGetter.submit).

    Names the path that queued it unless the call site did. A label left by
    an earlier prefetch of a chunk that a waiting request now revives is
    replaced: that request is what downloads it now. A chunk with no attempt
    in this cycle yet but a start time (reset for a retry, or cancelled
    before its first attempt) starts its clock again, so its latency is this
    download's (``starttime`` is only read by statistics).
    """
    try:
        purpose = getattr(chunk, "fetch_purpose", None)
        if purpose is None or (revived and purpose not in _WAITING_PURPOSES):
            chunk.fetch_purpose = _default_fetch_purpose(chunk)
        if getattr(chunk, "attempt", 0) == 0 and getattr(chunk, "starttime", 0):
            chunk.starttime = 0
    except Exception:
        pass


def _account_download(chunk, request):
    """Count one finished download (Chunk.finish_network_attempt).

    * by purpose and zoom: ``dl_chunks:<purpose>:z<zoom>`` and
      ``dl_bytes:<purpose>:z<zoom>``. The purpose is the path that queued
      the download: a read that joined a queued prefetch counts as that
      prefetch;
    * refetches (download_ledger.py): ``dl_redownload_chunks``,
      ``dl_redownload_bytes`` and ``dl_redownload_chunks:<purpose>:z<zoom>``;
    * downloads that halving could have replaced, the four images one zoom
      finer covering the image being in memory or in the image store when
      it started (``_finer_images_in_hand``): ``dl_derivable_chunks``,
      ``dl_derivable_bytes``, ``dl_derivable_chunks:<purpose>:z<zoom>`` and
      ``dl_derivable_bytes:<purpose>:z<zoom>``;
    * the chunk latency, from the first attempt of this download to its
      bytes, retries and backoffs included (the local queue before the first
      attempt is not): a histogram by lane, phase and zoom
      (``dl_latency:<lane>:<phase>:z<zoom>:<bucket>``) and by host and phase
      (``dl_latency_host:<host>:<phase>:<bucket>``), and the total in ms
      (``dl_latency_ms:<lane>:<phase>``). The lane is the one at the end: a
      prefetch a read promoted counts as live.

    The counts are summed locally and sent every 5 s and at each settle.
    """
    if not download_ledger.ENABLED:
        return
    try:
        data = chunk.data
        if not data:
            return
        nbytes = len(data)
        zoom = int(chunk.zoom)
        purpose = getattr(chunk, "fetch_purpose", None) or "unknown"
        counts = {
            f"dl_chunks:{purpose}:z{zoom}": 1,
            f"dl_bytes:{purpose}:z{zoom}": nbytes,
        }
        if getattr(chunk, "_finer_in_hand", False):
            counts["dl_derivable_chunks"] = 1
            counts["dl_derivable_bytes"] = nbytes
            counts[f"dl_derivable_chunks:{purpose}:z{zoom}"] = 1
            counts[f"dl_derivable_bytes:{purpose}:z{zoom}"] = nbytes
        started = getattr(chunk, "starttime", 0)
        if started:
            ms = max(0.0, time.time() - started) * 1000.0
            bucket = download_ledger.latency_bucket(ms)
            lane = _download_lane(chunk)
            phase = _download_phase()
            host = download_ledger.url_host(
                getattr(request, "url", None) or getattr(chunk, "url", None)
            )
            counts[f"dl_latency:{lane}:{phase}:z{zoom}:{bucket}"] = 1
            counts[f"dl_latency_host:{host}:{phase}:{bucket}"] = 1
            counts[f"dl_latency_ms:{lane}:{phase}"] = int(ms)
        key = download_ledger.key_from_tile_id(getattr(chunk, "tile_id", None))
        if key is None:
            # No texture to count it under (network healing makes its chunks
            # without one).
            counts["dl_ledger_untracked_chunks"] = 1
        else:
            top_zoom = getattr(chunk, "top_zoom", None)
            seen = dl_ledger.note_downloaded(
                key, top_zoom, zoom, chunk.col, chunk.row, nbytes, purpose,
                time.monotonic(), base_level=_ledger_base_level(key, top_zoom),
            )
            if seen is None:
                counts["dl_ledger_out_of_grid"] = 1
            elif seen:
                counts["dl_redownload_chunks"] = 1
                counts["dl_redownload_bytes"] = nbytes
                counts[f"dl_redownload_chunks:{purpose}:z{zoom}"] = 1
        due = _dl_counts.add(counts, time.monotonic())
        if due:
            bump_many(due)
    except Exception as exc:
        log.debug(f"Download accounting for {chunk} failed: {exc}")


def _ledger_base_level(key, top_zoom):
    """The base level (``_base_level``) of the texture ``key`` whose level 0
    is at ``top_zoom``, from its width, or None when that is not known."""
    if top_zoom is None:
        return None
    try:
        shift = int(top_zoom) - int(key[2])
        width = 4096 << shift if shift >= 0 else 4096 >> -shift
        max_mipmap = 5 if shift > 0 else 4  # as Tile.__init__
        if low_zoom_base.zl12_base():
            return max_mipmap
        level = paging_model.load_level_for_width(width, _dds_block_bytes())
        return max(0, min(max_mipmap, int(level)))
    except Exception:
        return None


def _chunk_in_hand(chunk):
    return chunk is not None and chunk.ready.is_set() and bool(chunk.data)


def _finer_images_in_hand(chunk):
    """Whether the four images one zoom finer covering ``chunk`` are in
    memory (its tile's chunk grid) or in the image store, so halving them
    would have given its pixels (``dl_derivable_*``). Never for the finest
    zoom of its texture. Statistics only: never raises, never downloads,
    and looks in the store only when memory does not have them all (one
    indexed range read of four rows)."""
    try:
        top_zoom = getattr(chunk, "top_zoom", None)
        zoom = int(chunk.zoom)
        if top_zoom is None or zoom >= int(top_zoom):
            return False
        finer = zoom + 1
        missing = download_ledger.finer_keys(chunk.col, chunk.row)
        tile_id = getattr(chunk, "tile_id", None)
        tiles = getattr(getattr(spatial_prefetcher, "_tile_cacher", None), "tiles", None)
        tile = tiles.get(tile_id) if tile_id and tiles is not None else None
        grid = tile.chunks.get(finer) if tile is not None else None
        if isinstance(grid, ChunkGrid):
            missing = tuple(k for k in missing if not _chunk_in_hand(grid.peek(*k)))
            if not missing:
                return True
        store = chunk_store.store_for(getattr(chunk, "cache_dir", None))
        if store is None:
            return False
        return len(store.contains_many(chunk.maptype, finer, missing)) == len(missing)
    except Exception:
        return False


def _note_download_wanted(row, col, tilename_zoom, width, mip, tail=False):
    """X-Plane read level ``mip`` of a texture: for the classes at settle.
    ``tail``: a read of the file's end stands for it (read_pattern.tail_level)."""
    if not download_ledger.ENABLED:
        return
    try:
        if row is None or col is None or tilename_zoom is None:
            return
        dl_ledger.note_wanted(
            (int(row), int(col), int(tilename_zoom)),
            int(mip),
            download_ledger.top_zoom_from_width(tilename_zoom, width),
            time.monotonic(),
            tail=tail,
        )
    except Exception:
        pass


def _settle_download_ledger(now=None, final=False):
    """Count the classes of the downloads of textures idle for 10 minutes
    (of every texture when ``final``), send the download counters summed so
    far, and publish how many downloads are not settled yet
    (``dl_ledger_pending_chunks:<pid>``)."""
    global _dl_pending_published
    if not download_ledger.ENABLED:
        return
    try:
        now = time.monotonic() if now is None else now
        settled = dl_ledger.settle(now, final=final)
        counts = _dl_counts.drain(now)
        for name, n in settled.items():
            counts[name] = counts.get(name, 0) + n
        if counts and final:
            # The mount worker stops the stats batcher before shutdown()
            # (mount_worker._shutdown_getortho), which would drop these.
            inc_many(counts)
        elif counts:
            bump_many(counts)
        pending = dl_ledger.pending_chunks()
        if pending != _dl_pending_published:
            set_stat(f"dl_ledger_pending_chunks:{os.getpid()}", pending)
            _dl_pending_published = pending
    except Exception as exc:
        log.debug(f"Download ledger settle failed: {exc}")


def _note_broker_timeout(chunk, request, error):
    """A provider request timed out in the broker: count it by phase and host,
    and log the host.

    ``chunk_broker_timeout:<phase>:<host>``, and
    ``chunk_broker_timeout_exhausted:<phase>:<host>`` for a chunk's last one
    (MAX_BROKER_TIMEOUT_ATTEMPTS). They size the host rotation left for after
    the user's check (loading analyst, piece D); nothing rotates here.
    Queue timeouts never reached the provider and are not counted.
    """
    try:
        timeout = _broker_timeout_of(error)
        if timeout is None or isinstance(timeout, BrokerQueueTimeoutError):
            return
        host = download_ledger.url_host(
            getattr(request, "url", None) or getattr(chunk, "url", None)
        )
        phase = _download_phase()
        count = int(getattr(chunk, "broker_timeout_count", 0) or 0)
        counts = {f"chunk_broker_timeout:{phase}:{host}": 1}
        if (
            isinstance(error, BrokerTimeoutError)
            and count >= MAX_BROKER_TIMEOUT_ATTEMPTS
        ):
            counts[f"chunk_broker_timeout_exhausted:{phase}:{host}"] = 1
        bump_many(counts)
        log.info(
            "Broker timeout %d of %d for %s on %s (%s)",
            count, MAX_BROKER_TIMEOUT_ATTEMPTS, chunk, host, phase,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# The stall cap (orthostreamxp-gap-plan.md, "A wait cap on reads before the
# first flight"). Before the first flight, and while a flight starts, a read
# stops waiting for an image once it has been out at a broker this long
# since it was sent or since the read began waiting for it, whichever is
# later, or after one broker timeout on it. The read is served by the
# fallback chain; the download goes on into the cache, never cancelled; the
# stretched level is not saved (R23). In flight the bands decide alone.
# Internal: AO_READ_STALL_S sets the seconds (default 4), 0 turns it off.
# ---------------------------------------------------------------------------
def _read_stall_seconds():
    try:
        return max(0.0, float(os.environ.get("AO_READ_STALL_S", "4.0")))
    except ValueError:
        return 4.0


READ_STALL_S = _read_stall_seconds()
# How often a capped wait looks again at what it waits for.
_STALL_POLL_S = 0.25


def _stamp_chunk_sent(chunk, request_id):
    """When ``chunk``'s broker request ``request_id`` was sent."""
    try:
        chunk._sent_stamp = (request_id, time.monotonic())
    except Exception:
        pass


def _stall_cap_active():
    """Whether reads stop waiting for stalled images now: before the first
    flight (the flight gate itself, whether prefetch is on or not), and while
    a flight starts (wait_bands.StartTracker)."""
    if READ_STALL_S <= 0:
        return False
    try:
        if not flight_runtime_gate.is_allowed():
            return True
        with _flight_start_lock:
            return bool(_flight_start.starting)
    except Exception:
        return False


def _chunk_stalled(chunk, now):
    """Whether a read stops waiting for ``chunk``: a broker timeout on it, or
    its current broker request out READ_STALL_S since it was sent or since a
    read began waiting for it, whichever is later."""
    if chunk.ready.is_set():
        return False
    if getattr(chunk, "broker_timeout_count", 0) >= 1:
        return True
    stamp = getattr(chunk, "_sent_stamp", None)
    request_id = getattr(chunk, "_broker_request_id", None)
    if stamp is None or request_id is None or stamp[0] != request_id:
        return False
    since = max(stamp[1], getattr(chunk, "_read_wait_since", None) or stamp[1])
    return now - since >= READ_STALL_S


def _stalled_wait_ends(chunks, deadline, count_read=True):
    """Whether a read's wait for ``chunks`` ends now under the stall cap:
    every one still awaited is stalled.

    Those are kept (``_stall_kept``: the read's deadline does not cancel
    them) and counted: ``read_stall_fallbacks`` (a read served from the
    fallback chain; not for a native level build, whose Python pass serves
    and counts them) and ``read_stall_cut_ms`` (the wait it had left).
    """
    if not _stall_cap_active():
        return False
    now = time.monotonic()
    pending = [chunk for chunk in chunks if not chunk.ready.is_set()]
    if not pending:
        return False
    for chunk in pending:
        if getattr(chunk, "_read_wait_since", None) is None:
            chunk._read_wait_since = now
    if not all(_chunk_stalled(chunk, now) for chunk in pending):
        return False
    for chunk in pending:
        chunk._stall_kept = True
    try:
        cut_ms = max(0, int((deadline - now) * 1000))
        if count_read:
            # Only the pass that serves the read counts it: a native level
            # build's cut (count_read False) is followed by the Python pass,
            # which cuts the same images again.
            bump("read_stall_fallbacks")
            bump("read_stall_cut_ms", cut_ms)
        log.info(
            f"Read stopped waiting for {len(pending)} stalled image(s) "
            f"({pending[0]}), {cut_ms} ms before its deadline; served from "
            f"the fallbacks, the downloads go on"
        )
    except Exception:
        pass
    return True


def _wait_rows_or_stall(grid, chunks, deadline):
    """``grid.wait_for(chunks, deadline)``, which under the stall cap also
    ends once every image still awaited is stalled. False only when the
    deadline passed."""
    if not _stall_cap_active():
        return grid.wait_for(chunks, deadline)
    while True:
        if _stalled_wait_ends(chunks, deadline):
            return True
        now = time.monotonic()
        if now >= deadline:
            return grid.wait_for(chunks, deadline)
        if grid.wait_for(chunks, min(deadline, now + _STALL_POLL_S)):
            return True


def _wait_settled_or_stall(chunks, deadline):
    """:func:`wait_for_chunks_settled`, which under the stall cap also ends
    (False: not all settled) once every chunk still awaited is stalled."""
    if not _stall_cap_active():
        return wait_for_chunks_settled(chunks, deadline)
    pending = [c for c in chunks if c is not None and not c.ready.is_set()]
    if not pending:
        return True
    woke = threading.Event()
    for chunk in pending:
        add_callback = getattr(chunk.ready, "add_callback", None)
        if add_callback is not None:
            add_callback(lambda _event=None: woke.set())
    while True:
        pending = [c for c in pending if not c.ready.is_set()]
        if not pending:
            return True
        if _stalled_wait_ends(pending, deadline, count_read=False):
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        woke.wait(min(remaining, _STALL_POLL_S))
        woke.clear()


class ChunkGrid:
    """Sparse canonical chunk grid with stable logical indices."""

    def __init__(
        self,
        *,
        col,
        row,
        width,
        height,
        zoom,
        maptype,
        cache_dir,
        tile_id,
        top_zoom=None,
    ):
        self.col = int(col)
        self.row = int(row)
        self.width = int(width)
        self.height = int(height)
        self.zoom = int(zoom)
        self.maptype = maptype
        self.cache_dir = cache_dir
        self.tile_id = tile_id
        # The zoom of the tile's level 0, for download accounting.
        self.top_zoom = top_zoom
        self.logical_length = self.width * self.height
        self._slots = {}
        self._closed = False
        self._lock = threading.Lock()
        self._condition = threading.Condition()

    def _new_chunk(self, index):
        row_offset, col_offset = divmod(index, self.width)
        chunk = Chunk(
            self.col + col_offset,
            self.row + row_offset,
            self.maptype,
            self.zoom,
            cache_dir=self.cache_dir,
            tile_id=self.tile_id,
            skip_cache_check=True,
            completion_condition=self._condition,
        )
        chunk.top_zoom = self.top_zoom
        return chunk

    @staticmethod
    def _probe_chunks(chunks):
        if not chunks:
            return
        bump("cache_paths_probed", len(chunks))
        if chunk_store.enabled():
            cached_data = _batch_read_cache_files(
                [chunk.cache_path for chunk in chunks]
            ) or {}
            misses = [c for c in chunks if not cached_data.get(c.cache_path)]
            # One range scan tells which misses the provider has nothing for.
            nothing_there = chunk_store.no_imagery_paths(
                [c.cache_path for c in misses]
            ) if misses else set()
            for chunk in chunks:
                data = cached_data.get(chunk.cache_path)
                if data:
                    chunk.set_cached_data(data)
                elif chunk.cache_path in nothing_there:
                    chunk._settle_no_imagery()
                else:
                    # Only the long-term cache is left to look in.
                    chunk._get_long_term_cache()
            return
        cached_data = _batch_read_cache_files(
            [chunk.cache_path for chunk in chunks]
        )
        for chunk in chunks:
            data = cached_data.get(chunk.cache_path) if cached_data else None
            if data:
                chunk.set_cached_data(data)
                _chunk_cache_index.mark_present(chunk.cache_path)
            else:
                _chunk_cache_index.mark_missing(chunk.cache_path)
                chunk.get_cache()

    @property
    def closed(self):
        return self._closed

    def ensure_range(self, start, end):
        start = max(0, int(start))
        end = min(self.logical_length, max(start, int(end)))
        created = []
        chunks = []
        # Collect the result while holding the lock: close() can empty
        # _slots while _probe_chunks reads the disk cache below.
        with self._lock:
            closed = self._closed
            for index in range(start, end):
                chunk = None if closed else self._slots.get(index)
                if chunk is None:
                    chunk = self._new_chunk(index)
                    if not closed:
                        self._slots[index] = chunk
                    created.append(chunk)
                chunks.append(chunk)
            materialized = len(self._slots)
        if closed:
            # The tile already dropped this grid (mipmap built). Callers that
            # still hold it get working chunks the grid does not keep, so a
            # closed grid never fills up again. Prefetch checks ``closed``.
            bump("chunk_grid_closed_requests")
        elif created:
            bump("logical_chunks_materialized", len(created))
            profile_gauge("chunk_grid.materialized", materialized)
        self._probe_chunks(created)
        return chunks

    def ensure_rows(self, start_row, end_row):
        start_row = max(0, int(start_row))
        end_row = min(self.height - 1, int(end_row))
        if end_row < start_row:
            return []
        return self.ensure_range(
            start_row * self.width,
            (end_row + 1) * self.width,
        )

    def ensure_all(self):
        return self.ensure_range(0, self.logical_length)

    def get(self, index):
        index = int(index)
        if index < 0:
            index += self.logical_length
        if not 0 <= index < self.logical_length:
            raise IndexError(index)
        return self.ensure_range(index, index + 1)[0]

    def peek(self, col, row):
        """Chunk at absolute ``(col, row)`` if already materialized."""
        local_col = int(col) - self.col
        local_row = int(row) - self.row
        if not (0 <= local_col < self.width and 0 <= local_row < self.height):
            return None
        with self._lock:
            return self._slots.get(local_row * self.width + local_col)

    def materialized(self):
        with self._lock:
            return tuple(
                self._slots[index]
                for index in sorted(self._slots)
            )

    def materialized_items(self):
        with self._lock:
            return tuple(sorted(self._slots.items()))

    def wait_for(self, chunks, deadline):
        with self._condition:
            while True:
                pending = [chunk for chunk in chunks if not chunk.ready.is_set()]
                if not pending:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)

    def close(self):
        # Mark closed and take the slots in one step so a concurrent
        # ensure_range cannot add chunks that are dropped without close().
        with self._lock:
            self._closed = True
            chunks = list(self._slots.values())
            self._slots.clear()
        for chunk in chunks:
            chunk.close()

    def __len__(self):
        return self.logical_length

    def __iter__(self):
        return iter(self.materialized())

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, step = key.indices(self.logical_length)
            if step != 1:
                return [self.get(index) for index in range(start, stop, step)]
            return self.ensure_range(start, stop)
        return self.get(key)


class Chunk(object):
    col = -1
    row = -1
    source = None
    chunk_id = ""
    priority = 0
    width = 256
    height = 256
    cache_dir = 'cache'
    
    attempt = 0

    starttime = 0
    fetchtime = 0

    ready = None
    data = None
    img = None
    url = None
    
    # Parent tile ID for completion tracking (predictive DDS generation)
    tile_id = None
    # The four images one zoom finer were at hand when this download began
    # (_finer_images_in_hand, download accounting only).
    _finer_in_hand = False

    serverlist=['a','b','c','d']

    def __init__(self, col, row, maptype, zoom, priority=None, cache_dir='.cache', tile_id=None,
                 skip_cache_check=False, completion_condition=None):
        self.col = col
        self.row = row
        self.zoom = zoom
        self.maptype = maptype
        self.cache_dir = cache_dir
        self.tile_id = tile_id  # Parent tile ID for completion tracking
        
        # Hack override maptype
        #self.maptype = "BI"

        # Set priority: use provided value or default to zoom level.
        # Priority 0 is valid and means live/foreground work.
        self.priority = zoom if priority is None else priority
        self.chunk_id = f"{col}_{row}_{zoom}_{maptype}"
        self.ready = _ChunkReadyEvent(completion_condition)
        self.ready.clear()
        self.download_started = threading.Event()  # Signal when download thread begins
        self.download_started.clear()
        if maptype == "Null":
            self.maptype = "EOX"

        # Failure tracking for circuit breaker
        self.permanent_failure = False
        self.failure_reason = None
        self.retry_count = 0
        self.broker_timeout_count = 0

        # Coalescing flags to prevent duplicate submissions
        self.in_queue = False
        self.in_flight = False

        # Cancellation flag: set by caller when it gives up waiting.
        # Worker checks this before each retry and abandons the download,
        # freeing the worker slot for other chunks.
        self.cancelled = False
        self.prefetch = False
        self.prefetch_imminent = False
        # Queued by the .ter load-ahead, which may run before the flight.
        self.prefetch_load_ahead = False
        # Download accounting (download_ledger.py): the path that queued the
        # download (set by the call site, else by ChunkGetter.submit), and
        # the zoom of its texture's level 0 (set by ChunkGrid).
        self.fetch_purpose = None
        self.top_zoom = None
        self._broker_request_id = None
        self._settled = False
        self._settled_callbacks = []
        self._settled_callbacks_lock = threading.Lock()

        self.cache_path = os.path.join(self.cache_dir, f"{self.chunk_id}.jpg")

        self.lt_cache_dir = _resolve_lt_cache_dir()
        self.lt_cache_path = (
            _lt_chunk_path(self.lt_cache_dir, self.chunk_id)
            if self.lt_cache_dir else None
        )
        
        # Check cache during initialization and set ready if found
        # skip_cache_check=True allows batch cache reading optimization
        if not skip_cache_check and self.get_cache():
            self.download_started.set()  # Cache hit = "download" done immediately
            self.ready.set()
            log.debug(f"Chunk {self} initialized with cached data")
    
    def set_cached_data(self, data: bytes):
        """
        Set chunk data from externally-read cache (e.g., native batch read).
        
        This method is used by the batch cache reading optimization to apply
        data that was read in parallel using native code.
        
        Args:
            data: JPEG bytes from cache file
        """
        if not data:
            return False
        self.data = data
        self.download_started.set()
        self.ready.set()
        bump('chunk_hit')
        return True

    def __lt__(self, other):
        return self.priority < other.priority

    def __repr__(self):
        return f"Chunk({self.col},{self.row},{self.maptype},{self.zoom},{self.priority})"

    def _read_local_cache(self):
        if chunk_store.enabled():
            return chunk_store.read_chunk_path(self.cache_path)
        cache_file = Path(self.cache_path)
        data = None
        max_attempts = 5
        for attempt in range(1, max_attempts + 1):
            try:
                data = cache_file.read_bytes()
                break
            except PermissionError as e:
                if attempt < max_attempts:
                    time.sleep(0.02 * attempt)
                    continue
                log.warning(f"Permission denied reading cache {self}: {e}")
                return None
            except FileNotFoundError:
                return None
            except OSError as e:
                winerr = getattr(e, 'winerror', None)
                if winerr in (5, 32, 33) and attempt < max_attempts:
                    time.sleep(0.02 * attempt)
                    continue
                log.debug(f"OSError reading cache {self}: {e}")
                return None
        if not data or not _is_jpeg(data[:3]):
            if data:
                log.info(
                    f"Loading file {self} not a JPEG! {data[:3]} "
                    f"path: {self.cache_path}"
                )
            return None
        try:
            os.utime(self.cache_path, None)
        except (FileNotFoundError, PermissionError):
            pass
        return data

    def get_cache(self):
        """Fill ``data`` from the local cache, else the long-term cache.

        With the chunk store, a chunk the provider is remembered to have no
        imagery for settles at once (permanent ``no_imagery`` failure)
        instead of being downloaded again.
        """
        if chunk_store.enabled():
            data, nothing_there = chunk_store.lookup_chunk_path(self.cache_path)
            if data:
                bump('chunk_hit')
                self.data = data
                return True
            if nothing_there:
                self._settle_no_imagery()
                return False
        else:
            data = _chunk_cache_index.probe(
                self.cache_path,
                self._read_local_cache,
            )
            if data:
                bump('chunk_hit')
                self.data = data
                return True
        return self._get_long_term_cache()

    def _get_long_term_cache(self):
        """The local cache missed: try the long-term cache."""
        bump('chunk_miss')
        self.data = None
        if self.lt_cache_path and _lt_available(self.lt_cache_dir):
            data = _lt_read_bytes(self.lt_cache_path)
            if data and _is_jpeg(data[:3]):
                self.data = data
                bump('chunk_lt_hit')
                log.debug(f"LT cache hit for {self}")
                _chunk_cache_index.mark_write_pending(self.cache_path)
                if not _submit_bounded_cache_write(
                    _cache_write_executor,
                    self._save_to_dir,
                    self.cache_dir,
                    data,
                    byte_count=len(data),
                    kind="local",
                ):
                    self._save_to_dir(self.cache_dir, data)
                return True
        return False

    def _settle_unanswered(self):
        """Settle as failed: the provider did not answer this image a moment
        ago (UnansweredChunks). The lower-zoom fallbacks fill it, and nothing
        is downloaded until the hold ends."""
        if self.ready.is_set():
            return
        self.permanent_failure = True
        self.failure_reason = "unanswered"
        self.data = b''
        self.download_started.set()
        self.ready.set()
        bump('chunk_unanswered_skipped')
        self.mark_settled()
        self._notify_ready()

    def _settle_no_imagery(self):
        """Settle as the provider answered before: no imagery here.

        The lower-zoom fallbacks fill it, as when the answer arrives in
        this session; nothing is downloaded.
        """
        if self.ready.is_set():
            return
        self.permanent_failure = True
        self.failure_reason = "no_imagery"
        self.data = b''
        self.download_started.set()
        self.ready.set()
        bump('chunk_no_imagery_remembered')
        self.mark_settled()
        self._notify_ready()

    def _save_to_dir(self, target_dir, data=None):
        data = self.data if data is None else data
        if not data:
            return

        if target_dir == self.lt_cache_dir:
            target_path = self.lt_cache_path
            if not target_path:
                return
        else:
            target_path = os.path.join(target_dir, f"{self.chunk_id}.jpg")
            store = chunk_store.store_for(target_dir)
            if store is not None:
                keep = self._is_base_chunk()
                if store.put(
                    self.col, self.row, self.zoom, self.maptype, data, keep=keep,
                    hold=self._store_hold(), owner=self.tile_id,
                ):
                    if disk_budget_manager is not None and not keep:
                        disk_budget_manager.account_jpeg(len(data))
                    self.saved_at = time.monotonic()  # see save_cache
                else:
                    bump("local_cache_write_backpressure")
                return

        if not _atomic_write(target_path, data):
            if target_dir == self.lt_cache_dir:
                # EPERM = mount is read-only (NFS, NTFS, TCC). Back off 5 min.
                # Other failures = transient; use standard 30s interval.
                last_err = _atomic_write_last_errno.get(os.path.dirname(target_path))
                retry = 300.0 if last_err == errno.EPERM else _LT_CACHE_RETRY_INTERVAL
                if last_err == errno.EPERM:
                    log.error(
                        f"LT cache write denied (EPERM) at {target_dir} — "
                        "check NFS export options or filesystem permissions. "
                        f"Disabling LT writes for {retry:.0f}s."
                    )
                _lt_mark_unavailable(retry)
            return

        if target_dir == self.lt_cache_dir:
            bump('chunk_lt_write')
        elif target_dir == self.cache_dir and disk_budget_manager is not None:
            disk_budget_manager.account_jpeg(len(data))

    def _is_base_chunk(self):
        """Part of the low-zoom base (an image that feeds the base levels):
        kept for good, outside the JPEG budget."""
        return _is_base_zoom(self.zoom)

    def _store_hold(self):
        """How the chunk store holds this image until a saved level consumes
        it (B2): fetched for a read, written at its window's end; fetched by
        the prefetcher, dropped then unless its texture is in progress
        (``_texture_in_progress``). None, written at once: the switch is off.
        Kept images (the base) are written at once whatever this says."""
        if not _forget_saved_images or self._is_base_chunk():
            return None
        if getattr(self, "prefetch", False) and getattr(self, "tile_id", None):
            return chunk_store.HOLD_DROP
        return chunk_store.HOLD_PERSIST

    def save_cache(self, data=None):
        data = self.data if data is None else data
        if not data:
            return

        store = chunk_store.store_for(self.cache_dir)
        if store is not None:
            # Queued for the store's next batch and readable from its pending
            # map at once: no temp file, no rename, no probe index entry.
            if not disk_brake.writes_allowed():
                bump("local_cache_write_disk_brake")
                return
            keep = self._is_base_chunk()
            if not store.put(
                self.col, self.row, self.zoom, self.maptype, data, keep=keep,
                hold=self._store_hold(), owner=self.tile_id,
            ):
                bump("local_cache_write_backpressure")
                return
            if disk_budget_manager is not None and not keep:
                disk_budget_manager.account_jpeg(len(data))
        else:
            # Skip if the parent cache dir was nuked (e.g. diagnose temp cleanup).
            if not os.path.exists(self.cache_dir):
                log.debug(f"Cache directory gone for {self}, skipping save")
                return
            _chunk_cache_index.mark_write_pending(self.cache_path)
            if not _atomic_write(self.cache_path, data):
                return

            if disk_budget_manager is not None and not self._is_base_chunk():
                disk_budget_manager.account_jpeg(len(data))
        # When the image was written: its age when a saved texture or level
        # uses it sizes a write-behind window (storage_stats).
        self.saved_at = time.monotonic()
        # Bytes written by kind, beside the DDS cache's (in-place texture
        # plan, gate W): the imagery chunks.
        bump("cache_write_bytes_chunks", len(data))
        bump("cache_writes_chunks")
        if self.lt_cache_dir:
            if not _submit_bounded_cache_write(
                _lt_cache_write_executor,
                self._save_to_dir,
                self.lt_cache_dir,
                data,
                byte_count=len(data),
                kind="lt",
            ):
                bump("lt_cache_write_dropped")

    def _notify_ready(self):
        try:
            if tile_completion_tracker is not None and self.tile_id:
                tile_completion_tracker.notify_chunk_ready(self.tile_id, self)
        except Exception:
            pass  # Never block downloads

    def _build_tile_url(self, idx):
        """Build the provider URL/headers for attempt ``idx``.

        Returns ``(url, headers, server, apple_token_generation)``.  The Apple
        token generation is captured *before* the URL is rendered so a 403/410
        retry can rotate exactly the token it used.
        """

        server_num = idx % (len(self.serverlist))
        server = self.serverlist[server_num]

        if self.maptype.upper() == "APPLE":
            (
                apple_token,
                apple_version,
                apple_token_generation,
                _ready,
            ) = apple_token_service.snapshot()
        else:
            apple_token = apple_token_service.apple_token
            apple_version = apple_token_service.version
            apple_token_generation = apple_token_service.generation
        url, header = provider_urls.tile_url(
            self.maptype,
            self.col,
            self.row,
            self.zoom,
            server_num=server_num,
            apple_token=apple_token,
            apple_version=apple_version,
        )
        return url, header, server, apple_token_generation

    def begin_network_attempt(self, idx=0, timeout=None, max_attempts=None):
        """Prepare the next network attempt for this chunk.

        Returns a :class:`_NetworkRequest` describing the HTTP call to issue,
        or an :class:`_AttemptOutcome` when the chunk resolved without any
        network I/O (cache hit, cancellation, attempt budget exhausted).

        This performs no blocking I/O and no sleeping: any required backoff is
        reported through ``_NetworkRequest.delay`` so async callers can
        schedule it instead of occupying a thread.
        """

        if TRACE_READS:
            log.debug(f"Getting {self}")

        # Signal that download has started (not waiting in queue anymore)
        self.download_started.set()

        if is_shutdown_requested():
            self.cancel()
            return _AttemptOutcome(resolved=True)

        if self.get_cache():
            self.ready.set()
            self._notify_ready()
            return _AttemptOutcome(resolved=True)

        _max_attempts = max_attempts or MAX_TOTAL_ATTEMPTS

        # === TOTAL ATTEMPT LIMIT ===
        # Prevent infinite retries for persistent failures (network issues,
        # invalid responses, etc.) that don't return specific HTTP codes
        if self.attempt >= _max_attempts:
            log.warning(f"Chunk {self} exceeded {_max_attempts} total attempts, marking as permanently failed")
            self.permanent_failure = True
            self.failure_reason = "max_total_attempts"
            self.data = b''
            self.ready.set()
            bump('chunk_max_attempts_exhausted')
            self._notify_ready()
            return _AttemptOutcome(resolved=True)  # Stop worker retries

        if not self.starttime:
            self.starttime = time.time()
            if download_ledger.ENABLED:
                self._finer_in_hand = _finer_images_in_hand(self)

        url, header, server, apple_token_generation = self._build_tile_url(idx)
        self.url = url

        # === CANCELLATION CHECK ===
        # If the caller gave up waiting (Pass 2 timeout, budget exhausted, etc.),
        # abandon this download immediately to free the worker slot.
        if self.cancelled or is_shutdown_requested():
            log.debug(f"Chunk {self} cancelled before download attempt {self.attempt}")
            bump('chunk_cancelled_before_download')
            self.cancel()
            return _AttemptOutcome(resolved=True)  # Stop worker retries

        # Capped backoff: grows with attempts but maxes at 2 seconds
        # This prevents runaway delays when server is slow/throttling
        backoff_sleep = min(2.0, self.attempt / 10.0)
        self.attempt += 1

        # Read timeout = an in-flight read's wait + 1 s. No point keeping a
        # download alive longer than the caller is willing to wait.
        _http_timeout = timeout or (5, wait_bands.http_read_timeout_seconds())

        if TRACE_READS:
            log.debug(f"Requesting {self.url} ..")

        return _NetworkRequest(
            url=url,
            headers=header,
            timeout=_http_timeout,
            delay=backoff_sleep,
            server=server,
            idx=idx,
            apple_token_generation=apple_token_generation,
        )

    def finish_network_attempt(self, request, response=None, error=None):
        """Apply one HTTP result to this chunk.

        Exactly one of ``response``/``error`` is expected.  Returns an
        :class:`_AttemptOutcome`; the caller owns closing ``response`` and
        honouring ``retry_request``/``requeue_delay``.
        """

        if error is not None:
            return self._handle_attempt_error(request, error)

        status_code = response.status_code

        if self.maptype.upper() == "APPLE" and status_code in (403, 410):
            if not request.apple_retried:
                apple_token_service.reset_apple_maps_token(
                    expected_generation=request.apple_token_generation,
                    status_code=status_code,
                )
                url, header, server, generation = self._build_tile_url(request.idx)
                self.url = url
                return _AttemptOutcome(
                    retry_request=_NetworkRequest(
                        url=url,
                        headers=header,
                        timeout=request.timeout,
                        delay=0.0,
                        server=server,
                        idx=request.idx,
                        apple_token_generation=generation,
                        apple_retried=True,
                    ),
                )

        if status_code != 200:
            return self._handle_failed_status(request, response, status_code)

        try:
            data = response.content
        except Exception as err:
            return self._handle_attempt_error(request, err)

        if _provider_has_no_imagery(response):
            # Bing answers 200 with a 1 KB PNG and "X-VE-Tile-Info: no-tile"
            # where it has no imagery at this zoom. Asking again never
            # helps: fail the chunk for good so the lower-zoom fallbacks
            # fill it and healing does not keep re-requesting it.
            log.debug(f"Provider has no imagery for {self}")
            bump('chunk_no_imagery')
            self.permanent_failure = True
            self.failure_reason = "no_imagery"
            self.data = b''
            # Remembered by the chunk store, so the next session does not
            # ask for the open sea again (performance plan, item 3).
            if chunk_store.mark_no_imagery_path(self.cache_path):
                bump('chunk_no_imagery_stored')
            self.ready.set()
            self._notify_ready()
            return _AttemptOutcome(resolved=True)

        if data and _is_jpeg(data[:3]):
            if TRACE_READS:
                log.debug(f"Data for {self} is JPEG")
            self.data = data
        else:
            log.debug(f"Invalid JPEG for {self} (HTTP {status_code} "
                      f"content-type={response.headers.get('content-type', '?')} "
                      f"size={len(data) if data else 0})")
            bump('chunk_invalid_jpeg')
            self.data = b''

        bump('bytes_dl', len(self.data))
        _account_download(self, request)

        # starttime is wall-clock time (begin_network_attempt).
        self.fetchtime = time.time() - self.starttime if self.starttime else 0

        # Cache writers own an immutable bytes reference before consumers are
        # released, so completed tiles can safely drop Chunk.data immediately.
        cache_data = self.data
        if cache_data:
            if chunk_store.enabled():
                # Queuing for the store's batch writer is cheap: no hop
                # through the cache-writer pool.
                self.save_cache(data=cache_data)
            elif not _submit_bounded_cache_write(
                _cache_write_executor,
                _async_cache_write,
                self,
                cache_data,
                byte_count=len(cache_data),
                kind="local",
            ):
                self.save_cache(data=cache_data)

        # Signal ready after persistence owns its snapshot.
        self.ready.set()

        # Track slow downloads for visibility in stats
        try:
            duration_ms = int((self.fetchtime or 0) * 1000)
            if duration_ms > 5000:  # >5s is noteworthy
                bump('chunk_slow_download')
            if duration_ms > 15000:  # >15s is very slow
                bump('chunk_very_slow_download')
        except Exception:
            pass

        # Notify tile completion tracker (for predictive DDS generation)
        # MUST happen before async cache write to ensure in-memory data capture
        self._notify_ready()

        return _AttemptOutcome(resolved=True)

    def _handle_failed_status(self, request, response, status_code):
        log.warning(
            f"Failed with status {status_code} to get chunk {self}"
            + (" on server " + request.server
               if self.maptype.upper() in MAPTYPES_WITH_SERVER else "")
            + "."
        )
        bump_many({f"http_{status_code}": 1, "req_err": 1})

        # Check if this is a permanent failure
        if status_code in PERMANENT_FAILURE_CODES:
            log.info(f"Chunk {self} permanently failed with {status_code}, marking as failed")
            self.permanent_failure = True
            self.failure_reason = str(status_code)
            self.data = b''  # Empty data
            self.ready.set()  # Mark as ready (with no data) to unblock waiters
            bump(f'chunk_permanent_fail_{status_code}')
            # Notify tile completion tracker even on failure
            # This allows DDS prebuild to proceed with available chunks
            # (fallbacks will be applied during build for failed chunks)
            self._notify_ready()
            return _AttemptOutcome(resolved=True)  # Stop worker retries

        requeue_delay = 0.0

        # Check if transient failure has exceeded max retries
        if status_code in TRANSIENT_FAILURE_CODES:
            self.retry_count += 1
            max_retries = MAX_TRANSIENT_RETRIES.get(status_code, 5)
            if self.retry_count >= max_retries:
                log.warning(f"Chunk {self} exceeded {max_retries} retries for {status_code}, giving up")
                self.permanent_failure = True
                self.failure_reason = f"{status_code}_max_retries"
                self.data = b''
                self.ready.set()
                bump(f'chunk_transient_fail_{status_code}_exhausted')
                # Notify tile completion tracker even on exhausted retries
                self._notify_ready()
                return _AttemptOutcome(resolved=True)
            # Back off for all transient failures, not only rate limits.
            requeue_delay = min(10.0, 0.5 * (2 ** min(self.retry_count, 5)))
            if status_code == 429:
                log.debug(f"Rate limited, backing off for {requeue_delay}s (attempt {self.retry_count}/{max_retries})")
                bump('chunk_rate_limited')
            else:
                log.debug(f"Transient error {status_code}, backing off for {requeue_delay}s (attempt {self.retry_count}/{max_retries})")
            bump(f'chunk_transient_fail_{status_code}_retry')

        err = get_stat("req_err")
        if err > 50:
            ok = get_stat("req_ok")
            error_rate = err / ( err + ok )
            if error_rate >= 0.10:
                log.error(f"Very high network error rate detected : {error_rate * 100 : .2f}%")
                log.error(f"Check your network connection, DNS, maptype choice, and firewall settings.")
                # Enhanced circuit breaker: reduce wait times on severe error rates
                if error_rate >= 0.25:
                    log.warning("Severe error rate (>=25%%) detected, consider checking configuration")
        return _AttemptOutcome(requeue_delay=requeue_delay)

    def _handle_attempt_error(self, request, error):
        # Cancellation is a deliberate outcome, never a transport failure:
        # no warning, no backoff and no resubmission.
        if isinstance(error, BrokerCancelledError) or self.cancelled:
            log.debug(f"Chunk {self} download cancelled: {error}")
            self.cancel()
            return _AttemptOutcome(resolved=True)

        if isinstance(error, BrokerShutdownError):
            _reset_http2_client()
            backoff = min(5.0, 0.5 * (2 ** min(self.attempt, 4)))
            log.warning(
                "Shared HTTP/2 broker became unavailable for %s; "
                "reconnecting after %.1fs",
                self,
                backoff,
            )
            return _AttemptOutcome(requeue_delay=backoff)

        if isinstance(error, (requests.exceptions.ConnectionError,
                              requests.exceptions.Timeout,
                              BrokerTimeoutError)):
            # A request that never left the broker queue did not reach the
            # provider (local saturation or a lost request): retry it soon
            # instead of backing off as for a provider failure.
            # _profiled_http_get re-raises broker timeouts as requests
            # Timeouts, so the cause is checked too.
            if isinstance(_broker_timeout_of(error), BrokerQueueTimeoutError):
                bump("chunk_broker_queue_timeout")
                log.warning(f"{self} expired in the broker queue; retrying")
                return _AttemptOutcome(requeue_delay=0.25)
            if (
                isinstance(error, BrokerTimeoutError)
            ):
                self.broker_timeout_count += 1
            _note_broker_timeout(self, request, error)
            if (
                isinstance(error, BrokerTimeoutError)
                and self.broker_timeout_count
                >= MAX_BROKER_TIMEOUT_ATTEMPTS
            ):
                self.permanent_failure = True
                self.failure_reason = "broker_timeout"
                self.data = b''
                self.ready.set()
                unanswered_chunks.note(self)
                self._notify_ready()
                bump("chunk_broker_timeout_exhausted")
                log.warning(
                    "%s exceeded %d broker timeout attempts; using fallback",
                    self,
                    MAX_BROKER_TIMEOUT_ATTEMPTS,
                )
                return _AttemptOutcome(resolved=True)
            backoff = min(10.0, 0.5 * (2 ** min(self.attempt, 5)))
            log.warning(f"{self} connection/timeout error (attempt {self.attempt}), "
                        f"backoff {backoff:.1f}s: {error}")
            return _AttemptOutcome(requeue_delay=backoff)

        if not isinstance(
            error,
            (BrokerError, requests.exceptions.RequestException),
        ):
            log.warning(
                "Failed to get chunk %s on server %s. Err: %s: %s URL: %s",
                self,
                request.server,
                type(error).__name__,
                error,
                self.url,
            )
            return _AttemptOutcome()

        # Transport and protocol failures (connection resets, GOAWAY, broker
        # protocol errors) used to be resubmitted with no delay, which burned
        # every attempt within a second while the connection recovered.
        backoff = min(5.0, 0.25 * (2 ** min(self.attempt, 4)))
        bump("chunk_transport_error_backoff")
        log.warning(
            "Failed to get chunk %s on server %s (attempt %d), backoff "
            "%.2fs. Err: %s: %s URL: %s",
            self,
            request.server,
            self.attempt,
            backoff,
            type(error).__name__,
            error,
            self.url,
        )
        return _AttemptOutcome(requeue_delay=backoff)

    @profiled_stage("chunk.resolve")
    def get(self, idx=0, session=requests, timeout=None, max_attempts=None):
        prepared = self.begin_network_attempt(
            idx=idx, timeout=timeout, max_attempts=max_attempts
        )
        if isinstance(prepared, _AttemptOutcome):
            return prepared.resolved

        request = prepared
        while True:
            if request.delay > 0:
                time.sleep(request.delay)
                request.delay = 0.0

            resp = None
            error = None
            try:
                resp = _profiled_http_get(
                    session, request.url, request.headers, request.timeout, self
                )
            except Exception as err:
                error = err

            try:
                outcome = self.finish_network_attempt(request, resp, error)
            finally:
                if resp is not None:
                    resp.close()

            if outcome.retry_request is not None:
                request = outcome.retry_request
                continue
            if outcome.requeue_delay > 0:
                time.sleep(outcome.requeue_delay)
            return outcome.resolved

    def close(self):
        """Release all references held by this Chunk so its memory can be reclaimed."""

        # Release image buffer if we created one
        if hasattr(self, 'img') and self.img is not None:
            try:
                # AoImage instances have a close() that frees underlying C memory
                if hasattr(self.img, "close"):
                    self.img.close()
            finally:
                self.img = None

        # Remove raw JPEG bytes
        self.data = None

    def add_settled_callback(self, callback):
        run_now = False
        with self._settled_callbacks_lock:
            if self._settled:
                run_now = True
            else:
                self._settled_callbacks.append(callback)
        if run_now:
            callback(self)

    def mark_settled(self):
        with self._settled_callbacks_lock:
            if self._settled:
                return
            self._settled = True
            callbacks, self._settled_callbacks = (
                self._settled_callbacks,
                [],
            )
        for callback in callbacks:
            try:
                callback(self)
            except Exception:
                log.exception("Chunk settlement callback failed")

    def reset_for_retry(self):
        """Reset a settled, inactive chunk so only its logical hole is retried."""
        if self.in_queue or self.in_flight:
            return False
        self.cancelled = False
        self.permanent_failure = False
        self.failure_reason = None
        self.data = None
        self.url = None
        self.attempt = 0
        self.retry_count = 0
        self.broker_timeout_count = 0
        self._broker_request_id = None
        # The stall cap's marks are for one download cycle.
        self._stall_kept = False
        self._read_wait_since = None
        self.ready.clear()
        self.download_started.clear()
        with self._settled_callbacks_lock:
            self._settled = False
            self._settled_callbacks.clear()
        return True

    def release_after_deadline(self):
        """Stop waiting for this chunk without discarding a started download.

        A request that already left the local queue is left to finish so its
        bytes reach the cache for the next read or a healing pass; cancelling
        it would throw away a download that is usually moments from done.
        Work that has not started is cancelled to free its queue slot, and
        ``revive_if_abandoned`` re-arms it when the rows are requested again.
        """
        if self.ready.is_set() or self.cancelled:
            return
        if getattr(self, "_stall_kept", False):
            # A read stopped waiting for it under the stall cap: its download
            # goes on into the cache as it was, in backoff too.
            return
        on_wire = bool(self._broker_request_id) or (
            self.in_flight and _get_http2_client() is None
        )
        if self.download_started.is_set() and on_wire:
            # Nobody waits for it now: any retry goes at background priority
            # so it cannot crowd out the next live read.
            if self.priority is None or self.priority < PRIORITY_PREFETCH:
                self.priority = PRIORITY_PREFETCH
            self.prefetch = True
            bump('chunk_deadline_left_in_flight')
            return
        # Queued locally, waiting for broker capacity or in retry backoff:
        # nothing is on the wire yet, so free the slot.
        self.cancel()

    def revive_if_abandoned(self):
        """Re-arm a chunk whose download was cancelled before producing data.

        Cancellation marks a chunk ready with empty data so waiters unblock;
        without this, a chunk cancelled at one read's deadline stayed a hole
        for every later read of the same tile.
        """
        if (
            not self.cancelled
            or self.permanent_failure
            or self.data
            or not self.ready.is_set()
        ):
            return False
        return self.reset_for_retry()

    def cancel(self):
        """Cancel this chunk's download.

        Sets the cancelled flag so the worker abandons retries and frees
        its slot.  Also sets ready (with empty data) so any other waiter
        unblocks immediately instead of hanging.
        """
        if self.cancelled:
            return  # Already cancelled
        self.cancelled = True
        request_id = self._broker_request_id
        if request_id:
            broker = _get_http2_client()
            if broker is not None:
                broker.cancel(request_id)
        # Unblock any thread waiting on ready (e.g. other mipmap builders)
        if not self.ready.is_set():
            if not self.data:
                self.data = b''
            self.ready.set()
        log.debug(f"Chunk {self} cancelled")
        bump('chunk_cancelled')


# A level of this many images or fewer is built whole on its first partial
# read (Tile._whole_level_first_read; OrthoStreamXP gap plan, IN-2).
SMALL_LEVEL_MAX_IMAGES = 16
# Live reads at least this long count as waits by level and by what the
# prefetch ledger knew of the tile (Tile._note_live_wait).
LIVE_WAIT_MIN_US = 50_000
# Upper bounds, in seconds, of the buckets of a level-0 open's read time
# (``mm0_open_read_ms_b0`` .. ``_b5``; the last holds longer ones).
MM0_OPEN_READ_BUCKETS_S = (0.1, 0.3, 1.0, 3.0, 10.0)

# What the last live read on this thread was served as, for the read trace:
# ``(served, built, band)``, set by Tile._read_dds_bytes_budgeted and taken
# by autoortho_fuse's read() with read_outcome_pop(). ``served`` is
# ``real``, ``standin`` or ``flat`` (Tile._served_kind), ``header`` for a
# header chunk, None for a read of no level; ``built`` whether its bytes were
# all built when it arrived; ``band`` its wait band (None: none).
_read_outcome = threading.local()


def read_outcome_pop():
    """This thread's last live read outcome (see ``_read_outcome``), or None.

    Clears it, so a read answered elsewhere (a cache file, a fallback) never
    carries an older read's outcome.
    """
    outcome = getattr(_read_outcome, "v", None)
    _read_outcome.v = None
    return outcome


class MipmapBuildCoordinator:
    """Coordinate full and row-scoped mipmap builds without holding I/O locks."""

    IDLE = "idle"
    PARTIAL_BUILDING = "partial_building"
    FULL_BUILDING = "full_building"
    COMPLETE = "complete"
    CLOSED = "closed"

    def __init__(self, total_rows):
        self.total_rows = max(1, int(total_rows))
        self.state = self.IDLE
        self.covered_rows = set()
        self._inflight_rows = set()
        self._revision = 0
        self._condition = threading.Condition()

    def begin_partial(self, start_row, end_row, deadline):
        requested = set(range(start_row, end_row + 1))
        with self._condition:
            while True:
                if self.state == self.CLOSED:
                    return "closed", None
                if requested <= self.covered_rows:
                    return "covered", self._revision
                if (
                    self.state != self.FULL_BUILDING
                    and not requested.intersection(self._inflight_rows)
                ):
                    self._inflight_rows.update(requested)
                    self.state = self.PARTIAL_BUILDING
                    return "build", self._revision
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "timeout", None
                self._condition.wait(timeout=remaining)

    def can_commit_partial(self, revision):
        with self._condition:
            return (
                self.state != self.CLOSED
                and self.state != self.COMPLETE
                and revision == self._revision
            )

    def covered_snapshot(self):
        with self._condition:
            return frozenset(self.covered_rows)

    def uncovered_span(self, start_row, end_row):
        """``(first, last)`` of ``start_row`` .. ``end_row`` without the
        built rows at either end, or None when all of them are built."""
        with self._condition:
            covered = self.covered_rows
            while start_row <= end_row and start_row in covered:
                start_row += 1
            while end_row >= start_row and end_row in covered:
                end_row -= 1
        return None if start_row > end_row else (start_row, end_row)

    def finish_partial(self, start_row, end_row, revision, success):
        rows = set(range(start_row, end_row + 1))
        with self._condition:
            self._inflight_rows.difference_update(rows)
            if success and revision == self._revision:
                self.covered_rows.update(rows)
            if self.state == self.PARTIAL_BUILDING:
                if len(self.covered_rows) >= self.total_rows:
                    self.state = self.COMPLETE
                elif self._inflight_rows:
                    self.state = self.PARTIAL_BUILDING
                else:
                    self.state = self.IDLE
            self._condition.notify_all()

    def begin_full(self, deadline):
        with self._condition:
            while self.state == self.FULL_BUILDING:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "timeout", None
                self._condition.wait(timeout=remaining)
            if self.state == self.CLOSED:
                return "closed", None
            if self.state == self.COMPLETE:
                return "complete", self._revision
            self._revision += 1
            self.state = self.FULL_BUILDING
            return "build", self._revision

    def finish_full(self, revision, success):
        with self._condition:
            if revision == self._revision:
                if success:
                    self.covered_rows = set(range(self.total_rows))
                    self.state = self.COMPLETE
                else:
                    self.state = (
                        self.PARTIAL_BUILDING
                        if self._inflight_rows
                        else self.IDLE
                    )
            self._condition.notify_all()

    def uncover(self, rows):
        """Mark rows as needing a rebuild without invalidating other builds."""
        with self._condition:
            if self.state == self.CLOSED:
                return
            self.covered_rows.difference_update(int(row) for row in rows)
            if (
                self.state == self.COMPLETE
                and len(self.covered_rows) < self.total_rows
            ):
                self.state = (
                    self.PARTIAL_BUILDING
                    if self._inflight_rows
                    else self.IDLE
                )
            self._condition.notify_all()

    def restore_coverage(self, rows):
        with self._condition:
            if self.state == self.CLOSED:
                return
            self.covered_rows.update(
                row
                for row in rows
                if 0 <= int(row) < self.total_rows
            )
            if len(self.covered_rows) >= self.total_rows:
                self.state = self.COMPLETE
            self._condition.notify_all()

    def close(self):
        with self._condition:
            self._revision += 1
            self.state = self.CLOSED
            self._inflight_rows.clear()
            self._condition.notify_all()


class SourceLease:
    """Own immutable source bytes while a native or Python builder consumes them."""

    def __init__(self, tile, sources):
        self._tile = tile
        self.sources = tuple(source for source in sources if source)
        self._closed = False
        with tile._source_lease_lock:
            tile._source_lease_count += 1
            profile_gauge(
                "tile.source_leases",
                tile._source_lease_count,
            )

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.sources = ()
        tile = self._tile
        self._tile = None
        with tile._source_lease_lock:
            tile._source_lease_count = max(
                0,
                tile._source_lease_count - 1,
            )
            remaining = tile._source_lease_count
            profile_gauge("tile.source_leases", remaining)
        if remaining == 0:
            tile._release_completed_sources()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False


class Tile(object):
    row = -1
    col = -1
    maptype = None
    zoom = -1
    min_zoom = 12
    width = 16
    height = 16
    baseline_zl = 12

    priority = -1
    #tile_condition = None
    _lock = None
    ready = None 

    chunks = None
    cache_file = None
    dds = None

    refs = None

    imgs = None

    # The header chunk built the base level with missing imagery: the next
    # read that needs the base builds it again with its own wait, once
    # (``_rebuild_header_base``).
    _header_painted_base = False

    # Maximum fallback chunks per tile to prevent unbounded memory growth
    # Fallback chunks are shared parent chunks used when child chunks fail
    _FALLBACK_POOL_MAX_SIZE = 100

    def __init__(self, col, row, maptype, zoom, min_zoom=0, priority=0,
            cache_dir=None, max_zoom=None):
        self.row = int(row)
        self.col = int(col)
        self.maptype = maptype
        self.tilename_zoom = int(zoom)
        self.chunks = {}
        self.ready = threading.Event()
        self._lock = threading.RLock()
        self._dds_write_lock = threading.Lock()  # Protects DDS buffer writes (gen_mipmaps, databuffer)
        self._mipmap_build_locks = {}  # Per-mipmap build serialization
        self._mipmap_build_locks_guard = threading.Lock()  # Protects the dict above
        self._mipmap_builds = {}
        self._mipmap_builds_guard = threading.Lock()
        self._source_lease_lock = threading.Lock()
        self._source_lease_count = 0
        self.refs = 0
        # Background level builds that hold this tile (level_builder.py).
        # Eviction skips a held tile, and unlike ``refs`` a hold is not an
        # open: the prefetcher and the reopen logic read ``refs`` as X-Plane's.
        # Changed under the tile cache's lock.
        self._build_holds = 0
        self.imgs = {}
        self._imgs_order = []  # Track insertion order for LRU eviction
        self._img_sizes = {}
        # Composition provenance of a cached complete mm0 image, so crops
        # served from it report the sources they were actually built from.
        self._cached_mm0_sources = None
        self._cached_image_bytes = 0
        try:
            self._image_cache_limit_bytes = max(
                0,
                int(
                    float(
                        getattr(
                            CFG.autoortho,
                            "tile_image_cache_mb",
                            96,
                        )
                    )
                    * 1048576
                ),
            )
        except (TypeError, ValueError):
            self._image_cache_limit_bytes = 96 * 1048576

        self.bytes_read = 0
        self.lowest_offset = 99999999
        # Where X-Plane's reads of this open ended, to tell the level a read
        # wants from bytes it only reads in passing (see read_pattern).
        self._read_cursor = read_pattern.ReadCursor()
        # The level X-Plane last showed it wants (None before any such read).
        self._last_wanted_mip = None
        # Band of the latest read (wait_bands), for download priorities.
        self._read_band = None

        # Track if tile was pre-populated by aopipeline (all mipmaps built at once)
        # When True, the "bytes_read" warning is not applicable because X-Plane
        # may only need small mipmaps even though we populated everything
        self._prepopulated = False
        
        # Track when this tile was first requested for accurate tile creation time stats
        self.first_request_time = None
        # Track if tile completion has been reported (to avoid double-counting)
        self._completion_reported = False
        # Tile-level time budget - shared across all mipmap builds for this tile
        # This ensures the budget limits the ENTIRE tile processing, not per-mipmap
        self._tile_time_budget = None
        self._fallback_time_budget = None
        self._time_budget_lock = threading.Lock()
        
        # === SHARED FALLBACK CHUNK POOL ===
        # When multiple chunks fail and need the same parent chunk at a lower zoom,
        # we share the download instead of fetching it multiple times.
        # Key: (col, row, zoom) -> Chunk object
        # Example: 4 ZL16 chunks that all need (2,2,ZL15) share one download.
        self._fallback_chunk_pool = {}
        self._fallback_pool_lock = threading.Lock()
        
        # Track if lazy mipmap building has been triggered for this tile
        # This prevents repeated attempts after the first failure triggers a lazy build
        self._lazy_build_attempted = False
        
        # Track if aopipeline live build has been attempted for this tile
        # This prevents repeated attempts - if aopipeline fails once, use progressive path
        # Reset when tile is closed for potential reuse
        self._aopipeline_attempted = False
        
        # === PREFETCH-TO-LIVE TRANSITION TRACKING ===
        # When X-Plane requests a tile that's being prefetched, we transition
        # to "live" mode: apply time budget, boost chunk priorities
        self._is_live = False                           # True when X-Plane requests via FUSE
        self._fallback_warm_requested = False
        # Mipmaps above 0 whose pixels include missing color. They are never
        # persisted and are rebuilt when the texture is opened again.
        self._green_mipmaps = set()
        # Mipmaps above 0 with pixels stretched from a coarser level, and the
        # same for the images in ``imgs``. For the statistics only.
        self._standin_mipmaps = set()
        self._standin_images = set()
        self._live_transition_event = None              # Event to signal transition
        self._active_streaming_builder = None           # Reference for transition coordination
        
        # === DYNAMIC DDS CACHE UPGRADE HINT ===
        # Set by DynamicDDSCache.load() when a lower-ZL cached DDS exists that
        # can be upgraded via mipmap shifting instead of a full rebuild.
        # Tuple of (old_dds_path, old_metadata) or None.
        self._dds_upgrade_available = None
        
        # === DDS HEALING STATE ===
        # Set by DynamicDDSCache.load() when a cached DDS has missing or fallback chunks.
        self._dds_needs_healing = False
        self._dds_missing_indices = []
        self._dds_fallback_indices = []
        self._dds_coverage_revision = 0
        
        # === DDS ZL DOWNGRADE HINT ===
        # Set by DynamicDDSCache.load() when a higher-ZL cached DDS exists.
        self._dds_downgrade_available = None

        # === DDS INCREMENTAL PERSISTENCE HINT ===
        # Set by DynamicDDSCache.load() when loading a partially-built DDS.
        # Contains a set of mipmap indices that have real data on disk, or
        # None when all mipmaps are populated (v2 compat / full DDS).
        self._dds_populated_mipmaps = None
        self._dds_persisted = False
        self._dds_persistence_accepted = False
        
        # === BATCH-TO-STREAMING DATA REUSE ===
        # When batch aopipeline collects data but fails (ratio below threshold),
        # store the collected data for streaming builder to reuse
        self._last_collected_jpegs = None               # List of JPEG bytes (None for missing)
        self._last_collected_ratio = None               # Ratio of available chunks
        self._last_collected_missing = None             # List of missing chunk indices

        # Closed flag: set by close() so external holders
        # (BackgroundDDSBuilder, TileCompletionTracker) can detect
        # evicted tiles and skip stale work.
        self._closed = False
        self._read_ahead_state = {}
        self._read_ahead_lock = threading.Lock()

        self._predictive_complete_at = None
        self._prefetch_eta_at_promotion = None
        self._prefetch_exact_coverage_at_promotion = 0.0
        self._effective_target_reported = False
        self._degraded_provenance_logged = False
        self._persisted_exact_rows = set()
        self._exact_row_enqueue_failed = set()
        # Zooms whose rest of level was queued on a live read (see
        # _read_ahead_level).
        self._read_ahead_zooms = set()
        # Levels being built ahead, by mipmap (RowAheadScheduler; changed
        # under its lock).
        self._row_ahead_jobs = {}
        # The DDS cache metadata last applied, and its file's stat signature
        # (see _dds_cache_metadata).
        self._dds_meta_signature = None
        self._dds_meta_cached = None
        self._partial_restore_attempted = False
        self._exact_row_states = {}
        self._exact_row_lock = threading.Lock()
        self._future_healing_rows = set()
        # Degraded rows whose healing found no prefetch capacity; retried on
        # later reads instead of being dropped.
        self._deferred_healing_manifests = {}

        #self.tile_condition = threading.Condition()
        if min_zoom:
            self.min_zoom = int(min_zoom)


        if cache_dir:
            self.cache_dir = cache_dir
        else:
            self.cache_dir = CFG.paths.cache_dir


        # Set max zoom level - if not specified, use original tile zoom (no capping)
        self.max_zoom = int(max_zoom) if max_zoom is not None else self.tilename_zoom
        # Hack override maptype
        #self.maptype = "BI"

        self.ready.clear()

        if not priority:
            self.priority = zoom

        if not os.path.isdir(self.cache_dir):
            os.makedirs(self.cache_dir)

        if CFG.pydds.compressor.upper() == "ISPC":
            use_ispc=True
        else:
            use_ispc=False

        # TODO VRAM usage optimization only getting the max ZL of the zone instead of the default max zoom
        # This is very time consuming while loading flight, left commented out for now
        # self.actual_max_zoom = self._detect_available_max_zoom()
        self.tilezoom_diff = self.tilename_zoom - self.max_zoom

        if self.tilezoom_diff >= 0:

            self.chunks_per_row = self.width >> self.tilezoom_diff
            self.chunks_per_col = self.height >> self.tilezoom_diff
        else:
            self.chunks_per_row = self.width << (-self.tilezoom_diff)
            self.chunks_per_col = self.height << (-self.tilezoom_diff)


        if self.tilezoom_diff < 0:
            if self.tilezoom_diff < -1:
                raise ValueError(f"Tilezoom_diff is {self.tilezoom_diff} which is less than -1, which is not supported by X-Plane.")
            self.max_mipmap = 5 # Enforce a maximum of 5 mipmaps (8192 -> 256 max)
        else:
            self.max_mipmap = 4 # Enforce a maximum of 4 mipmaps (4096 -> 256 max)

        self.chunks_per_row = max(1, self.chunks_per_row)
        self.chunks_per_col = max(1, self.chunks_per_col)

        dds_width = self.chunks_per_row * 256
        dds_height = self.chunks_per_col * 256
        self._mm0_provenance = pydds.MipmapProvenanceGrid(
            self.chunks_per_row,
            self.chunks_per_col,
        )
        self._mm0_rows = RowStateCoordinator(self.chunks_per_col)
        self._loaded_mm0_manifests = {}
        log.debug(f"Creating DDS at original size: {dds_width}x{dds_height} (ZL{self.max_zoom})")
            
        self.dds = pydds.DDS(dds_width, dds_height, ispc=use_ispc,
                dxt_format=CFG.pydds.format)

        self.id = f"{row}_{col}_{maptype}_{self.tilename_zoom}"

    @property
    def base_mipmap(self):
        """The coarsest level built from its own images (``_base_level``).
        Coarser ones are halved from it; ``max_mipmap`` still counts every
        level above 256 px (wait bands, admission)."""
        return _base_level(self)

    def __lt__(self, other):
        return self.priority < other.priority

    def __repr__(self):
        return f"Tile({self.col}, {self.row}, {self.maptype}, {self.tilename_zoom}, min_zoom={self.min_zoom}, max_zoom={self.max_zoom}, max_mm={self.max_mipmap})"

    def _get_mipmap_build_lock(self, mipmap):
        """Get or create a per-mipmap build lock for serialization."""
        with self._mipmap_build_locks_guard:
            if mipmap not in self._mipmap_build_locks:
                self._mipmap_build_locks[mipmap] = threading.Lock()
            return self._mipmap_build_locks[mipmap]

    def _get_mipmap_build_coordinator(self, mipmap):
        with self._mipmap_builds_guard:
            coordinator = self._mipmap_builds.get(mipmap)
            if coordinator is None:
                height_px = max(4, int(self.dds.height) >> mipmap)
                coordinator = MipmapBuildCoordinator(
                    max(1, height_px // 256)
                )
                self._mipmap_builds[mipmap] = coordinator
            return coordinator

    def _source_lease(self, sources):
        return SourceLease(self, sources)

    @staticmethod
    def _provenance_from_name(name):
        mapping = {
            "lower_zl_cache": pydds.MipmapProvenance.LOWER_ZL_CACHE,
            "lower_mipmap_memory": (
                pydds.MipmapProvenance.LOWER_MIPMAP_MEMORY
            ),
            "cascade_network_fallback": (
                pydds.MipmapProvenance.CASCADE_NETWORK_FALLBACK
            ),
        }
        return mapping.get(name, pydds.MipmapProvenance.UNKNOWN)

    def _set_mm0_provenance(self, indices, source):
        self._mm0_provenance.set_indices(indices, source)

    def _set_mm0_chunk_provenance(self, chunk, source):
        grid = self.chunks.get(self.max_zoom)
        if grid is None:
            return
        index = (
            (int(chunk.row) - int(grid.row)) * int(grid.width)
            + int(chunk.col)
            - int(grid.col)
        )
        self._mm0_provenance.set_index(index, source)

    def _make_mm0_row_results(
        self,
        compressed_data,
        source_manifest,
        *,
        start_row=0,
        generation=None,
    ):
        data = bytes(compressed_data)
        sources = bytes(source_manifest)
        if len(sources) % self.chunks_per_row:
            raise ValueError("mipmap-zero source manifest is not row aligned")
        row_count = len(sources) // self.chunks_per_row
        if row_count <= 0:
            raise ValueError("mipmap-zero source manifest is empty")
        if len(data) % row_count:
            raise ValueError("compressed mipmap-zero data is not row aligned")
        row_bytes = len(data) // row_count
        if generation is None:
            generation = self._mm0_rows.next_generation()
        results = []
        for relative_row in range(row_count):
            row_index = int(start_row) + relative_row
            data_start = relative_row * row_bytes
            source_start = relative_row * self.chunks_per_row
            row_data = data[data_start:data_start + row_bytes]
            manifest = RowBuildManifest.create(
                tile_id=self.id,
                target_zoom=self.max_zoom,
                mipmap=0,
                row_index=row_index,
                build_generation=generation,
                sources=sources[
                    source_start:source_start + self.chunks_per_row
                ],
                compressed_data=row_data,
            )
            results.append(CompressedRowResult(row_data, manifest))
        return tuple(results)

    def _make_mm0_results_from_dds(
        self,
        dds_bytes,
        source_manifest,
        *,
        generation=None,
    ):
        mm0 = self.dds.mipmap_list[0]
        compressed = bytes(dds_bytes)[mm0.startpos:mm0.endpos]
        if len(compressed) != mm0.length:
            raise ValueError("DDS does not contain a complete mipmap zero")
        return self._make_mm0_row_results(
            compressed,
            source_manifest,
            generation=generation,
        )

    def _commit_mm0_rows(self, results, installer, *, preserve_served=False):
        results = tuple(results)
        installed = []

        def install_with_lock(committed):
            with self._dds_write_lock:
                installer(committed)
                installed.extend(committed)

        if not self._mm0_rows.commit(
            results, install_with_lock, preserve_served=preserve_served
        ):
            return False
        for result in installed:
            self._mm0_provenance.set_row(
                result.manifest.row_index,
                result.manifest.sources,
            )
        self._sync_mm0_manifest_state()
        if preserve_served:
            self._queue_partial_rows(installed)
        return True

    def _sync_mm0_manifest_state(self):
        missing = []
        fallback = []
        for row_index, manifest in self._mm0_rows.manifests().items():
            base = row_index * self.chunks_per_row
            missing.extend(base + index for index in manifest.missing_indices)
            fallback.extend(base + index for index in manifest.fallback_indices)
        with self._lock:
            self._dds_missing_indices = sorted(set(missing))
            self._dds_fallback_indices = sorted(set(fallback))
            self._dds_needs_healing = bool(missing or fallback)

    def _mm0_manifest_rows(self):
        return self._mm0_rows.manifests()

    def restore_partial_dds_cache(self):
        if self._partial_restore_attempted or dynamic_dds_cache is None:
            return bool(self._persisted_exact_rows)
        self._partial_restore_attempted = True
        metadata = dynamic_dds_cache.load_metadata(
            self.id,
            self.max_zoom,
            self,
        )
        if not metadata:
            return False
        self._restore_provenance_from_metadata(metadata)
        self._load_partial_dds_rows(metadata)
        return bool(self._persisted_exact_rows)

    def _dds_cache_metadata(self):
        """This tile's DDS cache metadata, applied to the tile when it changed.

        X-Plane reads a texture in 64 KB pieces, 683 of them for an 8192 px
        one, and each used to parse the metadata again and re-apply its
        provenance and saved rows: Python work under the GIL that made reads
        crawl with many textures open. The file's stat signature now says
        whether anything changed since this tile last applied it (its own
        saves change it too, about once per row).
        """
        signature = dynamic_dds_cache.metadata_signature(self.id, self.max_zoom, self)
        if signature is not None and signature == self._dds_meta_signature:
            bump("dds_metadata_unchanged")
            return self._dds_meta_cached
        meta = dynamic_dds_cache.load_metadata(self.id, self.max_zoom, self)
        self._restore_provenance_from_metadata(meta or {})
        self._load_partial_dds_rows(meta)
        self._dds_meta_signature = signature
        self._dds_meta_cached = meta
        return meta

    def _restore_provenance_from_metadata(self, metadata):
        try:
            self._loaded_mm0_manifests = manifests_from_dict(
                (metadata or {})["mm0_manifest"],
                tile_id=self.id,
            )
        except (KeyError, TypeError, ValueError):
            self._loaded_mm0_manifests = {}

    def schedule_exact_prefetch_row(self, row_index):
        row_index = int(row_index)
        if not _get_bool_config(
            CFG.autoortho,
            "persist_partial_dds_cache",
            _persist_partial_dds,
        ):
            return False
        if row_index in self._persisted_exact_rows:
            return True
        grid = self._get_chunk_grid(self.max_zoom)
        chunks = grid.ensure_rows(row_index, row_index)
        if (
            len(chunks) != grid.width
            or not all(chunk.ready.is_set() and chunk.data for chunk in chunks)
        ):
            return False
        with self._exact_row_lock:
            if self._exact_row_states.get(row_index) in {
                "build_queued",
                "building",
                "persisted",
            }:
                return True
            if not _exact_row_capacity.acquire(blocking=False):
                return False
            self._exact_row_states[row_index] = "build_queued"
        global _exact_row_executor
        with _exact_row_executor_lock:
            if _exact_row_executor is None:
                _exact_row_executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=2,
                    thread_name_prefix="ExactDDSRow",
                )
            executor = _exact_row_executor
        try:
            future = executor.submit(
                self._run_exact_prefetch_row,
                row_index,
            )
            future.add_done_callback(
                lambda completed, row=row_index: (
                    self._cancel_queued_exact_row(row)
                    if completed.cancelled()
                    else None
                )
            )
            return True
        except Exception:
            with self._exact_row_lock:
                self._exact_row_states[row_index] = "unbuilt"
            _exact_row_capacity.release()
            return False

    def _cancel_queued_exact_row(self, row_index):
        with self._exact_row_lock:
            if self._exact_row_states.get(row_index) != "build_queued":
                return
            self._exact_row_states[row_index] = "unbuilt"
        _exact_row_capacity.release()

    def exact_rows_in_flight(self):
        """Rows queued for an exact build, building, or built and not saved.

        A prefetch pass keeps its lease while this is above zero, so closing
        the tile does not throw away the row builds it just queued.
        """
        with self._exact_row_lock:
            return sum(
                1
                for state in self._exact_row_states.values()
                if state in ("build_queued", "building")
            )

    def _run_exact_prefetch_row(self, row_index):
        try:
            if self._closed or is_shutdown_requested():
                # Leave no row behind in "build_queued": it would count as in
                # flight for good and keep a prefetch lease alive.
                with self._exact_row_lock:
                    if self._exact_row_states.get(row_index) in (
                        "build_queued",
                        "building",
                    ):
                        self._exact_row_states[row_index] = "unbuilt"
                return
            with self._exact_row_lock:
                self._exact_row_states[row_index] = "building"
            if self._mm0_rows.state(row_index) in {
                RowState.SERVED_EXACT,
                RowState.SERVED_DEGRADED,
                RowState.SERVED_MISSING,
            }:
                success = self._build_future_exact_row(row_index)
            else:
                mm = self.dds.mipmap_list[0]
                row_bytes = mm.length // self.chunks_per_col
                success = self._try_native_partial_mipmap_build(
                    0,
                    row_index,
                    row_index,
                    row_bytes,
                    priority=PRIORITY_PREFETCH,
                )
            with self._exact_row_lock:
                if row_index in self._persisted_exact_rows:
                    self._exact_row_states[row_index] = "persisted"
                elif success and row_index not in self._exact_row_enqueue_failed:
                    self._exact_row_states[row_index] = "build_queued"
                else:
                    self._exact_row_states[row_index] = "unbuilt"
        except _BackgroundBuildDeferred:
            with self._exact_row_lock:
                self._exact_row_states[row_index] = "unbuilt"
        finally:
            _exact_row_capacity.release()

    def _build_future_exact_row(self, row_index):
        if dynamic_dds_cache is None or self.dds is None:
            return False
        native_dds = _get_native_dds()
        if native_dds is None or not hasattr(
            native_dds,
            "build_partial_mipmap",
        ):
            return False
        grid = self._get_chunk_grid(self.max_zoom)
        chunks = grid.ensure_rows(row_index, row_index)
        jpeg_datas = tuple(
            chunk.data if chunk.ready.is_set() and chunk.data else None
            for chunk in chunks
        )
        if len(jpeg_datas) != self.chunks_per_row or any(
            data is None for data in jpeg_datas
        ):
            return False
        generation = self._mm0_rows.next_generation()
        with self._source_lease(jpeg_datas), _native_build_context(
            threads=_native_cpu_budget(), priority=PRIORITY_PREFETCH
        ):
            result = native_dds.build_partial_mipmap(
                jpeg_datas=list(jpeg_datas),
                chunks_width=self.chunks_per_row,
                chunks_height=1,
                format=CFG.pydds.format.upper(),
                missing_color=tuple(CFG.autoortho.missing_color[:3]),
            )
        row_bytes = self.dds.mipmap_list[0].length // self.chunks_per_col
        if (
            not result.success
            or not result.data
            or len(result.data) != row_bytes
        ):
            return False
        corrupt = painted_missing_chunks(
            result.data,
            self.chunks_per_row,
            1,
            self.dds.blocksize,
            tuple(CFG.autoortho.missing_color[:3]),
            range(self.chunks_per_row),
        )
        corrupt = self._confirm_corrupt_chunks(
            corrupt, lambda index: jpeg_datas[index]
        )
        if corrupt:
            # Not exact after all; drop the bad JPEGs and retry later.
            bump("native_corrupt_jpeg_chunks", len(corrupt))
            self._discard_corrupt_chunks(
                self.max_zoom, row_index * self.chunks_per_row, corrupt
            )
            return False
        row_result = self._make_mm0_row_results(
            result.data,
            bytes(
                [int(MipmapSource.TARGET_PROVIDER)]
                * self.chunks_per_row
            ),
            start_row=row_index,
            generation=generation,
        )[0]
        self._queue_partial_rows((row_result,))
        bump("future_cache_exact_rows_built")
        return True

    def _note_mipmaps_built(self, levels, green_levels, standin=False):
        """Record which freshly installed mipmaps above 0 hold missing color
        (mipmap 0 is tracked per row by its manifests), and whether they hold
        pixels stretched from a coarser level."""
        with self._lock:
            for level in levels:
                if level <= 0:
                    continue
                if level in green_levels:
                    self._green_mipmaps.add(level)
                else:
                    self._green_mipmaps.discard(level)
                if standin:
                    self._standin_mipmaps.add(level)
                else:
                    self._standin_mipmaps.discard(level)
        if green_levels:
            bump("lower_mipmaps_built_with_missing_color", len(green_levels))

    def _mipmap_rows_all_covered(self, mipmap):
        """True unless some mm0 rows still await a rebuild after reopen.

        Bytes for every row can be present (degraded rows are written too),
        so buffer completeness alone would mark the mipmap retrieved and make
        later reads skip the rows ``prepare_for_reopen`` released.
        """
        if mipmap != 0:
            return True
        with self._mipmap_builds_guard:
            coordinator = self._mipmap_builds.get(0)
        if coordinator is None:
            return True
        with coordinator._condition:
            return len(coordinator.covered_rows) >= coordinator.total_rows

    def prepare_for_reopen(self):
        """Let rows served missing/degraded by an earlier open be rebuilt.

        Called by the tile cache when X-Plane opens a cached tile again. It
        only flips in-memory state (no I/O), so it is safe under the cache
        lock. The next read of those rows rebuilds them from chunks that
        arrived since, instead of replaying the old missing color.
        """
        if self._closed or self.dds is None:
            return 0
        with self._lock:
            self._read_cursor.reset()
        green_levels = self._unseal_green_mipmaps()
        rows = self._mm0_rows.unseal_for_reopen()
        if not rows:
            return green_levels
        with self._mipmap_builds_guard:
            coordinator = self._mipmap_builds.get(0)
        if coordinator is not None:
            coordinator.uncover(rows)
        with self._lock:
            if self.dds.mipmap_list:
                self.dds.mipmap_list[0].retrieved = False
        # A cached mm0 composite still holds the old missing color for these
        # rows; rebuilding from it would replay exactly what is being healed.
        self._forget_cached_image(0)
        with self._exact_row_lock:
            self._future_healing_rows.difference_update(rows)
            for row in rows:
                self._deferred_healing_manifests.pop(row, None)
        bump("mm0_rows_unsealed_on_reopen", len(rows))
        return len(rows) + green_levels

    def _unseal_green_mipmaps(self):
        """Mark lower mipmaps holding missing color unbuilt so the next read
        composes them again from chunks that arrived since."""
        with self._lock:
            levels = sorted(self._green_mipmaps)
            for level in levels:
                if level < len(self.dds.mipmap_list):
                    self.dds.mipmap_list[level].retrieved = False
        for level in levels:
            self._forget_cached_image(level)
        if levels:
            bump("lower_mipmaps_unsealed_on_reopen", len(levels))
        return len(levels)

    def _drain_deferred_healing(self, limit=2):
        with self._exact_row_lock:
            pending = list(self._deferred_healing_manifests.values())[:limit]
            for manifest in pending:
                self._deferred_healing_manifests.pop(
                    manifest.row_index,
                    None,
                )
        for manifest in pending:
            self._schedule_future_cache_healing(manifest)

    def _schedule_future_cache_healing(self, manifest):
        row_index = manifest.row_index
        if manifest.is_exact or self._closed:
            return
        with self._exact_row_lock:
            if row_index in self._future_healing_rows:
                return
            self._future_healing_rows.add(row_index)
        try:
            capacity = chunk_getter.prefetch_capacity_snapshot()
            available = max(0, int(capacity.admission_available))
            live_pressure = bool(capacity.live_pressure)
        except Exception:
            available = 0
            live_pressure = True
        if available <= 0 and not live_pressure:
            # Saturated prefetch must not starve repair of rows X-Plane has
            # already been shown as missing; take a small bounded share.
            available = _HEALING_RESERVED_CHUNKS
            bump("future_cache_healing_reserved_quota")
        if available <= 0:
            with self._exact_row_lock:
                self._future_healing_rows.discard(row_index)
                if (
                    len(self._deferred_healing_manifests)
                    < _MAX_DEFERRED_HEALING_ROWS
                ):
                    self._deferred_healing_manifests[row_index] = manifest
            bump("future_cache_healing_deferred_capacity")
            return

        grid = self._get_chunk_grid(self.max_zoom)
        chunks = grid.ensure_rows(row_index, row_index)

        def row_progressed(_chunk):
            if all(chunk.ready.is_set() and chunk.data for chunk in chunks):
                with self._exact_row_lock:
                    self._future_healing_rows.discard(row_index)
                self.schedule_exact_prefetch_row(row_index)

        submitted = 0
        for column, chunk in enumerate(chunks):
            if manifest.sources[column] == int(MipmapSource.TARGET_PROVIDER):
                continue
            if chunk.ready.is_set() and chunk.data:
                continue
            # Check the quota before re-arming: a chunk reset and then left
            # unsubmitted is neither ready nor queued, so nothing completes it.
            if submitted >= available:
                break
            if chunk.ready.is_set() and not chunk.reset_for_retry():
                continue
            chunk.priority = PRIORITY_CACHE_REPAIR
            chunk.prefetch = True
            chunk.add_settled_callback(row_progressed)
            status = chunk_getter.submit_prefetch(chunk)
            if (
                status is True
                or getattr(status, "owns_work", False)
            ):
                submitted += 1
            else:
                if (
                    not chunk.ready.is_set()
                    and not chunk.in_queue
                    and not chunk.in_flight
                ):
                    # Rejected after the reset: settle it again so waiters
                    # unblock; a later live read revives it.
                    chunk.cancel()
                break
        if all(chunk.ready.is_set() and chunk.data for chunk in chunks):
            row_progressed(None)
        elif submitted == 0:
            with self._exact_row_lock:
                self._future_healing_rows.discard(row_index)
                if (
                    not self._closed
                    and len(self._deferred_healing_manifests)
                    < _MAX_DEFERRED_HEALING_ROWS
                ):
                    self._deferred_healing_manifests[row_index] = manifest
            bump("future_cache_healing_deferred_capacity")
        bump("future_cache_healing_chunks_submitted", submitted)

    def _load_partial_dds_rows(self, metadata):
        if (
            dynamic_dds_cache is None
            or self.dds is None
            or not _get_bool_config(
                CFG.autoortho,
                "persist_partial_dds_cache",
                _persist_partial_dds,
            )
        ):
            return False
        entry = (metadata or {}).get("partial_mipmaps", {}).get("0")
        if not entry or entry.get("unit") != "chunk_row":
            return False
        total_rows = int(entry.get("total", 0))
        if total_rows <= 0:
            return False
        # get_bytes calls this on every read until the texture is complete.
        # Rows this tile persisted itself are already in memory: reloading
        # them re-read and re-hashed every saved row on each read, so a
        # texture's reads grew slower as it filled in.
        referenced = {
            int(row) for row in (entry.get("row_revisions") or {})
        }
        # Rows held exact in memory need no reload either, and a reload
        # reads only the rows this tile lacks (OrthoStreamXP gap plan, A2).
        held = {
            row for row, manifest in self._mm0_rows.manifests().items()
            if manifest.is_exact
        }
        with self._exact_row_lock:
            already_held = bool(referenced) and referenced <= self._persisted_exact_rows
            held_now = bool(referenced) and referenced <= (
                self._persisted_exact_rows | held)
            # The file holds these rows, and so does this tile.
            self._persisted_exact_rows.update(referenced & held)
            wanted = (
                set(range(total_rows)) - self._persisted_exact_rows - held
                if referenced else None
            )
        if already_held:
            bump("partial_dds_reload_skipped")
            return False
        if held_now:
            bump("partial_dds_reload_skipped_held")
            return False
        mm = self.dds.mipmap_list[0]
        bytes_per_chunk_row = mm.length // total_rows
        # Rows still in the cache's persistence queue come with their
        # manifests, which the file's metadata does not hold yet (A1).
        queued_manifests = {}
        try:
            rows = dynamic_dds_cache.load_partial_rows(
                self.id,
                self.max_zoom,
                self,
                rows=wanted,
                manifests_out=queued_manifests,
            )
        except TypeError:  # a cache without the row filter
            rows = dynamic_dds_cache.load_partial_rows(
                self.id,
                self.max_zoom,
                self,
            )
        manifests = self._loaded_mm0_manifests
        if queued_manifests:
            manifests = {**manifests, **queued_manifests}
        valid_rows = {
            int(row): data
            for row, data in rows.items()
            if 0 <= int(row) < total_rows
            and len(data) == bytes_per_chunk_row
            and int(row) in manifests
            and manifests[int(row)].is_exact
            and manifests[int(row)].validate_data(data)
        }
        if not valid_rows:
            return False
        restored_rows = set()
        for row, data in valid_rows.items():
            result = CompressedRowResult(
                data,
                manifests[row],
            )

            def install_row(committed, row_index=row):
                sparse_buffer = self.dds.ensure_sparse_mipmap(
                    0,
                    bytes_per_chunk_row,
                    total_rows,
                )
                sparse_buffer.write_at(
                    row_index * bytes_per_chunk_row,
                    committed[0].data,
                )

            if self._commit_mm0_rows((result,), install_row):
                restored_rows.add(row)
                self._persisted_exact_rows.add(row)
                self._exact_row_states[row] = "persisted"
        if not restored_rows:
            return False
        self._get_mipmap_build_coordinator(0).restore_coverage(restored_rows)
        self._dds_coverage_revision = int(entry.get("revision", 0))
        sparse = self.dds.mipmap_list[0].buffer
        if sparse.is_complete() and not self._dds_needs_healing:
            with self._dds_write_lock:
                dense = sparse.read_at(0, mm.length)
                self.dds.replace_mipmap_dense(0, dense, complete=True)
                sparse = self.dds.mipmap_list[0].buffer
                bump("sparse_to_dense_promotions")
        bump("partial_dds_cache_rows_loaded", len(restored_rows))
        profile_gauge(
            "dds.sparse_allocated_bytes",
            sparse.allocated_bytes(),
        )
        return True

    def _queue_partial_rows(self, row_results):
        if (
            dynamic_dds_cache is None
            or not hasattr(dynamic_dds_cache, "enqueue_partial_row")
            or not _get_bool_config(
                CFG.autoortho,
                "persist_partial_dds_cache",
                _persist_partial_dds,
            )
        ):
            return
        total_rows = self._get_mipmap_build_coordinator(0).total_rows
        for result in row_results:
            manifest = result.manifest
            if not manifest.is_exact:
                bump("partial_dds_degraded_row_not_cached")
                continue
            if dynamic_dds_cache.enqueue_partial_row(
                self.id,
                self.max_zoom,
                self,
                manifest.row_index,
                result.data,
                total_rows,
                manifest=manifest,
                completion_callback=(
                    lambda success, row_index, row_manifest=manifest:
                    self._on_partial_row_persisted(
                        success,
                        row_index,
                        row_manifest,
                    )
                ),
            ):
                self._exact_row_enqueue_failed.discard(manifest.row_index)
                bump(
                    "partial_dds_persistence_queue_bytes",
                    len(result.data),
                )
            else:
                self._exact_row_enqueue_failed.add(manifest.row_index)
                self._on_partial_row_persisted(
                    False,
                    manifest.row_index,
                    manifest,
                )
                bump("partial_dds_persistence_dropped")

    def _on_partial_row_persisted(self, success, row_index, manifest):
        row_index = int(row_index)
        exact_row = bool(manifest and manifest.is_exact)
        with self._exact_row_lock:
            if success and exact_row:
                self._persisted_exact_rows.add(row_index)
                self._exact_row_states[row_index] = "persisted"
                bump("partial_dds_exact_rows_persisted")
            else:
                self._persisted_exact_rows.discard(row_index)
                self._exact_row_enqueue_failed.add(row_index)
                if self._exact_row_states.get(row_index) in {
                    "building",
                    "build_queued",
                }:
                    self._exact_row_states[row_index] = "unbuilt"
                bump("partial_dds_exact_row_persist_failed")

    def _maybe_persist_complete_dds(self):
        if (
            dynamic_dds_cache is None
            or self.dds is None
            or self._dds_persisted
            or self._dds_persistence_accepted
            or (self._dds_needs_healing and not self._holes_are_no_imagery())
        ):
            return False
        if not all(mm.retrieved for mm in self.dds.mipmap_list):
            return False
        if self._green_mipmaps:
            # Lower mipmaps with missing color would be replayed in later
            # sessions; they are rebuilt on the next open instead.
            bump("dds_persist_skipped_green_lower_mipmap")
            return False
        if self._standin_mipmaps and self._stretched_levels_to_leave_out():
            # A level stretched because its images were late would stay
            # blurry in later sessions (R23); the levels that are right are
            # saved one by one (_try_incremental_dds_store).
            bump("dds_persist_skipped_stretched_lower_mipmap")
            return False
        dds_bytes = self.dds.read_at(0, self.dds.total_size)
        if len(dds_bytes) != self.dds.total_size:
            return False
        manifests = self._mm0_manifest_rows()
        if set(manifests) != set(range(self.chunks_per_col)):
            return False
        self._dds_persistence_accepted = self._enqueue_dds_persistence(
            dds_bytes,
            manifests,
        )
        if self._dds_persistence_accepted:
            # Before the images' bytes are let go.
            _count_consumed_chunks(self, self.max_zoom)
            self._release_completed_sources()
        return self._dds_persistence_accepted

    def _holes_are_no_imagery(self):
        """Mipmap 0's only holes are lower-zoom fallbacks for chunks the
        provider answered "no imagery" for (hybrid read path plan, N4).

        Healing cannot improve such a texture, so it may be persisted. The
        chunk store's record decides (the chunk objects of this open may
        never have been fetched: their rows can come from row records); the
        cache checks it again before it stores. A negative answer is asked
        again after a few seconds, as records are written in the background.
        """
        with self._lock:
            missing = list(self._dds_missing_indices or ())
            fallback = tuple(sorted(self._dds_fallback_indices or ()))
        if missing or not fallback or not chunk_store.enabled():
            return False
        now = time.monotonic()
        known = getattr(self, "_no_imagery_check", None)
        if known is not None and known[0] == fallback and (known[1] or now - known[2] < 5.0):
            return known[1]
        try:
            paths = []
            for index in fallback:
                col, row = self._max_zoom_chunk_coords(index)
                paths.append(os.path.join(
                    self.cache_dir, f"{col}_{row}_{self.max_zoom}_{self.maptype}.jpg"
                ))
            ok = len(chunk_store.no_imagery_paths(paths)) == len(paths)
        except Exception as exc:
            log.debug(f"No-imagery check for {self.id} failed: {exc}")
            ok = False
        self._no_imagery_check = (fallback, ok, now)
        return ok

    def _stretched_level_is_final(self, level):
        """Whether ``level``, stretched from a coarser one, is the best there
        will be (ready share plan, R23).

        It is when every image of its own zoom that it lacks is one the
        provider has nothing for: the chunk says so, or the chunk store
        remembers it. A level stretched because its images were late is not:
        saved, it would stay blurry on every later flight, so it is left out
        of the file and built again from its images next time.
        """
        zoom = self.max_zoom - level
        with self._lock:
            grid = self.chunks.get(zoom)
        if grid is None:
            # None of its images was asked for in this session (an open
            # served from records): only the chunk store can tell.
            if not chunk_store.enabled():
                return False
            grid = self._get_chunk_grid(zoom)
        slots = dict(grid.materialized_items())
        paths = []
        for index in range(grid.logical_length):
            chunk = slots.get(index)
            if chunk is not None and chunk.data:
                continue
            if (
                chunk is not None
                and chunk.permanent_failure
                and str(getattr(chunk, "failure_reason", "")) in _PROVIDER_LACKS
            ):
                continue
            row_offset, col_offset = divmod(index, grid.width)
            paths.append(os.path.join(
                self.cache_dir,
                f"{grid.col + col_offset}_{grid.row + row_offset}_{zoom}_{self.maptype}.jpg",
            ))
        if not paths:
            return True
        if not chunk_store.enabled():
            return False
        try:
            return len(chunk_store.no_imagery_paths(paths)) == len(paths)
        except Exception as exc:
            log.debug(f"No-imagery check for {self.id} mm{level} failed: {exc}")
            return False

    def _stretched_levels_to_leave_out(self):
        """The stretched levels that are not final (see above)."""
        with self._lock:
            stretched = sorted(self._standin_mipmaps)
        return {level for level in stretched if not self._stretched_level_is_final(level)}

    def _enqueue_dds_persistence(
        self,
        dds_bytes,
        mipmap_zero_manifest,
    ):
        if dynamic_dds_cache is None:
            return False
        if not mipmap_zero_manifest:
            return False
        # Once the whole texture is in its file, its images are not kept (B2).
        on_stored = _saved_levels_callback(self, None, dict(mipmap_zero_manifest))
        try:
            if hasattr(dynamic_dds_cache, "enqueue_store"):
                accepted = dynamic_dds_cache.enqueue_store(
                    self.id,
                    self.max_zoom,
                    dds_bytes,
                    self,
                    mm0_manifest=mipmap_zero_manifest,
                    **_store_callback_kwargs(dynamic_dds_cache, on_stored),
                )
            else:
                accepted = dynamic_dds_cache.store(
                    self.id,
                    self.max_zoom,
                    dds_bytes,
                    self,
                    mm0_manifest=mipmap_zero_manifest,
                )
                if accepted and on_stored is not None:
                    on_stored()
        except Exception:
            accepted = False
        self._dds_persistence_accepted = bool(accepted)
        return self._dds_persistence_accepted

    def _finalize_build(
        self,
        *,
        dds_bytes=None,
        mipmap_zero_manifest=None,
        persisted=False,
    ):
        manifests = dict(mipmap_zero_manifest or {})
        if set(manifests) != set(range(self.chunks_per_col)):
            return False
        if any(
            manifest.tile_id != self.id
            or manifest.target_zoom != self.max_zoom
            or manifest.mipmap != 0
            or manifest.row_index != row
            or len(manifest.sources) != self.chunks_per_row
            for row, manifest in manifests.items()
        ):
            return False
        if dds_bytes is not None:
            mm0 = self.dds.mipmap_list[0]
            row_bytes = mm0.length // self.chunks_per_col
            for row, manifest in manifests.items():
                start = mm0.startpos + row * row_bytes
                if not manifest.validate_data(
                    dds_bytes[start:start + row_bytes]
                ):
                    return False
        self._sync_mm0_manifest_state()
        with self._lock:
            if persisted:
                self._dds_persisted = True
                self._dds_persistence_accepted = True
        if (
            dds_bytes is not None
            and not persisted
            and all(manifest.is_exact for manifest in manifests.values())
        ):
            self._enqueue_dds_persistence(
                dds_bytes,
                manifests,
            )
        if not self._dds_needs_healing:
            self._release_completed_sources()
        return True

    def _maybe_schedule_read_ahead(
        self,
        mipmap,
        startrow,
        endrow,
        bytes_per_chunk_row,
    ):
        """The one-row read-ahead, used with the row scheduler off
        (``ROW_AHEAD``): after two reads in sequence, build the next row.

        It never ran before 2026-12-14: its sequence check missed X-Plane's
        reads, which overlap a row (``_read_sequence_step``), and it gave up
        whenever any live download was queued; it now gives up only above
        ``_READ_AHEAD_LIVE_QUEUE_ROWS`` rows of images.
        """
        if ROW_AHEAD or self._closed or self.refs <= 0 or mipmap != 0:
            return
        now = time.monotonic()
        key = int(mipmap)
        candidate = None
        consumed = 0
        with self._read_ahead_lock:
            state = self._read_ahead_state.get(key)
            if state is None or now - state["timestamp"] > 2.0:
                scheduled = set()
            else:
                scheduled = state["scheduled"]
                requested_rows = set(range(startrow, endrow + 1))
                consumed = len(scheduled.intersection(requested_rows))
                scheduled.difference_update(requested_rows)
            direction, sequential = _read_sequence_step(state, startrow, endrow, now)
            if sequential >= 2 and direction:
                candidate = endrow + 1 if direction > 0 else startrow - 1
                total_rows = self._get_mipmap_build_coordinator(
                    mipmap
                ).total_rows
                if not 0 <= candidate < total_rows or candidate in scheduled:
                    candidate = None
                else:
                    scheduled.add(candidate)
            self._read_ahead_state[key] = {
                "start": startrow,
                "end": endrow,
                "direction": direction,
                "timestamp": now,
                "sequential": sequential,
                "scheduled": scheduled,
            }

        if consumed:
            bump("partial_read_ahead_rows_consumed", consumed)
        if candidate is None:
            return
        if not is_prefetch_runtime_allowed():
            bump("partial_read_ahead_skipped_capacity")
            with self._read_ahead_lock:
                self._read_ahead_state[key]["scheduled"].discard(candidate)
            return
        try:
            depths = chunk_getter.queue_depths()
        except Exception:
            depths = {"live": 0, "prefetch": 0}
        if depths["live"] > _READ_AHEAD_LIVE_QUEUE_ROWS * self.chunks_per_row:
            bump("partial_read_ahead_skipped_live")
            with self._read_ahead_lock:
                self._read_ahead_state[key]["scheduled"].discard(candidate)
            return
        if not _read_ahead_capacity.acquire(blocking=False):
            bump("partial_read_ahead_skipped_capacity")
            with self._read_ahead_lock:
                self._read_ahead_state[key]["scheduled"].discard(candidate)
            return

        bump("partial_rows_extra_scheduled")
        try:
            _get_read_ahead_executor().submit(
                self._run_read_ahead,
                mipmap,
                candidate,
                bytes_per_chunk_row,
            )
        except Exception:
            _read_ahead_capacity.release()
            with self._read_ahead_lock:
                self._read_ahead_state[key]["scheduled"].discard(candidate)

    def _run_read_ahead(self, mipmap, row, bytes_per_chunk_row):
        try:
            if self._closed or self.refs <= 0 or is_live_building():
                return
            self._try_native_partial_mipmap_build(
                mipmap,
                row,
                row,
                bytes_per_chunk_row,
                priority=PRIORITY_PREFETCH,
            )
        finally:
            _read_ahead_capacity.release()

    def _row_ahead_on_read(self, startrow, endrow, bytes_per_chunk_row):
        """A live read of mipmap-0 rows ``startrow`` .. ``endrow``, before
        it builds them (RowAheadScheduler).

        Starts the level's job on the open's first read of it, from the row
        after the read. With a job under way, tells it how far X-Plane has
        read and returns how the read found the job's rows (see
        ``RowAheadScheduler.note_read``); None without one.
        """
        scheduler = row_ahead_scheduler
        kind = scheduler.note_read(self, 0, startrow, endrow)
        if kind is not None:
            return kind
        if not self._row_ahead_should_start(startrow, endrow):
            return None
        scheduler.start(
            self,
            0,
            priority=PRIORITY_ROW_AHEAD,
            first_row=endrow + 1,
            chunk_priority=self._row_ahead_chunk_priority(),
            max_lead=ROW_AHEAD_MAX_LEAD,
            follow_reads=True,
            reason="read",
            read_front=endrow,
        )
        return None

    def _row_ahead_should_start(self, startrow, endrow):
        """Whether this read starts building the rest of mipmap 0.

        With the read classifier on, a read reaches here only when X-Plane
        needs level 0 (the header chunk's piece of it is answered from the
        base level): its first read starts the job. Without the classifier,
        after two reads in sequence (``_read_sequence_step``), as the
        one-row read-ahead did, so header reads start nothing.
        """
        if self._closed or self.refs <= 0 or self.dds is None:
            return False
        if self.dds.mipmap_list[0].retrieved:
            return False
        if endrow + 1 >= self._get_mipmap_build_coordinator(0).total_rows:
            return False
        if streaming_options.flag("read_classifier"):
            return True
        now = time.monotonic()
        with self._read_ahead_lock:
            state = self._read_ahead_state.get(0)
            direction, sequential = _read_sequence_step(state, startrow, endrow, now)
            self._read_ahead_state[0] = {
                "start": startrow,
                "end": endrow,
                "direction": direction,
                "timestamp": now,
                "sequential": sequential,
                "scheduled": set(),
            }
        if direction > 0 and sequential >= 2:
            bump("row_ahead_started_by_sequence")
            return True
        return False

    def _row_ahead_chunk_priority(self):
        """Download priority of the images of the rows a read's job builds
        next: just after the reads of the band X-Plane reads this tile in
        (wait_bands.chunk_priority), so the first reads of other textures in
        that band still go first, ahead of the rest of the level at
        PRIORITY_READ_AHEAD."""
        band = self._read_band
        if band is not None and streaming_options.flag("band_priorities"):
            return int(wait_bands.chunk_priority(band, 0)) + 1
        return PRIORITY_LIVE + 1

    def _request_row_images(self, chunks, priority, purpose="read_ahead"):
        """Ask for ``chunks`` at ``priority``: queued ones move up (never
        down), the others are queued. Returns how many were asked for."""
        getter = chunk_getter
        if getter is None:
            return 0
        promote = getattr(getter, "promote", None)
        asked = 0
        for chunk in chunks:
            if chunk.ready.is_set() or chunk.permanent_failure:
                continue
            if getattr(chunk, "in_queue", False) or getattr(chunk, "in_flight", False):
                if promote is not None and promote(chunk, priority):
                    asked += 1
                continue
            chunk.priority = priority
            chunk.prefetch = False
            if getattr(chunk, "fetch_purpose", None) is None:
                chunk.fetch_purpose = purpose
            if getter.submit(chunk):
                asked += 1
        return asked

    def _build_level_unit(self, job, row):
        """One unit of a LevelBuildJob, on a scheduler thread: row ``row``
        of mipmap 0, or all of a coarser level. Returns its outcome: built,
        covered (built already), taken (a read is building it), unbuilt
        (an image missing or corrupt: left to the read), closed."""
        if job.mipmap == 0:
            info = {}
            built = self._try_native_partial_mipmap_build(
                0,
                row,
                row,
                job.bytes_per_row,
                priority=job.priority,
                wait=False,
                lane="ahead",
                info=info,
                urgent=job.urgent_event(row),
            )
            action = info.get("action")
            outcome = info.get("outcome")
            if action == "covered" or outcome in ("served", "stale"):
                # Built by a read first (served), or by a whole-level build.
                return "covered"
            if action == "timeout":
                return "taken"
            if action == "closed" or outcome == "closed":
                return "closed"
            return "built" if built and outcome == "built" else "unbuilt"
        wait = job.wait_seconds
        if wait is None:
            wait = self.get_maxwait()
        result = self.get_mipmap(job.mipmap, time_budget=TimeBudget(wait))
        dds = self.dds
        if result and dds is not None and dds.mipmap_list[job.mipmap].retrieved:
            return "built"
        return "unbuilt"

    def _cache_image(self, mipmap: int, img_data: tuple) -> bool:
        """Retain fallback imagery within a byte budget, not an image count."""
        image = img_data[0] if isinstance(img_data, tuple) else img_data
        image_bytes = max(
            0,
            int(getattr(image, "_width", 0))
            * int(getattr(image, "_height", 0))
            * 4,
        )
        if (
            image_bytes <= 0
            or image_bytes > self._image_cache_limit_bytes
        ):
            bump("tile_image_cache_oversize_skip")
            return False

        # If already cached, just update (move to end for LRU)
        if mipmap in self.imgs:
            # Another build already installed a fallback source. Keep the
            # existing object alive until the tile is unreferenced; replacing
            # and closing it here can free native memory still used by a
            # concurrent mipmap compressor.
            return False

        if (
            self._cached_image_bytes + image_bytes
            > self._image_cache_limit_bytes
        ):
            bump("tile_image_cache_budget_skip")
            return False

        # Insert new
        self.imgs[mipmap] = img_data
        self._img_sizes[mipmap] = image_bytes
        self._cached_image_bytes += image_bytes
        self._imgs_order.append(mipmap)
        profile_gauge(
            "tile.cached_image_bytes",
            self._cached_image_bytes,
        )
        return True

    def _forget_cached_image(self, mipmap: int) -> None:
        """Stop serving a cached image without closing it.

        The image may still be in use by a concurrent compressor, so it is
        left for garbage collection like other replaced cache entries.
        """
        with self._lock:
            if self.imgs.pop(mipmap, None) is None:
                return
            self._cached_image_bytes = max(
                0,
                self._cached_image_bytes - self._img_sizes.pop(mipmap, 0),
            )
            try:
                self._imgs_order.remove(mipmap)
            except ValueError:
                pass
            if mipmap == 0:
                self._cached_mm0_sources = None

    def _release_composition_images(self) -> None:
        with self._lock:
            images = list(self.imgs.values())
            self.imgs.clear()
            self._imgs_order.clear()
            self._img_sizes.clear()
            self._cached_image_bytes = 0
            self._cached_mm0_sources = None
        for img_data in images:
            image = img_data[0] if isinstance(img_data, tuple) else img_data
            if image is not None and hasattr(image, "close"):
                try:
                    image.close()
                except Exception:
                    pass

    def _release_completed_sources(self) -> bool:
        """Release source buffers only when no healing path can consume them."""
        with self._lock:
            grid = self.chunks.get(self.max_zoom)
            if isinstance(grid, ChunkGrid):
                chunks = list(grid.materialized())
            else:
                chunks = list(grid or ())
            complete = (
                not self._dds_needs_healing
                and not self._dds_missing_indices
                and not self._dds_fallback_indices
                and self.dds is not None
                and bool(self.dds.mipmap_list)
                and self.dds.mipmap_list[0].retrieved
                and self.refs <= 0
                and (
                    dynamic_dds_cache is None
                    or self._dds_persisted
                    or self._dds_persistence_accepted
                )
                and getattr(self, "_source_lease_count", 0) == 0
                and bool(chunks)
                and all(
                    chunk.ready.is_set() and bool(chunk.data)
                    for chunk in chunks
                )
            )
            if not complete:
                return False
            self._last_collected_jpegs = None
            self._last_collected_ratio = None
            self._last_collected_missing = None
            released_bytes = sum(
                len(chunk.data)
                for chunk in chunks
                if chunk.data
            )
            for chunk in chunks:
                chunk.data = None
            images = list(self.imgs.values())
            self.imgs.clear()
            self._imgs_order.clear()
            self._img_sizes.clear()
            self._cached_image_bytes = 0
        for img_data in images:
            image = img_data[0] if isinstance(img_data, tuple) else img_data
            if image is not None and hasattr(image, "close"):
                try:
                    image.close()
                except Exception:
                    pass
        if released_bytes:
            bump("jpeg_bytes_released_after_build", released_bytes)
        return True

    def _get_chunk_grid(self, quick_zoom=0, min_zoom=None):
        col, row, width, height, zoom, zoom_diff = self._get_quick_zoom(quick_zoom, min_zoom)

        with self._lock:
            grid = self.chunks.get(zoom)
            if grid is None:
                grid = ChunkGrid(
                    col=col,
                    row=row,
                    width=width,
                    height=height,
                    zoom=zoom,
                    maptype=self.maptype,
                    cache_dir=self.cache_dir,
                    tile_id=self.id,
                    top_zoom=getattr(self, "max_zoom", None),
                )
                self.chunks[zoom] = grid
                bump("logical_chunks", grid.logical_length)
                log.debug(
                    f"CREATE_CHUNKS: Tile {self.id} created logical grid "
                    f"for zoom {zoom}: {width}x{height} at ({col},{row})"
                )
            return grid

    def _create_chunks(self, quick_zoom=0, min_zoom=None):
        """Compatibility helper for full-build consumers."""
        grid = self._get_chunk_grid(quick_zoom, min_zoom)
        grid.ensure_all()
        return grid

    def _probe_chunk_cache_ratio(self, zoom: int) -> float:
        """
        Fast probe to check what fraction of chunks are already available
        in memory or disk cache. Does NOT trigger any downloads.

        Used by get_bytes() to route warm cache to batch aopipeline
        and cold cache directly to progressive path.

        Cost: ~1-5ms (memory scan + batch cache read)

        Returns:
            float: Ratio of available chunks (0.0 to 1.0)
        """
        self._create_chunks(zoom)
        chunks = self.chunks.get(zoom, [])

        if not chunks:
            return 0.0

        total_chunks = len(chunks)
        available_count = 0

        need_cache_read = []
        for chunk in chunks:
            chunk_data = chunk.data
            if chunk.ready.is_set() and chunk_data:
                available_count += 1
            elif not chunk.ready.is_set():
                need_cache_read.append(chunk)

        if need_cache_read:
            cache_paths = [c.cache_path for c in need_cache_read]
            cached_data = _batch_read_cache_files(cache_paths)

            if cached_data:
                for chunk in need_cache_read:
                    if chunk.cache_path in cached_data:
                        chunk.set_cached_data(cached_data[chunk.cache_path])
                        available_count += 1
                        bump('chunk_hit')
            else:
                for chunk in need_cache_read:
                    if chunk.get_cache():
                        if chunk.data:
                            available_count += 1

        return available_count / total_chunks

    @profiled_stage("tile.collect_chunks")
    def _collect_chunk_jpegs(self, zoom: int, time_budget=None,
                              min_available_ratio: float = 0.9,
                              return_partial: bool = False):
        """
        Collect JPEG data from chunks for aopipeline build.
        
        This method efficiently gathers JPEG data from chunks using a two-phase approach:
        1. INSTANT: Check already-ready chunks (in memory or disk cache)
        2. BUDGET-LIMITED: Download missing chunks using FULL remaining time_budget
        
        This is the data gathering phase for aopipeline integration. It separates
        the I/O concern from the build concern for cleaner architecture.
        
        Args:
            zoom: Zoom level to collect chunks for
            time_budget: TimeBudget for download phase - uses FULL remaining time
            min_available_ratio: Minimum ratio of chunks needed (0.0-1.0)
                                 Default 0.9 = 90% chunks required
            return_partial: If True, always return collected data even if below threshold
                           If False (default), return None when threshold not met
        
        Returns:
            List of JPEG bytes (None for missing chunks) if ratio met or return_partial=True
            None if insufficient chunks available and return_partial=False
        
        Thread Safety:
            - Chunk.data access uses GIL-protected reference copy
            - chunk_getter.submit() is thread-safe
            - No locks held during wait (allows concurrent operations)
        """
        # Ensure chunks exist for this zoom level
        self._create_chunks(zoom)
        chunks = self.chunks.get(zoom, [])
        
        if not chunks:
            log.debug(f"_collect_chunk_jpegs: No chunks for zoom {zoom}")
            return None
        
        total_chunks = len(chunks)
        jpeg_datas = [None] * total_chunks
        available_count = 0
        
        # ═══════════════════════════════════════════════════════════════════════
        # PHASE 1: Collect already-ready chunks (INSTANT)
        # ═══════════════════════════════════════════════════════════════════════
        # Check chunks that are either:
        # - Already in memory (prefetched or previously downloaded)
        # - In disk cache (use BATCH reading for ~50x faster I/O)
        # This phase has zero network latency.
        
        # First pass: collect chunks already in memory
        need_cache_read_indices = []
        for i, chunk in enumerate(chunks):
            # TOCTOU safety: capture reference atomically (GIL protects this)
            chunk_data = chunk.data
            
            if chunk.ready.is_set() and chunk_data:
                # Already in memory
                jpeg_datas[i] = chunk_data
                available_count += 1
            elif not chunk.ready.is_set():
                # Not ready - need to check disk cache
                need_cache_read_indices.append(i)
        
        # BATCH CACHE READ: Read all missing chunks in parallel using native code
        # This is ~50x faster than individual get_cache() calls (1 batch vs 256 syscalls)
        if need_cache_read_indices:
            cache_paths = [chunks[i].cache_path for i in need_cache_read_indices]
            cached_data = _batch_read_cache_files(cache_paths)
            
            if cached_data:
                # Apply batch-read data to chunks
                for i in need_cache_read_indices:
                    chunk = chunks[i]
                    if chunk.cache_path in cached_data:
                        data = cached_data[chunk.cache_path]
                        # Update chunk state (same as get_cache() would do)
                        chunk.set_cached_data(data)
                        jpeg_datas[i] = data
                        available_count += 1
                        bump('chunk_hit')
                
                log.debug(f"_collect_chunk_jpegs: Batch cache read - "
                         f"{len(cached_data)}/{len(cache_paths)} hits")
            else:
                # Batch read failed or unavailable - fall back to individual reads
                for i in need_cache_read_indices:
                    chunk = chunks[i]
                    if chunk.get_cache():
                        chunk_data = chunk.data
                        if chunk_data:
                            jpeg_datas[i] = chunk_data
                            available_count += 1
        
        # Check if we already have enough from instant phase
        ratio = available_count / total_chunks
        if ratio >= min_available_ratio:
            log.debug(f"_collect_chunk_jpegs: Phase 1 sufficient - "
                      f"{available_count}/{total_chunks} chunks ({ratio*100:.0f}%)")
            return jpeg_datas
        
        log.debug(f"_collect_chunk_jpegs: Phase 1 - {available_count}/{total_chunks} "
                  f"chunks ({ratio*100:.0f}%), need {min_available_ratio*100:.0f}%")
        
        # ═══════════════════════════════════════════════════════════════════════
        # PHASE 2: Download missing chunks using FULL remaining budget
        # ═══════════════════════════════════════════════════════════════════════
        # For chunks not in cache, submit download requests and wait.
        # Uses the FULL remaining time_budget to maximize chunk collection.
        # This ensures batch aopipeline gets maximum opportunity to reach threshold.
        
        # Determine download wait time, capped by the user's per-chunk wait.
        maxwait_cap = self.get_maxwait()
        wait_time = self._row_wait_seconds(
            0,
            time_budget,
            maxwait_cap,
        )
        
        if wait_time <= 0:
            log.debug(f"_collect_chunk_jpegs: No time for Phase 2 downloads")
            if return_partial:
                return jpeg_datas  # Return what we have
            return None
        
        # Find missing chunk indices
        missing_indices = [i for i, d in enumerate(jpeg_datas) if d is None]
        
        if not missing_indices:
            # Shouldn't happen, but handle gracefully
            return jpeg_datas
        
        # Submit all missing chunks for high-priority download
        for i in missing_indices:
            chunk = chunks[i]
            if self._is_live:
                _revive_for_request(chunk)
            if not chunk.in_queue and not chunk.in_flight and not chunk.ready.is_set():
                chunk.priority = 0  # Highest priority for live requests
                chunk_getter.submit(chunk)
        
        # Wait for downloads using chunk.ready events (avoids busy-wait polling).
        # Each chunk's ready Event is set when its download completes, so we
        # wake immediately instead of wasting up to 20ms per poll cycle.
        deadline = time.monotonic() + wait_time

        # Build list of still-pending chunk indices for event-driven wait
        still_pending = [i for i in missing_indices if jpeg_datas[i] is None]

        while still_pending and time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            # Wait on the first pending chunk's ready event (wakes on any completion)
            # Use short timeout so we can cycle through and check all chunks
            wait_timeout = min(0.1, remaining)
            chunks[still_pending[0]].ready.wait(timeout=wait_timeout)

            # Check all pending chunks for newly available data
            new_pending = []
            for i in still_pending:
                if jpeg_datas[i] is not None:
                    continue  # Already collected

                chunk = chunks[i]
                chunk_data = chunk.data  # TOCTOU-safe capture

                if chunk.ready.is_set() and chunk_data:
                    jpeg_datas[i] = chunk_data
                    available_count += 1
                else:
                    new_pending.append(i)

            still_pending = new_pending

            # Check if we have enough now
            ratio = available_count / total_chunks
            if ratio >= min_available_ratio:
                log.debug(f"_collect_chunk_jpegs: Phase 2 success - "
                          f"{available_count}/{total_chunks} ({ratio*100:.0f}%)")
                return jpeg_datas
        
        # Final check after deadline
        ratio = available_count / total_chunks
        if ratio >= min_available_ratio:
            log.debug(f"_collect_chunk_jpegs: Phase 2 final success - "
                      f"{available_count}/{total_chunks} ({ratio*100:.0f}%)")
            return jpeg_datas
        
        log.debug(f"_collect_chunk_jpegs: Threshold not met - "
                  f"{available_count}/{total_chunks} ({ratio*100:.0f}%), "
                  f"below {min_available_ratio*100:.0f}% threshold")
        
        # Store collected data for potential reuse by streaming builder
        # Even though ratio is below threshold, this data is still valuable
        self._last_collected_jpegs = jpeg_datas
        self._last_collected_ratio = ratio
        self._last_collected_missing = [i for i, d in enumerate(jpeg_datas) if d is None]
        
        # If return_partial requested, return what we collected (for build-as-is mode)
        if return_partial:
            return jpeg_datas
        
        return None

    @profiled_stage("dds.batch_build")
    def _try_aopipeline_build(self, time_budget=None, force_build_partial: bool = False) -> bool:
        """
        Attempt to build entire DDS using optimized aopipeline.
        
        This is the FAST PATH for live tile builds when chunks are available.
        Uses buffer pool and parallel native processing for ~5x speedup over
        the progressive pydds path.
        
        Strategy:
        1. Collect JPEG data using FULL remaining time_budget
        2. If threshold met OR force_build_partial=True: build with aopipeline
        3. Populate all mipmap buffers from result
        4. Return True on success, False to trigger streaming/fallback path
        
        Flow when fallbacks are disabled:
        - Collects chunks for full tile_time_budget
        - Builds with whatever is collected (fills missing with missing_color)
        - No handoff to streaming pipeline
        
        Flow when fallbacks are enabled:
        - Collects chunks for full tile_time_budget
        - If threshold met: builds directly
        - If threshold not met: returns False, streaming pipeline handles fallbacks
        
        Performance:
        - Success path: ~55-65ms (vs ~331ms for progressive)
        - Failure path: ~0-2ms overhead, then streaming path runs
        
        Thread Safety:
        - Caller should hold tile lock (or ensure single-threaded access)
        - Buffer pool has its own thread-safe acquire/release
        - Native build releases GIL during C execution
        
        Args:
            time_budget: TimeBudget - uses FULL remaining time for chunk collection
            force_build_partial: If True, build with whatever chunks are available
                                even if below threshold (for fallbacks-disabled mode)
        
        Returns:
            True if aopipeline build succeeded (all mipmaps populated)
            False if should fall back to streaming/progressive path
        """
        build_start = time.monotonic()
        
        # ═══════════════════════════════════════════════════════════════════════
        # CHECK 1: Is aopipeline enabled in config?
        # ═══════════════════════════════════════════════════════════════════════
        if not getattr(CFG.autoortho, 'live_aopipeline_enabled', True):
            return False
        
        # ═══════════════════════════════════════════════════════════════════════
        # CHECK 2: Is native DDS module available with required functions?
        # ═══════════════════════════════════════════════════════════════════════
        native_dds = _get_native_dds()
        if native_dds is None:
            log.debug(f"_try_aopipeline_build: Native DDS not available")
            return False
        
        if not hasattr(native_dds, 'build_from_jpegs_to_buffer'):
            log.debug(f"_try_aopipeline_build: build_from_jpegs_to_buffer not available")
            return False
        
        # ═══════════════════════════════════════════════════════════════════════
        # CHECK 3: Is buffer pool available?
        # ═══════════════════════════════════════════════════════════════════════
        pool = _get_dds_buffer_pool()
        if pool is None:
            log.debug(f"_try_aopipeline_build: Buffer pool not available")
            return False
        
        # ═══════════════════════════════════════════════════════════════════════
        # STEP 1: Collect JPEG data from chunks using FULL remaining budget
        # ═══════════════════════════════════════════════════════════════════════
        # Uses the entire remaining time_budget to maximize chunk collection.
        # If force_build_partial is True, we'll build with whatever we get.
        jpeg_datas = self._collect_chunk_jpegs(
            self.max_zoom,
            time_budget=time_budget,
            min_available_ratio=1.0,
            return_partial=force_build_partial  # Return data even if below threshold
        )
        
        if jpeg_datas is None:
            # Threshold not met and not forcing partial build
            log.debug(f"_try_aopipeline_build: Threshold not met for {self.id}, "
                      f"deferring to streaming pipeline for fallbacks")
            return False
        
        # ═══════════════════════════════════════════════════════════════════════
        # STEP 2: Acquire buffer from pool (PRIORITY_LIVE = front of queue)
        # ═══════════════════════════════════════════════════════════════════════
        # Live tiles are "premium clients" - they always go to the front of the
        # queue and are served before any prefetch tiles. Uses blocking acquire
        # with priority queue (bank-queue style) - no fallback allocation.
        # ═══════════════════════════════════════════════════════════════════════
        wait_start = time.monotonic()
        try:
            # Get timeout from remaining time budget or use default
            if time_budget is not None and hasattr(time_budget, 'remaining'):
                acquire_timeout = max(1.0, time_budget.remaining)
            else:
                acquire_timeout = 30.0  # Default 30s timeout
            
            buffer, buffer_id = pool.acquire(timeout=acquire_timeout, priority=PRIORITY_LIVE)
            
            # Track queue wait time
            wait_time_ms = (time.monotonic() - wait_start) * 1000
            record_stage(
                "dds.buffer_pool_wait",
                wait_time_ms,
                tile_id=self.id,
                details={"path": "batch"},
            )
            note_build_slot(wait_time_ms)
            if wait_time_ms > 10:  # Only track significant waits
                bump('live_queue_wait_count')
                log.debug(f"_try_aopipeline_build: Waited {wait_time_ms:.0f}ms for buffer for {self.id}")

        except TimeoutError:
            wait_time_ms = (time.monotonic() - wait_start) * 1000
            note_build_slot(wait_time_ms, timed_out=True)
            record_stage(
                "dds.buffer_pool_wait",
                wait_time_ms,
                tile_id=self.id,
                outcome="timeout",
                details={"path": "batch"},
            )
            log.debug(f"_try_aopipeline_build: Queue timeout after {wait_time_ms:.0f}ms for {self.id}")
            bump('live_queue_timeout')
            return False
        
        build_success = False
        
        try:
            # ═══════════════════════════════════════════════════════════════
            # STEP 3: Get DDS format settings
            # ═══════════════════════════════════════════════════════════════
            dxt_format = CFG.pydds.format.upper()
            if dxt_format in ("DXT1", "BC1"):
                dxt_format = "BC1"
            else:
                dxt_format = "BC3"
            
            missing_color = tuple(CFG.autoortho.missing_color[:3]) if hasattr(CFG.autoortho, 'missing_color') else (66, 77, 55)
            
            # ═══════════════════════════════════════════════════════════════
            # STEP 4: Build DDS with native aopipeline
            # ═══════════════════════════════════════════════════════════════
            generation = self._mm0_rows.next_generation()
            self._mm0_rows.mark_building(range(self.chunks_per_col))
            source_manifest = bytearray(
                int(
                    MipmapSource.TARGET_PROVIDER
                    if data is not None
                    else MipmapSource.MISSING_COLOR
                )
                for data in jpeg_datas
            )
            native_start = time.monotonic()
            with self._source_lease(jpeg_datas):
                with _native_build_context() as threads:
                    result = native_dds.build_from_jpegs_to_buffer(
                        buffer,
                        jpeg_datas,
                        format=dxt_format,
                        missing_color=missing_color,
                        max_threads=threads
                    )
            record_stage(
                "dds.native_compute",
                (time.monotonic() - native_start) * 1000.0,
                tile_id=self.id,
                outcome="ok" if result.success else "failed",
                details={"path": "batch", "threads": threads},
            )

            if not result.success:
                log.debug(f"_try_aopipeline_build: Native build failed for {self.id}: {result.error}")
                bump('live_aopipeline_build_failed')
                return False
            
            if result.bytes_written < 128:
                log.debug(f"_try_aopipeline_build: Build produced too few bytes: {result.bytes_written}")
                return False
            
            # ═══════════════════════════════════════════════════════════════
            # STEP 5: Copy DDS to bytes and populate tile's DDS structure
            # ═══════════════════════════════════════════════════════════════
            # Use to_bytes() to extract from buffer
            dds_bytes = result.to_bytes()
            self._mark_painted_chunks_missing(
                None,
                _dds_mm0_reader(self, dds_bytes),
                source_manifest,
                missing_color,
            )
            row_results = self._make_mm0_results_from_dds(
                dds_bytes,
                source_manifest,
                generation=generation,
            )
            manifests = {
                row_result.manifest.row_index: row_result.manifest
                for row_result in row_results
            }
            
            # Reuse existing _populate_dds_from_prebuilt (proven, tested)
            # This populates all mipmap buffers and marks them as retrieved
            if not self._populate_dds_from_prebuilt(dds_bytes, manifests):
                log.debug(f"_try_aopipeline_build: Failed to populate DDS for {self.id}")
                bump('live_aopipeline_populate_failed')
                return False
            
            # Success!
            build_time = (time.monotonic() - build_start) * 1000
            log.debug(f"_try_aopipeline_build: SUCCESS for {self.id} - "
                      f"{result.bytes_written} bytes in {build_time:.0f}ms")
            build_success = True
            
            self._finalize_build(
                dds_bytes=dds_bytes,
                mipmap_zero_manifest=manifests,
            )
            
        except Exception as e:
            log.debug(f"_try_aopipeline_build: Exception for {self.id}: {e}")
            bump('live_aopipeline_exception')
            build_success = False
        
        finally:
            # Always release buffer back to pool
            pool.release(buffer_id)
        
        return build_success

    @profiled_stage("dds.streaming_build")
    def _try_streaming_aopipeline_build(self, time_budget=None) -> bool:
        """
        Build DDS using streaming aopipeline with fallback integration.
        
        This is the new streaming builder approach that:
        1. Accepts chunks incrementally as they download
        2. Applies user-configured fallbacks for missing chunks
        3. Uses the same logic for both live and prefetch paths
        
        Flow:
        1. Acquire streaming builder from pool
        2. Submit download requests for all chunks
        3. As chunks complete:
           a. If success: add_chunk with JPEG data
           b. If fail: resolve fallback, add_fallback_image or mark_missing
        4. When all chunks processed OR budget exhausted: finalize
        
        Args:
            time_budget: Optional TimeBudget to limit processing time
        
        Returns:
            True if build succeeded, False to fall back to progressive path
        """
        build_start = time.monotonic()
        
        # Check if streaming builder is enabled
        if not getattr(CFG.autoortho, 'streaming_builder_enabled', True):
            return False
        
        # Check if native DDS module is available
        # Handle imports for both frozen (PyInstaller) and direct Python execution
        try:
            from autoortho.aopipeline.AoDDS import get_default_builder_pool, get_default_pool
            from autoortho.aopipeline.fallback_resolver import FallbackResolver, TimeBudget as FBTimeBudget
        except ImportError:
            try:
                from aopipeline.AoDDS import get_default_builder_pool, get_default_pool
                from aopipeline.fallback_resolver import FallbackResolver, TimeBudget as FBTimeBudget
            except ImportError as e:
                log.debug(f"_try_streaming_aopipeline_build: Imports not available: {e}")
                return False
        
        builder_pool = get_default_builder_pool()
        if builder_pool is None:
            log.debug(f"_try_streaming_aopipeline_build: Builder pool not available")
            return False
        
        # Get configuration
        fallback_level = self._get_fallback_level()
        dxt_format = CFG.pydds.format.upper()
        if dxt_format in ("DXT1", "BC1"):
            dxt_format = "BC1"
        else:
            dxt_format = "BC3"
        
        missing_color = tuple(CFG.autoortho.missing_color[:3]) if hasattr(CFG.autoortho, 'missing_color') else (66, 77, 55)
        
        # Network fallback is handled separately.
        resolver = self._new_fallback_resolver(fallback_level)
        
        # ═══════════════════════════════════════════════════════════════════════
        # OPTIMIZATION: Reuse data collected by batch aopipeline
        # ═══════════════════════════════════════════════════════════════════════
        # Check for pre-collected data BEFORE acquiring builder so we can set nocopy_mode
        pre_collected = getattr(self, '_last_collected_jpegs', None)
        pre_collected_missing = getattr(self, '_last_collected_missing', None)
        use_precollected = (pre_collected is not None and pre_collected_missing is not None)
        
        # Keep references alive for zero-copy mode (cleared after finalize).
        # Builder acquisition is delayed until data/fallback collection is done
        # so scarce native builder slots are not held during network/disk waits.
        jpeg_refs_for_nocopy = []
        source_lease = None
        final_ready_chunks = []
        builder = None
        
        try:
            
            # Ensure chunks are created for target zoom
            self._create_chunks(self.max_zoom)
            grid = self.chunks.get(self.max_zoom)
            chunks = grid.materialized() if grid is not None else ()
            
            if not chunks:
                log.debug(f"_try_streaming_aopipeline_build: No chunks for {self.id}")
                # Clear pre-collected data to free memory on early return
                self._last_collected_jpegs = None
                self._last_collected_missing = None
                self._last_collected_ratio = None
                return False
            
            # Streaming builder now uses time_budget for download waits (not deprecated max_download_wait)
            # Default to 5s if no budget provided
            maxwait_cap = self.get_maxwait()
            max_wait = self._row_wait_seconds(
                0,
                time_budget,
                maxwait_cap,
            )
            
            if use_precollected:
                # Use pre-collected data from batch attempt
                log.debug(f"_try_streaming_aopipeline_build: Reusing {len(pre_collected) - len(pre_collected_missing)} "
                          f"chunks from batch collection (missing: {len(pre_collected_missing)})")
                
                ready_chunks = [(i, data) for i, data in enumerate(pre_collected) if data is not None]
                if ready_chunks:
                    final_ready_chunks.extend(ready_chunks)
                
                # Use pre-computed missing indices
                pending_indices = list(pre_collected_missing)
                
                # Clear the cached data (used once)
                self._last_collected_jpegs = None
                self._last_collected_missing = None
                self._last_collected_ratio = None
            else:
                # No pre-collected data - collect from scratch
                pending_indices = []
                ready_chunks = []
                for i, chunk in enumerate(chunks):
                    if chunk.ready.is_set() and chunk.data:
                        ready_chunks.append((i, chunk.data))
                    else:
                        # Queue for download if not already
                        if not chunk.in_queue and not chunk.in_flight:
                            chunk.priority = 0  # High priority for live
                            chunk_getter.submit(chunk)
                        pending_indices.append(i)
                
                if ready_chunks:
                    final_ready_chunks.extend(ready_chunks)
            
            # Phase 2: Wait for pending downloads, then collect results
            # Single wait with reasonable timeout - much more efficient than iterating
            if pending_indices:
                # Wait for all pending chunks with a single timeout
                wait_deadline = time.monotonic() + max_wait
                for i in pending_indices:
                    remaining_wait = max(0.01, wait_deadline - time.monotonic())
                    chunks[i].ready.wait(timeout=remaining_wait)
                    if time_budget and time_budget.exhausted:
                        break  # Budget exhausted, stop waiting
            
            # Phase 3: Process all pending chunks - batch add successful, collect failures
            streaming_mm0_missing = []
            streaming_mm0_fallback = []
            streaming_sources = bytearray(
                [int(MipmapSource.MISSING_COLOR)]
                * (self.chunks_per_row * self.chunks_per_col)
            )
            newly_ready = []
            failed_indices = []
            for i in pending_indices:
                chunk = chunks[i]
                if chunk.ready.is_set() and chunk.data:
                    newly_ready.append((i, chunk.data))
                else:
                    failed_indices.append(i)
            
            if newly_ready:
                final_ready_chunks.extend(newly_ready)
            for index, _data in final_ready_chunks:
                streaming_sources[index] = int(
                    MipmapSource.TARGET_PROVIDER
                )
            
            # Phase 4: Resolve fallbacks for failed chunks.
            # Always attempt fallback resolution even if the main time budget is
            # exhausted: the resolver only does disk cache lookups and mipmap
            # scaling (downloader=None) which are fast, sub-second operations.
            fallback_results = []
            if failed_indices:
                # When main budget is exhausted, give fallback resolution a
                # fresh budget for disk-only operations (no network), using the
                # user-configured fallback_timeout.
                fallback_resolve_budget = float(getattr(CFG.autoortho, 'fallback_timeout', 30.0))
                resolve_deadline_secs = max(1.0, max_wait) if not (time_budget and time_budget.exhausted) else fallback_resolve_budget
                shared_fb_budget = FBTimeBudget(resolve_deadline_secs)

                # Resolve serially because AoImage/aodds native paths are not
                # consistently thread-safe under fallback scaling.
                for idx in failed_indices:
                    if shared_fb_budget.exhausted:
                        log.debug(f"_try_streaming_aopipeline_build: Fallback budget exhausted for {self.id}")
                        break

                    chunk_col, chunk_row = self._max_zoom_chunk_coords(idx)
                    try:
                        with profile_span(
                            "image.fallback_resolve",
                            tile_id=self.id,
                            details={
                                "chunk_index": idx,
                                "zoom": self.max_zoom,
                            },
                        ) as fallback_span:
                            resolved = resolver.resolve_with_source(
                                chunk_col, chunk_row, self.max_zoom,
                                target_mipmap=0,
                                time_budget=shared_fb_budget
                            )
                            if resolved is None:
                                rgba, source_name = None, None
                            else:
                                rgba, source_name = resolved
                            if rgba is None:
                                fallback_span.outcome = "miss"
                        fallback_results.append((idx, rgba, source_name))
                    except Exception as e:
                        log.debug(f"_try_streaming_aopipeline_build: Fallback failed for {self.id} chunk {idx}: {e}")
                        fallback_results.append((idx, None, None))

            config = {
                'chunks_per_side': self.chunks_per_row,
                'format': dxt_format,
                'missing_color': missing_color,
                'nocopy_mode': use_precollected,
            }
            if time_budget is not None and hasattr(time_budget, 'remaining'):
                builder_timeout = max(1.0, time_budget.remaining)
            else:
                builder_timeout = 30.0

            wait_start = time.monotonic()
            builder = builder_pool.acquire(config=config, timeout=builder_timeout)
            if not builder:
                wait_time_ms = (time.monotonic() - wait_start) * 1000
                record_stage(
                    "dds.builder_pool_wait",
                    wait_time_ms,
                    tile_id=self.id,
                    outcome="timeout",
                )
                log.debug(f"_try_streaming_aopipeline_build: Builder pool timeout after {wait_time_ms:.0f}ms")
                bump('streaming_builder_queue_timeout')
                note_build_slot(wait_time_ms, timed_out=True)
                return False

            wait_time_ms = (time.monotonic() - wait_start) * 1000
            note_build_slot(wait_time_ms)
            record_stage(
                "dds.builder_pool_wait",
                wait_time_ms,
                tile_id=self.id,
            )
            if wait_time_ms > 10:
                bump('streaming_builder_queue_wait_count')

            if final_ready_chunks:
                source_lease = self._source_lease(
                    data for _index, data in final_ready_chunks
                )
                builder.add_chunks_batch_nocopy(final_ready_chunks, jpeg_refs_for_nocopy)

            if failed_indices:
                # Apply fallback results to builder
                resolved_indices = set()
                for idx, rgba, source_name in fallback_results:
                    resolved_indices.add(idx)
                    if rgba:
                        builder.add_fallback_image(idx, rgba)
                        streaming_mm0_fallback.append(idx)
                        streaming_sources[idx] = int(
                            self._provenance_from_name(source_name)
                        )
                    else:
                        builder.mark_missing(idx)
                        streaming_mm0_missing.append(idx)
                
                # Mark unresolved chunks as missing
                for i in failed_indices:
                    if i not in resolved_indices:
                        builder.mark_missing(i)
                        streaming_mm0_missing.append(i)
            
            # Finalize: acquire DDS buffer and build
            pool = _get_dds_buffer_pool()
            if pool is None:
                log.debug(f"_try_streaming_aopipeline_build: DDS buffer pool not available")
                return False
            
            # BLOCKING ACQUIRE: Wait for buffer (bank-queue style)
            # Live streaming builds use PRIORITY_LIVE (front of queue)
            wait_start = time.monotonic()
            try:
                # Use remaining time budget as timeout
                if time_budget is not None and hasattr(time_budget, 'remaining'):
                    acquire_timeout = max(1.0, time_budget.remaining)
                else:
                    acquire_timeout = 30.0
                
                buffer, buffer_id = pool.acquire(timeout=acquire_timeout, priority=PRIORITY_LIVE)
                
                wait_time_ms = (time.monotonic() - wait_start) * 1000
                record_stage(
                    "dds.buffer_pool_wait",
                    wait_time_ms,
                    tile_id=self.id,
                    details={"path": "streaming"},
                )
                note_build_slot(wait_time_ms)
                if wait_time_ms > 10:
                    bump('streaming_queue_wait_count')

            except TimeoutError:
                note_build_slot((time.monotonic() - wait_start) * 1000.0, timed_out=True)
                record_stage(
                    "dds.buffer_pool_wait",
                    (time.monotonic() - wait_start) * 1000.0,
                    tile_id=self.id,
                    outcome="timeout",
                    details={"path": "streaming"},
                )
                log.debug(f"_try_streaming_aopipeline_build: Queue timeout for {self.id}")
                bump('streaming_queue_timeout')
                return False
            
            try:
                native_start = time.monotonic()
                with _native_build_context() as threads:
                    result = builder.finalize(buffer, max_threads=threads)
                record_stage(
                    "dds.native_compute",
                    (time.monotonic() - native_start) * 1000.0,
                    tile_id=self.id,
                    outcome="ok" if result.success else "failed",
                    details={"path": "streaming", "threads": threads},
                )
                if result.success and result.bytes_written >= 128:
                    dds_bytes = bytes(buffer[:result.bytes_written])
                    self._mark_painted_chunks_missing(
                        builder,
                        _dds_mm0_reader(self, dds_bytes),
                        streaming_sources,
                        missing_color,
                    )
                    generation = self._mm0_rows.next_generation()
                    self._mm0_rows.mark_building(
                        range(self.chunks_per_col)
                    )
                    row_results = self._make_mm0_results_from_dds(
                        dds_bytes,
                        streaming_sources,
                        generation=generation,
                    )
                    manifests = {
                        row_result.manifest.row_index:
                        row_result.manifest
                        for row_result in row_results
                    }
                    if self._populate_dds_from_prebuilt(
                        dds_bytes,
                        manifests,
                    ):
                        build_time = (time.monotonic() - build_start) * 1000
                        status = builder.get_status()
                        log.debug(f"_try_streaming_aopipeline_build: SUCCESS for {self.id} - "
                                  f"{result.bytes_written} bytes in {build_time:.0f}ms "
                                  f"(decoded={status['chunks_decoded']}, fallback={status['chunks_fallback']}, "
                                  f"missing={status['chunks_missing']})")
                        bump('streaming_builder_success')
                        
                        self._finalize_build(
                            dds_bytes=dds_bytes,
                            mipmap_zero_manifest=manifests,
                        )
                        
                        return True
                
                log.debug(f"_try_streaming_aopipeline_build: Finalize failed for {self.id}")
                bump('streaming_builder_finalize_failed')
                return False
                
            finally:
                pool.release(buffer_id)
        
        except Exception as e:
            log.debug(f"_try_streaming_aopipeline_build: Exception for {self.id}: {e}")
            bump('streaming_builder_exception')
            return False
        
        finally:
            # Clear JPEG refs to release memory held for zero-copy mode
            jpeg_refs_for_nocopy.clear()
            if source_lease is not None:
                source_lease.close()
            if builder is not None:
                builder.release()

    def _get_fallback_level(self) -> int:
        """
        Get numeric fallback level from config.
        
        Returns:
            0 = none (no fallbacks)
            1 = cache (disk cache + mipmap scaling)  
            2 = full (all fallbacks including network)
        """
        if _prefetch_quality_mode() == PrefetchQualityMode.STRICT_TARGET:
            return 0
        level_str = str(getattr(CFG.autoortho, 'fallback_level', 'cache')).lower()
        if level_str == 'none':
            return 0
        elif level_str == 'full':
            return 2
        else:  # 'cache' or default
            return 1

    def mark_live(self, time_budget=None) -> None:
        """
        Mark tile as live (X-Plane requested via FUSE).
        
        Triggers transition from prefetch to live mode:
        - Sets _is_live flag
        - Applies time budget to remaining work (for streaming builder)
        - Boosts priority of any in-flight chunk downloads
        - Signals transition event for waiting prefetch thread
        
        Args:
            time_budget: Optional TimeBudget from the request (used by streaming builder)
        
        Note: For normal request flow, the budget is passed through the call chain
        (read_dds_bytes -> get_bytes -> get_mipmap -> get_img). The _tile_time_budget
        is stored here specifically for the streaming builder which runs in a separate
        context and needs access to the request's budget.
        """
        coordinator = prefetch_coordinator
        if coordinator is not None:
            coordinator.promote_tile(self)

        if self._is_live:
            return  # Already live
        
        self._is_live = True
        
        # Store time budget for streaming builder (which runs in separate context).
        # A per-read band budget (wait_bands) must not replace the tile's own:
        # later reads take their band wait from what the tile has left.
        if time_budget is not None:
            with self._time_budget_lock:
                if self._tile_time_budget is None:
                    self._tile_time_budget = time_budget
        
        # Boost priority of any queued/in-flight background downloads at every
        # zoom: lower-mipmap chunks feed the mipmaps X-Plane reads first and
        # the fallbacks mipmap zero needs, so leaving them at prefetch
        # priority delayed exactly the imagery that avoids missing color.
        with self._lock:
            grids = tuple(self.chunks.values())
        reprioritize = False
        raised_to = PRIORITY_LIVE
        if self._read_band is not None and streaming_options.flag("band_priorities"):
            # Raised to the reader's band, never lowered: a far read must not
            # jump ahead of near ones.
            raised_to = wait_bands.chunk_priority(self._read_band, 0)
        for grid in grids:
            for chunk in grid:
                if not hasattr(chunk, 'priority'):
                    continue
                if getattr(chunk, 'in_flight', False) or getattr(chunk, 'in_queue', False):
                    try:
                        current = float(chunk.priority)
                    except (TypeError, ValueError):
                        current = float(PRIORITY_PREFETCH)
                    chunk.priority = min(current, raised_to)
                    chunk.prefetch = False
                    reprioritize = True

        if reprioritize and chunk_getter is not None:
            chunk_getter.reprioritize_queue()
        
        # Signal transition to any waiting prefetch thread
        if self._live_transition_event is not None:
            self._live_transition_event.set()
        
        log.debug(f"Tile {self.id} transitioned to LIVE mode")

    def _get_quick_zoom(self, quick_zoom=0, min_zoom=None):
        """Calculate tile parameters for the given zoom level.
        
        Args:
            quick_zoom: Target zoom level (0 means use max_zoom)
            min_zoom: Minimum allowed zoom level
            
        Returns:
            Tuple of (col, row, width, height, zoom, zoom_diff)
            
        Note: Coordinates are ALWAYS scaled based on the difference between
        tilename_zoom and the effective zoom level. This ensures chunks are
        created at the correct geographic location regardless of zoom level.
        """
        # Handle simple case: no quick zoom specified (use max_zoom)
        if not quick_zoom:
            # Still need to scale coordinates if tilename_zoom != max_zoom
            # E.g., a ZL18 tile (.ter file) building at max_zoom=17 needs coords scaled by 2
            tilename_zoom_diff = self.tilename_zoom - self.max_zoom
            if tilename_zoom_diff == 0:
                # No scaling needed - common fast path
                return (self.col, self.row, self.width, self.height, self.max_zoom, 0)
            else:
                # Scale coordinates for zoom level difference
                def scale_by_zoom_diff(value, diff):
                    if diff >= 0:
                        return value >> diff
                    else:
                        return value << (-diff)
                scaled_col = scale_by_zoom_diff(self.col, tilename_zoom_diff)
                scaled_row = scale_by_zoom_diff(self.row, tilename_zoom_diff)
                scaled_width = max(1, scale_by_zoom_diff(self.width, tilename_zoom_diff))
                scaled_height = max(1, scale_by_zoom_diff(self.height, tilename_zoom_diff))
                return (scaled_col, scaled_row, scaled_width, scaled_height, self.max_zoom, 0)
        
        quick_zoom = int(quick_zoom)
        
        # Calculate the maximum zoom difference this tile can support
        max_supported_diff = min(self.max_zoom - quick_zoom, self.max_mipmap)
        
        # Determine minimum zoom level if not provided
        if min_zoom is None:
            min_zoom = max(self.max_zoom - max_supported_diff, self.min_zoom)
        
        # Clamp quick_zoom to minimum allowed value
        effective_zoom = max(quick_zoom, min_zoom)
        
        # Calculate actual zoom difference (limited by max_mipmap)
        zoom_diff = min(self.max_zoom - effective_zoom, self.max_mipmap)

        # Calculate tilename zoom difference
        tilename_zoom_diff = self.tilename_zoom - effective_zoom
        
        # Scale coordinates and dimensions based on zoom difference
        def scale_by_zoom_diff(value, diff):
            """Scale a value by 2^diff (positive diff scales down, negative scales up)"""
            if diff >= 0:
                return value >> diff  
            else:
                return value << (-diff)  
        
        scaled_col = scale_by_zoom_diff(self.col, tilename_zoom_diff)
        scaled_row = scale_by_zoom_diff(self.row, tilename_zoom_diff)
        scaled_width = max(1, scale_by_zoom_diff(self.width, tilename_zoom_diff))
        scaled_height = max(1, scale_by_zoom_diff(self.height, tilename_zoom_diff))
        
        return (scaled_col, scaled_row, scaled_width, scaled_height, effective_zoom, zoom_diff)


    def fetch(self, quick_zoom=0, background=False):
        
        self._create_chunks(quick_zoom)
        col, row, width, height, zoom, zoom_diff = self._get_quick_zoom(quick_zoom)

        grid = self.chunks[zoom]
        for chunk in grid.ensure_all():
            chunk_getter.submit(chunk)

        for chunk in grid.ensure_all():
            ret = chunk.ready.wait()
            if not ret:
                log.error("Failed to get chunk.")

        return True
    
    def _populate_dds_from_prebuilt(
        self,
        prebuilt_bytes: bytes,
        mipmap_zero_manifest=None,
        *,
        persisted=False,
    ) -> bool:
        """
        Populate DDS mipmap buffers from prebuilt byte buffer.
        
        This copies the prebuilt DDS data into the tile's DDS structure
        so that subsequent reads work correctly without re-checking the cache.
        
        Note: Native aopipeline generates mipmaps down to 4×4 (the minimum DDS
        block size), while Python pydds.DDS creates structures down to 1×1.
        For an 8K tile, this means native produces 12 mipmaps but Python expects 14.
        We propagate the smallest mipmap's data to trailing mipmaps to match
        what pydds.gen_mipmaps() does.
        
        Args:
            prebuilt_bytes: Complete DDS file as bytes (including 128-byte header)
            
        Returns:
            True if successful, False if DDS structure is invalid
        """
        if self.dds is None:
            return False
        
        if not prebuilt_bytes or len(prebuilt_bytes) < 128:
            return False
        
        try:
            populated = getattr(self, '_dds_populated_mipmaps', None)
            includes_mm0 = populated is None or 0 in populated
            manifests = dict(
                mipmap_zero_manifest
                if mipmap_zero_manifest is not None
                else self._loaded_mm0_manifests
            )
            row_results = ()
            if includes_mm0:
                if set(manifests) != set(range(self.chunks_per_col)):
                    log.debug(
                        "Prebuilt DDS rejected without complete row manifests: %s",
                        self.id,
                    )
                    return False
                mm0 = self.dds.mipmap_list[0]
                row_bytes = mm0.length // self.chunks_per_col
                row_results = tuple(
                    CompressedRowResult(
                        prebuilt_bytes[
                            mm0.startpos + row * row_bytes:
                            mm0.startpos + (row + 1) * row_bytes
                        ],
                        manifests[row],
                    )
                    for row in range(self.chunks_per_col)
                )

            def install_prebuilt(_committed=None):
                # The prebuilt bytes include the 128-byte DDS header followed by mipmap data.
                self.ready.clear()
                try:
                    self._install_prebuilt_mipmaps(prebuilt_bytes, populated)
                finally:
                    self.ready.set()

            if includes_mm0:
                if not self._commit_mm0_rows(row_results, install_prebuilt):
                    return False
            else:
                with self._dds_write_lock:
                    install_prebuilt()

            log.debug(f"Populated DDS from prebuilt cache for {self} "
                      f"(populated={sorted(populated) if populated else 'all'})")
            self._prepopulated = True
            if persisted:
                return self._finalize_build(
                    dds_bytes=prebuilt_bytes,
                    mipmap_zero_manifest=manifests,
                    persisted=True,
                )
            return True
        except Exception as e:
            log.warning(f"Failed to populate DDS from prebuilt: {e}")
            return False

    def _install_prebuilt_mipmaps(self, prebuilt_bytes, populated):
        """Install prevalidated prebuilt mipmaps while the DDS write lock is held."""
        # We need to populate each mipmap's databuffer.
        last_valid_mm_data = None
        last_valid_mm_idx = -1

        for mm in self.dds.mipmap_list:
            if mm.startpos >= len(prebuilt_bytes):
                if last_valid_mm_data is not None:
                    for trailing_mm in self.dds.mipmap_list[mm.idx:]:
                        if populated is not None and trailing_mm.idx not in populated:
                            continue
                        self.dds.replace_mipmap_dense(
                            trailing_mm.idx,
                            last_valid_mm_data,
                        )
                break

            if populated is not None and mm.idx not in populated:
                continue

            mm_end = min(mm.endpos, len(prebuilt_bytes))
            if mm_end <= mm.startpos:
                if last_valid_mm_data is not None:
                    for trailing_mm in self.dds.mipmap_list[mm.idx:]:
                        if populated is not None and trailing_mm.idx not in populated:
                            continue
                        self.dds.replace_mipmap_dense(
                            trailing_mm.idx,
                            last_valid_mm_data,
                        )
                break

            mm_data = prebuilt_bytes[mm.startpos:mm_end]
            self.dds.replace_mipmap_dense(mm.idx, mm_data)
            last_valid_mm_data = mm_data
            last_valid_mm_idx = mm.idx
        return last_valid_mm_idx
   
    def find_mipmap_pos(self, offset):
        for m in self.dds.mipmap_list:
            if offset < m.endpos:
                return m.idx
        return self.dds.mipmap_list[-1].idx

    def _partial_row_range(self, mipmap, offset, length):
        mm = self.dds.mipmap_list[mipmap]
        height_px = max(4, int(self.dds.height) >> mipmap)
        total_rows = max(1, math.ceil(height_px / 256))
        bytes_per_chunk_row = math.ceil(mm.length / total_rows)
        mm_offset = max(0, int(offset) - mm.startpos)
        startrow = min(total_rows - 1, mm_offset // bytes_per_chunk_row)
        end_byte = mm_offset + max(0, int(length) - 1)
        endrow = min(total_rows - 1, end_byte // bytes_per_chunk_row)
        return startrow, max(startrow, endrow), bytes_per_chunk_row, total_rows

    def _partial_composition_rows(self, mipmap, startrow, endrow):
        """Map target DDS rows to source rows at the effective clamped zoom."""
        target_width = max(4, int(self.dds.width) >> mipmap)
        target_height = max(4, int(self.dds.height) >> mipmap)
        requested_zoom = min(self.max_zoom - mipmap, self.max_zoom)
        _, _, source_width, source_height, _, _ = self._get_quick_zoom(
            requested_zoom,
            self.min_zoom,
        )
        source_width *= 256
        source_height *= 256

        if (
            source_width % target_width
            or source_height % target_height
        ):
            raise ValueError(
                f"Cannot map {source_width}x{source_height} source image "
                f"onto {target_width}x{target_height} mipmap {mipmap}"
            )

        width_scale = source_width // target_width
        height_scale = source_height // target_height
        if (
            width_scale != height_scale
            or width_scale < 1
            or width_scale & (width_scale - 1)
        ):
            raise ValueError(
                f"Invalid source scale {width_scale}x{height_scale} "
                f"for mipmap {mipmap}"
            )

        reduction_steps = width_scale.bit_length() - 1
        source_rows = max(1, source_height // 256)
        source_startrow = min(
            source_rows - 1,
            startrow * width_scale,
        )
        source_endrow = min(
            source_rows - 1,
            ((endrow + 1) * width_scale) - 1,
        )
        return source_startrow, source_endrow, reduction_steps

    def _maybe_promote_partial_cache_to_mm0(self, requested_mipmap: int) -> bool:
        """Promote cache-backed work without eagerly materializing mipmap zero."""
        if requested_mipmap != 0:
            # Lower mipmap reads retain only lightweight cache metadata. If
            # X-Plane later requests mipmap zero, its exact row range is built
            # through the normal live coordinator.
            bump("partial_mm0_promotion_metadata_only")
            return False
        if prefetch_coordinator is not None:
            prefetch_coordinator.promote_tile(self)
        bump("partial_mm0_promotion_deferred_to_live_rows")
        return False

    def get_bytes(self, offset, length, time_budget=None):
        """
        Get bytes from DDS at specified offset.
        
        Args:
            offset: Byte offset in DDS file
            length: Number of bytes to read
            time_budget: TimeBudget for this request (created fresh in read_dds_bytes)
        """
        # Guard against races where tile is being closed and DDS is cleared
        if self.dds is None:
            log.debug(f"GET_BYTES: DDS is None for {self}, likely closing; skipping")
            return True

        transition_budget = time_budget
        if not self._is_live and transition_budget is None:
            transition_budget = TimeBudget(wait_bands.tile_budget_seconds())
        self.mark_live(transition_budget)

        requested_mipmap = self.find_mipmap_pos(offset)

        # ═══════════════════════════════════════════════════════════════════
        # PERSISTENT DDS CACHE: Check Dynamic DDS Cache first (disk, cross-session)
        # ═══════════════════════════════════════════════════════════════════
        # The persistent cache survives across sessions. On a warm start this
        # provides ~1-2ms per tile vs ~390ms for a full rebuild.
        if dynamic_dds_cache is not None and not self._prepopulated:
            cache_has_requested_mipmap = True
            try:
                meta = self._dds_cache_metadata()
                populated = meta.get("populated_mipmaps") if meta else None
                if populated is not None and 0 not in populated:
                    cache_has_requested_mipmap = False
                    if TRACE_READS:
                        log.debug(
                            f"GET_BYTES: DDS cache entry for {self.id} is partial "
                            f"and missing mipmap 0; ignoring partial cache"
                        )
                    bump("dynamic_dds_cache_skip_partial_missing_mm0")
                    self._maybe_promote_partial_cache_to_mm0(requested_mipmap)
                elif populated is not None and requested_mipmap not in populated:
                    cache_has_requested_mipmap = False
                    log.debug(
                        f"GET_BYTES: DDS cache entry for {self.id} is partial "
                        f"and missing mipmap {requested_mipmap}; using live build"
                    )
                    bump("dynamic_dds_cache_skip_missing_mipmap")
            except Exception:
                cache_has_requested_mipmap = False

            cached_bytes = (
                dynamic_dds_cache.load(self.id, self.max_zoom, self)
                if cache_has_requested_mipmap else None
            )
            if cached_bytes is not None:
                if self._populate_dds_from_prebuilt(
                    cached_bytes,
                    self._loaded_mm0_manifests,
                    persisted=True,
                ):
                    # FIX: Only return early if mm0 was actually populated.
                    # Partial DDS entries (from store_incremental) contain mm4-12 but
                    # NOT mm0. Returning True here would serve empty mm0 data to X-Plane
                    # and set _prepopulated=True, permanently blocking the complete DDS
                    # from being loaded later. This is the root cause of the 2.1.0
                    # pixelation regression: partial cache hit → empty mm0 served →
                    # complete DDS from BackgroundDDSBuilder never loaded.
                    if self.dds and self.dds.mipmap_list and self.dds.mipmap_list[0].retrieved:
                        log.debug(f"GET_BYTES: Dynamic DDS cache HIT (complete) for {self.id}")
                        bump('dynamic_dds_cache_hit')
                        return True
                    else:
                        log.debug(f"GET_BYTES: Dynamic DDS cache HIT (partial, mm0 missing) for {self.id} "
                                  f"— falling through to build paths")
                        bump('dynamic_dds_cache_hit_partial')
                else:
                    log.debug(f"GET_BYTES: Dynamic DDS cache hit but populate failed for {self.id}")
                    bump('dynamic_dds_cache_populate_fail')
        # ═══════════════════════════════════════════════════════════════════
        
        # ═══════════════════════════════════════════════════════════════════
        # PREFETCH-TO-LIVE TRANSITION: Check if tile is being prebuilt
        # ═══════════════════════════════════════════════════════════════════
        # If BackgroundDDSBuilder is currently processing this tile, briefly
        # wait for a safely promoted build before falling through to live work.
        if self._active_streaming_builder is not None:
            transition_budget = (
                self._tile_time_budget or time_budget
            )
            if transition_budget is None:
                transition_budget = TimeBudget(wait_bands.tile_budget_seconds())
            # Wait briefly for prefetch to complete with boosted priority
            if self._live_transition_event is not None:
                wait_time = min(transition_budget.remaining, 2.0)
                if self._live_transition_event.wait(timeout=wait_time):
                    if dynamic_dds_cache is not None:
                        cached_bytes = dynamic_dds_cache.load(self.id, self.max_zoom, self)
                        if cached_bytes is not None:
                            if self._populate_dds_from_prebuilt(
                                cached_bytes,
                                self._loaded_mm0_manifests,
                                persisted=True,
                            ):
                                # Only return if mm0 was populated (same guard as primary cache path)
                                if self.dds and self.dds.mipmap_list and self.dds.mipmap_list[0].retrieved:
                                    log.debug(f"GET_BYTES: DDS cache HIT after transition for {self.id}")
                                    bump('dds_cache_hit_after_transition')
                                    return True
        # ═══════════════════════════════════════════════════════════════════

        mipmap = requested_mipmap
        if TRACE_READS:
            log.debug(f"Get_bytes for mipmap {mipmap} ...")
        
        # ═══════════════════════════════════════════════════════════════════
        # LIVE AOPIPELINE: Try fast full-tile build when requesting mipmap 0
        # ═══════════════════════════════════════════════════════════════════
        # When X-Plane first requests the tile (typically header then mipmap 0),
        # attempt to build the entire DDS with the optimized aopipeline instead
        # of the progressive mipmap-by-mipmap path.
        #
        # Benefits:
        # - ~5x faster when chunks are cached/prefetched (~55ms vs ~331ms)
        # - Uses buffer pool (no allocation overhead)
        # - Parallel native decode + compress (better CPU utilization)
        #
        # Conditions:
        # - Only try once per tile (_aopipeline_attempted flag)
        # - Only for mipmap 0 (highest detail, means we'll need all mipmaps)
        # - Only if mipmap 0 not already retrieved
        # - Only if request actually extends into mipmap 0 data (past header at byte 128)
        #   This prevents triggering aopipeline when X-Plane is just reading the header
        #   to determine format/dimensions before requesting lower-detail mipmaps
        # - Falls back gracefully to progressive path on any failure
        #
        # FIX: Don't trigger aopipeline when just reading header (offset=0, length<=128).
        # X-Plane often reads the header first, then only requests mipmap 4 for distant tiles.
        # The old code would trigger full mipmap 0 downloads (1024 chunks) for every tile
        # even when X-Plane only needed mipmap 4 (1 chunk).
        mipmap_0_startpos = 128  # DDS header is 128 bytes, mipmap 0 starts after
        request_reaches_mipmap_0_data = (offset + length) > mipmap_0_startpos
        
        # FIX: Only trigger aopipeline for ACTUAL mipmap 0 requests, not header reads.
        # Header reads (offset=0) that bleed past byte 128 should use partial read logic,
        # not trigger full mipmap 0 aopipeline which downloads 1024 chunks.
        request_covers_mipmap_0 = (
            offset <= self.dds.mipmap_list[0].startpos
            and offset + length >= self.dds.mipmap_list[0].endpos
        )
        
        if mipmap == 0:
            if TRACE_READS:
                log.debug(f"GET_BYTES_DIAG: mipmap=0 offset={offset} length={length} "
                         f"reaches_data={request_reaches_mipmap_0_data} "
                         f"covers_mipmap={request_covers_mipmap_0} "
                         f"already_attempted={self._aopipeline_attempted} "
                         f"retrieved={self.dds.mipmap_list[0].retrieved if self.dds and self.dds.mipmap_list else 'N/A'}")
        
        if (mipmap == 0 and 
            request_reaches_mipmap_0_data and
            request_covers_mipmap_0 and
            not self._aopipeline_attempted and
            self.dds is not None and
            len(self.dds.mipmap_list) > 0 and
            not self.dds.mipmap_list[0].retrieved):
            
            # DIAGNOSTIC: Track when we actually trigger aopipeline for mipmap 0
            bump('aopipeline_mipmap_0_triggered')
            log.info(f"AOPIPELINE_TRIGGER: {self.id} offset={offset} length={length}")
            
            self._aopipeline_attempted = True  # Prevent retry loops on failure
            
            try:
                aopipeline_budget = (
                    time_budget or self._get_or_create_tile_time_budget()
                )

                fallback_level = self._get_fallback_level()
                # Under strict_target a chunk with no imagery still gets a
                # lower zoom (_no_imagery_fallback_level): take the path
                # that resolves fallbacks chunk by chunk.
                fallbacks_enabled = (
                    fallback_level > 0 or self._no_imagery_fallback_level() > 0
                )

                # ═══════════════════════════════════════════════════════════
                # FAST CACHE PROBE: Determine warm vs cold cache (~1-5ms)
                # ═══════════════════════════════════════════════════════════
                # Check how many chunks are already available in memory or
                # disk cache WITHOUT triggering any downloads.  This avoids
                # the batch aopipeline wasting the full tile_time_budget
                # downloading chunks on cold cache only to fail the
                # threshold check.
                cache_ratio = self._probe_chunk_cache_ratio(self.max_zoom)
                cache_is_warm = cache_ratio >= 1.0

                log.debug(f"GET_BYTES: Cache probe for {self.id}: "
                          f"{cache_ratio*100:.0f}% available, "
                          f"threshold=100%, "
                          f"warm={cache_is_warm}")

                if cache_is_warm:
                    # ═══════════════════════════════════════════════════════
                    # WARM CACHE: Batch aopipeline with main budget
                    # ═══════════════════════════════════════════════════════
                    # All/most chunks are cached, so _collect_chunk_jpegs
                    # Phase 1 will succeed instantly (~55ms build).  The
                    # full budget is passed so buffer pool contention or
                    # other edge cases use the user's configured budget.

                    if fallbacks_enabled:
                        if self._try_aopipeline_build(time_budget=aopipeline_budget, force_build_partial=False):
                            log.debug(f"GET_BYTES: warm-cache batch aopipeline succeeded for {self.id}")
                            return True

                        # Warm probe said ready but batch failed (race condition:
                        # chunk evicted between probe and collect).
                        # Retry streaming within the same tile-wide budget. A
                        # separate fallback extension is only created after the
                        # main budget is actually exhausted.
                        if getattr(CFG.autoortho, 'streaming_builder_enabled', True):
                            log.debug(f"GET_BYTES: warm-cache batch failed, trying streaming for {self.id}")

                            if self._try_streaming_aopipeline_build(time_budget=aopipeline_budget):
                                log.debug(f"GET_BYTES: streaming builder succeeded for {self.id}")
                                return True

                    else:
                        # FALLBACKS DISABLED: build with whatever batch collects
                        if self._try_aopipeline_build(time_budget=aopipeline_budget, force_build_partial=True):
                            log.debug(f"GET_BYTES: warm-cache batch (no fallbacks) succeeded for {self.id}")
                            return True

                    # Warm-cache paths all failed — fall through to progressive
                    log.debug(f"GET_BYTES: warm-cache paths failed, using progressive for {self.id}")
                    bump('live_aopipeline_fallback')

                else:
                    # ═══════════════════════════════════════════════════════
                    # COLD CACHE: Skip batch/streaming entirely
                    # ═══════════════════════════════════════════════════════
                    # Batch would waste the entire budget downloading then
                    # fail the threshold check.  Progressive handles
                    # downloads with per-chunk fallbacks and native C
                    # decode/compress.  The original time_budget is passed
                    # through untouched.
                    log.debug(f"GET_BYTES: cold cache ({cache_ratio*100:.0f}%), "
                              f"skipping batch/streaming for {self.id}")
                    bump('cold_cache_skip_batch')

                    # Clear stale pre-collected data (batch was skipped)
                    self._last_collected_jpegs = None
                    self._last_collected_missing = None
                    self._last_collected_ratio = None

            except Exception as e:
                log.debug(f"GET_BYTES: aopipeline exception: {e}, using progressive path")
                bump('live_aopipeline_exception')
        # ═══════════════════════════════════════════════════════════════════
        
        if mipmap > self.base_mipmap:
            # Levels coarser than the base are halved from it: build the
            # whole base level, never fetch their own images (_base_level).
            if not self.dds.mipmap_list[mipmap].retrieved:
                self.get_mipmap(self.base_mipmap, time_budget=time_budget)
            return True

        # Exit if already retrieved
        if self.dds.mipmap_list[mipmap].retrieved:
            if TRACE_READS:
                log.debug(f"We already have mipmap {mipmap} for {self}")
            return True

        mm = self.dds.mipmap_list[mipmap]
        if length >= mm.length or self._whole_level_first_read(mipmap):
            if length < mm.length:
                bump(f"small_level_whole_build_l{mipmap}")
            self.get_mipmap(mipmap, time_budget=time_budget)
            return True

        # Part of the base level waits for its chunks as all of it does.
        time_budget, maxwait = self._with_base_level_wait(mipmap, time_budget)
        if maxwait is None:
            maxwait = self.get_maxwait()
        
        if TRACE_READS:
            log.debug(f"Retrieving {length} bytes from mipmap {mipmap} offset {offset}")

        mm_offset = max(0, offset - self.dds.mipmap_list[mipmap].startpos)
        if TRACE_READS:
            log.debug(f"MM_offset: {mm_offset}  Offset {offset}.  Startpos {self.dds.mipmap_list[mipmap]}")

        base_width_px = max(4, int(self.dds.width) >> mipmap)
        base_height_px = max(4, int(self.dds.height) >> mipmap)
        (
            startrow,
            endrow,
            bytes_per_chunk_row,
            chunk_rows_in_mm,
        ) = self._partial_row_range(mipmap, offset, length)
        bump("partial_rows_requested", endrow - startrow + 1)
        ahead_kind = None
        if mipmap == 0:
            if ROW_AHEAD:
                ahead_kind = self._row_ahead_on_read(
                    startrow, endrow, bytes_per_chunk_row
                )
            if ROW_TRIM_COVERED:
                # X-Plane's 1 MB reads start 128 bytes before a row, in the
                # row the last read built: build only the rows not built.
                span = self._get_mipmap_build_coordinator(0).uncovered_span(
                    startrow, endrow
                )
                if span is None:
                    bump("partial_rows_trimmed_covered", endrow - startrow + 1)
                    return True
                if span != (startrow, endrow):
                    bump(
                        "partial_rows_trimmed_covered",
                        (endrow - startrow) - (span[1] - span[0]),
                    )
                    startrow, endrow = span
        (
            composition_startrow,
            composition_endrow,
            reduction_steps,
        ) = self._partial_composition_rows(
            mipmap,
            startrow,
            endrow,
        )

        if TRACE_READS:
            log.debug(
                "Startrow: %s Endrow: %s Composition rows: %s-%s "
                "Reduction steps: %s bytes_per_chunk_row: %s "
                "width_px: %s height_px: %s",
                startrow,
                endrow,
                composition_startrow,
                composition_endrow,
                reduction_steps,
                bytes_per_chunk_row,
                base_width_px,
                base_height_px,
            )

        # ═══════════════════════════════════════════════════════════════════
        # NATIVE PARTIAL BUILD ATTEMPT
        # ═══════════════════════════════════════════════════════════════════
        # For mipmap 0, try native partial build first (10-20x faster).
        # This builds only the specific rows needed rather than the full mipmap.
        # Falls back to Python path if native build fails or is unavailable.
        if mipmap == 0:
            native_dds = _get_native_dds()
            native_start = time.perf_counter()
            native_ok = (
                native_dds is not None
                and hasattr(native_dds, 'build_partial_mipmap')
                and self._try_native_partial_mipmap_build(
                    mipmap, startrow, endrow, bytes_per_chunk_row, time_budget)
            )
            if ahead_kind == "waited":
                # The read joined a row the scheduler was building.
                bump(
                    "row_ahead_read_wait_us_total",
                    int((time.perf_counter() - native_start) * 1e6),
                )
            if native_ok:
                # Native build succeeded - data written directly to DDS buffer
                # (ready.set() already called inside _try_native_partial_mipmap_build)
                self._maybe_schedule_read_ahead(
                    mipmap,
                    startrow,
                    endrow,
                    bytes_per_chunk_row,
                )
                return True
        
        # ═══════════════════════════════════════════════════════════════════
        # PYTHON FALLBACK PATH
        # ═══════════════════════════════════════════════════════════════════
        wait_seconds = self._row_wait_seconds(
            mipmap,
            time_budget,
            maxwait,
        )
        coordinator = self._get_mipmap_build_coordinator(mipmap)
        action, revision = coordinator.begin_partial(
            startrow,
            endrow,
            time.monotonic() + wait_seconds,
        )
        if action == "covered":
            return True
        if action != "build":
            return False

        new_im = None
        compression_im = None
        build_succeeded = False
        start_time = time.monotonic()
        try:
            composed_missing = []
            composed_standin = []
            composed = self.get_img(
                mipmap,
                composition_startrow,
                composition_endrow,
                maxwait=maxwait,
                time_budget=time_budget,
                with_source_manifest=mipmap == 0,
                missing_out=composed_missing,
                standin_out=composed_standin,
            )
            source_manifest = None
            if isinstance(composed, ComposedImageResult):
                new_im = composed.image
                source_manifest = composed.source_manifest
            else:
                new_im = composed
            if not new_im or self.dds is None:
                return False

            generation = None
            if mipmap == 0:
                generation = self._mm0_rows.next_generation()
                self._mm0_rows.mark_building(range(startrow, endrow + 1))
            compression_im = new_im
            if reduction_steps:
                compression_im = new_im.reduce_2(reduction_steps)
                if not compression_im:
                    return False
            img_data = compression_im.data_ptr()
            pixel_width, pixel_height = compression_im.size
            dxtdata = self.dds.compress(
                pixel_width,
                pixel_height,
                img_data,
            )
            if dxtdata is None:
                return False
            dxtdata = bytes(dxtdata)
            expected_length = (
                (endrow - startrow + 1) * bytes_per_chunk_row
            )
            if len(dxtdata) != expected_length:
                log.error(
                    "Python partial build length mismatch for %s mm%d: "
                    "%d != %d",
                    self.id,
                    mipmap,
                    len(dxtdata),
                    expected_length,
                )
                return False
            if not coordinator.can_commit_partial(revision):
                return True

            def install_partial(committed=None):
                self.ready.clear()
                try:
                    mm = self.dds.mipmap_list[mipmap]
                    sparse = self.dds.ensure_sparse_mipmap(
                        mipmap,
                        bytes_per_chunk_row,
                        coordinator.total_rows,
                    )
                    if committed is not None:
                        for result in committed:
                            self.dds.write_mipmap_at(
                                mipmap,
                                result.manifest.row_index * bytes_per_chunk_row,
                                result.data,
                            )
                    else:
                        self.dds.write_mipmap_at(
                            mipmap,
                            startrow * bytes_per_chunk_row,
                            dxtdata,
                        )
                    mm.retrieved = False
                    profile_gauge(
                        "dds.sparse_allocated_bytes",
                        sparse.allocated_bytes(),
                    )
                finally:
                    self.ready.set()

            if mipmap == 0:
                row_results = self._make_mm0_row_results(
                    dxtdata,
                    source_manifest,
                    start_row=startrow,
                    generation=generation,
                )
                if not self._commit_mm0_rows(
                    row_results,
                    install_partial,
                    preserve_served=True,
                ):
                    return True
            else:
                with self._dds_write_lock:
                    install_partial()
                # Rows other than these may be clean, so a partial build
                # only ever adds a mark.
                if composed_standin and composed_standin[-1]:
                    with self._lock:
                        self._standin_mipmaps.add(mipmap)
                if composed_missing and composed_missing[-1]:
                    with self._lock:
                        self._green_mipmaps.add(mipmap)
                    bump("lower_mipmaps_built_with_missing_color")

            build_succeeded = True
            self._dds_coverage_revision += 1
            return True
        finally:
            if (
                compression_im is not None
                and compression_im is not new_im
            ):
                try:
                    compression_im.close()
                except Exception:
                    pass
            if new_im is not None and not self._is_cached_image(
                mipmap,
                new_im,
            ):
                try:
                    new_im.close()
                except Exception:
                    pass
            coordinator.finish_partial(
                startrow,
                endrow,
                revision,
                build_succeeded,
            )
            level_completed = False
            if build_succeeded and self.dds is not None:
                with self._dds_write_lock:
                    mm = self.dds.mipmap_list[mipmap]
                    if (
                        mm.buffer is not None
                        and mm.buffer.is_complete()
                        and not mm.retrieved
                        and self._mipmap_rows_all_covered(mipmap)
                    ):
                        dense = mm.buffer.read_at(0, mm.length)
                        self.dds.replace_mipmap_dense(
                            mipmap,
                            dense,
                            complete=True,
                        )
                        bump("sparse_to_dense_promotions")
                        level_completed = True
                self._maybe_persist_complete_dds()
                if level_completed and mipmap > 0:
                    # X-Plane reads a level in pieces, so most levels are
                    # built here, a few rows at a time, and not by
                    # get_mipmap, the only place that kept them: the cache
                    # entry stayed coarser than what was read, and the next
                    # pass over the route built the level again (ready
                    # share plan, K4).
                    bump("partial_levels_kept")
                    self._try_incremental_dds_store(mipmap)
            tile_time = time.monotonic() - start_time
            partial_stats.set(mipmap, tile_time)
            bump_many({
                f"partial_mm_count:{mipmap}": 1,
                f"partial_mm_time_total_ms:{mipmap}": int(tile_time * 1000),
            })
            if build_succeeded:
                self._maybe_schedule_read_ahead(
                    mipmap,
                    startrow,
                    endrow,
                    bytes_per_chunk_row,
                )

    def read_dds_bytes(self, offset, length):
        if TRACE_READS:
            log.debug(f"READ DDS BYTES: {offset} {length}")

        # Nothing past the end of the texture, as a plain file answers.
        total = getattr(self.dds, "total_size", None)
        if isinstance(total, int) and total > 0:
            if offset >= total or length <= 0:
                return b""
            if offset + length > total:
                length = total - offset

        # Signal that a live tile read is in progress.
        # While any live reads are active, prefetching and background DDS
        # building pause so all chunk download and build resources serve
        # X-Plane's requests.
        _live_read_start()
        try:
            return self._read_dds_bytes_inner(offset, length)
        finally:
            _live_read_end()

    @profiled_stage("tile.dds_read")
    def _read_dds_bytes_inner(self, offset, length):
        # Every read for the same open tile shares one budget. This matches the
        # user-facing "complete tile" contract and prevents X-Plane's
        # block-oriented reads from multiplying the configured timeout. The
        # budget only advances while a read is in progress.
        request_budget = self._get_or_create_tile_time_budget()
        begin_read = getattr(request_budget, "begin_read", None)
        if begin_read is None:
            return self._read_dds_bytes_budgeted(offset, length, request_budget)
        begin_read()
        try:
            return self._read_dds_bytes_budgeted(offset, length, request_budget)
        finally:
            request_budget.end_read()

    def _read_dds_bytes_budgeted(self, offset, length, request_budget):
        read_started = time.monotonic()

        # Track when this tile was first requested (for stats only)
        if self.first_request_time is None:
            self.first_request_time = time.monotonic()
            log.debug(f"READ_DDS_BYTES: First request for tile")
       
        if offset > 0 and offset < self.lowest_offset:
            self.lowest_offset = offset

        request_end = offset + length
        header_chunk = False
        first_needed = 0
        wanted = None
        # This read's own band and start state for its statistics: the
        # tile's ``_read_band`` is shared by concurrent reads of the tile.
        read_band = None
        read_starting = False
        if streaming_options.flag("read_classifier"):
            with self._lock:
                header_chunk, wanted, first_needed = read_pattern.classify(
                    self.dds.mipmap_list,
                    self._read_cursor,
                    offset,
                    length,
                )
            if wanted is not None:
                self._note_wanted_level(wanted)
            else:
                self._note_tail_read(header_chunk, first_needed, request_end)
            if header_chunk:
                bump("read_header_chunks")
                # The header chunk's piece of mipmap 0 is shown from the
                # base level (the load level's four images, _base_level)
                # instead of downloading max-zoom rows for every texture
                # X-Plane loads.
                self._ensure_base_mipmap()
            elif first_needed > 0 and first_needed < len(self.dds.mipmap_list):
                bump("read_incidental_tails")
        # Whether this read's bytes were all built when it arrived: such a
        # read could have been answered from a file (in-place texture plan,
        # gate R). Counted with its time at the end.
        if not header_chunk and self._header_painted_base:
            self._rebuild_header_base(offset, request_end)
        built_at_arrival = self._needed_range_built(offset, request_end, first_needed)
        self._note_read_arrival(wanted, header_chunk, built_at_arrival)
        if streaming_options.flag("wait_bands") and not header_chunk:
            # The finest level this read builds (the loop below builds every
            # level from here on that the read overlaps).
            builds_from = max(first_needed, self.find_mipmap_pos(offset))
            level = wanted if wanted is not None else self._last_wanted_mip
            if level is None:
                level = builds_from
            elif wanted is None and level > builds_from:
                # A read the classifier could not place inherits the tile's
                # last wanted level, which an earlier or concurrent read may
                # have set to the base level. Waiting by that band built
                # finer levels on the far read's 0.5 s and marked them done
                # with coarser imagery, so X-Plane's real read of them moments
                # later was served that stand-in (seen while a flight loaded).
                bump("read_band_inherited_coarser")
                level = builds_from
            level = min(level, len(self.dds.mipmap_list) - 1)
            request_budget, read_band, read_starting = self._band_wait(
                level, request_budget
            )
        for mipmap in self.dds.mipmap_list:
            if mipmap.idx < first_needed:
                continue
            overlap_start = max(offset, mipmap.startpos)
            overlap_end = min(request_end, mipmap.endpos)
            if overlap_start >= overlap_end:
                continue
            overlap_length = overlap_end - overlap_start
            if (
                overlap_start == mipmap.startpos
                and overlap_length >= mipmap.length
            ):
                self.get_mipmap(
                    mipmap.idx,
                    time_budget=request_budget,
                )
            else:
                self.get_bytes(
                    overlap_start,
                    overlap_length,
                    time_budget=request_budget,
                )
        
        self.bytes_read += length
        if first_needed > 0:
            # Incidental bytes of mipmap 0 are a display substitute for this
            # read only: sealing them would fix that substitute as level 0's
            # version, and the real read that follows would replay it.
            data = self._read_unsealed(offset, length)
        else:
            data = self._read_with_mm0_sealing(offset, length)
        needed_start = offset
        if 0 < first_needed < len(self.dds.mipmap_list):
            needed_start = max(
                offset, self.dds.mipmap_list[first_needed].startpos
            )
        mm0_served_exact = None
        if first_needed < len(self.dds.mipmap_list) and needed_start < offset + len(data):
            mm0_served_exact = self._record_mipmap_provenance(
                needed_start, offset + len(data) - needed_start
            )
        if wanted is not None:
            # OrthoStreamXP's quality measure: the share of X-Plane's reads
            # answered with real imagery at the level it wanted.
            real_from_level = self.real_from()
            if wanted > 0:
                real = self._served_level_is_real(
                    wanted, offset, offset + len(data)
                )
            else:
                # Mipmap 0 streams row by row, so real_from() counts it only
                # once every row is exact; this read's own rows may be.
                real = real_from_level == 0 or bool(mm0_served_exact)
            bump("reads_wanted_real" if real else "reads_wanted_standin")
            bump(f"reads_wanted_{'real' if real else 'standin'}_mm{min(wanted, 5)}")
            if not real and wanted <= 1:
                # Near reads answered with coarser imagery, by wait policy.
                bump(f"wait_policy_{wait_policy.current()}_near_standins")
            if not real and streaming_options.flag("wait_bands"):
                self._note_late(
                    wanted, read_started, band=read_band, starting=read_starting
                )
            if read_band == wait_bands.NEAR:
                # Target fidelity (the governor's goal): near reads answered
                # with real imagery at the target zoom.
                bump("near_reads_real" if real else "near_reads_standin")
                if not real:
                    self._note_near_miss(
                        wanted,
                        starting=read_starting,
                        mm0_served_exact=mm0_served_exact,
                        real_from_level=real_from_level,
                    )
                if (
                    real
                    and not getattr(self, "_sharp_noted", False)
                    and self.first_request_time is not None
                ):
                    # Time to sharp: first read of the texture until its
                    # first near read is answered with real imagery.
                    self._sharp_noted = True
                    bump(
                        "time_to_sharp_ms_total",
                        int((time.monotonic() - self.first_request_time) * 1000),
                    )
                    bump("time_to_sharp_count")
        if read_band is not None:
            # Reads that could wait and how long they took, by wait policy.
            policy = wait_policy.current()
            bump(f"wait_policy_{policy}_reads")
            bump(
                f"wait_policy_{policy}_read_ms_total",
                int((time.monotonic() - read_started) * 1000),
            )
        # Live reads by whether their bytes were already built, count and
        # time in microseconds (prediction plan, "P0 in detail"). Header
        # chunks apart: they need no level's bytes, only the base level.
        if header_chunk:
            kind = "header"
        else:
            kind = "built" if built_at_arrival else "waited"
        bump(f"live_reads_{kind}")
        bump(f"live_read_us_{kind}_total", int((time.monotonic() - read_started) * 1e6))
        self._note_read_outcome(
            kind, offset, offset + len(data), needed_start, first_needed,
            wanted, built_at_arrival, read_band, read_starting, read_started,
        )
        return self._recolour(data, offset)

    def _needed_range_built(self, offset, end, first_needed):
        """Whether every byte a read needs (from level ``first_needed`` on)
        is already in the tile's buffers. Bytes built as a stand-in count:
        they are what the read gets."""
        for mipmap in self.dds.mipmap_list:
            if mipmap.idx < first_needed:
                continue
            start = max(offset, mipmap.startpos)
            stop = min(end, mipmap.endpos)
            if start >= stop:
                continue
            try:
                if mipmap.gaps(start - mipmap.startpos, stop - mipmap.startpos):
                    return False
            except Exception:
                return False
        return True

    def _whole_level_first_read(self, mipmap):
        """Whether a partial read of ``mipmap`` builds the whole level
        (OrthoStreamXP gap plan, IN-2).

        A level of ``SMALL_LEVEL_MAX_IMAGES`` images or fewer that is not
        built yet is built whole on its first partial read, as OrthoStreamXP
        does. X-Plane reads on to the end of the file, so a build of the
        read's own rows left the open's next read of the level to fetch the
        rest: two or three network round trips, one after another, per open
        of a level that was not ready. Levels 1 to the base level only:
        mipmap 0 streams row by row. Internal flag
        ``small_level_whole_build`` (on); off restores the row path.
        """
        if not streaming_options.flag("small_level_whole_build"):
            return False
        dds = self.dds
        if (
            dds is None
            or not 1 <= mipmap <= self.max_mipmap
            or mipmap >= len(dds.mipmap_list)
            or dds.mipmap_list[mipmap].retrieved
        ):
            return False
        try:
            _col, _row, width, height, _zoom, _diff = self._get_quick_zoom(
                self.max_zoom - mipmap
            )
        except Exception:
            return False
        return width * height <= SMALL_LEVEL_MAX_IMAGES

    def _served_kind(self, start, end, first_needed):
        """What the needed bytes ``start .. end`` of a read were served as
        (OrthoStreamXP gap plan, IN-3): ``real``, ``standin`` (stretched
        from a coarser zoom or level) or ``flat`` (missing colour), the worst
        over the levels from ``first_needed`` on that the range covers. None
        when it covers none.

        Mipmap 0 by its rows' provenance (missing colour is flat, the
        fallback sources stand-ins); a level above it is flat when it holds
        missing colour, a stand-in when it was stretched or the range is not
        built (see ``_served_level_is_real``).
        """
        dds = self.dds
        if dds is None or not dds.mipmap_list or start >= end:
            return None
        with self._lock:
            green = frozenset(self._green_mipmaps)
        rank = {"real": 0, "standin": 1, "flat": 2}
        worst = None
        for mm in dds.mipmap_list:
            if mm.idx < first_needed:
                continue
            s, e = max(start, mm.startpos), min(end, mm.endpos)
            if s >= e:
                continue
            if mm.idx == 0:
                sources = self._mm0_provenance.summarize_bytes(
                    s - mm.startpos, e - s, max(1, mm.length // self.chunks_per_col)
                )
                if sources.get(pydds.MipmapProvenance.MISSING_COLOR, 0):
                    kind = "flat"
                elif any(
                    sources.get(source, 0)
                    for source in (
                        pydds.MipmapProvenance.LOWER_ZL_CACHE,
                        pydds.MipmapProvenance.LOWER_MIPMAP_MEMORY,
                        pydds.MipmapProvenance.CASCADE_NETWORK_FALLBACK,
                    )
                ):
                    kind = "standin"
                else:
                    kind = "real"
            elif mm.idx in green:
                kind = "flat"
            elif not self._served_level_is_real(mm.idx, s, e):
                kind = "standin"
            else:
                kind = "real"
            if worst is None or rank[kind] > rank[worst]:
                worst = kind
            if worst == "flat":
                break
        return worst

    def _note_read_arrival(self, wanted, header_chunk, built_at_arrival):
        """Statistics of a live read as it arrives, before it builds:

        * at the tile's first read of mipmap 0, how many of its images are
          at hand (IN-5, ``_note_mm0_presence``);
        * when the read must build the level it wants (1 or coarser), how
          far the level builder had got with it (IN-4):
          ``level_read_job_<state>_l<level>``, ``none`` without a job.
        """
        if header_chunk or wanted is None:
            return
        try:
            if wanted == 0:
                self._note_mm0_presence()
            elif not built_at_arrival:
                queue = level_build_queue
                # state_of comes with the level builder's own counters: an
                # older builder has none, and every read counts as ``none``.
                state_of = getattr(queue, "state_of", None)
                state = None
                if state_of is not None:
                    state = state_of(
                        (int(self.row), int(self.col), self.maptype,
                         int(self.tilename_zoom)),
                        int(wanted),
                    )
                bump(f"level_read_job_{state or 'none'}_l{int(wanted)}")
        except Exception as exc:  # statistics only
            log.debug(f"Read arrival statistics for {self.id} failed: {exc}")

    def _note_mm0_presence(self):
        """Level-0 images at hand at the tile's first read of mipmap 0
        (IN-5): ``mm0_first_read_present_b<0..10>``, tenths of the images
        (b10: all of them). Once per tile.

        Images in the tile's memory, then the chunk store's index for the
        rest (about 2 ms for 1,024 images): no image is read; old-layout
        files still being moved into the store are checked by name.
        ``mm0_first_read_built`` when mipmap 0 is already built,
        ``mm0_first_read_present_unknown`` without the chunk store (one file
        check per image would be needed).
        """
        if getattr(self, "_mm0_presence_noted", False):
            return
        self._mm0_presence_noted = True
        dds = self.dds
        if dds is None or not dds.mipmap_list:
            return
        if dds.mipmap_list[0].retrieved:
            bump("mm0_first_read_built")
            return
        col, row, width, height, zoom, _diff = self._get_quick_zoom()
        total = width * height
        if total <= 0:
            return
        grid = self.chunks.get(zoom)
        held = {}
        if grid is not None and grid.width == width:
            held = dict(grid.materialized_items())
        present = 0
        keys = []
        for index in range(total):
            chunk = held.get(index)
            if chunk is not None and chunk.ready.is_set() and chunk.data:
                present += 1
            else:
                keys.append((col + index % width, row + index // width))
        if keys:
            store = chunk_store.store_for(self.cache_dir) if chunk_store.enabled() else None
            if store is None:
                bump("mm0_first_read_present_unknown")
                return
            if store.legacy_pending():
                present += len(chunk_store.chunk_paths_present(
                    os.path.join(self.cache_dir, f"{c}_{r}_{zoom}_{self.maptype}.jpg")
                    for c, r in keys
                ))
            else:
                present += len(store.contains_many(self.maptype, zoom, keys))
        bump(f"mm0_first_read_present_b{min(10, present * 10 // total)}")

    def _note_read_outcome(self, kind, offset, end, needed_start, first_needed,
                           wanted, built_at_arrival, read_band, read_starting,
                           read_started):
        """Statistics of a live read once it is answered (``kind``: header,
        built or waited; ``end``: the end of the bytes served).

        * Its served kind (``_served_kind``) as ``read_served_<kind>`` and
          ``read_served_<kind>_<band>`` for every read but a header chunk,
          and for the read trace (``read_outcome_pop``) (IN-3).
        * Its time by phase, ``live_reads_<kind>_<phase>`` and
          ``live_read_us_<kind>_<phase>`` (phase ``start`` while a flight
          starts, else ``flight``); a read of ``LIVE_WAIT_MIN_US`` or more
          that waited, by level and in flight by ledger cause
          (``_note_live_wait``).
        * The read time of a level-0 open (``_note_mm0_open_time``).
        """
        header_chunk = kind == "header"
        served = "header" if header_chunk else None
        try:
            if not header_chunk:
                served = self._served_kind(needed_start, end, first_needed)
                if served is not None:
                    bump(f"read_served_{served}")
                    bump(f"read_served_{served}_{read_band or 'none'}")
        except Exception as exc:  # statistics only
            log.debug(f"Served kind of a read of {self.id} failed: {exc}")
        _read_outcome.v = (served, bool(built_at_arrival), read_band)
        try:
            now = time.monotonic()
            us = int((now - read_started) * 1e6)
            starting = read_starting or (read_band is None and flight_is_starting())
            phase = "start" if starting else "flight"
            bump(f"live_reads_{kind}_{phase}")
            bump(f"live_read_us_{kind}_{phase}", us)
            if kind != "built" and us >= LIVE_WAIT_MIN_US:
                self._note_live_wait(phase, us, header_chunk, wanted, offset,
                                     first_needed, now)
            self._note_mm0_open_time(us, wanted, header_chunk, first_needed,
                                     offset, end)
        except Exception as exc:  # statistics only
            log.debug(f"Live read statistics for {self.id} failed: {exc}")

    def _note_live_wait(self, phase, us, header_chunk, wanted, offset,
                        first_needed, now):
        """A live read that waited ``us`` (``LIVE_WAIT_MIN_US`` or more):
        ``live_wait_us_<phase>_<level>`` and ``live_waits_<phase>_<level>``
        (level ``hdr`` for a header chunk, ``mm0`` .. ``mm5``, coarser ones
        in ``mm5``), and in flight what the prefetch ledger had done for the
        tile (``prefetch_ledger.PrefetchLedger.classify_miss``):
        ``live_wait_us_flight_<cause>`` and ``live_waits_flight_<cause>``."""
        if header_chunk:
            name = "hdr"
            level = None
        else:
            mipmaps = self.dds.mipmap_list
            level = wanted
            if level is None:
                level = max(first_needed, read_pattern.mip_at(mipmaps, offset))
            level = min(int(level), len(mipmaps) - 1)
            name = f"mm{min(level, 5)}"
        bump(f"live_wait_us_{phase}_{name}", us)
        bump(f"live_waits_{phase}_{name}")
        if phase == "flight" and level is not None:
            cause = tile_ledger.classify_miss(
                prefetch_ledger.ledger_key(self.row, self.col, self.tilename_zoom),
                level,
                now,
            )
            bump(f"live_wait_us_flight_{cause}", us)
            bump(f"live_waits_flight_{cause}")

    def _note_mm0_open_time(self, us, wanted, header_chunk, first_needed,
                            offset, end):
        """The read time of a level-0 open (IN-5): from the read that wants
        mipmap 0 to the one that reaches its end, the time of the reads of
        it, as ``mm0_open_read_ms_b<0..5>`` (bounds
        ``MM0_OPEN_READ_BUCKETS_S``), ``mm0_open_read_opens`` and
        ``mm0_open_read_ms_total``. An open that wants mipmap 0 again before
        the last one reached its end counts ``mm0_open_read_unfinished``."""
        if wanted != 0 and getattr(self, "_mm0_open_us", None) is None:
            return  # no level-0 open under way: most reads
        mm0 = self.dds.mipmap_list[0]
        unfinished = False
        with self._lock:
            total = getattr(self, "_mm0_open_us", None)
            if wanted == 0:
                unfinished = total is not None
                total = 0
            if (
                total is None
                or header_chunk
                or first_needed != 0
                or end <= mm0.startpos
                or offset >= mm0.endpos
            ):
                self._mm0_open_us = total
                total = None
            else:
                total += us
                self._mm0_open_us = total if end < mm0.endpos else None
        if unfinished:
            bump("mm0_open_read_unfinished")
        if total is None or end < mm0.endpos:
            return
        seconds = total / 1e6
        bucket = sum(1 for bound in MM0_OPEN_READ_BUCKETS_S if seconds >= bound)
        bump(f"mm0_open_read_ms_b{bucket}")
        bump("mm0_open_read_opens")
        bump("mm0_open_read_ms_total", int(total / 1000))

    def _recolour(self, data, offset):
        """The season's colours applied to served bytes (see colour_table.py)."""
        try:
            table = season_colour_table(self.row, self.col, self.tilename_zoom)
        except Exception as exc:
            log.debug(f"Season lookup for {self.id} failed: {exc}")
            return data
        if table is None:
            return data
        return colour_table.apply(
            data,
            offset,
            colour_table.block_bytes(self.dds.dxt_format),
            table,
        )

    def standin_bytes(self, offset, length):
        """Bytes ``offset .. offset + length`` as they can be served right
        now, with no download, build or wait: the real header, built data as
        it is, unbuilt ranges upscaled from the nearest coarser built level,
        missing color where none covers them.

        For a read that cannot be served in time (the FUSE fallback). X-Plane
        keeps what it reads first, so this beats a flat placeholder whenever
        any level is built. A display substitute: never cache it.
        """
        dds = self.dds
        if dds is None or not dds.mipmap_list:
            return None
        # A fallback must not wait behind a build holding the tile lock.
        if not self._lock.acquire(timeout=STANDIN_LOCK_WAIT_S):
            bump("standin_lock_busy")
            return None
        try:
            green_sources = frozenset(self._green_mipmaps)
        finally:
            self._lock.release()
        data = dds.read_served(offset, length, green_sources)
        return self._recolour(data, offset)

    def _band_budget(self, mip, tile_budget):
        """The budget of one read by its band (see wait_bands.py).

        Never longer than what is left of the tile's own budget.
        """
        return self._band_wait(mip, tile_budget)[0]

    def _band_wait(self, mip, tile_budget):
        """``(budget, band, starting)`` of one read (see ``_band_budget``).

        The tile keeps the latest band for download priorities; the read
        keeps its own for statistics.
        """
        band = wait_bands.band_of(mip, self.max_mipmap)
        camera = current_camera()
        if camera is not None:
            try:
                distance, _lat, _lon, size_m = tile_distance_m(
                    self.row, self.col, self.tilename_zoom, camera
                )
                by_distance = wait_bands.band_of(
                    get_paging_model().mip_for(distance, size_m),
                    self.max_mipmap,
                )
                band = wait_bands.nearer(band, by_distance)
            except Exception:
                pass
        self._read_band = band
        starting = flight_is_starting(near_read=band == wait_bands.NEAR)
        self._read_starting = starting
        wait = wait_bands.wait_seconds(band, starting)
        bump(f"read_band_{band}")
        if tile_budget is not None:
            wait = min(wait, tile_budget.remaining)
        return TimeBudget(wait), band, starting

    def _mm0_all_exact(self):
        """Mipmap 0 is complete and every row of it is real target imagery."""
        dds = self.dds
        if dds is None or not dds.mipmap_list or not dds.mipmap_list[0].retrieved:
            return False
        rows = self._mm0_manifest_rows()
        return len(rows) == self.chunks_per_col and all(
            manifest.is_exact for manifest in rows.values()
        )

    def real_from(self):
        """The finest level k with real imagery at k and every coarser level.

        The tile's one-number index (OrthoStreamXP's ``RealFrom``): the level
        count when it has none. A level counts when it is built and has no
        missing color; mipmap 0 only when every row is target imagery.
        """
        dds = self.dds
        if dds is None or not dds.mipmap_list:
            return 0
        with self._lock:
            green = set(self._green_mipmaps)
        k = len(dds.mipmap_list)
        for mm in reversed(dds.mipmap_list):
            if not mm.retrieved or mm.idx in green:
                break
            if mm.idx == 0 and not self._mm0_all_exact():
                break
            k = mm.idx
        return k

    def _served_level_is_real(self, level, start, end):
        """Whether the bytes of ``level`` (above 0) in this range are real.

        Only the level X-Plane asked for decides, not the coarser ones as in
        ``real_from()``: X-Plane reads them after it, so they are often not
        built yet when the read is counted (ready share plan, R22).
        """
        dds = self.dds
        if dds is None or not 0 < level < len(dds.mipmap_list):
            return False
        with self._lock:
            if level in self._green_mipmaps or level in self._standin_mipmaps:
                return False
        mm = dds.mipmap_list[level]
        if mm.retrieved:
            return True
        start, end = max(start, mm.startpos), min(end, mm.endpos)
        return start < end and not mm.gaps(start - mm.startpos, end - mm.startpos)

    def _derive_levels_from_mm0(self, mipmap, native_dds):
        """Build ``mipmap`` and coarser from mipmap 0's chunks, without downloads.

        Real imagery at a level gives every coarser level by halving, so when
        mipmap 0 is complete and exact, the coarser levels X-Plane reads next
        need none of their own zoom's chunks.
        """
        if not hasattr(native_dds, "build_mipmap_chain") or not self._mm0_all_exact():
            return False
        jpegs = self._collect_chunks_for_zoom(self.max_zoom)
        if not jpegs or any(data is None for data in jpegs):
            return False
        missing_color = tuple(CFG.autoortho.missing_color[:3])
        try:
            with self._source_lease(jpegs):
                with _native_build_context() as threads:
                    result = native_dds.build_mipmap_chain(
                        jpegs,
                        format=CFG.pydds.format.upper(),
                        missing_color=missing_color,
                        max_threads=threads,
                    )
        except Exception as exc:
            log.debug(f"Deriving levels of {self.id} from mipmap 0 failed: {exc}")
            return False
        if not result.success or self.dds is None:
            return False
        written = []
        with self._dds_write_lock:
            self.ready.clear()
            try:
                last = None
                for i in range(result.mipmap_count):
                    data = result.get_mipmap_data(i)
                    if data:
                        last = data
                    if i < mipmap or i >= len(self.dds.mipmap_list) or not data:
                        continue
                    if not self.dds.mipmap_list[i].retrieved:
                        self.dds.replace_mipmap_dense(i, data)
                        written.append(i)
                for mm in self.dds.mipmap_list[result.mipmap_count:]:
                    if last and not mm.retrieved:
                        self.dds.replace_mipmap_dense(mm.idx, last)
                        written.append(mm.idx)
            finally:
                self.ready.set()
        if not written:
            return False
        self._note_mipmaps_built(written, set())
        bump("mipmaps_derived_from_mm0", len(written))
        self._try_incremental_dds_store(mipmap)
        self._maybe_persist_complete_dds()
        return True

    def _note_near_miss(self, wanted, starting=None, *,
                        mm0_served_exact=None, real_from_level=None):
        """A near read was blurry in flight: count what prefetch had done for it.

        Bumps one ``near_miss_<kind>`` counter (prefetch_ledger.MISS_KINDS)
        for the governor. Skipped while a flight starts or X-Plane jumped
        (prefetch can't know where a flight begins), without a position, and
        below the prefetcher's own minimum speed (it does not run there).

        A ``done`` miss contradicts the ledger: prefetch finished the tile,
        yet the read was not sharp. ``mm0_served_exact`` and
        ``real_from_level`` are what the read itself saw, and pick the
        ``near_miss_done_<reason>`` counter that says how they disagree.
        """
        if starting is None:
            starting = getattr(self, "_read_starting", False)
        if starting:
            return
        camera = current_camera()
        if camera is None:
            return
        try:
            if float(camera[4] or 0.0) < SpatialPrefetcher.MIN_SPEED_MPS:
                return
            now = time.monotonic()
            tile_ledger.note_track(now, camera[3])
            key = prefetch_ledger.ledger_key(self.row, self.col, self.tilename_zoom)
            kind = tile_ledger.classify_miss(key, wanted, now)
            if kind == "never":
                ground, lat, lon, size_m = tile_distance_m(
                    self.row, self.col, self.tilename_zoom, camera
                )
                bearing = paging_model.bearing_deg(camera[0], camera[1], lat, lon)
                cross = prefetch_ledger.cross_track_m(ground, bearing, camera[3] or 0.0)
                radius = spatial_prefetcher.corridor_half_width_m(size_m)
                kind = tile_ledger.never_kind(now, cross_track_m=cross, radius_m=radius)
                if kind == "never_paused":
                    bump(f"near_miss_paused_{tile_ledger.paused_reason(now)}")
            bump(f"near_miss_{kind}")
            if kind == "done":
                bump("near_miss_done_" + self._done_miss_reason(
                    wanted, mm0_served_exact, real_from_level))
        except Exception as exc:  # statistics only
            log.debug(f"Near miss note for {self.id} failed: {exc}")

    @staticmethod
    def _done_miss_reason(wanted, mm0_served_exact, real_from_level) -> str:
        """How a blurry read disagrees with a ledger that says ``done``.

        One of prefetch_ledger.DONE_REASONS. It says what the read saw, not
        why: a build that never reached the DDS cache and a tile rebuilt
        after eviction can both show as ``coarser_tile_state``.
        """
        if wanted == 0:
            # Mipmap 0 is judged by the rows this read was given.
            if mm0_served_exact is None:
                return "mm0_unobserved"
            return "mm0_inexact_bytes"
        if real_from_level is not None and real_from_level > wanted:
            return "coarser_tile_state"
        return "other"

    def _note_late(self, wanted, read_started, band=None, starting=None):
        """A near or middle read stopped waiting: time its imagery's arrival.

        ``band`` and ``starting`` are the read's own (the tile's latest when
        not given).
        """
        if band is None:
            band = getattr(self, "_read_band", None)
        if starting is None:
            starting = bool(getattr(self, "_read_starting", False))
        if band not in (wait_bands.NEAR, wait_bands.MIDDLE):
            return
        try:
            level = min(int(wanted), int(self.max_mipmap))
            with self._lock:
                grid = self.chunks.get(self.max_zoom - level)
            if grid is None:
                return
            late_arrivals.note(
                self.id,
                level,
                grid.materialized(),
                read_started,
                bool(starting),
            )
        except Exception as exc:  # statistics only
            log.debug(f"Late arrival note for {self.id} failed: {exc}")

    def needs_live_slot(self, offset, length):
        """Whether this read must pass live tile admission.

        Admission bounds the memory of detailed builds. Header chunks and
        base-level reads use none of it, so they skip the gate instead of
        queueing behind near reads that hold every slot while they wait.
        """
        if not streaming_options.flag("read_classifier"):
            return True
        dds = self.dds
        if dds is None or not dds.mipmap_list:
            return True
        try:
            base = min(int(self.max_mipmap), len(dds.mipmap_list) - 1)
            needed = read_pattern.needs_build_slot(
                dds.mipmap_list, int(offset), int(length), base
            )
        except Exception as exc:
            log.debug(f"Admission check for {self.id} failed: {exc}")
            return True
        if not needed:
            bump("live_admission_skipped")
        return needed

    def live_slot_weight(self, offset, length):
        """Memory the live build of this read holds (for admission).

        Weighted by the read's first level (its largest): the whole level
        for a read of all of it, otherwise the share of its 256-pixel rows
        the read covers (rows are built as they are read).
        """
        dds = self.dds
        if dds is None or not dds.mipmap_list:
            return 0
        try:
            start = max(int(offset), dds.mipmap_list[0].startpos)
            mip = self.find_mipmap_pos(start)
            mm = dds.mipmap_list[mip]
            full = live_build_weight(dds.width, dds.height, mip)
            covered = min(int(offset) + int(length), mm.endpos) - start
            if covered >= mm.length:
                return full
            rows = max(1, math.ceil((max(4, int(dds.height) >> mip)) / 256))
            row_bytes = max(1, math.ceil(mm.length / rows))
            first = (start - mm.startpos) // row_bytes
            last = (start + max(1, covered) - 1 - mm.startpos) // row_bytes
            return min(full, math.ceil(full * (last - first + 1) / rows))
        except Exception:
            return 0

    def _note_tail_read(self, header_chunk, first_needed, end):
        """A read of the file's end the classifier did not place: the level
        it stands for, for the download ledger only (read_pattern.tail_level)."""
        try:
            level = read_pattern.tail_level(
                self.dds.mipmap_list, header_chunk, None, first_needed, end
            )
            if level is not None:
                _note_download_wanted(
                    self.row, self.col, self.tilename_zoom,
                    int(self.dds.width), level, tail=True,
                )
        except Exception:  # statistics only
            pass

    def _note_wanted_level(self, mip):
        """X-Plane wants ``mip`` of this tile now: evidence for the paging model."""
        self._last_wanted_mip = mip
        note_texture_wanted(
            self.id, getattr(self, "row", None), getattr(self, "col", None),
            getattr(self, "tilename_zoom", None), int(self.dds.width), mip,
        )

    def _read_unsealed(self, offset, length):
        """Bytes served as they are now, without sealing any mipmap-0 row."""
        with self._lock:
            green_sources = frozenset(self._green_mipmaps)
        return self.dds.read_served(offset, length, green_sources)

    def _base_level_wait(self, mipmap):
        """The least a build of ``mipmap`` waits for its chunks, or None.

        Only the base level (``base_mipmap``: four low-zoom chunks, the
        load level's) has one, and only while it is not built:
        wait_bands.base_wait_seconds(), whatever the read's own budget.
        Under ``smooth`` that budget is 0 s in flight, and on every header
        read it was 0 s on the loading screen too, so the base and every
        coarser level were painted missing colour for the whole open
        (ready-share plan, R18).
        """
        if not streaming_options.flag("wait_bands"):
            return None
        dds = self.dds
        if dds is None or not dds.mipmap_list:
            return None
        base = min(self.base_mipmap, len(dds.mipmap_list) - 1)
        if mipmap != base or dds.mipmap_list[base].retrieved:
            return None
        return wait_bands.base_wait_seconds()

    def _with_base_level_wait(self, mipmap, time_budget):
        """``(time_budget, maxwait)`` for a build of ``mipmap``.

        Unchanged, with ``maxwait`` None, unless it builds the base level:
        then both are raised to at least ``_base_level_wait``, so the build
        waits that long for its chunks even when the read's own budget and
        row wait are 0 s.
        """
        base_wait = self._base_level_wait(mipmap)
        if not base_wait:
            return time_budget, None
        if time_budget is not None and time_budget.remaining < base_wait:
            bump("base_level_wait_floor")
            time_budget = TimeBudget(base_wait)
        return time_budget, max(self.get_maxwait(), base_wait)

    def _ensure_base_mipmap(self):
        """Build the base level (``base_mipmap``) if it is not there yet.

        The base level is what every placeholder is stretched from. It waits
        for its chunks up to the far band's configured wait under every wait
        policy (``_base_level_wait``): they are the load level's four images,
        which the load-ahead fetched. A one-image level already built and
        real (a cache file of before 3.6.0) serves as well: nothing is built.
        A base built with missing imagery is built again by the next read
        that needs it (``_rebuild_header_base``).
        """
        dds = self.dds
        if dds is None or not dds.mipmap_list:
            return
        last = len(dds.mipmap_list) - 1
        base = min(self.base_mipmap, last)
        if dds.mipmap_list[base].retrieved or self.real_from() <= base:
            return
        one_image = min(self.max_mipmap, last)
        if one_image > base and self.real_from() <= one_image:
            bump("base_level_old_one_image")
            return
        wait = self.get_maxwait()
        if streaming_options.flag("wait_bands"):
            wait = wait_bands.base_wait_seconds()
            if self._read_band is None:
                self._read_band = wait_bands.FAR
        try:
            self.get_mipmap(base, time_budget=TimeBudget(wait))
        except Exception as exc:  # a placeholder still gets served
            log.debug(f"Base mipmap {base} for {self.id} failed: {exc}")
        with self._lock:
            painted = base in self._green_mipmaps
        if painted:
            self._header_painted_base = True
            bump("base_level_header_painted")

    def _rebuild_header_base(self, offset, end):
        """Before a read that needs the base level: build it again if the
        header chunk built it with missing imagery (``_ensure_base_mipmap``).

        The header chunk waits for the base level's four images only up to
        the far band's wait (0.5 s). X-Plane's load read of the same level
        follows at once and may wait longer by its band (6 s in the middle
        band, longer on the loading screen), so it gets its own build from
        the images that arrived since, instead of the painted one. Once per
        texture; the levels halved from the painted base go with it.
        """
        if not self._header_painted_base:
            return False
        dds = self.dds
        if dds is None or not dds.mipmap_list:
            return False
        base = min(self.base_mipmap, len(dds.mipmap_list) - 1)
        if end <= dds.mipmap_list[base].startpos:
            return False  # finer levels only: the base is not needed yet
        self._header_painted_base = False
        with self._lock:
            levels = sorted(
                level for level in self._green_mipmaps if level >= base
            )
            if base not in levels:
                return False
            for level in levels:
                if level < len(dds.mipmap_list):
                    dds.mipmap_list[level].retrieved = False
        for level in levels:
            self._forget_cached_image(level)
            with self._mipmap_builds_guard:
                coordinator = self._mipmap_builds.get(level)
            if coordinator is not None:
                coordinator.uncover(range(coordinator.total_rows))
        bump("base_level_rebuilt_after_header")
        return True

    def _read_with_mm0_sealing(self, offset, length):
        mm0 = self.dds.mipmap_list[0]
        overlap_start = max(int(offset), mm0.startpos)
        overlap_end = min(int(offset) + int(length), mm0.endpos)
        with self._lock:
            green_sources = frozenset(self._green_mipmaps)
        if overlap_start >= overlap_end:
            return self.dds.read_served(offset, length, green_sources)

        start_row, end_row, row_bytes, _total_rows = self._partial_row_range(
            0,
            overlap_start,
            overlap_end - overlap_start,
        )
        missing_generation = self._mm0_rows.next_generation()

        def missing_result(row):
            # No build installed this row: show the nearest built lower
            # mipmap upscaled instead of missing color where one exists.
            row_start = row * row_bytes
            row_data = covered = None
            if mm0.gaps(row_start, row_start + row_bytes) == [
                (row_start, row_start + row_bytes)
            ]:
                # Only a row nothing was written to; bytes already present
                # are served as they are.
                row_data, covered = self.dds.synthesize_mipmap_range(
                    0,
                    row_start,
                    row_start + row_bytes,
                    green_sources,
                )
            sources = [int(MipmapSource.MISSING_COLOR)] * self.chunks_per_row
            if row_data is None:
                row_data = mm0.read_at(
                    row * row_bytes,
                    row_bytes,
                    self.dds.blocksize,
                )
            else:
                for column in _covered_chunk_columns(
                    covered, self.chunks_per_row
                ):
                    sources[column] = int(MipmapSource.LOWER_MIPMAP_MEMORY)
                # Keep the substitute for this open so later reads of the
                # sealed row match what was first served. Reopen rebuilds it.
                # Sparse storage, so other unwritten rows stay gaps.
                self.dds.ensure_sparse_mipmap(0, row_bytes, self.chunks_per_col)
                self.dds.write_mipmap_at(0, row_start, row_data)
                bump("mm0_rows_upscaled_from_lower_mipmap")
            manifest = RowBuildManifest.create(
                tile_id=self.id,
                target_zoom=self.max_zoom,
                mipmap=0,
                row_index=row,
                build_generation=missing_generation,
                sources=bytes(sources),
                compressed_data=row_data,
            )
            return CompressedRowResult(row_data, manifest)

        data, manifests = self._mm0_rows.seal_and_read(
            range(start_row, end_row + 1),
            lambda: self.dds.read_served(offset, length, green_sources),
            missing_result,
        )
        for manifest in manifests:
            self._mm0_provenance.set_row(
                manifest.row_index,
                manifest.sources,
            )
        self._sync_mm0_manifest_state()
        for manifest in manifests:
            if not manifest.is_exact:
                self._schedule_future_cache_healing(manifest)
        if self._deferred_healing_manifests:
            self._drain_deferred_healing()
        return data

    def _record_mipmap_provenance(self, offset, length):
        """Count where the served bytes came from.

        Returns whether the mipmap 0 bytes in the range were all exact target
        imagery, or None when the range has none.
        """
        if self.dds is None or not self.dds.mipmap_list or length <= 0:
            return None
        served_exact = None
        requested_mipmap = self.find_mipmap_pos(offset)
        counters = {f"requested_mipmap:{requested_mipmap}": 1}
        if not self._effective_target_reported:
            self._effective_target_reported = True
            counters[f"effective_target_zoom:{self.max_zoom}"] = 1
            if self.max_zoom != self.tilename_zoom:
                counters["effective_target_capped"] = 1
        mm0 = self.dds.mipmap_list[0]
        overlap_start = max(int(offset), mm0.startpos)
        overlap_end = min(int(offset) + int(length), mm0.endpos)
        if overlap_start < overlap_end:
            relative_offset = overlap_start - mm0.startpos
            overlap_length = overlap_end - overlap_start
            row_bytes = max(1, mm0.length // self.chunks_per_col)
            sources = self._mm0_provenance.summarize_bytes(
                relative_offset,
                overlap_length,
                row_bytes,
            )
            exact = sources.get(
                pydds.MipmapProvenance.EXACT_TARGET, 0
            )
            lower = sum(
                sources.get(source, 0)
                for source in (
                    pydds.MipmapProvenance.LOWER_ZL_CACHE,
                    pydds.MipmapProvenance.LOWER_MIPMAP_MEMORY,
                    pydds.MipmapProvenance.CASCADE_NETWORK_FALLBACK,
                )
            )
            missing = sources.get(
                pydds.MipmapProvenance.MISSING_COLOR, 0
            )
            unknown = max(0, overlap_length - exact - lower - missing)
            served_exact = exact >= overlap_length
            counters.update(
                {
                    "mm0_served_exact_bytes": exact,
                    "mm0_served_lower_zl_bytes": lower,
                    "mm0_served_missing_bytes": missing,
                    "mm0_served_unknown_bytes": unknown,
                }
            )
            if (
                _prefetch_quality_mode()
                == PrefetchQualityMode.STRICT_TARGET
                and exact < overlap_length
            ):
                counters["strict_quality_failure"] = 1
            rows = (
                (relative_offset + overlap_length - 1) // row_bytes
                - relative_offset // row_bytes
                + 1
            )
            if self._predictive_complete_at is None:
                counters["mm0_reads_before_predictive_complete"] = 1
                counters["mm0_rows_served_before_predictive_complete"] = rows
            else:
                counters["mm0_rows_served_after_predictive_complete"] = rows
            if (
                not self._degraded_provenance_logged
                and exact < overlap_length
            ):
                self._degraded_provenance_logged = True
                log.info(
                    "MM0_DEGRADED: %s exact=%d lower=%d missing=%d unknown=%d",
                    self.id,
                    exact,
                    lower,
                    missing,
                    unknown,
                )
        bump_many(counters)
        return served_exact

    def _get_or_create_tile_time_budget(self):
        """The tile's budget across its reads (wait_bands.tile_budget_seconds)."""
        with self._time_budget_lock:
            if self._tile_time_budget is None:
                initial_load = _initial_load()
                budget_seconds = wait_bands.tile_budget_seconds(initial_load)
                quality_mode = _prefetch_quality_mode()
                if quality_mode == PrefetchQualityMode.PREFER_TARGET:
                    budget_seconds += max(
                        0.0,
                        float(
                            getattr(
                                CFG.autoortho,
                                "prefetch_quality_grace_sec",
                                5.0,
                            )
                        ),
                    )
                elif quality_mode == PrefetchQualityMode.STRICT_TARGET:
                    budget_seconds = max(
                        1.0,
                        float(
                            getattr(
                                CFG.autoortho,
                                "strict_target_deadline_sec",
                                120.0,
                            )
                        ),
                    )
                    if initial_load:
                        budget_seconds = min(
                            budget_seconds * wait_bands.INITIAL_LOAD_FACTOR,
                            wait_bands.INITIAL_LOAD_CAP_S,
                        )
                self._tile_time_budget = ReadActiveTimeBudget(budget_seconds)
            return self._tile_time_budget

    def _get_or_create_fallback_time_budget(self):
        if self.get_fallback_level() < 2 or not self.get_fallback_extends_budget():
            return None
        with self._time_budget_lock:
            if self._fallback_time_budget is None:
                timeout = max(
                    0.1,
                    float(getattr(CFG.autoortho, "fallback_timeout", 30.0)),
                )
                self._fallback_time_budget = TimeBudget(timeout)
            return self._fallback_time_budget

    def _row_deadline(self, mipmap, time_budget, maxwait=None):
        maxwait = self.get_maxwait() if maxwait is None else maxwait
        return QualityDeadlinePolicy.row_deadline(
            _prefetch_quality_mode(),
            time_budget,
            maxwait,
            getattr(CFG.autoortho, "prefetch_quality_grace_sec", 5.0),
            getattr(CFG.autoortho, "strict_target_deadline_sec", 120.0),
            mipmap == 0,
        )

    def _row_wait_seconds(self, mipmap, time_budget, maxwait=None):
        maxwait = self.get_maxwait() if maxwait is None else maxwait
        return QualityDeadlinePolicy.wait_seconds(
            _prefetch_quality_mode(),
            time_budget,
            maxwait,
            getattr(CFG.autoortho, "prefetch_quality_grace_sec", 5.0),
            getattr(CFG.autoortho, "strict_target_deadline_sec", 120.0),
            mipmap == 0,
        )

    def write(self):
        outfile = os.path.join(self.cache_dir, f"{self.row}_{self.col}_{self.maptype}_{self.tilename_zoom}_{self.tilename_zoom}.dds")
        self.ready.clear()
        self.dds.write(outfile)
        self.ready.set()
        return outfile

    def get_header(self):
        outfile = os.path.join(self.cache_dir, f"{self.row}_{self.col}_{self.maptype}_{self.tilename_zoom}_{self.tilename_zoom}.dds")
        
        self.ready.clear()
        self.dds.write(outfile)
        self.ready.set()
        return outfile

    @profiled_stage("image.compose")
    def get_img(self, mipmap, startrow=0, endrow=None, maxwait=5, min_zoom=None, time_budget=None,
                fallback_level_override=None, with_source_manifest=False,
                missing_out=None, standin_out=None):
        #
        # Get an image for a particular mipmap
        #
        # Args:
        #   missing_out: Optional list; True is appended when the composed
        #       image has missing-color chunks (False otherwise).
        #   standin_out: The same for chunks stretched from a coarser level.
        #   fallback_level_override: If provided, overrides the config fallback_level.
        #       Used by BackgroundDDSBuilder when predictive_dds_use_fallbacks=False
        #       to force fallback_level=0 (missing color only, no extra I/O).
        #
        
        # === TIME BUDGET INITIALIZATION ===
        # Per-request budget: Each X-Plane read() call now gets its own independent budget
        # created in read_dds_bytes(). The budget is passed through the call chain.
        # This ensures:
        # - No "budget starvation" for later reads to the same tile
        # - Consistent behavior regardless of read order
        # - Each request gets its full time budget for chunk collection
        
        if time_budget is not None:
            # Use the provided per-request budget
            if TRACE_READS:
                log.debug(f"GET_IMG: Using provided budget (elapsed={time_budget.elapsed:.2f}s, remaining={time_budget.remaining:.2f}s)")
        else:
            # Fallback: create budget if caller didn't provide one (internal
            # calls, tests). The tile budget from the wait bands, longer only
            # during the first load (before X-Plane ever connected; stutters
            # that briefly drop the connection do not count).
            effective_budget = wait_bands.tile_budget_seconds(_initial_load())
            log.debug(f"GET_IMG: Creating fallback budget {effective_budget:.1f}s (no budget passed)")
            time_budget = TimeBudget(effective_budget)

        # === FALLBACK CONFIGURATION ===
        # Get fallback settings for use by the fallback chain in process_chunk().
        # 
        # NOTE: Pre-building of lower mipmaps was removed due to severe diminishing returns:
        # - Cost: Paid on 100% of new tiles (85 extra downloads + 1-3s delay)
        # - Benefit: Only helped when mipmap 0 chunks fail (<5% of cases)
        # - Alternative: Fallback 3 (Cascading Download) handles failures on-demand
        #   with much lower overhead since it only activates when needed.
        #
        # fallback_level_override allows callers (e.g., BackgroundDDSBuilder) to
        # force a specific fallback behavior, bypassing user config.
        if fallback_level_override is not None:
            fallback_level = fallback_level_override
        else:
            fallback_level = self.get_fallback_level()
        fallback_extends_budget = self.get_fallback_extends_budget()
        
        # === FALLBACK BUDGET ===
        # When fallback_extends_budget is True, we create a SEPARATE budget for fallback operations.
        # This caps the TOTAL extra time spent on fallbacks (not per-chunk like before).
        # The fallback_budget is created lazily when the main budget exhausts.
        fallback_timeout = float(getattr(CFG.autoortho, 'fallback_timeout', 30.0))
        fallback_budget = None  # Created lazily when needed

        # Get effective zoom  
        zoom = min((self.max_zoom - mipmap), self.max_zoom)
        if TRACE_READS:
            log.debug(f"GET_IMG: Default tile zoom: {self.tilename_zoom}, Requested Mipmap: {mipmap}, Requested mipmap zoom: {zoom}")
        col, row, width, height, zoom, zoom_diff = self._get_quick_zoom(zoom, min_zoom)
        if TRACE_READS:
            log.debug(f"Will use:  Zoom: {zoom},  Zoom_diff: {zoom_diff}")
        
        if TRACE_READS:
            log.debug(f"GET_IMG: Final zoom {zoom} for mipmap {mipmap}, coords: {col}x{row}, size: {width}x{height}")
        
        # Do we already have this img?
        with self._lock:
            cached_img_data = self.imgs.get(mipmap)
        if cached_img_data is not None:
            cached = self._cached_image_for_request(
                mipmap,
                cached_img_data,
                startrow,
                endrow,
                zoom,
                with_source_manifest,
            )
            if cached is not None:
                if standin_out is not None:
                    with self._lock:
                        standin_out.append(mipmap in self._standin_images)
                return cached

        if TRACE_READS:
            log.debug(f"GET_IMG: MM List before { {x.idx:x.retrieved for x in self.dds.mipmap_list} }")
        with self._lock:
            already_retrieved = mipmap < len(self.dds.mipmap_list) and self.dds.mipmap_list[mipmap].retrieved
        if already_retrieved:
            log.debug(f"GET_IMG: We already have mipmap {mipmap} for {self}")
            return

        if startrow == 0 and endrow is None:
            complete_img = True
        else:
            complete_img = False

        startchunk = 0
        endchunk = None
        # Determine start and end chunk based on the actual zoom level we're using
        # Use the width/height calculated for the capped zoom level
        chunks_per_row = width  # width already accounts for capping
        if startrow:
            startchunk = startrow * chunks_per_row
        if endrow is not None:
            endchunk = (endrow * chunks_per_row) + chunks_per_row

        source_end = endchunk if endchunk is not None else width * height
        source_start = startchunk
        composed_sources = (
            bytearray(source_end - source_start)
            if mipmap == 0
            else None
        )

        def set_composed_source(chunk, source):
            if composed_sources is None:
                return
            global_index = (
                (int(chunk.row) - int(row)) * int(width)
                + int(chunk.col)
                - int(col)
            )
            local_index = global_index - source_start
            if 0 <= local_index < len(composed_sources):
                composed_sources[local_index] = int(source)
            
        if TRACE_READS:
            log.debug(f"GET_IMG: Chunk indices - start: {startchunk}, end: {endchunk}, chunks_per_row: {chunks_per_row}")


        # TODO: For further optimization, this wait could be moved to callers of get_img.
        # For now, the per-tile event-based wait is much faster than notify_all().
        
        grid = self._get_chunk_grid(zoom, min_zoom)
        if complete_img:
            chunks = grid.ensure_all()
        else:
            chunks = grid.ensure_range(
                startchunk,
                endchunk if endchunk is not None else grid.logical_length,
            )
        if TRACE_READS:
            log.debug(f"Start chunk: {startchunk}  End chunk: {endchunk}  Chunklen {len(self.chunks[zoom])} for zoom {zoom}")

        if TRACE_READS:
            log.debug(f"GET_IMG: {self} : Retrieve mipmap for ZOOM: {zoom} MIPMAP: {mipmap}")
        data_updated = False
        if TRACE_READS:
            log.debug(f"GET_IMG: {self} submitting chunks for zoom {zoom}.")
        for chunk in chunks:
            if self._is_live:
                _revive_for_request(chunk)
            if not chunk.ready.is_set():
                if TRACE_READS:
                    log.debug(f"GET_IMG: Submitting chunk {chunk} for zoom {zoom}")
                # INVERTED: Lower detail (higher mipmap) = lower priority number (more urgent)
                # This ensures lower-detail tiles load first, minimizing missing tiles
                base_priority = self.max_mipmap - mipmap
                
                # During initial load (before first connection), further deprioritize high-detail
                # to ensure lower mipmaps load completely first.
                # Uses has_ever_connected to avoid applying during temporary stutters.
                if _initial_load():
                    # Add penalty to high-detail mipmaps during initial load
                    # Mipmap 0 gets +20, mipmap 4 gets +0
                    initial_load_penalty = (self.max_mipmap - mipmap) * 5
                    base_priority = base_priority + initial_load_penalty
                
                # Apply spatial + predictive priority system
                # This considers distance from player and movement direction
                band = self._read_band
                if band is not None and streaming_options.flag("band_priorities"):
                    # Near reads first, then middle, then far; distance and
                    # direction only break ties within a band.
                    chunk.priority = wait_bands.chunk_priority(
                        band, mipmap
                    ) + _calculate_spatial_priority(
                        chunk.row, chunk.col, chunk.zoom, 0
                    ) / 20.0
                else:
                    chunk.priority = _calculate_spatial_priority(
                        chunk.row, chunk.col, chunk.zoom, base_priority
                    )

                want = chunk.priority
                chunk_getter.submit(chunk)
                if self._is_live and (
                    getattr(chunk, "in_queue", False) or getattr(chunk, "in_flight", False)
                ) and (
                    getattr(chunk, "prefetch", False)
                    or getattr(chunk, "priority", want) > want
                ):
                    # A prefetch of this texture (the ter warm, the start
                    # ring) queued it at the same moment: this read waits
                    # for it now.
                    promote = getattr(chunk_getter, "promote", None)
                    if promote is not None:
                        try:
                            promote(chunk, want)
                        except Exception:
                            pass
                data_updated = True
            else:
                if TRACE_READS:
                    log.debug(f"GET_IMG: Chunk {chunk} already ready - reusing for mipmap {mipmap}")
        if data_updated and mipmap == 0 and self._is_live:
            self._warm_fallback_mipmap_chunks()

        # We've already determined this mipmap is not marked as 'retrieved' so we should create 
        # a new image, regardless here.
        #if not data_updated:
        #    log.info("No updates to chunks.  Exit.")
        #    return False

        # Calculate image dimensions based on the actual zoom level we're using for downloads
        # This creates smaller textures that save VRAM when zoom is capped
        img_width = 256 * width
        partial_row_offset = 0
        if complete_img:
            img_height = 256 * height
        else:
            requested_rows = max(1, endrow - startrow + 1)
            img_height = 256 * requested_rows
            partial_row_offset = startrow * 256
        
        if TRACE_READS:
            log.debug(f"GET_IMG: Using download dimensions {width}x{height} chunks = {img_width}x{img_height} pixels")
        
        if TRACE_READS:
            log.debug(f"GET_IMG: Create new image: Zoom: {zoom} | {(img_width, img_height)}")
        
        # === PRE-INITIALIZE BASE LAYER FOR MIPMAP 0 ===
        # When building mipmap 0 (highest detail), instead of starting with a blank 
        # missing_color image, we initialize with an upscaled lower mipmap.
        # This ensures any chunks that are skipped due to budget exhaustion still 
        # show a blurry-but-colored texture instead of visible holes.
        #
        # Why this works:
        # - Mipmaps are built 4->3->2->1->0, so lower mipmaps are usually available
        # - Chunks overwrite the base as they complete (progressive refinement)
        # - No hole detection needed - base layer guarantees coverage
        # - Single upscale operation (efficient) vs per-hole fills
        #
        # Fallback order: mipmap 1 (best quality) -> 2 -> 3 -> 4 -> missing_color
        
        new_im = None
        prefill_source_mm = None
        
        if mipmap == 0 and fallback_level >= 1:
            # Try to find the best available lower mipmap to use as base.
            # Partial (row-range) reads are the normal X-Plane access pattern,
            # so they get the matching band of the lower mipmap; otherwise
            # every chunk that misses its deadline would show missing color.
            full_img_height = 256 * height
            for source_mm in [1, 2, 3, 4]:
                if source_mm > self.max_mipmap:
                    continue
                    
                with self._lock:
                    img_data = self.imgs.get(source_mm)
                if not img_data:
                    continue
                
                # Extract image from tuple format (image, col, row, zoom)
                if isinstance(img_data, tuple):
                    source_img = img_data[0]
                else:
                    source_img = img_data
                
                if source_img is None or getattr(source_img, '_freed', False):
                    continue
                
                # Calculate expected dimensions using _get_quick_zoom which
                # correctly accounts for min_zoom capping. Without this, the
                # bit-shift calculation (img_width >> source_mm) gives wrong
                # expected sizes when min_zoom > max_zoom - source_mm.
                source_zoom = self.max_zoom - source_mm
                _, _, sw_chunks, sh_chunks, _, _ = self._get_quick_zoom(source_zoom, self.min_zoom)
                expected_source_width = 256 * sw_chunks
                expected_source_height = 256 * sh_chunks

                if source_img._width != expected_source_width or source_img._height != expected_source_height:
                    log.debug(f"GET_IMG: Prefill skipping mipmap {source_mm} - size mismatch: "
                             f"got {source_img._width}x{source_img._height}, expected {expected_source_width}x{expected_source_height}")
                    continue

                # Calculate scale factor from actual dimensions
                scale_factor_w = img_width // expected_source_width
                scale_factor_h = full_img_height // expected_source_height
                if scale_factor_w != scale_factor_h or scale_factor_w < 1:
                    log.debug(f"GET_IMG: Prefill skipping mipmap {source_mm} - non-uniform scale: "
                              f"{scale_factor_w}x{scale_factor_h}")
                    continue
                scale_factor = scale_factor_w
                
                # Upscale to mipmap 0 size
                log.debug(f"GET_IMG: Pre-initializing mipmap 0 base from mipmap {source_mm} "
                         f"({source_img._width}x{source_img._height} -> {img_width}x{img_height}, scale={scale_factor}x)")
                
                try:
                    if complete_img:
                        new_im = source_img.scale(scale_factor)
                    elif (
                        scale_factor >= 2
                        and partial_row_offset % scale_factor == 0
                        and img_height % scale_factor == 0
                    ):
                        new_im = source_img.crop_and_upscale(
                            0,
                            partial_row_offset // scale_factor,
                            expected_source_width,
                            img_height // scale_factor,
                            scale_factor,
                        )
                    else:
                        new_im = None
                    if new_im is not None and new_im._width == img_width and new_im._height == img_height:
                        prefill_source_mm = source_mm
                        bump(f'mipmap0_prefill_from_mm{source_mm}')
                        log.debug(f"GET_IMG: Successfully pre-initialized base from mipmap {source_mm}")
                        break
                    else:
                        # Scale failed or wrong size - clean up and try next
                        if new_im is not None:
                            try:
                                new_im.close()
                            except Exception:
                                pass
                        new_im = None
                        log.debug(f"GET_IMG: Prefill scale from mipmap {source_mm} failed or wrong size")
                except Exception as e:
                    log.warning(f"GET_IMG: Prefill scale from mipmap {source_mm} exception: {e}")
                    new_im = None
        
        # Fall back to missing_color if no lower mipmap available or prefill disabled
        if new_im is None:
            new_im = AoImage.new(
                "RGBA",
                (img_width, img_height),
                (
                    CFG.autoortho.missing_color[0],
                    CFG.autoortho.missing_color[1],
                    CFG.autoortho.missing_color[2],
                ),
            )
            if mipmap == 0 and fallback_level >= 1:
                log.debug(f"GET_IMG: No lower mipmap available for prefill, using missing_color")
        else:
            log.debug(f"GET_IMG: Using prefilled base from mipmap {prefill_source_mm}")

        if mipmap == 0:
            initial_source = (
                MipmapSource.LOWER_MIPMAP_MEMORY
                if prefill_source_mm is not None
                else MipmapSource.MISSING_COLOR
            )
            composed_sources[:] = bytes([int(initial_source)]) * len(
                composed_sources
            )

        if TRACE_READS:
            log.debug(f"GET_IMG: Will use image {new_im}")

        # Check if we have any chunks to process
        if len(chunks) == 0:
            log.warning(f"GET_IMG: No chunks created for zoom {zoom}, mipmap {mipmap}")
            # Return the missing_color filled image we already created
            # This ensures consistency - X-Plane sees missing_color, not arbitrary gray
            if with_source_manifest and mipmap == 0:
                return ComposedImageResult(new_im, bytes(composed_sources))
            return new_im
        
        # Track if any pass needs a lazy build
        needs_lazy_build = False

        # THREE-PASS CHUNK COLLECTION
        #
        # Architecture:
        # 1. QUICK PASS: Process all already-ready chunks immediately (non-blocking)
        # 2. POLL PASS: Poll deferred chunks as they arrive, processing each immediately
        # 3. FALLBACK PASS: Apply disk cache / mipmap scaling / network fallbacks to still-missing chunks
        #
        # This prevents a single slow chunk from blocking the entire tile build.
        # Ready chunks are processed immediately regardless of submission order.

        total_chunks = len(chunks)
        chunks_with_images = set()  # Track which chunks have images for fallback sweep
        has_standin = False  # A chunk was stretched from a coarser level

        # === PASS 1: QUICK COLLECT (non-blocking) ===
        # Process all already-ready chunks in one fast sweep (~0ms wait)
        deferred_chunks = []  # [(chunk, start_x, start_y)]

        for chunk in chunks:
            start_x = int(chunk.width * (chunk.col - col))
            start_y = int(chunk.height * (chunk.row - row)) - partial_row_offset

            # Validate coordinates
            if start_x < 0 or start_y < 0:
                log.error(f"GET_IMG: Invalid negative coordinates: start_x={start_x}, start_y={start_y}")
                continue
            if start_x + chunk.width > img_width or start_y + chunk.height > img_height:
                log.error(f"GET_IMG: Coordinates extend beyond image: pos=({start_x},{start_y})")
                continue

            if chunk.permanent_failure:
                bump('chunk_missing_count')
                # Still add to deferred for fallback processing
                deferred_chunks.append((chunk, start_x, start_y))
                continue

            chunk_data = chunk.data  # TOCTOU-safe snapshot
            if chunk.ready.is_set() and chunk_data:
                # Decode immediately
                try:
                    with _decode_sem:
                        chunk_img = AoImage.load_from_memory(chunk_data)
                    if chunk_img:
                        _safe_paste(new_im, chunk_img, start_x, start_y)
                        chunks_with_images.add(id(chunk))
                        if mipmap == 0:
                            set_composed_source(
                                chunk,
                                MipmapSource.TARGET_PROVIDER,
                            )
                        time_budget.record_chunk_processed()
                    else:
                        deferred_chunks.append((chunk, start_x, start_y))
                except Exception as e:
                    log.error(f"GET_IMG: Pass 1 decode exception for {chunk}: {e}")
                    deferred_chunks.append((chunk, start_x, start_y))
            else:
                deferred_chunks.append((chunk, start_x, start_y))

        pass1_ready = len(chunks_with_images)
        if TRACE_READS:
            log.debug(f"GET_IMG: Pass 1 (quick): {pass1_ready}/{total_chunks} chunks ready, "
                     f"{len(deferred_chunks)} deferred")

        # === PASS 2: POLL DEFERRED CHUNKS (time-capped) ===
        # Poll all deferred chunks, processing any that become ready.
        # Each chunk gets at most `maxwait` seconds total before being moved to
        # fallback (Pass 3). The pass itself is capped at `maxwait` wall-clock
        # time — once that expires, ALL remaining chunks move to fallback.
        # This prevents a single slow chunk from consuming the entire budget.
        if deferred_chunks and not time_budget.exhausted:
            still_waiting = [(chunk, sx, sy) for chunk, sx, sy in deferred_chunks
                             if id(chunk) not in chunks_with_images and not chunk.permanent_failure]

            # Per-chunk deadline tracking: each chunk gets maxwait seconds from now
            pass2_start = time.monotonic()
            pass2_deadline = self._row_deadline(
                mipmap,
                time_budget,
                maxwait,
            )
            while still_waiting and not time_budget.exhausted:
                now = time.monotonic()
                if now >= pass2_deadline:
                    log.debug(f"GET_IMG: Pass 2 deadline reached after {now - pass2_start:.2f}s, "
                             f"{len(still_waiting)} chunks moving to fallback")
                    # Stop waiting. Downloads already in progress finish into
                    # the cache; queued work is cancelled to free its slot.
                    for chunk, _, _ in still_waiting:
                        chunk.release_after_deadline()
                    break

                newly_ready = []
                remaining = []

                for item in still_waiting:
                    chunk, sx, sy = item
                    if chunk.ready.is_set():
                        newly_ready.append(item)
                    else:
                        remaining.append(item)

                # Process all newly ready chunks
                for chunk, sx, sy in newly_ready:
                    chunk_data = chunk.data
                    if chunk_data:
                        try:
                            with _decode_sem:
                                chunk_img = AoImage.load_from_memory(chunk_data)
                            if chunk_img:
                                _safe_paste(new_im, chunk_img, sx, sy)
                                chunks_with_images.add(id(chunk))
                                if mipmap == 0:
                                    set_composed_source(
                                        chunk,
                                        MipmapSource.TARGET_PROVIDER,
                                    )
                                time_budget.record_chunk_processed()
                        except Exception as e:
                            log.error(f"GET_IMG: Pass 2 decode exception for {chunk}: {e}")

                still_waiting = remaining
                if not still_waiting:
                    break
                if _stalled_wait_ends(
                    [chunk for chunk, _, _ in still_waiting], pass2_deadline
                ):
                    break  # the stall cap: to the fallbacks, downloads go on

                # Wait briefly for ANY chunk to arrive (250ms poll interval)
                wait_cap = min(0.25, pass2_deadline - time.monotonic())
                if wait_cap <= 0:
                    break
                chunk_to_wait = still_waiting[0][0]
                time_budget.wait_with_budget(chunk_to_wait.ready, max_single_wait=wait_cap)

            # Update deferred_chunks for pass 3
            deferred_chunks = [(chunk, sx, sy) for chunk, sx, sy in deferred_chunks
                               if id(chunk) not in chunks_with_images]

        pass2_ready = len(chunks_with_images) - pass1_ready
        if TRACE_READS:
            log.debug(f"GET_IMG: Pass 2 (poll): {pass2_ready} additional chunks, "
                     f"{len(deferred_chunks)} still deferred")

        # === PASS 3: FALLBACK RESOLUTION ===
        # Apply fallback chain to still-missing chunks: disk cache, mipmap scaling, network
        # Local fallbacks (memory and disk) run even once the budget is spent:
        # they cost milliseconds and are the only alternative to missing
        # color. Only network fallbacks respect the budget below.
        local_resolver = None
        # Under strict_target (fallback_level 0) only chunks with no imagery
        # get a lower zoom; the rest wait for their real imagery.
        no_imagery_only = fallback_level < 1
        if deferred_chunks and (
            fallback_level >= 1 or self._no_imagery_fallback_level() >= 1
        ):
            # Neighbouring chunks share parents; decode each one once. After
            # the allowance only the closest lower zoom is searched, which
            # bounds the work on this read thread.
            local_resolver = self._new_fallback_resolver(fallback_level)
            local_budget = TimeBudget(_partial_fallback_resolve_seconds())
            for chunk, sx, sy in deferred_chunks:
                if id(chunk) in chunks_with_images:
                    continue
                if no_imagery_only and not self._chunk_is_no_imagery(chunk):
                    continue

                chunk_img = None
                chunk_source = None
                is_permanent_failure = chunk.permanent_failure

                # Budget exhaustion: attempt local fallbacks only (fast, sub-ms)
                budget_exhausted_at_entry = time_budget.exhausted
                if budget_exhausted_at_entry:
                    bump('chunk_budget_exhausted_local_fallback')

                # Fallback 1: disk cache (fast, ~1ms)
                chunk_img, chunk_source = self.get_best_chunk(
                    chunk.col,
                    chunk.row,
                    mipmap,
                    zoom,
                    with_source=True,
                    resolver=local_resolver,
                    time_budget=local_budget,
                )

                stretched = chunk_img is not None

                # Track lazy build need
                if not chunk_img and mipmap == 0:
                    with self._lock:
                        lazy_attempted = self._lazy_build_attempted
                    if not lazy_attempted:
                        needs_lazy_build = True

                # Fallback 2: mipmap scaling (fast, in-memory)
                if not chunk_img:
                    chunk_img, chunk_source = (
                        self.get_downscaled_from_higher_mipmap(
                            mipmap,
                            chunk.col,
                            chunk.row,
                            zoom,
                            with_source=True,
                        )
                    )

                # Fallback 3: network (only if budget allows and fallback_level >= 2)
                if not chunk_img and (not is_permanent_failure or True) and fallback_level >= 2:
                    stretched = True
                    if time_budget.exhausted and not fallback_extends_budget:
                        pass  # Skip network fallback
                    elif time_budget.exhausted and fallback_extends_budget:
                        if fallback_budget is None:
                            fallback_budget = self._get_or_create_fallback_time_budget()
                            if fallback_budget is not None:
                                log.info(
                                    "GET_IMG: Main budget exhausted, using shared "
                                    f"fallback budget {fallback_timeout:.1f}s"
                                )
                        if fallback_budget is not None and not fallback_budget.exhausted:
                            chunk_img, chunk_source = self.get_or_build_lower_mipmap_chunk(
                                mipmap, chunk.col, chunk.row, zoom,
                                main_budget=None,
                                fallback_budget=fallback_budget,
                                with_source=True,
                            )
                    elif not budget_exhausted_at_entry:
                        chunk_img, chunk_source = self.get_or_build_lower_mipmap_chunk(
                            mipmap, chunk.col, chunk.row, zoom,
                            main_budget=time_budget,
                            fallback_budget=fallback_budget,
                            fallback_timeout=fallback_timeout if fallback_extends_budget else None,
                            with_source=True,
                        )

                # Final retry: check if chunk completed during fallback attempts
                if not chunk_img and not is_permanent_failure:
                    chunk_data = chunk.data
                    if chunk.ready.is_set() and chunk_data:
                        try:
                            with _decode_sem:
                                chunk_img = AoImage.load_from_memory(chunk_data)
                            if chunk_img:
                                stretched = False
                                chunk_source = (
                                    pydds.MipmapProvenance.EXACT_TARGET
                                )
                        except Exception:
                            chunk_img = None

                if chunk_img:
                    _safe_paste(new_im, chunk_img, sx, sy)
                    chunks_with_images.add(id(chunk))
                    has_standin = has_standin or stretched
                    if mipmap == 0:
                        set_composed_source(
                            chunk,
                            chunk_source
                            or MipmapSource.UNKNOWN,
                        )
                    time_budget.record_chunk_processed()
                else:
                    # All fallbacks exhausted for this read. A download still
                    # in progress may heal the row later, so keep it.
                    chunk.release_after_deadline()
                    bump('chunk_missing_count')
                    if is_permanent_failure:
                        log.info(f"Chunk {chunk} permanently failed and all fallbacks exhausted")

        pass3_ready = len(chunks_with_images) - pass1_ready - pass2_ready
        if pass3_ready > 0:
            log.debug(f"GET_IMG: Pass 3 (fallback): {pass3_ready} additional chunks recovered")

        # Release any remaining unprocessed chunks. This catches chunks that
        # were never processed (e.g. fallback_level=0) or that fell through
        # all passes without getting an image.
        for chunk in chunks:
            if id(chunk) not in chunks_with_images and not chunk.ready.is_set():
                chunk.release_after_deadline()

        # === DEFERRED LAZY BUILD ===
        # If any executor thread signaled that lazy build is needed, do it now.
        # This runs in the main thread, avoiding the lock contention that caused
        # 300s stalls when calling get_img() from executor threads.
        with self._lock:
            lazy_attempted = self._lazy_build_attempted
        if needs_lazy_build and mipmap == 0 and not lazy_attempted:
            log.debug(f"GET_IMG: Running deferred lazy build (main thread, lock held)")
            self._try_lazy_build_fallback_mipmap(time_budget)
            
            # After lazy build, re-process any chunks that still need images
            # The lazy build created lower-detail mipmaps that Fallback 2 can use
            missing_after_lazy = [c for c in chunks if id(c) not in chunks_with_images 
                                  and not c.permanent_failure]
            if missing_after_lazy and len(self.imgs) > 0:
                log.debug(f"GET_IMG: Re-processing {len(missing_after_lazy)} chunks after lazy build")
                if local_resolver is not None:
                    # The lazy build added a lower-detail mipmap image and
                    # downloaded parents that were cached as misses.
                    local_resolver.set_mipmap_images(self.imgs)
                    local_resolver.forget_misses()
                for chunk in missing_after_lazy:
                    # Upscale the lower mipmap the lazy build just made (and
                    # any chunks it downloaded). Pure local work, so it runs
                    # regardless of budget.
                    chunk_img, chunk_source = self.get_best_chunk(
                        chunk.col,
                        chunk.row,
                        mipmap,
                        zoom,
                        with_source=True,
                        resolver=local_resolver,
                        time_budget=TimeBudget(
                            _partial_fallback_resolve_seconds()
                        ),
                    )
                    if chunk_img:
                        start_x = int(chunk.width * (chunk.col - col))
                        start_y = (
                            int(chunk.height * (chunk.row - row))
                            - partial_row_offset
                        )
                        _safe_paste(new_im, chunk_img, start_x, start_y)
                        chunks_with_images.add(id(chunk))
                        if mipmap == 0:
                            set_composed_source(
                                chunk,
                                chunk_source
                                or MipmapSource.UNKNOWN,
                            )
                        log.debug(f"GET_IMG: Recovered chunk via deferred lazy build fallback")
        if local_resolver is not None:
            local_resolver.close()

        # Determine if we need to cache this image for fallback/upscaling
        has_missing = not all(
            id(chunk) in chunks_with_images for chunk in chunks
        )
        if missing_out is not None:
            missing_out.append(has_missing)
        if standin_out is not None:
            standin_out.append(has_standin)
        # Cached images become fallback sources (upscaled into mipmap 0,
        # served to later reads), so never keep one with missing-color holes.
        should_cache = (
            complete_img
            and mipmap <= self.max_mipmap
            and not has_missing
        )
        if complete_img and not should_cache and mipmap <= self.max_mipmap:
            bump("tile_image_cache_skip_incomplete")
        
        if should_cache:
            log.debug(f"GET_IMG: Save complete image for later...")
            # Store image with metadata (col, row, zoom) for coordinate mapping in upscaling
            # Use _cache_image for LRU eviction to prevent unbounded memory growth
            with self._lock:
                should_cache = self._cache_image(
                    mipmap,
                    (new_im, col, row, zoom),
                )
                if should_cache and mipmap == 0 and composed_sources is not None:
                    self._cached_mm0_sources = bytes(composed_sources)
                if should_cache:
                    if has_standin:
                        self._standin_images.add(mipmap)
                    else:
                        self._standin_images.discard(mipmap)

        # Log budget summary including fallback budget if used
        if fallback_budget is not None:
            log.info(f"GET_IMG: DONE! Main budget: {time_budget.elapsed:.2f}s, "
                    f"Fallback budget: {fallback_budget.elapsed:.2f}s/{fallback_timeout:.1f}s "
                    f"(exhausted={fallback_budget.exhausted})")
        else:
            if TRACE_READS:
                log.debug(f"GET_IMG: DONE!  IMG created {new_im}")

        # OPTIMIZATION: In-place desaturation when image isn't cached
        # Only copy when image was saved to cache AND needs desaturation
        if _seasons_at_build():
            saturation = 0.01 * season_saturation_locked(self.row, self.col, self.tilename_zoom)
            if saturation < 1.0:    # desaturation is expensive
                if should_cache:
                    # Must copy because original is cached for fallback use
                    new_im = new_im.copy().desaturate(saturation)
                else:
                    # In-place desaturation - assign result for error handling
                    new_im = new_im.desaturate(saturation)
        
        # Return image along with mipmap and zoom level this was created at
        if with_source_manifest and mipmap == 0:
            return ComposedImageResult(new_im, bytes(composed_sources))
        return new_im

    def _is_cached_image(self, mipmap, img):
        with self._lock:
            cached = self.imgs.get(mipmap)
        if isinstance(cached, tuple):
            cached = cached[0] if cached else None
        return cached is img

    def _cached_image_for_request(
        self,
        mipmap,
        cached_img_data,
        startrow,
        endrow,
        zoom,
        with_source_manifest,
    ):
        """Serve a get_img request from a cached complete mipmap image.

        Partial (row-range) requests get a cropped copy of just those rows:
        returning the whole image made every later partial read compress the
        full mipmap, fail its length check and serve missing color even
        though the imagery was already in memory. Returns None when the cache
        cannot serve the request and the caller should compose normally.
        """
        if isinstance(cached_img_data, tuple):
            img = cached_img_data[0]
            cached_zoom = (
                cached_img_data[3] if len(cached_img_data) > 3 else zoom
            )
        else:
            img = cached_img_data
            cached_zoom = zoom
        if img is None or getattr(img, "_freed", False):
            return None

        complete_request = startrow == 0 and endrow is None
        if not complete_request:
            if cached_zoom != zoom:
                return None
            img_rows = img._height // 256
            first = max(0, int(startrow))
            last = img_rows - 1 if endrow is None else int(endrow)
            if first > last or last >= img_rows:
                return None
            cropped = AoImage.new(
                "RGBA",
                (img._width, (last - first + 1) * 256),
                (0, 0, 0),
            )
            if cropped is None:
                return None
            if not img.crop(cropped, (0, first * 256)):
                cropped.close()
                return None
            bump("cached_image_partial_crop")
            img = cropped

        if _seasons_at_build():
            saturation = 0.01 * season_saturation_locked(
                self.row,
                self.col,
                self.tilename_zoom,
            )
            if saturation < 1.0:
                # Cached images are stored before desaturation; serve the
                # same colors a freshly composed image would get.
                if img is cached_img_data or (
                    isinstance(cached_img_data, tuple)
                    and img is cached_img_data[0]
                ):
                    img = img.copy()
                if img is not None:
                    img = img.desaturate(saturation)
                if img is None:
                    return None

        log.debug(f"GET_IMG: Found saved image for mipmap {mipmap}: {img}")
        if with_source_manifest and mipmap == 0:
            with self._lock:
                sources = self._cached_mm0_sources
            if sources is None:
                sources = self._mm0_provenance.snapshot()
            if not complete_request:
                width = self._mm0_provenance.width
                sources = sources[first * width:(last + 1) * width]
            return ComposedImageResult(img, sources)
        return img

    def _warm_fallback_mipmap_chunks(self):
        """Fetch the fallback mipmap's chunks once a live mm0 row must wait.

        The fallback zoom (mipmap 2, or the deepest available) needs 1/16 of
        mipmap zero's downloads. Queuing it while the row waits for its own
        chunks means a row that misses its deadline can be upscaled from
        cached lower-zoom imagery instead of being served as missing color.
        Runs once per tile; reads served entirely from cache never pay for it.
        """
        if self._fallback_warm_requested or self.get_fallback_level() < 1:
            return 0
        self._fallback_warm_requested = True
        target_mipmap = min(2, self.max_mipmap)
        if target_mipmap <= 0 or target_mipmap in self.imgs:
            return 0
        grid = self._get_chunk_grid(self.max_zoom - target_mipmap)
        submitted = 0
        for chunk in grid.ensure_all():
            if chunk.ready.is_set() or chunk.in_queue or chunk.in_flight:
                continue
            chunk.priority = _calculate_spatial_priority(
                chunk.row,
                chunk.col,
                chunk.zoom,
                self.max_mipmap - target_mipmap,
            )
            chunk.fetch_purpose = "fallback"
            if chunk_getter.submit(chunk):
                submitted += 1
        bump("fallback_mipmap_warm_chunks", submitted)
        return submitted

    def _try_lazy_build_fallback_mipmap(self, time_budget=None):
        """
        Lazy build a lower-detail mipmap when the first chunk failure occurs.
        
        This is triggered on-demand (not proactively like pre-building) to provide
        Fallback 2 support. When a mipmap 0 chunk fails, we quickly build mipmap 2
        (which has only 16 chunks at ZL14 vs 256 at ZL16), enabling subsequent
        failing chunks to upscale from the built image.
        
        Key differences from pre-building:
        - Only runs when a failure actually occurs (not on every tile)
        - Only runs once per tile (tracked by _lazy_build_attempted)
        - Uses reduced time budget to avoid blocking
        - Builds mipmap 2 (faster than mipmap 1, still useful for upscaling)
        
        Returns:
            True if a mipmap was successfully built, False otherwise
        """
        # Only attempt once per tile
        if self._lazy_build_attempted:
            return False
        
        self._lazy_build_attempted = True
        
        # Choose which mipmap to build:
        # - Mipmap 2 (ZL14): 16 chunks, fast to build, 4x upscale to mipmap 0
        # - Mipmap 3 (ZL13): 4 chunks, very fast, 8x upscale (lower quality)
        # We use mipmap 2 as a balance between speed and quality
        target_mipmap = min(2, self.max_mipmap)
        
        # Skip if target_mipmap is 0 - we're already building mipmap 0,
        # so building it again as a "fallback" is redundant
        if target_mipmap == 0:
            log.debug("Lazy build: max_mipmap is 0, no lower-detail mipmap available")
            return False
        
        # Skip if we somehow already have this mipmap
        if target_mipmap in self.imgs:
            log.debug(f"Lazy build: mipmap {target_mipmap} already exists")
            return True
        
        # Calculate available budget for lazy build
        # Use at most 1.5 seconds or 30% of remaining budget
        if time_budget and not time_budget.exhausted:
            max_lazy_budget = min(1.5, time_budget.remaining * 0.3)
            if max_lazy_budget < 0.3:
                log.debug(f"Lazy build: insufficient budget ({max_lazy_budget:.2f}s), skipping")
                return False
            lazy_budget = TimeBudget(max_lazy_budget)
        else:
            # No budget or exhausted - use a small fixed budget
            lazy_budget = TimeBudget(1.0)
        
        log.debug(f"Lazy build: triggering build of mipmap {target_mipmap} "
                 f"(budget={lazy_budget.max_seconds:.2f}s)")
        bump('lazy_build_triggered')
        
        try:
            # Build the lower mipmap
            # This will populate self.imgs[target_mipmap] for Fallback 2 to use
            result = self.get_img(
                target_mipmap, 
                startrow=0, 
                endrow=None, 
                maxwait=1.0,
                time_budget=lazy_budget
            )
            
            if result and target_mipmap in self.imgs:
                log.debug(f"Lazy build: successfully built mipmap {target_mipmap}")
                bump('lazy_build_success')
                return True
            else:
                log.debug(f"Lazy build: mipmap {target_mipmap} build returned but not in imgs")
                return False
                
        except Exception as e:
            log.debug(f"Lazy build: failed to build mipmap {target_mipmap}: {e}")
            bump('lazy_build_failed')
            return False

    def _get_shared_fallback_chunk(self, col, row, zoom):
        """
        Get or create a fallback chunk from the shared pool.
        
        This enables chunk sharing: when multiple high-zoom chunks fail and need
        the same parent chunk, they share a single download instead of each
        downloading it independently.
        
        Thread-safe: Uses a lock to prevent race conditions.
        
        Args:
            col, row, zoom: Coordinates of the fallback chunk to get/create
            
        Returns:
            Chunk object (may already be ready, in-flight, or newly created)
        """
        key = (col, row, zoom)
        
        with self._fallback_pool_lock:
            if key in self._fallback_chunk_pool:
                chunk = self._fallback_chunk_pool[key]
                log.debug(f"Reusing shared fallback chunk {chunk} from pool")
                bump('fallback_chunk_pool_hit')
                return chunk
            
            # Evict oldest chunks if at limit to prevent unbounded memory growth
            while len(self._fallback_chunk_pool) >= self._FALLBACK_POOL_MAX_SIZE:
                oldest_key = next(iter(self._fallback_chunk_pool))
                old_chunk = self._fallback_chunk_pool.pop(oldest_key)
                try:
                    old_chunk.close()
                except Exception:
                    pass
                bump('fallback_chunk_pool_evict')
            
            # Create new chunk and add to pool
            # Use HIGH priority (low number) for fallback chunks since they're blocking
            # tile completion. Regular mipmap 0 chunks have priority ~5-10, so we use
            # priority 0 to ensure fallback chunks get processed urgently.
            # Pass tile_id for completion tracking (predictive DDS generation)
            chunk = Chunk(col, row, self.maptype, zoom, priority=0, cache_dir=self.cache_dir, tile_id=self.id)
            self._fallback_chunk_pool[key] = chunk
            bump('fallback_chunk_pool_miss')
            
            # Check cache - if hit, it's ready immediately
            if chunk.ready.is_set():
                log.debug(f"Created shared fallback chunk {chunk} - already cached")
            else:
                log.debug(f"Created shared fallback chunk {chunk} - needs download")
            
            return chunk

    def get_or_build_lower_mipmap_chunk(self, target_mipmap, col, row, zoom, 
                                         main_budget=None, fallback_budget=None,
                                         fallback_timeout=None,
                                         with_source=False):
        """
        Cascading fallback: Try to get/build progressively lower-detail mipmaps.
        Only downloads chunks on-demand when needed (lazy evaluation).
        
        OPTIMIZED: Uses shared chunk pool to prevent duplicate downloads.
        When multiple chunks fail and need the same parent, they share one download.
        
        Budget strategy:
        - Uses main_budget first (remaining time from tile's main budget)
        - When main_budget exhausts, creates/switches to fallback_budget (extra time)
        - This ensures max total time is: main_budget + fallback_timeout
        
        Args:
            target_mipmap: The mipmap level we need (e.g., 0)
            col, row, zoom: Chunk coordinates at target zoom
            main_budget: Primary TimeBudget (tile's main budget)
            fallback_budget: Extra TimeBudget for fallback extension (may be None, created lazily)
            fallback_timeout: Seconds for fallback budget (used to create it lazily when main exhausts)
        
        Returns:
            Upscaled AoImage or None
        """
        # Track the fallback budget - may be created lazily when main exhausts
        _fallback_budget = fallback_budget
        _using_fallback_budget = False

        def result(image, source=None):
            return (image, source) if with_source else image
        
        def get_active_budget():
            """Return the currently active budget, switching from main to fallback when needed."""
            nonlocal _fallback_budget, _using_fallback_budget
            if main_budget and not main_budget.exhausted:
                return main_budget
            # Main exhausted - try fallback budget
            if _fallback_budget is None and fallback_timeout:
                # Create fallback budget NOW (timer starts when main exhausts)
                _fallback_budget = TimeBudget(fallback_timeout)
                log.info(f"Cascading fallback: main budget exhausted, creating fallback budget {fallback_timeout:.1f}s")
            if _fallback_budget and not _fallback_budget.exhausted:
                if not _using_fallback_budget:
                    log.debug(f"Cascading fallback: switching to fallback budget "
                             f"(remaining={_fallback_budget.remaining:.2f}s)")
                    _using_fallback_budget = True
                return _fallback_budget
            return None
        
        # Early exit if both budgets exhausted
        active_budget = get_active_budget()
        if main_budget is None and fallback_budget is None:
            pass  # No budget constraints
        elif active_budget is None:
            log.debug(f"Cascading fallback: skipping - all budgets exhausted")
            return result(None)
        
        # Try each progressively lower-detail mipmap
        for fallback_mipmap in range(target_mipmap + 1, self.max_mipmap + 1):
            # Check budget at each iteration (may switch from main to fallback)
            active_budget = get_active_budget()
            if (main_budget is not None or fallback_budget is not None) and active_budget is None:
                log.debug(f"Cascading fallback: stopping at mipmap {fallback_mipmap} - all budgets exhausted")
                break
            
            log.debug(f"Cascading fallback: trying mipmap {fallback_mipmap} for failed mipmap {target_mipmap}")
            
            # Calculate coordinates at fallback mipmap level
            mipmap_diff = fallback_mipmap - target_mipmap
            fallback_col = col >> mipmap_diff
            fallback_row = row >> mipmap_diff
            fallback_zoom = zoom - mipmap_diff
            
            # OPTIMIZED: Use shared pool to prevent duplicate downloads
            # Multiple failing chunks that need the same parent share one download
            fallback_chunk = self._get_shared_fallback_chunk(fallback_col, fallback_row, fallback_zoom)
            
            # If not ready, submit for download and wait
            if not fallback_chunk.ready.is_set():
                # Submit if not already in flight or queue
                if not fallback_chunk.in_flight and not fallback_chunk.in_queue:
                    chunk_getter.submit(fallback_chunk)
                
                # Wait for download with budget awareness
                # Uses active_budget which may switch from main to fallback mid-wait
                active_budget = get_active_budget()
                if active_budget:
                    fallback_chunk_ready = active_budget.wait_with_budget(
                        fallback_chunk.ready,
                        max_single_wait=active_budget.remaining,
                    )
                else:
                    fallback_chunk_ready = fallback_chunk.ready.wait(
                        timeout=self._row_wait_seconds(
                            target_mipmap,
                            None,
                            self.get_maxwait(),
                        )
                    )
                
                if not fallback_chunk_ready:
                    # Check if we can switch to fallback budget and continue
                    active_budget = get_active_budget()
                    if active_budget:
                        log.debug(f"Cascading fallback: mipmap {fallback_mipmap} timed out, "
                                 f"continuing with budget (remaining={active_budget.remaining:.2f}s)")
                    else:
                        log.debug(f"Cascading fallback: mipmap {fallback_mipmap} timed out, all budgets exhausted")
                    # Don't close - shared pool manages lifecycle
                    continue
            
            # TOCTOU FIX: Capture local reference before checking/using.
            # Same pattern as process_chunk() - prevents race where another thread
            # could clear fallback_chunk.data between our check and decode.
            fallback_data = fallback_chunk.data
            
            # Chunk is ready - check if we have valid data
            if not fallback_data:
                log.debug(f"Cascading fallback: chunk {fallback_chunk} ready but no data")
                continue
            
            # Decode and upscale
            try:
                with _decode_sem:
                    fallback_img = AoImage.load_from_memory(fallback_data)
                    if fallback_img is None:
                        log.warning(f"Cascading fallback: load_from_memory returned None for {fallback_chunk}")
                        continue
                
                # Calculate which portion to extract and upscale
                scale_factor = 1 << mipmap_diff
                offset_col = col % scale_factor
                offset_row = row % scale_factor
                
                log.debug(f"CASCADE DEBUG: target=({col},{row}), fallback_chunk=({fallback_col},{fallback_row}), "
                         f"offset=({offset_col},{offset_row}), scale={scale_factor}")
                
                # Pixel position in fallback image
                pixel_x = offset_col * (256 // scale_factor)
                pixel_y = offset_row * (256 // scale_factor)
                crop_size = 256 // scale_factor
                
                # Upscale to 256x256
                upscaled = fallback_img.crop_and_upscale(
                    pixel_x, pixel_y, crop_size, crop_size, scale_factor
                )
                
                log.debug(f"Cascading fallback SUCCESS: upscaled mipmap {fallback_mipmap} -> {target_mipmap} "
                         f"at {col}x{row} (scale {scale_factor}x)")
                bump('upscaled_chunk_count')
                bump('chunk_from_cascade_fallback')
                
                # Don't close fallback_chunk - shared pool manages lifecycle
                # Other threads may still be using this chunk
                return result(
                    upscaled,
                    pydds.MipmapProvenance.CASCADE_NETWORK_FALLBACK,
                )
                
            except Exception as e:
                log.warning(f"Cascading fallback: failed to upscale from mipmap {fallback_mipmap}: {e}")
                continue
        
        log.debug(f"Cascading fallback: all mipmaps failed for {col}x{row} at mipmap {target_mipmap}")
        return result(None)

    def get_downscaled_from_higher_mipmap(
        self,
        target_mipmap,
        col,
        row,
        zoom,
        with_source=False,
    ):
        """
        Try to downscale an already-built higher-detail mipmap to fill a
        missing chunk. Upscaling from lower detail is ``get_best_chunk``.
        
        Args:
            target_mipmap: The mipmap level we need (e.g., 0 or 3)
            col, row, zoom: Chunk coordinates at target zoom
        
        Returns:
            Scaled AoImage or None
        """
        # Mipmap images cover the whole tile, so offsets are tile-local.
        origin_col, origin_row, _w, _h, _z, _d = self._get_quick_zoom()
        local_col = col - (origin_col >> target_mipmap)
        local_row = row - (origin_row >> target_mipmap)
        for higher_mipmap in range(target_mipmap):
            if higher_mipmap not in self.imgs:
                continue  # Haven't built this mipmap yet
            
            img_data = self.imgs[higher_mipmap]
            if not img_data:
                continue
            
            # Unpack metadata (or use old format for backward compat)
            if isinstance(img_data, tuple):
                higher_img = img_data[0]  # Extract image from tuple
            else:
                higher_img = img_data  # Old format: just the image
            
            if higher_img is None:
                continue
            
            # Calculate scale factor
            scale_factor = 1 << (target_mipmap - higher_mipmap)
            
            chunk_offset_x = local_col * 256 * scale_factor
            chunk_offset_y = local_row * 256 * scale_factor
            
            try:
                # Crop scale_factor*256 region, then downscale to 256
                crop_size = 256 * scale_factor
                cropped = AoImage.new('RGBA', (crop_size, crop_size), (0,0,0,0))
                
                # PHASE 2 FIX #6 & #8: Validate crop coordinates
                if chunk_offset_x < 0 or chunk_offset_y < 0:
                    log.warning(f"GET_IMG: Negative crop offset: ({chunk_offset_x},{chunk_offset_y}), skipping fallback")
                    continue
                
                # Check bounds
                higher_width, higher_height = higher_img.size
                if chunk_offset_x + crop_size > higher_width or chunk_offset_y + crop_size > higher_height:
                    log.warning(f"GET_IMG: Crop extends beyond image: pos=({chunk_offset_x},{chunk_offset_y}), size={crop_size}, image=({higher_width}x{higher_height})")
                    continue
                
                if not higher_img.crop(cropped, (chunk_offset_x, chunk_offset_y)):
                    log.warning(f"GET_IMG: crop() failed for fallback at ({chunk_offset_x},{chunk_offset_y})")
                    continue
                
                downscale_steps = int(math.log2(scale_factor))
                downscaled = cropped.reduce_2(downscale_steps)
                
                log.debug(f"Downscaled mipmap {higher_mipmap} to fill missing mipmap {target_mipmap} chunk at {col}x{row}")
                bump('downscaled_chunk_count')
                return (
                    (
                        downscaled,
                        pydds.MipmapProvenance.LOWER_MIPMAP_MEMORY,
                    )
                    if with_source
                    else downscaled
                )
            except Exception as e:
                log.debug(f"Failed to downscale from mipmap {higher_mipmap}: {e}")
                continue
        
        # Search for lower-detail mipmaps (higher mipmap numbers) to upscale
        for lower_mipmap in range(target_mipmap + 1, self.max_mipmap + 1):
            if lower_mipmap not in self.imgs:
                continue
            
            img_data = self.imgs[lower_mipmap]
            if not img_data:
                continue
            
            # Unpack metadata
            if isinstance(img_data, tuple):
                lower_img, base_col, base_row, base_zoom = img_data
            else:
                continue  # Old format without metadata, skip
            
            # Calculate scale factor and relative position
            scale_factor = 1 << (lower_mipmap - target_mipmap)
            
            # Map requested chunk to position in lower-detail image
            # lower_img was built from chunks starting at (base_col, base_row) at base_zoom
            # We need chunk (col, row) at zoom
            
            # Convert requested chunk coords to the zoom level of the lower image
            zoom_diff = zoom - base_zoom
            if zoom_diff >= 0:
                # Requested chunk is at higher or same zoom as image base
                # Calculate which parent chunk at base_zoom level
                parent_col = col >> zoom_diff
                parent_row = row >> zoom_diff
                
                # Relative to base position (which parent chunk in the image)
                rel_col = parent_col - base_col
                rel_row = parent_row - base_row
                
                # Calculate sub-chunk offset within that parent (0 to 2^zoom_diff-1)
                sub_col = col & ((1 << zoom_diff) - 1)  # Equivalent to col % (1 << zoom_diff)
                sub_row = row & ((1 << zoom_diff) - 1)
            else:
                # Requested chunk is at lower zoom (shouldn't happen but handle it)
                parent_col = col << (-zoom_diff)
                parent_row = row << (-zoom_diff)
                rel_col = parent_col - base_col
                rel_row = parent_row - base_row
                sub_col = 0
                sub_row = 0
            
            # Size to crop from lower image (will be upscaled by scale_factor)
            crop_size = 256 // scale_factor
            
            # Each parent chunk in the image is 256px wide
            # We need to find the sub-chunk within that 256x256 parent
            # Each sub-chunk occupies (256 // scale_factor) pixels in the parent
            sub_chunk_size_in_parent = crop_size  # Same as 256 // scale_factor
            pixel_x = rel_col * 256 + sub_col * sub_chunk_size_in_parent
            pixel_y = rel_row * 256 + sub_row * sub_chunk_size_in_parent
            
            log.debug(f"MIPMAP UPSCALE DEBUG: target=({col},{row},z{zoom}) base=({base_col},{base_row},z{base_zoom}) parent=({parent_col},{parent_row}) sub=({sub_col},{sub_row}) pixel=({pixel_x},{pixel_y}) crop={crop_size}")
            
            # Bounds check
            img_width, img_height = lower_img.size
            if (pixel_x < 0 or pixel_y < 0 or 
                pixel_x + crop_size > img_width or 
                pixel_y + crop_size > img_height):
                log.debug(f"Upscale bounds check failed: pos ({pixel_x},{pixel_y}) crop {crop_size} img ({img_width}x{img_height})")
                continue
            
            try:
                upscaled = lower_img.crop_and_upscale(
                    pixel_x, pixel_y, crop_size, crop_size, scale_factor
                )
                log.debug(f"Upscaled mipmap {lower_mipmap} (zoom {base_zoom}) to fill mipmap {target_mipmap} chunk at {col}x{row}")
                bump('upscaled_chunk_count')
                return (
                    (
                        upscaled,
                        pydds.MipmapProvenance.LOWER_MIPMAP_MEMORY,
                    )
                    if with_source
                    else upscaled
                )
            except Exception as e:
                log.debug(f"Failed to upscale from mipmap {lower_mipmap}: {e}")
                continue
        
        return (None, None) if with_source else None

    def _mark_painted_chunks_missing(
        self, builder, read_mm0, sources, missing_color
    ):
        """Record chunks the native builder could not decode as missing.

        Native whole-tile builds report at most a count of decode failures;
        locate them in mipmap 0 (``read_mm0()`` returns its compressed
        bytes) so they are not recorded, or persisted, as exact. With
        ``builder=None`` (builds that report nothing) mipmap 0 is always
        checked. ``sources`` must be a bytearray; it is updated in place.
        """
        if builder is not None:
            try:
                if not builder.get_status().get("chunks_failed", 0):
                    return []
            except Exception:
                return []
        if self.dds is None:
            return []
        try:
            mm0_bytes = read_mm0()
        except OSError:
            return []
        painted = painted_missing_chunks(
            mm0_bytes,
            self.chunks_per_row,
            self.chunks_per_col,
            self.dds.blocksize,
            missing_color,
            [
                index
                for index, source in enumerate(sources)
                if source == int(MipmapSource.TARGET_PROVIDER)
            ],
        )
        missing = []
        corrupt = []
        for index in painted:
            jpeg = self._chunk_jpeg_for_index(index)
            if jpeg is None:
                missing.append(index)  # gone before the native read
            elif not _jpeg_decodes(jpeg):
                corrupt.append(index)
        for index in missing + corrupt:
            sources[index] = int(MipmapSource.MISSING_COLOR)
        if corrupt:
            bump("native_corrupt_jpeg_chunks", len(corrupt))
            self._discard_corrupt_chunks(self.max_zoom, 0, corrupt)
        return missing + corrupt

    def _confirm_corrupt_chunks(self, indices, jpeg_for):
        """Painted chunks whose JPEG really fails to decode. A provider tile
        that is uniformly the missing color (flat water, black no-data) is
        real imagery and is kept."""
        return [index for index in indices if not _jpeg_decodes(jpeg_for(index))]

    def _chunk_jpeg_for_index(self, index):
        """JPEG of max_zoom chunk ``index`` from memory or the disk cache."""
        col, row = self._max_zoom_chunk_coords(index)
        data = self._fallback_memory_jpeg(col, row, self.max_zoom)
        if data:
            return data
        path = os.path.join(
            self.cache_dir, f"{col}_{row}_{self.max_zoom}_{self.maptype}.jpg"
        )
        if chunk_store.enabled():
            return chunk_store.read_chunk_path(path)
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None

    def _native_tile_coords(self):
        """``(row, col)`` tile index for native builders that read the disk
        cache themselves (they compute ``index * chunks_per_side + i``), or
        None when the max_zoom grid is not aligned to whole tiles."""
        col, row, width, height, _zoom, _diff = self._get_quick_zoom()
        if width != height or col % width or row % height:
            return None
        return row // height, col // width

    def _cached_chunk_sources(self):
        """Provenance for a build that reads chunks from the disk cache:
        exact where the max_zoom JPEG is cached, missing elsewhere."""
        col, row, width, height, zoom, _diff = self._get_quick_zoom()
        sources = bytearray(width * height)
        paths = [
            os.path.join(
                self.cache_dir,
                f"{col + index % width}_{row + index // width}_{zoom}_{self.maptype}.jpg",
            )
            for index in range(width * height)
        ]
        present = (
            chunk_store.chunk_paths_present(paths)
            if chunk_store.enabled()
            else {path for path in paths if os.path.isfile(path)}
        )
        for index, path in enumerate(paths):
            sources[index] = int(
                MipmapSource.TARGET_PROVIDER
                if path in present
                else MipmapSource.MISSING_COLOR
            )
        return sources

    def _discard_corrupt_chunks(self, zoom, first_index, local_indices):
        """Drop downloads whose JPEG failed to decode so the next request
        fetches them again instead of reusing the bad cache file."""
        grid = self.chunks.get(zoom)
        if grid is None:
            return
        for local_index in local_indices:
            index = first_index + int(local_index)
            if not 0 <= index < grid.logical_length:
                continue
            row, col = divmod(index, grid.width)
            chunk = grid.peek(grid.col + col, grid.row + row)
            if chunk is None:
                continue
            if chunk_store.enabled():
                chunk_store.remove_chunk_path(chunk.cache_path)
            else:
                try:
                    os.remove(chunk.cache_path)
                except OSError:
                    pass
            _chunk_cache_index.mark_missing(chunk.cache_path)
            if chunk.lt_cache_path and _lt_available(chunk.lt_cache_dir):
                # Fire and forget: a hung long-term share must not stall the
                # read thread.
                try:
                    _lt_io_executor.submit(_remove_quietly, chunk.lt_cache_path)
                except RuntimeError:
                    pass  # executor shut down
            chunk.reset_for_retry()

    def _fallback_memory_jpeg(self, col, row, zoom):
        """JPEG of a chunk this tile already holds in memory, if ready."""
        grid = self.chunks.get(zoom)
        if grid is None:
            return None
        chunk = grid.peek(col, row)
        if chunk is None or not chunk.ready.is_set():
            return None
        return chunk.data or None

    def _fallback_lt_jpeg(self, col, row, zoom):
        """JPEG from the long-term cache; reads time out on a hung share."""
        lt_dir = _resolve_lt_cache_dir()
        if not lt_dir or not _lt_available(lt_dir):
            return None
        return _lt_read_bytes(
            _lt_chunk_path(lt_dir, f"{col}_{row}_{zoom}_{self.maptype}")
        )

    def _max_zoom_chunk_coords(self, index):
        """Absolute chunk coordinates at max_zoom for a row-major index.

        ``self.col``/``self.row`` are in tile-name zoom units, which differ
        from max_zoom whenever the target zoom is capped or raised.
        """
        col, row, width, _height, _zoom, _diff = self._get_quick_zoom()
        return col + index % width, row + index // width

    def _new_fallback_resolver(self, fallback_level):
        """Fallback resolver wired to this tile's memory, caches and mipmaps.

        Returns None if the resolver module cannot be imported. Callers
        should ``close()`` it to free decoded parent chunks early.
        """
        resolver_class = _fallback_resolver_class()
        if resolver_class is None:
            return None
        col, row, _width, _height, _zoom, _diff = self._get_quick_zoom()
        resolver = resolver_class(
            cache_dir=self.cache_dir,
            maptype=self.maptype,
            tile_col=self.col,
            tile_row=self.row,
            tile_zoom=self.max_zoom,
            fallback_level=fallback_level,
            max_mipmap=self.max_mipmap,
            downloader=None,
            memory_reader=self._fallback_memory_jpeg,
            secondary_reader=self._fallback_lt_jpeg,
            grid_origin=(col, row),
            no_imagery=self._chunk_has_no_imagery,
            no_imagery_level=self._no_imagery_fallback_level(),
        )
        resolver.set_mipmap_images(self.imgs)
        return resolver

    def get_best_chunk(self, col, row, mm, zoom, with_source=False,
                       resolver=None, time_budget=None):
        """
        Upscale the closest lower-zoom imagery available locally to fill a
        missing chunk: this tile's lower mipmap images, chunks in memory, the
        disk cache and the long-term cache.

        Args:
            col, row: Chunk coordinates at target zoom
            mm: Target mipmap level
            zoom: Target zoom level (the chunk's own zoom)
            resolver: Optional shared resolver, so a batch of neighbouring
                chunks decodes each parent chunk once
            time_budget: Once exhausted only the closest lower zoom is
                searched

        Returns:
            Upscaled 256x256 AoImage or None if no local fallback was found
        """
        owned = resolver is None
        if owned:
            resolver = self._new_fallback_resolver(1)
        chunk_img = None
        if resolver is not None:
            try:
                chunk_img = resolver.lower_zoom_image(
                    col, row, zoom, mm, time_budget
                )
            finally:
                if owned:
                    resolver.close()

        if chunk_img is None:
            log.debug(f"No best chunk found for {col}x{row}x{zoom}!")
            return (None, None) if with_source else None
        bump('upscaled_from_jpeg_count')
        return (
            (chunk_img, pydds.MipmapProvenance.LOWER_ZL_CACHE)
            if with_source
            else chunk_img
        )

    def get_maxwait(self):
        """Longest wait for one row of chunks: a near read's band wait.

        Callers pass the read's own budget too (the band budget from
        ``_band_budget``), which bounds this.
        """
        return wait_bands.chunk_wait_seconds(flight_is_starting())

    def get_fallback_level(self):
        """Get the fallback level as an integer.
        
        Converts string config values to integer:
        - 'none' -> 0 (skip all fallbacks)
        - 'cache' -> 1 (disk cache and pre-built mipmaps only)
        - 'full' -> 2 (all fallbacks including network downloads)
        
        For backwards compatibility, also accepts integer strings '0', '1', '2'
        and boolean True/False (legacy config parsing artifacts).
        """
        if _prefetch_quality_mode() == PrefetchQualityMode.STRICT_TARGET:
            return 0
        return self._configured_fallback_level()

    def _no_imagery_fallback_level(self):
        """The fallback level for chunks the provider has no imagery for.

        ``strict_target`` (``texture_wait_policy = quality``) turns fallbacks
        off so nothing coarser is served while the real chunk may still
        come. A chunk with no imagery never comes: it gets the configured
        lower-zoom fallbacks, as under the other policies, not
        ``missing_color``.
        """
        return self._configured_fallback_level()

    @staticmethod
    def _chunk_is_no_imagery(chunk):
        return getattr(chunk, "failure_reason", None) == "no_imagery"

    def _chunk_has_no_imagery(self, col, row, zoom):
        """``FallbackResolver``'s test: the chunk at (col, row, zoom) is one
        the provider has no imagery for."""
        grid = self.chunks.get(int(zoom)) if self.chunks else None
        chunk = grid.peek(col, row) if grid is not None else None
        return chunk is not None and self._chunk_is_no_imagery(chunk)

    def _configured_fallback_level(self):
        """``[autoortho] fallback_level`` as 0-2, whatever the quality mode."""
        fb_value = getattr(CFG.autoortho, 'fallback_level', 'cache')

        # Handle string values
        if isinstance(fb_value, str):
            fb_lower = fb_value.lower().strip()
            if fb_lower == 'none':
                return 0
            elif fb_lower == 'cache':
                return 1
            elif fb_lower == 'full':
                return 2
            else:
                # Try parsing as integer for backwards compatibility
                try:
                    # Clamp to valid range 0-2
                    return max(0, min(2, int(fb_value)))
                except ValueError:
                    return 1  # Default to cache
        # Handle boolean (from SectionParser when value was '0' or '1')
        elif isinstance(fb_value, bool):
            return 2 if fb_value else 0
        # Handle integer
        elif isinstance(fb_value, int):
            return max(0, min(2, fb_value))
        else:
            return 1  # Default to cache

    def get_fallback_extends_budget(self):
        """Check if fallbacks should extend beyond the time budget.
        
        When True and fallback_level is 'full', network fallbacks will continue
        even after the tile time budget is exhausted (prioritizing quality over timing).
        
        When False, fallbacks respect the time budget strictly (prioritizing timing over quality).
        
        Returns:
            bool: True if fallbacks should ignore budget exhaustion
        """
        fb_value = getattr(CFG.autoortho, 'fallback_extends_budget', False)
        
        # Handle string values from config
        if isinstance(fb_value, str):
            return fb_value.lower().strip() in ('true', '1', 'yes', 'on')
        # Handle boolean directly
        elif isinstance(fb_value, bool):
            return fb_value
        else:
            return False  # Default: respect budget

    def _has_downloads_under_way(self):
        """A chunk of this tile is queued for download or being downloaded."""
        with self._lock:
            grids = list(self.chunks.values())
        for grid in grids:
            chunks = grid.materialized() if isinstance(grid, ChunkGrid) else (grid or ())
            for chunk in chunks:
                if chunk.in_queue or chunk.in_flight:
                    return True
        return False

    def build_level_in_background(self, level, thread_cap=None):
        """Build ``level`` and the coarser ones from imagery at hand, and save them.

        For the level builder (level_builder.py): the build is the live
        read's own (``_try_native_mipmap_build``), so the bytes are the same.
        It never downloads, never waits for a build of X-Plane's, and never
        paints missing imagery: when a chunk of these levels has no data
        nothing is built, which also keeps the build from making a coarser
        level by halving, as a live build does when that level's imagery is
        missing. The levels coarser than the base level are halved from it
        by design (``_base_level``): none of their images is needed.
        Returns ``level_builder.BUILT`` or why nothing was built.
        """
        level = int(level)
        if level <= 0 or level > self.max_mipmap:
            return "build_failed"
        base = self.base_mipmap
        level = min(level, base)
        dds = self.dds
        if self._closed or dds is None or level <= 0:
            return "build_failed"
        if dds.mipmap_list[level].retrieved:
            return "in_memory"
        # Coarser levels the cache file holds need no images: those were not
        # kept once saved (B2), the build halves them in memory, and the
        # store skips levels the file holds, so no saved level is halved.
        held_from = self._file_holds_from() if _forget_saved_images else None
        for coarser in range(level, base + 1):
            zoom = self.max_zoom - coarser
            if zoom < self.min_zoom:
                break
            if coarser > level and held_from is not None and coarser >= held_from:
                break
            datas = self._collect_chunks_for_zoom(zoom)
            if not datas or any(not data for data in datas):
                return "missing_imagery"
        coordinator = self._get_mipmap_build_coordinator(level)
        # A deadline of now: a level X-Plane is building is left to it.
        action, revision = coordinator.begin_full(time.monotonic())
        if action == "complete":
            return "in_memory"
        if action != "build":
            return "live_build"
        success = False
        try:
            if not self._try_native_mipmap_build(
                level,
                None,
                build_priority=PRIORITY_PREFETCH,
                thread_cap=thread_cap,
            ):
                return "build_failed"
            dds = self.dds
            with self._lock:
                green = level in self._green_mipmaps
            success = bool(
                dds is not None
                and dds.mipmap_list[level].retrieved
                and not green
            )
            if not success:
                return "build_failed"
            if not self._try_incremental_dds_store(level):
                # Built, and in memory for a read; the file does not have it.
                return "not_saved"
            return level_builder.BUILT
        finally:
            coordinator.finish_full(revision, success)

    def _file_holds_from(self):
        """The finest level this texture's cache file holds with every coarser
        one (0: complete), or None."""
        cache = dynamic_dds_cache
        if cache is None:
            return None
        try:
            return cache.finest_level(
                self.row, self.col, self.maptype, self.tilename_zoom, self.max_zoom
            )
        except Exception:
            return None

    def _try_incremental_dds_store(self, mipmap):
        """Persist intermediate mipmaps (1+) incrementally to DDS cache.

        True when levels were handed to the cache."""
        if mipmap == 0 or dynamic_dds_cache is None or self.dds is None:
            return False
        if not _persist_partial_dds:
            return False
        _partially_cached = getattr(self, '_dds_populated_mipmaps', None) is not None
        if self._prepopulated and not _partially_cached:
            return False
        if self._completion_reported:
            return False
        try:
            mm_data = {}
            mm_offsets = {}
            with self._lock:
                green = set(self._green_mipmaps)
                stretched = set(self._standin_mipmaps)
            leave_out = self._stretched_levels_to_leave_out() if stretched else set()
            for i in range(mipmap, len(self.dds.mipmap_list)):
                mm = self.dds.mipmap_list[i]
                if i in green:
                    continue
                if i in leave_out:
                    # Stretched because its images were late (R23).
                    bump("dds_cache_stretched_level_left_out")
                    continue
                if mm.retrieved and mm.buffer is not None:
                    data = mm.buffer.read_at(0, mm.length)
                    if data:
                        mm_data[i] = data
                        mm_offsets[i] = (mm.startpos, mm.length)
            if mm_data:
                # On the cache's maintenance pool: the store reads, merges
                # and compresses the whole texture file, and this often runs
                # on the read that completed the level (ready share plan,
                # R15). The level bytes above are copies.
                return bool(dynamic_dds_cache.enqueue_incremental(
                    self.id, self.max_zoom,
                    self.row, self.col, self.maptype,
                    self.tilename_zoom,
                    self.dds.header.getvalue(),
                    self.dds.total_size,
                    self.dds.width, self.dds.height,
                    self.dds.mipMapCount,
                    mm_data, mm_offsets,
                    # Once these levels are in the file, their images are
                    # not kept (B2).
                    **_store_callback_kwargs(
                        dynamic_dds_cache,
                        _saved_levels_callback(self, tuple(
                            i for i in mm_data
                            if i not in stretched
                            and len(mm_data[i]) == mm_offsets[i][1]
                        )),
                    ),
                ))
        except Exception as e:
            log.warning(f"Incremental DDS cache store failed for {self.id} mm{mipmap}: {e}")
        return False

    @profiled_stage("dds.native_mipmap_build")
    def _try_native_mipmap_build(self, mipmap: int, time_budget=None,
                                 maxwait=None, build_priority=PRIORITY_LIVE,
                                 thread_cap=None) -> bool:
        """
        Try to build a single mipmap level using native aopipeline.
        
        This is ~3-4x faster than Python for mipmaps with 16+ chunks:
        - Mipmap 1 (256 chunks): ~4x faster
        - Mipmap 2 (64 chunks): ~3.3x faster
        - Mipmap 3 (16 chunks): ~3x faster
        - Mipmap 4 (4 chunks): Minimal benefit, but still faster
        
        Uses build_single_mipmap() which does parallel JPEG decode + DXT compress.
        Returns raw DXT bytes that are written directly to DDS mipmap buffer.
        
        Optimized data loading:
        1. Batch cache read with _batch_read_cache_files() - parallel I/O
        2. Download missing chunks if below threshold - respects time budget
        
        Args:
            mipmap: Mipmap level to build (1-4 typically, 0 uses full aopipeline)
            time_budget: Optional TimeBudget for chunk collection and downloads
            maxwait: Longest wait for the chunks (``get_maxwait()`` when None)
            build_priority: The build's place among those asking for native
                threads (live builds first).
            thread_cap: At most this many native threads (None: no cap).

        Returns:
            True if native build succeeded
            False if should fall back to Python path
        """
        build_start = time.monotonic()
        
        # ═══════════════════════════════════════════════════════════════════════
        # EARLY CHECKS
        # ═══════════════════════════════════════════════════════════════════════
        
        # Guard against race where tile is being closed
        if self.dds is None:
            log.debug(f"_try_native_mipmap_build: DDS is None for {self.id}")
            return False
        
        # Check if native mipmap build is enabled
        if not getattr(CFG.autoortho, 'native_mipmap_enabled', True):
            return False
        
        # Get native DDS module
        native_dds = _get_native_dds()
        if native_dds is None or not hasattr(native_dds, 'build_single_mipmap'):
            return False
        
        # Calculate zoom level for this mipmap
        zoom = self.max_zoom - mipmap
        if zoom < self.min_zoom:
            return False
        
        # Real imagery at mipmap 0 gives every coarser level by halving: no
        # downloads of this level's own chunks (item 5, real_from_index).
        if (
            mipmap > 0
            and streaming_options.flag("real_from_index")
            and not self.dds.mipmap_list[mipmap].retrieved
            and self._probe_chunk_cache_ratio(zoom) < 1.0
            and self._derive_levels_from_mm0(mipmap, native_dds)
        ):
            return True

        # Always require all chunks for native build — if any are missing,
        # fall through to the Python path which handles per-chunk fallbacks.
        min_ratio = 1.0
        
        # ═══════════════════════════════════════════════════════════════════════
        # PHASE 1: Create chunks and collect data from cache
        # ═══════════════════════════════════════════════════════════════════════
        
        # Ensure chunks exist for this zoom level
        chunks = self._create_chunks(zoom).ensure_all()
        
        if not chunks:
            log.debug(f"_try_native_mipmap_build: No chunks for mipmap {mipmap} zoom {zoom}")
            return False
        
        total_chunks = len(chunks)
        jpeg_datas = [None] * total_chunks
        ready_count = 0
        
        # ═══════════════════════════════════════════════════════════════════════
        # PHASE 2: Collect memory-resident chunks (instant)
        # ═══════════════════════════════════════════════════════════════════════
        
        need_cache_read = []
        for i, chunk in enumerate(chunks):
            # TOCTOU safety: capture reference atomically (GIL protects this)
            chunk_data = chunk.data
            if chunk.ready.is_set() and chunk_data:
                jpeg_datas[i] = chunk_data
                ready_count += 1
            else:
                need_cache_read.append(i)
        
        if ready_count == total_chunks:
            log.debug(f"_try_native_mipmap_build: All {total_chunks} chunks from memory")
        
        # ═══════════════════════════════════════════════════════════════════════
        # PHASE 3: Batch cache read for missing chunks (parallel I/O)
        # ═══════════════════════════════════════════════════════════════════════
        
        if need_cache_read and ready_count < total_chunks:
            cache_paths = [chunks[i].cache_path for i in need_cache_read]
            cached_data = _batch_read_cache_files(cache_paths)
            
            if cached_data:
                for i in need_cache_read:
                    chunk = chunks[i]
                    if chunk.cache_path in cached_data:
                        data = cached_data[chunk.cache_path]
                        chunk.set_cached_data(data)
                        jpeg_datas[i] = data
                        ready_count += 1
                        bump('chunk_hit')
                
                log.debug(f"_try_native_mipmap_build: Batch cache read - "
                         f"{len(cached_data)}/{len(cache_paths)} hits for mipmap {mipmap}")
            
            # Update need list for potential download phase
            need_cache_read = [i for i in need_cache_read if jpeg_datas[i] is None]
        
        # ═══════════════════════════════════════════════════════════════════════
        # PHASE 4: Download missing chunks (same as aopipeline)
        # ═══════════════════════════════════════════════════════════════════════
        # Trigger downloads for missing chunks and wait for the full budget.
        # This ensures native mipmap path works like aopipeline:
        # trigger -> fetch from network or cache -> threshold check -> build
        
        if ready_count < total_chunks * min_ratio and need_cache_read:
            # Check if we have time budget for downloads
            if time_budget and not time_budget.exhausted:
                # Submit download requests for missing chunks. A live read
                # (whole small levels go here since IN-2) queues them at its
                # band's priority, as get_img does, and raises the ones a
                # prefetch already queued, as the row path does.
                live_build = build_priority == PRIORITY_LIVE
                band = getattr(self, "_read_band", None) if live_build else None
                use_band = band is not None and streaming_options.flag("band_priorities")
                promote = getattr(chunk_getter, "promote", None) if live_build else None
                missing_chunks_indices = []
                for i in need_cache_read:
                    chunk = chunks[i]
                    if jpeg_datas[i] is None and self._is_live:
                        _revive_for_request(chunk)
                    if jpeg_datas[i] is None and not chunk.ready.is_set():
                        want = 0  # High priority
                        if use_band:
                            try:
                                want = wait_bands.chunk_priority(
                                    band, mipmap
                                ) + _calculate_spatial_priority(
                                    chunk.row, chunk.col, chunk.zoom, 0
                                ) / 20.0
                            except Exception:
                                want = 0
                        # Submit for download if not already in queue
                        if not getattr(chunk, 'in_queue', False) and not getattr(chunk, 'in_flight', False):
                            chunk.priority = want
                            if live_build:
                                chunk.prefetch = False
                            chunk_getter.submit(chunk)
                        elif promote is not None:
                            # Queued ahead of need: this read waits for it now.
                            try:
                                promote(chunk, want)
                            except Exception:
                                pass
                        missing_chunks_indices.append(i)
                
                if missing_chunks_indices:
                    # Wait for downloads capped at maxwait (per-chunk timeout).
                    # Previously used time_budget.remaining (up to 180s), which
                    # caused the native path to spin for minutes when a single
                    # chunk was unreachable, then fall through to get_img() for
                    # another 180s — total 360s stall.
                    wait_time = self._row_wait_seconds(
                        mipmap,
                        time_budget,
                        self.get_maxwait() if maxwait is None else maxwait,
                    )
                    if wait_time > 0:
                        # Leave as soon as every outstanding chunk has settled,
                        # with data or without: a chunk the provider has no
                        # imagery for, or whose download failed for good, will
                        # not change by waiting. The threshold check below
                        # then sends the build to the fallback path.
                        all_settled = _wait_settled_or_stall(
                            [chunks[i] for i in missing_chunks_indices],
                            time.monotonic() + wait_time,
                        )
                        if all_settled and any(
                            not chunks[i].data for i in missing_chunks_indices
                        ):
                            bump('read_wait_ended_all_settled')

                        # Collect newly downloaded chunks
                        for i in missing_chunks_indices:
                            chunk = chunks[i]
                            if jpeg_datas[i] is None and chunk.ready.is_set():
                                chunk_data = chunk.data
                                if chunk_data:
                                    jpeg_datas[i] = chunk_data
                                    ready_count += 1
        
        # ═══════════════════════════════════════════════════════════════════════
        # THRESHOLD CHECK
        # ═══════════════════════════════════════════════════════════════════════
        
        if ready_count < total_chunks * min_ratio:
            log.debug(f"_try_native_mipmap_build: Only {ready_count}/{total_chunks} chunks ready "
                     f"for mipmap {mipmap} ({ready_count/total_chunks*100:.0f}%), "
                     f"threshold {min_ratio*100:.0f}%, falling back to Python")
            bump('native_mipmap_threshold_miss')
            return False
        
        # ═══════════════════════════════════════════════════════════════════════
        # BUILD MIPMAPS WITH NATIVE CHUNKS (QUALITY OPTIMIZED)
        # ═══════════════════════════════════════════════════════════════════════
        # QUALITY OPTIMIZATION: Build each mipmap from its native zoom level:
        #   - Mipmap N: ZL(max_zoom - N) chunks
        #   - Mipmap N+1: ZL(max_zoom - N - 1) chunks
        #   - etc.
        # This uses map provider's properly-filtered lower zoom tiles instead
        # of deriving them via reduce_half, which produces better quality.
        #
        # FALLBACK: If native chunks unavailable, reduce_half is used in C code.
        
        try:
            native_build_start = time.monotonic()

            # Get compression format and missing color
            dxt_format = CFG.pydds.format.upper()
            missing_color = (
                CFG.autoortho.missing_color[0],
                CFG.autoortho.missing_color[1],
                CFG.autoortho.missing_color[2],
            )
            
            # Calculate max mipmaps to generate (from current to smallest_mm)
            # smallest_mm is the 4×4 mipmap level
            max_mipmaps = self.dds.smallest_mm - mipmap + 1
            
            # Try to use build_all_mipmaps_native if available (best quality)
            # This builds each mipmap from its native zoom level chunks
            if hasattr(native_dds, 'build_all_mipmaps_native'):
                # Collect JPEG data for ALL mipmap levels from current to smallest.
                # CRITICAL: _collect_chunks_for_zoom does NOT trigger downloads,
                # so lower zoom levels may have mostly-None data if chunks haven't
                # been fetched yet. Passing that incomplete data to the native
                # builder would "poison" those mipmaps with missing_color AND mark
                # them retrieved=True, preventing later proper builds.
                # Fix: once a zoom level falls below the availability threshold,
                # pass empty arrays for it and all subsequent levels so the native
                # builder derives them via reduce_half from the last good level.
                jpeg_datas_per_zoom = []
                chain_truncated = False
                for mm in range(mipmap, self.dds.smallest_mm + 1):
                    mm_zoom = self.max_zoom - mm
                    if mm_zoom < self.min_zoom:
                        jpeg_datas_per_zoom.append([])
                        continue
                    
                    if mm == mipmap:
                        jpeg_datas_per_zoom.append(jpeg_datas)
                    elif chain_truncated:
                        jpeg_datas_per_zoom.append([])
                    else:
                        mm_jpeg_datas = self._collect_chunks_for_zoom(mm_zoom)
                        available = sum(1 for d in mm_jpeg_datas if d is not None) if mm_jpeg_datas else 0
                        total = len(mm_jpeg_datas) if mm_jpeg_datas else 0
                        if total > 0 and (available / total) >= min_ratio:
                            jpeg_datas_per_zoom.append(mm_jpeg_datas)
                        else:
                            log.debug(f"_try_native_mipmap_build: ZL{mm_zoom} has "
                                     f"{available}/{total} chunks "
                                     f"({(available/total*100) if total else 0:.0f}% vs "
                                     f"{min_ratio*100:.0f}% threshold), "
                                     f"truncating chain at mm{mm}")
                            jpeg_datas_per_zoom.append([])
                            chain_truncated = True
                
                build_fn = native_dds.build_all_mipmaps_native
                build_args = (jpeg_datas_per_zoom,)
                build_kwargs = {'format': dxt_format, 'missing_color': missing_color}
            elif hasattr(native_dds, 'build_mipmap_chain'):
                build_fn = native_dds.build_mipmap_chain
                build_args = (jpeg_datas,)
                build_kwargs = {'format': dxt_format, 'missing_color': missing_color,
                                'max_mipmaps': max_mipmaps}
            else:
                build_fn = native_dds.build_single_mipmap
                build_args = (jpeg_datas,)
                build_kwargs = {'format': dxt_format, 'missing_color': missing_color}

            lease_sources = [
                data
                for zoom_datas in jpeg_datas_per_zoom
                for data in zoom_datas
                if data
            ] if "jpeg_datas_per_zoom" in locals() else jpeg_datas
            mm0_generation = None
            if mipmap == 0:
                mm0_generation = self._mm0_rows.next_generation()
                self._mm0_rows.mark_building(range(self.chunks_per_col))
            with self._source_lease(lease_sources):
                with _native_build_context(
                    priority=build_priority,
                    cap=_threads_for_work(thread_cap, total_chunks),
                ) as threads:
                    result = build_fn(
                        *build_args,
                        max_threads=threads,
                        **build_kwargs,
                    )
            
            if not result.success:
                log.debug(f"_try_native_mipmap_build: Build failed for mipmap {mipmap}: {result.error}")
                return False
            
            if not result.data or len(result.data) < 16:
                log.debug(f"_try_native_mipmap_build: Build produced too few bytes for mipmap {mipmap}")
                return False
            # Guard against DDS being cleared during build
            if self.dds is None:
                log.debug(f"_try_native_mipmap_build: DDS cleared during build for {self.id}")
                return False
            
            def install_native(_committed=None):
                self.ready.clear()
                try:
                    if hasattr(result, 'mipmap_count') and result.mipmap_count > 0:
                        for i in range(result.mipmap_count):
                            target_mipmap = mipmap + i
                            if target_mipmap < len(self.dds.mipmap_list):
                                mip_data = result.get_mipmap_data(i)
                                if mip_data:
                                    self.dds.replace_mipmap_dense(
                                        target_mipmap,
                                        mip_data,
                                    )

                        smallest_mm = self.dds.smallest_mm
                        if mipmap + result.mipmap_count - 1 >= smallest_mm:
                            smallest_data = result.get_mipmap_data(result.mipmap_count - 1)
                            if smallest_data:
                                for mm in self.dds.mipmap_list[smallest_mm + 1:]:
                                    self.dds.replace_mipmap_dense(
                                        mm.idx,
                                        smallest_data,
                                    )

                        log.debug(f"_try_native_mipmap_build: Built {result.mipmap_count} mipmaps "
                                 f"({mipmap} to {mipmap + result.mipmap_count - 1})")
                    else:
                        self.dds.replace_mipmap_dense(mipmap, result.data)
                finally:
                    self.ready.set()

            level_count = (
                result.mipmap_count
                if getattr(result, "mipmap_count", 0)
                else 1
            )
            own_chunks = (
                jpeg_datas_per_zoom
                if "jpeg_datas_per_zoom" in locals()
                else [jpeg_datas]
            )
            green_levels = set()
            inherited_green = False
            for i in range(level_count):
                level = mipmap + i
                datas = own_chunks[i] if i < len(own_chunks) else []
                if datas:
                    level_data = (
                        result.get_mipmap_data(i)
                        if getattr(result, "mipmap_count", 0)
                        else result.data
                    )
                    level_width = self.chunks_per_row >> level
                    level_green = any(data is None for data in datas) or bool(
                        level_width > 0
                        and level_data
                        and self._confirm_corrupt_chunks(
                            painted_missing_chunks(
                                level_data,
                                level_width,
                                max(1, self.chunks_per_col >> level),
                                self.dds.blocksize,
                                missing_color,
                                [
                                    index
                                    for index, data in enumerate(datas)
                                    if data is not None
                                ],
                            ),
                            lambda index: datas[index],
                        )
                    )
                else:
                    # Downscaled from the level above.
                    level_green = inherited_green
                inherited_green = level_green
                if level_green:
                    green_levels.add(level)
            installed_levels = list(range(mipmap, mipmap + level_count))
            if mipmap + level_count - 1 >= self.dds.smallest_mm:
                installed_levels.extend(
                    mm.idx for mm in self.dds.mipmap_list[self.dds.smallest_mm + 1:]
                )
                if (mipmap + level_count - 1) in green_levels:
                    green_levels.update(installed_levels[level_count:])

            if mipmap == 0:
                mm0_data = (
                    result.get_mipmap_data(0)
                    if hasattr(result, "mipmap_count")
                    and result.mipmap_count > 0
                    else result.data
                )
                mm0_sources = bytearray(
                    int(
                        MipmapSource.TARGET_PROVIDER
                        if data is not None
                        else MipmapSource.MISSING_COLOR
                    )
                    for data in jpeg_datas
                )
                self._mark_painted_chunks_missing(
                    None,
                    lambda: mm0_data,
                    mm0_sources,
                    missing_color,
                )
                row_results = self._make_mm0_row_results(
                    mm0_data,
                    bytes(mm0_sources),
                    generation=mm0_generation,
                )
                if not self._commit_mm0_rows(row_results, install_native):
                    return False
            else:
                with self._dds_write_lock:
                    install_native()
            self._note_mipmaps_built(installed_levels, green_levels)
            
            # Record timing stats
            total_time = time.monotonic() - build_start
            native_time = time.monotonic() - native_build_start
            record_stage(
                "dds.native_compute",
                native_time * 1000.0,
                tile_id=self.id,
                details={
                    "path": "mipmap",
                    "mipmap": mipmap,
                    "threads": threads,
                },
            )
            
            mm_stats.set(mipmap, total_time)
            tile_creation_stats.set(mipmap, total_time)
            
            if log.isEnabledFor(logging.DEBUG):
                mipmaps_built = getattr(result, 'mipmap_count', 1)
                active, total_threads = _native_thread_load()
                log.debug(f"_try_native_mipmap_build: SUCCESS mipmap {mipmap} - "
                         f"{len(result.data)} bytes ({mipmaps_built} mipmaps) in {total_time*1000:.0f}ms "
                         f"(native: {native_time*1000:.0f}ms, {ready_count}/{total_chunks} chunks, "
                         f"{threads} threads, {active} concurrent, "
                         f"{total_threads}/{CURRENT_CPU_COUNT} threads in flight)")
            
            self._maybe_persist_complete_dds()
            return True
            
        except Exception as e:
            log.debug(f"_try_native_mipmap_build: Exception for mipmap {mipmap}: {e}")
            bump('native_mipmap_exception')
            return False

    def _collect_chunks_for_zoom(self, zoom: int) -> list:
        """
        Collect JPEG data for all chunks at a given zoom level.
        
        This is a fast collection method that:
        1. Checks if chunks are already in memory
        2. Falls back to disk cache for missing chunks
        3. Does NOT trigger downloads (for speed)
        
        Used by build_all_mipmaps_native to collect chunks at multiple zoom levels.
        
        Args:
            zoom: Zoom level to collect chunks for
            
        Returns:
            List of JPEG bytes (None for missing chunks)
        """
        # Ensure chunks exist for this zoom level
        chunks = self._create_chunks(zoom).ensure_all()
        
        if not chunks:
            return []
        
        total_chunks = len(chunks)
        jpeg_datas = [None] * total_chunks
        need_cache_read = []
        
        # Phase 1: Collect memory-resident chunks (instant)
        for i, chunk in enumerate(chunks):
            chunk_data = chunk.data
            if chunk.ready.is_set() and chunk_data:
                jpeg_datas[i] = chunk_data
            else:
                need_cache_read.append(i)
        
        # Phase 2: Batch cache read for missing chunks
        if need_cache_read:
            cache_paths = [chunks[i].cache_path for i in need_cache_read]
            cached_data = _batch_read_cache_files(cache_paths)
            
            if cached_data:
                for i in need_cache_read:
                    chunk = chunks[i]
                    if chunk.cache_path in cached_data:
                        data = cached_data[chunk.cache_path]
                        chunk.set_cached_data(data)
                        jpeg_datas[i] = data
        
        return jpeg_datas

    def _collect_row_chunk_jpegs(
        self,
        zoom: int,
        startrow: int,
        endrow: int,
        time_budget=None,
        deadline=None,
        priority=PRIORITY_LIVE,
        timer=None,
    ):
        """
        Collect JPEG data for specific chunk rows.

        Unlike _collect_chunk_jpegs() which collects all chunks for a zoom level,
        this method collects only the chunks for specific rows, used for partial
        mipmap builds (e.g., building only 1-2 rows of mipmap 0).

        Args:
            zoom: Chunk zoom level
            startrow: First row index (0-based, inclusive)
            endrow: Last row index (inclusive)
            time_budget: Optional TimeBudget for download waiting
            timer: Optional _RowBuildTimer for the store, queue and wait stages

        Returns:
            Tuple of (jpeg_datas, chunks_width, chunks_height):
            - jpeg_datas: List of JPEG bytes in row-major order (None for missing)
            - chunks_width: Number of chunks horizontally
            - chunks_height: Number of rows (endrow - startrow + 1)
        
        Thread Safety:
            - chunk.ready.wait() is thread-safe
            - chunk.data access uses GIL-protected reference copy
        """
        grid = self._get_chunk_grid(zoom)
        chunks_width = grid.width
        chunks_height = endrow - startrow + 1

        if startrow < 0 or endrow >= grid.height or startrow > endrow:
            log.debug(f"_collect_row_chunk_jpegs: Invalid row range {startrow}-{endrow} "
                     f"for {grid.height} rows")
            return [], 0, 0

        mark = time.perf_counter()
        row_chunks = grid.ensure_rows(startrow, endrow)
        if timer is not None:
            now = time.perf_counter()
            timer.add("store", now - mark)
            mark = now
        # Submit downloads for any chunks not ready
        pending = False
        promote = getattr(chunk_getter, "promote", None)
        for chunk in row_chunks:
            if priority == PRIORITY_LIVE:
                _revive_for_request(chunk)
            if not chunk.ready.is_set():
                pending = True
                if not getattr(chunk, 'in_queue', False) and not getattr(chunk, 'in_flight', False):
                    chunk.priority = priority
                    chunk.prefetch = priority != PRIORITY_LIVE
                    chunk_getter.submit(chunk)
                elif promote is not None:
                    # Queued ahead of need (read-ahead, prefetch): this read
                    # waits for it now.
                    promote(chunk, priority)
        if pending and priority == PRIORITY_LIVE and zoom == self.max_zoom:
            # The row may miss its deadline: fetch the cheap fallback zoom
            # now so it is cached by then.
            self._warm_fallback_mipmap_chunks()
        if priority == PRIORITY_LIVE:
            self._read_ahead_level(grid, endrow)

        if deadline is None:
            deadline = self._row_deadline(
                0,
                time_budget,
                min(2.0, self.get_maxwait()),
            )
        if timer is not None:
            now = time.perf_counter()
            timer.add("queue", now - mark)
            mark = now
        if not _wait_rows_or_stall(grid, row_chunks, deadline):
            bump("row_batch_deadline_expired")
        if timer is not None:
            timer.add("wait", time.perf_counter() - mark)

        jpeg_datas = [
            chunk.data if chunk.ready.is_set() and chunk.data else None
            for chunk in row_chunks
        ]
        return jpeg_datas, chunks_width, chunks_height

    def _read_ahead_level(self, grid, endrow):
        """Queue the rest of a level X-Plane started reading, behind its rows.

        X-Plane reads from the start of the level it wants to the end of the
        file (read_pattern.py), so every later row will be asked for within
        moments. Fetching them only as each read arrives left a texture's
        rows downloading one at a time: 32 round trips for the mipmap 0 of an
        8192 px texture. Queued once per level at PRIORITY_READ_AHEAD: behind
        every read X-Plane is waiting on, so a near texture's 1,000 chunks never
        hold up the far textures' few. A read that reaches a row promotes its
        chunks (ChunkGetter.promote).
        """
        if endrow + 1 >= grid.height:
            return
        with self._lock:
            if grid.zoom in self._read_ahead_zooms:
                return
            self._read_ahead_zooms.add(grid.zoom)
        self._queue_level_rows(grid, endrow + 1)

    def _queue_level_rows(self, grid, first_row, priority=PRIORITY_READ_AHEAD):
        """Queue the images of ``grid``'s rows from ``first_row`` on that are
        not here or on their way (see ``_read_ahead_level``). Making the
        rows reads the ones the image store holds."""
        queued = 0
        for chunk in grid.ensure_rows(first_row, grid.height - 1):
            if chunk.ready.is_set() or chunk.permanent_failure:
                continue
            if getattr(chunk, "in_queue", False) or getattr(chunk, "in_flight", False):
                continue
            chunk.priority = priority
            chunk.prefetch = False
            chunk.fetch_purpose = "read_ahead"
            if chunk_getter.submit(chunk):
                queued += 1
        if queued:
            bump("level_read_ahead_chunks", queued)
        return queued

    def _resolve_partial_sources(
        self,
        jpeg_datas,
        startrow,
        chunks_width,
        zoom,
        deadline,
        time_budget=None,
    ):
        """Resolve missing row slots into target-sized prepared RGBA sources.

        Local fallbacks (memory, disk, lower mipmaps) run first. With
        ``fallback_level=full`` the parents one zoom down of whatever is
        still missing are then downloaded at live priority, bounded by
        ``_partial_network_fallback_seconds``, and resolved again.
        """
        sources = list(jpeg_datas)
        fallback_indices = []
        missing_indices = []
        provenance = {}
        fallback_level = self.get_fallback_level()
        grid = self._get_chunk_grid(zoom)
        row_chunks = grid.ensure_range(
            startrow * chunks_width,
            startrow * chunks_width + len(jpeg_datas),
        )
        try:
            from autoortho.aopipeline.fallback_resolver import (
                TimeBudget as FBTimeBudget,
            )
        except ImportError:
            try:
                from aopipeline.fallback_resolver import (
                    TimeBudget as FBTimeBudget,
                )
            except ImportError:
                FBTimeBudget = None

        def resolve(local_indices, seconds, source_name=None):
            """Fill slots from local sources; return the ones still empty."""
            resolver = self._new_fallback_resolver(fallback_level)
            if resolver is None or FBTimeBudget is None:
                return list(local_indices)
            budget = FBTimeBudget(seconds)
            unresolved = []
            try:
                for local_index in local_indices:
                    chunk = row_chunks[local_index]
                    resolved = None
                    # No budget gate per slot: once the budget is spent the
                    # resolver still checks the closest lower zoom, whose
                    # parent is usually decoded already for a neighbour.
                    try:
                        resolved = resolver.resolve_with_source(
                            chunk.col,
                            chunk.row,
                            zoom,
                            target_mipmap=0,
                            time_budget=budget,
                        )
                    except Exception:
                        resolved = None
                    if resolved is None or not resolved[0]:
                        unresolved.append(local_index)
                        continue
                    rgba, name = resolved
                    sources[local_index] = {
                        "pixels": rgba,
                        "mode": "RGBA",
                        "width": 256,
                        "height": 256,
                    }
                    global_index = startrow * chunks_width + local_index
                    fallback_indices.append(global_index)
                    provenance[global_index] = self._provenance_from_name(
                        source_name or name
                    )
            finally:
                resolver.close()
            return unresolved

        pending = [i for i, source in enumerate(sources) if source is None]
        if pending and fallback_level <= 0 and self._no_imagery_fallback_level() > 0:
            # strict_target: chunks with no imagery still get a lower zoom
            # (the resolver gives them _no_imagery_fallback_level).
            no_imagery = [
                i for i in pending if self._chunk_is_no_imagery(row_chunks[i])
            ]
            if no_imagery:
                unresolved = set(resolve(
                    no_imagery,
                    max(deadline - time.monotonic(), _partial_fallback_resolve_seconds()),
                ))
                resolved_now = set(no_imagery) - unresolved
                pending = [i for i in pending if i not in resolved_now]
        if pending and fallback_level > 0:
            # The wait for target chunks has normally spent the row deadline
            # by now. Local lookups get their own short allowance.
            pending = resolve(
                pending,
                max(
                    deadline - time.monotonic(),
                    _partial_fallback_resolve_seconds(),
                ),
            )
            if (
                pending
                and fallback_level >= 2
                and self._network_fallback_allowed(time_budget)
                and self._fetch_fallback_parents(
                    [row_chunks[i] for i in pending], zoom
                )
            ):
                bump("partial_network_fallback_rows")
                pending = resolve(
                    pending,
                    _partial_fallback_resolve_seconds(),
                    source_name="cascade_network_fallback",
                )
        if fallback_indices:
            bump("partial_lower_zl_fallback_chunks", len(fallback_indices))
        for local_index in pending:
            missing_indices.append(startrow * chunks_width + local_index)
        if missing_indices:
            bump("partial_missing_color_chunks", len(missing_indices))
        return sources, fallback_indices, missing_indices, provenance

    def _network_fallback_allowed(self, time_budget):
        if time_budget is None or not time_budget.exhausted:
            return True
        return self.get_fallback_extends_budget()

    def _fetch_fallback_parents(self, chunks, zoom):
        """Download the parents one zoom down of ``chunks`` at live priority
        and wait (bounded) for them. Returns True if any parent arrived."""
        parent_zoom = zoom - 1
        if parent_zoom < 1 or chunk_getter is None:
            return False
        parent_grid = self._get_chunk_grid(parent_zoom)
        parents = {}
        for chunk in chunks:
            parent = parent_grid.peek(chunk.col >> 1, chunk.row >> 1)
            if parent is None:
                local_col = (chunk.col >> 1) - parent_grid.col
                local_row = (chunk.row >> 1) - parent_grid.row
                if not (
                    0 <= local_col < parent_grid.width
                    and 0 <= local_row < parent_grid.height
                ):
                    continue
                parent = parent_grid.get(
                    local_row * parent_grid.width + local_col
                )
            parents[id(parent)] = parent
        if not parents:
            return False
        for parent in parents.values():
            _revive_for_request(parent)
            if (
                not parent.ready.is_set()
                and not parent.in_queue
                and not parent.in_flight
            ):
                parent.priority = PRIORITY_LIVE
                parent.prefetch = False
                chunk_getter.submit(parent)
        parent_grid.wait_for(
            list(parents.values()),
            time.monotonic() + _partial_network_fallback_seconds(),
        )
        return any(
            parent.ready.is_set() and parent.data
            for parent in parents.values()
        )

    @profiled_stage("dds.native_partial_build")
    def _try_native_partial_mipmap_build(
        self,
        mipmap: int,
        startrow: int,
        endrow: int,
        bytes_per_chunk_row: int,
        time_budget=None,
        priority=PRIORITY_LIVE,
        *,
        wait=True,
        lane=None,
        info=None,
        urgent=None,
    ) -> bool:
        """
        Try to build specific mipmap rows using native aopipeline.

        This provides significant speedup for partial reads (header reads that
        extend into mipmap data). Instead of building via Python PIL + DXT
        compression (~46ms), uses native JPEG decode + ISPC compression (~3-5ms).

        Use case: When X-Plane reads offset=0 length=65536, it extends past the
        128-byte header into mipmap 0 data. Rather than building the full 2048×2048
        mipmap (64 chunks), we build only the rows actually needed (8 chunks for
        1 row), achieving 10-20x speedup.

        Args:
            mipmap: Mipmap level to build (currently only 0 supported)
            startrow: First chunk row to build (0-based)
            endrow: Last chunk row to build (inclusive)
            bytes_per_chunk_row: Bytes per chunk-row in compressed DXT format
            time_budget: Optional TimeBudget for chunk collection
            wait: False: neither wait for another build of these rows nor
                for their images (the row scheduler builds rows whose images
                are here; a row a read is building is the read's)
            lane: The lane of the stage timers (_RowBuildTimer); by default
                ``live`` at PRIORITY_LIVE, else ``background``
            info: A dict given ``action`` (begin_partial's) and ``outcome``
            urgent: An Event set when a read waits for this build: from
                then on it waits for a build slot as a live one

        Returns:
            True if native build succeeded and data written to DDS buffer
            False if should fall back to Python path

        Thread Safety:
            - Uses _collect_row_chunk_jpegs() which is thread-safe
            - DDS buffer write protected by caller's lock
        """
        # Only implemented for mipmap 0 (biggest benefit)
        if mipmap != 0:
            return False

        # Check native library availability
        native_dds = _get_native_dds()
        if native_dds is None:
            return False

        # Check for build_partial_mipmap function
        if not hasattr(native_dds, 'build_partial_mipmap'):
            return False

        # Calculate zoom for this mipmap
        zoom = self.max_zoom - mipmap
        timer = _RowBuildTimer(_row_build_lane(priority, lane))
        if info is None:
            info = {}

        if wait:
            deadline = self._row_deadline(
                mipmap,
                time_budget,
                self.get_maxwait(),
            )
        else:
            deadline = time.monotonic()
        coordinator = self._get_mipmap_build_coordinator(mipmap)
        mark = time.perf_counter()
        action, revision = coordinator.begin_partial(
            startrow,
            endrow,
            deadline,
        )
        timer.add("join", time.perf_counter() - mark)
        info["action"] = action
        if action == "covered":
            info["outcome"] = "covered"
            timer.publish("covered")
            return True
        if action != "build":
            if action == "timeout" and wait:
                bump("partial_build_join_timeout")
            info["outcome"] = action
            timer.publish(action)
            return False

        build_succeeded = False
        outcome = "failed"
        try:
            jpeg_datas, chunks_width, chunks_height = self._collect_row_chunk_jpegs(
                zoom,
                startrow,
                endrow,
                time_budget,
                deadline=deadline,
                priority=priority,
                timer=timer,
            )

            chunk_count = chunks_width * chunks_height
            if chunk_count == 0:
                log.debug(f"_try_native_partial_mipmap_build: No chunks for rows {startrow}-{endrow}")
                return False

        # Check threshold - need ALL chunks for native partial build
            valid_count = sum(1 for d in jpeg_datas if d is not None)
            allow_incomplete = _get_bool_config(
                CFG.autoortho,
                "native_partial_allow_incomplete",
                True,
            )

            if valid_count < chunk_count and not allow_incomplete:
                log.debug(f"_try_native_partial_mipmap_build: threshold not met "
                         f"({valid_count}/{chunk_count} = {valid_count/chunk_count*100:.0f}%, "
                         f"need 100%)")
                bump('native_partial_mipmap_threshold_miss')
                bump("native_partial_strict_build")
                return False
            if valid_count < chunk_count and priority != PRIORITY_LIVE:
                # Speculative builds commit exact rows only. A degraded row
                # would be marked covered and later served to X-Plane without
                # the live read ever waiting for the real chunks.
                bump("native_partial_speculative_incomplete_skip")
                outcome = "incomplete"
                return False
            partial_sources = jpeg_datas
            fallback_indices = []
            missing_indices = []
            fallback_provenance = {}
            if valid_count < chunk_count:
                bump("native_partial_incomplete_build")
                mark = time.perf_counter()
                (
                    partial_sources,
                    fallback_indices,
                    missing_indices,
                    fallback_provenance,
                ) = self._resolve_partial_sources(
                    jpeg_datas,
                    startrow,
                    chunks_width,
                    zoom,
                    deadline,
                    time_budget,
                )
                timer.add("resolve", time.perf_counter() - mark)
            else:
                bump("native_partial_strict_build")
        
            dxt_format = CFG.pydds.format.upper()
            missing_color = (
                CFG.autoortho.missing_color[0],
                CFG.autoortho.missing_color[1],
                CFG.autoortho.missing_color[2],
            )

            build_start = time.monotonic()
            generation = self._mm0_rows.next_generation()
            self._mm0_rows.mark_building(
                range(startrow, endrow + 1),
                prefetch=priority != PRIORITY_LIVE,
            )

            def manifest_for(target_jpegs, provenance):
                manifest = bytearray(
                    [int(MipmapSource.MISSING_COLOR)] * chunk_count
                )
                for index, jpeg_data in enumerate(target_jpegs):
                    if jpeg_data is not None:
                        manifest[index] = int(MipmapSource.TARGET_PROVIDER)
                for global_index, source in provenance.items():
                    manifest[global_index - startrow * chunks_width] = int(
                        source
                    )
                return manifest

            bounded = _partial_build_threads_supported(native_dds)
            # Libraries without the bounded entry point run the OpenMP
            # default team, so they must reserve the whole budget.
            reserve = (
                _partial_build_threads(chunks_width * chunks_height)
                if bounded else _native_cpu_budget()
            )

            def native_build(sources):
                # slot: the lease and the wait for threads; native: the call;
                # settle: giving the threads back (_settle_native_team).
                marks = [time.perf_counter()]
                try:
                    with self._source_lease(
                        source
                        for source in sources
                        if isinstance(source, (bytes, bytearray))
                    ), _native_build_context(
                        threads=reserve, priority=priority, urgent=urgent
                    ) as threads:
                        marks.append(time.perf_counter())
                        timer.add("slot", marks[1] - marks[0])
                        extra = {"max_threads": threads} if bounded else {}
                        try:
                            if (
                                allow_incomplete
                                and hasattr(native_dds, "build_partial_mipmap_v2")
                            ):
                                return native_dds.build_partial_mipmap_v2(
                                    sources=sources,
                                    chunks_width=chunks_width,
                                    chunks_height=chunks_height,
                                    format=dxt_format,
                                    missing_color=missing_color,
                                    **extra,
                                )
                            return native_dds.build_partial_mipmap(
                                jpeg_datas=[
                                    source
                                    if isinstance(source, (bytes, bytearray))
                                    else None
                                    for source in sources
                                ],
                                chunks_width=chunks_width,
                                chunks_height=chunks_height,
                                format=dxt_format,
                                missing_color=missing_color,
                                **extra,
                            )
                        finally:
                            marks.append(time.perf_counter())
                            timer.add("native", marks[2] - marks[1])
                finally:
                    if len(marks) == 3:
                        timer.add("settle", time.perf_counter() - marks[2])

            expected_length = (
                (endrow - startrow + 1) * bytes_per_chunk_row
            )

            def build_ok(result):
                if not result.success:
                    log.debug(f"_try_native_partial_mipmap_build: Build failed: {result.error}")
                    return False
                if not result.data or len(result.data) != expected_length:
                    log.debug(
                        "_try_native_partial_mipmap_build: length mismatch "
                        "%d != %d",
                        len(result.data) if result.data else 0,
                        expected_length,
                    )
                    return False
                return True

            def current_dds():
                # The tile can be closed while the native build runs.
                dds = self.dds
                if dds is None or len(dds.mipmap_list) == 0:
                    log.debug("_try_native_partial_mipmap_build: DDS cleared during build")
                    bump("native_partial_dds_cleared")
                    return None
                return dds

            source_manifest = manifest_for(jpeg_datas, fallback_provenance)
            result = native_build(partial_sources)
            if not build_ok(result):
                return False
            dds = current_dds()
            if dds is None:
                outcome = "closed"
                return False

            # The native decoder paints a JPEG it cannot decode with missing
            # color without saying which one. Treat those as missing: drop
            # the corrupt download and rebuild once with fallbacks there.
            mark = time.perf_counter()
            corrupt = painted_missing_chunks(
                result.data,
                chunks_width,
                chunks_height,
                dds.blocksize,
                missing_color,
                [
                    index
                    for index, source in enumerate(source_manifest)
                    if source == int(MipmapSource.TARGET_PROVIDER)
                ],
            )
            corrupt = self._confirm_corrupt_chunks(
                corrupt, lambda index: jpeg_datas[index]
            )
            timer.add("check", time.perf_counter() - mark)
            if corrupt:
                bump("native_partial_corrupt_jpeg_chunks", len(corrupt))
                self._discard_corrupt_chunks(
                    zoom, startrow * chunks_width, corrupt
                )
                if priority != PRIORITY_LIVE or not (
                    allow_incomplete
                    and hasattr(native_dds, "build_partial_mipmap_v2")
                ):
                    # Speculative builds commit exact rows only, and the
                    # strict ABI cannot take fallback pixels: leave the row
                    # for a live read to build.
                    outcome = "corrupt"
                    return False
                retry_jpegs = list(jpeg_datas)
                for index in corrupt:
                    retry_jpegs[index] = None
                (
                    partial_sources,
                    fallback_indices,
                    missing_indices,
                    fallback_provenance,
                ) = self._resolve_partial_sources(
                    retry_jpegs,
                    startrow,
                    chunks_width,
                    zoom,
                    deadline,
                    time_budget,
                )
                source_manifest = manifest_for(
                    retry_jpegs, fallback_provenance
                )
                result = native_build(partial_sources)
                if not build_ok(result):
                    return False

            mark = time.perf_counter()
            row_results = self._make_mm0_row_results(
                result.data,
                source_manifest,
                start_row=startrow,
                generation=generation,
            )

            dds = current_dds()
            if dds is None:
                outcome = "closed"
                return False

            if not coordinator.can_commit_partial(revision):
                outcome = "stale"
                return True

            def install_rows(committed):
                self.ready.clear()
                try:
                    mm = dds.mipmap_list[mipmap]
                    sparse = dds.ensure_sparse_mipmap(
                        mipmap,
                        bytes_per_chunk_row,
                        coordinator.total_rows,
                    )
                    for row_result in committed:
                        dds.write_mipmap_at(
                            mipmap,
                            row_result.manifest.row_index
                            * bytes_per_chunk_row,
                            row_result.data,
                        )
                    allocated = sparse.allocated_bytes()
                    bump("sparse_dds_allocated_bytes", sum(len(row.data) for row in committed))
                    bump(
                        "sparse_dds_avoided_dense_bytes",
                        max(0, mm.length - allocated),
                    )
                    profile_gauge("dds.sparse_allocated_bytes", allocated)
                finally:
                    self.ready.set()

            committed = self._commit_mm0_rows(
                row_results, install_rows, preserve_served=True
            )
            timer.add("commit", time.perf_counter() - mark)
            if not committed:
                outcome = "served"
                return True

            build_succeeded = True
            outcome = "built"
            build_time = time.monotonic() - build_start
            if TRACE_READS:
                log.debug(
                    "_try_native_partial_mipmap_build: SUCCESS rows %d-%d "
                    "(%d bytes at offset %d, %.1fms native, %.1fms total)",
                    startrow,
                    endrow,
                    result.bytes_written,
                    startrow * bytes_per_chunk_row,
                    result.elapsed_ms,
                    build_time * 1000,
                )
            return True
        except Exception as e:
            log.debug(
                "_try_native_partial_mipmap_build: %s: %s",
                type(e).__name__,
                e,
            )
            bump('native_partial_mipmap_exception')
            if not build_succeeded:
                outcome = "error"
            # Rows already committed to the DDS are valid; reporting failure
            # here would make the caller rebuild them through the slow Python
            # path and skip read-ahead.
            return build_succeeded
        finally:
            mark = time.perf_counter()
            coordinator.finish_partial(
                startrow,
                endrow,
                revision,
                build_succeeded,
            )
            try:
                if build_succeeded and self.dds is not None:
                    with self._dds_write_lock:
                        mm = self.dds.mipmap_list[mipmap]
                        if (
                            mm.buffer is not None
                            and mm.buffer.is_complete()
                            and not mm.retrieved
                            and self._mipmap_rows_all_covered(mipmap)
                        ):
                            dense = mm.buffer.read_at(0, mm.length)
                            self.dds.replace_mipmap_dense(
                                mipmap,
                                dense,
                                complete=True,
                            )
                            bump("sparse_to_dense_promotions")
                    self._maybe_persist_complete_dds()
            finally:
                timer.add("finish", time.perf_counter() - mark)
                info["outcome"] = outcome
                timer.publish(outcome)

    #@profile
    def get_mipmap(self, mipmap=0, time_budget=None):
        """
        Build a specific mipmap level.

        Per-mipmap serialization prevents duplicate builds of the same mipmap.
        IMPORTANT: The lock is NOT held across blocking I/O (chunk downloads).
        Only the DDS buffer write is protected by _dds_write_lock (~10-50ms).

        Args:
            mipmap: Mipmap level to build (0=highest detail, 7=lowest)
            time_budget: TimeBudget for this request (created fresh in read_dds_bytes)
        """
        base = self.base_mipmap
        if mipmap > base:
            # Coarser than the base level: halved from it (_base_level).
            dds = self.dds
            if (
                dds is not None
                and mipmap < len(dds.mipmap_list)
                and dds.mipmap_list[mipmap].retrieved
            ):
                return True
            mipmap = base

        # The base level waits for its chunks under every wait policy, even
        # when this read's own budget is spent (wait_bands.base_wait_seconds).
        time_budget, maxwait = self._with_base_level_wait(mipmap, time_budget)

        wait_seconds = self.get_maxwait() if maxwait is None else maxwait
        if time_budget is not None:
            wait_seconds = max(0.0, time_budget.remaining)
        deadline = time.monotonic() + wait_seconds
        coordinator = self._get_mipmap_build_coordinator(mipmap)
        action, revision = coordinator.begin_full(deadline)
        if action == "complete":
            return True
        if action != "build":
            if action == "timeout":
                bump("mipmap_build_join_timeout")
            return False

        success = False
        try:
            result = self._get_mipmap_inner(mipmap, time_budget, maxwait)
            success = bool(
                result
                and self.dds is not None
                and self.dds.mipmap_list[mipmap].retrieved
            )
            return result
        finally:
            coordinator.finish_full(revision, success)

    @profiled_stage("tile.mipmap_build")
    def _get_mipmap_inner(self, mipmap, time_budget, maxwait=None):
        """Inner mipmap build logic.  No per-mipmap lock is held here.

        ``maxwait`` replaces ``get_maxwait()`` as the longest wait for the
        level's chunks (the base level's floor, see ``get_mipmap``).
        """
        if maxwait is None:
            maxwait = self.get_maxwait()
        # Start timing FULL tile creation (download + compose + compress)
        tile_creation_start = time.monotonic()

        log.debug(f"GET_MIPMAP: {self}")

        # === BUDGET TIMING ===
        # The budget is passed in from read_dds_bytes() - each read() gets its own budget.
        #
        # NOTE: We intentionally do NOT skip get_img/gen_mipmaps when budget is exhausted.
        # Even if the budget is exhausted, we must still:
        # 1. Call get_img() to create an image filled with missing_color
        # 2. Call gen_mipmaps() to compress it into the DDS buffer
        # This ensures X-Plane receives a valid DDS with missing_color tiles instead of
        # black/uninitialized data. Once X-Plane reads a DDS, it's cached and won't refresh.
        # The get_img() method handles budget exhaustion gracefully by skipping chunk downloads
        # but still returning a valid (missing_color filled) image for compression.

        if time_budget and time_budget.exhausted:
            log.debug(f"GET_MIPMAP: Budget exhausted, will build mipmap {mipmap} with missing_color (no new downloads)")

        # ═══════════════════════════════════════════════════════════════════════
        # NATIVE MIPMAP BUILD: Try fast native path for all mipmaps (0-4)
        # ═══════════════════════════════════════════════════════════════════════
        if self._try_native_mipmap_build(mipmap, time_budget, maxwait=maxwait):
            log.debug(f"GET_MIPMAP: Native build succeeded for mipmap {mipmap}")

            try:
                bump_many({f"mm_count:{mipmap}": 1})
            except Exception:
                pass

            self._try_incremental_dds_store(mipmap)
            self._maybe_persist_complete_dds()
            return True
        # ═══════════════════════════════════════════════════════════════════════

        # Python path: get_img runs WITHOUT tile lock held
        log.debug(f"GET_MIPMAP: Next call is get_img which may block!.............")
        composed_missing = []
        composed_standin = []
        composed = self.get_img(
            mipmap,
            maxwait=maxwait,
            time_budget=time_budget,
            with_source_manifest=mipmap == 0,
            missing_out=composed_missing,
            standin_out=composed_standin,
        )
        source_manifest = None
        if isinstance(composed, ComposedImageResult):
            new_im = composed.image
            source_manifest = composed.source_manifest
        else:
            new_im = composed
        if not new_im:
            log.debug("GET_MIPMAP: No updates, so no image generated")
            return True

        compress_start_time = time.monotonic()
        if mipmap == 0:
            generation = self._mm0_rows.next_generation()
            self._mm0_rows.mark_building(range(self.chunks_per_col))
            dxtdata = bytes(
                self.dds.compress(
                    new_im.size[0],
                    new_im.size[1],
                    new_im.data_ptr(),
                )
            )
            row_results = self._make_mm0_row_results(
                dxtdata,
                source_manifest,
                generation=generation,
            )

            def install_python_mm0(_committed):
                self.ready.clear()
                try:
                    self.dds.replace_mipmap_dense(0, dxtdata)
                finally:
                    self.ready.set()

            if not self._commit_mm0_rows(
                row_results,
                install_python_mm0,
            ):
                return False
        else:
            with self._dds_write_lock:
                self.ready.clear()
                try:
                    built_before = [
                        mm.retrieved for mm in self.dds.mipmap_list
                    ]
                    self.dds.gen_mipmaps(new_im, mipmap)
                    written = [
                        mm.idx
                        for mm in self.dds.mipmap_list
                        if mm.retrieved and not built_before[mm.idx]
                    ]
                finally:
                    self.ready.set()
            # Lower levels downscaled from this image share its holes.
            green = bool(composed_missing and composed_missing[-1])
            self._note_mipmaps_built(
                written,
                set(written) if green else set(),
                standin=bool(composed_standin and composed_standin[-1]),
            )

        compress_end_time = time.monotonic()

        # Image cleanup (no lock needed)
        if mipmap not in self.imgs:
            try:
                new_im.close()
            except Exception:
                pass

        # Calculate timing metrics
        compress_time = compress_end_time - compress_start_time
        total_creation_time = compress_end_time - tile_creation_start
        record_stage(
            "dds.python_compress",
            compress_time * 1000.0,
            tile_id=self.id,
            details={"mipmap": mipmap},
        )

        mm_stats.set(mipmap, compress_time)
        tile_creation_stats.set(mipmap, total_creation_time)

        try:
            bump_many({
                f"mm_count:{mipmap}": 1,
            })
        except Exception:
            pass

        # Log tile completion when mipmap 0 is done (full tile delivered to X-Plane)
        if mipmap == 0 and not self._completion_reported:
            self._completion_reported = True
            if self.first_request_time is not None:
                tile_completion_time = time.monotonic() - self.first_request_time
            else:
                tile_completion_time = total_creation_time

            log.debug(f"GET_MIPMAP: Tile {self} COMPLETED in {tile_completion_time:.2f}s "
                     f"(mipmap 0 done, time from first request)")

            _partially_cached = getattr(self, '_dds_populated_mipmaps', None) is not None
            if dynamic_dds_cache is not None and (not self._prepopulated or _partially_cached):
                try:
                    dds_bytes = self.dds.read_at(0, self.dds.total_size)
                    if dds_bytes and len(dds_bytes) >= 128:
                        self._finalize_build(
                            dds_bytes=dds_bytes,
                            mipmap_zero_manifest=self._mm0_manifest_rows(),
                        )
                except Exception:
                    pass
            else:
                self._finalize_build(
                    mipmap_zero_manifest=self._mm0_manifest_rows(),
                )

        log.debug(f"GET_MIPMAP: Tile {self} mipmap {mipmap} created in {total_creation_time:.2f}s "
                 f"(download+compose: {total_creation_time - compress_time:.2f}s, compress: {compress_time:.2f}s)")

        self._try_incremental_dds_store(mipmap)

        # Chunk cleanup — lock only for dict mutation
        mipmap_zoom = self.max_zoom - mipmap
        chunks_to_close = []
        with self._lock:
            keep_for_healing = (
                mipmap == 0
                and self._dds_needs_healing
            )
            if mipmap_zoom in self.chunks and not keep_for_healing:
                log.debug(f"GET_MIPMAP: Closing chunks for mipmap {mipmap} (zoom {mipmap_zoom}).")
                chunks_to_close = self.chunks.pop(mipmap_zoom)
        if isinstance(chunks_to_close, ChunkGrid):
            chunks_to_close.close()
        else:
            for chunk in chunks_to_close:
                chunk.close()

        log.debug("Results:")
        log.debug(self.dds.mipmap_list)
        return True


    def should_close(self):
        if self.dds.mipmap_list[0].retrieved:
            # Skip bytes_read check for prepopulated tiles - X-Plane may only need small mipmaps
            # even though we populated all mipmaps via aopipeline
            if self._prepopulated:
                return True
            if self.bytes_read < self.dds.mipmap_list[0].length:
                log.warning(f"TILE: {self} retrieved mipmap 0, but only read {self.bytes_read}. Lowest offset: {self.lowest_offset}")
                return False
            else:
                #log.info(f"TILE: {self} retrieved mipmap 0, full read of mipmap! {self.bytes_read}.")
                return True
        else:
            return True


    def close(self):
        log.debug(f"Closing {self}")

        # Check refs first - if still referenced, don't close yet
        if self.refs > 0:
            log.warning(f"TILE: Trying to close, but has refs: {self.refs}")
            return

        # Log mipmap retrieval status (safely check dds first)
        # Skip for prepopulated tiles - X-Plane may only need small mipmaps
        if self.dds is not None and not self._prepopulated:
            try:
                if self.dds.mipmap_list and self.dds.mipmap_list[0].retrieved:
                    if self.bytes_read < self.dds.mipmap_list[0].length:
                        log.warning(f"TILE: {self} retrieved mipmap 0, but only read {self.bytes_read}. Lowest offset: {self.lowest_offset}")
                    else:
                        log.debug(f"TILE: {self} retrieved mipmap 0, full read of mipmap! {self.bytes_read}.")
            except (AttributeError, IndexError):
                pass  # DDS structure incomplete, continue with cleanup

        # ------------------------------------------------------------------
        # Memory-reclamation additions
        # ------------------------------------------------------------------

        # Levels being built ahead stop (their builds under way find the
        # texture closed and drop their rows).
        if getattr(self, "_row_ahead_jobs", None):
            row_ahead_scheduler.cancel_tile(self, "closed")

        # 1) Free any cached AoImage instances (RGBA pixel buffers)
        self._release_composition_images()

        # 2) Release DDS mip-map ByteIO buffers so the underlying bytes
        #    are no longer referenced from Python.
        if self.dds is not None:
            try:
                # Use DDS.close() method for proper cleanup
                self.dds.close()
            except Exception:
                pass
            # Drop the DDS object reference itself
            self.dds = None

        with self._mipmap_builds_guard:
            coordinators = list(self._mipmap_builds.values())
            self._mipmap_builds.clear()
        for coordinator in coordinators:
            coordinator.close()
        self._mm0_rows.close()

        # 3) Close all chunks
        try:
            for chunks in self.chunks.values():
                if isinstance(chunks, ChunkGrid):
                    chunks.close()
                else:
                    for chunk in chunks:
                        try:
                            chunk.close()
                        except Exception:
                            pass
        except Exception:
            pass
        self.chunks = {}
        
        # 4) Close all fallback chunks in the shared pool
        try:
            with self._fallback_pool_lock:
                for chunk in self._fallback_chunk_pool.values():
                    try:
                        chunk.close()
                    except Exception:
                        pass
                self._fallback_chunk_pool.clear()
        except Exception:
            pass
        
        # 5) Free batch-to-streaming JPEG data cache
        # _last_collected_jpegs can hold ~25MB of JPEG bytes per tile.
        # Without clearing, this data stays attached to the tile object
        # and can't be GC'd if any external reference keeps the tile alive
        # (e.g. TileCompletionTracker, BackgroundDDSBuilder queue).
        self._last_collected_jpegs = None
        self._last_collected_ratio = None
        self._last_collected_missing = None

        # 6) Reset state flags for potential tile reuse
        self._lazy_build_attempted = False
        self._fallback_warm_requested = False
        self._green_mipmaps.clear()
        self._standin_mipmaps.clear()
        self._standin_images.clear()
        self._aopipeline_attempted = False
        self._tile_time_budget = None
        self._fallback_time_budget = None
        self.first_request_time = None
        self._completion_reported = False
        self._is_live = False
        self._dds_populated_mipmaps = None
        self._dds_persisted = False
        self._live_transition_event = None
        self._active_streaming_builder = None

        # 7) Mark tile as closed so external holders (e.g.
        # BackgroundDDSBuilder) can skip building from stale data
        self._closed = True


def _release_memory_to_os():
    """
    Force the OS to reclaim physical pages from freed Python/C allocations.

    After tile eviction, Python frees objects but the C runtime heap retains
    the pages. This causes RSS to stay high even though the memory is logically
    free. Platform-specific calls return those pages to the OS.

    Note: on macOS we deliberately skip ``malloc_zone_pressure_relief`` because
    the kernel's memory compressor already reclaims pages aggressively, and
    calling it triggers page decompression/recompression churn that inflates
    ``phys_footprint`` rather than reducing it.

    Never a full garbage collection: it walks every object of every live tile
    while all Python threads wait, about 0.5 s with 1,500 tiles and over 1 s
    with 3,000, and X-Plane's reads wait with them (ready share plan, R19).
    ``Tile.close`` drops a tile's buffers and chunks itself, so there is
    nothing in cycles for it to find; what else there is, Python's own
    collections get.
    """
    gc.collect(1)
    if sys.platform == 'linux':
        try:
            _libc = ctypes.CDLL("libc.so.6")
            _libc.malloc_trim(0)
        except Exception:
            pass
    elif sys.platform == 'win32':
        try:
            ctypes.cdll.msvcrt._heapmin()
        except Exception:
            pass


def _get_process_mem_bytes(process):
    """Best available memory metric: phys_footprint on macOS, RSS elsewhere.

    This is a lightweight call used inside the eviction loop to get the
    current process's true memory pressure without going through the
    full stats/IPC machinery.
    """
    if sys.platform == 'darwin':
        fp = _get_macos_phys_footprint()
        if fp > 0:
            return fp
    if sys.platform == 'linux':
        try:
            rss = 0
            swap = 0
            with open(f"/proc/{process.pid}/status", "rb") as fh:
                for line in fh:
                    if line.startswith(b"VmRSS:"):
                        rss = int(line.split()[1]) * 1024
                    elif line.startswith(b"VmSwap:"):
                        swap = int(line.split()[1]) * 1024
                        break  # VmSwap follows VmRSS in /proc status
            if rss:
                return rss + swap
        except Exception:
            pass
    return process.memory_info().rss


class TileCacher(object):
    hits = 0
    misses = 0

    enable_cache = True
    cache_mem_lim = pow(2,30) * float(CFG.cache.cache_mem_limit)
    cache_tile_lim = 25
    
    # Maximum entries in open_count dict to prevent unbounded memory growth
    _open_count_max = 2000

    def __init__(self, cache_dir='.cache'):
        if MEMTRACE:
            tracemalloc.start()

        self.tiles = OrderedDict()
        self.open_count = OrderedDict()  # Use OrderedDict for LRU-style eviction

        self.maptype_override = CFG.autoortho.maptype_override
        self.custom_map = None
        if self.maptype_override:
            log.info(f"Maptype override set to {self.maptype_override}")
            if self.maptype_override == "Custom Map":
                self.custom_map = get_custom_map_config()
                log.info(f"Custom map loaded with {len(self.custom_map.get_all_cells())} cells")
            elif self.maptype_override == "APPLE":
                apple_token_service.reset_apple_maps_token()
        else:
            log.info(f"Maptype override not set, will use default.")
        log.info(f"Will use Compressor: {CFG.pydds.compressor}")
        self.tc_lock = threading.RLock()
        self._pid = os.getpid()
        # Eviction behavior controls
        self.evict_hysteresis_frac = 0.10  # keep ~10% headroom below limit
        self.evict_headroom_min_bytes = 256 * 1048576  # at least 256MB headroom
        # Track last tile access time for activity-aware proportional eviction.
        # On macOS multi-process, "cold" workers (no recent access) evict
        # more aggressively than "hot" workers with fresh tiles.
        self._last_access_ts = time.monotonic()
        # Bounded ring of recently-evicted tile ids for thrash detection.
        # Maps idx -> eviction monotonic time; capped at 500 entries (OrderedDict FIFO).
        self._recently_evicted: dict = OrderedDict()
        # Pauses memory eviction that frees nothing (eviction_guard.py).
        self._evict_stall = EvictionStallGuard(metric=bump)
        
        self.cache_dir = CFG.paths.cache_dir
        log.info(f"Cache dir: {self.cache_dir}")
        self.min_zoom = int(CFG.autoortho.min_zoom)
        # Set target zoom level directly - much simpler than offset calculations
        self.target_zoom_level = int(CFG.autoortho.max_zoom)  # Direct zoom level target, regardless of tile name
        self.target_zoom_level_near_airports = int(CFG.autoortho.max_zoom_near_airports)
        log.info(f"Target zoom level set to ZL{self.target_zoom_level}")

        # Dynamic zoom configuration
        # When "dynamic", zoom level is computed based on predicted altitude at tile
        # When "fixed" (default), uses the configured max_zoom value
        self.max_zoom_mode = str(CFG.autoortho.max_zoom_mode).lower()
        self.dynamic_zoom_manager = DynamicZoomManager()
        self._last_logged_dynamic_zoom = None  # Track last logged zoom to reduce spam
        if self.max_zoom_mode == "dynamic":
            self.dynamic_zoom_manager.load_from_config(
                CFG.autoortho.dynamic_zoom_steps
            )
            step_count = len(self.dynamic_zoom_manager.get_steps())
            log.info("=" * 60)
            log.info("DYNAMIC ZOOM MODE ACTIVATED")
            log.info(f"  Quality steps configured: {step_count}")
            if step_count > 0:
                log.info(f"  Steps: {self.dynamic_zoom_manager.get_summary()}")
                log.info("  Zoom levels will be adjusted based on predicted altitude")
                airport_zooms = sorted({
                    int(step.zoom_level_airports)
                    for step in self.dynamic_zoom_manager.get_steps()
                })
                fixed_airport_zoom = int(
                    getattr(CFG.autoortho, "max_zoom_near_airports", 18)
                )
                if fixed_airport_zoom not in airport_zooms:
                    log.info(
                        "  Airport zoom comes from the steps (ZL%s); the fixed-mode "
                        "max_zoom_near_airports=ZL%d is not used in dynamic mode",
                        "/".join(str(zoom) for zoom in airport_zooms),
                        fixed_airport_zoom,
                    )
            else:
                log.warning("  No quality steps configured - using default zoom")
            log.info("=" * 60)
        else:
            log.info("Using fixed max zoom level (ZL%d)", self.target_zoom_level)

        self._clean_stop = threading.Event()
        self.clean_t = threading.Thread(target=self.clean, daemon=True)
        self.clean_t.start()

        if system_type == 'windows':
            # Windows doesn't handle FS cache the same way so enable here.
            self.enable_cache = True
            self.cache_tile_lim = 50
            # The finer timer tick and GIL switch interval (see
            # apply_windows_timer_settings).
            apply_windows_timer_settings()

    def stop(self):
        """Stop periodic work before clearing tile state or the stats manager."""
        self._clean_stop.set()
        if self.clean_t is not threading.current_thread():
            self.clean_t.join(timeout=1.0)

    RADAR_EVERY_S = 10.0
    RADAR_RADIUS_NM = 60.0
    RADAR_MAX_TILES = 300
    _radar_at = 0.0

    def _publish_radar(self):
        """Home's tile radar: open tiles near the aircraft and their state.

        Codes: 0 sharp at target, 1 being read now, 2 below target, 3 nothing
        yet. At most every 10 s, the 300 nearest within 60 nm.
        """
        now = time.monotonic()
        if now - self._radar_at < self.RADAR_EVERY_S:
            return
        self._radar_at = now
        try:
            if not (datareftracker.data_valid and datareftracker.connected):
                set_stat(f"tile_radar:{os.getpid()}", [])
                return
            lat0, lon0 = float(datareftracker.lat), float(datareftracker.lon)
            with self.tc_lock:
                tiles = list(self.tiles.values())
            rows = []
            cos0 = math.cos(math.radians(lat0))
            for tile in tiles:
                half = max(1, int(getattr(tile, "chunks_per_row", 16) or 16)) / 2 - 0.5
                lat, lon = _chunk_to_latlon(tile.row + half, tile.col + half,
                                            tile.tilename_zoom)
                dy = (lat - lat0) * 60.0
                dx = (lon - lon0) * 60.0 * cos0
                distance = math.hypot(dx, dy)
                if distance > self.RADAR_RADIUS_NM:
                    continue
                try:
                    sharp = tile.dds is not None and tile.real_from() == 0
                    some = tile.dds is not None and tile.real_from() < len(tile.dds.mipmap_list)
                except Exception:
                    sharp = some = False
                code = 0 if sharp else 1 if tile.refs > 0 else 2 if some else 3
                rows.append((distance, [round(dx, 2), round(dy, 2), code]))
            rows.sort(key=lambda item: item[0])
            set_stat(f"tile_radar:{os.getpid()}",
                     [row for _d, row in rows[: self.RADAR_MAX_TILES]])
        except Exception as exc:  # statistics only
            log.debug(f"Tile radar failed: {exc}")

    def _compute_dynamic_zoom(self, row: int, col: int, tile_zoom: int) -> int:
        """
        Compute dynamic zoom level based on predicted altitude at tile.

        Uses the aircraft's averaged flight data (heading, speed, vertical speed)
        to predict what altitude the aircraft will be at when it reaches the
        closest point to this tile. Then returns the appropriate zoom level
        from the configured quality steps.
        
        If SimBrief flight data is loaded and the "use_flight_data" toggle is enabled,
        and the aircraft is on-route, uses the flight plan altitude for that position
        instead of DataRef-based prediction.

        Args:
            row: Tile row coordinate
            col: Tile column coordinate
            tile_zoom: Default zoom level for this tile

        Returns:
            The computed max zoom level for this tile
        """
        # Get tile center coordinates (needed for both methods)
        tile_lat, tile_lon = _chunk_to_latlon(row, col, tile_zoom)
        
        # Check if SimBrief flight data should be used
        simbrief_altitude_agl = self._get_simbrief_altitude_for_tile(tile_lat, tile_lon)
        if simbrief_altitude_agl is not None:
            # Use SimBrief flight plan AGL altitude for zoom calculation
            if tile_zoom == 18 and not CFG.autoortho.using_custom_tiles:
                zoom = self.dynamic_zoom_manager.get_airport_zoom_for_altitude(simbrief_altitude_agl)
                log.debug(f"Dynamic zoom (SimBrief): {simbrief_altitude_agl}ft AGL -> ZL{zoom} (airport tile)")
                return zoom
            zoom = self.dynamic_zoom_manager.get_zoom_for_altitude(simbrief_altitude_agl)
            log.debug(f"Dynamic zoom (SimBrief): {simbrief_altitude_agl}ft AGL -> ZL{zoom}")
            return zoom
        
        # Fall back to DataRef-based calculation
        return self._compute_dynamic_zoom_from_datarefs(row, col, tile_zoom, tile_lat, tile_lon)
    
    def _get_simbrief_altitude_for_tile(self, tile_lat: float, tile_lon: float) -> Optional[int]:
        """
        Get conservative AGL altitude from SimBrief flight plan for a tile position.
        
        Returns the planned altitude Above Ground Level (AGL) if:
        - SimBrief flight data is loaded
        - The "use_flight_data" toggle is enabled
        - The aircraft is currently on-route (within deviation threshold)
        
        When multiple waypoints are within the consideration radius:
        - Uses the LOWEST flight altitude (MSL) - accounts for descent
        - Uses the HIGHEST ground elevation - accounts for mountains
        - Conservative AGL = lowest_MSL - highest_ground
        
        This ensures maximum detail when flying over areas with varied terrain
        (e.g., descending over mountains).
        
        AGL Calculation:
            AGL = MSL altitude - terrain elevation (ground_height from SimBrief)
            
            AGL is used because it represents the actual height above the terrain
            being viewed. This is more relevant for imagery quality:
            - 10,000 ft MSL over 5,000 ft mountains = 5,000 ft AGL (needs higher zoom)
            - 10,000 ft MSL over the ocean = 10,000 ft AGL (can use lower zoom)
        
        Args:
            tile_lat: Tile center latitude
            tile_lon: Tile center longitude
            
        Returns:
            Conservative AGL altitude in feet if SimBrief data should be used, None otherwise
        """
        # Check if SimBrief integration is enabled
        if not hasattr(CFG, 'simbrief'):
            return None
        
        use_flight_data = getattr(CFG.simbrief, 'use_flight_data', False)
        if isinstance(use_flight_data, str):
            use_flight_data = use_flight_data.lower() in ('true', '1', 'yes', 'on')
        
        if not use_flight_data:
            return None
        
        # Check if flight data is loaded
        if not simbrief_flight_manager.is_loaded:
            return None
        
        # Get aircraft position to check if on-route
        with datareftracker._lock:
            if not datareftracker.data_valid:
                return None
            aircraft_lat = datareftracker.lat
            aircraft_lon = datareftracker.lon
        
        # Get deviation threshold from config
        deviation_threshold = float(getattr(CFG.simbrief, 'route_deviation_threshold_nm', 40))
        
        # Check if aircraft is on-route
        if not simbrief_flight_manager.is_on_route(aircraft_lat, aircraft_lon, deviation_threshold):
            log.debug(f"Aircraft deviated from route, using DataRef-based zoom calculation")
            return None
        
        # Get consideration radius from config
        consideration_radius = float(getattr(CFG.simbrief, 'route_consideration_radius_nm', 50))
        
        # Get AGL altitude at tile position (uses lowest AGL of fixes within radius)
        # use_agl=True returns Above Ground Level altitude for better terrain awareness
        altitude_agl = simbrief_flight_manager.get_altitude_at_position(
            tile_lat, tile_lon, consideration_radius, use_agl=True
        )
        
        return altitude_agl
    
    def _compute_dynamic_zoom_from_datarefs(self, row: int, col: int, tile_zoom: int,
                                             tile_lat: float, tile_lon: float) -> int:
        """
        Compute dynamic zoom level using DataRef-based altitude prediction.
        
        This is the fallback method when SimBrief data is not available or
        when the aircraft has deviated from the planned route.
        """
        # Get flight averages for prediction
        averages = datareftracker.get_flight_averages()

        # Helper to determine if this is an airport tile
        is_airport_tile = tile_zoom == 18 and not CFG.autoortho.using_custom_tiles

        # If no valid averages, try to use current altitude (AGL)
        if averages is None:
            with datareftracker._lock:
                if datareftracker.data_valid and datareftracker.alt_agl_ft > 0:
                    if is_airport_tile:
                        zoom = self.dynamic_zoom_manager.get_airport_zoom_for_altitude(
                            datareftracker.alt_agl_ft
                        )
                        log.debug(f"Dynamic zoom (current AGL): {datareftracker.alt_agl_ft:.0f}ft -> ZL{zoom} (airport tile)")
                    else:
                        zoom = self.dynamic_zoom_manager.get_zoom_for_altitude(
                            datareftracker.alt_agl_ft
                        )
                        log.debug(f"Dynamic zoom (current AGL): {datareftracker.alt_agl_ft:.0f}ft -> ZL{zoom}")
                    return zoom
            # Fall back to base step or fixed zoom
            base = self.dynamic_zoom_manager.get_base_step()
            if is_airport_tile:
                fallback_zoom = base.zoom_level_airports if base else 18
            else:
                fallback_zoom = base.zoom_level if base else self.target_zoom_level
            log.debug(f"Dynamic zoom: no flight data, using fallback ZL{fallback_zoom}{' (airport tile)' if is_airport_tile else ''}")
            return fallback_zoom

        # Get current position (with lock for thread safety)
        with datareftracker._lock:
            if not datareftracker.data_valid:
                base = self.dynamic_zoom_manager.get_base_step()
                if is_airport_tile:
                    fallback_zoom = base.zoom_level_airports if base else 18
                else:
                    fallback_zoom = base.zoom_level if base else self.target_zoom_level
                log.debug(f"Dynamic zoom: no valid datarefs, using fallback ZL{fallback_zoom}{' (airport tile)' if is_airport_tile else ''}")
                return fallback_zoom

            aircraft_lat = datareftracker.lat
            aircraft_lon = datareftracker.lon
            aircraft_alt_ft = datareftracker.alt_agl_ft

        # Predict altitude at closest approach (using AGL for terrain-aware calculations)
        predicted_alt, will_approach = predict_altitude_at_closest_approach(
            aircraft_lat=aircraft_lat,
            aircraft_lon=aircraft_lon,
            aircraft_alt_ft=aircraft_alt_ft,
            aircraft_hdg=averages['heading'],
            aircraft_speed_mps=averages['ground_speed_mps'],
            vertical_speed_fpm=averages['vertical_speed_fpm'],
            tile_lat=tile_lat,
            tile_lon=tile_lon
        )

        # Get zoom level for predicted altitude
        # Use airport zoom level when near airports (tile_zoom == 18)
        if tile_zoom == 18 and not CFG.autoortho.using_custom_tiles:
            zoom = self.dynamic_zoom_manager.get_airport_zoom_for_altitude(predicted_alt)
            log.debug(f"Dynamic zoom (predicted): {predicted_alt:.0f}ft AGL -> ZL{zoom} (airport tile)")
            return zoom
        zoom = self.dynamic_zoom_manager.get_zoom_for_altitude(predicted_alt)
        log.debug(f"Dynamic zoom (predicted): {predicted_alt:.0f}ft AGL -> ZL{zoom}")
        return zoom

    def _get_target_zoom_level(self, default_zoom: int, row: int = None,
                               col: int = None, count: bool = False) -> int:
        """The build zoom for a tile: the target's, within the texture cap.

        The cap (``[governor] texture_cap_px``, set by auto-tuning when the
        user allowed it) lowers a zoom whose texture would be larger; see
        texture_plan.py. ``count`` records a capped tile (once, when opened).
        """
        zoom = self._uncapped_target_zoom_level(default_zoom, row=row, col=col)
        cap = texture_plan.cap_from_config(CFG)
        if not cap:
            return zoom
        capped = texture_plan.capped_zoom(default_zoom, zoom, cap)
        if count and capped < zoom:
            bump("texture_capped_tiles")
        return capped

    def _uncapped_target_zoom_level(self, default_zoom: int, row: int = None, col: int = None) -> int:
        """
        Get target zoom level for a tile.

        In fixed mode: Uses the configured max_zoom (current behavior)
        In dynamic mode: Computes zoom based on predicted altitude at tile

        Args:
            default_zoom: The default/base zoom level for this tile
            row: Tile row coordinate (required for dynamic mode)
            col: Tile column coordinate (required for dynamic mode)

        Returns:
            The target zoom level, capped to tile's max supported zoom
        """
        # Dynamic mode - compute based on altitude prediction
        if self.max_zoom_mode == "dynamic" and row is not None and col is not None:
            dynamic_zoom = self._compute_dynamic_zoom(row, col, default_zoom)
            # Still cap to tile's max supported zoom (default + 1 is X-Plane's limit)
            final_zoom = min(default_zoom + 1, dynamic_zoom)
            
            # Log when dynamic zoom changes from the fixed config value (DEBUG level to reduce spam)
            # Only log once per unique (final_zoom, fixed_zoom) pair to avoid flooding logs
            fixed_zoom = self.target_zoom_level
            if default_zoom == 18 and not CFG.autoortho.using_custom_tiles:
                fixed_zoom = self.target_zoom_level_near_airports
            
            log_key = (final_zoom, fixed_zoom, default_zoom)
            if log_key != self._last_logged_dynamic_zoom and final_zoom != fixed_zoom:
                log.debug(f"Dynamic zoom: ZL{final_zoom} (was fixed ZL{fixed_zoom}) - altitude-based adjustment")
                self._last_logged_dynamic_zoom = log_key
            
            return final_zoom

        # Fixed mode - existing behavior
        if CFG.autoortho.using_custom_tiles:
            uncapped_target_zoom = self.target_zoom_level
        else:
            uncapped_target_zoom = (
                self.target_zoom_level_near_airports
                if default_zoom == 18
                else self.target_zoom_level
            )
        return min(default_zoom + 1, uncapped_target_zoom)

    def _resolve_maptype(self, row, col, map_type, zoom):
        """Resolve the effective maptype, accounting for Custom Map per-cell overrides.

        Never returns the sentinel string ``"Custom Map"`` — if the custom map
        has no entry for a position, the caller's ``map_type`` is returned
        (but only when it is itself a real imagery source).
        """
        if not self.maptype_override or self.maptype_override == "Use tile default":
            return map_type
        if self.maptype_override == "Custom Map":
            if self.custom_map:
                lat, lon = _chunk_to_latlon(row, col, zoom)
                resolved = self.custom_map.get_maptype(lat, lon)
                if resolved:
                    return resolved
            # Fallback: use the caller's maptype only if it is a real source,
            # otherwise default to "BI" to avoid passing "Custom Map" downstream.
            return map_type if map_type != "Custom Map" else "BI"
        return self.maptype_override

    def _to_tile_id(self, row, col, map_type, zoom):
        map_type = self._resolve_maptype(row, col, map_type, zoom)
        tile_id = f"{row}_{col}_{map_type}_{zoom}"
        return tile_id

    def show_stats(self):
        process = psutil.Process(os.getpid())
        mem_info = process.memory_info()
        cur_mem = mem_info.rss
        
        # Log detailed memory info for debugging discrepancies with Activity Monitor
        vms = getattr(mem_info, 'vms', 0)
        log.debug(f"Memory detail: RSS={cur_mem//(1024**2)}MB, VMS={vms//(1024**2)}MB, PID={os.getpid()}")

        # The per-process memory for the parent's total was published by
        # clean() just before (update_process_memory_stat): not twice a pass.
        # Report decode pool stats for native buffer monitoring
        update_decode_pool_stats()
        with self.tc_lock:
            profiled_tiles = list(self.tiles.values())
        profile_gauge("tile_cache.tiles", len(profiled_tiles))
        profile_gauge(
            "tile_cache.open_references",
            sum(max(0, getattr(tile, "refs", 0)) for tile in profiled_tiles),
        )
        _publish_tile_buffers(profiled_tiles)
        if chunk_getter is not None:
            if chunk_getter.initialized:
                depths = chunk_getter.queue_depths()
                profile_gauge("chunk_queue.live_depth", depths["live"])
                profile_gauge(
                    "chunk_queue.prefetch_depth", depths["prefetch"]
                )
                profile_gauge(
                    "chunk_queue.depth",
                    depths["live"] + depths["prefetch"],
                )
        if _dds_buffer_pool is not None:
            try:
                for name, value in _dds_buffer_pool.get_stats().items():
                    profile_gauge(f"dds_buffer_pool.{name}", value)
            except Exception:
                pass
        # Publish activity stats for proportional eviction (macOS multi-process only)
        if self._has_shared_store():
            try:
                pid = os.getpid()
                set_stat(f"tile_count:{pid}", len(self.tiles))
            except Exception:
                pass
        #set_stat('tile_mem_open', len(self.tiles))
        if self.enable_cache:
            #set_stat('tile_mem_miss', self.misses)
            #set_stat('tile_mem_hits', self.hits)
            log.debug(f"TILE CACHE:  MISS: {self.misses}  HIT: {self.hits}")
        log.debug(f"NUM OPEN TILES: {len(self.tiles)}.  TOTAL MEM: {cur_mem//1048576} MB")
        active_now, total_now, peak_threads = native_thread_load_peak_and_reset()
        if peak_threads > 0:
            over = "OVERSUBSCRIBED" if peak_threads > CURRENT_CPU_COUNT else "ok"
            log.debug(f"NATIVE BUILDS: now={active_now} ({total_now} threads), "
                      f"peak_threads_since_last={peak_threads}/{CURRENT_CPU_COUNT} [{over}]")

    # -----------------------------
    # LRU helpers and leader logic
    # -----------------------------
    def _touch_tile(self, idx, tile):
        try:
            # Move to MRU position
            self.tiles.move_to_end(idx, last=True)
            self._last_access_ts = time.monotonic()
        except Exception:
            pass

    def _lru_candidates(self):
        try:
            # Keys iterate from LRU -> MRU after move_to_end
            return list(self.tiles.keys())
        except Exception:
            return list(self.tiles.keys())

    def _has_shared_store(self) -> bool:
        return bool(getattr(STATS, "_remote", None) or os.getenv("AO_STATS_ADDR"))

    def _compute_proportional_target(self, cur_mem, effective_mem, global_target):
        """Compute this worker's proportional share of the global eviction target.

        Workers holding more memory carry a bigger eviction burden.
        Workers with stale tiles (no recent access) carry extra burden.

        Platform behavior:
          - Windows/Linux (single process): returns global_target unchanged.
            No proportional logic runs. Zero overhead.
          - macOS (multi-process): computes proportional share weighted by
            memory and staleness.
        """
        if not self._has_shared_store() or effective_mem <= 0:
            return global_target  # Single process: use global target as-is

        # Base share: proportional to this worker's fraction of total memory
        my_share = cur_mem / max(1, effective_mem)
        my_target = int(global_target * my_share)

        # Staleness penalty: cold workers get a lower target (evict more)
        try:
            now = time.monotonic()
            my_idle_sec = now - self._last_access_ts
            # Workers idle for >30s are considered "cold"
            if my_idle_sec > 30:
                # Reduce target by up to 50% based on idle time (caps at 5 min)
                penalty = min(0.5, my_idle_sec / 600)
                my_target = int(my_target * (1.0 - penalty))
        except Exception:
            pass

        # Floor: never set target below 0
        return max(0, my_target)

    @staticmethod
    def _close_evicted(batch) -> int:
        """Close tiles already removed from ``self.tiles`` (outside tc_lock)."""
        closed = 0
        for tile_id, t in batch:
            try:
                # Release external references BEFORE close() so the
                # tile object can be garbage-collected once close()
                # drops the last internal references.
                # TileCompletionTracker may hold a strong ref to
                # the tile, preventing GC for up to 10 minutes.
                if tile_completion_tracker is not None:
                    try:
                        tile_completion_tracker.stop_tracking(tile_id)
                    except Exception:
                        pass
                _ledger_evicted(t)
                _kept_tile_evicted(t)
                t.close()
            except Exception:
                pass
            finally:
                t = None
            closed += 1
        return closed

    # Tiles checked per cleaner pass for a finished DDS on disk.
    _DISK_BACKED_SCAN = 256

    def _drop_disk_backed(self) -> int:
        """Drop closed tiles whose finished DDS is in the disk cache.

        With direct reads on ([pydds] serve_from_disk), every later open of
        such a texture is served from its cache file, so keeping the tile in
        memory only costs RAM.
        """
        cache = dynamic_dds_cache
        if cache is None or not getattr(cache, "serve_from_disk", False):
            return 0
        with self.tc_lock:
            candidates = [
                (idx, t) for idx, t in self.tiles.items()
                if t.refs <= 0 and getattr(t, "_build_holds", 0) <= 0
                and (
                    getattr(t, "_dds_persisted", False)
                    or getattr(t, "_dds_persistence_accepted", False)
                )
                and not getattr(t, "_dds_needs_healing", False)
            ][: self._DISK_BACKED_SCAN]
        on_disk = []
        for idx, t in candidates:
            try:
                # The same check a direct open makes: dropping a tile whose
                # entry cannot be read directly would force a rebuild.
                entry = cache.open_direct(
                    t.row, t.col, t.maptype, t.tilename_zoom, t.max_zoom,
                    t.dds.total_size,
                )
                if entry is not None:
                    cache.unpin(entry["key"])
                    on_disk.append(idx)
            except Exception:
                continue
        if not on_disk:
            return 0
        batch = []
        with self.tc_lock:
            for idx in on_disk:
                t = self.tiles.get(idx)
                if t is not None and t.refs <= 0 and getattr(t, "_build_holds", 0) <= 0:
                    batch.append((idx, self.tiles.pop(idx)))
        dropped = self._close_evicted(batch)
        if dropped:
            bump("tiles_dropped_disk_backed", dropped)
        return dropped

    def _evict_batch(self, max_to_evict: int) -> int:
        """
        Evict tiles with minimal lock holding time.
        
        Splits eviction into two phases:
        1. PHASE 1: Pop tiles from dict under lock (fast dict ops only)
        2. PHASE 2: Close tiles OUTSIDE lock (slow I/O operations)
        
        This prevents blocking _get_tile() and _open_tile() during mass evictions.
        
        Also releases external references (TileCompletionTracker) so evicted
        tiles can be garbage-collected immediately.
        """
        evicted = 0
        BATCH_SIZE = 20  # Balance between lock overhead and responsiveness
        
        while evicted < max_to_evict:
            # PHASE 1: Collect batch to evict (under lock - fast dict ops only)
            # Store (tile_id, tile) pairs so we can release external refs
            batch = []
            now = time.monotonic()
            with self.tc_lock:
                for idx in list(self._lru_candidates()):
                    if len(batch) >= BATCH_SIZE:
                        break
                    if evicted + len(batch) >= max_to_evict:
                        break
                    t = self.tiles.get(idx)
                    if not t:
                        continue
                    if t.refs > 0 or getattr(t, "_build_holds", 0) > 0:
                        continue
                    # Pop from dict immediately - tile is now "orphaned"
                    try:
                        batch.append((idx, self.tiles.pop(idx)))
                        self._recently_evicted[idx] = now
                        if len(self._recently_evicted) > 500:
                            self._recently_evicted.popitem(last=False)
                    except KeyError:
                        continue
            
            if not batch:
                break

            # PHASE 2: Close tiles OUTSIDE lock (slow I/O operations)
            # This is safe because tiles are already removed from self.tiles
            evicted += self._close_evicted(batch)

        # Young objects only: a full collection stops every read (see
        # _release_memory_to_os).
        if evicted > 10:
            gc.collect(1)

        return evicted

    def clean(self):
        log.info(f"Started tile clean thread.  Mem limit {self.cache_mem_lim}")
        # Faster cadence when a shared stats store is present (macOS parent)
        fast_mode = self._has_shared_store()
        # Base poll intervals — used when memory is well below limit.
        # When memory approaches the limit (>70%), the interval drops
        # to poll_interval_fast to catch growth before it overshoots.
        poll_interval_normal = 3 if fast_mode else 10
        poll_interval_fast = 1
        poll_interval = poll_interval_normal
        
        # Maximum tile count before forced eviction (prevents memory bloat from tile object overhead)
        # Each tile object costs ~10-50KB in overhead even without loaded data
        max_tile_count = 3000
        
        # Staleness threshold for global memory stats (seconds)
        # If stats are older than this, they're considered unreliable
        global_stat_max_age_sec = 30

        while not self._clean_stop.is_set() and not is_shutdown_requested():
            process = psutil.Process(os.getpid())
            cur_mem = _get_process_mem_bytes(process)
            total_evicted = 0
            rss_before_eviction = cur_mem  # Always set so eviction-log block never sees UnboundLocalError

            # Publish this process heartbeat + RSS so the parent can aggregate
            try:
                stat_mem = update_process_memory_stat()
                if stat_mem > 0:
                    cur_mem = stat_mem  # prefer the full-featured metric
            except Exception:
                pass
            _publish_graphics_memory()
            _publish_dds_cache()
            _publish_chunk_store()
            self._publish_radar()

            # Kept tiles that could not leave at their build (downloads, a
            # job, a lease), or grew since: back within their budget.
            try:
                self._trim_kept_tiles()
            except Exception as exc:
                log.debug(f"Kept-tile trim failed: {exc}")

            self.show_stats()

            if not self.enable_cache:
                self._clean_stop.wait(poll_interval)
                continue

            # Finished textures are served from disk: their closed tiles go
            # first, before any memory pressure builds up.
            try:
                if self._drop_disk_backed() >= 8:
                    _release_memory_to_os()
                    cur_mem = _get_process_mem_bytes(process)
            except Exception as exc:
                log.debug(f"Disk-backed tile drop failed: {exc}")

            # Use aggregated memory across all workers when available; otherwise local RSS
            # Also check for staleness to avoid using outdated stats
            global_mem_bytes = 0
            global_stat_stale = True
            
            try:
                global_mem_mb = get_stat('cur_mem_mb')
                if isinstance(global_mem_mb, (int, float)) and global_mem_mb > 0:
                    global_mem_bytes = int(global_mem_mb) * 1048576
                    
                    # Check staleness via last update timestamp
                    try:
                        last_update = get_stat('cur_mem_mb_ts')
                        if isinstance(last_update, (int, float)):
                            age = int(time.time()) - int(last_update)
                            global_stat_stale = age > global_stat_max_age_sec
                            if global_stat_stale:
                                log.debug(f"Global memory stat is stale (age: {age}s > {global_stat_max_age_sec}s)")
                        else:
                            # No timestamp available - check if we're in single-process mode
                            global_stat_stale = fast_mode  # Only stale if we expect multi-process
                    except Exception:
                        # No timestamp available
                        global_stat_stale = fast_mode
            except Exception:
                pass
            
            # If global stats are stale or unavailable, don't trust them
            if global_stat_stale:
                global_mem_bytes = 0
            
            # Determine effective memory and limit based on aggregation availability
            # Half the limit while the system is very low on free RAM, or
            # AutoOrtho is over its RAM limit ([limits] ram_gb).
            if _ram_limit_bytes:
                ram_brake.note_own_memory(
                    max(global_mem_bytes, cur_mem), _ram_limit_bytes
                )
            braked_limit = ram_brake.cache_limit(self.cache_mem_lim)
            if global_mem_bytes > 0:
                # Global aggregation working - use global memory vs global limit
                # Floor at local cur_mem so we never under-count if the global
                # stat hasn't caught up with this worker's recent growth.
                effective_mem = max(global_mem_bytes, cur_mem)
                effective_limit = braked_limit
            else:
                # Fallback: use local memory vs cache limit
                effective_mem = cur_mem
                effective_limit = braked_limit
                if cur_mem > self.cache_mem_lim:
                    log.warning(
                        "Global memory stats unavailable/stale. "
                        f"Local RSS: {cur_mem // (1024**2)}MB, "
                        f"limit: "
                        f"{self.cache_mem_lim // (1024**2)}MB"
                    )

            # Hysteresis target: evict down to limit - headroom
            headroom = max(int(effective_limit * self.evict_hysteresis_frac), self.evict_headroom_min_bytes)
            target_bytes = max(0, int(effective_limit) - headroom)
            # Default proportional target = global target (overridden below
            # when eviction is needed and proportional logic kicks in)
            my_target = target_bytes
            
            # Check if we need to evict based on tile count (prevents unbounded tile accumulation)
            tile_count = len(self.tiles)
            need_tile_count_eviction = tile_count > max_tile_count

            # Proportional eviction: each worker independently decides how much
            # to evict based on its memory share and access recency.
            need_mem_eviction = effective_mem > effective_limit
            if need_mem_eviction or need_tile_count_eviction:
                if not self.tiles:
                    time.sleep(poll_interval_normal)
                    continue

                # Compute proportional eviction target.
                # Each worker's share of the global target is weighted by:
                #   (a) its fraction of total memory (bigger = evict more)
                #   (b) staleness penalty (colder = evict more)
                my_target = self._compute_proportional_target(
                    cur_mem, effective_mem, target_bytes
                )

                # Only evict if our LOCAL memory exceeds our proportional target
                if cur_mem <= my_target and not need_tile_count_eviction:
                    time.sleep(poll_interval_fast)
                    continue

                # Self-preservation safety net: if proportional target
                # computation fails for any reason, fall back to evicting
                # locally when cur_mem exceeds the global limit.
                if my_target <= 0 and cur_mem > self.cache_mem_lim:
                    my_target = int(self.cache_mem_lim * 0.9)
                    log.info(
                        f"Self-preservation eviction: local mem "
                        f"{cur_mem // (1024**2)}MB exceeds limit "
                        f"{self.cache_mem_lim // (1024**2)}MB, "
                        f"target set to {my_target // (1024**2)}MB"
                    )

                rss_before_eviction = _get_process_mem_bytes(process)

            # Evict if too many tiles (regardless of memory)
            if need_tile_count_eviction:
                target_tile_count = int(max_tile_count * 0.8)  # Evict down to 80% of max
                tiles_to_evict = tile_count - target_tile_count
                if tiles_to_evict > 0:
                    log.info(f"Tile count eviction: {tile_count} tiles, evicting {tiles_to_evict} to reach {target_tile_count}")
                    # _evict_batch handles its own locking internally
                    evicted = self._evict_batch(tiles_to_evict)
                    total_evicted += evicted

            # Evict while above proportional target using adaptive batch sizing,
            # unless recent passes freed nothing (eviction_guard.py).
            memory_pass = bool(self.tiles) and cur_mem > my_target
            if memory_pass and not self._evict_stall.allow(cur_mem):
                memory_pass = False
            memory_evicted = 0
            while memory_pass and self.tiles and cur_mem > my_target:
                over_bytes = max(0, cur_mem - my_target)
                ratio = min(1.0, over_bytes / max(1, effective_limit))
                adaptive = max(20, int(len(self.tiles) * min(0.10, ratio)))
                # _evict_batch handles its own locking internally
                evicted = self._evict_batch(adaptive)
                total_evicted += evicted
                memory_evicted += evicted
                if evicted == 0:
                    break

                # Recompute local memory and, if available, the aggregated total.
                # Use same staleness-aware logic as main loop.
                cur_mem = _get_process_mem_bytes(process)
                global_mem_bytes = 0
                try:
                    global_mem_mb = get_stat('cur_mem_mb')
                    if isinstance(global_mem_mb, (int, float)) and global_mem_mb > 0:
                        # Quick staleness check
                        try:
                            last_update = get_stat('cur_mem_mb_ts')
                            if isinstance(last_update, (int, float)):
                                age = int(time.time()) - int(last_update)
                                if age <= global_stat_max_age_sec:
                                    global_mem_bytes = int(global_mem_mb) * 1048576
                        except Exception:
                            pass
                except Exception:
                    pass
                
                # Update effective_mem and effective_limit consistently
                braked_limit = ram_brake.cache_limit(self.cache_mem_lim)
                if global_mem_bytes > 0:
                    effective_mem = max(global_mem_bytes, cur_mem)
                    effective_limit = braked_limit
                else:
                    effective_mem = cur_mem
                    effective_limit = braked_limit
                
                # Recalculate global target and proportional target
                headroom = max(int(effective_limit * self.evict_hysteresis_frac), self.evict_headroom_min_bytes)
                target_bytes = max(0, int(effective_limit) - headroom)
                my_target = self._compute_proportional_target(
                    cur_mem, effective_mem, target_bytes
                )

                # Publish heartbeat after an eviction batch
                try:
                    update_process_memory_stat()
                except Exception:
                    pass
                # The parent refreshes the aggregate once per second. Limit
                # each pass to one adaptive batch so the next target is based
                # on fresh post-eviction memory rather than a stale-high total.
                break

            if total_evicted > 0:
                _release_memory_to_os()
                rss_after_release = _get_process_mem_bytes(process)
                log.info(
                    f"Eviction complete: evicted={total_evicted} tiles, "
                    f"RSS before={rss_before_eviction // (1024**2)}MB, "
                    f"RSS after release={rss_after_release // (1024**2)}MB, "
                    f"freed={max(0, rss_before_eviction - rss_after_release) // (1024**2)}MB"
                )
                if memory_evicted > 0:
                    self._evict_stall.note_pass(
                        max(0, rss_before_eviction - rss_after_release),
                        rss_after_release,
                        target_bytes=my_target,
                        tiles=len(self.tiles),
                    )

            if MEMTRACE:
                snapshot = tracemalloc.take_snapshot()
                top_stats = snapshot.statistics('lineno')

                log.info("[ Top 10 ]")
                for stat in top_stats[:10]:
                        log.info(stat)

            # Adaptive poll interval: check more frequently when
            # memory is above 70% of the limit so eviction can
            # react before the limit is significantly exceeded.
            # During active tile creation, memory can grow at
            # ~200-300 MB/s, so a 3-second sleep allows ~700 MB
            # of overshoot.  A 1-second sleep caps it to ~250 MB.
            mem_pressure = (
                effective_mem / max(1, effective_limit)
            )
            self._memory_tight = (
                mem_pressure > 0.7 or effective_limit < self.cache_mem_lim
            )
            if self._memory_tight:
                poll_interval = poll_interval_fast
            else:
                poll_interval = poll_interval_normal
            self._clean_stop.wait(poll_interval)

    def _get_tile(self, row, col, map_type, zoom):
        
        idx = self._to_tile_id(row, col, map_type, zoom)
        with self.tc_lock:
            tile = self.tiles.get(idx)
            if not tile:
                tile = self._open_tile(row, col, map_type, zoom)
            else:
                # Touch LRU on hit
                self._touch_tile(idx, tile)
        return tile

    def _open_tile_background(self, row, col, map_type, zoom):
        """``_open_tile`` for our own prefetchers: not an open by X-Plane, so a
        tile kept after a level build stays counted as kept."""
        return self._open_tile(row, col, map_type, zoom, by_xplane=False)

    def _open_tile(self, row, col, map_type, zoom, by_xplane=True):
        map_type = self._resolve_maptype(row, col, map_type, zoom)
        idx = self._to_tile_id(row, col, map_type, zoom)

        if TRACE_READS:
            log.debug(f"Get_tile: {idx}")
        reopened = False
        with self.tc_lock:
            tile = self.tiles.get(idx)
            if not tile:
                self.misses += 1
                bump('tile_mem_miss')
                evicted_at = self._recently_evicted.pop(idx, None)
                if evicted_at is not None:
                    bump('evict_reload_after_evict')
                    log.debug(f"Thrash: {idx} reloaded {time.monotonic() - evicted_at:.1f}s after eviction")
                if by_xplane:
                    self._note_trimmed_reopen(idx)
                # Use target zoom level - supports both fixed and dynamic modes
                # Pass row/col for dynamic zoom computation based on predicted altitude
                tile = Tile(
                    col, row, map_type, zoom, 
                    cache_dir=self.cache_dir,
                    min_zoom=self.min_zoom,
                    max_zoom=self._get_target_zoom_level(
                        zoom, row=row, col=col, count=True
                    ),
                )
                self.tiles[idx] = tile
                # New tile becomes MRU
                self._touch_tile(idx, tile)
                self.open_count[idx] = self.open_count.get(idx, 0) + 1
                if self.open_count[idx] > 1:
                    log.debug(f"Tile: {idx} opened for the {self.open_count[idx]} time.")
                # Limit open_count size to prevent unbounded memory growth
                while len(self.open_count) > self._open_count_max:
                    try:
                        self.open_count.popitem(last=False)  # Remove oldest entry
                    except KeyError:
                        break
            elif tile.refs <= 0:
                # Only in this case would this cache have made a difference
                self.hits += 1
                bump('tile_mem_hits')
                # Reset time budget when tile is re-opened from cache
                # This ensures returning to an area gets a fresh budget, not the
                # exhausted budget from a previous (possibly failed) request.
                tile._tile_time_budget = None
                tile._fallback_time_budget = None
                reopened = True

            tile.refs += 1
            if by_xplane:
                _kept_tile_opened(tile)
        if reopened:
            # Outside tc_lock: takes tile-level locks. The ref taken above
            # keeps the tile from being evicted meanwhile.
            tile.prepare_for_reopen()
        return tile

    
    def _close_tile(self, row, col, map_type, zoom):
        tile_id = self._to_tile_id(row, col, map_type, zoom)
        release_completed_sources = None
        release_live_owner = None
        with self.tc_lock:
            t = self.tiles.get(tile_id)
            if not t:
                log.warning(f"Attmpted to close unknown tile {tile_id}!")
                return False

            t.refs -= 1

            if self.enable_cache: # and not t.should_close():
                if TRACE_READS:
                    log.debug(f"Cache enabled.  Delay tile close for {tile_id}")
                if t.refs <= 0:
                    release_completed_sources = t
                    release_live_owner = t
            elif t.refs <= 0 and getattr(t, "_build_holds", 0) > 0:
                # A level build holds it: _release_build_hold closes it.
                release_live_owner = t
            elif t.refs <= 0:
                log.debug(f"No more refs for {tile_id} closing...")
                t = self.tiles.pop(tile_id)
                release_live_owner = t
                t.close()
                t = None
                del(t)
            else:
                log.debug(f"Still have {t.refs} refs for {tile_id}")

        if release_completed_sources is not None:
            release_completed_sources._release_completed_sources()
        if (
            release_live_owner is not None
            and prefetch_coordinator is not None
        ):
            prefetch_coordinator.release_live_tile(release_live_owner)

        return True

    def prefetch_target_cached(self, row, col, map_type, zoom, target_zoom):
        """The DDS cache holds this tile's finished texture at ``target_zoom``.

        Asked by the prefetch coordinator before it opens a tile: a texture
        that is complete and exact in the cache needs no chunk read and no
        build.
        """
        if dynamic_dds_cache is None:
            return False
        from types import SimpleNamespace

        map_type = self._resolve_maptype(row, col, map_type, zoom)
        probe = SimpleNamespace(
            row=row, col=col, maptype=map_type, tilename_zoom=zoom
        )
        return bool(
            dynamic_dds_cache.contains(
                self._to_tile_id(row, col, map_type, zoom), target_zoom, probe
            )
        )

    def _hold_tile_for_build(self, row, col, map_type, zoom):
        """The tile for a background level build, kept from eviction.

        A hold is not an open: ``refs`` stays X-Plane's (and the full-detail
        builder's). None when one of them holds the tile; the build is theirs.
        Released with ``_release_build_hold``.
        """
        map_type = self._resolve_maptype(row, col, map_type, zoom)
        idx = self._to_tile_id(row, col, map_type, zoom)
        with self.tc_lock:
            tile = self.tiles.get(idx)
            if tile is None:
                tile = Tile(
                    col, row, map_type, zoom,
                    cache_dir=self.cache_dir,
                    min_zoom=self.min_zoom,
                    max_zoom=self._get_target_zoom_level(zoom, row=row, col=col),
                )
                self.tiles[idx] = tile
                self._touch_tile(idx, tile)
            elif tile.refs > 0:
                return None
            tile._build_holds += 1
        return tile

    # The clean thread's last reading (False until it has one).
    _memory_tight = False

    def memory_tight(self):
        """Whether the tiles in memory are above 70 % of the limit, or the
        RAM brake halved it: what makes the clean thread poll fast."""
        return self._memory_tight

    def _release_build_hold(self, tile, evict=False, built=False, level=None):
        """End a level build's hold. ``evict``: the build's result is in the
        cache file, so the tile leaves memory unless something else needs it
        (an open, another hold, or downloads under way). ``built``: the hold
        built ``level``; a tile that stays is counted as kept after a build,
        and the kept tiles are then held to their budget."""
        idx = f"{tile.row}_{tile.col}_{tile.maptype}_{tile.tilename_zoom}"
        # Outside tc_lock: takes tile-level locks.
        wanted = (evict or not self.enable_cache) and not tile._has_downloads_under_way()
        kept_bytes = _tile_level_bytes(tile) if built else 0
        kept = None
        gone = None
        with self.tc_lock:
            tile._build_holds = max(0, tile._build_holds - 1)
            if (
                wanted
                and tile._build_holds <= 0
                and tile.refs <= 0
                and self.tiles.get(idx) is tile
            ):
                gone = self.tiles.pop(idx)
            elif built:
                # A tile the guard refused that could not leave (its
                # downloads run) is kept as the least useful, to go first.
                kept = self._keep_built_tile(
                    tile, idx, kept_bytes, level=level, refused=evict
                )
        if kept:
            bump("level_build_tiles_kept")
        if kept is not None:
            if evict:
                bump("level_build_kept_refused_stayed")
            self._trim_kept_tiles()
        if gone is None:
            return False
        bump("level_build_tiles_released")
        self._close_evicted([(idx, gone)])
        if prefetch_coordinator is not None:
            prefetch_coordinator.release_live_tile(gone)
        return True

    def _keep_built_tile(self, tile, idx, nbytes, level=None, refused=False):
        """Under tc_lock: mark a tile that stays after its build, unopened
        and unheld, as kept (``kept_built_tiles``). True when newly kept,
        False when kept again, None when not kept."""
        try:
            if (
                tile._build_holds <= 0
                and tile.refs <= 0
                and self.tiles.get(idx) is tile
            ):
                kept = kept_built_tiles
                rank = (
                    level_builder.RANK_REFUSED if refused
                    else kept.rank_for(level)
                )
                return bool(kept.keep(tile, nbytes, rank))
        except Exception as exc:  # statistics only
            log.debug(f"Kept-tile note failed: {exc}")
        return None

    # A texture X-Plane opens this soon after its kept tile was sent out
    # counts as reopened (level_build_kept_trimmed_reopened).
    _TRIMMED_REOPEN_S = 600.0
    _TRIMMED_REMEMBERED = 4096
    # Kept tiles the trim looks at before it reads the whole order.
    _TRIM_HEAD = 64

    def _trim_kept_tiles(self):
        """Hold the tiles kept after a build to their budget: the least
        useful leave memory first (level_builder.KeptTiles).

        A tile that is open, held, has a level job or downloads under way
        stays for now, and no other tile leaves in its place: its bytes are
        let off until a later pass (the clean thread's, every 10 s) finds it
        free. Otherwise a tile refused while its downloads ran would send out
        the load levels kept before it. Returns how many left."""
        kept = kept_built_tiles
        try:
            excess = kept.excess()
            if excess <= 0:
                return 0
            # The head is enough unless most of it cannot leave now.
            order = kept.eviction_order(limit=self._TRIM_HEAD)
        except Exception as exc:  # the guard only
            log.debug(f"Kept-tile trim failed: {exc}")
            return 0
        queue = level_build_queue
        picked, stale = [], []
        freed = blocked = 0
        seen = set()

        def walk(entries):
            nonlocal freed, blocked, excess
            for tile, nbytes in entries:
                if freed >= excess:
                    return
                if id(tile) in seen:
                    continue
                seen.add(id(tile))
                try:
                    if getattr(tile, "_closed", False):
                        stale.append(tile)  # it left by a path with no tally
                        freed += nbytes
                        continue
                    if (
                        tile.refs > 0
                        or getattr(tile, "_build_holds", 0) > 0
                        or (
                            queue is not None
                            and queue.has_jobs_for(
                                (tile.row, tile.col, tile.maptype, tile.tilename_zoom)
                            )
                        )
                        or tile._has_downloads_under_way()
                    ):
                        blocked += 1
                        excess -= nbytes
                        continue
                except Exception:
                    blocked += 1
                    excess -= nbytes
                    continue
                picked.append((tile, nbytes))
                freed += nbytes

        try:
            walk(order)
            if freed < excess and len(order) >= self._TRIM_HEAD:
                walk(kept.eviction_order())
        except Exception as exc:  # the guard only
            log.debug(f"Kept-tile trim walk failed: {exc}")
        gone, gone_bytes, released = [], 0, 0
        now = time.monotonic()
        with self.tc_lock:
            for tile, nbytes in picked:
                idx = f"{tile.row}_{tile.col}_{tile.maptype}_{tile.tilename_zoom}"
                if self.tiles.get(idx) is not tile:
                    stale.append(tile)  # it left by a path with no tally
                    continue
                if tile.refs > 0 or getattr(tile, "_build_holds", 0) > 0:
                    blocked += 1
                    continue
                gone.append((idx, self.tiles.pop(idx)))
                gone_bytes += nbytes
                trimmed = self.__dict__.get("_recently_trimmed")
                if trimmed is None:
                    trimmed = self._recently_trimmed = OrderedDict()
                trimmed[idx] = now
                trimmed.move_to_end(idx)
                while len(trimmed) > self._TRIMMED_REMEMBERED:
                    trimmed.popitem(last=False)
            # Out of the tally before tc_lock is let go, so that a trim on
            # another thread that picked the same tile finds it released.
            for _idx, tile in gone:
                try:
                    released += bool(kept.release(tile))
                except Exception:
                    pass
        stale_count = 0
        try:
            stale_count = sum(1 for tile in stale if kept.release(tile))
            stale_count += kept.take_stale()
        except Exception:
            pass
        if stale_count:
            bump("level_build_kept_stale", stale_count)
        if blocked:
            bump("level_build_kept_trim_blocked", blocked)
        if not gone:
            return 0
        self._close_evicted(gone)
        bump("level_build_kept_trimmed", len(gone))
        bump("level_build_kept_trimmed_bytes", gone_bytes)
        if released:
            # As any kept tile that leaves memory unopened (_close_evicted).
            bump("level_build_kept_evicted_unopened", released)
        if prefetch_coordinator is not None:
            for _idx, tile in gone:
                prefetch_coordinator.release_live_tile(tile)
        return len(gone)

    def _note_trimmed_reopen(self, idx):
        """Under tc_lock, on X-Plane's open of a tile not in memory: count it
        when its kept tile was sent out to hold the budget not long ago."""
        trimmed = self.__dict__.get("_recently_trimmed")
        if not trimmed:
            return
        left_at = trimmed.pop(idx, None)
        if (
            left_at is not None
            and time.monotonic() - left_at <= self._TRIMMED_REOPEN_S
        ):
            bump("level_build_kept_trimmed_reopened")

    def _close_prefetch_tile(self, row, col, map_type, zoom):
        """Release a background lease and evict it unless live code owns it."""
        tile_id = self._to_tile_id(row, col, map_type, zoom)
        tile = None
        with self.tc_lock:
            current = self.tiles.get(tile_id)
            if current is None:
                return False
            current.refs -= 1
            if current.refs <= 0 and getattr(current, "_build_holds", 0) <= 0:
                tile = self.tiles.pop(tile_id, None)
        if tile is not None:
            if tile_completion_tracker is not None:
                tile_completion_tracker.stop_tracking(tile_id)
            # A kept tile a prefetch leased leaves here: out of the tally.
            _kept_tile_evicted(tile)
            tile.close()
            if prefetch_coordinator is not None:
                prefetch_coordinator.release_live_tile(tile)
        return True
    
    def is_tile_opened_by_xplane(self, row: int, col: int, map_type: str, zoom: int) -> bool:
        """
        Check if a tile is currently opened by X-Plane (has refs > 0).
        
        This is used by the prefetcher to skip tiles that X-Plane is already
        loading - the on-demand tile build logic will handle those.
        
        Returns:
            True if tile exists and has refs > 0 (being used by X-Plane)
            False if tile doesn't exist or has refs <= 0
        """
        tile_id = self._to_tile_id(row, col, map_type, zoom)
        with self.tc_lock:
            t = self.tiles.get(tile_id)
            if t and t.refs > 0:
                return True
        return False

# ============================================================
# Module-level cleanup helpers
# ============================================================

def shutdown():
    """Free network pools, worker threads and cached tiles to minimise RSS
    just before interpreter exit. Safe to call multiple times.
    
    Shutdown order:
    1. Spatial prefetcher (stop new prefetch requests)
    2. Predictive DDS (DDS builder, cache)
    3. ChunkGetter (background download threads)
    4. Cache writer executor
    5. Terrain indices
    6. TileCacher instances
    7. Stats batcher
    8. Process memory stats
    """
    global chunk_getter

    try:
        begin_shutdown("module shutdown")
    except Exception as _err:
        log.debug(f"Begin shutdown error: {_err}")

    # 1. Stop spatial prefetcher first (stop new prefetch requests)
    try:
        stop_prefetcher()
        log.debug("Spatial prefetcher stopped")
    except Exception as _err:
        log.debug(f"Prefetcher stop error: {_err}")

    # 2. Stop predictive DDS (DDS builder, cache)
    try:
        stop_predictive_dds()
        log.debug("Predictive DDS stopped")
    except Exception as _err:
        log.debug(f"Predictive DDS stop error: {_err}")

    # 3. Stop background download threads
    try:
        if chunk_getter is not None:
            chunk_getter.stop()
            chunk_getter = None
            log.debug("ChunkGetter stopped")
    except Exception as _err:
        log.debug(f"ChunkGetter stop error: {_err}")

    try:
        _close_http2_client()
    except Exception as _err:
        log.debug(f"HTTP/2 broker client stop error: {_err}")

    # 3b. No download is left to finish: count the unsettled ones.
    _settle_download_ledger(final=True)

    # 4. Shutdown cache writer executor
    try:
        shutdown_cache_writer()
        log.debug("Cache writer shutdown")
    except Exception as _err:
        log.debug(f"Cache writer shutdown error: {_err}")

    # 4b. Shutdown persistent progressive executor
    global _progressive_executor, _read_ahead_executor
    try:
        if _progressive_executor is not None:
            _progressive_executor.shutdown(wait=False)
            _progressive_executor = None
            log.debug("Progressive executor shutdown")
    except Exception as _err:
        log.debug(f"Progressive executor shutdown error: {_err}")

    try:
        if _read_ahead_executor is not None:
            _read_ahead_executor.shutdown(wait=False)
            _read_ahead_executor = None
            log.debug("Read-ahead executor shutdown")
    except Exception as _err:
        log.debug(f"Read-ahead executor shutdown error: {_err}")

    # 5. Clear terrain indices
    try:
        clear_terrain_indices()
        log.debug("Terrain indices cleared")
    except Exception as _err:
        log.debug(f"Clear terrain indices error: {_err}")

    # 6. Iterate over every TileCacher instance still alive and flush
    #    its caches.  We avoid importing autoortho_fuse to prevent cycles; instead
    #    we search the GC list.
    import gc
    for obj in gc.get_objects():
        try:
            if isinstance(obj, TileCacher):
                obj.stop()
                with obj.tc_lock:
                    for tile in list(obj.tiles.values()):
                        tile.close()
                    obj.tiles.clear()
        except Exception:
            # Ignore any edge-case failures during shutdown
            pass

    # 7. Stop stats batcher
    try:
        if stats_batcher:
            stats_batcher.stop()
            log.debug("Stats batcher stopped")
    except Exception:
        pass

    # 8. Clear process memory stats
    try:
        clear_process_memory_stat()
    except Exception:
        pass
    try:
        try:
            from autoortho.aostats import delete_stat
        except ImportError:
            from aostats import delete_stat
        for gauge in ("graphics_memory_bytes", "building_now", "prefetch_horizon_m",
                      "tile_radar", "load_ahead_waiting", "load_ahead_waiting_max",
                      "dds_cache_entries", "dds_cache_bytes"):
            delete_stat(f"{gauge}:{os.getpid()}")
    except Exception:
        pass

    log.info("autoortho.getortho shutdown complete")
