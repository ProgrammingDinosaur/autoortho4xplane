import os
import sys
import multiprocessing

# CRITICAL: Must be called before ANY other code when frozen with PyInstaller
# This handles the --multiprocessing-fork arguments that PyInstaller adds
if getattr(sys, 'frozen', False):
    multiprocessing.freeze_support()

# A mesh worker never imports Qt, aoconfig, the mount or its native library.
if os.environ.get("AO_RUN_MODE") == "photogrammetry" and __name__ == "__main__":
    if getattr(sys, "frozen", False):
        from photogrammetry.worker import main as _photo_main
    else:
        from autoortho.photogrammetry.worker import main as _photo_main
    sys.exit(_photo_main())

# The self-updater's helper process (see autoortho/updater/helper.py). It
# runs before config, logging, Qt and the native libraries are loaded, so it
# starts fast and holds no locks on the install it replaces.
if os.environ.get("AO_RUN_MODE") == "apply_update":
    try:
        from autoortho.updater.helper import main as _ao_update_main
    except ImportError:
        from updater.helper import main as _ao_update_main
    sys.exit(_ao_update_main())

# This gate precedes imports of mount setup, Qt and native libraries. The
# collector attaches from another process and can observe Windows fast-fail.
if sys.platform == "win32" and os.environ.get("AO_RUN_MODE") in ("mount_worker", "macfuse_worker"):
    if __package__:
        from .windows_crash import wait_for_collector, check_native_build
    else:
        from windows_crash import wait_for_collector, check_native_build
    wait_for_collector()
    check_native_build()
elif os.environ.get("AO_RUN_MODE") in ("mount_worker", "macfuse_worker"):
    if __package__:
        from .posix_crash import enable_worker_fault_logging
    else:
        from posix_crash import enable_worker_fault_logging
    enable_worker_fault_logging()

try:
    from autoortho.worker_modes import is_mount_worker_mode
except ImportError:
    from worker_modes import is_mount_worker_mode

if is_mount_worker_mode():
    try:
        from autoortho.mount_worker import main as _ao_worker_main
    except ImportError:
        from mount_worker import main as _ao_worker_main
    _ao_worker_main()
    os._exit(0)


import logging
import logging.handlers
import atexit, signal, threading
import platform
from pathlib import Path

# A multiprocessing child (a download broker, started with "spawn") imports
# this module again as "__mp_main__". The app's config, its Qt imports and
# its shutdown hooks are none of the child's business: importing them cost
# each broker about 70 MB (performance plan, item 5).
_MP_CHILD = __name__ == "__mp_main__"


def _load_config():
    try:
        from autoortho.aoconfig import CFG as config
    except ImportError:
        from aoconfig import CFG as config
    return config


# Handle imports for both frozen (PyInstaller) and direct Python execution
try:
    CFG = None if _MP_CHILD else _load_config()
except Exception as _cfg_err:
    # Config loading failed (e.g., permission error creating dirs on fresh install).
    # Log to stderr since logging isn't set up yet, then show a dialog on macOS.
    import traceback
    print(f"Fatal: Failed to load config: {_cfg_err}", file=sys.stderr)
    traceback.print_exc(file=sys.stderr)
    _log_path = os.path.join(os.path.expanduser("~"), ".autoortho-data", "logs", "autoortho.log")
    _msg = (
        "AutoOrtho failed to load configuration.\n\n"
        + str(_cfg_err)
        + "\n\nTry deleting ~/.autoortho and restarting."
    )
    try:
        if sys.platform == "darwin":
            import subprocess
            _apple_script = f'''
                display dialog "{_msg.replace('"', '\\"').replace(chr(10), '\\n')}" ¬
                with title "AutoOrtho Error" ¬
                buttons {{"OK"}} ¬
                default button "OK" ¬
                with icon stop
            '''
            subprocess.run(['osascript', '-e', _apple_script], capture_output=True)
    except Exception:
        pass
    sys.exit(1)

try:
    from autoortho.utils.constants import system_type
    from autoortho.utils.log_streams import rotating_file_handler, tolerant_console
except ImportError:
    from utils.constants import system_type
    from utils.log_streams import rotating_file_handler, tolerant_console

# Install crash handler EARLY, before any C extensions load
# This allows us to log C-level crashes (segfaults, access violations)
try:
    try:
        from autoortho.crash_handler import install_crash_handler
    except ImportError:
        from crash_handler import install_crash_handler
    install_crash_handler()
except Exception as e:
    # Don't fail if crash handler can't be installed
    print(f"Warning: Could not install crash handler: {e}", file=sys.stderr)

# ---------------------------------------------------------------------------
# Global cleanup hook – ensures we release worker threads, caches & C buffers
# ---------------------------------------------------------------------------

def _global_shutdown(signum=None, frame=None):
    """Run once on interpreter exit or termination signals to free memory.
    
    This function orchestrates the shutdown of all AutoOrtho subsystems:
    1. FlightTracker (Flask-SocketIO server + UDP listener)
    2. DatarefTracker (X-Plane UDP connection)
    3. TimeExclusionManager (background monitor)
    4. StatsBatcher (stats aggregation)
    5. getortho module (prefetcher, DDS builder, consolidator, workers)
    6. Any remaining non-daemon threads
    """
    if getattr(_global_shutdown, "_done", False):
        return
    _global_shutdown._done = True

    log = logging.getLogger(__name__)
    try:
        log.info("Shutdown requested. Draining background threads...")
        alive = threading.enumerate()
        # Report alive threads for diagnostics
        for t in alive:
            if t is threading.current_thread():
                continue
            log.debug(
                "Thread alive: name=%s ident=%s daemon=%s",
                t.name,
                t.ident,
                t.daemon,
            )
    except Exception:
        pass

    # 1. Stop FlightTracker Flask-SocketIO server first (longest to shutdown)
    try:
        try:
            from autoortho import flighttrack
        except ImportError:
            import flighttrack
        # Shutdown the Flask-SocketIO server
        if hasattr(flighttrack, 'shutdown_server'):
            flighttrack.shutdown_server()
        # Stop the UDP listener thread
        flighttrack.ft.stop()
        log.debug("FlightTracker stopped")
    except Exception as e:
        log.debug(f"FlightTracker shutdown error: {e}")

    # 2. Stop DatarefTracker
    try:
        try:
            from autoortho.datareftrack import dt
        except ImportError:
            from datareftrack import dt
        dt.stop()
        log.debug("DatarefTracker stopped")
    except Exception as e:
        log.debug(f"DatarefTracker shutdown error: {e}")

    # 3. Stop TimeExclusionManager
    try:
        try:
            from autoortho.time_exclusion import time_exclusion_manager
        except ImportError:
            from time_exclusion import time_exclusion_manager
        time_exclusion_manager.stop()
        log.debug("TimeExclusionManager stopped")
    except Exception as e:
        log.debug(f"TimeExclusionManager shutdown error: {e}")

    # 4. Stop stats batcher early to prevent errors during other shutdowns
    try:
        try:
            from autoortho.getortho import stats_batcher
        except ImportError:
            from getortho import stats_batcher
        if stats_batcher:
            stats_batcher.stop()
            log.debug("StatsBatcher stopped")
    except Exception as e:
        log.debug(f"StatsBatcher shutdown error: {e}")

    # 5. Call getortho shutdown (handles prefetcher, DDS builder, consolidator, etc.)
    try:
        try:
            from autoortho.getortho import shutdown as _go_shutdown
        except ImportError:
            from getortho import shutdown as _go_shutdown
        _go_shutdown()
        log.debug("getortho shutdown complete")
    except Exception as e:
        log.debug(f"getortho shutdown error: {e}")

    # 6. Report remaining alive threads
    try:
        alive = threading.enumerate()
        for t in alive:
            if t is threading.current_thread():
                continue
            log.debug(
                "Thread still alive after shutdown: name=%s daemon=%s",
                t.name,
                t.daemon,
            )
    except Exception:
        pass

    # 7. Join remaining non-daemon threads (best effort)
    try:
        for t in threading.enumerate():
            if t is threading.current_thread() or t.daemon:
                continue
            try:
                t.join(timeout=2)
            except Exception:
                pass
    except Exception:
        pass

    # 8. Force exit if stubborn threads (like Flask server) won't terminate
    # This applies to all platforms, not just macOS
    try:
        remaining = [
            t for t in threading.enumerate()
            if t is not threading.current_thread()
        ]
        non_daemons = [t for t in remaining if not t.daemon]
        if non_daemons:
            log.warning(
                "Force exiting; non-daemon threads still alive: %s",
                [t.name for t in non_daemons],
            )
            os._exit(0)
    except Exception:
        pass
    
    # Final fallback - force exit after cleanup
    os._exit(0)


# Register the hooks as early as possible (not in a multiprocessing child:
# a broker that exits must not run the app's shutdown).
if not _MP_CHILD:
    atexit.register(_global_shutdown)
    for _sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(_sig, _global_shutdown)
        except Exception:
            # Signals may not be available on some platforms (e.g., Windows < py3.8)
            pass


def _log_backup_count():
    """Rotated log files kept beside autoortho.log (5). Internal: the
    benchmark harness keeps more (AO_LOG_BACKUP_COUNT), so a two-hour run at
    DEBUG keeps its first file, where the session starts."""
    try:
        return max(1, min(100, int(os.environ.get("AO_LOG_BACKUP_COUNT", "5"))))
    except ValueError:
        return 5


def setuplogs():
    log_dir = os.path.join(os.path.expanduser("~"), ".autoortho-data", "logs")
    if not os.path.isdir(log_dir):
        os.makedirs(log_dir)

    # Get log levels from config
    file_log_level_str = getattr(CFG.general, 'file_log_level', 'DEBUG').upper()
    console_log_level_str = getattr(CFG.general, 'console_log_level', 'INFO').upper()
    
    # Override with AO_DEBUG environment variable if set (for development)
    if os.environ.get('AO_DEBUG'):
        file_log_level_str = 'DEBUG'
        console_log_level_str = 'DEBUG'
    
    # Convert to logging levels
    file_log_level = getattr(logging, file_log_level_str, logging.DEBUG)
    console_log_level = getattr(logging, console_log_level_str, logging.INFO)
    
    # Set root logger to the minimum level so all messages can flow through
    root_level = min(file_log_level, console_log_level)
    
    # Create formatters
    file_formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )
    console_formatter = logging.Formatter(
        '%(asctime)s - %(levelname)s - %(message)s',
        datefmt='%H:%M:%S'
    )
    
    # Create file handler with its own level
    file_handler = rotating_file_handler(
        os.path.join(log_dir, "autoortho.log"),
        max_bytes=10485760,
        backup_count=_log_backup_count(),
    )
    file_handler.setLevel(file_log_level)
    file_handler.setFormatter(file_formatter)
    
    # Create console handler with its own level (only if stdout exists)
    handlers = [file_handler]
    if sys.stdout is not None:
        console_handler = logging.StreamHandler(tolerant_console(sys.stderr))
        console_handler.setLevel(console_log_level)
        console_handler.setFormatter(console_formatter)
        handlers.append(console_handler)
    
    # Configure logging
    logging.basicConfig(
        level=root_level,
        handlers=handlers
    )
    
    log = logging.getLogger(__name__)
    log.info(f"Setup logs: {log_dir}")
    log.info(f"File log level: {file_log_level_str}, Console log level: {console_log_level_str}")


# Leave Linux CA discovery to the HTTP clients (certifi by default). HTTPX
# treats SSL_CERT_DIR as an override, and /etc/ssl/certs is not a usable
# OpenSSL hashed CA directory on every distribution, including Fedora.
# Explicit user SSL_CERT_FILE / SSL_CERT_DIR settings are left untouched.
try:
    if system_type == "darwin":
        # Try to find bundled certifi CA bundle for PyInstaller builds
        # Check multiple possible locations
        possible_paths = []
        
        if getattr(sys, 'frozen', False):
            # PyInstaller bundle - check relative to executable
            exe_dir = Path(sys.executable).resolve().parent
            possible_paths.append(exe_dir / "certifi" / "cacert.pem")
            # Also check in _MEIPASS (PyInstaller temp directory)
            if hasattr(sys, '_MEIPASS'):
                possible_paths.append(Path(sys._MEIPASS) / "certifi" / "cacert.pem")
        
        # Try .app bundle location
        if ".app" in sys.argv[0]:
            macos_dir = Path(sys.argv[0]).resolve().parents[0]
            possible_paths.append(macos_dir / "certifi" / "cacert.pem")
        
        for pem in possible_paths:
            if pem.exists():
                os.environ.setdefault("SSL_CERT_FILE", str(pem))
                break
except Exception:
    pass

# Handle imports for both frozen (PyInstaller) and direct Python execution
if not _MP_CHILD:
    try:
        from autoortho import autoortho
    except ImportError:
        import autoortho

if __name__ == "__main__":
    try:
        setuplogs()
        autoortho.main()
    except Exception as _fatal_err:
        import traceback
        logging.getLogger(__name__).exception("Fatal error during startup: %s", _fatal_err)
        log_path = os.path.join(os.path.expanduser("~"), ".autoortho-data", "logs", "autoortho.log")
        msg = (
            "AutoOrtho failed to start.\n\n"
            + str(_fatal_err)
            + "\n\nSee log for details:\n"
            + log_path
        )
        try:
            if os.name == "nt":
                import ctypes
                ctypes.windll.user32.MessageBoxW(None, msg, "AutoOrtho Error", 0x00000010)
            elif system_type == "darwin":
                # Use osascript to show a native macOS dialog
                import subprocess
                apple_script = f'''
                    display dialog "{msg.replace('"', '\\"').replace(chr(10), '\\n')}" ¬
                    with title "AutoOrtho Error" ¬
                    buttons {{"OK"}} ¬
                    default button "OK" ¬
                    with icon stop
                '''
                subprocess.run(['osascript', '-e', apple_script], capture_output=True)
        except Exception:
            pass
