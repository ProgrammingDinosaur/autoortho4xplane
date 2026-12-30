"""Photogrammetry experiments. Importing this package starts no services."""

import sys

HELPER_SUFFIX = {"win32": ".dll", "linux": ".so", "darwin": ".dylib"}[sys.platform]

# The mount can check for a previous registration without loading the worker.
BUILDING_LAYER = "AutoOrtho Photo Building Exclusions"
LANDMARK_LAYER = "AutoOrtho Photo Landmark Exclusions"
BUILDING_BACKUPS = "AutoOrtho Building Backups"
