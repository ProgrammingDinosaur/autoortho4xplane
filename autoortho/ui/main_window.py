#!/usr/bin/env python

"""Qt application controller and compatibility bindings."""

import os
import sys
import shutil
import pathlib
import dataclasses
import threading
import time
import logging
import webbrowser
from packaging import version

# Handle imports for both package and direct Python execution without importing
# autoortho.py while this module is still being initialized.
if __package__ and __package__.startswith("autoortho."):
    import autoortho.utils.resources_rc
    from autoortho.utils.constants import MAPTYPES, system_type
    from autoortho.utils.mappers import map_kubilus_region_to_simheaven_region
    from autoortho.utils.dsf_utils import DsfUtils, dsf_utils
    from autoortho.utils.mount_utils import cleanup_mountpoint, safe_ismount
    from autoortho.ui import cache_actions
    from autoortho.cache_budget import from_config as cache_budget
    from autoortho.utils.cache_cleanup import (
        Scope,
        delete_all_cache_contents,
        remove_stale_temp_files,
    )
    from autoortho.utils.dynamic_zoom import DynamicZoomManager, BASE_ALTITUDE_FT
    from autoortho.utils.custom_map import (
        discover_dsf_tiles,
        get_custom_map_config,
    )
    from autoortho.utils.simbrief_flight import simbrief_flight_manager
    from autoortho.ui.config_validation import (
        ConfigurationInput,
        ValidationIssue,
        ValidationSeverity,
        validate_configuration,
    )
    from autoortho.ui.runtime_state import RuntimeState
    from autoortho.ui.settings_session import SettingsSession
    from autoortho.ui.task_manager import TaskManager, TaskPanel
    from autoortho.ui.task_models import TaskState, TaskType
    from autoortho.ui.readiness import (
        ReadinessCheck,
        ReadinessStatus,
        SceneryChoice,
        build_readiness,
        format_bytes,
        free_space_bytes,
        infer_setup_complete,
        package_storage_requirements,
        recursive_directory_usage_bytes,
    )
    from autoortho.ui.setup_wizard import SetupWizard
    from autoortho.ui.dialogs.installation_dialog import (
        InstallationDialog,
        InstallationReview,
    )
    from autoortho.ui.dialogs.roughness_dialog import RoughnessValueDialog
    from autoortho.ui.dialogs.release_notes_dialog import ReleaseNotesDialog
    from autoortho.ui.widgets.scenery_patches import SceneryPatchesWidget
    from autoortho.ui.shell import ApplicationShell
    from autoortho.ui.pages.scenery_page import SceneryLibraryPage
    from autoortho import cache_inventory, region_adopt, stream_seasons, tile_stream
    from autoortho.ui.widgets.stream_panel import CHOOSE_URL, set_title
    from autoortho.ui.pages.settings_page import SettingsPage
    from autoortho.ui.pages.expert_settings_page import ExpertSettingsPage
    from autoortho.ui.widgets.target_cost_panel import TargetCostPanel
    from autoortho.ui.widgets.mirror import mirror
    from autoortho.ui.widgets.notice_bar import Notice
    from autoortho.settings_registry import parse_value
    from autoortho.ui.pages.essentials_page import EssentialsPage
    from autoortho.ui.pages.tuning_page import TuningPage
    from autoortho import governor as governor_module
    from autoortho import home_snapshot as home_snapshot_module
    from autoortho import wait_policy
    from autoortho.ui.widgets.limits_editor import LimitsEditor
    from autoortho.ui.widgets.connection_test_panel import ConnectionTestPanel
    from autoortho import guards, hardware
    from autoortho import limits as limits_module
    from autoortho.ui.pages.flight_plan_page import FlightPlanPage
    from autoortho.ui.widgets.custom_map_editor import CACHE_VIEW, CustomMapEditor
    from autoortho.ui.pages.diagnostics_page import DiagnosticsPage
    from autoortho.ui.dynamic_zoom_editor import DynamicZoomEditor, PRESETS
    from autoortho.ui.theme import (
        THEME,
        announce_accessible,
        apply_theme,
        repolish,
    )
    from autoortho.ui.service_worker import ServiceWorker
    from autoortho.ui.services import (
        CatalogService,
        ConfigurationService,
        ReadinessService,
        StorageService,
    )
    from autoortho import downloader
    from autoortho.version import __version__
    from autoortho import worker_restart
    from autoortho.updater.assets import KIND_NSIS
    from autoortho.updater.releases import (
        CHANNEL_RC,
        CHANNEL_STABLE,
        normalize_channel,
        releases_page,
    )
    from autoortho.updater.service import UpdateManager
    from autoortho.updater.versions import parse_version as parse_update_version
else:
    import utils.resources_rc
    from utils.constants import MAPTYPES, system_type
    from utils.mappers import map_kubilus_region_to_simheaven_region
    from utils.dsf_utils import DsfUtils, dsf_utils
    from utils.mount_utils import cleanup_mountpoint, safe_ismount
    from ui import cache_actions
    from cache_budget import from_config as cache_budget
    from utils.cache_cleanup import (
        Scope,
        delete_all_cache_contents,
        remove_stale_temp_files,
    )
    from utils.dynamic_zoom import DynamicZoomManager, BASE_ALTITUDE_FT
    from utils.custom_map import discover_dsf_tiles, get_custom_map_config
    from utils.simbrief_flight import simbrief_flight_manager
    from ui.config_validation import (
        ConfigurationInput,
        ValidationIssue,
        ValidationSeverity,
        validate_configuration,
    )
    from ui.runtime_state import RuntimeState
    from ui.settings_session import SettingsSession
    from ui.task_manager import TaskManager, TaskPanel
    from ui.task_models import TaskState, TaskType
    from ui.readiness import (
        ReadinessCheck,
        ReadinessStatus,
        SceneryChoice,
        build_readiness,
        format_bytes,
        free_space_bytes,
        infer_setup_complete,
        package_storage_requirements,
        recursive_directory_usage_bytes,
    )
    from ui.setup_wizard import SetupWizard
    from ui.dialogs.installation_dialog import (
        InstallationDialog,
        InstallationReview,
    )
    from ui.dialogs.roughness_dialog import RoughnessValueDialog
    from ui.dialogs.release_notes_dialog import ReleaseNotesDialog
    from ui.widgets.scenery_patches import SceneryPatchesWidget
    from ui.shell import ApplicationShell
    from ui.pages.scenery_page import SceneryLibraryPage
    import cache_inventory
    import region_adopt
    import stream_seasons
    import tile_stream
    from ui.widgets.stream_panel import CHOOSE_URL, set_title
    from ui.pages.settings_page import SettingsPage
    from ui.pages.expert_settings_page import ExpertSettingsPage
    from ui.widgets.target_cost_panel import TargetCostPanel
    from ui.widgets.mirror import mirror
    from ui.widgets.notice_bar import Notice
    from settings_registry import parse_value
    from ui.pages.essentials_page import EssentialsPage
    from ui.pages.tuning_page import TuningPage
    import governor as governor_module
    import home_snapshot as home_snapshot_module
    import wait_policy
    from ui.widgets.limits_editor import LimitsEditor
    from ui.widgets.connection_test_panel import ConnectionTestPanel
    import guards
    import hardware
    import limits as limits_module
    from ui.pages.flight_plan_page import FlightPlanPage
    from ui.widgets.custom_map_editor import CACHE_VIEW, CustomMapEditor
    from ui.pages.diagnostics_page import DiagnosticsPage
    from ui.dynamic_zoom_editor import DynamicZoomEditor, PRESETS
    from ui.theme import (
        THEME,
        announce_accessible,
        apply_theme,
        repolish,
    )
    from ui.service_worker import ServiceWorker
    from ui.services import (
        CatalogService,
        ConfigurationService,
        ReadinessService,
        StorageService,
    )
    import downloader
    from version import __version__
    import worker_restart
    from updater.assets import KIND_NSIS
    from updater.releases import (
        CHANNEL_RC,
        CHANNEL_STABLE,
        normalize_channel,
        releases_page,
    )
    from updater.service import UpdateManager
    from updater.versions import parse_version as parse_update_version

from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QTabWidget, QPushButton, QLabel, QLineEdit, QCheckBox, QComboBox,
    QSlider, QTextEdit, QFileDialog, QMessageBox, QScrollArea,
    QSplashScreen, QGroupBox, QProgressBar, QStatusBar, QFrame, QSpinBox, QDoubleSpinBox,
    QColorDialog, QRadioButton, QMenu, QStyle,
    QDialog, QApplication, QAbstractSlider, QAbstractSpinBox, QSystemTrayIcon
)
from PySide6.QtCore import (
    Qt, Signal, QTimer, QSize, QPoint, QObject, QEvent
)
from PySide6.QtGui import (
    QPixmap, QIcon, QColor, QWheelEvent, QCursor, QKeySequence, QShortcut
)

log = logging.getLogger(__name__)

# Task updates within this window share one Scenery Library / Home refresh.
TASK_VIEWS_REFRESH_MS = 250

if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
    CUR_PATH = os.path.join(sys._MEIPASS, 'autoortho')
else:
    CUR_PATH = os.path.dirname(
        os.path.dirname(os.path.realpath(__file__))
    )










if __package__ and __package__.startswith("autoortho."):
    from autoortho.ui.dialogs.dynamic_zoom_dialog import (
        DynamicZoomDialog as QualityStepsDialog,
    )
    from autoortho.ui.widgets import (
        ModernSlider,
        ModernSpinBox,
        QTextEditLogger,
        StyledButton,
    )
    from autoortho.ui.workers import (
        AddRoughnessWorker,
        AddSeasonsWorker,
        CacheCleanupWorker,
        MountControlWorker,
        RestoreDefaultDsfsWorker,
        RestoreRoughnessWorker,
        SceneryDownloadWorker,
        SceneryUninstallWorker,
        SimBriefFetchWorker,
        StorageScanWorker,
        UpdateCheckWorker,
        UpdatePrepareWorker,
    )
else:
    from ui.dialogs.dynamic_zoom_dialog import (
        DynamicZoomDialog as QualityStepsDialog,
    )
    from ui.widgets import (
        ModernSlider,
        ModernSpinBox,
        QTextEditLogger,
        StyledButton,
    )
    from ui.workers import (
        AddRoughnessWorker,
        AddSeasonsWorker,
        CacheCleanupWorker,
        MountControlWorker,
        RestoreDefaultDsfsWorker,
        RestoreRoughnessWorker,
        SceneryDownloadWorker,
        SceneryUninstallWorker,
        SimBriefFetchWorker,
        StorageScanWorker,
        UpdateCheckWorker,
        UpdatePrepareWorker,
    )


class ConfigUI(QMainWindow):
    """Main configuration UI window using PyQt6"""

    SETTINGS_WIDGET_ATTRS = (
        "protect_sim_fps_check",
        "allow_texture_cap_check",
        "scenery_path_edit",
        "xplane_path_edit",
        "cache_dir_edit",
        "lt_cache_dir_edit",
        "download_dir_edit",
        "showconfig_check",
        "maptype_combo",
        "simheaven_compat_check",
        "using_custom_tiles_check",
        "simbrief_userid_edit",
        "simbrief_use_flight_data_check",
        "simbrief_consideration_radius_spin",
        "simbrief_deviation_threshold_spin",
        "simbrief_prefetch_parked_check",
        "noclean_check",
        "max_download_workers_spin",
        "storage_safety_margin_spin",
        "seasons_convert_workers_slider",
        "compress_dsf_check",
        "mem_cache_slider",
        "file_cache_slider",
        "auto_clean_cache_check",
        "chunk_store_check",
        "native_direct_reads_check",
        "native_open_check",
        "partial_direct_reads_check",
        "provider_broker_autoscale_check",
        "min_zoom_slider",
        "max_zoom_mode_combo",
        "max_zoom_slider",
        "max_zoom_near_airports_slider",
        "texture_wait_policy_combo",
        "band_wait_slider",
        "near_wait_slider",
        "fallback_level_combo",
        "fallback_extends_budget_check",
        "fallback_timeout_slider",
        "native_partial_allow_incomplete_check",
        "persist_partial_dds_cache_check",
        "prefetch_enabled_check",
        "prefetch_quality_mode_combo",
        "prefetch_quality_grace_spinbox",
        "strict_target_deadline_spinbox",
        "prefetch_lookahead_slider",
        "prefetch_interval_slider",
        "prefetch_max_chunks_slider",
        "prefetch_admission_burst_spinbox",
        "prefetch_radius_slider",
        "predictive_dds_enabled_check",
        "build_ahead_levels_check",
        "predictive_interval_slider",
        "background_workers_slider",
        "predictive_use_fallbacks_check",
        "pipeline_mode_combo",
        "live_concurrency_slider",
        "buffer_pool_slider",
        "provider_inflight_spinbox",
        "provider_connections_spinbox",
        "download_dispatch_workers_spinbox",
        "provider_queue_timeout_spinbox",
        "provider_adaptive_check",
        "provider_controller_v2_check",
        "provider_initial_concurrency_spinbox",
        "provider_decrease_factor_spinbox",
        "provider_cooldown_spinbox",
        "live_tile_admission_spinbox",
        "tile_image_cache_mb_spinbox",
        "fetch_threads_spinbox",
        "seasons_enabled_check",
        "spr_sat_slider",
        "sum_sat_slider",
        "fal_sat_slider",
        "win_sat_slider",
        "compressor_combo",
        "format_combo",
        "gui_check",
        "hide_check",
        "update_check_check",
        "update_channel_combo",
        "update_auto_download_check",
        "console_log_level_combo",
        "file_log_level_combo",
        "performance_profiling_check",
        "performance_sample_interval_spin",
        "performance_checkpoint_interval_spin",
        "python_allocation_tracing_check",
        "threading_check",
        "winfsp_check",
        "webui_port_edit",
        "xplane_udp_port_edit",
        "time_exclusion_enabled_check",
        "time_exclusion_default_check",
        "sun_night_threshold_spin",
        "sun_day_threshold_spin",
    )
    RESTART_REQUIRED_SETTINGS = {
        "photo_enabled",
        "photo_auto_buildings",
        "photo_hide_roads",
        "photo_cache_gb",
        "expert_settings",
        "scenery_path_edit",
        "xplane_path_edit",
        "cache_dir_edit",
        "lt_cache_dir_edit",
        "download_dir_edit",
        "using_custom_tiles_check",
        "max_download_workers_spin",
        "seasons_convert_workers_slider",
        "compress_dsf_check",
        "mem_cache_slider",
        "file_cache_slider",
        "min_zoom_slider",
        "max_zoom_mode_combo",
        "max_zoom_slider",
        "max_zoom_near_airports_slider",
        "fallback_level_combo",
        "fallback_extends_budget_check",
        "fallback_timeout_slider",
        "native_partial_allow_incomplete_check",
        "chunk_store_check",
        "native_direct_reads_check",
        "native_open_check",
        "partial_direct_reads_check",
        "provider_broker_autoscale_check",
        "persist_partial_dds_cache_check",
        "prefetch_enabled_check",
        "prefetch_quality_mode_combo",
        "prefetch_quality_grace_spinbox",
        "strict_target_deadline_spinbox",
        "prefetch_lookahead_slider",
        "prefetch_interval_slider",
        "prefetch_max_chunks_slider",
        "prefetch_admission_burst_spinbox",
        "prefetch_radius_slider",
        "predictive_dds_enabled_check",
        "build_ahead_levels_check",
        "predictive_interval_slider",
        "background_workers_slider",
        "predictive_use_fallbacks_check",
        "pipeline_mode_combo",
        "live_concurrency_slider",
        "buffer_pool_slider",
        "provider_inflight_spinbox",
        "provider_connections_spinbox",
        "download_dispatch_workers_spinbox",
        "provider_queue_timeout_spinbox",
        "provider_adaptive_check",
        "provider_controller_v2_check",
        "provider_initial_concurrency_spinbox",
        "provider_decrease_factor_spinbox",
        "provider_cooldown_spinbox",
        "live_tile_admission_spinbox",
        "tile_image_cache_mb_spinbox",
        "fetch_threads_spinbox",
        "seasons_enabled_check",
        "spr_sat_slider",
        "sum_sat_slider",
        "fal_sat_slider",
        "win_sat_slider",
        "compressor_combo",
        "format_combo",
        "performance_profiling_check",
        "performance_sample_interval_spin",
        "performance_checkpoint_interval_spin",
        "python_allocation_tracing_check",
        "threading_check",
        "winfsp_check",
        "webui_port_edit",
        "xplane_udp_port_edit",
        "time_exclusion_enabled_check",
        "time_exclusion_default_check",
        "sun_night_threshold_spin",
        "sun_day_threshold_spin",
        "dynamic_zoom_steps",
        "missing_color",
    }
    # Settings a dedicated control already edits. The Expert settings table
    # shows them read-only so two controls never disagree about one value.
    # tests/test_expert_settings_page.py checks this against every
    # "self.cfg.<section>.<key> =" assignment in this module.
    WIDGET_BOUND_SETTINGS = frozenset({
        "photogrammetry.enabled",
        "photogrammetry.show_models",
        "photogrammetry.auto_buildings",
        "photogrammetry.hide_roads",
        "photogrammetry.quality",
        "photogrammetry.near_m",
        "photogrammetry.far_m",
        "photogrammetry.max_level",
        "photogrammetry.max_cells",
        "photogrammetry.graphics_budget_mb",
        "photogrammetry.storage_gb",
        "photogrammetry.cache_gb",
        "photogrammetry.max_mbps",
        "autoortho.background_builder_workers",
        "autoortho.buffer_pool_size",
        "autoortho.download_dispatch_workers",
        "autoortho.dynamic_zoom_steps",
        "autoortho.fallback_extends_budget",
        "autoortho.fallback_level",
        "autoortho.fallback_timeout",
        "autoortho.fetch_threads",
        "autoortho.live_builder_concurrency",
        "autoortho.live_tile_admission",
        "autoortho.maptype_override",
        "autoortho.max_zoom",
        "autoortho.max_zoom_mode",
        "autoortho.max_zoom_near_airports",
        "autoortho.missing_color",
        "autoortho.native_partial_allow_incomplete",
        "autoortho.persist_partial_dds_cache",
        "autoortho.pipeline_mode",
        "autoortho.predictive_dds_build_interval_ms",
        "autoortho.predictive_dds_enabled",
        "autoortho.predictive_dds_use_fallbacks",
        "autoortho.prefetch_admission_burst",
        "autoortho.prefetch_enabled",
        "autoortho.prefetch_interval",
        "autoortho.prefetch_lookahead",
        "autoortho.prefetch_max_chunks",
        "autoortho.prefetch_quality_grace_sec",
        "autoortho.prefetch_quality_mode",
        "autoortho.prefetch_radius_nm",
        "autoortho.provider_adaptive_concurrency",
        "autoortho.provider_adaptive_controller_v2",
        "autoortho.provider_max_connections",
        "autoortho.provider_max_in_flight",
        "autoortho.provider_origin_cooldown_seconds",
        "autoortho.provider_origin_decrease_factor",
        "autoortho.provider_origin_initial_concurrency",
        "autoortho.provider_queue_timeout",
        "autoortho.simheaven_compat",
        "autoortho.strict_target_deadline_sec",
        "autoortho.tile_image_cache_mb",
        "autoortho.using_custom_tiles",
        "cache.auto_clean_cache",
        "cache.chunk_store",
        "streaming.native_direct_reads",
        "streaming.native_open",
        "streaming.build_ahead_levels",
        "streaming.partial_direct_reads",
        "autoortho.provider_broker_autoscale",
        "cache.cache_mem_limit",
        "cache.file_cache_size",
        "diagnostics.checkpoint_interval_seconds",
        "diagnostics.performance_profiling",
        "diagnostics.python_allocation_tracing",
        "diagnostics.sample_interval_seconds",
        "flightdata.webui_port",
        "flightdata.xplane_udp_port",
        "fuse.threading",
        "general.console_log_level",
        "general.file_log_level",
        "general.hide",
        "general.update_auto_download",
        "general.update_channel",
        "general.update_check",
        "paths.cache_dir",
        "paths.download_dir",
        "paths.long_term_cache_dir",
        "paths.scenery_path",
        "paths.xplane_path",
        "pydds.compressor",
        "pydds.format",
        "scenery.max_download_workers",
        "scenery.noclean",
        "scenery.storage_safety_margin_gb",
        "seasons.compress_dsf",
        "seasons.enabled",
        "seasons.fal_saturation",
        "seasons.seasons_convert_workers",
        "seasons.spr_saturation",
        "seasons.sum_saturation",
        "seasons.win_saturation",
        "simbrief.prefetch_while_parked",
        "simbrief.route_consideration_radius_nm",
        "simbrief.route_deviation_threshold_nm",
        "simbrief.use_flight_data",
        "governor.mode",
        "limits.ram_gb",
        "limits.vram_gb",
        "limits.bandwidth_mbps",
        "limits.cpu_cores",
        "limits.protect_sim_fps",
        "governor.allow_texture_cap",
        "streaming.band_max_wait_seconds",
        "streaming.near_wait_seconds",
        "streaming.texture_wait_policy",
        "simbrief.userid",
        "time_exclusion.default_to_exclusion",
        "time_exclusion.enabled",
        "time_exclusion.sun_day_threshold",
        "time_exclusion.sun_night_threshold",
        "windows.prefer_winfsp",
    })

    @staticmethod
    def _publish_simbrief_to_workers(data, enabled=None):
        try:
            if __package__ and __package__.startswith("autoortho."):
                from autoortho import aostats
            else:
                import aostats
            snapshot = None
            if data:
                snapshot = {
                    "origin": dict(data.get("origin", {})),
                    "destination": dict(data.get("destination", {})),
                    "general": {
                        "initial_altitude": data.get("general", {}).get(
                            "initial_altitude", 0
                        )
                    },
                    "navlog": {
                        "fix": list(
                            data.get("navlog", {}).get("fix", [])
                        )[:512]
                    },
                }
            aostats.set_stat("simbrief_route_snapshot", snapshot)
            aostats.set_stat(
                "simbrief_route_generation", int(time.time() * 1000)
            )
            if enabled is not None:
                aostats.set_stat(
                    "simbrief_route_enabled", bool(enabled)
                )
        except Exception:
            log.exception("Could not publish SimBrief route to mount workers")

    status_update = Signal(str)
    log_update = Signal(str)
    show_error = Signal(str)
    hardware_detected = Signal()
    # Home's snapshot, once a second (home_snapshot.build).
    home_snapshot_ready = Signal(object)
    _adopt_progress = Signal(str, int, int)   # region, files done, total
    _seasons_progress = Signal(int, int)      # tiles done, total

    def __init__(self, cfg, *args, **kwargs):
        super().__init__()
        self.cfg = cfg
        self.ready = threading.Event()
        self.ready.clear()
        self.system = system_type

        self.dl = downloader.OrthoManager(
            self.cfg.paths.scenery_path,
            self.cfg.paths.download_dir,
            noclean=self.cfg.scenery.noclean
        )
        self.catalog_service = CatalogService(self.dl)
        self.configuration_service = ConfigurationService(self.cfg)
        self.readiness_service = ReadinessService()
        self.storage_service = StorageService()
        self.catalog_worker = None
        self.readiness_worker = None
        self.setup_inference_worker = None
        self.install_preflight_workers = {}

        self.running = False
        self.warnings = []
        self.errors = []
        self.show_errs = []

        # Download management
        self.download_workers = {}
        self.download_progress = {}
        self.uninstall_workers = {}
        self.add_seasons_workers = {}
        self.add_seasons_queue = []  # queue of region_id/package_name waiting to run add seasons
        self.add_seasons_current = None  # currently processing region_id/package_name
        self.restore_default_dsfs_workers = {}
        self.reapply_after_restore = set()
        self.installed_package_names = []
        self.simheaven_config_changed_session = False
        self.installed_packages = []
        self.cache_thread = None
        self._closing = False
        self._shutdown_in_progress = False
        self._ready_to_close = False
        if sys.platform == "darwin":
            # Clicking the Dock icon activates the app but Qt does not show a
            # hidden window; bring it back the way Mac users expect.
            app = QApplication.instance()
            if app is not None:
                app.applicationStateChanged.connect(self._on_app_state_changed)
        self.runtime_state = RuntimeState.STOPPED
        self.mount_control_worker = None
        self._stop_target_state = RuntimeState.STOPPED
        self._runtime_error_message = ""
        self._close_after_stop = False
        self._restoring_settings = False
        self._settings_tracking_ready = False
        self._restart_pending = False
        self._latest_update_url = ""
        self._latest_update_version = ""
        self._update_check_manual = False
        self._update_worker = None
        self._update_manager = None
        self._update_offer = None
        self._update_ui_state = ""
        self._prepared_update = None
        self._update_prepare_worker = None
        self._update_progress_percent = None
        self._update_handover = None
        self._update_close_confirmed = False
        self._settings_observe_scheduled = False
        self._setup_wizard_checked = False
        self.phase3_active = False
        self.current_readiness = None
        self._readiness_signature = None
        self._start_requested_after_readiness = False
        self.storage_scan_worker = None
        self.task_manager = TaskManager(self)
        self.settings_session = SettingsSession(
            self.RESTART_REQUIRED_SETTINGS,
            self,
        )

        # Set up logging handler for UI (must be None before init_ui is called)
        self.ui_log_handler = None

        # Setup UI
        self.init_ui()

        # Connect signals
        self.status_update.connect(self.update_status_bar)
        self.log_update.connect(self.append_log)
        self.show_error.connect(self.display_error)

        self.mount_monitor_timer = QTimer(self)
        self.mount_monitor_timer.setInterval(1000)
        self.mount_monitor_timer.timeout.connect(self._check_mount_workers)
        self._set_runtime_state(RuntimeState.STOPPED)
        self._initialize_settings_session()
        self.readiness_timer = QTimer(self)
        self.readiness_timer.setSingleShot(True)
        self.readiness_timer.setInterval(300)
        self.readiness_timer.timeout.connect(
            self._start_readiness_checks_async
        )
        for edit in (
            self.xplane_path_edit,
            self.scenery_path_edit,
            self.cache_dir_edit,
            self.lt_cache_dir_edit,
            self.download_dir_edit,
        ):
            edit.textChanged.connect(self._schedule_readiness_checks)
        self._start_readiness_checks_async()

        self.ready.set()

        # Report a just-finished update (and confirm to the update helper
        # that this version starts), then check for a newer one.
        try:
            QTimer.singleShot(0, self._run_update_startup)
            QTimer.singleShot(250, self.start_update_check)
        except Exception:
            pass

    def init_ui(self):
        """Initialize the user interface"""
        self.setWindowTitle(f'AutoOrtho ver {__version__}')
        width = int(getattr(self.cfg.general, "window_width", 1100))
        height = int(getattr(self.cfg.general, "window_height", 760))
        x = int(getattr(self.cfg.general, "window_x", 100))
        y = int(getattr(self.cfg.general, "window_y", 100))
        on_screen = any(
            screen.availableGeometry().contains(QPoint(x, y))
            for screen in QApplication.screens()
        )
        self.setGeometry(
            x if on_screen else 100,
            y if on_screen else 100,
            max(900, width),
            max(650, height),
        )

        # Set application style
        self.setStyleSheet("""
            QMainWindow {
                background-color: #1E1E1E;
            }
            QWidget {
                background-color: #1E1E1E;
                color: #E0E0E0;
                font-family: 'Segoe UI', Arial, sans-serif;
                font-size: 13px;
            }
            QTabWidget::pane {
                border: 1px solid #3A3A3A;
                background-color: #2A2A2A;
                border-radius: 4px;
            }
            QTabBar::tab {
                background-color: #2A2A2A;
                color: #999;
                padding: 8px 16px;
                margin-right: 2px;
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
            }
            QTabBar::tab:selected {
                background-color: #3A3A3A;
                color: #ffffff;
                font-weight: bold;
            }
            QTabBar::tab:hover {
                background-color: #3A3A3A;
                color: #E0E0E0;
            }
            QLineEdit {
                background-color: #3A3A3A;
                border: 1px solid #555;
                padding: 6px;
                border-radius: 4px;
                color: white;
            }
            QLineEdit:focus {
                border-color: #1d71d1;
            }
            QLineEdit[validationError="true"] {
                border: 1px solid #d9534f;
            }
            QTextEdit {
                background-color: #2A2A2A;
                border: 1px solid #3A3A3A;
                border-radius: 4px;
                padding: 4px;
                color: #E0E0E0;
                font-family: 'Consolas', 'Courier New', monospace;
            }
            QCheckBox {
                spacing: 8px;
            }
            QCheckBox::indicator {
                width: 18px;
                height: 18px;
                border-radius: 3px;
                border: 1px solid #555;
                background-color: #3A3A3A;
            }
            QCheckBox::indicator:checked {
                background-color: #1d71d1;
                border-color: #1d71d1;
            }
            QComboBox {
                background-color: #3A3A3A;
                border: 1px solid #555;
                padding: 6px;
                border-radius: 4px;
                min-width: 150px;
            }
            QComboBox:hover {
                border-color: #1d71d1;
            }
            QComboBox::drop-down {
                border: none;
            }
            QComboBox::down-arrow {
                image: url(:/imgs/arrow-204-16.png);
                width: 16px;
                height: 16px;
                margin-right: 10px;
            }
            QGroupBox {
                border: 1px solid #3A3A3A;
                border-radius: 4px;
                margin-top: 8px;
                padding-top: 8px;
            }
            QGroupBox::title {
                color: #ffffff;
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
            }
            QLabel {
                color: #E0E0E0;
            }
            QStatusBar {
                background-color: #2A2A2A;
                border-top: 1px solid #3A3A3A;
                color: #999;
            }
            QScrollBar:vertical {
                background-color: #2A2A2A;
                width: 12px;
                border-radius: 6px;
            }
            QScrollBar::handle:vertical {
                background-color: #555;
                border-radius: 6px;
                min-height: 20px;
            }
            QScrollBar::handle:vertical:hover {
                background-color: #666;
            }
        """)

        # Set icon
        if self.system == 'windows':
            icon_path = ":/imgs/ao-icon.ico"
        else:
            icon_path = ":/imgs/ao-icon.png"
        self.setWindowIcon(QIcon(icon_path))

        self.shell = ApplicationShell(
            app_name="AutoOrtho",
            version_text=__version__,
            task_manager=self.task_manager,
        )
        shell_central = self.shell.takeCentralWidget()
        self.setCentralWidget(shell_central)
        self.task_panel = self.shell.task_panel
        self.shell.header.set_icon(QPixmap(icon_path))
        self.shell.header.set_brand_banner(QPixmap(":/imgs/banner1.png"))

        # Hidden compatibility host retained for internal navigation and tests.
        self.tabs = QTabWidget(self)
        self.tabs.setTabPosition(QTabWidget.TabPosition.North)
        self.tabs.hide()

        # Create tabs
        self.create_setup_tab()
        self.create_scenery_tab()
        self.create_settings_tab()
        self.create_custom_map_tab()
        self.create_logs_tab()

        self.apply_button = StyledButton("Apply")
        self.apply_button.clicked.connect(self.on_save)
        self.save_button = self.apply_button

        self.revert_button = StyledButton("Revert")
        self.revert_button.clicked.connect(self.on_revert)

        self.restart_notice_label = QLabel(
            "Restart streaming to apply all changes."
        )
        self.restart_notice_label.setStyleSheet(
            "color: #f0ad4e; font-weight: bold;"
        )
        self.restart_notice_label.hide()

        self.quit_button = StyledButton("Quit")
        self.quit_button.setParent(self)
        self.quit_button.hide()
        self.quit_button.clicked.connect(self.close)
        self.run_button = self.shell.header.start_stop_button
        self.shell.startRequested.connect(self.on_run)
        self.shell.stopRequested.connect(self.on_run)
        self.shell.setupWizardRequested.connect(
            lambda: self._maybe_show_setup_wizard(force=True)
        )
        self.shell.docsRequested.connect(
            lambda: webbrowser.open(
                "https://programmingdinosaur.github.io/autoortho4xplane/"
            )
        )
        self.shell.aboutRequested.connect(self._show_about)
        self.shell.quitRequested.connect(self.close)
        self.shell.fixConfigRequested.connect(
            lambda: self.navigate_to("settings", "Setup & Storage")
        )
        self.shell.installSceneryRequested.connect(
            lambda: self.navigate_to("scenery-library")
        )
        self.shell.openDiagnosticsRequested.connect(
            lambda: self.navigate_to("diagnostics")
        )
        self.shell.openMapRequested.connect(
            lambda: self.navigate_to("flight-plan-map")
        )
        self.shell.pageChanged.connect(self._on_shell_page_changed)
        self.tabs.currentChanged.connect(self._on_legacy_tab_changed)

        self._build_phase3_pages()
        self.setMinimumSize(820, 620)
        self._clear_migrated_inline_styles()
        self.setStyleSheet("")
        app = QApplication.instance()
        if app is not None:
            apply_theme(app, THEME)
        self._apply_semantic_roles()
        self._install_keyboard_shortcuts()

        # Status bar
        self.status_bar = QStatusBar()
        self.status_bar.setAccessibleName("Application status")
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Ready")

    def _apply_semantic_roles(self):
        role_map = {
            self.apply_button: "primary",
            self.revert_button: "secondary",
            self.clean_cache_btn: "secondary",
            self.clean_jpegs_btn: "secondary",
            self.delete_cache_btn: "destructive",
            self.reset_color_button: "quiet",
        }
        for button, role in role_map.items():
            button.setProperty("role", role)
            repolish(button)

        accessible_names = {
            "scenery_path_edit": "Scenery installation folder",
            "xplane_path_edit": "X-Plane installation folder",
            "cache_dir_edit": "Image cache folder",
            "lt_cache_dir_edit": "Long-term cache folder",
            "download_dir_edit": "Temporary download folder",
            "maptype_combo": "Imagery source",
            "simbrief_userid_edit": "SimBrief pilot ID",
            "max_zoom_mode_combo": "Maximum detail mode",
            "chunk_store_check": "Pack downloaded imagery into a few files",
            "native_direct_reads_check": "Read cached textures in native code",
            "native_open_check": "Also answer texture opens in native code",
            "predictive_dds_enabled_check": "Build textures ahead of the aircraft",
            "build_ahead_levels_check": (
                "Also build the distant, less detailed levels"
            ),
            "partial_direct_reads_check": (
                "Serve distant textures from partly filled cache files"
            ),
            "provider_broker_autoscale_check": (
                "Start extra download processes only when needed"
            ),
            "webui_port_edit": "Web interface port",
            "xplane_udp_port_edit": "X-Plane UDP port",
        }
        for attr, name in accessible_names.items():
            widget = getattr(self, attr, None)
            if widget is not None:
                widget.setAccessibleName(name)
        for attr, widget in self._settings_widgets():
            if not widget.accessibleName():
                name = attr
                for suffix in (
                    "_edit",
                    "_check",
                    "_combo",
                    "_slider",
                    "_spinbox",
                    "_spin",
                ):
                    name = name.removesuffix(suffix)
                widget.setAccessibleName(
                    name.replace("_", " ").title()
                )
            if not widget.accessibleDescription() and widget.toolTip():
                widget.setAccessibleDescription(widget.toolTip())

        self.apply_button.setAccessibleName("Apply pending settings")
        self.revert_button.setAccessibleName("Revert pending settings")
        self.delete_cache_btn.setAccessibleDescription(
            "Permanently removes all cached imagery after confirmation."
        )
        self._set_primary_tab_order()

    def _clear_migrated_inline_styles(self):
        preserve = {self.missing_color_button}
        for root in (
            self.shell.header,
            self.shell.navigation,
            self.home_page,
            self.scenery_library_page,
            self.flight_plan_page,
            self.categorized_settings_page,
            self.diagnostics_page,
        ):
            for widget in [root, *root.findChildren(QWidget)]:
                if widget not in preserve:
                    widget.setStyleSheet("")
        self.simbrief_route_label.setProperty("textRole", "sectionTitle")
        self.simbrief_details_label.setProperty("textRole", "secondary")
        self.simbrief_error_label.setProperty("validationState", "error")
        self.setup_validation_label.setProperty(
            "validationState",
            "error",
        )
        self.cache_storage_label.setProperty("textRole", "caption")

    def _set_primary_tab_order(self):
        navigation_buttons = [
            self.shell.navigation.button_for(key)
            for key in self.shell.navigation.destination_keys()
        ]
        navigation_buttons = [
            button for button in navigation_buttons if button is not None
        ]
        for previous, current in zip(
            navigation_buttons,
            navigation_buttons[1:],
        ):
            self.setTabOrder(previous, current)
        if navigation_buttons:
            self.setTabOrder(
                navigation_buttons[-1],
                self.shell.header.start_stop_button,
            )
            self.setTabOrder(
                self.shell.header.start_stop_button,
                self.shell.header.overflow_button,
            )
        self.setTabOrder(
            self.categorized_settings_page.search_edit,
            self.categorized_settings_page.show_all_check,
        )

    def _install_keyboard_shortcuts(self):
        self._ui_shortcuts = []

        def shortcut(sequence, callback):
            binding = QShortcut(QKeySequence(sequence), self)
            binding.activated.connect(callback)
            self._ui_shortcuts.append(binding)

        shortcut(QKeySequence.StandardKey.Save, self.on_save)
        shortcut("Ctrl+Shift+R", self.on_revert)
        shortcut(QKeySequence.StandardKey.HelpContents, lambda: webbrowser.open(
            "https://programmingdinosaur.github.io/autoortho4xplane/"
        ))
        for number, page in enumerate(
            (
                "home",
                "scenery-library",
                "flight-plan-map",
                "settings",
                "diagnostics",
            ),
            start=1,
        ):
            shortcut(
                f"Ctrl+{number}",
                lambda page_key=page: self.navigate_to(page_key),
            )

    def _build_phase3_pages(self):
        self.phase3_active = True
        self.home_page = self.shell.page("home")
        self._notices = {}
        self.home_page.notice_bar.action_triggered.connect(
            self._on_notice_action
        )
        self.home_page.notice_bar.dismissed.connect(self._dismiss_notice)
        self.home_snapshot_ready.connect(self.home_page.set_snapshot)
        self._adopt_progress.connect(self._on_adopt_progress)
        self._seasons_progress.connect(self._on_seasons_progress)
        self.home_page.primary_action_requested.connect(self.on_run)
        self.home_page.tuning_requested.connect(
            lambda: self.navigate_to("settings", "Auto-Tuning")
        )
        self.home_page.edit_target_requested.connect(
            lambda: self.navigate_to("settings", "Essentials")
        )
        self.home_page.open_library_requested.connect(
            lambda: self.navigate_to("scenery-library")
        )
        self.home_page.open_report_requested.connect(
            lambda: self.navigate_to("diagnostics")
        )
        self.home_page.last_flight_dismissed.connect(self._dismiss_last_flight)
        self.home_page.compact_changed.connect(self._on_home_compact)
        self._after_flight = False

        self.scenery_library_page = SceneryLibraryPage()
        self.scenery_library_page.uninstall_requested.connect(
            self.on_delete_scenery
        )
        self.scenery_library_page.options_requested.connect(
            self._open_scenery_options_for_region
        )
        self.scenery_library_page.adopt_requested.connect(self._on_adopt_regions)
        self._region_check_running = False
        self._region_check_again = False
        stream_panel = self.scenery_library_page.stream_panel
        stream_panel.enable_requested.connect(self._on_stream_enable)
        stream_panel.disable_requested.connect(self._on_stream_disable)
        stream_panel.source_change_requested.connect(self._on_stream_source)
        stream_panel.overlays_change_requested.connect(self._on_stream_overlays)
        stream_panel.limit_changed.connect(self._on_stream_limit)
        stream_panel.roughness_change_requested.connect(self._on_stream_roughness)
        stream_panel.fetch_missing_change_requested.connect(self._on_stream_fetch_missing)
        stream_panel.seasons_change_requested.connect(self._on_stream_seasons)
        stream_panel.open_map_requested.connect(self._open_scenery_map)
        stream_panel.refresh_requested.connect(self._refresh_stream_panel)
        stream_panel.other_set_tiles_requested.connect(self._on_other_set_tiles)
        stream_panel.hint_dismissed.connect(self._on_scenery_hint_dismissed)
        stream_panel.set_dismissed_hints(self._dismissed_scenery_hints())
        self._stream_workers = []
        QTimer.singleShot(0, self._refresh_stream_panel)
        self._migration_running = False
        QTimer.singleShot(0, self._migrate_installed_regions)
        self.shell.add_page(
            self.scenery_library_page,
            key="scenery-library",
            title="Scenery Library",
        )

        self.custom_map_editor = CustomMapEditor(
            get_custom_map_config(),
            [m for m in MAPTYPES if m not in ("Use tile default", "Custom Map")],
            scenery_path=lambda: self.cfg.ao_scenery_path,
            discover=discover_dsf_tiles,
            cache_paths=lambda: (
                self.cfg.ao_scenery_path,
                self.cfg.paths.cache_dir,
                self.cfg.xplane_custom_scenery_path,
            ),
            task_manager=self.task_manager,
            imagery_options=self._imagery_options,
        )
        self.custom_map_editor.cellsChanged.connect(
            self._on_custom_map_changed
        )
        self.custom_map_editor.cache_panel.can_edit = lambda: cache_actions.available(self)
        self.custom_map_editor.cacheChanged.connect(
            lambda: cache_actions.updated(self, refresh_map=False)
        )
        self.flight_plan_page = FlightPlanPage(
            self.simbrief_group, self.custom_map_editor
        )
        self.simbrief_route_label.hide()
        self.simbrief_details_label.hide()
        self.shell.add_page(
            self.flight_plan_page,
            key="flight-plan-map",
            title="Flight Plan & Map",
        )

        self.dynamic_zoom_editor = DynamicZoomEditor(
            self._dynamic_zoom_manager
        )
        self.dynamic_zoom_btn.hide()
        self.dynamic_zoom_editor.changed.connect(
            self._on_inline_dynamic_zoom_changed
        )
        dynamic_group = QGroupBox("Altitude-Based Quality")
        self.dynamic_zoom_settings_group = dynamic_group
        dynamic_layout = QVBoxLayout(dynamic_group)
        dynamic_layout.addWidget(self.dynamic_zoom_editor)
        dynamic_group.setVisible(
            self.max_zoom_mode_combo.currentText() == "Dynamic"
        )

        self.categorized_settings_page = SettingsPage(
            self.apply_button,
            self.revert_button,
            self.restart_notice_label,
        )
        self._build_limits_group()
        self._build_essentials_page()
        self.categorized_settings_page.add_category(
            "Essentials",
            [self.essentials_page],
            recommendation=(
                "The settings most people need. AutoOrtho sizes everything "
                "else for this PC; turn on Show all settings to see it."
            ),
            restore_defaults=False,
            essential=True,
        )
        self.categorized_settings_page.add_category(
            "General",
            [
                self.options_group,
                self.general_settings_group,
                self.updates_settings_group,
            ],
            recommendation=(
                "Control how the desktop app opens and behaves while "
                "streaming."
            ),
        )
        self.categorized_settings_page.add_category(
            "Setup & Storage",
            [
                self.paths_group,
                self.cache_settings_group,
            ],
            recommendation=(
                "Use an SSD for the image cache and keep enough free space "
                "for both downloads and installed scenery."
            ),
            numeric_bindings=(
                ("Memory cache", self.mem_cache_slider, 1, " GB"),
                ("Disk cache limit", self.file_cache_slider, 1, " GB"),
            ),
            restore_defaults=False,
        )
        self.categorized_settings_page.add_category(
            "Scenery",
            [
                self.scenery_compatibility_group,
                self.scenery_settings_group,
            ],
            recommendation=(
                "Compatibility and installation defaults apply to scenery "
                "packages, not live imagery quality."
            ),
        )
        self.categorized_settings_page.add_category(
            "Imagery",
            [
                self.imagery_source_group,
                self.imagery_settings_group,
                dynamic_group,
                self.night_settings_group,
            ],
            recommendation=(
                "Each additional zoom level can multiply imagery, network, "
                "and VRAM use by approximately four. Altitude-based quality "
                "is used when Maximum detail mode is Dynamic."
            ),
            numeric_bindings=(
                ("Maximum zoom", self.max_zoom_slider, 1, ""),
                (
                    "Airport maximum zoom",
                    self.max_zoom_near_airports_slider,
                    1,
                    "",
                ),
            ),
        )
        self.categorized_settings_page.add_category(
            "Limits",
            [self.limits_group],
            recommendation=(
                "Auto works each limit out from this PC. Set your own to keep "
                "resources for other apps; AutoOrtho stays under them."
            ),
            restore_defaults=False,
            essential=True,
        )
        from .widgets.photogrammetry import PhotoSettings
        self.photo_settings = PhotoSettings(
            getattr(self.cfg, "photogrammetry", None),
            lambda: self.xplane_path_edit.text().strip(),
            lambda: self.runtime_state in (
                RuntimeState.STARTING, RuntimeState.RUNNING, RuntimeState.STOPPING),
        )
        self.xplane_path_edit.editingFinished.connect(self.photo_settings.refresh_path)
        def show_allocation(*_):
            self.photo_settings.set_cache_total(self.file_cache_slider.value(), cache_budget(self.cfg).managed)
        self.file_cache_slider.valueChanged.connect(show_allocation)
        show_allocation()
        self.photo_settings.changed.connect(self._on_settings_control_changed)
        self.photo_settings.changed.connect(self._schedule_target_cost)
        self.categorized_settings_page.add_category(
            "Photogrammetry",
            [self.photo_settings],
            recommendation=(
                "Add Google Earth 3D scenery in X-Plane 12. Satellite imagery keeps priority. "
                "Coverage varies and some objects may overlap existing scenery."
            ),
            restore_defaults=False, essential=True,
        )
        self._build_tuning_page()
        self.categorized_settings_page.add_category(
            "Auto-Tuning",
            [self.tuning_page],
            recommendation=(
                "What auto-tuning does while you fly: the bottleneck it found, "
                "each change and its reason. Pin a value to keep it."
            ),
            restore_defaults=False,
        )
        self.categorized_settings_page.add_category(
            "Streaming",
            [
                self.performance_settings_group,
                self.prefetch_settings_group,
            ],
            recommendation=(
                "Loading budgets, fallback policy, and prefetching work "
                "together to balance quality against stutters and bandwidth."
            ),
            numeric_bindings=(
                (
                    "Wait in flight",
                    self.band_wait_slider,
                    1,
                    " s",
                ),
                (
                    "Wait while loading",
                    self.near_wait_slider,
                    1,
                    " s",
                ),
                (
                    "Lookahead",
                    self.prefetch_lookahead_slider,
                    1,
                    " min",
                ),
                (
                    "Prefetch radius",
                    self.prefetch_radius_slider,
                    1,
                    " nm",
                ),
            ),
        )
        self.categorized_settings_page.add_category(
            "Seasons",
            [self.scenery_seasons_group, self.seasons_settings_group],
        )
        self.categorized_settings_page.add_category(
            "Connections & Integrations",
            [self.flightdata_settings_group],
            recommendation=(
                "These local ports connect AutoOrtho to X-Plane and the map "
                "service. SimBrief flight operations remain on Flight Plan & Map."
            ),
        )
        self.categorized_settings_page.add_category(
            "Logging & Reports",
            [
                self.logging_settings_group,
                self.diagnostics_settings_group,
                self.debug_visuals_group,
            ],
            recommendation=(
                "Keep normal logging and profiling defaults unless collecting "
                "information for troubleshooting."
            ),
        )
        self.categorized_settings_page.add_category(
            "Advanced",
            [
                self.photo_settings.building_options,
                self.cached_textures_group,
                self.dds_settings_group,
                self.partial_dds_settings_group,
                self.pipeline_settings_group,
                self.fuse_settings_group,
            ],
            recommendation=(
                "Engine, provider, memory, and mounting controls are intended "
                "for compatibility testing and measured performance tuning."
            ),
            numeric_bindings=(
                (
                    "Tile build workers",
                    self.live_concurrency_slider,
                    1,
                    "",
                ),
                (
                    "Buffer pool",
                    self.buffer_pool_slider,
                    1,
                    "",
                ),
            ),
        )
        self.expert_settings_page = ExpertSettingsPage(
            self.cfg,
            locked_names=self.WIDGET_BOUND_SETTINGS,
        )
        self.expert_settings_page.changed.connect(
            self._on_settings_control_changed
        )
        self.categorized_settings_page.add_category(
            "All Settings (Expert)",
            [self.expert_settings_page],
            recommendation=(
                "Every AutoOrtho setting with its default and whether you "
                "changed it. Only changed settings are stored in your config "
                "file; the rest follow AutoOrtho's defaults."
            ),
            restore_defaults=False,
        )
        self._refresh_kept_values_notice()
        self._refresh_pinned_tuning_notice()
        self.categorized_settings_page.set_show_all(
            str(getattr(self.cfg.general, "show_all_settings", False)).lower()
            in ("true", "1", "yes", "on")
        )
        self.categorized_settings_page.show_all_changed.connect(
            self._on_show_all_settings_changed
        )
        self.categorized_settings_page.restore_defaults_requested.connect(
            self._restore_category_defaults
        )
        self.shell.add_page(
            self.categorized_settings_page,
            key="settings",
            title="Settings",
        )

        self.diagnostics_page = DiagnosticsPage(
            self.log_text,
            self.ui_log_handler,
            log_path=self.cfg.paths.log_file,
            report_dir=getattr(
                self.cfg.diagnostics,
                "report_dir",
                "~/.autoortho-data/reports",
            ),
        )
        self.diagnostics_page.settings_requested.connect(
            lambda: self.navigate_to("settings", "Logging & Reports")
        )
        self.shell.add_page(
            self.diagnostics_page,
            key="diagnostics",
            title="Diagnostics",
        )

        # A long task can report progress hundreds of times a second (moving
        # a region's files); rebuilding the Scenery Library for each update
        # starves the UI thread. One refresh per burst instead.
        self._task_views_timer = QTimer(self)
        self._task_views_timer.setSingleShot(True)
        self._task_views_timer.setInterval(TASK_VIEWS_REFRESH_MS)
        self._task_views_timer.timeout.connect(self._refresh_phase3_task_views)
        self.task_manager.task_added.connect(
            lambda task: self._schedule_task_views_refresh()
        )
        self.task_manager.task_updated.connect(
            lambda task: self._schedule_task_views_refresh()
        )
        self.task_manager.task_removed.connect(
            lambda task_id: self._schedule_task_views_refresh()
        )
        self.task_manager.active_count_changed.connect(
            lambda count: self._update_shell_status()
        )
        self.shell.updateRequested.connect(self._open_available_update)
        self.shell.updateRemindRequested.connect(
            self._remind_update_later
        )
        self.shell.updateDismissRequested.connect(
            self._dismiss_available_update
        )
        self.shell.updateCheckRequested.connect(
            lambda: self.start_update_check(manual=True)
        )
        self.shell.updateNotesRequested.connect(self._show_update_notes)

        self.shell_status_timer = QTimer(self)
        self.shell_status_timer.setInterval(1000)
        self.shell_status_timer.timeout.connect(self._update_shell_status)
        self.shell_status_timer.start()

        saved_page = str(
            getattr(self.cfg.general, "last_page", "Home")
        ).strip().lower().replace(" ", "-")
        aliases = {
            "scenery": "scenery-library",
            "flight-plan-&-map": "flight-plan-map",
            "advanced-settings": "settings",
            "logs": "diagnostics",
            "map": "flight-plan-map",
        }
        saved_page = aliases.get(saved_page, saved_page)
        if self.shell.page(saved_page) is None:
            saved_page = "home"
        self.shell.set_page(saved_page)
        self._refresh_phase3_task_views()
        self._update_shell_status()

    def _open_scenery_options_for_region(self, region_id):
        region = self.dl.regions.get(region_id)
        if region is None:
            return
        release = region.get_latest_release()
        release.parse()
        patch_source = region.local_rel or release
        self.on_scenery_options_clicked(
            region_id,
            patch_source.seasons_apply_status,
            getattr(
                patch_source,
                "roughness_apply_status",
                downloader.RoughnessApplyStatus.NOT_APPLIED,
            ),
            getattr(patch_source, "roughness_value", None),
        )

    def _on_inline_dynamic_zoom_changed(self, manager):
        self._dynamic_zoom_manager = manager.clone()
        self._update_dynamic_summary()
        self._update_buffer_pool_label()
        self._schedule_target_cost()
        self._on_settings_control_changed()

    # -- Guards: what the zoom target costs on this PC -------------------

    def _start_hardware_detection(self):
        """Probe graphics memory off the UI thread (it can run a command)."""
        if hardware.cached() is not None:
            return

        def probe():
            try:
                hardware.detect()
            finally:
                try:
                    self.hardware_detected.emit()
                except RuntimeError:
                    pass  # window already gone

        threading.Thread(
            target=probe, name="HardwareDetect", daemon=True
        ).start()

    def _schedule_target_cost(self, *args):
        timer = getattr(self, "_target_cost_timer", None)
        if timer is not None:
            timer.start()

    def _target_from_controls(self):
        """(mode, max_zoom, airport_zoom, steps) as the controls show them."""
        dynamic = self.max_zoom_mode_combo.currentText() == "Dynamic"
        steps = (
            self._dynamic_zoom_manager.save_to_config()
            if dynamic and hasattr(self, "_dynamic_zoom_manager")
            else []
        )
        return (
            "dynamic" if dynamic else "fixed",
            self.max_zoom_slider.value(),
            self.max_zoom_near_airports_slider.value(),
            steps,
        )

    def _update_target_cost(self):
        panel = getattr(self, "target_cost_panel", None)
        if panel is None:
            return
        essentials = getattr(self, "essentials_page", None)
        enabled = guards.warnings_enabled(self.cfg)
        if essentials is not None:
            essentials.cost_panel.setVisible(enabled)
        if not enabled:
            panel.setVisible(False)
            return
        panel.setVisible(True)
        hw = hardware.cached() or hardware.basic()
        mode, zoom, airport, steps = self._target_from_controls()
        try:
            results = guards.check_target(
                mode,
                zoom,
                airport,
                steps,
                hw,
                cache_mem_limit_gb=self.mem_cache_slider.value(),
                cache_dir=self.cache_dir_edit.text().strip(),
                reserve_gb=guards.reserve_gb(self.cfg),
                k=guards.paging_k(self.cfg),
                fmt=guards.texture_format(self.cfg),
                limits=self._limits_from_controls(hw),
                connection=self._connection_result(),
                disk_cache_gb=self.file_cache_slider.value() or None,
                cache_used_bytes=(getattr(self, "_cache_usage_bytes", None) if
                                  getattr(self, "_cache_usage_path", "") == self.cache_dir_edit.text().strip()
                                  else None),
                photo_disk=self._photo_disk_guard(),
                disk_margin_gb=self._disk_margin_gb(),
            )
        except Exception:
            log.exception("Could not estimate the zoom target's cost")
            return
        panel.set_results(results, hw.summary())
        essentials = getattr(self, "essentials_page", None)
        if essentials is not None:
            essentials.cost_panel.set_results(results, hw.summary())

    def _photo_disk_guard(self):
        controls = getattr(self, "photo_settings", None)
        if not controls or not controls.cache_gb:
            return None
        summary = getattr(self, "_storage_summary", None)
        saved = summary.saved if summary and summary.path == self.cache_dir_edit.text().strip() else None
        return guards.PhotoDisk(
            controls.cache_gb << 30,
            disk=saved.disk if saved else 0, kept=saved.protected if saved else 0,
            reserved=saved.reserved if saved else 0, output=self.xplane_path_edit.text().strip(),
            limit=controls.storage.value() << 30 if controls.enabled.isChecked() else 0,
            used=controls.session_bytes, expanding=controls.expanding_bytes,
            managed=cache_budget(self.cfg).managed,
        )

    def _disk_margin_gb(self):
        try:
            return max(2.0, float(self.cfg.scenery.storage_safety_margin_gb))
        except (AttributeError, TypeError, ValueError):
            return 2.0

    def _apply_guard_fix(self, fix):
        """Put a suggested fix into the controls (pending until Apply)."""
        changes = dict(fix.changes)
        limit_changes = {
            key.split(".", 1)[1]: value
            for key, value in changes.items()
            if key.startswith("limits.")
        }
        if limit_changes and hasattr(self, "limits_editor"):
            values = self.limits_editor.values()
            values.update(limit_changes)
            self.limits_editor.set_values(values)
        if "cache.file_cache_size" in changes:
            self.file_cache_slider.setValue(
                int(float(changes["cache.file_cache_size"]))
            )
        if changes.get("autoortho.max_zoom_mode") == "fixed":
            self.max_zoom_mode_combo.setCurrentText("Fixed")
        if "autoortho.max_zoom" in changes:
            self.max_zoom_slider.setValue(int(changes["autoortho.max_zoom"]))
        if "autoortho.max_zoom_near_airports" in changes:
            self.max_zoom_near_airports_slider.setValue(
                int(changes["autoortho.max_zoom_near_airports"])
            )
        if "autoortho.dynamic_zoom_steps" in changes:
            manager = DynamicZoomManager()
            manager.load_from_config(changes["autoortho.dynamic_zoom_steps"])
            self._dynamic_zoom_manager = manager
            if self.phase3_active:
                self.dynamic_zoom_editor.set_manager(self._dynamic_zoom_manager)
            self._update_dynamic_summary()
            self._update_buffer_pool_label()
        if "cache.cache_mem_limit" in changes:
            self.mem_cache_slider.setValue(
                int(float(changes["cache.cache_mem_limit"]))
            )
        self._schedule_target_cost()
        self._on_settings_control_changed()

    def _apply_wizard_target(self, target):
        dynamic = target.get("mode") == "dynamic" and target.get("steps")
        self.max_zoom_slider.setValue(int(target.get("max_zoom", 16)))
        self.max_zoom_near_airports_slider.setValue(
            int(target.get("airport_zoom", 18))
        )
        if dynamic:
            manager = DynamicZoomManager()
            manager.load_from_config(target["steps"])
            self._dynamic_zoom_manager = manager
            if self.phase3_active:
                self.dynamic_zoom_editor.set_manager(manager)
            self._update_dynamic_summary()
        self.max_zoom_mode_combo.setCurrentText(
            "Dynamic" if dynamic else "Fixed"
        )
        self._update_zoom_mode_visibility()

    # -- Home notices -----------------------------------------------------

    def set_notice(self, notice):
        self._notices[notice.id] = notice
        self._publish_notices()

    def clear_notice(self, notice_id):
        if self._notices.pop(notice_id, None) is not None:
            self._publish_notices()

    def _publish_notices(self):
        if self.phase3_active:
            self.home_page.set_notices(list(self._notices.values()))

    def _kept_value_names(self):
        raw = str(getattr(self.cfg.general, "kept_values", "") or "")
        names = [name.strip() for name in raw.split(",") if name.strip()]
        kept = []
        for name in names:
            section, _, key = name.partition(".")
            if key and self.cfg.is_custom(section, key):
                kept.append(name)
        return kept

    def _refresh_kept_values_notice(self):
        names = self._kept_value_names()
        if not names:
            self.clear_notice("kept_values")
            return
        registry = self.cfg.registry()
        labels = []
        for name in names[:3]:
            section, _, key = name.partition(".")
            spec = registry.get(section, key)
            labels.append(spec.label if spec is not None else key)
        more = f" and {len(names) - 3} more" if len(names) > 3 else ""
        count = "1 of your own values was" if len(names) == 1 else (
            f"{len(names)} of your own values were"
        )
        self.set_notice(Notice(
            "kept_values",
            "info",
            "AutoOrtho now sizes engine settings for this PC. "
            f"{count} kept: {', '.join(labels)}{more}.",
            (("review", "Review"), ("automatic", "Use automatic values")),
        ))

    def _pinned_tuning_names(self):
        """Settings auto-tuning would manage that hold the user's own value,
        while auto-tuning is on (Auto); empty otherwise."""
        mode = str(getattr(getattr(self.cfg, "governor", None), "mode", "auto"))
        if mode.strip().lower() != "auto":
            return []
        try:
            return list(self.cfg.pinned_tuned_values())
        except Exception:
            log.debug("Could not list pinned settings", exc_info=True)
            return []

    def _dismissed_pinned(self):
        raw = str(getattr(self.cfg.general, "dismissed_pinned", "") or "")
        return {name.strip() for name in raw.split(",") if name.strip()}

    def _refresh_pinned_tuning_notice(self):
        """Offer to hand pinned settings back to auto-tuning.

        Shown in Auto mode while settings it would manage hold the user's own
        value, unless the user kept exactly these (a newly pinned one is
        offered again). The upgrade notice for older files covers the same
        ground, so this one waits for it.
        """
        names = self._pinned_tuning_names()
        if (not names or "kept_values" in self._notices
                or set(names) <= self._dismissed_pinned()):
            self.clear_notice("pinned_tuning")
            return
        registry = self.cfg.registry()
        labels = []
        for name in names[:3]:
            section, _, key = name.partition(".")
            spec = registry.get(section, key)
            labels.append(spec.label if spec is not None else key)
        more = f" and {len(names) - 3} more" if len(names) > 3 else ""
        if len(names) == 1:
            what, them = "1 setting you set yourself", "it"
        else:
            what, them = f"{len(names)} settings you set yourself", "them"
        self.set_notice(Notice(
            "pinned_tuning",
            "info",
            f"Auto-tuning leaves {what} as you set {them}: "
            f"{', '.join(labels)}{more}. Let AutoOrtho manage {them}?",
            (("review", "Review"), ("manage", f"Let AutoOrtho manage {them}")),
        ))

    def _unpin_settings(self, names):
        """Hand settings back to AutoOrtho: automatic value, saved at once,
        and the running governor takes them over (published in Auto)."""
        if not names:
            return
        was_dirty = self.settings_session.dirty
        for name in names:
            section, _, key = name.partition(".")
            saved = self.cfg.value(section, key)
            try:
                self.cfg.reset_to_default(section, key)
            except KeyError:
                continue
            widget = self._control_for(section, key)
            if widget is not None:
                self._set_control_from_text(
                    widget, section, key, self.cfg.automatic_text(section, key), saved
                )
        # Set by hand again later, it is offered again.
        kept = self._dismissed_pinned() - set(names)
        self.cfg.general.dismissed_pinned = ",".join(sorted(kept))
        try:
            self.cfg.save()
        except Exception:
            log.exception("Could not save the unpinned settings")
        if not was_dirty:
            self.settings_session.mark_applied(self._snapshot_settings())
        sync = getattr(self, "sync_governor", None)
        if sync is not None:
            sync(adopt=tuple(names))
        self._refresh_tuning()

    def _on_notice_action(self, notice_id, action):
        if notice_id == "region_migration":
            if action == "map":
                self._open_scenery_map()
            else:
                self.navigate_to("scenery-library")
            return
        if notice_id == "pinned_tuning":
            names = self._pinned_tuning_names()
            if action == "review":
                self.navigate_to("settings", "All Settings (Expert)")
                self.expert_settings_page.only_custom_check.setChecked(True)
            elif action == "manage":
                self._unpin_settings(names)
                self.clear_notice("pinned_tuning")
                self.update_status_bar(
                    f"{len(names)} settings handed back to AutoOrtho; "
                    "auto-tuning manages them now."
                )
            return
        if notice_id == "governor_advice" and action == "apply":
            decision = getattr(self, "_latest_advice", None)
            if decision is not None:
                self._apply_advice(decision)
            return
        if notice_id == "scenery_task_failed":
            self.navigate_to("scenery-library")
            return
        if notice_id == "governor_unreachable":
            self.navigate_to(
                "settings", "Essentials" if action == "target" else "Limits"
            )
            return
        if notice_id == "kept_values":
            if action == "review":
                self.navigate_to("settings", "All Settings (Expert)")
                self.expert_settings_page.only_custom_check.setChecked(True)
            elif action == "automatic":
                names = self._kept_value_names()
                self._use_automatic_values(names)
                self.cfg.general.kept_values = ""
                self.clear_notice("kept_values")
                self.navigate_to("settings", "All Settings (Expert)")
                self.update_status_bar(
                    f"{len(names)} settings set back to AutoOrtho's values. "
                    "Press Apply to keep them."
                )

    def _dismiss_notice(self, notice_id):
        if notice_id == "governor_advice":
            decision = getattr(self, "_latest_advice", None)
            if decision is not None:
                self._dismissed_advice.add(decision.t)
        if notice_id == "kept_values":
            self.cfg.general.kept_values = ""
            try:
                self.cfg.save()
            except Exception:
                log.exception("Could not save the dismissed notice")
        if notice_id == "pinned_tuning":
            # Keep these as set; a setting pinned later is offered again.
            kept = self._dismissed_pinned() | set(self._pinned_tuning_names())
            self.cfg.general.dismissed_pinned = ",".join(sorted(kept))
            try:
                self.cfg.save()
            except Exception:
                log.exception("Could not save the dismissed notice")
        self.clear_notice(notice_id)
        if notice_id == "kept_values":
            self._refresh_pinned_tuning_notice()

    def _control_for(self, section, key):
        """The control that owns a setting on the settings pages, if any."""
        if f"{section}.{key}" not in self.WIDGET_BOUND_SETTINGS:
            return None
        for kind in (
            QAbstractSlider, QAbstractSpinBox, QCheckBox, QComboBox, QLineEdit,
        ):
            widget = self.findChild(kind, key)
            if widget is not None:
                return widget
        return None

    def _use_automatic_values(self, names):
        """Put AutoOrtho's own value back into each setting (pending Apply).

        A control that owns the setting gets the value directly; anything
        else is reset in the Expert table.
        """
        expert_rows = []
        model = self.expert_settings_page.model
        for name in names:
            section, _, key = name.partition(".")
            text = self.cfg.automatic_text(section, key)
            if text is None:
                continue
            widget = self._control_for(section, key)
            if widget is None:
                for row in range(model.rowCount()):
                    if model.spec(row).name == name:
                        expert_rows.append(row)
                continue
            value = parse_value(text)
            if isinstance(widget, QCheckBox):
                widget.setChecked(bool(value))
            elif isinstance(widget, QComboBox):
                widget.setCurrentText(str(value))
            elif isinstance(widget, QLineEdit):
                widget.setText(str(value))
            else:
                # Some sliders hold a scaled value (tenths, percent): the
                # scale is the control's value over the saved one.
                saved = self.cfg.value(section, key)
                try:
                    scale = widget.value() / float(saved) if float(saved) else 1.0
                except (TypeError, ValueError):
                    scale = 1.0
                if not scale or abs(scale - round(scale)) > 1e-6:
                    scale = 1.0
                widget.setValue(type(widget.value())(float(value) * round(scale)))
        if expert_rows:
            model.reset_rows(expert_rows)
        self._on_settings_control_changed()

    def _build_essentials_page(self):
        page = EssentialsPage(profile_names=list(PRESETS))
        self.essentials_page = page
        page.mode_combo.addItems(["Fixed", "By altitude"])
        self._essentials_syncs = [
            mirror(self.max_zoom_mode_combo, page.mode_combo, copy_items=False),
            mirror(self.max_zoom_slider, page.zoom_spin),
            mirror(self.max_zoom_near_airports_slider, page.airport_spin),
            mirror(self.file_cache_slider, page.disk_cache_spin),
            mirror(self.xplane_path_edit, page.xplane_edit),
            mirror(self.scenery_path_edit, page.scenery_edit),
            mirror(self.cache_dir_edit, page.cache_edit),
            mirror(self.maptype_combo, page.maptype_combo),
            mirror(self.seasons_enabled_check, page.seasons_check),
            mirror(self.time_exclusion_enabled_check, page.night_check),
            mirror(self.simbrief_userid_edit, page.simbrief_edit),
            mirror(self.simbrief_use_flight_data_check, page.simbrief_check),
            mirror(self.hide_check, page.hide_check),
            mirror(self.texture_wait_policy_combo, page.wait_policy_combo),
        ]
        page.update_mode_rows()
        self._update_wait_policy_text()

        sliders = (
            self.spr_sat_slider,
            self.sum_sat_slider,
            self.fal_sat_slider,
            self.win_sat_slider,
        )

        def show_strength(*_args):
            average = round(sum(s.value() for s in sliders) / len(sliders))
            page.seasons_strength.blockSignals(True)
            page.seasons_strength.setValue(average)
            page.seasons_strength.blockSignals(False)

        def set_strength(value):
            for slider in sliders:
                slider.setValue(value)

        for slider in sliders:
            slider.valueChanged.connect(show_strength)
        page.seasons_strength.valueChanged.connect(set_strength)
        show_strength()
        self._essentials_syncs.append(show_strength)

        page.cost_panel.fix_requested.connect(self._apply_guard_fix)
        page.cost_panel.suggest_requested.connect(self._suggest_target_for_pc)
        page.navigate_requested.connect(
            lambda name: self.navigate_to("settings", name)
        )
        page.library_requested.connect(
            lambda: self.navigate_to("scenery-library")
        )
        page.browse_requested.connect(self.browse_folder)
        page.profile_requested.connect(self._apply_zoom_profile)
        self.limits_editor.changed.connect(self._refresh_essentials_limits)
        self.hardware_detected.connect(self._refresh_essentials_limits)
        self._refresh_essentials_limits()
        self._refresh_essentials_profile()

    def _sync_essentials(self):
        """Bring the Essentials mirrors up to date (after a Revert, which
        restores the full controls with their signals blocked)."""
        page = getattr(self, "essentials_page", None)
        if page is None:
            return
        for sync in getattr(self, "_essentials_syncs", ()):
            sync()
        self._update_wait_policy_text()
        page.update_mode_rows()
        self._refresh_essentials_profile()
        self._refresh_essentials_limits()

    def _refresh_essentials_limits(self, *args):
        page = getattr(self, "essentials_page", None)
        if page is None:
            return
        hw = hardware.cached() or hardware.basic()
        text = limits_module.describe(self._limits_from_controls(hw))
        page.set_limits_text(
            "AutoOrtho may use: RAM {ram_gb} · graphics memory {vram_gb} · "
            "downloads {bandwidth_mbps} · CPU {cpu_cores}".format(**text)
        )

    def _refresh_essentials_profile(self):
        page = getattr(self, "essentials_page", None)
        if page is None or not hasattr(self, "_dynamic_zoom_manager"):
            return
        current = sorted(
            (int(s["altitude_ft"]), int(s["zoom_level"]),
             int(s.get("zoom_level_airports", 18)))
            for s in self._dynamic_zoom_manager.save_to_config()
        )
        match = next(
            (
                name for name, preset in PRESETS.items()
                if sorted(tuple(step) for step in preset) == current
            ),
            "",
        )
        page.show_profile(match)

    def _apply_zoom_profile(self, name):
        preset = PRESETS.get(name)
        if not preset:
            return
        manager = DynamicZoomManager()
        manager.load_from_config([
            {"altitude_ft": alt, "zoom_level": zoom, "zoom_level_airports": airport}
            for alt, zoom, airport in preset
        ])
        self._dynamic_zoom_manager = manager
        if self.phase3_active:
            self.dynamic_zoom_editor.set_manager(manager)
        self._update_dynamic_summary()
        self._update_buffer_pool_label()
        self._schedule_target_cost()
        self._on_settings_control_changed()

    def _on_show_all_settings_changed(self, show_all):
        self.cfg.general.show_all_settings = bool(show_all)

    # -- Auto-tuning (governor) ------------------------------------------------

    def _build_tuning_page(self):
        modes = [
            (mode, governor_module.MODE_LABELS[mode])
            for mode in governor_module.MODES
        ]
        page = TuningPage(modes)
        self.tuning_page = page
        page.set_mode(str(getattr(self.cfg.governor, "mode", "auto")))
        self.allow_texture_cap_check = page.texture_cap_check
        self.allow_texture_cap_check.setChecked(
            governor_module.texture_cap_allowed(self.cfg)
        )
        page.mode_changed.connect(self._on_settings_control_changed)
        page.pin_toggled.connect(self._toggle_pin)
        page.reset_learned_requested.connect(self._reset_learned)
        page.export_requested.connect(self._export_tuning_report)
        essentials = getattr(self, "essentials_page", None)
        if essentials is not None:
            essentials.set_governor_modes(
                modes,
                page.mode_combo.currentData(),
                "Auto adjusts downloads, workers and memory while you fly, "
                "within your limits. Settings > Auto-Tuning shows each change.",
            )
            self._essentials_syncs.append(
                mirror(page.mode_combo, essentials.governor_combo, copy_items=False)
            )
        self._dismissed_advice = set()
        self._tuning_timer = QTimer(self)
        self._tuning_timer.setInterval(1000)
        self._tuning_timer.timeout.connect(self._refresh_tuning)
        self._tuning_timer.start()
        self._refresh_tuning()

    def _static_tuning_snapshot(self):
        hw = hardware.cached() or hardware.basic()
        levers = governor_module.levers_for(self.cfg, self._limits_from_controls(hw))
        values, baseline, pinned = {}, {}, []
        for name in levers:
            section, key = name.split(".", 1)
            try:
                values[name] = float(self.cfg.value(section, key))
            except (TypeError, ValueError):
                continue
            try:
                baseline[name] = float(self.cfg.automatic_text(section, key))
            except (TypeError, ValueError):
                baseline[name] = values[name]
            if self.cfg.is_custom(section, key):
                pinned.append(name)
        return {
            "mode": self.tuning_page.mode_combo.currentData(),
            "state": "not_streaming",
            "state_text": "Not streaming",
            "fidelity": None, "mbps": 0.0, "cpu": 0.0, "error_share": 0.0,
            "time_to_sharp_s": None,
            "values": values, "baseline": baseline, "pinned": pinned,
            "levers": levers, "decisions": [], "timeline": [],
            "notice": None, "starting": False,
        }

    def _refresh_tuning(self):
        page = getattr(self, "tuning_page", None)
        if page is None:
            return
        service = getattr(self, "governor_service", None)
        snapshot = service.snapshot() if service is not None else None
        self._refresh_home(snapshot)
        live = snapshot is not None
        if snapshot is None:
            snapshot = self._static_tuning_snapshot()
        page.show_snapshot(snapshot, learned=getattr(self, "_governor_learned", None))
        if not live:
            page.status_label.setText(
                "Not streaming. Auto-tuning starts with streaming; the table "
                "shows what it may tune and the values it starts from."
            )
            self.clear_notice("governor_advice")
            return
        self._publish_governor_notices(snapshot)

    # -- Home (proposal section 13) ---------------------------------------

    def _home_target_text(self, altitude_ft=None):
        auto = self.cfg.autoortho
        if str(getattr(auto, "max_zoom_mode", "fixed")).lower() == "dynamic":
            steps = getattr(self, "_dynamic_zoom_manager", None)
            text = "By altitude"
            try:
                count = len(steps.get_steps()) if steps is not None else 0
                if count:
                    text += f" ({count} steps)"
                if steps is not None and altitude_ft is not None:
                    text += f" · ZL{steps.get_zoom_for_altitude(altitude_ft)} at this altitude"
            except Exception:
                pass
            return text
        return f"ZL{auto.max_zoom} · airports ZL{auto.max_zoom_near_airports}"

    def _home_route(self):
        data = getattr(self, "simbrief_flight_data", None)
        if not data:
            return ""
        try:
            origin = (data.get("origin") or {}).get("icao_code", "")
            dest = (data.get("destination") or {}).get("icao_code", "")
        except AttributeError:
            return ""
        return f"{origin} → {dest}" if origin and dest else ""

    def _home_last_flight(self):
        if getattr(self, "last_flight", None) is None:
            self.last_flight = governor_module.load_last_flight()
        return self.last_flight

    def _refresh_home(self, governor_snapshot=None):
        """Build Home's snapshot (1 Hz) and the taskbar summary."""
        if not getattr(self, "phase3_active", False):
            return
        runtime = {
            RuntimeState.STOPPED: "stopped",
            RuntimeState.STARTING: "starting",
            RuntimeState.RUNNING: "running",
            RuntimeState.STOPPING: "running",
            RuntimeState.ERROR: "error",
        }.get(self.runtime_state, "stopped")
        try:
            from datareftrack import dt as tracker
        except ImportError:
            tracker = None
        xplane = bool(tracker is not None and tracker.get_flight_data() is not None)
        hw = hardware.cached() or hardware.basic()
        try:
            cores = limits_module.from_config(self.cfg, hw).cpu_cores
        except Exception:
            cores = None
        home = (governor_snapshot or {}).get("home") or {}
        # A shared worker serves several mounts.
        mounted = sum(
            len(getattr(handle, "mounts", ()) or ()) or 1
            for handle in getattr(self, "mount_workers", [])
            if handle.process.poll() is None
        ) or len(getattr(self.cfg, "scenery_mounts", []) or [])
        snapshot = home_snapshot_module.build(
            runtime=runtime,
            governor=governor_snapshot,
            packs=mounted,
            xplane_connected=xplane,
            provider=self.maptype_combo.currentText(),
            route=self._home_route(),
            target_text=self._home_target_text(home.get("altitude_ft")),
            cpu_limit_cores=cores,
            card_bytes=getattr(hw, "vram", None),
            last_flight=self._home_last_flight(),
            show_last_flight=getattr(self, "_after_flight", False),
            mode_label=governor_module.MODE_LABELS.get(
                (governor_snapshot or {}).get("mode", ""), ""
            ),
            now=time.monotonic(),
            maintenance=(
                self.chunk_conversion_text()
                if hasattr(self, "chunk_conversion_text") else ""
            ),
        )
        self.home_snapshot_ready.emit(snapshot)
        self._update_tray_summary(snapshot)
        # Taskbar summary while streaming (the window may be hidden).
        base = getattr(self, "_base_window_title", None)
        if base is None:
            base = self._base_window_title = self.windowTitle()
        self.setWindowTitle(
            snapshot.summary if runtime == "running" and governor_snapshot else base
        )

    # -- system tray (general.hide) ---------------------------------------

    _tray = None
    _hidden_to_tray = False

    def _ensure_tray(self):
        if self._tray is not None:
            return self._tray
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        icon = self.windowIcon()
        if icon.isNull():
            icon = self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        tray = QSystemTrayIcon(icon, self)
        menu = QMenu(self)
        menu.addAction("Show AutoOrtho", self._restore_from_tray)
        menu.addAction("Stop streaming", self.on_run)
        menu.addSeparator()
        menu.addAction("Quit", self.close)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.setToolTip("AutoOrtho")
        self._tray = tray
        return tray

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self._restore_from_tray()

    def _on_app_state_changed(self, state):
        if (state == Qt.ApplicationState.ApplicationActive
                and self._hidden_to_tray and not self.isVisible()):
            self._restore_from_tray()

    def _restore_from_tray(self):
        self._hidden_to_tray = False
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _update_tray(self):
        """Minimize to the tray when streaming starts (general.hide); back after."""
        check = getattr(self, "hide_check", None)
        wanted = bool(check is not None and check.isChecked())
        if self.runtime_state == RuntimeState.RUNNING and wanted:
            tray = self._ensure_tray()
            if tray is None:
                return
            tray.show()
            if self.isVisible() and not self._hidden_to_tray:
                self._hidden_to_tray = True
                self.hide()
                self._announce_hidden_to_tray(tray)
        elif self.runtime_state in (RuntimeState.STOPPED, RuntimeState.ERROR):
            if self._tray is not None:
                self._tray.hide()
            if self._hidden_to_tray:
                self._restore_from_tray()

    _tray_notice_shown = False

    def _announce_hidden_to_tray(self, tray):
        """Once per launch: the window vanishing reads as a crash otherwise
        (Windows tucks new tray icons behind the overflow arrow)."""
        if self._tray_notice_shown:
            return
        self._tray_notice_shown = True
        if sys.platform == "darwin":
            where = "Click its menu bar icon or the Dock icon to show it."
        else:
            where = ("Click its tray icon (under the ^ arrow on the taskbar) "
                     "to show it.")
        tray.showMessage(
            "AutoOrtho is still streaming",
            f"The window is hidden while streaming. {where}",
            QSystemTrayIcon.MessageIcon.Information,
            8000,
        )

    def _update_tray_summary(self, snapshot):
        """The tray tooltip reads like Home's headline; ! when a notice waits."""
        if self._tray is None or not self._tray.isVisible():
            return
        notices = list(getattr(self, "_notices", {}).values())
        attention = any(n.level in ("warning", "error") for n in notices)
        self._tray.setToolTip(("! " if attention else "") + snapshot.summary)

    def _dismiss_last_flight(self):
        self._after_flight = False
        self._refresh_home(None)

    def _on_home_compact(self, compact):
        # A second monitor: the navigation rail goes too.
        rail = getattr(self.shell, "navigation", None) or getattr(self.shell, "nav", None)
        if rail is not None and hasattr(rail, "setVisible"):
            rail.setVisible(not compact)
        self.setMinimumSize(420 if compact else 820, 360 if compact else 620)

    def _publish_governor_notices(self, snapshot):
        if not self.phase3_active:
            return
        decisions = [
            d for d in snapshot.get("decisions", [])
            if not d.applied and d.t not in self._dismissed_advice
        ]
        if snapshot.get("mode") == "advise" and decisions:
            latest = decisions[-1]
            self._latest_advice = latest
            self.set_notice(Notice(
                "governor_advice",
                "info",
                f"Auto-tuning suggests: {latest.text()}.",
                (("apply", "Apply"),),
            ))
        else:
            self.clear_notice("governor_advice")
        notice = snapshot.get("notice")
        if notice:
            self.set_notice(Notice(
                "governor_unreachable",
                "warning",
                notice,
                (("target", "Lower the target"), ("limits", "Raise a limit")),
            ))
        else:
            self.clear_notice("governor_unreachable")

    def _apply_advice(self, decision):
        """Advise mode: the user accepts one suggestion.

        It stays AutoOrtho's value, not a pinned setting: it goes to the
        learned profile (the next flights start from it), the governor may
        suggest moving it again, and Reset learned settings clears it.
        """
        publish = getattr(self, "publish_levers", None)
        if publish is not None and self.runtime_state == RuntimeState.RUNNING:
            publish({decision.lever: decision.new})
        service = getattr(self, "governor_service", None)
        if service is not None:
            service.governor.values[decision.lever] = float(decision.new)
        profile = getattr(self, "_governor_key", None)
        if profile:
            governor_module.LearnedProfiles().put_applied(
                profile, decision.lever, decision.new
            )
            learned = dict(getattr(self, "_governor_learned", None) or {})
            learned[decision.lever] = float(decision.new)
            self._governor_learned = learned
        else:
            log.warning("No learned profile to keep %s in", decision.lever)
        self._dismissed_advice.add(decision.t)
        self.clear_notice("governor_advice")
        self.update_status_bar(f"Applied: {decision.text()}")

    def _set_control_from_text(self, widget, section, key, text, saved=None):
        value = parse_value(text)
        if isinstance(widget, QCheckBox):
            widget.setChecked(bool(value))
        elif isinstance(widget, QComboBox):
            widget.setCurrentText(str(value))
        elif isinstance(widget, QLineEdit):
            widget.setText(str(value))
        else:
            if saved is None:
                saved = self.cfg.value(section, key)
            try:
                scale = widget.value() / float(saved) if float(saved) else 1.0
            except (TypeError, ValueError):
                scale = 1.0
            if not scale or abs(scale - round(scale)) > 1e-6:
                scale = 1.0
            widget.setValue(type(widget.value())(float(value) * round(scale)))

    def _toggle_pin(self, name, pinned):
        """Pin keeps the current value (auto-tuning will not move it);
        unpin hands it back to AutoOrtho. Saved at once."""
        section, _, key = name.partition(".")
        service = getattr(self, "governor_service", None)
        was_dirty = self.settings_session.dirty
        if not pinned:
            self._unpin_settings([name])
            self._refresh_pinned_tuning_notice()
            return
        current = service.governor.values.get(name) if service else None
        if current is not None:
            self.cfg.set_value(section, key, str(int(current) if float(current).is_integer() else current))
        self.cfg.pin(section, key)
        # Pinned on purpose: Home does not offer to hand it back.
        kept = self._dismissed_pinned() | {name}
        self.cfg.general.dismissed_pinned = ",".join(sorted(kept))
        try:
            self.cfg.save()
        except Exception:
            log.exception("Could not save the pin")
        if not was_dirty:
            self.settings_session.mark_applied(self._snapshot_settings())
        if service is not None:
            service.governor.pinned.add(name)
        self._refresh_tuning()

    def _reset_learned(self):
        governor_module.LearnedProfiles().clear()
        self._governor_learned = {}
        self.update_status_bar(
            "Learned settings cleared. The next flight starts from this PC's values."
        )

    def _export_tuning_report(self):
        import json as _json

        service = getattr(self, "governor_service", None)
        snapshot = service.snapshot() if service is not None else self._static_tuning_snapshot()
        report = {
            "mode": snapshot["mode"],
            "state": snapshot["state_text"],
            "fidelity": snapshot["fidelity"],
            "values": snapshot["values"],
            "baseline": snapshot["baseline"],
            "pinned": list(snapshot["pinned"]),
            "levers": {
                name: {
                    "label": spec.label, "minimum": spec.minimum,
                    "maximum": spec.maximum, "step": spec.step, "unit": spec.unit,
                }
                for name, spec in snapshot["levers"].items()
            },
            "decisions": [
                {"t": d.t, "lever": d.lever, "old": d.old, "new": d.new,
                 "state": d.state, "reason": d.reason, "applied": d.applied,
                 "outcome": d.outcome}
                for d in snapshot["decisions"]
            ],
            "timeline": snapshot["timeline"],
        }
        os.makedirs(governor_module.DATA_DIR, exist_ok=True)
        path = os.path.join(
            governor_module.DATA_DIR,
            time.strftime("tuning-report-%Y%m%d-%H%M%S.json"),
        )
        with open(path, "w", encoding="utf-8") as handle:
            _json.dump(report, handle, indent=2)
        self.tuning_report_path = path
        self.update_status_bar(f"Tuning report saved: {path}")
        return path

    def _build_limits_group(self):
        group = QGroupBox("Resource Limits")
        self.limits_group = group
        layout = QVBoxLayout(group)
        intro = QLabel(
            "What AutoOrtho may use of this PC. Values AutoOrtho picks itself "
            "stay under these limits; a value you set by hand elsewhere is "
            "kept, and the guards warn when it is over."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.limits_editor = LimitsEditor()
        hw = hardware.cached() or hardware.basic()
        self.limits_editor.set_hardware(hw, guards.reserve_gb(self.cfg))
        self.limits_editor.set_values({
            name: getattr(self.cfg.limits, name, limits_module.AUTO)
            for name in limits_module.NAMES
        })
        self.limits_editor.changed.connect(self._schedule_target_cost)
        self.limits_editor.changed.connect(self._on_settings_control_changed)
        layout.addWidget(self.limits_editor)
        self.protect_sim_fps_check = QCheckBox("Protect X-Plane's frame rate")
        self.protect_sim_fps_check.setObjectName("protect_sim_fps_check")
        self.protect_sim_fps_check.setChecked(
            str(getattr(self.cfg.limits, "protect_sim_fps", True)).lower()
            in ("true", "1", "yes", "on")
        )
        self.protect_sim_fps_check.setToolTip(
            "When X-Plane's frames get slower while streaming, auto-tuning "
            "(Auto mode) eases off background builds and prefetch first. "
            "Needs X-Plane's data output (the same connection as the flight "
            "data)."
        )
        layout.addWidget(self.protect_sim_fps_check)

        test_title = QLabel("Connection test")
        test_title.setStyleSheet("font-weight: bold; margin-top: 8px;")
        layout.addWidget(test_title)
        self.connection_test_panel = ConnectionTestPanel(
            maptype=lambda: self.maptype_combo.currentText(),
            max_connections=self._provider_max_connections,
        )
        self.connection_test_panel.measured.connect(self._on_connection_measured)
        layout.addWidget(self.connection_test_panel)
        self.hardware_detected.connect(self._refresh_limits_hardware)

    def _provider_max_connections(self):
        try:
            if __package__ and __package__.startswith("autoortho."):
                from autoortho.aoconfig import resolve_provider_setting
            else:
                from aoconfig import resolve_provider_setting
            return int(
                resolve_provider_setting("provider_max_connections", self.cfg)
            )
        except Exception:
            return 160

    def _refresh_limits_hardware(self):
        if hasattr(self, "limits_editor"):
            hw = hardware.cached() or hardware.basic()
            self.limits_editor.set_hardware(hw, guards.reserve_gb(self.cfg))

    def _on_connection_measured(self, result):
        self._schedule_target_cost()
        self.update_status_bar(f"Connection test: {result.summary}")

    def _limits_from_controls(self, hw):
        values = (
            self.limits_editor.values()
            if hasattr(self, "limits_editor")
            else {
                name: getattr(self.cfg.limits, name, limits_module.AUTO)
                for name in limits_module.NAMES
            }
        )
        return limits_module.resolve(values, hw, guards.reserve_gb(self.cfg))

    def _connection_result(self):
        panel = getattr(self, "connection_test_panel", None)
        return panel.result if panel is not None else None

    def _suggest_target_for_pc(self):
        hw = hardware.cached() or hardware.basic()
        fix = guards.suggest_target_for_pc(
            hw,
            self._limits_from_controls(hw),
            self._connection_result(),
            guards.reserve_gb(self.cfg),
            k=guards.paging_k(self.cfg),
            fmt=guards.texture_format(self.cfg),
        )
        if self.max_zoom_mode_combo.currentText() != "Fixed":
            self.max_zoom_mode_combo.setCurrentText("Fixed")
        self._apply_guard_fix(fix)
        advice = f"Suggested {fix.label} Press Apply to keep it."
        self.target_cost_panel.set_advice(advice)
        essentials = getattr(self, "essentials_page", None)
        if essentials is not None:
            essentials.cost_panel.set_advice(advice)

    def _expert_pending_split(self):
        """(live, restart) pending Expert edits, each a sorted tuple."""
        page = getattr(self, "expert_settings_page", None)
        if page is None:
            return (), ()
        registry = self.cfg.registry()
        live, restart = [], []
        for name, value in sorted(page.model.pending().items()):
            section, _, key = name.partition(".")
            spec = registry.get(section, key)
            (live if spec is not None and spec.live else restart).append(
                (name, value)
            )
        return tuple(live), tuple(restart)

    def _apply_expert_live(self, names):
        """Publish Expert edits to live settings while streaming."""
        if not names or self.runtime_state != RuntimeState.RUNNING:
            return
        publish = getattr(self, "publish_levers", None)
        if publish is None:
            return
        levers = {}
        for name in names:
            section, _, key = name.partition(".")
            levers[name] = self.cfg.value(section, key)
        try:
            publish(levers)
        except Exception:
            log.exception("Could not apply settings while streaming")
        # A setting the user set is now theirs: the governor stops moving it.
        sync = getattr(self, "sync_governor", None)
        if sync is not None:
            sync()

    def _apply_limits_live(self):
        """Limits take effect at once while streaming (live levers)."""
        if self.runtime_state != RuntimeState.RUNNING:
            return
        apply = getattr(self, "apply_live_levers", None)
        if apply is None:
            return
        try:
            levers = apply()
        except Exception:
            log.exception("Could not apply the new limits while streaming")
            return
        if levers:
            self.update_status_bar("New limits are in effect.")

    def _refresh_resource_readiness(self):
        """Re-check PC resources after a save; the other checks only depend
        on paths and scenery, which have their own refresh."""
        if self.current_readiness is None or not dataclasses.is_dataclass(
            self.current_readiness
        ):
            return
        self.current_readiness = self._with_resource_check(
            self.current_readiness
        )
        if self.phase3_active:
            self._update_shell_status()

    def _with_resource_check(self, readiness):
        resources = (
            self._resource_readiness_check()
            if dataclasses.is_dataclass(readiness)
            else None
        )
        if resources is None:
            return readiness
        return dataclasses.replace(
            readiness,
            checks=tuple(
                check for check in readiness.checks
                if check.id != "resources"
            ) + (resources,),
        )

    def _resource_readiness_check(self):
        """Graphics memory and RAM guards for the saved config, for Home."""
        if not guards.warnings_enabled(self.cfg):
            return None
        hw = hardware.cached() or hardware.basic()
        try:
            results = guards.check_config(
                self.cfg, hw, with_fix=False, include_disk=False,
                connection=self._connection_result(),
            )
        except Exception:
            log.exception("Could not check PC resources")
            return None
        if getattr(self, "phase3_active", False):
            self.home_page.set_target_lights(results)
        problems = [
            result for result in results
            if result.resource in ("vram", "ram") and result.level.rank
        ]
        if not problems:
            return ReadinessCheck(
                id="resources",
                title="PC resources",
                status=ReadinessStatus.SUCCESS,
                message="The zoom target and memory cache fit this PC.",
            )
        return ReadinessCheck(
            id="resources",
            title="PC resources",
            status=ReadinessStatus.WARNING,
            message=" ".join(problem.message for problem in problems),
            fix_action=(
                "Settings > Imagery shows what the zoom target needs and "
                "suggests a fix."
            ),
        )

    def _restore_category_defaults(self, category):
        defaults = {
            "General": {
                "showconfig_check": True,
                "gui_check": True,
                "hide_check": True,
                "update_check_check": True,
                "update_channel_combo": "Stable releases",
                "update_auto_download_check": False,
            },
            "Scenery": {
                "simheaven_compat_check": False,
                "using_custom_tiles_check": False,
                "noclean_check": False,
                "max_download_workers_spin": 4,
                "storage_safety_margin_spin": 2.0,
            },
            "Imagery": {
                "maptype_combo": "Use tile default",
                "min_zoom_slider": 12,
                "max_zoom_mode_combo": "Fixed",
                "max_zoom_slider": 16,
                "max_zoom_near_airports_slider": 18,
                "time_exclusion_enabled_check": False,
                "time_exclusion_default_check": False,
                "sun_night_threshold_spin": -12.0,
                "sun_day_threshold_spin": -10.0,
            },
            "Streaming": {
                "texture_wait_policy_combo": wait_policy.LABELS[wait_policy.DEFAULT],
                "band_wait_slider": 6,
                "near_wait_slider": 60,
                "fallback_level_combo": "Cache Only (Balanced)",
                "fallback_extends_budget_check": False,
                "fallback_timeout_slider": 30,
                "prefetch_enabled_check": True,
                "prefetch_quality_mode_combo": "Responsive",
                "prefetch_quality_grace_spinbox": 5.0,
                "strict_target_deadline_spinbox": 120.0,
                "prefetch_lookahead_slider": 10,
                "prefetch_interval_slider": 10,
                "prefetch_max_chunks_slider": 64,
                "prefetch_admission_burst_spinbox": 64,
                "prefetch_radius_slider": 30,
                "predictive_dds_enabled_check": True,
                "build_ahead_levels_check": True,
                "predictive_interval_slider": 250,
                "background_workers_slider": 2,
                "predictive_use_fallbacks_check": True,
            },
            "Seasons": {
                "seasons_convert_workers_slider": 4,
                "compress_dsf_check": True,
                "seasons_enabled_check": False,
                "spr_sat_slider": 70,
                "sum_sat_slider": 100,
                "fal_sat_slider": 80,
                "win_sat_slider": 55,
            },
            "Connections & Integrations": {
                "webui_port_edit": "5847",
                "xplane_udp_port_edit": "49000",
            },
            "Logging & Reports": {
                "console_log_level_combo": "INFO",
                "file_log_level_combo": "DEBUG",
                "performance_profiling_check": True,
                "performance_sample_interval_spin": 1.0,
                "performance_checkpoint_interval_spin": 10.0,
                "python_allocation_tracing_check": False,
            },
            "Advanced": {
                "compressor_combo": "ISPC",
                "format_combo": "BC1",
                "pipeline_mode_combo": "auto",
                "live_concurrency_slider": 8,
                "buffer_pool_slider": 10,
                "native_partial_allow_incomplete_check": True,
                "persist_partial_dds_cache_check": True,
                "provider_inflight_spinbox": 320,
                "provider_connections_spinbox": 160,
                "download_dispatch_workers_spinbox": 4,
                "provider_queue_timeout_spinbox": 60,
                "provider_adaptive_check": True,
                "provider_controller_v2_check": False,
                "provider_initial_concurrency_spinbox": 128,
                "provider_decrease_factor_spinbox": 0.5,
                "provider_cooldown_spinbox": 5.0,
                "live_tile_admission_spinbox": 16,
                "tile_image_cache_mb_spinbox": 96,
                "fetch_threads_spinbox": 32,
                "threading_check": True,
                "winfsp_check": True,
                "native_direct_reads_check": True,
                "native_open_check": True,
                "partial_direct_reads_check": True,
                "provider_broker_autoscale_check": True,
            },
        }
        if category == "Imagery":
            self.dynamic_zoom_editor.apply_preset("Airliner")
        elif category == "Advanced" and hasattr(self, "photo_settings"):
            self.photo_settings.keep_original_buildings.setChecked(False)
            self.photo_settings.hide_roads.setChecked(False)
        for attr, value in defaults.get(category, {}).items():
            widget = getattr(self, attr, None)
            if widget is None:
                continue
            if isinstance(widget, QCheckBox):
                widget.setChecked(bool(value))
            elif isinstance(widget, QComboBox):
                widget.setCurrentText(str(value))
            elif isinstance(widget, QLineEdit):
                widget.setText(str(value))
            else:
                widget.setValue(value)
        if category == "Logging & Reports":
            self.missing_color = QColor(66, 77, 55)
            self.update_missing_color_button()
        self._on_settings_control_changed()

    def navigate_to(self, page, category=None):
        self.shell.set_page(page)
        if page == "settings" and category:
            self.categorized_settings_page.select_category(category)

    def _on_legacy_tab_changed(self, index):
        if not self.phase3_active:
            return
        widget = self.tabs.widget(index)
        if widget is self.scenery_widget:
            self.navigate_to("scenery-library")
        elif widget is self.logs_widget:
            self.navigate_to("diagnostics")
        elif widget is self.custom_map_widget:
            self.navigate_to("flight-plan-map")
        elif widget is self.settings_widget:
            self.navigate_to("settings")
        elif widget is self.setup_widget:
            self.navigate_to("settings", "Setup & Storage")

    def _on_shell_page_changed(self, page):
        self.cfg.general.last_page = {
            "home": "Home",
            "scenery-library": "Scenery Library",
            "flight-plan-map": "Flight Plan & Map",
            "settings": "Settings",
            "diagnostics": "Diagnostics",
        }.get(page, page)
        if page == "diagnostics":
            self.diagnostics_page.refresh_reports()
        elif page == "scenery-library":
            self._refresh_phase3_task_views()
            self._refresh_region_checks()

    def _schedule_task_views_refresh(self):
        """Refresh the task views soon. Unlike restarting the timer, the
        first update of a burst sets the time, so steady progress still
        shows about four times a second."""
        if not self._task_views_timer.isActive():
            self._task_views_timer.start()

    def _refresh_phase3_task_views(self):
        timer = getattr(self, "_task_views_timer", None)
        if timer is not None:
            timer.stop()  # a direct refresh covers any pending one
        if not self.phase3_active:
            return
        self.scenery_library_page.set_regions(
            self.dl.regions.values(),
            self.task_manager.tasks.values(),
        )
        active = self.task_manager.active_tasks()
        failures = [
            task for task in self.task_manager.tasks.values()
            if task.state == TaskState.FAILED
        ]
        rate = sum(task.rate for task in active)
        self.home_page.set_task(
            f"{len(active)} active" if active else "Idle",
            detail=", ".join(task.title for task in active[:3]),
        )
        self.home_page.set_throughput(
            f"{rate / (1024 * 1024):.1f} MB/s"
        )
        if failures:
            failure = failures[-1]
            self.home_page.set_recent_failure(
                failure.title,
                detail=failure.error,
            )
            self.set_notice(Notice(
                "scenery_task_failed",
                "error",
                f"Scenery install failed: {failure.title}. {failure.error or ''}".strip(),
                (("library", "Open scenery library"),),
            ))
        else:
            self.home_page.clear_recent_failure()
            self.clear_notice("scenery_task_failed")

    def _update_shell_status(self):
        if not self.phase3_active:
            return
        try:
            try:
                from autoortho.datareftrack import dt
            except ImportError:
                from datareftrack import dt
            flight_data = dt.get_flight_data()
            xplane_connected = flight_data is not None
        except Exception:
            xplane_connected = False
        self.shell.set_runtime_state(
            self.runtime_state,
            action_enabled=(
                self.runtime_state
                in (
                    RuntimeState.STOPPED,
                    RuntimeState.RUNNING,
                    RuntimeState.ERROR,
                )
                and not self._has_active_ui_jobs()
            ),
        )
        self.shell.set_xplane_state(xplane_connected)
        self._set_runtime_locked(
            xplane_connected
            or self.runtime_state
            not in (RuntimeState.STOPPED, RuntimeState.ERROR)
        )
        self.home_page.set_runtime_state(
            self.runtime_state.value.title(),
            self.status_bar.currentMessage()
            if hasattr(self, "status_bar")
            else "",
        )
        self.home_page.set_xplane_state(
            "Connected" if xplane_connected else "Disconnected"
        )
        mounted_count = sum(
            len(getattr(handle, "mounts", ()) or ()) or 1
            for handle in getattr(self, "mount_workers", [])
            if handle.process.poll() is None
        )
        self.home_page.set_mounted_scenery(
            f"{mounted_count} active",
            detail=f"{len(self.cfg.scenery_mounts)} configured",
        )
        self.home_page.set_provider(self.maptype_combo.currentText())
        simbrief_loaded = bool(
            getattr(self, "simbrief_flight_data", None)
        )
        simbrief_active = (
            simbrief_loaded
            and self.simbrief_use_flight_data_check.isChecked()
        )
        self.home_page.set_simbrief(
            "Active" if simbrief_active else "Loaded"
            if simbrief_loaded
            else "No flight plan"
        )
        if self.current_readiness is not None:
            warnings = [
                check for check in self.current_readiness.checks
                if check.status != ReadinessStatus.SUCCESS
            ]
            self.home_page.set_readiness_state(
                "Ready" if not warnings else f"{len(warnings)} issue(s)",
                detail=", ".join(check.title for check in warnings),
            )
            self.diagnostics_page.set_health(
                self.current_readiness.checks,
                xplane_connected=xplane_connected,
                runtime_state=self.runtime_state.value,
            )
        self.flight_plan_page.set_influence(simbrief_active)

    def _show_about(self):
        QMessageBox.about(
            self,
            "About AutoOrtho",
            f"AutoOrtho {__version__}\n\n"
            "On-demand orthophoto scenery streaming for X-Plane.",
        )

    def _persist_shell_state(self):
        self.cfg.general.window_width = self.width()
        self.cfg.general.window_height = self.height()
        self.cfg.general.window_x = self.x()
        self.cfg.general.window_y = self.y()
        self.cfg.general.last_page = getattr(
            self.cfg.general,
            "last_page",
            "Home",
        )
        self._persist_configuration()

    def _persist_configuration(self, *, notify=False):
        result = self.configuration_service.persist(
            create_missing=False,
        )
        if result.success:
            return True
        message = result.error.message
        if result.error.detail:
            message += f"\n\n{result.error.detail}"
        log.error(message)
        if notify:
            self.display_error(message)
        return False

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        # Use getattr() for all combo boxes as they may not exist during init
        if (
            obj is getattr(self, 'maptype_combo', None)
            or obj is getattr(self, 'max_zoom_mode_combo', None)
            or obj is getattr(self, 'fallback_level_combo', None)
            or (not self.system == "darwin" and obj is getattr(self, 'compressor_combo', None))
            or obj is getattr(self, 'format_combo', None)
            or obj is getattr(self, 'console_log_level_combo', None)
            or obj is getattr(self, 'file_log_level_combo', None)
            or obj is getattr(self, 'pipeline_mode_combo', None)
        ) and event.type() == QEvent.Type.Wheel:
            if not obj.hasFocus():
                event.ignore()
                return True
        return super().eventFilter(obj, event)

    def _settings_widgets(self):
        widgets = []
        for attr in self.SETTINGS_WIDGET_ATTRS:
            widget = getattr(self, attr, None)
            if widget is not None:
                widgets.append((attr, widget))
        return widgets

    @staticmethod
    def _settings_widget_value(widget):
        if isinstance(widget, QLineEdit):
            return widget.text()
        if isinstance(widget, QCheckBox):
            return widget.isChecked()
        if isinstance(widget, QComboBox):
            return widget.currentText()
        if isinstance(widget, (QSlider, QSpinBox, QDoubleSpinBox)):
            return widget.value()
        raise TypeError(f"Unsupported settings widget: {type(widget)!r}")

    def _snapshot_settings(self):
        snapshot = {
            attr: self._settings_widget_value(widget)
            for attr, widget in self._settings_widgets()
        }
        if hasattr(self, "missing_color"):
            snapshot["missing_color"] = (
                self.missing_color.red(),
                self.missing_color.green(),
                self.missing_color.blue(),
            )
        if hasattr(self, "_dynamic_zoom_manager"):
            snapshot["dynamic_zoom_steps"] = (
                self._dynamic_zoom_manager.save_to_config()
            )
        if hasattr(self, "expert_settings_page"):
            # Edits to live settings apply while streaming; only the others
            # need a restart (RESTART_REQUIRED_SETTINGS has the first key).
            live, restart = self._expert_pending_split()
            snapshot["expert_settings"] = restart
            snapshot["expert_live_settings"] = live
        if hasattr(self, "limits_editor"):
            snapshot["limits_editor"] = self.limits_editor.snapshot()
        if hasattr(self, "photo_settings"):
            snapshot["photo_options"] = self.photo_settings.snapshot()
            photo = dict(snapshot["photo_options"])
            snapshot["photo_enabled"] = photo["enabled"]
            snapshot["photo_auto_buildings"] = photo["auto_buildings"]
            snapshot["photo_hide_roads"] = photo["hide_roads"]
            snapshot["photo_cache_gb"] = photo["cache_gb"]
        if hasattr(self, "tuning_page"):
            snapshot["governor_mode"] = self.tuning_page.mode_combo.currentData()
        return snapshot

    def _initialize_settings_session(self):
        self.settings_session.dirty_changed.connect(
            self._update_settings_actions
        )
        self.settings_session.restart_required_changed.connect(
            self._update_settings_actions
        )
        self._hook_settings_widgets()
        self.settings_session.initialize(self._snapshot_settings())
        self._settings_tracking_ready = True
        self._update_settings_actions()
        self._on_tab_changed(self.tabs.currentIndex())

    def _hook_settings_widgets(self):
        for _, widget in self._settings_widgets():
            if widget.property("settingsTracked"):
                continue
            widget.setProperty("settingsTracked", True)
            if isinstance(widget, QLineEdit):
                widget.textChanged.connect(self._on_settings_control_changed)
            elif isinstance(widget, QCheckBox):
                widget.toggled.connect(self._on_settings_control_changed)
            elif isinstance(widget, QComboBox):
                widget.currentTextChanged.connect(
                    self._on_settings_control_changed
                )
            elif isinstance(widget, (QSlider, QSpinBox, QDoubleSpinBox)):
                widget.valueChanged.connect(self._on_settings_control_changed)

    def _on_settings_control_changed(self, *args):
        if (
            not self._settings_tracking_ready
            or self._restoring_settings
            or self._settings_observe_scheduled
        ):
            return
        self._settings_observe_scheduled = True
        QTimer.singleShot(0, self._observe_settings)

    def _observe_settings(self):
        self._settings_observe_scheduled = False
        if self._restoring_settings:
            return
        self.settings_session.observe(self._snapshot_settings())

    def _restore_settings_snapshot(self, snapshot):
        self._restoring_settings = True
        try:
            target_custom = snapshot.get("using_custom_tiles_check")
            if (
                target_custom is not None
                and bool(target_custom)
                != self.using_custom_tiles_check.isChecked()
            ):
                self.using_custom_tiles_check.blockSignals(True)
                self.using_custom_tiles_check.setChecked(bool(target_custom))
                self.using_custom_tiles_check.blockSignals(False)
                self.cfg.autoortho.using_custom_tiles = bool(target_custom)
                if self.phase3_active:
                    self.max_zoom_slider.setMaximum(
                        19 if target_custom else 17
                    )
                else:
                    self.refresh_settings_tab()

            for attr, widget in self._settings_widgets():
                if attr not in snapshot:
                    continue
                value = snapshot[attr]
                was_blocked = widget.blockSignals(True)
                try:
                    if isinstance(widget, QLineEdit):
                        widget.setText(str(value))
                    elif isinstance(widget, QCheckBox):
                        widget.setChecked(bool(value))
                    elif isinstance(widget, QComboBox):
                        widget.setCurrentText(str(value))
                    elif isinstance(
                        widget,
                        (QSlider, QSpinBox, QDoubleSpinBox),
                    ):
                        widget.setValue(value)
                finally:
                    widget.blockSignals(was_blocked)

            if "missing_color" in snapshot and hasattr(
                self,
                "missing_color",
            ):
                self.missing_color = QColor(*snapshot["missing_color"])
                self.update_missing_color_button()
            if "dynamic_zoom_steps" in snapshot and hasattr(
                self,
                "_dynamic_zoom_manager",
            ):
                self._dynamic_zoom_manager.load_from_config(
                    snapshot["dynamic_zoom_steps"]
                )
                self._update_dynamic_summary()
                if self.phase3_active:
                    self.dynamic_zoom_editor.set_manager(
                        self._dynamic_zoom_manager
                    )
            if "expert_settings" in snapshot and hasattr(
                self,
                "expert_settings_page",
            ):
                self.expert_settings_page.restore(
                    tuple(snapshot["expert_settings"])
                    + tuple(snapshot.get("expert_live_settings", ()))
                )
            if "limits_editor" in snapshot and hasattr(self, "limits_editor"):
                self.limits_editor.set_values(dict(snapshot["limits_editor"]))
            if "photo_options" in snapshot and hasattr(self, "photo_settings"):
                self.photo_settings.restore(dict(snapshot["photo_options"]))
            if "governor_mode" in snapshot and hasattr(self, "tuning_page"):
                self.tuning_page.set_mode(snapshot["governor_mode"])
            self._sync_essentials()
            self._schedule_target_cost()

            for method_name in (
                "_update_zoom_mode_visibility",
                "_update_prefetch_controls",
                "_update_predictive_dds_controls",
                "_update_fallback_extends_control",
                "_update_cached_texture_controls",
                "_update_pipeline_controls",
                "_update_builder_concurrency_labels",
                "_update_buffer_pool_label",
                "_on_time_exclusion_toggled",
                "on_seasons_enabled_toggled",
            ):
                method = getattr(self, method_name, None)
                if method is not None:
                    method()
            self._hook_settings_widgets()
        finally:
            self._restoring_settings = False

    def _update_settings_actions(self, *args):
        transitioning = self.runtime_state in (
            RuntimeState.STARTING,
            RuntimeState.STOPPING,
        )
        self.apply_button.setEnabled(
            self.settings_session.dirty and not transitioning
        )
        self.revert_button.setEnabled(
            self.settings_session.dirty and not transitioning
        )
        self.restart_notice_label.setVisible(
            self._restart_pending
            or (
                self.settings_session.dirty
                and self.settings_session.restart_required
            )
        )

    def _on_tab_changed(self, index):
        if not hasattr(self, "apply_button"):
            return
        page = self.tabs.widget(index)
        show_settings_actions = page not in (
            self.custom_map_widget,
            self.logs_widget,
        )
        self.apply_button.setVisible(show_settings_actions)
        self.revert_button.setVisible(show_settings_actions)

    def on_revert(self):
        if not self.settings_session.dirty:
            return True
        snapshot = self.settings_session.revert()
        self._restore_settings_snapshot(snapshot)
        self.save_config(persist=False, refresh_scenery=False)
        self.update_ui_log_level()
        self.update_file_log_level()
        self._update_settings_actions()
        self.update_status_bar("Pending configuration changes reverted.")
        return True

    def _resolve_pending_settings(self, *, for_start=False):
        if not self.settings_session.dirty:
            return True

        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Warning)
        if for_start:
            dialog.setWindowTitle("Pending Configuration Changes")
            dialog.setText(
                "Apply pending configuration changes before starting?"
            )
            apply_button = dialog.addButton(
                "Apply and Start",
                QMessageBox.ButtonRole.AcceptRole,
            )
            discard_button = dialog.addButton(
                "Start With Saved Settings",
                QMessageBox.ButtonRole.DestructiveRole,
            )
        else:
            dialog.setWindowTitle("Unsaved Configuration Changes")
            dialog.setText("Save pending configuration changes before quitting?")
            apply_button = dialog.addButton(
                "Apply",
                QMessageBox.ButtonRole.AcceptRole,
            )
            discard_button = dialog.addButton(
                "Discard",
                QMessageBox.ButtonRole.DestructiveRole,
            )
        cancel_button = dialog.addButton(
            QMessageBox.StandardButton.Cancel
        )
        dialog.setDefaultButton(cancel_button)
        dialog.exec()

        clicked = dialog.clickedButton()
        if clicked is apply_button:
            return bool(self.on_save())
        if clicked is discard_button:
            return bool(self.on_revert())
        return False

    def showEvent(self, event):
        super().showEvent(event)
        if not self._setup_wizard_checked:
            QTimer.singleShot(0, self._maybe_show_setup_wizard)
        self._apply_window_quiet()

    # Hidden or minimized, nothing on screen needs a refresh every second;
    # the tray summary still updates (performance plan, item 5: the parent
    # used 4 % of a core while doing nothing the flight needs).
    _QUIET_REFRESH_MS = 5000
    _QUIET_TIMERS = (("shell_status_timer", 1000), ("_tuning_timer", 1000))

    def hideEvent(self, event):
        super().hideEvent(event)
        self._apply_window_quiet()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._apply_window_quiet()

    def _apply_window_quiet(self):
        quiet = (not self.isVisible()) or self.isMinimized()
        if quiet == getattr(self, "_window_quiet", False):
            return
        self._window_quiet = quiet
        for name, normal_ms in self._QUIET_TIMERS:
            timer = getattr(self, name, None)
            if timer is not None:
                timer.setInterval(self._QUIET_REFRESH_MS if quiet else normal_ms)
        if not quiet:
            # Shown again: bring the pages up to date at once.
            for refresh in ("_refresh_tuning", "_update_shell_status"):
                method = getattr(self, refresh, None)
                if method is not None:
                    try:
                        method()
                    except Exception as exc:
                        log.debug("Refresh after showing failed: %s", exc)

    def _readiness_values(self):
        values = self._current_configuration_input().__dict__.copy()
        values["storage_safety_margin_gb"] = str(
            self.storage_safety_margin_spin.value()
            if hasattr(self, "storage_safety_margin_spin")
            else getattr(self.cfg.scenery, "storage_safety_margin_gb", 2)
        )
        return values

    def _scenery_choices(self):
        choices = []
        for region in self.dl.regions.values():
            try:
                latest = region.get_latest_release()
                latest.parse()
                title = latest.name
                size_bytes = int(getattr(latest, "totalsize", 0) or 0)
            except Exception:
                title = region.region_id
                size_bytes = 0
            choices.append(
                SceneryChoice(
                    region_id=region.region_id,
                    title=title,
                    installed=region.local_rel is not None,
                    size_bytes=size_bytes,
                )
            )
        return choices

    def _schedule_readiness_checks(self, *args):
        if hasattr(self, "readiness_timer"):
            self.readiness_timer.start()

    def _start_readiness_checks_async(self):
        if self._closing:
            return
        if (
            self.readiness_worker is not None
            and self.readiness_worker.isRunning()
        ):
            return
        values = self._readiness_values()
        choices = self._scenery_choices()
        signature = self._readiness_state_signature(values, choices)
        worker = ServiceWorker(
            lambda cancel_event: self.readiness_service.check(
                values,
                choices,
                cancel_event=cancel_event,
            ),
            self,
        )
        worker.readiness_signature = signature
        self.readiness_worker = worker
        worker.completed.connect(
            lambda result, current=worker: (
                self._on_readiness_service_result(result, current)
            )
        )
        worker.finished.connect(
            lambda current=worker: self._on_readiness_worker_finished(
                current
            )
        )
        for label in self.readiness_labels.values():
            label.setText("◌ Checking…")
        worker.start()

    @staticmethod
    def _readiness_state_signature(values, choices):
        return (
            tuple(
                sorted(
                    (str(key), repr(value))
                    for key, value in values.items()
                )
            ),
            tuple(
                sorted(
                    (choice.region_id, bool(choice.selected))
                    for choice in choices
                )
            ),
        )

    def _on_readiness_service_result(self, result, worker):
        if self._closing:
            return
        if isinstance(result, Exception) or not result.success:
            self._start_requested_after_readiness = False
            return
        self._readiness_signature = worker.readiness_signature
        self._apply_readiness_state(result.value)
        if self._start_requested_after_readiness:
            self._start_requested_after_readiness = False
            QTimer.singleShot(0, self.on_run)

    def _on_readiness_worker_finished(self, worker):
        if self.readiness_worker is worker:
            self.readiness_worker = None
        if self._start_requested_after_readiness:
            QTimer.singleShot(0, self._start_readiness_checks_async)

    def _run_readiness_checks(self):
        """Compatibility synchronous check used by tests and explicit preflight."""
        result = self.readiness_service.check(
            self._readiness_values(),
            self._scenery_choices(),
        )
        if result.success:
            self._readiness_signature = self._readiness_state_signature(
                self._readiness_values(),
                self._scenery_choices(),
            )
            return self._apply_readiness_state(result.value)
        return self.current_readiness

    def _readiness_for_start(self):
        signature = self._readiness_state_signature(
            self._readiness_values(),
            self._scenery_choices(),
        )
        if (
            self.current_readiness is not None
            and self._readiness_signature == signature
        ):
            return self.current_readiness
        self._start_requested_after_readiness = True
        self._start_readiness_checks_async()
        self.update_status_bar("Checking readiness before starting…")
        return None

    def _apply_readiness_state(self, readiness):
        readiness = self._with_resource_check(readiness)
        self.current_readiness = readiness
        symbols = {
            ReadinessStatus.PENDING: "○",
            ReadinessStatus.SUCCESS: "✓",
            ReadinessStatus.WARNING: "!",
            ReadinessStatus.ERROR: "×",
        }
        for check in self.current_readiness.checks:
            label = self.readiness_labels.get(check.id)
            button = self.readiness_fix_buttons.get(check.id)
            if label is not None:
                label.setText(
                    f"{symbols[check.status]}  {check.title}: {check.message}"
                )
                label.setProperty(
                    "textRole",
                    {
                        ReadinessStatus.PENDING: "secondary",
                        ReadinessStatus.SUCCESS: "success",
                        ReadinessStatus.WARNING: "warning",
                        ReadinessStatus.ERROR: "error",
                    }[check.status],
                )
                repolish(label)
                label.setToolTip(check.fix_action)
            if button is not None:
                button.setVisible(check.status != ReadinessStatus.SUCCESS)
                button.setToolTip(check.fix_action)
        self._start_storage_scan()
        if self.phase3_active:
            self._update_shell_status()
        return self.current_readiness

    def _start_storage_scan(self):
        if self._closing:
            return
        if (
            self.storage_scan_worker is not None
            and self.storage_scan_worker.isRunning()
        ):
            return
        path = self.cache_dir_edit.text().strip()
        worker = StorageScanWorker(path)
        worker.generation = cache_budget(self.cfg).generation(path)
        worker.completed.connect(self._on_storage_scan_completed)
        worker.finished.connect(
            lambda current=worker: self._on_storage_scan_finished(current)
        )
        self.storage_scan_worker = worker
        self.cache_storage_label.setText("Calculating cache usage…")
        worker.start()

    def _on_storage_scan_completed(self, path, usage, free):
        if path != self.cache_dir_edit.text().strip():
            return
        if getattr(self, "_rescan_cache", False):
            return
        worker = getattr(self, "storage_scan_worker", None)
        if worker and getattr(worker, "generation", None) and worker.generation != cache_budget(self.cfg).generation(path):
            self._rescan_cache = True
            return
        summary = getattr(worker, "summary", None)
        self._cache_usage_bytes = summary.managed if summary else int(usage or 0)
        self._cache_usage_path = path
        self._storage_summary = summary
        photo = ""
        if summary:
            if hasattr(self, "photo_settings"):
                self.photo_settings.set_cache_summary(summary)
            saved = summary.saved
            self.cache_storage_label.setToolTip(
                f"Compiled textures  {format_bytes(summary.dds)}\n"
                f"Source imagery and image store  {format_bytes(summary.jpeg)}\n"
                f"Saved models  {format_bytes(saved.live)}  ·  {format_bytes(saved.protected)} kept\n"
                f"Awaiting removal  {format_bytes(saved.retiring)}\n"
                f"3D catalog and journal  {format_bytes(saved.overhead)}\n"
                f"Other files  {format_bytes(summary.other)}\n"
                "X-Plane's session files have a separate allowance."
            )
            if summary.problem:
                photo = "  ·  " + summary.problem
            elif saved.disk:
                photo = f"  ·  {format_bytes(saved.disk)} saved 3D"
                if saved.protected:
                    photo += f" ({format_bytes(saved.protected)} kept)"
        self._schedule_target_cost()
        self.cache_storage_label.setText(
            f"Cache on disk {format_bytes(usage)}{photo}  ·  {format_bytes(free)} free"
        )
        if self.phase3_active:
            self.home_page.set_cache(
                format_bytes(usage),
                detail=f"{format_bytes(free)} free{photo}",
            )

    def _on_storage_scan_finished(self, worker):
        if self.storage_scan_worker is worker:
            self.storage_scan_worker = None
        worker.deleteLater()
        if self.cache_dir_edit.text().strip() != worker.cache_path or getattr(self, "_rescan_cache", False):
            self._rescan_cache = False
            self._start_storage_scan()

    def _fix_readiness(self, check_id):
        if check_id == "setup-xplane":
            self.navigate_to("settings", "Setup & Storage")
            self.browse_folder(self.xplane_path_edit)
        elif check_id == "setup-storage":
            self.navigate_to("settings", "Setup & Storage")
            self.scenery_path_edit.setFocus()
        elif check_id == "setup-scenery":
            self.navigate_to("scenery-library")
        elif check_id == "setup-dependencies":
            check = (
                self.current_readiness.by_id(check_id)
                if self.current_readiness
                else None
            )
            QMessageBox.information(
                self,
                "FUSE Dependency Required",
                check.fix_action if check else "Install the required FUSE backend.",
            )

    def _maybe_show_setup_wizard(self, force=False):
        self._setup_wizard_checked = True
        setup_complete = bool(
            getattr(self.cfg.general, "setup_complete", False)
        )
        if force:
            self._show_setup_wizard()
            return
        if setup_complete:
            return
        if (
            self.setup_inference_worker is not None
            and self.setup_inference_worker.isRunning()
        ):
            return
        values = self._readiness_values()
        worker = ServiceWorker(
            lambda cancel_event: self.readiness_service.infer_complete(values),
            self,
        )
        self.setup_inference_worker = worker
        worker.completed.connect(self._setup_inference_completed)
        worker.finished.connect(
            lambda current=worker: self._setup_inference_finished(current)
        )
        worker.start()

    def _setup_inference_completed(self, result):
        if isinstance(result, Exception) or not result.success:
            self._show_setup_wizard()
            return
        if result.value:
            self.cfg.general.setup_complete = True
            if not self._persist_configuration(notify=True):
                self.cfg.general.setup_complete = False
            return
        self._show_setup_wizard()

    def _setup_inference_finished(self, worker):
        if self.setup_inference_worker is worker:
            self.setup_inference_worker = None

    def _show_setup_wizard(self):
        mode, zoom, airport, steps = self._target_from_controls()
        hw = hardware.cached() or hardware.basic()
        wizard = SetupWizard(
            initial_values=self._readiness_values(),
            scenery_choices=self._scenery_choices(),
            parent=self,
            target={
                "mode": mode,
                "max_zoom": zoom,
                "airport_zoom": airport,
                "steps": steps,
            },
            limit_values=(
                self.limits_editor.values()
                if hasattr(self, "limits_editor") else None
            ),
            hardware_info=hw,
            reserve_gb=guards.reserve_gb(self.cfg),
            maptype=self.maptype_combo.currentText(),
            max_connections=self._provider_max_connections(),
            paging_k=guards.paging_k(self.cfg),
            texture_format=guards.texture_format(self.cfg),
            disk_cache_gb=self.file_cache_slider.value(),
            streaming_locked=self.scenery_library_page.stream_panel.runtime_locked,
        )
        if wizard.exec() != QDialog.DialogCode.Accepted:
            return

        selected_paths = wizard.get_selected_paths()
        self._restoring_settings = True
        try:
            self.xplane_path_edit.setText(selected_paths["xplane_path"])
            self.scenery_path_edit.setText(selected_paths["scenery_path"])
            self.cache_dir_edit.setText(selected_paths["cache_dir"])
            self.lt_cache_dir_edit.setText(
                selected_paths["long_term_cache_dir"]
            )
            self.download_dir_edit.setText(selected_paths["download_dir"])
            # Older or test wizards may not have the quality and limits steps.
            if hasattr(wizard, "selected_target"):
                self._apply_wizard_target(wizard.selected_target())
            if hasattr(wizard, "selected_limits") and hasattr(self, "limits_editor"):
                self.limits_editor.set_values(wizard.selected_limits())
            if hasattr(wizard, "selected_disk_cache_gb"):
                self.file_cache_slider.setValue(wizard.selected_disk_cache_gb())
        finally:
            self._restoring_settings = False
        quality_page = getattr(wizard, "quality_page", None)
        if quality_page is not None and hasattr(self, "connection_test_panel"):
            result = quality_page.connection_panel.result
            if result is not None:
                self.connection_test_panel.result = result
                self.connection_test_panel.set_blocked("")
        self._schedule_target_cost()
        self.settings_session.observe(self._snapshot_settings())
        self.cfg.general.setup_complete = True
        if not self.on_save():
            self.cfg.general.setup_complete = False
            return

        self._run_readiness_checks()
        installing = False
        for region_id in wizard.get_selected_region_ids():
            region = self.dl.regions.get(region_id)
            if region is not None and region.local_rel is None:
                installing = True
                QTimer.singleShot(
                    0,
                    lambda rid=region_id: self.on_install_scenery(
                        rid,
                        skip_confirmation=True,
                    ),
                )
        # "Start AutoOrtho when setup finishes": not while scenery is still
        # being installed (it would mount half a region), and only once
        # streaming is set up (its folders are mounted at start).
        start_now = getattr(wizard, "start_now", None)
        start = callable(start_now) and start_now()
        selected_streaming = getattr(wizard, "selected_streaming", None)
        streaming = selected_streaming() if callable(selected_streaming) else None
        if streaming:
            self.scenery_library_page.stream_panel.fetch_choice.set_fetch_missing(
                bool(streaming.get("fetch_missing", True))
            )
            self._on_stream_enable(
                streaming["source"],
                streaming["overlays"],
                streaming["disk_limit_gb"],
                on_success=self.on_run if start and not installing else None,
            )
        if start:
            if installing:
                self.update_status_bar(
                    "Setup saved. Start streaming once the scenery has installed."
                )
            elif streaming:
                self.update_status_bar(
                    "Setup saved. AutoOrtho starts once scenery streaming is set up."
                )
            else:
                QTimer.singleShot(0, self.on_run)

    def create_setup_tab(self):
        """Create the setup configuration tab"""
        setup_widget = QWidget()
        self.setup_widget = setup_widget

        # Create scroll area for setup content
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        # Create the actual content widget
        setup_content = QWidget()
        layout = QVBoxLayout()
        layout.setSpacing(15)
        setup_content.setLayout(layout)

        self.readiness_group = QGroupBox("System Readiness")
        readiness_layout = QVBoxLayout(self.readiness_group)
        self.readiness_labels = {}
        self.readiness_fix_buttons = {}
        for check_id in (
            "setup-xplane",
            "setup-storage",
            "setup-dependencies",
            "setup-scenery",
        ):
            row = QHBoxLayout()
            label = QLabel("Pending…")
            label.setWordWrap(True)
            fix_button = StyledButton("Fix")
            fix_button.clicked.connect(
                lambda checked=False, cid=check_id: self._fix_readiness(cid)
            )
            row.addWidget(label, 1)
            row.addWidget(fix_button)
            readiness_layout.addLayout(row)
            self.readiness_labels[check_id] = label
            self.readiness_fix_buttons[check_id] = fix_button
        self.cache_storage_label = QLabel("")
        self.cache_storage_label.setStyleSheet(
            "color: #aaa; font-size: 11px;"
        )
        readiness_layout.addWidget(self.cache_storage_label)
        readiness_actions = QHBoxLayout()
        recheck_button = StyledButton("Run Checks")
        recheck_button.clicked.connect(self._start_readiness_checks_async)
        wizard_button = StyledButton("Setup Wizard…")
        wizard_button.clicked.connect(
            lambda: self._maybe_show_setup_wizard(force=True)
        )
        readiness_actions.addWidget(recheck_button)
        readiness_actions.addWidget(wizard_button)
        readiness_actions.addStretch()
        readiness_layout.addLayout(readiness_actions)
        layout.addWidget(self.readiness_group)

        # Paths group
        paths_group = QGroupBox("Paths Configuration")
        self.paths_group = paths_group
        self.path_browse_buttons = []
        paths_layout = QVBoxLayout()
        paths_group.setLayout(paths_layout)

        # Scenery path
        scenery_layout = QHBoxLayout()
        scenery_label = QLabel("Scenery Install Folder:") # Changed from "Custom Scenery folder:"
        scenery_label.setToolTip(
            "Directory where AutoOrtho scenery will be installed.\n"
            "This should be a your X-Plane Custom Scenery folder or another location."
        )
        scenery_layout.addWidget(scenery_label)
        self.scenery_path_edit = QLineEdit(self.cfg.paths.scenery_path)
        self.scenery_path_edit.setObjectName('scenery_path')
        self.scenery_path_edit.setToolTip(
            "Full path to your AutoOrtho scenery installation directory"
        )
        scenery_layout.addWidget(self.scenery_path_edit)
        browse_btn = StyledButton("Browse")
        self.path_browse_buttons.append(browse_btn)
        browse_btn.clicked.connect(
            lambda: self.browse_folder(self.scenery_path_edit)
        )
        scenery_layout.addWidget(browse_btn)
        paths_layout.addLayout(scenery_layout)

        # X-Plane path
        xplane_layout = QHBoxLayout()
        xplane_label = QLabel("X-Plane install dir:")
        xplane_label.setToolTip(
            "Your main X-Plane installation directory.\n"
            "This should contain the X-Plane application and\n"
            "the 'Custom Scenery' folder.\n"
            "Example: C:\\X-Plane 12\\ or /Applications/X-Plane 12/"
        )
        xplane_layout.addWidget(xplane_label)
        self.xplane_path_edit = QLineEdit(self.cfg.paths.xplane_path)
        self.xplane_path_edit.setObjectName('xplane_path')
        self.xplane_path_edit.setToolTip(
            "Full path to your X-Plane installation directory"
        )
        xplane_layout.addWidget(self.xplane_path_edit)
        browse_btn = StyledButton("Browse")
        self.path_browse_buttons.append(browse_btn)
        browse_btn.clicked.connect(
            lambda: self.browse_folder(self.xplane_path_edit)
        )
        xplane_layout.addWidget(browse_btn)
        paths_layout.addLayout(xplane_layout)

        # Cache dir
        cache_layout = QHBoxLayout()
        cache_label = QLabel("Image cache dir:")
        cache_label.setToolTip(
            "Directory for caching downloaded imagery.\n"
            "Should be on a fast drive (SSD recommended) with plenty of "
            "space.\n"
            "Cache helps reduce download times for frequently visited "
            "areas.\n"
            "Optimal: SSD with 50-500GB available space"
        )
        cache_layout.addWidget(cache_label)
        self.cache_dir_edit = QLineEdit(self.cfg.paths.cache_dir)
        self.cache_dir_edit.setObjectName('cache_dir')
        self.cache_dir_edit.setToolTip(
            "Full path to your image cache directory"
        )
        cache_layout.addWidget(self.cache_dir_edit)
        browse_btn = StyledButton("Browse")
        self.path_browse_buttons.append(browse_btn)
        browse_btn.clicked.connect(
            lambda: self.browse_folder(self.cache_dir_edit)
        )
        cache_layout.addWidget(browse_btn)
        paths_layout.addLayout(cache_layout)

        # Long-term cache dir
        lt_cache_layout = QHBoxLayout()
        lt_cache_label = QLabel("Long-term cache dir:")
        lt_cache_label.setToolTip(
            "Optional permanent cache directory (e.g. large slow disk or\n"
            "network share). Leave empty to disable.\n"
            "Chunks are stored here permanently and promoted to local\n"
            "cache on access, avoiding re-downloads across reinstalls."
        )
        lt_cache_layout.addWidget(lt_cache_label)
        self.lt_cache_dir_edit = QLineEdit(
            str(getattr(self.cfg.paths, 'long_term_cache_dir', '') or '')
        )
        self.lt_cache_dir_edit.setObjectName('long_term_cache_dir')
        self.lt_cache_dir_edit.setPlaceholderText("Optional — leave empty to disable")
        self.lt_cache_dir_edit.setToolTip(
            "Full path to long-term cache directory"
        )
        lt_cache_layout.addWidget(self.lt_cache_dir_edit)
        browse_btn = StyledButton("Browse")
        self.path_browse_buttons.append(browse_btn)
        browse_btn.clicked.connect(
            lambda: self.browse_folder(self.lt_cache_dir_edit)
        )
        lt_cache_layout.addWidget(browse_btn)
        paths_layout.addLayout(lt_cache_layout)

        # Download dir
        download_layout = QHBoxLayout()
        download_label = QLabel("Temp download dir:")
        download_label.setToolTip(
            "Temporary directory for downloading scenery packages.\n"
            "Should have enough space for large scenery downloads "
            "(10-50GB).\n"
            "Files are deleted after successful installation.\n"
            "Can be on any drive with sufficient free space."
        )
        download_layout.addWidget(download_label)
        self.download_dir_edit = QLineEdit(self.cfg.paths.download_dir)
        self.download_dir_edit.setObjectName('download_dir')
        self.download_dir_edit.setToolTip(
            "Full path to temporary download directory"
        )
        download_layout.addWidget(self.download_dir_edit)
        browse_btn = StyledButton("Browse")
        self.path_browse_buttons.append(browse_btn)
        browse_btn.clicked.connect(
            lambda: self.browse_folder(self.download_dir_edit)
        )
        download_layout.addWidget(browse_btn)
        paths_layout.addLayout(download_layout)

        self.setup_validation_label = QLabel("")
        self.setup_validation_label.setWordWrap(True)
        self.setup_validation_label.setStyleSheet(
            "color: #ff8a80; padding: 8px; background: #3a2a2a; "
            "border-radius: 4px;"
        )
        self.setup_validation_label.hide()
        paths_layout.addWidget(self.setup_validation_label)

        layout.addWidget(paths_group)

        # Startup settings
        options_group = QGroupBox("Startup and Window")
        self.options_group = options_group
        options_layout = QVBoxLayout()
        options_group.setLayout(options_layout)

        self.showconfig_check = QCheckBox("Open the AutoOrtho window at launch")
        self.showconfig_check.setChecked(self.cfg.general.showconfig)
        self.showconfig_check.setObjectName('showconfig')
        self.showconfig_check.setToolTip(
            "If enabled, the configuration window will always appear on "
            "startup.\n"
            "If disabled, AutoOrtho will start directly without showing "
            "this window.\n"
            "Recommended: Enabled until you're satisfied with your "
            "configuration."
        )
        options_layout.addWidget(self.showconfig_check)

        layout.addWidget(options_group)

        # Imagery provider selection belongs with imagery rather than startup.
        imagery_source_group = QGroupBox("Imagery Source")
        self.imagery_source_group = imagery_source_group
        imagery_source_layout = QVBoxLayout(imagery_source_group)

        # Map type
        maptype_layout = QHBoxLayout()
        maptype_label = QLabel("&Imagery source:")
        maptype_label.setToolTip(
            "Force AutoOrtho to use a specific imagery source:\n"
            "• Use tile default: Use source based on the tile default. For example display ARC if using custom ARC tiles.\n"
            "• BI (Bing): High quality, good worldwide coverage\n"
            "• NAIP: Very high quality for USA only\n"
            "• EOX: Good for Europe and some other regions\n"
            "• USGS: USA government imagery\n"
            "• Firefly: Alternative commercial source\n"
            "• GO2: Google Maps\n"
            "• ARC: ArcGIS\n"
            "• YNDX: Yandex Maps\n"
            "• APPLE: Apple Maps"
        )
        maptype_layout.addWidget(maptype_label)
        self.maptype_combo = QComboBox()
        self.maptype_combo.installEventFilter(self)
        self.maptype_combo.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel
        self.maptype_combo.addItems(MAPTYPES)
        self.maptype_combo.setCurrentText(self.cfg.autoortho.maptype_override)
        self.maptype_combo.setObjectName('maptype_override')
        maptype_label.setBuddy(self.maptype_combo)
        self.maptype_combo.setToolTip(
            "Select a specific map provider. Use Auto to use the source based on the tile default (base scenery uses BI)."
        )
        maptype_layout.addWidget(self.maptype_combo)

        self.maptype_switch_btn = QPushButton("Switch")
        self.maptype_switch_btn.setToolTip(
            "Apply the new map type to all new tiles without restarting."
        )
        self.maptype_switch_btn.setVisible(False)
        self.maptype_switch_btn.clicked.connect(self._on_maptype_switch)
        maptype_layout.addWidget(self.maptype_switch_btn)

        self.maptype_combo.currentTextChanged.connect(self._on_maptype_combo_changed)

        maptype_layout.addStretch()
        imagery_source_layout.addLayout(maptype_layout)

        layout.addWidget(imagery_source_group)

        # Compatibility settings affect installed scenery, not the app shell.
        scenery_compatibility_group = QGroupBox("Scenery Compatibility")
        self.scenery_compatibility_group = scenery_compatibility_group
        scenery_compatibility_layout = QVBoxLayout(
            scenery_compatibility_group
        )

        self.simheaven_compat_check = QCheckBox("SimHeaven compatibility mode")
        self.simheaven_compat_check.setChecked(self.cfg.autoortho.simheaven_compat)
        self.simheaven_compat_check.setObjectName('simheaven_compat')
        self.simheaven_compat_check.setToolTip(
            "Enable this if you are using SimHeaven scenery.\n"
            "This will disable AutoOrtho Overlays to use the SimHeaven "
            "overlay instead. This is done by changing values within scenery_packs.ini.\n"
            "Use with caution, this may cause issues with other scenery packs."
        )
        scenery_compatibility_layout.addWidget(
            self.simheaven_compat_check
        )


        self.simheaven_compat_check.stateChanged.connect(self.on_simheaven_compat_check)

        scenery_compatibility_layout.addSpacing(10)

        self.using_custom_tiles_check = QCheckBox(
            "Enable custom Ortho4XP tiles"
        )
        self.using_custom_tiles_check.setChecked(self.cfg.autoortho.using_custom_tiles)
        self.using_custom_tiles_check.setObjectName('using_custom_tiles')
        self.using_custom_tiles_check.setToolTip(
            "Enable this if you are using custom build Ortho4XP tiles instead or along with base scenery packages from autoortho.\n"
            "NOTE: By using this option the Max Zoom near airports setting will be ignored and all tiles will be capped to the general max zoom level you set in advanced settings."
        )

        self.using_custom_tiles_check.stateChanged.connect(self.on_using_custom_tiles_check)
        scenery_compatibility_layout.addWidget(
            self.using_custom_tiles_check
        )

        layout.addWidget(scenery_compatibility_group)

        # SimBrief Integration group
        simbrief_group = QGroupBox("SimBrief Integration")
        self.simbrief_group = simbrief_group
        simbrief_layout = QVBoxLayout()
        simbrief_group.setLayout(simbrief_layout)

        # User ID row
        userid_layout = QHBoxLayout()
        userid_label = QLabel("SimBrief User ID:")
        userid_label.setToolTip(
            "Your SimBrief Pilot ID.\n"
            "Find it at: SimBrief → Account Settings → Pilot ID"
        )
        userid_layout.addWidget(userid_label)
        
        self.simbrief_userid_edit = QLineEdit(
            str(getattr(self.cfg.simbrief, 'userid', '')) if hasattr(self.cfg, 'simbrief') else ''
        )
        self.simbrief_userid_edit.setObjectName('simbrief_userid')
        self.simbrief_userid_edit.setPlaceholderText("Enter your SimBrief Pilot ID")
        self.simbrief_userid_edit.setToolTip("Your SimBrief Pilot ID (numeric)")
        self.simbrief_userid_edit.textChanged.connect(self._on_simbrief_userid_changed)
        userid_layout.addWidget(self.simbrief_userid_edit)
        
        simbrief_layout.addLayout(userid_layout)

        # Button row for Fetch and Unload
        simbrief_btn_layout = QHBoxLayout()
        simbrief_btn_layout.setSpacing(10)
        
        # Fetch button (only visible when userid is set)
        self.simbrief_fetch_btn = StyledButton("Fetch Flight Data")
        self.simbrief_fetch_btn.setToolTip("Fetch the latest flight plan from SimBrief")
        self.simbrief_fetch_btn.clicked.connect(self._on_simbrief_fetch)
        simbrief_btn_layout.addWidget(self.simbrief_fetch_btn)
        
        # Unload button (only visible when flight data is loaded)
        self.simbrief_unload_btn = StyledButton("Unload Flight")
        self.simbrief_unload_btn.setToolTip("Clear the loaded flight plan data")
        self.simbrief_unload_btn.clicked.connect(self._on_simbrief_unload)
        self.simbrief_unload_btn.hide()  # Hidden until flight is loaded
        simbrief_btn_layout.addWidget(self.simbrief_unload_btn)
        
        simbrief_btn_layout.addStretch()
        simbrief_layout.addLayout(simbrief_btn_layout)

        # Flight info display area (hidden initially)
        self.simbrief_info_frame = QFrame()
        self.simbrief_info_frame.setStyleSheet("""
            QFrame {
                background-color: #2A2A2A;
                border: 1px solid #3A3A3A;
                border-radius: 6px;
                padding: 10px;
            }
        """)
        simbrief_info_layout = QVBoxLayout()
        simbrief_info_layout.setSpacing(8)
        self.simbrief_info_frame.setLayout(simbrief_info_layout)

        # Flight route header
        self.simbrief_route_label = QLabel("")
        self.simbrief_route_label.setStyleSheet("""
            QLabel {
                font-size: 16px;
                font-weight: bold;
                color: #6da4e3;
            }
        """)
        simbrief_info_layout.addWidget(self.simbrief_route_label)

        # Flight details grid
        self.simbrief_details_label = QLabel("")
        self.simbrief_details_label.setStyleSheet("""
            QLabel {
                color: #E0E0E0;
                font-size: 13px;
            }
        """)
        self.simbrief_details_label.setWordWrap(True)
        simbrief_info_layout.addWidget(self.simbrief_details_label)

        # Error label (hidden initially)
        self.simbrief_error_label = QLabel("")
        self.simbrief_error_label.setStyleSheet("""
            QLabel {
                color: #ff6b6b;
                font-size: 13px;
                padding: 8px;
                background-color: #3a2a2a;
                border-radius: 4px;
            }
        """)
        self.simbrief_error_label.setWordWrap(True)
        self.simbrief_error_label.hide()
        simbrief_info_layout.addWidget(self.simbrief_error_label)

        # Toggle for using flight data (only visible when flight data is loaded)
        self.simbrief_use_flight_data_check = QCheckBox(
            "Use Flight Data for Dynamic Zoom Level and Pre-fetching Calculations"
        )
        self.simbrief_use_flight_data_check.setToolTip(
            "When enabled, AutoOrtho uses the SimBrief flight plan to:\n\n"
            "• Dynamic Zoom: Uses conservative AGL (Above Ground Level) altitude\n"
            "  to determine the appropriate zoom level for tiles.\n\n"
            "• Pre-fetching: Downloads tiles along your flight path ahead of time,\n"
            "  at the appropriate zoom level for each waypoint's AGL altitude.\n\n"
            "Conservative AGL calculation (when multiple waypoints are nearby):\n"
            "  • Uses LOWEST flight altitude (MSL) - accounts for descent\n"
            "  • Uses HIGHEST ground elevation - accounts for mountains\n"
            "  • AGL = lowest_MSL - highest_ground = most conservative result\n\n"
            "Why AGL? It represents actual height above terrain:\n"
            "  • 10,000ft MSL over 5,000ft mountains = 5,000ft AGL (higher zoom)\n"
            "  • 10,000ft MSL over ocean = 10,000ft AGL (lower zoom)\n\n"
            "If you deviate more than 40nm from the route, AutoOrtho falls back\n"
            "to DataRef-based AGL calculations using X-Plane's y_agl dataref."
        )
        # Load saved value from config
        use_flight_data = False
        if hasattr(self.cfg, 'simbrief'):
            use_flight_data = getattr(self.cfg.simbrief, 'use_flight_data', False)
            if isinstance(use_flight_data, str):
                use_flight_data = use_flight_data.lower() in ('true', '1', 'yes', 'on')
        self.simbrief_use_flight_data_check.setChecked(use_flight_data)
        self.simbrief_use_flight_data_check.setObjectName('simbrief_use_flight_data')
        self.simbrief_use_flight_data_check.hide()  # Hidden until flight data is loaded
        # Connect for immediate effect - allows loading SimBrief data after pressing Run
        self.simbrief_use_flight_data_check.stateChanged.connect(self._on_use_flight_data_changed)
        simbrief_info_layout.addWidget(self.simbrief_use_flight_data_check)

        # Route settings container (visible when flight data is loaded and use_flight_data is checked)
        self.simbrief_route_settings_frame = QFrame()
        self.simbrief_route_settings_frame.setStyleSheet("""
            QFrame {
                background-color: #333333;
                border: 1px solid #454545;
                border-radius: 6px;
                padding: 8px;
                margin-top: 8px;
            }
        """)
        route_settings_layout = QVBoxLayout()
        route_settings_layout.setSpacing(10)
        self.simbrief_route_settings_frame.setLayout(route_settings_layout)

        route_settings_header = QLabel("Route Calculation Settings")
        route_settings_header.setStyleSheet("""
            QLabel {
                font-size: 13px;
                font-weight: bold;
                color: #B0B0B0;
                border: none;
                padding: 0px;
                margin-bottom: 4px;
            }
        """)
        route_settings_layout.addWidget(route_settings_header)

        # Route Consideration Radius
        consideration_layout = QHBoxLayout()
        consideration_label = QLabel("Route Consideration Radius:")
        consideration_label.setToolTip(
            "Radius in nautical miles to consider waypoints when calculating\n"
            "the altitude for a tile.\n\n"
            "When determining the zoom level for a tile, AutoOrtho looks at all\n"
            "waypoints within this radius and uses the lowest altitude among them.\n"
            "This ensures that when approaching lower altitude segments (like\n"
            "descent or approach), tiles are fetched at an appropriate zoom level.\n\n"
            "• Larger values: More conservative, fetches higher quality tiles earlier\n"
            "• Smaller values: More accurate to current position, but may need to\n"
            "  re-fetch tiles as you approach lower altitude segments\n\n"
            "Default: 50 nm\n\n"
            "ℹ Changes take effect immediately. Use 'Save Config' to persist\n"
            "the value for future sessions."
        )
        consideration_layout.addWidget(consideration_label)
        
        self.simbrief_consideration_radius_spin = ModernSpinBox()
        self.simbrief_consideration_radius_spin.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel
        self.simbrief_consideration_radius_spin.setMinimum(10)
        self.simbrief_consideration_radius_spin.setMaximum(200)
        self.simbrief_consideration_radius_spin.setSuffix(" nm")
        consideration_value = 50
        if hasattr(self.cfg, 'simbrief'):
            consideration_value = int(getattr(self.cfg.simbrief, 'route_consideration_radius_nm', 50))
        self.simbrief_consideration_radius_spin.setValue(consideration_value)
        self.simbrief_consideration_radius_spin.setToolTip(
            "Radius (nm) to search for waypoints when calculating tile altitude"
        )
        self.simbrief_consideration_radius_spin.valueChanged.connect(
            self._on_route_consideration_radius_changed
        )
        consideration_layout.addWidget(self.simbrief_consideration_radius_spin)
        consideration_layout.addStretch()
        route_settings_layout.addLayout(consideration_layout)

        # Route Deviation Threshold
        deviation_layout = QHBoxLayout()
        deviation_label = QLabel("Route Deviation Threshold:")
        deviation_label.setToolTip(
            "Maximum distance in nautical miles the aircraft can deviate from\n"
            "the flight plan before falling back to DataRef-based calculations.\n\n"
            "When you fly off-route (e.g., ATC vectors, weather avoidance, or\n"
            "free flight), the flight plan altitudes may no longer be accurate.\n"
            "If you exceed this distance from the nearest route segment, AutoOrtho\n"
            "will switch to using X-Plane's y_agl DataRef for altitude instead.\n\n"
            "• Larger values: Trust flight plan longer when deviating\n"
            "• Smaller values: Switch to DataRef sooner for accuracy\n\n"
            "Default: 40 nm\n\n"
            "ℹ Changes take effect immediately. Use 'Save Config' to persist\n"
            "the value for future sessions."
        )
        deviation_layout.addWidget(deviation_label)
        
        self.simbrief_deviation_threshold_spin = ModernSpinBox()
        self.simbrief_deviation_threshold_spin.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel
        self.simbrief_deviation_threshold_spin.setMinimum(5)
        self.simbrief_deviation_threshold_spin.setMaximum(100)
        self.simbrief_deviation_threshold_spin.setSuffix(" nm")
        deviation_value = 40
        if hasattr(self.cfg, 'simbrief'):
            deviation_value = int(getattr(self.cfg.simbrief, 'route_deviation_threshold_nm', 40))
        self.simbrief_deviation_threshold_spin.setValue(deviation_value)
        self.simbrief_deviation_threshold_spin.setToolTip(
            "Distance (nm) from route before falling back to DataRef altitude"
        )
        self.simbrief_deviation_threshold_spin.valueChanged.connect(
            self._on_route_deviation_threshold_changed
        )
        deviation_layout.addWidget(self.simbrief_deviation_threshold_spin)
        deviation_layout.addStretch()
        route_settings_layout.addLayout(deviation_layout)

        # Prefetch while parked checkbox
        prefetch_parked_layout = QHBoxLayout()
        self.simbrief_prefetch_parked_check = QCheckBox("Prefetch while parked")
        prefetch_parked_value = True
        if hasattr(self.cfg, 'simbrief'):
            val = getattr(self.cfg.simbrief, 'prefetch_while_parked', True)
            if isinstance(val, str):
                prefetch_parked_value = val.lower() in ('true', '1', 'yes', 'on')
            else:
                prefetch_parked_value = bool(val)
        self.simbrief_prefetch_parked_check.setChecked(prefetch_parked_value)
        self.simbrief_prefetch_parked_check.setToolTip(
            "Start prefetching the route immediately when flight plan is loaded.\n\n"
            "When enabled:\n"
            "  • Prefetching starts while parked at the gate\n"
            "  • Uses known route to fetch tiles ahead of time\n"
            "  • Great for loading flight plans before departure\n\n"
            "When disabled:\n"
            "  • Prefetching only starts once airborne and on-route\n"
            "  • Matches velocity-based prefetch behavior"
        )
        self.simbrief_prefetch_parked_check.stateChanged.connect(
            self._on_prefetch_while_parked_changed
        )
        prefetch_parked_layout.addWidget(self.simbrief_prefetch_parked_check)
        prefetch_parked_layout.addStretch()
        route_settings_layout.addLayout(prefetch_parked_layout)
        
        # Route Prefetch Radius note (moved to unified setting in Advanced)
        prefetch_note_layout = QHBoxLayout()
        prefetch_note_label = QLabel(
            "ℹ Prefetch radius is in Settings → Streaming"
        )
        prefetch_note_label.setStyleSheet("color: #8ab4f8; font-style: italic;")
        prefetch_note_label.setToolTip(
            "The prefetch radius setting has been unified for both SimBrief\n"
            "and velocity-based prefetching.\n\n"
            "Go to: Settings → Streaming → Prefetch radius\n\n"
            "This single setting controls how wide a corridor of tiles is\n"
            "prefetched around your flight path, regardless of whether you're\n"
            "using SimBrief flight plans or simple heading-based prediction."
        )
        prefetch_note_layout.addWidget(prefetch_note_label)
        prefetch_note_layout.addStretch()
        route_settings_layout.addLayout(prefetch_note_layout)

        self.simbrief_route_settings_frame.hide()  # Hidden until use_flight_data is checked
        simbrief_info_layout.addWidget(self.simbrief_route_settings_frame)

        self.simbrief_info_frame.hide()
        simbrief_layout.addWidget(self.simbrief_info_frame)

        # Store the current flight data
        self.simbrief_flight_data = None
        self.simbrief_fetch_worker = None

        # Update initial visibility
        self._update_simbrief_ui_state()

        layout.addWidget(simbrief_group)
    
        # Set the content widget to the scroll area
        scroll_area.setWidget(setup_content)
        layout.addStretch()

        # Create the main layout for the tab
        tab_layout = QVBoxLayout()
        tab_layout.setContentsMargins(0, 0, 0, 0)
        tab_layout.addWidget(scroll_area)
        setup_widget.setLayout(tab_layout)

        self.tabs.addTab(setup_widget, "Setup")

    def create_settings_tab(self):
        """Create the advanced settings configuration tab"""
        settings_widget = QWidget()
        self.settings_widget = settings_widget

        # Create scroll area for settings content
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        # Create the actual content widget
        settings_content = QWidget()
        self.settings_layout = QVBoxLayout()
        self.settings_layout.setSpacing(15)
        settings_content.setLayout(self.settings_layout)

        self.refresh_settings_tab()
        

        # Set the content widget to the scroll area
        scroll_area.setWidget(settings_content)

        # Create the main layout for the tab
        tab_layout = QVBoxLayout()
        tab_layout.setContentsMargins(0, 0, 0, 0)
        tab_layout.addWidget(scroll_area)
        settings_widget.setLayout(tab_layout)

        self.tabs.addTab(settings_widget, "Advanced Settings")

    def create_scenery_tab(self):
        """Create the scenery management tab"""
        scenery_widget = QWidget()
        self.scenery_widget = scenery_widget
        layout = QVBoxLayout()
        scenery_widget.setLayout(layout)

        # Scenery Settings group
        scenery_group = QGroupBox("Scenery Installation Settings")
        self.scenery_settings_group = scenery_group
        scenery_layout = QVBoxLayout()
        scenery_group.setLayout(scenery_layout)

        self.noclean_check = QCheckBox(
            "Keep downloaded installation files"
        )
        self.noclean_check.setChecked(self.cfg.scenery.noclean)
        self.noclean_check.setObjectName('noclean')
        self.noclean_check.setToolTip(
            "Keep downloaded scenery files after installation.\n"
            "Useful for reinstalling or sharing scenery packages.\n"
            "Warning: Can use significant disk space over time.\n"
            "Recommended: Disabled unless you need the original files."
        )
        scenery_layout.addWidget(self.noclean_check)

        # Max download workers
        dl_workers_layout = QHBoxLayout()
        dl_workers_label = QLabel("Parallel download workers:")
        dl_workers_label.setToolTip(
            "Number of files downloaded simultaneously.\n"
            "Higher values saturate your bandwidth faster,\n"
            "reducing total download time for multi-file packages.\n\n"
            "Recommended: 4 (default), 2 (slow connection), 8 (fast connection)"
        )
        dl_workers_layout.addWidget(dl_workers_label)

        self.max_download_workers_spin = ModernSpinBox()
        self.max_download_workers_spin.setFocusPolicy(Qt.StrongFocus)
        self.max_download_workers_spin.setRange(1, 8)
        dl_workers_value = 4
        try:
            dl_workers_value = int(self.cfg.scenery.max_download_workers)
        except (AttributeError, ValueError):
            pass
        self.max_download_workers_spin.setValue(dl_workers_value)
        self.max_download_workers_spin.setObjectName('max_download_workers')
        self.max_download_workers_spin.setToolTip(
            "Number of files downloaded simultaneously.\n"
            "Recommended: 4 (default), 2 (slow connection), 8 (fast connection)"
        )
        dl_workers_layout.addWidget(self.max_download_workers_spin)
        dl_workers_layout.addStretch()
        scenery_layout.addLayout(dl_workers_layout)

        storage_margin_layout = QHBoxLayout()
        storage_margin_label = QLabel("Free-space safety margin:")
        storage_margin_label.setToolTip(
            "Minimum disk space AutoOrtho keeps free when checking scenery "
            "downloads and storage locations."
        )
        self.storage_safety_margin_spin = QDoubleSpinBox()
        self.storage_safety_margin_spin.setRange(0.0, 100.0)
        self.storage_safety_margin_spin.setSingleStep(1.0)
        self.storage_safety_margin_spin.setDecimals(1)
        self.storage_safety_margin_spin.setSuffix(" GB")
        self.storage_safety_margin_spin.setValue(
            float(
                getattr(
                    self.cfg.scenery,
                    "storage_safety_margin_gb",
                    2,
                )
            )
        )
        storage_margin_layout.addWidget(storage_margin_label)
        storage_margin_layout.addWidget(self.storage_safety_margin_spin)
        storage_margin_layout.addStretch()
        scenery_layout.addLayout(storage_margin_layout)

        layout.addWidget(scenery_group)

        # Scenery Tab Seasons Settings group
        scenery_seasons_group = QGroupBox("Seasons Conversion Settings")
        self.scenery_seasons_group = scenery_seasons_group
        scenery_seasons_layout = QVBoxLayout()
        scenery_seasons_group.setLayout(scenery_seasons_layout)

        # Seasons convert workers
        seasons_convert_workers_row = QHBoxLayout()
        seasons_convert_workers_label = QLabel(
            "&Seasons conversion workers:"
        )
        self.seasons_convert_workers_slider = ModernSlider()
        self.seasons_convert_workers_slider.setRange(1, os.cpu_count())
        self.seasons_convert_workers_slider.setValue(int(self.cfg.seasons.seasons_convert_workers))
        self.seasons_convert_workers_slider.setObjectName('seasons_convert_workers')
        seasons_convert_workers_label.setBuddy(
            self.seasons_convert_workers_slider
        )
        self.seasons_convert_workers_slider.setToolTip(
            "Number of workers to use for converting DSF to XP12 native seasons format.\n"
            "More workers = faster conversion but higher CPU and RAM usage.\n"
            "Recommended: 4 and work your way up from there depending on your system."
        )
        self.seasons_convert_workers_value_label = QLabel(f"{self.cfg.seasons.seasons_convert_workers} workers")
        self.seasons_convert_workers_slider.valueChanged.connect(
            lambda v: self.seasons_convert_workers_value_label.setText(f"{v} workers")
        )
        seasons_convert_workers_row.addWidget(seasons_convert_workers_label)
        seasons_convert_workers_row.addWidget(self.seasons_convert_workers_slider)
        seasons_convert_workers_row.addWidget(self.seasons_convert_workers_value_label)
        scenery_seasons_layout.addLayout(seasons_convert_workers_row)

        # Compress DSF
        compress_dsf_row = QHBoxLayout()
        self.compress_dsf_check = QCheckBox("Compress DSF after conversion")
        self.compress_dsf_check.setChecked(self.cfg.seasons.compress_dsf)
        self.compress_dsf_check.setObjectName('compress_dsf')
        self.compress_dsf_check.setToolTip("Compress DSF to 7z format after conversion to XP12 format")
        compress_dsf_row.addWidget(self.compress_dsf_check)
        scenery_seasons_layout.addLayout(compress_dsf_row)

        layout.addWidget(scenery_seasons_group)
        layout.addWidget(QLabel("Remember to Save Config after making any changes to settings."))

        # Create scroll area for scenery list
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        self.scenery_content = QWidget()
        self.scenery_layout = QVBoxLayout()
        self.scenery_content.setLayout(self.scenery_layout)

        scroll_area.setWidget(self.scenery_content)
        layout.addWidget(scroll_area)

        # Refresh scenery list
        self.refresh_scenery_list()

        self.tabs.addTab(scenery_widget, "Scenery")

    def create_logs_tab(self):
        """Create the logs tab"""
        logs_widget = QWidget()
        self.logs_widget = logs_widget
        layout = QVBoxLayout()
        layout.setContentsMargins(10, 10, 10, 10)
        logs_widget.setLayout(layout)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        layout.addWidget(self.log_text)

        self.tabs.addTab(logs_widget, "Logs")
        
        # Set up the UI logging handler now that log_text exists
        self.setup_ui_logging()

    def create_custom_map_tab(self):
        """Create the legacy Custom Map tab, which links to the map page."""
        custom_map_widget = QWidget()
        self.custom_map_widget = custom_map_widget
        layout = QVBoxLayout()
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(15)
        custom_map_widget.setLayout(layout)

        layout.addStretch()

        # Info label
        info_label = QLabel(
            "The Custom Map lets you assign different map sources\n"
            "to individual 1-degree tiles."
        )
        info_label.setAlignment(Qt.AlignCenter)
        info_label.setStyleSheet("font-size: 14px; color: #ccc;")
        layout.addWidget(info_label)

        # Open button
        open_btn = QPushButton("Open Custom Map")
        open_btn.setStyleSheet(
            "QPushButton { font-size: 16px; font-weight: bold; padding: 12px 24px; }"
        )
        open_btn.setFixedWidth(320)
        open_btn.clicked.connect(
            lambda: self.navigate_to("flight-plan-map")
        )
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        btn_layout.addWidget(open_btn)
        btn_layout.addStretch()
        layout.addLayout(btn_layout)

        layout.addStretch()

        # Register config UI ref for worker notifications
        try:
            import flighttrack
            flighttrack.set_config_ui_ref(self)
        except ImportError:
            from autoortho import flighttrack
            flighttrack.set_config_ui_ref(self)

        self.tabs.addTab(custom_map_widget, "Map")

    def _on_custom_map_changed(self):
        """Tell running mount workers that the custom map was edited."""
        try:
            try:
                import flighttrack
            except ImportError:
                from autoortho import flighttrack
            flighttrack._notify_custom_map_workers()
        except Exception:
            log.debug("Custom map change notification failed", exc_info=True)

    def setup_ui_logging(self):
        """Set up the UI logging handler with the configured log level"""
        try:
            # Remove existing handler if present
            if hasattr(self, 'ui_log_handler') and self.ui_log_handler:
                logging.getLogger().removeHandler(self.ui_log_handler)
            
            # Create new handler
            self.ui_log_handler = QTextEditLogger(self.log_text)
            
            # Set the console log level from config
            console_level_str = getattr(self.cfg.general, 'console_log_level', 'INFO').upper()
            console_level = getattr(logging, console_level_str, logging.INFO)
            self.ui_log_handler.setLevel(console_level)
            
            # Set formatter
            formatter = logging.Formatter(
                '%(asctime)s - %(levelname)s - %(message)s',
                datefmt='%H:%M:%S'
            )
            self.ui_log_handler.setFormatter(formatter)
            
            # Add to root logger
            logging.getLogger().addHandler(self.ui_log_handler)
            
            # Update root logger level to ensure all messages can flow through
            self._update_root_logger_level()
            
            for message in (
                "=== AutoOrtho Logs ===",
                f"UI Log Level: {console_level_str}",
                f"File Log Level: {getattr(self.cfg.general, 'file_log_level', 'DEBUG').upper()}",
                f"Log file location: {self.cfg.paths.log_file}",
                "",
            ):
                self.ui_log_handler._append_text(message, logging.INFO)
            
            # Log initialization
            log.info(f"UI logging initialized at level: {console_level_str}")
        except Exception as e:
            # Try to display error in the text widget
            try:
                self.log_text.append(f"ERROR: Failed to setup UI logging: {e}")
            except Exception:
                pass
            log.error(f"Failed to setup UI logging: {e}")
    
    def update_ui_log_level(self):
        """Update the UI log handler level when config changes"""
        try:
            if hasattr(self, 'ui_log_handler') and self.ui_log_handler:
                console_level_str = getattr(self.cfg.general, 'console_log_level', 'INFO').upper()
                console_level = getattr(logging, console_level_str, logging.INFO)
                self.ui_log_handler.setLevel(console_level)
                
                # Also update any StreamHandler (terminal console) to match
                root_logger = logging.getLogger()
                for handler in root_logger.handlers:
                    if isinstance(handler, logging.StreamHandler) and not isinstance(handler, QTextEditLogger):
                        handler.setLevel(console_level)
                
                # Update root logger level to minimum of all handlers
                self._update_root_logger_level()
                
                log.info(f"UI log level updated to: {console_level_str}")
        except Exception as e:
            log.error(f"Failed to update UI log level: {e}")
    
    def on_console_log_level_changed(self, new_level):
        """Handle console log level change in UI"""
        try:
            self.cfg.general.console_log_level = new_level
            self.update_ui_log_level()
            log.info(f"Console/UI log level changed to: {new_level}")
        except Exception as e:
            log.error(f"Failed to change console log level: {e}")
    
    def on_file_log_level_changed(self, new_level):
        """Handle file log level change in UI"""
        try:
            self.cfg.general.file_log_level = new_level
            self.update_file_log_level()
            log.info(f"File log level changed to: {new_level}")
        except Exception as e:
            log.error(f"Failed to change file log level: {e}")
    
    def update_file_log_level(self):
        """Update the file log handler level when config changes"""
        try:
            file_level_str = getattr(self.cfg.general, 'file_log_level', 'DEBUG').upper()
            file_level = getattr(logging, file_level_str, logging.DEBUG)
            
            # Find and update the file handler
            root_logger = logging.getLogger()
            for handler in root_logger.handlers:
                # Check if this is a file handler (RotatingFileHandler or FileHandler)
                if isinstance(handler, (logging.handlers.RotatingFileHandler, logging.FileHandler)):
                    handler.setLevel(file_level)
                    log.info(f"File log level updated to: {file_level_str}")
                    break
            
            # Update root logger level to minimum of all handlers
            self._update_root_logger_level()
        except Exception as e:
            log.error(f"Failed to update file log level: {e}")
    
    def _update_root_logger_level(self):
        """Update root logger level to minimum of all active handlers
        
        This ensures that messages at any handler's level can flow through
        the root logger. Individual handlers then filter based on their own levels.
        """
        try:
            root_logger = logging.getLogger()
            
            # Find the minimum level across all handlers
            min_level = logging.CRITICAL  # Start with highest level
            handler_levels = []
            for handler in root_logger.handlers:
                if handler.level < min_level:
                    min_level = handler.level
                handler_name = handler.__class__.__name__
                handler_level_name = logging.getLevelName(handler.level)
                handler_levels.append(f"{handler_name}={handler_level_name}")
            
            # Set root logger to the minimum level so all messages can flow through
            if min_level != root_logger.level:
                old_level = logging.getLevelName(root_logger.level)
                root_logger.setLevel(min_level)
                level_name = logging.getLevelName(min_level)
                log.info(f"Root logger adjusted: {old_level} -> {level_name} (handlers: {', '.join(handler_levels)})")
        except Exception as e:
            log.error(f"Failed to update root logger level: {e}")

    @staticmethod
    def _move_layout_item(item, destination):
        widget = item.widget()
        child_layout = item.layout()
        if widget is not None:
            destination.addWidget(widget)
        elif child_layout is not None:
            destination.addLayout(child_layout)
        else:
            destination.addItem(item)

    def _partition_autoortho_settings(
        self,
        source_layout,
        performance_boundary,
        prefetch_boundary,
        pipeline_boundary,
    ):
        groups = {
            "imagery": QGroupBox("Quality Limits"),
            "performance": QGroupBox("Loading and Fallbacks"),
            "prefetch": QGroupBox("Prefetching and Predictive Loading"),
            "pipeline": QGroupBox("Engine, Network and Memory"),
        }
        layouts = {
            key: QVBoxLayout(group) for key, group in groups.items()
        }
        current = "imagery"
        while source_layout.count():
            item = source_layout.takeAt(0)
            widget = item.widget()
            if widget is performance_boundary:
                current = "performance"
                continue
            if widget is prefetch_boundary:
                current = "prefetch"
            elif widget is pipeline_boundary:
                current = "pipeline"
            self._move_layout_item(item, layouts[current])
        self.imagery_settings_group = groups["imagery"]
        self.performance_settings_group = groups["performance"]
        self.prefetch_settings_group = groups["prefetch"]
        self.pipeline_settings_group = groups["pipeline"]

    def refresh_settings_tab(self):
        """Refresh the settings tab"""
        while self.settings_layout.count():
            child = self.settings_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        cache_group = QGroupBox("Cache Settings")
        self.cache_settings_group = cache_group
        cache_layout = QVBoxLayout()
        cache_group.setLayout(cache_layout)

        # Memory cache limit
        mem_cache_layout = QHBoxLayout()
        mem_cache_label = QLabel("Memory cache (GB):")
        mem_cache_label.setToolTip(
            "Maximum RAM used for caching images in memory.\n"
            "Higher values improve performance but use more RAM.\n"
            "Optimal: 4-16GB depending on your system RAM.\n"
            "Don't exceed 25% of your total system RAM."
        )
        mem_cache_layout.addWidget(mem_cache_label)
        self.mem_cache_slider = ModernSlider()
        self.mem_cache_slider.setRange(2, 64)
        self.mem_cache_slider.setValue(
            int(float(self.cfg.cache.cache_mem_limit))
        )
        self.mem_cache_slider.setObjectName('cache_mem_limit')
        self.mem_cache_slider.setToolTip(
            "Drag to adjust maximum memory cache size in gigabytes"
        )
        self.mem_cache_label = QLabel(f"{self.cfg.cache.cache_mem_limit} GB")
        self.mem_cache_slider.valueChanged.connect(
            lambda v: self.mem_cache_label.setText(f"{v} GB")
        )
        mem_cache_layout.addWidget(self.mem_cache_slider)
        mem_cache_layout.addWidget(self.mem_cache_label)
        cache_layout.addLayout(mem_cache_layout)

        # File cache size
        file_cache_layout = QHBoxLayout()
        file_cache_label = QLabel("Disk cache soft limit (GiB)")
        file_cache_label.setToolTip(
            "Target for imagery and saved 3D. Background cleanup\n"
            "evicts the oldest compiled DDS data and source imagery after\n"
            "the cache exceeds this soft limit. Manual cleanup also uses\n"
            "this value as its target size.\n"
        )
        file_cache_layout.addWidget(file_cache_label)
        self.file_cache_slider = ModernSlider()
        self.file_cache_slider.setRange(0, 500)
        self.file_cache_slider.setSingleStep(5)
        self.file_cache_slider.setValue(
            int(float(self.cfg.cache.file_cache_size))
        )
        self.file_cache_slider.setObjectName('file_cache_size')
        self.file_cache_slider.setToolTip(
            "Total disk cache for satellite imagery and saved 3D models.\n"
            "Choose the 3D share in Photogrammetry.\n"
            "Background cleanup evicts the oldest entries after this soft\n"
            "limit is exceeded."
        )
        self.file_cache_label = QLabel(f"{self.cfg.cache.file_cache_size} GB")
        self.file_cache_slider.valueChanged.connect(
            lambda v: self.file_cache_label.setText(f"{v} GB")
        )
        file_cache_layout.addWidget(self.file_cache_slider)
        file_cache_layout.addWidget(self.file_cache_label)
        cache_layout.addLayout(file_cache_layout)

        # Packed imagery ([cache] chunk_store)
        self.chunk_store_check = QCheckBox(
            "Pack downloaded imagery into a few files (recommended)"
        )
        self.chunk_store_check.setChecked(
            self._config_flag(self.cfg.cache, "chunk_store", True)
        )
        self.chunk_store_check.setObjectName("chunk_store")
        self.chunk_store_check.setToolTip(
            "Keeps downloaded imagery in one database file per 10 degree\n"
            "square of the map instead of one file per image: far less CPU,\n"
            "antivirus work and disk space. An older cache is moved over in\n"
            "the background while you are not flying."
        )
        cache_layout.addWidget(self.chunk_store_check)
        chunk_store_note = QLabel(
            "Off: one file per image, as in AutoOrtho 3.4 and older. Imagery "
            "that is already packed is not used while this is off, so it is "
            "downloaded again."
        )
        chunk_store_note.setWordWrap(True)
        chunk_store_note.setProperty("textRole", "secondary")
        cache_layout.addWidget(chunk_store_note)

        # Auto clean checkbox row
        auto_clean_layout = QHBoxLayout()
        self.auto_clean_cache_check = QCheckBox("Auto clean file cache on AutoOrtho exit")
        self.auto_clean_cache_check.setChecked(self.cfg.cache.auto_clean_cache)
        self.auto_clean_cache_check.setObjectName('auto_clean_cache')
        self.auto_clean_cache_check.setToolTip(
            "Automatically clean cache when AutoOrtho exits.\n"
            "Note that this can take a long time."
        )
        auto_clean_layout.addWidget(self.auto_clean_cache_check)
        auto_clean_layout.addStretch()
        cache_layout.addLayout(auto_clean_layout)

        # Cache action buttons row
        cache_buttons_layout = QHBoxLayout()
        cache_buttons_layout.setSpacing(10)
        self.clean_cache_btn = StyledButton("Clean Cache")
        self.clean_cache_btn.clicked.connect(self.on_clean_cache)
        self.clean_cache_btn.setToolTip(
            "Delete cache files until the disk cache soft limit is reached.\n"
            "This will delete the oldest cached images first.\n"
            "If the cache is smaller than the clean limit, no files are deleted.\n"
            "Note that this can take a long time."
        )
        cache_buttons_layout.addWidget(self.clean_cache_btn)
        self.clean_jpegs_btn = StyledButton("Clean JPEG Files")
        self.clean_jpegs_btn.clicked.connect(self.on_clean_jpegs)
        self.clean_jpegs_btn.setToolTip(
            "Delete only JPEG files from the cache.\n"
            "DDS cache files are not affected.\n"
            "Use this to free up space from source images."
        )
        cache_buttons_layout.addWidget(self.clean_jpegs_btn)
        self.delete_cache_btn = StyledButton("Delete Cache")
        self.delete_cache_btn.clicked.connect(self.on_delete_cache)
        self.delete_cache_btn.setToolTip(
            "Delete all cache files.\n"
            "This should be faster than cleaning with a non-zero limit."
        )
        cache_buttons_layout.addWidget(self.delete_cache_btn)
        cache_buttons_layout.addStretch()
        cache_layout.addLayout(cache_buttons_layout)

        self.settings_layout.addWidget(cache_group)

        # AutoOrtho Settings group
        autoortho_group = QGroupBox("AutoOrtho Settings")
        self.autoortho_settings_group = autoortho_group
        autoortho_layout = QVBoxLayout()
        autoortho_group.setLayout(autoortho_layout)

        # Min zoom level
        min_zoom_layout = QHBoxLayout()
        min_zoom_label = QLabel("Minimum zoom level:")
        min_zoom_label.setToolTip(
            "Minimum detail level for imagery downloads.\n"
            "Higher values = program will attempt to always download higher quality imagery, but may miss some tiles.\n"
            "Lower values = program will download fallback to lower quality imagery, but will not miss any tiles.\n"
            "Optimal: 12 for most users since will always attempt to at least get an image at this level."
        )
        min_zoom_layout.addWidget(min_zoom_label)
        self.min_zoom_slider = ModernSlider()
        self.min_zoom_slider.setRange(12, 18)
        self.min_zoom_slider.setValue(int(self.cfg.autoortho.min_zoom))
        self.min_zoom_slider.setObjectName('min_zoom')
        self.min_zoom_slider.setToolTip(
            "Drag to adjust minimum zoom level (12=low detail, 18=high detail)"
        )
        self.min_zoom_label = QLabel(f"{self.cfg.autoortho.min_zoom}")
        self.min_zoom_slider.valueChanged.connect(
            lambda v: (
                self.validate_min_and_max_zoom("min")
            )
        )
        min_zoom_layout.addWidget(self.min_zoom_slider)
        min_zoom_layout.addWidget(self.min_zoom_label)
        # Expert setting now (settings refactor): the low-zoom base covers
        # far scenery, so this row stays hidden and min_zoom is edited in
        # All Settings (Expert). The slider still bounds the maximum zoom.
        self.min_zoom_widget = QWidget()
        self.min_zoom_widget.setLayout(min_zoom_layout)
        self.min_zoom_widget.setVisible(False)
        autoortho_layout.addWidget(self.min_zoom_widget)

        # === Max Zoom Mode Toggle ===
        # Allows switching between Fixed (single value) and Dynamic (altitude-based)
        max_zoom_mode_layout = QHBoxLayout()
        max_zoom_mode_label = QLabel("Maximum &detail mode:")
        max_zoom_mode_label.setToolTip(
            "Fixed: Use a single max zoom level for all tiles.\n"
            "Dynamic: Use different zoom levels based on aircraft altitude."
        )
        max_zoom_mode_layout.addWidget(max_zoom_mode_label)
        
        self.max_zoom_mode_combo = QComboBox()
        self.max_zoom_mode_combo.installEventFilter(self)
        self.max_zoom_mode_combo.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel
        self.max_zoom_mode_combo.addItems(["Fixed", "Dynamic"])
        current_mode = str(getattr(self.cfg.autoortho, 'max_zoom_mode', 'fixed')).lower()
        self.max_zoom_mode_combo.setCurrentText("Dynamic" if current_mode == "dynamic" else "Fixed")
        self.max_zoom_mode_combo.setToolTip(
            "Fixed: Single max zoom for all tiles (simpler)\n"
            "Dynamic: Altitude-based zoom levels (saves VRAM at altitude)"
        )
        max_zoom_mode_label.setBuddy(self.max_zoom_mode_combo)
        self.max_zoom_mode_combo.currentTextChanged.connect(self._on_zoom_mode_changed)
        max_zoom_mode_layout.addWidget(self.max_zoom_mode_combo)
        max_zoom_mode_layout.addStretch()
        autoortho_layout.addLayout(max_zoom_mode_layout)

        # === Fixed Mode Controls (wrapped in widget for show/hide) ===
        self.fixed_zoom_widget = QWidget()
        fixed_zoom_layout = QVBoxLayout(self.fixed_zoom_widget)
        fixed_zoom_layout.setContentsMargins(0, 0, 0, 0)
        
        max_zoom_tooltip = (
            "Maximum zoom level for imagery downloads.\n"
            "Higher values = more detail but larger downloads and more VRAM usage.\n"
            "Optimal: 16 for most cases. Keep in mind that every extra ZL increases VRAM and potential network usage by 4x.\n"
        )
        if self.cfg.autoortho.using_custom_tiles:
            max_zoom_tooltip += "IMPORTANT: You are using custom tiles, you can set this to 19 if your tiles are built for higher ZL it.\n"
            "But be aware that in-game zoom level will be capped to tile default zoom level + 1 (only X-Plane 12)."

        fixed_max_zoom_row = QHBoxLayout()
        max_zoom_label = QLabel("Maximum zoom level:")
        max_zoom_label.setToolTip(max_zoom_tooltip)
        fixed_max_zoom_row.addWidget(max_zoom_label)
        self.max_zoom_slider = ModernSlider()
        self.max_zoom_slider.setRange(12, 17 if not self.cfg.autoortho.using_custom_tiles else 19)
        self.max_zoom_slider.setValue(int(self.cfg.autoortho.max_zoom))
        self.max_zoom_slider.setObjectName('max_zoom')
        self.max_zoom_slider.setToolTip(
            "Drag to adjust maximum zoom level (12=low detail, 17=high detail)"
        )
        self.max_zoom_label = QLabel(f"{self.cfg.autoortho.max_zoom}")
        self.max_zoom_slider.valueChanged.connect(
            lambda v: (
                self.validate_min_and_max_zoom("max"),
                self._update_buffer_pool_label()
            )
        )
        fixed_max_zoom_row.addWidget(self.max_zoom_slider)
        fixed_max_zoom_row.addWidget(self.max_zoom_label)
        fixed_zoom_layout.addLayout(fixed_max_zoom_row)
        
        autoortho_layout.addWidget(self.fixed_zoom_widget)

        # === Dynamic Mode Controls (wrapped in widget for show/hide) ===
        self.dynamic_zoom_widget = QWidget()
        dynamic_zoom_layout = QVBoxLayout(self.dynamic_zoom_widget)
        dynamic_zoom_layout.setContentsMargins(0, 0, 0, 0)
        
        dynamic_info = QLabel(
            "Dynamic zoom adjusts detail based on altitude. "
            "Higher = less detail (saves VRAM and makes scenery loading faster at cruise)."
        )
        dynamic_info.setStyleSheet("color: #888; font-size: 11px;")
        dynamic_info.setWordWrap(True)
        dynamic_zoom_layout.addWidget(dynamic_info)
        
        dynamic_btn_row = QHBoxLayout()
        self.dynamic_zoom_btn = StyledButton("Configure Quality Steps...")
        self.dynamic_zoom_btn.clicked.connect(self._open_quality_steps_dialog)
        dynamic_btn_row.addWidget(self.dynamic_zoom_btn)
        dynamic_btn_row.addStretch()
        dynamic_zoom_layout.addLayout(dynamic_btn_row)
        
        self.dynamic_zoom_summary = QLabel("No steps configured")
        self.dynamic_zoom_summary.setStyleSheet("color: #6da4e3; padding-left: 5px;")
        self.dynamic_zoom_summary.setWordWrap(True)
        dynamic_zoom_layout.addWidget(self.dynamic_zoom_summary)
        
        autoortho_layout.addWidget(self.dynamic_zoom_widget)
        
        # Initialize dynamic zoom manager (visibility updated after all widgets created)
        self._init_dynamic_zoom_manager()

        # Max zoom near airports (wrapped in widget for show/hide with fixed mode)
        self.max_zoom_near_airports_widget = QWidget()
        max_zoom_near_airports_layout = QHBoxLayout(self.max_zoom_near_airports_widget)
        max_zoom_near_airports_layout.setContentsMargins(0, 0, 0, 0)
        max_zoom_near_airports_label = QLabel("Max zoom near airports:")
        max_zoom_near_airports_label.setToolTip(
            "Maximum zoom level to allow near airports. Zoom level around airports used by default is 18."
        )
        max_zoom_near_airports_layout.addWidget(max_zoom_near_airports_label)
        self.max_zoom_near_airports_slider = ModernSlider()
        self.max_zoom_near_airports_slider.setRange(12, 19) # Max X-Plane allows is tile zoom + 1 , 19 accounts for kubilus mesh near airports
        self.max_zoom_near_airports_slider.setValue(int(self.cfg.autoortho.max_zoom_near_airports))
        self.max_zoom_near_airports_slider.setObjectName('max_zoom_near_airports')
        self.max_zoom_near_airports_slider.setToolTip(
            "Drag to adjust maximum zoom level to allow near airports"
        )
        self.max_zoom_near_airports_label = QLabel(f"{self.cfg.autoortho.max_zoom_near_airports}")
        self.max_zoom_near_airports_slider.valueChanged.connect(
            lambda v: (
                self.max_zoom_near_airports_label.setText(f"{v}"),
                self.validate_max_zoom_near_airports(),
                self._update_buffer_pool_label()
            )
        )
        max_zoom_near_airports_layout.addWidget(self.max_zoom_near_airports_slider)
        max_zoom_near_airports_layout.addWidget(self.max_zoom_near_airports_label)

        # Always add to layout (to prevent orphan window popup), visibility controlled separately
        autoortho_layout.addWidget(self.max_zoom_near_airports_widget)

        # Now update visibility after all zoom widgets are created
        self._update_zoom_mode_visibility()

        # What the target costs on this PC (guards), updated as controls move.
        self.target_cost_panel = TargetCostPanel()
        self.target_cost_panel.fix_requested.connect(self._apply_guard_fix)
        self.target_cost_panel.suggest_requested.connect(
            self._suggest_target_for_pc
        )
        autoortho_layout.addWidget(self.target_cost_panel)
        self._target_cost_timer = QTimer(self)
        self._target_cost_timer.setSingleShot(True)
        self._target_cost_timer.setInterval(150)
        self._target_cost_timer.timeout.connect(self._update_target_cost)
        for signal in (
            self.max_zoom_slider.valueChanged,
            self.max_zoom_near_airports_slider.valueChanged,
            self.max_zoom_mode_combo.currentTextChanged,
            self.mem_cache_slider.valueChanged,
            self.file_cache_slider.valueChanged,
            self.cache_dir_edit.textChanged,
        ):
            signal.connect(self._schedule_target_cost)
        self.hardware_detected.connect(self._schedule_target_cost)
        self._start_hardware_detection()
        self._update_target_cost()

        # Performance Tuning Section
        # Separator line for visual grouping
        perf_separator = QFrame()
        perf_separator.setFrameShape(QFrame.Shape.HLine)
        perf_separator.setFrameShadow(QFrame.Shadow.Sunken)
        perf_separator.setStyleSheet("background-color: #555; margin: 10px 0;")
        autoortho_layout.addWidget(perf_separator)

        perf_header = QLabel("Performance Tuning")
        perf_header.setStyleSheet("font-weight: bold; font-size: 14px; color: #6da4e3; margin-bottom: 5px;")
        autoortho_layout.addWidget(perf_header)

        # When scenery is not ready ([streaming] texture_wait_policy): one
        # choice that sets the waits below for the pilot (wait_policy.py).
        policy_layout = QHBoxLayout()
        policy_title = QLabel("When scenery is not ready:")
        policy_title.setToolTip(
            "What X-Plane gets when it reads scenery that is not built yet,\n"
            "in flight. The loading screen always waits for nearby scenery.\n"
            "Wait settings you set by hand keep their own value."
        )
        policy_layout.addWidget(policy_title)
        self.texture_wait_policy_combo = QComboBox()
        for value in wait_policy.POLICIES:
            self.texture_wait_policy_combo.addItem(wait_policy.LABELS[value], value)
        self.texture_wait_policy_combo.setObjectName("texture_wait_policy")
        self.texture_wait_policy_combo.setAccessibleName("When scenery is not ready")
        policy_index = self.texture_wait_policy_combo.findData(
            wait_policy.normalize(
                getattr(self.cfg.streaming, "texture_wait_policy", wait_policy.DEFAULT)
            )
        )
        self.texture_wait_policy_combo.setCurrentIndex(max(0, policy_index))
        policy_layout.addWidget(self.texture_wait_policy_combo)
        policy_layout.addStretch()
        autoortho_layout.addLayout(policy_layout)
        self.texture_wait_policy_label = QLabel()
        self.texture_wait_policy_label.setWordWrap(True)
        self.texture_wait_policy_label.setProperty("textRole", "secondary")
        autoortho_layout.addWidget(self.texture_wait_policy_label)
        self.texture_wait_policy_combo.currentIndexChanged.connect(
            self._update_wait_policy_text
        )

        # Waits: the [streaming] wait bands are the only wait policy (they
        # replaced the tile time budget, per-chunk wait and startup
        # extension). Auto-tuning may move both; a value set here is pinned.
        band_wait_layout = QHBoxLayout()
        self.band_wait_label_title = QLabel("Wait for nearby imagery in flight (seconds):")
        self.band_wait_label_title.setToolTip(
            "How long X-Plane's read of a nearby texture may wait for real\n"
            "imagery while flying. Distant textures never wait: they get the\n"
            "best data at hand and the real data is fetched behind them.\n\n"
            "Longer = sharper nearby scenery, but X-Plane may pause longer\n"
            "on a slow connection. Applies at once while streaming."
        )
        band_wait_layout.addWidget(self.band_wait_label_title)
        self.band_wait_slider = ModernSlider()
        self.band_wait_slider.setRange(1, 30)
        self.band_wait_slider.setSingleStep(1)
        self.band_wait_slider.setValue(
            max(1, min(30, int(round(float(self.cfg.streaming.band_max_wait_seconds)))))
        )
        self.band_wait_slider.setObjectName('band_max_wait_seconds')
        self.band_wait_slider.setToolTip("Drag to adjust (1-30 seconds)")
        self.band_wait_value_label = QLabel(str(self.band_wait_slider.value()))
        self.band_wait_slider.valueChanged.connect(
            lambda v: self.band_wait_value_label.setText(str(v))
        )
        band_wait_layout.addWidget(self.band_wait_slider)
        band_wait_layout.addWidget(self.band_wait_value_label)
        autoortho_layout.addLayout(band_wait_layout)
        self._update_wait_policy_text()

        near_wait_layout = QHBoxLayout()
        self.near_wait_label_title = QLabel("Wait while a flight loads (seconds):")
        self.near_wait_label_title.setToolTip(
            "How long nearby reads may wait while a flight starts or X-Plane\n"
            "loads a new place (X-Plane does not read those textures again\n"
            "while parked, so waiting longer then gives sharp scenery from\n"
            "the start). Before X-Plane first connects, a tile may take up\n"
            "to ten times this. Applies at once while streaming."
        )
        near_wait_layout.addWidget(self.near_wait_label_title)
        self.near_wait_slider = ModernSlider()
        self.near_wait_slider.setRange(10, 300)
        self.near_wait_slider.setSingleStep(5)
        self.near_wait_slider.setValue(
            max(10, min(300, int(round(float(self.cfg.streaming.near_wait_seconds)))))
        )
        self.near_wait_slider.setObjectName('near_wait_seconds')
        self.near_wait_slider.setToolTip("Drag to adjust (10-300 seconds)")
        self.near_wait_value_label = QLabel(str(self.near_wait_slider.value()))
        self.near_wait_slider.valueChanged.connect(
            lambda v: self.near_wait_value_label.setText(str(v))
        )
        near_wait_layout.addWidget(self.near_wait_slider)
        near_wait_layout.addWidget(self.near_wait_value_label)
        autoortho_layout.addLayout(near_wait_layout)

        # Fallback level dropdown
        fallback_layout = QHBoxLayout()
        fallback_label = QLabel("Fallback behavior:")
        fallback_label.setToolTip(
            "Controls what happens when image chunks fail to load in time.\n\n"
            "None (Fastest):\n"
            "  Skip all fallbacks. Fastest, but may have missing (gray) tiles.\n\n"
            "Cache Only (Balanced):\n"
            "  Use cached data and pre-built lower mipmaps only.\n"
            "  Good balance of speed and quality. No extra network requests.\n\n"
            "Full (Best Quality):\n"
            "  All fallbacks including on-demand network downloads.\n"
            "  Best quality but slowest. May cause extra stuttering.\n\n"
            "Recommended: Cache Only for most users."
        )
        fallback_layout.addWidget(fallback_label)
        self.fallback_level_combo = QComboBox()
        self.fallback_level_combo.installEventFilter(self)
        self.fallback_level_combo.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel
        self.fallback_level_combo.addItems([
            "None (Fastest)",
            "Cache Only (Balanced)",
            "Full (Best Quality)"
        ])
        # Convert string fallback_level to index
        fb_value = getattr(self.cfg.autoortho, 'fallback_level', 'cache')
        current_fallback = self._fallback_str_to_index(fb_value)
        self.fallback_level_combo.setCurrentIndex(current_fallback)
        self.fallback_level_combo.setObjectName('fallback_level')
        self.fallback_level_combo.setToolTip(
            "Select fallback behavior when chunks timeout"
        )
        self.fallback_level_combo.currentIndexChanged.connect(self._update_fallback_extends_control)
        fallback_layout.addWidget(self.fallback_level_combo)
        fallback_layout.addStretch()
        autoortho_layout.addLayout(fallback_layout)
        
        # Fallback extends budget checkbox (only relevant when fallback_level is 'full')
        fallback_extends_layout = QHBoxLayout()
        self.fallback_extends_budget_check = QCheckBox("Allow fallbacks to extend time budget")
        fb_extends_value = getattr(self.cfg.autoortho, 'fallback_extends_budget', False)
        if isinstance(fb_extends_value, str):
            fb_extends_checked = fb_extends_value.lower().strip() in ('true', '1', 'yes', 'on')
        else:
            fb_extends_checked = bool(fb_extends_value)
        self.fallback_extends_budget_check.setChecked(fb_extends_checked)
        self.fallback_extends_budget_check.setToolTip(
            "When enabled with 'Full' fallback level, adds EXTRA time after the main\n"
            "budget expires to recover missing chunks using lower-detail fallbacks.\n\n"
            "How it works:\n"
            "  1. Main budget (e.g., 300s) is used for normal chunk downloads\n"
            "  2. When main budget expires, a 'fallback sweep' phase begins\n"
            "  3. All missing chunks are processed using lower-zoom alternatives\n"
            "  4. Maximum total time = Main budget + Extended fallback timeout\n\n"
            "• Enabled: Better quality, fewer missing tiles (quality priority)\n"
            "• Disabled: Strict timing, may have gray patches (speed priority)"
        )
        self.fallback_extends_budget_check.stateChanged.connect(self._update_fallback_extends_control)
        fallback_extends_layout.addWidget(self.fallback_extends_budget_check)
        fallback_extends_layout.addStretch()
        autoortho_layout.addLayout(fallback_extends_layout)
        
        # Fallback timeout slider (per-level timeout when extends_budget is enabled)
        fallback_timeout_layout = QHBoxLayout()
        self.fallback_timeout_label = QLabel("Extended fallback timeout:")
        self.fallback_timeout_label.setToolTip(
            "TOTAL extra time for the fallback sweep phase.\n"
            "This time is added AFTER the main budget expires to recover\n"
            "all missing chunks using lower-detail alternatives.\n\n"
            "Maximum total tile time = Main budget + This value\n"
            "Example: 300s main + 30s fallback = 330s maximum\n\n"
            "Higher values = more time to recover missing chunks\n"
            "Lower values = faster tile completion, may miss some chunks"
        )
        fallback_timeout_layout.addWidget(self.fallback_timeout_label)
        
        self.fallback_timeout_slider = ModernSlider(Qt.Orientation.Horizontal)
        # Range: 1 to 30 seconds, with 1 second precision
        self.fallback_timeout_slider.setRange(10, 120)  # 10 to 120 seconds in 1 second increments
        self.fallback_timeout_slider.setSingleStep(1)
        fallback_timeout_value = int(float(getattr(self.cfg.autoortho, 'fallback_timeout', 3.0)))
        fallback_timeout_value = max(10, min(120, fallback_timeout_value))  # Clamp to valid range
        self.fallback_timeout_slider.setValue(fallback_timeout_value)
        self.fallback_timeout_slider.setObjectName('fallback_timeout')
        self.fallback_timeout_slider.setToolTip(
            "Drag to adjust extra time for fallback sweep (10-120 seconds)\n"
            "This is ADDED to the main tile budget when recovering missing chunks."
        )
        self.fallback_timeout_value_label = QLabel(f"{fallback_timeout_value}s")
        self.fallback_timeout_slider.valueChanged.connect(
            lambda v: self.fallback_timeout_value_label.setText(f"{v}s")
        )
        fallback_timeout_layout.addWidget(self.fallback_timeout_slider)
        fallback_timeout_layout.addWidget(self.fallback_timeout_value_label)
        autoortho_layout.addLayout(fallback_timeout_layout)
        
        # Initially update the enabled state
        self._update_fallback_extends_control()

        partial_dds_group = QGroupBox("Partial DDS Builds")
        self.partial_dds_settings_group = partial_dds_group
        partial_dds_layout = QVBoxLayout(partial_dds_group)

        partial_quality_layout = QHBoxLayout()
        self.native_partial_allow_incomplete_check = QCheckBox(
            "Allow incomplete native partial builds"
        )
        native_partial_value = getattr(
            self.cfg.autoortho,
            "native_partial_allow_incomplete",
            True,
        )
        if isinstance(native_partial_value, str):
            native_partial_value = (
                native_partial_value.lower().strip()
                in ("true", "1", "yes", "on")
            )
        self.native_partial_allow_incomplete_check.setChecked(
            bool(native_partial_value)
        )
        self.native_partial_allow_incomplete_check.setObjectName(
            "native_partial_allow_incomplete"
        )
        self.native_partial_allow_incomplete_check.setToolTip(
            "After a row deadline, finish with cached lower-resolution imagery\n"
            "and the configured missing color only where nothing else exists.\n"
            "Degraded rows are rebuilt when X-Plane loads the tile again."
        )
        partial_quality_layout.addWidget(
            self.native_partial_allow_incomplete_check
        )
        partial_quality_layout.addStretch()
        partial_dds_layout.addLayout(partial_quality_layout)

        partial_cache_layout = QHBoxLayout()
        self.persist_partial_dds_cache_check = QCheckBox(
            "Persist partial DDS rows"
        )
        persist_partial_value = getattr(
            self.cfg.autoortho,
            "persist_partial_dds_cache",
            True,
        )
        if isinstance(persist_partial_value, str):
            persist_partial_value = (
                persist_partial_value.lower().strip()
                in ("true", "1", "yes", "on")
            )
        self.persist_partial_dds_cache_check.setChecked(
            bool(persist_partial_value)
        )
        self.persist_partial_dds_cache_check.setObjectName(
            "persist_partial_dds_cache"
        )
        self.persist_partial_dds_cache_check.setToolTip(
            "Save compressed mipmap rows in a bounded background queue so\n"
            "repeat loads can reuse completed ZL17 rows. This uses additional\n"
            "disk cache space, counts toward the shared disk cache limit,\n"
            "and never blocks a live scenery read."
        )
        partial_cache_layout.addWidget(
            self.persist_partial_dds_cache_check
        )
        partial_cache_layout.addStretch()
        partial_dds_layout.addLayout(partial_cache_layout)

        self.settings_layout.addWidget(partial_dds_group)

        # Cached Textures: native reads and opens, and serving distant
        # textures from partly filled files ([streaming]).
        cached_group = QGroupBox("Cached Textures")
        self.cached_textures_group = cached_group
        cached_layout = QVBoxLayout(cached_group)
        cached_intro = QLabel(
            "Textures that are ready in the cache are handed to X-Plane "
            "straight from their file. If cached textures look missing or "
            "broken, turn off the second option first, then the first, and "
            "please open an issue. Changes apply when streaming starts."
        )
        cached_intro.setWordWrap(True)
        cached_intro.setProperty("textRole", "secondary")
        cached_layout.addWidget(cached_intro)

        self.native_direct_reads_check = QCheckBox(
            "Read cached textures in native code (faster)"
        )
        self.native_direct_reads_check.setChecked(
            self._config_flag(self.cfg.streaming, "native_direct_reads", True)
        )
        self.native_direct_reads_check.setObjectName("native_direct_reads")
        self.native_direct_reads_check.setToolTip(
            "X-Plane's reads of textures that are complete in the cache are\n"
            "answered without Python. Faster when X-Plane loads many\n"
            "textures at once.\n\n"
            "Recommended: On."
        )
        cached_layout.addWidget(self.native_direct_reads_check)

        native_open_row = QHBoxLayout()
        native_open_row.addSpacing(24)
        self.native_open_check = QCheckBox(
            "Also answer texture opens in native code"
        )
        self.native_open_check.setChecked(
            self._config_flag(self.cfg.streaming, "native_open", True)
        )
        self.native_open_check.setObjectName("native_open")
        self.native_open_check.setToolTip(
            "X-Plane opens a texture about seven times for each time it reads\n"
            "it. With this on, only the opens that read reach Python.\n"
            "Needs the option above and the Fixed maximum zoom mode.\n\n"
            "Recommended: On."
        )
        native_open_row.addWidget(self.native_open_check)
        native_open_row.addStretch()
        cached_layout.addLayout(native_open_row)
        self.native_direct_reads_check.toggled.connect(
            self._update_cached_texture_controls
        )
        self._update_cached_texture_controls()

        self.partial_direct_reads_check = QCheckBox(
            "Serve distant textures from partly filled cache files"
        )
        self.partial_direct_reads_check.setChecked(
            self._config_flag(self.cfg.streaming, "partial_direct_reads", True)
        )
        self.partial_direct_reads_check.setObjectName("partial_direct_reads")
        self.partial_direct_reads_check.setToolTip(
            "A distant texture is served straight from its cache file when\n"
            "the file holds the detail X-Plane asks for, even though its full\n"
            "resolution was never downloaded.\n\n"
            "Recommended: On."
        )
        cached_layout.addWidget(self.partial_direct_reads_check)
        self.settings_layout.addWidget(cached_group)

        # Prefetch Settings Sub-section
        prefetch_header = QLabel("Prefetching")
        prefetch_header.setStyleSheet("font-weight: bold; font-size: 12px; color: #8ab4f8; margin-top: 10px;")
        autoortho_layout.addWidget(prefetch_header)
        
        # Prefetch enable checkbox
        prefetch_enable_layout = QHBoxLayout()
        self.prefetch_enabled_check = QCheckBox("Enable spatial prefetching")
        self.prefetch_enabled_check.setChecked(
            getattr(self.cfg.autoortho, 'prefetch_enabled', True)
        )
        self.prefetch_enabled_check.setToolTip(
            "Proactively download tiles ahead of the aircraft to reduce stutters.\n"
            "Uses aircraft heading and speed to predict which tiles will be needed."
        )
        self.prefetch_enabled_check.stateChanged.connect(self._update_prefetch_controls)
        prefetch_enable_layout.addWidget(self.prefetch_enabled_check)
        prefetch_enable_layout.addStretch()
        autoortho_layout.addLayout(prefetch_enable_layout)

        quality_mode_layout = QHBoxLayout()
        quality_mode_label = QLabel("Live quality mode:")
        self.prefetch_quality_mode_combo = QComboBox()
        self.prefetch_quality_mode_combo.addItem("Responsive", "responsive")
        self.prefetch_quality_mode_combo.addItem(
            "Prefer target quality", "prefer_target"
        )
        self.prefetch_quality_mode_combo.addItem(
            "Strict target quality", "strict_target"
        )
        quality_mode = str(
            getattr(
                self.cfg.autoortho,
                "prefetch_quality_mode",
                "responsive",
            )
        ).lower()
        quality_index = self.prefetch_quality_mode_combo.findData(
            quality_mode
        )
        self.prefetch_quality_mode_combo.setCurrentIndex(
            max(0, quality_index)
        )
        self.prefetch_quality_mode_combo.setObjectName(
            "prefetch_quality_mode"
        )
        self.prefetch_quality_mode_combo.setToolTip(
            "Responsive may use lower-resolution cached imagery after the normal wait.\n"
            "Prefer target pauses distant prefetch and grants a short quality grace period.\n"
            "Strict target never substitutes lower-resolution mipmap-zero imagery and may\n"
            "show missing areas or stall until the hard tile deadline."
        )
        self.prefetch_quality_mode_combo.currentIndexChanged.connect(
            self._update_quality_controls
        )
        quality_mode_layout.addWidget(quality_mode_label)
        quality_mode_layout.addWidget(self.prefetch_quality_mode_combo)
        autoortho_layout.addLayout(quality_mode_layout)

        quality_grace_layout = QHBoxLayout()
        self.prefetch_quality_grace_label = QLabel("Target quality grace:")
        self.prefetch_quality_grace_spinbox = QDoubleSpinBox()
        self.prefetch_quality_grace_spinbox.setRange(0.0, 60.0)
        self.prefetch_quality_grace_spinbox.setSingleStep(0.5)
        self.prefetch_quality_grace_spinbox.setSuffix(" sec")
        self.prefetch_quality_grace_spinbox.setValue(
            float(
                getattr(
                    self.cfg.autoortho,
                    "prefetch_quality_grace_sec",
                    5.0,
                )
            )
        )
        self.prefetch_quality_grace_spinbox.setObjectName(
            "prefetch_quality_grace_sec"
        )
        self.prefetch_quality_grace_spinbox.setToolTip(
            "Additional mipmap-zero row wait used only by Prefer target mode."
        )
        quality_grace_layout.addWidget(self.prefetch_quality_grace_label)
        quality_grace_layout.addWidget(self.prefetch_quality_grace_spinbox)
        quality_grace_layout.addStretch()
        autoortho_layout.addLayout(quality_grace_layout)

        strict_deadline_layout = QHBoxLayout()
        self.strict_target_deadline_label = QLabel(
            "Strict target deadline:"
        )
        self.strict_target_deadline_spinbox = QDoubleSpinBox()
        self.strict_target_deadline_spinbox.setRange(5.0, 600.0)
        self.strict_target_deadline_spinbox.setSingleStep(5.0)
        self.strict_target_deadline_spinbox.setSuffix(" sec")
        self.strict_target_deadline_spinbox.setValue(
            float(
                getattr(
                    self.cfg.autoortho,
                    "strict_target_deadline_sec",
                    120.0,
                )
            )
        )
        self.strict_target_deadline_spinbox.setObjectName(
            "strict_target_deadline_sec"
        )
        self.strict_target_deadline_spinbox.setToolTip(
            "Hard end-to-end row deadline used only by Strict target mode."
        )
        strict_deadline_layout.addWidget(
            self.strict_target_deadline_label
        )
        strict_deadline_layout.addWidget(
            self.strict_target_deadline_spinbox
        )
        strict_deadline_layout.addStretch()
        autoortho_layout.addLayout(strict_deadline_layout)
        
        # Prefetch lookahead slider (in minutes, 0 = Unlimited)
        lookahead_layout = QHBoxLayout()
        self.prefetch_lookahead_label = QLabel("Lookahead time:")
        self.prefetch_lookahead_label.setToolTip(
            "How far ahead (in minutes) to prefetch tiles.\n"
            "Higher = more tiles prefetched ahead, uses more bandwidth and memory\n"
            "Lower = fewer tiles prefetched, less resource usage\n\n"
            "Example at 300 knots:\n"
            "  • 5 min = ~25nm ahead\n"
            "  • 10 min = ~50nm ahead\n"
            "  • 30 min = ~150nm ahead\n"
            "  • Unlimited = continues until max chunks/cycle or other limits"
        )
        lookahead_layout.addWidget(self.prefetch_lookahead_label)
        
        self.prefetch_lookahead_slider = ModernSlider(Qt.Orientation.Horizontal)
        self.prefetch_lookahead_slider.setRange(1, 61)  # 1-60 minutes, 61 = Unlimited
        # Load config: 0 means unlimited -> slider value 61
        lookahead_config = int(float(getattr(self.cfg.autoortho, 'prefetch_lookahead', 10)))
        if lookahead_config <= 0:
            self.prefetch_lookahead_slider.setValue(61)  # Unlimited
        else:
            self.prefetch_lookahead_slider.setValue(min(lookahead_config, 60))
        self.prefetch_lookahead_slider.setObjectName('prefetch_lookahead')
        self.prefetch_lookahead_value = QLabel(
            "Unlimited" if self.prefetch_lookahead_slider.value() == 61 
            else f"{self.prefetch_lookahead_slider.value()} min"
        )
        self.prefetch_lookahead_slider.valueChanged.connect(
            lambda v: self.prefetch_lookahead_value.setText(
                "Unlimited" if v == 61 else f"{v} min"
            )
        )
        lookahead_layout.addWidget(self.prefetch_lookahead_slider)
        lookahead_layout.addWidget(self.prefetch_lookahead_value)
        autoortho_layout.addLayout(lookahead_layout)
        
        # Prefetch interval slider (NEW)
        interval_layout = QHBoxLayout()
        self.prefetch_interval_label = QLabel("Check interval:")
        self.prefetch_interval_label.setToolTip(
            "How often (in seconds) to check for prefetch opportunities.\n"
            "Lower = more responsive prefetching, slightly higher CPU\n"
            "Higher = less frequent checks, lower CPU\n\n"
            "Recommended: 2.0 sec (balanced)"
        )
        interval_layout.addWidget(self.prefetch_interval_label)
        
        self.prefetch_interval_slider = ModernSlider(Qt.Orientation.Horizontal)
        self.prefetch_interval_slider.setRange(10, 100)  # 1.0-10.0 seconds (x10)
        self.prefetch_interval_slider.setValue(
            int(float(getattr(self.cfg.autoortho, 'prefetch_interval', 2.0)) * 10)
        )
        self.prefetch_interval_slider.setObjectName('prefetch_interval')
        self.prefetch_interval_value = QLabel(
            f"{self.prefetch_interval_slider.value() / 10:.1f} sec"
        )
        self.prefetch_interval_slider.valueChanged.connect(
            lambda v: self.prefetch_interval_value.setText(f"{v / 10:.1f} sec")
        )
        interval_layout.addWidget(self.prefetch_interval_slider)
        interval_layout.addWidget(self.prefetch_interval_value)
        autoortho_layout.addLayout(interval_layout)
        
        # Prefetch max chunks slider (NEW)
        max_chunks_layout = QHBoxLayout()
        self.prefetch_max_chunks_label = QLabel("Max chunks/cycle:")
        self.prefetch_max_chunks_label.setToolTip(
            "Maximum number of chunks to submit per prefetch cycle.\n"
            "Higher = more aggressive prefetching, more bandwidth\n"
            "Lower = gentler prefetching, less bandwidth\n\n"
            "Recommended: 48 (balanced), 64-128 (fast internet), 16-32 (slow internet)\n"
            "Values above 128 are for very fast connections only."
        )
        max_chunks_layout.addWidget(self.prefetch_max_chunks_label)
        
        self.prefetch_max_chunks_slider = ModernSlider(Qt.Orientation.Horizontal)
        self.prefetch_max_chunks_slider.setRange(8, 512)
        self.prefetch_max_chunks_slider.setValue(
            int(getattr(self.cfg.autoortho, 'prefetch_max_chunks', 64))
        )
        self.prefetch_max_chunks_slider.setObjectName('prefetch_max_chunks')
        self.prefetch_max_chunks_value = QLabel(
            f"{self.prefetch_max_chunks_slider.value()}"
        )
        self.prefetch_max_chunks_slider.valueChanged.connect(
            lambda v: self.prefetch_max_chunks_value.setText(f"{v}")
        )
        max_chunks_layout.addWidget(self.prefetch_max_chunks_slider)
        max_chunks_layout.addWidget(self.prefetch_max_chunks_value)
        autoortho_layout.addLayout(max_chunks_layout)

        admission_layout = QHBoxLayout()
        self.prefetch_admission_burst_label = QLabel("Admission burst:")
        self.prefetch_admission_burst_spinbox = QSpinBox()
        self.prefetch_admission_burst_spinbox.setRange(1, 512)
        self.prefetch_admission_burst_spinbox.setValue(
            int(
                getattr(
                    self.cfg.autoortho,
                    "prefetch_admission_burst",
                    64,
                )
            )
        )
        self.prefetch_admission_burst_spinbox.setObjectName(
            "prefetch_admission_burst"
        )
        self.prefetch_admission_burst_spinbox.setToolTip(
            "Maximum chunks one candidate may materialize in a coordinator pass."
        )
        admission_layout.addWidget(self.prefetch_admission_burst_label)
        admission_layout.addWidget(self.prefetch_admission_burst_spinbox)
        admission_layout.addStretch()
        autoortho_layout.addLayout(admission_layout)
        
        # Prefetch radius slider (unified for both velocity and SimBrief methods)
        radius_layout = QHBoxLayout()
        self.prefetch_radius_label = QLabel("Prefetch radius:")
        self.prefetch_radius_label.setToolTip(
            "Radius (in nautical miles) around the flight path to prefetch tiles.\n\n"
            "Tiles within this radius of each sample point along the route are prefetched.\n"
            "Used by both velocity-based and SimBrief flight plan prefetching.\n\n"
            "Higher = wider coverage, more tiles prefetched, higher bandwidth\n"
            "Lower = narrower corridor, fewer tiles, less bandwidth\n\n"
            "Recommended:\n"
            "  • 20 nm - Conservative (slow internet)\n"
            "  • 40 nm - Balanced (default)\n"
            "  • 60+ nm - Aggressive (fast internet, wide turns)"
        )
        radius_layout.addWidget(self.prefetch_radius_label)
        
        self.prefetch_radius_slider = ModernSlider(Qt.Orientation.Horizontal)
        self.prefetch_radius_slider.setRange(10, 150)  # 10-150 nm
        self.prefetch_radius_slider.setValue(
            int(float(getattr(self.cfg.autoortho, 'prefetch_radius_nm', 30)))
        )
        self.prefetch_radius_slider.setObjectName('prefetch_radius_nm')
        self.prefetch_radius_value = QLabel(
            f"{self.prefetch_radius_slider.value()} nm"
        )
        self.prefetch_radius_slider.valueChanged.connect(
            lambda v: self.prefetch_radius_value.setText(f"{v} nm")
        )
        radius_layout.addWidget(self.prefetch_radius_slider)
        radius_layout.addWidget(self.prefetch_radius_value)
        autoortho_layout.addLayout(radius_layout)

        self.prefetch_defaults_warning = QLabel()
        self.prefetch_defaults_warning.setWordWrap(True)
        self.prefetch_defaults_warning.setStyleSheet(
            "color: #ffb74d; font-weight: 600;"
        )
        self.prefetch_defaults_warning.setVisible(False)
        autoortho_layout.addWidget(self.prefetch_defaults_warning)
        self.apply_prefetch_defaults_button = QPushButton(
            "Apply current recommended prefetch defaults"
        )
        self.apply_prefetch_defaults_button.clicked.connect(
            self._apply_recommended_prefetch_defaults
        )
        self.apply_prefetch_defaults_button.setVisible(False)
        autoortho_layout.addWidget(self.apply_prefetch_defaults_button)
        for control in (
            self.prefetch_lookahead_slider,
            self.prefetch_max_chunks_slider,
            self.prefetch_radius_slider,
        ):
            control.valueChanged.connect(self._update_prefetch_diagnostics)
        self._update_prefetch_diagnostics()
        
        # ═══════════════════════════════════════════════════════════════════
        # PREDICTIVE DDS SECTION (NEW)
        # ═══════════════════════════════════════════════════════════════════
        autoortho_layout.addSpacing(10)
        predictive_dds_header = QLabel("Building Ahead")
        predictive_dds_header.setStyleSheet("font-weight: bold; margin-top: 10px;")
        autoortho_layout.addWidget(predictive_dds_header)
        
        # Enable checkbox
        predictive_enable_layout = QHBoxLayout()
        self.predictive_dds_enabled_check = QCheckBox(
            "Build textures ahead of the aircraft"
        )
        self.predictive_dds_enabled_check.setChecked(
            getattr(self.cfg.autoortho, 'predictive_dds_enabled', True)
        )
        self.predictive_dds_enabled_check.setToolTip(
            "Build the textures on the aircraft's path in the background, once\n"
            "their imagery is downloaded, and keep them in the cache.\n\n"
            "On: X-Plane finds them ready, which reduces stutters and blurry\n"
            "ground over new areas.\n"
            "Off: imagery is only downloaded ahead; each texture is built\n"
            "when X-Plane reads it."
        )
        self.predictive_dds_enabled_check.stateChanged.connect(
            self._update_predictive_dds_controls
        )
        predictive_enable_layout.addWidget(self.predictive_dds_enabled_check)
        predictive_enable_layout.addStretch()
        autoortho_layout.addLayout(predictive_enable_layout)

        build_ahead_levels_row = QHBoxLayout()
        build_ahead_levels_row.addSpacing(24)
        self.build_ahead_levels_check = QCheckBox(
            "Also build the distant, less detailed levels"
        )
        self.build_ahead_levels_check.setChecked(
            self._config_flag(self.cfg.streaming, "build_ahead_levels", True)
        )
        self.build_ahead_levels_check.setObjectName("build_ahead_levels")
        self.build_ahead_levels_check.setToolTip(
            "X-Plane shows distant ground at lower detail first. With this on,\n"
            "those lower-detail levels are built as soon as their imagery has\n"
            "arrived, instead of at the moment X-Plane reads them.\n"
            "Needs the option above. Applies when streaming starts.\n\n"
            "Recommended: On."
        )
        build_ahead_levels_row.addWidget(self.build_ahead_levels_check)
        build_ahead_levels_row.addStretch()
        autoortho_layout.addLayout(build_ahead_levels_row)
        
        # Compiled DDS cache is persistent and disk-budget managed.
        # OS file cache naturally keeps hot files in RAM when memory is available
        
        # Build interval slider
        build_interval_layout = QHBoxLayout()
        self.predictive_interval_label = QLabel("Build interval:")
        self.predictive_interval_label.setToolTip(
            "Minimum time between DDS builds (rate limiting).\n"
            "Higher = less CPU usage, slower pre-building\n"
            "Lower = faster pre-building, more CPU usage\n\n"
            "Recommended:\n"
            "  • 250 ms - Fast CPU, aggressive building\n"
            "  • 500 ms - Balanced (default)\n"
            "  • 1000 ms - Low-end CPU, minimal impact"
        )
        build_interval_layout.addWidget(self.predictive_interval_label)
        
        self.predictive_interval_slider = ModernSlider(Qt.Orientation.Horizontal)
        self.predictive_interval_slider.setRange(100, 2000)
        self.predictive_interval_slider.setSingleStep(50)
        self.predictive_interval_slider.setPageStep(100)
        self.predictive_interval_slider.setTickInterval(50)
        # Snap to nearest 50ms step
        raw_value = int(getattr(self.cfg.autoortho, 'predictive_dds_build_interval_ms', 500))
        snapped_value = ((raw_value + 25) // 50) * 50  # Round to nearest 50
        snapped_value = max(100, min(2000, snapped_value))  # Clamp to range
        self.predictive_interval_slider.setValue(snapped_value)
        self.predictive_interval_slider.setObjectName('predictive_dds_build_interval_ms')
        self.predictive_interval_value = QLabel(
            f"{self.predictive_interval_slider.value()} ms"
        )
        # Snap value to 50ms increments and update label
        def on_interval_changed(v):
            snapped = ((v + 25) // 50) * 50
            snapped = max(100, min(2000, snapped))
            if snapped != v:
                self.predictive_interval_slider.setValue(snapped)
            self.predictive_interval_value.setText(f"{snapped} ms")
        self.predictive_interval_slider.valueChanged.connect(on_interval_changed)
        build_interval_layout.addWidget(self.predictive_interval_slider)
        build_interval_layout.addWidget(self.predictive_interval_value)
        autoortho_layout.addLayout(build_interval_layout)
        
        # Prefetch workers slider (formerly "Background workers")
        prefetch_layout = QHBoxLayout()
        self.prefetch_workers_label = QLabel("Prefetch workers:")
        self.prefetch_workers_label.setToolTip(
            "Number of parallel workers for predictive/prefetch DDS builds.\n\n"
            "These run in the background to pre-build tiles ahead of where\n"
            "you're flying, reducing stutters when tiles are needed.\n\n"
            "Higher values = faster prefetch, more CPU usage\n"
            "Lower values = slower prefetch, less CPU impact\n\n"
            "Recommended:\n"
            "  • 1-2 - Low-end CPU or battery saving\n"
            "  • 4 - Balanced (default)\n"
            "  • 6-8 - Fast CPU, maximize prefetch speed"
        )
        prefetch_layout.addWidget(self.prefetch_workers_label)
        
        self.background_workers_slider = ModernSlider(Qt.Orientation.Horizontal)
        self.background_workers_slider.setRange(1, 8)
        self.background_workers_slider.setSingleStep(1)
        self.background_workers_slider.setPageStep(1)
        self.background_workers_slider.setTickInterval(1)
        self.background_workers_slider.setValue(
            int(getattr(self.cfg.autoortho, 'background_builder_workers', 4))
        )
        self.background_workers_slider.setObjectName('background_builder_workers')
        self.prefetch_workers_value = QLabel(
            f"{self.background_workers_slider.value()}"
        )
        self.background_workers_slider.valueChanged.connect(
            lambda v: self._update_builder_concurrency_labels()
        )
        prefetch_layout.addWidget(self.background_workers_slider)
        prefetch_layout.addWidget(self.prefetch_workers_value)
        autoortho_layout.addLayout(prefetch_layout)
        
        # Use fallbacks checkbox
        fallbacks_layout = QHBoxLayout()
        self.predictive_use_fallbacks_check = QCheckBox("Apply fallbacks to prebuilt DDS")
        self.predictive_use_fallbacks_check.setChecked(
            getattr(self.cfg.autoortho, 'predictive_dds_use_fallbacks', True)
        )
        self.predictive_use_fallbacks_check.setToolTip(
            "How to handle failed chunks when pre-building DDS.\n\n"
            "When enabled (default):\n"
            "  • Apply same fallback chain as live requests\n"
            "  • Search disk cache, use lower zoom data if available\n"
            "  • Best quality but may do extra disk/network I/O\n\n"
            "When disabled:\n"
            "  • Use missing color for failed chunks (fastest)\n"
            "  • No extra I/O, minimal CPU overhead\n"
            "  • Failed areas show configured missing color"
        )
        fallbacks_layout.addWidget(self.predictive_use_fallbacks_check)
        fallbacks_layout.addStretch()
        autoortho_layout.addLayout(fallbacks_layout)
        
        autoortho_layout.addSpacing(10)
        # ═══════════════════════════════════════════════════════════════════
        
        # ═══════════════════════════════════════════════════════════════════
        # NATIVE PIPELINE SECTION
        # ═══════════════════════════════════════════════════════════════════
        native_pipeline_header = QLabel("Native Pipeline")
        native_pipeline_header.setStyleSheet("font-weight: bold; font-size: 12px; color: #8ab4f8; margin-top: 10px;")
        autoortho_layout.addWidget(native_pipeline_header)
        
        native_pipeline_info = QLabel(
            "Controls how DDS textures are built. Native code provides 3x faster compression."
        )
        native_pipeline_info.setStyleSheet("color: #888; font-size: 11px;")
        native_pipeline_info.setWordWrap(True)
        autoortho_layout.addWidget(native_pipeline_info)
        
        # Pipeline mode dropdown
        pipeline_mode_layout = QHBoxLayout()
        pipeline_mode_label = QLabel("Pipeline mode:")
        pipeline_mode_label.setToolTip(
            "Controls how DDS textures are built:\n\n"
            "• Auto (Recommended): Automatically selects best mode for your platform\n"
            "    - Windows → Native (C handles all I/O + decode + compress)\n"
            "    - macOS/Linux → Hybrid (Python I/O + C decode/compress)\n\n"
            "• Native: Full native pipeline - C code handles file I/O, JPEG decoding,\n"
            "  and DXT compression. Fastest on Windows with many CPU cores.\n\n"
            "• Hybrid: Python reads files, native code does decode + compress.\n"
            "  Fastest on macOS/Linux due to better VFS caching.\n\n"
            "• Python: Pure Python fallback. Slowest but most compatible.\n"
            "  Use if native pipeline causes crashes or issues."
        )
        pipeline_mode_layout.addWidget(pipeline_mode_label)
        
        self.pipeline_mode_combo = QComboBox()
        self.pipeline_mode_combo.installEventFilter(self)
        self.pipeline_mode_combo.setFocusPolicy(Qt.StrongFocus)
        self.pipeline_mode_combo.addItems(['auto', 'native', 'hybrid', 'python'])
        current_pipeline_mode = str(getattr(self.cfg.autoortho, 'pipeline_mode', 'auto')).lower().strip()
        if current_pipeline_mode not in ['auto', 'native', 'hybrid', 'python']:
            current_pipeline_mode = 'auto'
        self.pipeline_mode_combo.setCurrentText(current_pipeline_mode)
        self.pipeline_mode_combo.setObjectName('pipeline_mode')
        self.pipeline_mode_combo.setToolTip(
            "Select DDS building pipeline mode:\n\n"
            "• Auto (recommended): Uses hybrid with buffer pool optimization\n"
            "  ~65ms per tile (Python file reads + native compression)\n\n"
            "• Hybrid: Python reads files, native decode+compress\n"
            "  Fastest with buffer pool, lower thread overhead\n\n"
            "• Native: C handles all file I/O + decode + compress\n"
            "  May be better for cold cache scenarios\n\n"
            "• Python: Pure Python fallback (slowest)\n"
            "  Use if native pipeline causes issues"
        )
        self.pipeline_mode_combo.currentTextChanged.connect(self._update_pipeline_controls)
        pipeline_mode_layout.addWidget(self.pipeline_mode_combo)
        pipeline_mode_layout.addStretch()
        autoortho_layout.addLayout(pipeline_mode_layout)
        
        # Tile Build Workers slider (controls concurrent tile builds)
        tile_workers_layout = QHBoxLayout()
        self.tile_build_workers_label = QLabel("Tile build workers:")
        self.tile_build_workers_label.setToolTip(
            "Number of concurrent tile build workers.\n\n"
            "Controls how many tiles can be built simultaneously by the\n"
            "native pipeline (JPEG decode + DXT compress).\n\n"
            "Higher values = faster tile processing, more CPU/RAM usage\n"
            "Lower values = less resource usage, potential stutters\n\n"
            "Recommended:\n"
            "  • 4 - Low-end CPU (4-8 threads)\n"
            "  • 8 - Mid-range CPU (8-16 threads, default)\n"
            "  • 16-32 - High-end CPU (16+ threads)\n\n"
            "Also affects JPEG decoder pool size (workers × CPU threads)."
        )
        tile_workers_layout.addWidget(self.tile_build_workers_label)
        
        self.live_concurrency_slider = ModernSlider(Qt.Orientation.Horizontal)
        self.live_concurrency_slider.setRange(1, 32)
        self.live_concurrency_slider.setSingleStep(1)
        self.live_concurrency_slider.setPageStep(4)
        self.live_concurrency_slider.setTickInterval(4)
        self.live_concurrency_slider.setValue(
            int(getattr(self.cfg.autoortho, 'live_builder_concurrency', 8))
        )
        self.live_concurrency_slider.setObjectName('live_builder_concurrency')
        self.live_concurrency_value = QLabel()
        self._update_builder_concurrency_labels()  # Set initial value with RAM estimate
        self.live_concurrency_slider.valueChanged.connect(
            lambda v: self._update_builder_concurrency_labels()
        )
        tile_workers_layout.addWidget(self.live_concurrency_slider)
        tile_workers_layout.addWidget(self.live_concurrency_value)
        autoortho_layout.addLayout(tile_workers_layout)
        
        # Builder RAM estimate label
        self.builder_ram_label = QLabel()
        self.builder_ram_label.setStyleSheet("color: #888; font-size: 11px; margin-left: 10px;")
        self._update_builder_concurrency_labels()
        autoortho_layout.addWidget(self.builder_ram_label)
        
        # Buffer pool size slider
        buffer_pool_layout = QHBoxLayout()
        self.buffer_pool_label = QLabel(
            "Concurrent imagery memory buffers:"
        )
        self.buffer_pool_label.setToolTip(
            "Number of pre-allocated buffers for zero-copy DDS building.\n\n"
            "Buffer size is calculated dynamically based on your settings:\n"
            "• ~11MB per buffer for 4K textures (max_zoom ≤ 16)\n"
            "• ~43MB per buffer for 8K textures (max_zoom > 16 or custom tiles)\n\n"
            "Default & Maximum: prefetch workers + live concurrency\n"
            "This is optimal because each concurrent build needs exactly one buffer.\n"
            "More buffers than workers would waste memory (never used simultaneously).\n\n"
            "The maximum adjusts automatically when you change worker counts.\n\n"
            "Only applies to Native and Hybrid modes."
        )
        buffer_pool_layout.addWidget(self.buffer_pool_label)
        
        self.buffer_pool_slider = ModernSlider(Qt.Orientation.Horizontal)
        # Calculate optimal pool size from worker counts (will be updated dynamically)
        prefetch = int(getattr(self.cfg.autoortho, 'background_builder_workers', 4))
        live = int(getattr(self.cfg.autoortho, 'live_builder_concurrency', 8))
        optimal_pool_size = prefetch + live
        self.buffer_pool_slider.setRange(2, optimal_pool_size)
        # Use configured value or optimal default, clamped to valid range
        buffer_pool_value = int(getattr(self.cfg.autoortho, 'buffer_pool_size', optimal_pool_size))
        buffer_pool_value = max(2, min(optimal_pool_size, buffer_pool_value))
        self.buffer_pool_slider.setValue(buffer_pool_value)
        self.buffer_pool_slider.setObjectName('buffer_pool_size')
        self.buffer_pool_slider.setToolTip(f"Number of pre-allocated DDS buffers (2-{optimal_pool_size})")
        
        self.buffer_pool_value_label = QLabel("")
        self._update_buffer_pool_label()
        self.buffer_pool_slider.valueChanged.connect(lambda v: self._update_buffer_pool_label())
        buffer_pool_layout.addWidget(self.buffer_pool_slider)
        buffer_pool_layout.addWidget(self.buffer_pool_value_label)
        autoortho_layout.addLayout(buffer_pool_layout)
        
        # Initialize pipeline control states
        self._update_pipeline_controls()
        
        autoortho_layout.addSpacing(10)
        # ═══════════════════════════════════════════════════════════════════
        
        # Initialize prefetch control states
        self._update_prefetch_controls()

        provider_header = QLabel("Provider Download Transport")
        provider_header.setStyleSheet(
            "font-weight: bold; font-size: 12px; color: #8ab4f8; margin-top: 10px;"
        )
        autoortho_layout.addWidget(provider_header)

        inflight_layout = QHBoxLayout()
        inflight_label = QLabel("Maximum requests in flight:")
        inflight_label.setToolTip(
            "Strict global limit for outstanding provider requests. HTTP/2 requests\n"
            "are multiplexed asynchronously, so this no longer requires one Python\n"
            "thread per request. Higher values need a fast provider and network."
        )
        inflight_layout.addWidget(inflight_label)
        self.provider_inflight_spinbox = ModernSpinBox()
        self.provider_inflight_spinbox.setRange(8, 1024)
        self.provider_inflight_spinbox.setValue(
            int(getattr(self.cfg.autoortho, "provider_max_in_flight", 320))
        )
        self.provider_inflight_spinbox.setObjectName("provider_max_in_flight")
        inflight_layout.addWidget(self.provider_inflight_spinbox)
        inflight_layout.addStretch()
        autoortho_layout.addLayout(inflight_layout)

        connections_layout = QHBoxLayout()
        connections_label = QLabel("Provider connections:")
        connections_label.setToolTip(
            "Maximum reusable physical connections. HTTP/2 can carry many streams\n"
            "per connection; the recommended ZL17 profile uses 160."
        )
        connections_layout.addWidget(connections_label)
        self.provider_connections_spinbox = ModernSpinBox()
        self.provider_connections_spinbox.setRange(1, 256)
        self.provider_connections_spinbox.setValue(
            int(getattr(self.cfg.autoortho, "provider_max_connections", 160))
        )
        self.provider_connections_spinbox.setObjectName(
            "provider_max_connections"
        )
        connections_layout.addWidget(self.provider_connections_spinbox)
        connections_layout.addStretch()
        autoortho_layout.addLayout(connections_layout)

        dispatch_layout = QHBoxLayout()
        dispatch_label = QLabel("Download completion workers:")
        dispatch_label.setToolTip(
            "Small coordination pool that applies completed responses. This does\n"
            "not limit network concurrency; 4 is appropriate for most systems."
        )
        dispatch_layout.addWidget(dispatch_label)
        self.download_dispatch_workers_spinbox = ModernSpinBox()
        self.download_dispatch_workers_spinbox.setRange(1, 16)
        self.download_dispatch_workers_spinbox.setValue(
            int(getattr(self.cfg.autoortho, "download_dispatch_workers", 4))
        )
        self.download_dispatch_workers_spinbox.setObjectName(
            "download_dispatch_workers"
        )
        dispatch_layout.addWidget(self.download_dispatch_workers_spinbox)
        dispatch_layout.addStretch()
        autoortho_layout.addLayout(dispatch_layout)

        queue_timeout_layout = QHBoxLayout()
        queue_timeout_label = QLabel("Broker queue timeout:")
        queue_timeout_label.setToolTip(
            "Maximum time a request may wait for broker/provider admission.\n"
            "The HTTP network timeout starts only after the broker begins it."
        )
        queue_timeout_layout.addWidget(queue_timeout_label)
        self.provider_queue_timeout_spinbox = ModernSpinBox()
        self.provider_queue_timeout_spinbox.setRange(5, 600)
        self.provider_queue_timeout_spinbox.setSuffix(" s")
        self.provider_queue_timeout_spinbox.setValue(
            int(getattr(self.cfg.autoortho, "provider_queue_timeout", 60))
        )
        self.provider_queue_timeout_spinbox.setObjectName(
            "provider_queue_timeout"
        )
        queue_timeout_layout.addWidget(self.provider_queue_timeout_spinbox)
        queue_timeout_layout.addStretch()
        autoortho_layout.addLayout(queue_timeout_layout)

        self.provider_broker_autoscale_check = QCheckBox(
            "Start extra download processes only when needed"
        )
        self.provider_broker_autoscale_check.setChecked(
            self._config_flag(
                self.cfg.autoortho, "provider_broker_autoscale", True
            )
        )
        self.provider_broker_autoscale_check.setObjectName(
            "provider_broker_autoscale"
        )
        self.provider_broker_autoscale_check.setToolTip(
            "One download process runs in cruise. More start while X-Plane\n"
            "loads a lot of scenery, and stop again after five calm minutes.\n"
            "Off: every download process runs all the time.\n\n"
            "Recommended: On. Applies when streaming starts."
        )
        autoortho_layout.addWidget(self.provider_broker_autoscale_check)

        self.provider_adaptive_check = QCheckBox(
            "Adapt concurrency to each imagery provider"
        )
        self.provider_adaptive_check.setChecked(
            bool(
                getattr(
                    self.cfg.autoortho,
                    "provider_adaptive_concurrency",
                    True,
                )
            )
        )
        self.provider_adaptive_check.setObjectName(
            "provider_adaptive_concurrency"
        )
        self.provider_adaptive_check.setToolTip(
            "Raises concurrency after sustained successful responses and reduces\n"
            "it when a provider returns overload errors or timeouts.\n\n"
            "Recommended: Enabled. Advanced controls below determine the starting\n"
            "limit and how quickly AutoOrtho backs away from provider overload."
        )
        autoortho_layout.addWidget(self.provider_adaptive_check)

        self.provider_controller_v2_check = QCheckBox(
            "Use saturation-aware adaptive controller v2"
        )
        self.provider_controller_v2_check.setChecked(
            bool(
                getattr(
                    self.cfg.autoortho,
                    "provider_adaptive_controller_v2",
                    False,
                )
            )
        )
        self.provider_controller_v2_check.setObjectName(
            "provider_adaptive_controller_v2"
        )
        self.provider_controller_v2_check.setToolTip(
            "Windowed controller that changes limits only after utilized, "
            "backlogged provider windows. Leave disabled while comparing "
            "the conservative fixed/legacy profile."
        )
        autoortho_layout.addWidget(self.provider_controller_v2_check)

        self.provider_status_label = QLabel()
        self.provider_status_label.setWordWrap(True)
        self.provider_status_label.setProperty("textRole", "caption")
        autoortho_layout.addWidget(self.provider_status_label)

        self.advanced_adaptive_toggle = QPushButton(
            "Advanced adaptive tuning ▸"
        )
        self.advanced_adaptive_toggle.setCheckable(True)
        self.advanced_adaptive_toggle.setChecked(False)
        self.advanced_adaptive_toggle.setObjectName(
            "advanced_adaptive_tuning"
        )
        self.advanced_adaptive_toggle.setToolTip(
            "Show expert controls for the per-provider concurrency controller.\n"
            "The defaults are recommended unless profiling shows repeated broker\n"
            "timeouts, 429 responses, or provider-side 5xx errors."
        )
        self.advanced_adaptive_toggle.setAccessibleName(
            "Show advanced adaptive concurrency settings"
        )
        autoortho_layout.addWidget(self.advanced_adaptive_toggle)

        self.advanced_adaptive_widget = QWidget()
        advanced_adaptive_layout = QVBoxLayout(
            self.advanced_adaptive_widget
        )
        advanced_adaptive_layout.setContentsMargins(16, 4, 0, 4)

        initial_layout = QHBoxLayout()
        initial_label = QLabel("Initial provider concurrency:")
        initial_label.setToolTip(
            "Requests initially allowed for each imagery provider before adaptive\n"
            "ramp-up begins.\n\n"
            "Lower values start more cautiously and reduce startup timeout risk,\n"
            "but take longer to reach maximum throughput. Higher values start\n"
            "faster but can flood a provider before AutoOrtho has measured it.\n\n"
            "0 = start at the Provider connections value. Recommended for a fast\n"
            "PC and connection: 64."
        )
        initial_layout.addWidget(initial_label)
        self.provider_initial_concurrency_spinbox = ModernSpinBox()
        self.provider_initial_concurrency_spinbox.setRange(0, 1024)
        self.provider_initial_concurrency_spinbox.setSpecialValueText(
            "Auto (connections)"
        )
        self.provider_initial_concurrency_spinbox.setValue(
            int(
                getattr(
                    self.cfg.autoortho,
                    "provider_origin_initial_concurrency",
                    128,
                )
            )
        )
        self.provider_initial_concurrency_spinbox.setObjectName(
            "provider_origin_initial_concurrency"
        )
        self.provider_initial_concurrency_spinbox.setToolTip(
            initial_label.toolTip()
        )
        initial_layout.addWidget(
            self.provider_initial_concurrency_spinbox
        )
        initial_layout.addStretch()
        advanced_adaptive_layout.addLayout(initial_layout)

        decrease_layout = QHBoxLayout()
        decrease_label = QLabel("Overload decrease factor:")
        decrease_label.setToolTip(
            "Multiplier applied to this provider's current concurrency after a\n"
            "429, 5xx response, connection failure, or provider timeout.\n\n"
            "Lower values back off more aggressively: 0.5 changes 128 requests\n"
            "to 64. This stabilizes timeout-heavy providers but may temporarily\n"
            "underuse a fast connection. Higher values retain more throughput\n"
            "but can prolong overload.\n\n"
            "Recommended for timeout-heavy workloads: 0.50."
        )
        decrease_layout.addWidget(decrease_label)
        self.provider_decrease_factor_spinbox = QDoubleSpinBox()
        self.provider_decrease_factor_spinbox.setRange(0.10, 0.95)
        self.provider_decrease_factor_spinbox.setSingleStep(0.05)
        self.provider_decrease_factor_spinbox.setDecimals(2)
        self.provider_decrease_factor_spinbox.setValue(
            float(
                getattr(
                    self.cfg.autoortho,
                    "provider_origin_decrease_factor",
                    0.5,
                )
            )
        )
        self.provider_decrease_factor_spinbox.setObjectName(
            "provider_origin_decrease_factor"
        )
        self.provider_decrease_factor_spinbox.setToolTip(
            decrease_label.toolTip()
        )
        decrease_layout.addWidget(
            self.provider_decrease_factor_spinbox
        )
        decrease_layout.addStretch()
        advanced_adaptive_layout.addLayout(decrease_layout)

        cooldown_layout = QHBoxLayout()
        cooldown_label = QLabel("Overload cooldown:")
        cooldown_label.setToolTip(
            "Minimum time between concurrency reductions for the same provider.\n\n"
            "A short cooldown reacts repeatedly and can collapse throughput when\n"
            "many requests fail in one burst. A longer cooldown treats correlated\n"
            "failures as one event, but reacts more slowly to sustained overload.\n\n"
            "Recommended: 5 seconds."
        )
        cooldown_layout.addWidget(cooldown_label)
        self.provider_cooldown_spinbox = QDoubleSpinBox()
        self.provider_cooldown_spinbox.setRange(0.0, 60.0)
        self.provider_cooldown_spinbox.setSingleStep(1.0)
        self.provider_cooldown_spinbox.setDecimals(1)
        self.provider_cooldown_spinbox.setSuffix(" s")
        self.provider_cooldown_spinbox.setValue(
            float(
                getattr(
                    self.cfg.autoortho,
                    "provider_origin_cooldown_seconds",
                    5.0,
                )
            )
        )
        self.provider_cooldown_spinbox.setObjectName(
            "provider_origin_cooldown_seconds"
        )
        self.provider_cooldown_spinbox.setToolTip(
            cooldown_label.toolTip()
        )
        cooldown_layout.addWidget(self.provider_cooldown_spinbox)
        cooldown_layout.addStretch()
        advanced_adaptive_layout.addLayout(cooldown_layout)

        self.advanced_adaptive_widget.setVisible(False)
        autoortho_layout.addWidget(self.advanced_adaptive_widget)

        def _toggle_advanced_adaptive(checked):
            enabled = self.provider_adaptive_check.isChecked()
            self.advanced_adaptive_widget.setVisible(
                bool(checked and enabled)
            )
            self.advanced_adaptive_toggle.setText(
                "Advanced adaptive tuning ▾"
                if checked and enabled
                else "Advanced adaptive tuning ▸"
            )

        def _adaptive_enabled_changed(enabled):
            self.advanced_adaptive_toggle.setEnabled(enabled)
            self.provider_controller_v2_check.setEnabled(enabled)
            if not enabled:
                self.advanced_adaptive_toggle.setChecked(False)

        self.advanced_adaptive_toggle.toggled.connect(
            _toggle_advanced_adaptive
        )
        self.provider_adaptive_check.toggled.connect(
            _adaptive_enabled_changed
        )
        for control in (
            self.provider_adaptive_check,
            self.provider_controller_v2_check,
            self.provider_inflight_spinbox,
            self.provider_connections_spinbox,
            self.provider_initial_concurrency_spinbox,
        ):
            signal = (
                control.toggled
                if isinstance(control, QCheckBox)
                else control.valueChanged
            )
            signal.connect(self._update_provider_status)
        self.advanced_adaptive_toggle.setEnabled(
            self.provider_adaptive_check.isChecked()
        )
        self.provider_controller_v2_check.setEnabled(
            self.provider_adaptive_check.isChecked()
        )
        self._update_provider_status()

        memory_layout = QHBoxLayout()
        memory_label = QLabel("Concurrent live tiles:")
        memory_label.setToolTip(
            "Bounds complete live tile builds before allocating large ZL17\n"
            "composition buffers. Downloads remain independently concurrent."
        )
        memory_layout.addWidget(memory_label)
        self.live_tile_admission_spinbox = ModernSpinBox()
        self.live_tile_admission_spinbox.setRange(1, 128)
        self.live_tile_admission_spinbox.setValue(
            int(getattr(self.cfg.autoortho, "live_tile_admission", 16))
        )
        self.live_tile_admission_spinbox.setObjectName("live_tile_admission")
        memory_layout.addWidget(self.live_tile_admission_spinbox)
        memory_layout.addWidget(QLabel("Fallback image cache/tile:"))
        self.tile_image_cache_mb_spinbox = ModernSpinBox()
        self.tile_image_cache_mb_spinbox.setRange(0, 512)
        self.tile_image_cache_mb_spinbox.setSuffix(" MB")
        self.tile_image_cache_mb_spinbox.setValue(
            int(getattr(self.cfg.autoortho, "tile_image_cache_mb", 96))
        )
        self.tile_image_cache_mb_spinbox.setObjectName("tile_image_cache_mb")
        memory_layout.addWidget(self.tile_image_cache_mb_spinbox)
        memory_layout.addStretch()
        autoortho_layout.addLayout(memory_layout)

        # HTTP/1.1 fallback threads
        threads_layout = QHBoxLayout()
        threads_label = QLabel("HTTP/1.1 fallback threads:")
        threads_label.setToolTip(
            "Used only when the shared asynchronous broker is unavailable.\n"
            "Normal network concurrency is controlled by Maximum requests in flight."
        )
        threads_layout.addWidget(threads_label)
        self.fetch_threads_spinbox = ModernSpinBox()
        self.fetch_threads_spinbox.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel

        max_threads = max(8, min(64, (os.cpu_count() or 4) * 2))
        self.fetch_threads_spinbox.setRange(1, max_threads)

        # Ensure initial value doesn't exceed available threads
        initial_threads = min(
            int(self.cfg.autoortho.fetch_threads), max_threads
        )
        self.fetch_threads_spinbox.setValue(initial_threads)
        self.fetch_threads_spinbox.setObjectName('fetch_threads')
        self.fetch_threads_spinbox.setToolTip(
            f"Number of local download dispatch threads per active mount "
            f"(1-{max_threads}). Network concurrency is controlled globally "
            "by the shared HTTP/2 broker."
        )

        threads_layout.addWidget(self.fetch_threads_spinbox)
        threads_layout.addStretch()
        autoortho_layout.addLayout(threads_layout)

        debug_visuals_group = QGroupBox("Visual Troubleshooting")
        self.debug_visuals_group = debug_visuals_group
        debug_visuals_layout = QVBoxLayout(debug_visuals_group)

        missing_color_layout = QHBoxLayout()
        missing_color_layout.setSpacing(10)
        missing_color_label = QLabel("Missing Tile Color:")
        missing_color_label.setToolTip(
            "This is the solid color used to fill a texture when\n"
            "scenery data cannot be fetched.  It can be useful to\n"
            "set this to a more visible color when tuning the waits\n"
            "setting to make it easier to see missing textures."
        )
        self.missing_color_button = StyledButton("Select")
        self.missing_color = QColor(
            self.cfg.autoortho.missing_color[0],
            self.cfg.autoortho.missing_color[1],
            self.cfg.autoortho.missing_color[2],
        )
        self.update_missing_color_button()
        self.missing_color_button.clicked.connect(self.show_missing_color_dialog)

        self.reset_color_button = StyledButton("Reset")
        self.reset_color_button.setToolTip(
            "Reset the missing texture color to the default gray."
        )
        self.reset_color_button.clicked.connect(self.reset_missing_color)
        missing_color_layout.addWidget(missing_color_label)
        missing_color_layout.addWidget(self.missing_color_button)
        missing_color_layout.addWidget(self.reset_color_button)
        missing_color_layout.addStretch()
        debug_visuals_layout.addLayout(missing_color_layout)
        self.settings_layout.addWidget(debug_visuals_group)

        if self.cfg.autoortho.using_custom_tiles:
            self.info_label = QLabel(
                "Note: You are using custom tiles. Max zoom near airports setting is incompatible with custom tiles, all tiles will be capped to the general max zoom level you set.\n\n"
                "You can use tiles with different zoom levels, they will be automatically capped to the maximum zoom level they support, even if a higher max zoom level than they support is set.\n"
            )
            self.info_label.setStyleSheet("color: #6da4e3; font-size: 14; font-weight: italic; font-weight: bold; text-align: justify;")
            # wrap text
            self.info_label.setWordWrap(True)
            autoortho_layout.addWidget(self.info_label)

        self._partition_autoortho_settings(
            autoortho_layout,
            perf_separator,
            prefetch_header,
            native_pipeline_header,
        )
        for section in (
            self.imagery_settings_group,
            self.performance_settings_group,
            self.prefetch_settings_group,
            self.pipeline_settings_group,
        ):
            self.settings_layout.addWidget(section)

        # Seasons Settings group
        seasons_group = QGroupBox("Seasons")
        self.seasons_settings_group = seasons_group
        seasons_layout = QVBoxLayout()
        seasons_group.setLayout(seasons_layout)

        # Enable control
        seasons_toggle_layout = QHBoxLayout()
        self.seasons_enabled_check = QCheckBox(
            "Enable Seasons Saturation Adjustments"
        )
        self.seasons_enabled_check.setToolTip(
            "Activates desaturation of base ortho texture to enhance the application of seasons effects.\n"
            "NOTE: This does not turn seasons on/off.\n"
            "Activate seasons by adding Seasons data in the Scenery tab."
        )

        seasons_enabled = bool(self.cfg.seasons.enabled)
        self.seasons_enabled_check.setChecked(seasons_enabled)
        self.seasons_enabled_check.toggled.connect(self.on_seasons_enabled_toggled)
        seasons_toggle_layout.addWidget(self.seasons_enabled_check)
        seasons_toggle_layout.addStretch()
        seasons_layout.addLayout(seasons_toggle_layout)

        # Spring saturation
        spr_row = QHBoxLayout()
        spr_label = QLabel("Spring Saturation")
        self.spr_sat_slider = ModernSlider()
        self.spr_sat_slider.setRange(0, 100)
        self.spr_sat_slider.setSingleStep(5)
        spr_val = int(float(self.cfg.seasons.spr_saturation))
        self.spr_sat_slider.setValue(spr_val)
        self.spr_sat_slider.setObjectName('spr_saturation')
        self.spr_sat_value_label = QLabel(f"{spr_val}%")
        self.spr_sat_slider.valueChanged.connect(
            lambda v: self.spr_sat_value_label.setText(f"{v}%")
        )
        spr_row.addWidget(spr_label)
        spr_row.addWidget(self.spr_sat_slider)
        spr_row.addWidget(self.spr_sat_value_label)
        seasons_layout.addLayout(spr_row)

        # Summer saturation
        sum_row = QHBoxLayout()
        sum_label = QLabel("Summer Saturation")
        self.sum_sat_slider = ModernSlider()
        self.sum_sat_slider.setRange(0, 100)
        self.sum_sat_slider.setSingleStep(5)
        sum_val = int(float(self.cfg.seasons.sum_saturation))
        self.sum_sat_slider.setValue(sum_val)
        self.sum_sat_slider.setObjectName('sum_saturation')
        self.sum_sat_value_label = QLabel(f"{sum_val}%")
        self.sum_sat_slider.valueChanged.connect(
            lambda v: self.sum_sat_value_label.setText(f"{v}%")
        )
        sum_row.addWidget(sum_label)
        sum_row.addWidget(self.sum_sat_slider)
        sum_row.addWidget(self.sum_sat_value_label)
        seasons_layout.addLayout(sum_row)

        # Fall saturation
        fal_row = QHBoxLayout()
        fal_label = QLabel("Fall Saturation")
        self.fal_sat_slider = ModernSlider()
        self.fal_sat_slider.setRange(0, 100)
        self.fal_sat_slider.setSingleStep(5)
        fal_val = int(float(self.cfg.seasons.fal_saturation))
        self.fal_sat_slider.setValue(fal_val)
        self.fal_sat_slider.setObjectName('fal_saturation')
        self.fal_sat_value_label = QLabel(f"{fal_val}%")
        self.fal_sat_slider.valueChanged.connect(
            lambda v: self.fal_sat_value_label.setText(f"{v}%")
        )
        fal_row.addWidget(fal_label)
        fal_row.addWidget(self.fal_sat_slider)
        fal_row.addWidget(self.fal_sat_value_label)
        seasons_layout.addLayout(fal_row)

        # Winter saturation
        win_row = QHBoxLayout()
        win_label = QLabel("Winter Saturation")
        self.win_sat_slider = ModernSlider()
        self.win_sat_slider.setRange(0, 100)
        self.win_sat_slider.setSingleStep(5)
        win_val = int(float(self.cfg.seasons.win_saturation))
        self.win_sat_slider.setValue(win_val)
        self.win_sat_slider.setObjectName('win_saturation')
        self.win_sat_value_label = QLabel(f"{win_val}%")
        self.win_sat_slider.valueChanged.connect(
            lambda v: self.win_sat_value_label.setText(f"{v}%")
        )
        win_row.addWidget(win_label)
        win_row.addWidget(self.win_sat_slider)
        win_row.addWidget(self.win_sat_value_label)
        seasons_layout.addLayout(win_row)

        # Initialize enabled state of sliders
        self._set_seasons_controls_enabled(seasons_enabled)

        self.settings_layout.addWidget(seasons_group)

        # DDS Compression Settings group
        dds_group = QGroupBox("DDS Compression Settings")
        self.dds_settings_group = dds_group
        dds_layout = QVBoxLayout()
        dds_group.setLayout(dds_layout)

        # Compressor
        supported_compressors = ['ISPC'] if self.system == "darwin" else ['ISPC', 'STB']
        if not self.system == "darwin":
            compressor_layout = QHBoxLayout()
            compressor_label = QLabel("Compressor:")
            compressor_label.setToolTip(
                "Algorithm used for DDS texture compression:\n"
                "• ISPC: Intel's high-performance compressor (recommended)\n"
                "  - Faster compression, better quality\n"
                "  - Requires modern CPU\n"
                "• STB: Standard compressor (compatibility)\n"
                "  - Slower but works on all systems\n"
                "  - Use if ISPC causes issues"
            )
            compressor_layout.addWidget(compressor_label)
            self.compressor_combo = QComboBox()
            self.compressor_combo.installEventFilter(self)
            self.compressor_combo.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel
            self.compressor_combo.addItems(supported_compressors)
            self.compressor_combo.setCurrentText(self.cfg.pydds.compressor)
            self.compressor_combo.setObjectName('compressor')
            self.compressor_combo.setToolTip(
                "Select compression algorithm (ISPC recommended)"
            )
            compressor_layout.addWidget(self.compressor_combo)
            compressor_layout.addStretch()
            dds_layout.addLayout(compressor_layout)
        else:
            if self.cfg.pydds.compressor not in supported_compressors:
                self.cfg.pydds.compressor = "ISPC"
                QMessageBox.warning(self, "Warning", "ISPC is the only supported compressor on MacOS, your current compressor has been changed to ISPC.")

        # Format
        format_layout = QHBoxLayout()
        format_label = QLabel("Format:")
        format_label.setToolTip(
            "DDS compression format:\n"
            "• BC1: Smaller files, no transparency, good for terrain\n"
            "  - 4:1 compression ratio\n"
            "  - Recommended for most scenery\n"
            "• BC3: Larger files, supports transparency\n"
            "  - 3:1 compression ratio\n"
            "  - Use only if transparency is needed"
        )
        format_layout.addWidget(format_label)
        self.format_combo = QComboBox()
        self.format_combo.installEventFilter(self)
        self.format_combo.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel
        self.format_combo.addItems(['BC1', 'BC3'])
        self.format_combo.setCurrentText(self.cfg.pydds.format)
        self.format_combo.setObjectName('format')
        self.format_combo.setToolTip(
            "Select DDS format (BC1 recommended for most uses)"
        )
        format_layout.addWidget(self.format_combo)
        format_layout.addStretch()
        dds_layout.addLayout(format_layout)

        self.settings_layout.addWidget(dds_group)

        # General Settings group
        general_group = QGroupBox("Application Window")
        self.general_settings_group = general_group
        general_layout = QVBoxLayout()
        general_group.setLayout(general_layout)


        self.gui_check = QCheckBox("Start AutoOrtho with the desktop app")
        self.gui_check.setChecked(self.cfg.general.gui)
        self.gui_check.setObjectName('gui')
        self.gui_check.setToolTip(
            "Show graphical interface when AutoOrtho starts.\n"
            "If disabled, AutoOrtho runs in background only.\n"
            "Recommended: Enabled for easier monitoring and control."
        )
        general_layout.addWidget(self.gui_check)

        general_layout.addSpacing(10)

        self.hide_check = QCheckBox(
            "Minimize to the system tray when streaming starts"
        )
        self.hide_check.setChecked(self.cfg.general.hide)
        self.hide_check.setObjectName('hide')
        self.hide_check.setToolTip(
            "Minimize AutoOrtho window to system tray when running.\n"
            "Helps keep desktop clean during long flights.\n"
            "You can still access it from the system tray (the menu bar on\n"
            "macOS, or by clicking the Dock icon)."
        )
        general_layout.addWidget(self.hide_check)

        self.settings_layout.addWidget(general_group)

        self._build_updates_settings_group()

        logging_group = QGroupBox("Log Detail")
        self.logging_settings_group = logging_group
        logging_layout = QVBoxLayout(logging_group)

        # Console/UI log level
        console_log_level_layout = QHBoxLayout()
        console_log_level_label = QLabel("UI Log Level:")
        console_log_level_label.setToolTip(
            "Set the minimum log level displayed in the UI Logs tab.\n"
            "DEBUG: Show all messages (very verbose)\n"
            "INFO: Show informational messages and above (recommended)\n"
            "WARNING: Show only warnings and errors\n"
            "ERROR: Show only errors and critical messages\n"
            "CRITICAL: Show only critical errors\n\n"
            "Changes take effect immediately.\n"
            "This does not affect the log file."
        )
        console_log_level_layout.addWidget(console_log_level_label)
        self.console_log_level_combo = QComboBox()
        self.console_log_level_combo.installEventFilter(self)
        self.console_log_level_combo.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel
        self.console_log_level_combo.addItems(['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'])
        console_level = getattr(self.cfg.general, 'console_log_level', 'INFO').upper()
        self.console_log_level_combo.setCurrentText(console_level)
        self.console_log_level_combo.setObjectName('console_log_level')
        self.console_log_level_combo.setToolTip(
            "Select the minimum log level for the UI (INFO recommended)\n"
            "Changes take effect immediately - no restart needed!"
        )
        self.console_log_level_combo.currentTextChanged.connect(self.on_console_log_level_changed)
        console_log_level_layout.addWidget(self.console_log_level_combo)
        console_log_level_layout.addStretch()
        logging_layout.addLayout(console_log_level_layout)

        # File log level
        file_log_level_layout = QHBoxLayout()
        file_log_level_label = QLabel("File Log Level:")
        file_log_level_label.setToolTip(
            "Set the minimum log level saved to the log file.\n"
            "DEBUG: Save all messages (recommended for bug reports)\n"
            "INFO: Save informational messages and above\n"
            "WARNING: Save only warnings and errors\n"
            "ERROR: Save only errors and critical messages\n"
            "CRITICAL: Save only critical errors\n\n"
            "Changes take effect immediately.\n"
            "This does not affect what's shown in the UI.\n"
            "DEBUG is recommended so bug reports include full details."
        )
        file_log_level_layout.addWidget(file_log_level_label)
        self.file_log_level_combo = QComboBox()
        self.file_log_level_combo.installEventFilter(self)
        self.file_log_level_combo.setFocusPolicy(Qt.StrongFocus) # Prevent focus by hovering mouse wheel
        self.file_log_level_combo.addItems(['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'])
        file_level = getattr(self.cfg.general, 'file_log_level', 'DEBUG').upper()
        self.file_log_level_combo.setCurrentText(file_level)
        self.file_log_level_combo.setObjectName('file_log_level')
        self.file_log_level_combo.setToolTip(
            "Select the minimum log level for the file (DEBUG recommended)\n"
            "Changes take effect immediately - no restart needed."
        )
        self.file_log_level_combo.currentTextChanged.connect(self.on_file_log_level_changed)
        file_log_level_layout.addWidget(self.file_log_level_combo)
        file_log_level_layout.addStretch()
        logging_layout.addLayout(file_log_level_layout)

        self.settings_layout.addWidget(logging_group)

        diagnostics_group = QGroupBox("Performance Diagnostics")
        self.diagnostics_settings_group = diagnostics_group
        diagnostics_layout = QVBoxLayout()
        diagnostics_group.setLayout(diagnostics_layout)

        self.performance_profiling_check = QCheckBox(
            "Create a performance report for each flight session"
        )
        self.performance_profiling_check.setChecked(
            bool(getattr(self.cfg.diagnostics, 'performance_profiling', True))
        )
        self.performance_profiling_check.setObjectName('performance_profiling')
        self.performance_profiling_check.setToolTip(
            "Records tile pipeline latency histograms and samples CPU/RAM for every\n"
            "AutoOrtho process. A Markdown report and raw JSON timeline are written\n"
            "to the diagnostics report directory when scenery is unmounted."
        )
        diagnostics_layout.addWidget(self.performance_profiling_check)

        sampling_layout = QHBoxLayout()
        sampling_label = QLabel("Resource sample interval:")
        sampling_label.setToolTip(
            "How often process memory, CPU, thread count, and I/O are sampled.\n"
            "One second is recommended and has low overhead."
        )
        sampling_layout.addWidget(sampling_label)
        self.performance_sample_interval_spin = QDoubleSpinBox()
        self.performance_sample_interval_spin.setRange(0.1, 60.0)
        self.performance_sample_interval_spin.setSingleStep(0.5)
        self.performance_sample_interval_spin.setDecimals(1)
        self.performance_sample_interval_spin.setSuffix(" s")
        self.performance_sample_interval_spin.setValue(
            float(getattr(self.cfg.diagnostics, 'sample_interval_seconds', 1.0))
        )
        self.performance_sample_interval_spin.setObjectName(
            'sample_interval_seconds'
        )
        sampling_layout.addWidget(self.performance_sample_interval_spin)
        sampling_layout.addStretch()
        diagnostics_layout.addLayout(sampling_layout)

        checkpoint_layout = QHBoxLayout()
        checkpoint_label = QLabel("Profile checkpoint interval:")
        checkpoint_label.setToolTip(
            "How often worker stage histograms and gauges are atomically persisted.\n"
            "Checkpoints preserve useful diagnostics after a forced worker exit."
        )
        checkpoint_layout.addWidget(checkpoint_label)
        self.performance_checkpoint_interval_spin = QDoubleSpinBox()
        self.performance_checkpoint_interval_spin.setRange(1.0, 300.0)
        self.performance_checkpoint_interval_spin.setSingleStep(5.0)
        self.performance_checkpoint_interval_spin.setDecimals(0)
        self.performance_checkpoint_interval_spin.setSuffix(" s")
        self.performance_checkpoint_interval_spin.setValue(
            float(
                getattr(
                    self.cfg.diagnostics,
                    "checkpoint_interval_seconds",
                    10.0,
                )
            )
        )
        self.performance_checkpoint_interval_spin.setObjectName(
            "checkpoint_interval_seconds"
        )
        checkpoint_layout.addWidget(self.performance_checkpoint_interval_spin)
        checkpoint_layout.addStretch()
        diagnostics_layout.addLayout(checkpoint_layout)

        self.python_allocation_tracing_check = QCheckBox(
            "Trace Python allocation growth (diagnostic flights only)"
        )
        self.python_allocation_tracing_check.setChecked(
            bool(getattr(self.cfg.diagnostics, 'python_allocation_tracing', False))
        )
        self.python_allocation_tracing_check.setObjectName(
            'python_allocation_tracing'
        )
        self.python_allocation_tracing_check.setToolTip(
            "Adds file-and-line allocation growth to the report. This can slow the\n"
            "application and cannot see native C image/DDS buffers, so leave it off\n"
            "when measuring normal tile latency."
        )
        diagnostics_layout.addWidget(self.python_allocation_tracing_check)

        diagnostics_path = QLabel(
            f"Reports: {getattr(self.cfg.diagnostics, 'report_dir', '~/.autoortho-data/reports')}"
        )
        diagnostics_path.setWordWrap(True)
        diagnostics_path.setStyleSheet("color: #888; font-size: 11px;")
        diagnostics_layout.addWidget(diagnostics_path)

        self.settings_layout.addWidget(diagnostics_group)

        # FUSE Settings group
        fuse_group = QGroupBox("FUSE Settings")
        self.fuse_settings_group = fuse_group
        fuse_layout = QVBoxLayout()
        fuse_group.setLayout(fuse_layout)

        self.threading_check = QCheckBox("Enable multi-threading")
        self.threading_check.setChecked(self.cfg.fuse.threading)
        self.threading_check.setObjectName('threading')
        self.threading_check.setToolTip(
            "Use multiple threads for file system operations.\n"
            "Improves performance on multi-core systems.\n"
            "May cause issues on some older systems.\n"
            "Recommended: Enabled on modern multi-core CPUs."
        )
        fuse_layout.addWidget(self.threading_check)

        # Windows specific
        if self.system == 'windows':
            self.winfsp_check = QCheckBox("Prefer WinFSP over Dokan")
            self.winfsp_check.setChecked(self.cfg.windows.prefer_winfsp)
            self.winfsp_check.setObjectName('prefer_winfsp')
            self.winfsp_check.setToolTip(
                "WinFSP generally provides better performance than Dokan.\n"
                "Enable this if you have WinFSP installed.\n"
                "If you experience issues, try disabling this option.\n"
                "Recommended: Enabled (if WinFSP is available)"
            )
            fuse_layout.addWidget(self.winfsp_check)

        self.settings_layout.addWidget(fuse_group)

        # Flight Data Settings group
        flightdata_group = QGroupBox("Flight Data Settings")
        self.flightdata_settings_group = flightdata_group
        flightdata_layout = QVBoxLayout()
        flightdata_group.setLayout(flightdata_layout)

        # Web UI port
        webui_port_layout = QHBoxLayout()
        webui_port_label = QLabel("Web UI port:")
        webui_port_label.setToolTip(
            "Port number for the web-based monitoring interface.\n"
            "Access via http://localhost:[port] in your browser.\n"
            "Must be an unused port between 1024-65535.\n"
            "Default: 8080. Change if port conflicts occur."
        )
        webui_port_layout.addWidget(webui_port_label)
        self.webui_port_edit = QLineEdit(str(self.cfg.flightdata.webui_port))
        self.webui_port_edit.setObjectName('webui_port')
        self.webui_port_edit.setToolTip(
            "Port number for web interface (default: 8080)"
        )
        webui_port_layout.addWidget(self.webui_port_edit)
        webui_port_layout.addStretch()
        flightdata_layout.addLayout(webui_port_layout)

        # X-Plane UDP port
        xplane_port_layout = QHBoxLayout()
        xplane_port_label = QLabel("X-Plane UDP port:")
        xplane_port_label.setToolTip(
            "UDP port for receiving flight data from X-Plane.\n"
            "Must match the port configured in X-Plane's data output "
            "settings.\n"
            "Default: 49001. Check X-Plane Settings > Data Output."
        )
        xplane_port_layout.addWidget(xplane_port_label)
        self.xplane_udp_port_edit = QLineEdit(
            str(self.cfg.flightdata.xplane_udp_port)
        )
        self.xplane_udp_port_edit.setObjectName('xplane_udp_port')
        self.xplane_udp_port_edit.setToolTip(
            "UDP port for X-Plane data (must match X-Plane settings)"
        )
        xplane_port_layout.addWidget(self.xplane_udp_port_edit)
        xplane_port_layout.addStretch()
        flightdata_layout.addLayout(xplane_port_layout)

        self.settings_layout.addWidget(flightdata_group)

        # Night Exclusion Settings group (sun-position based)
        time_exclusion_group = QGroupBox("Night Exclusion (Sun Position)")
        self.night_settings_group = time_exclusion_group
        time_exclusion_layout = QVBoxLayout()
        time_exclusion_group.setLayout(time_exclusion_layout)

        # Info label
        time_exclusion_info = QLabel(
            "Automatically disable orthophoto scenery at night based on the sun's\n"
            "position. X-Plane will use default scenery with night lighting instead.\n"
            "Works accurately across seasons, latitudes, and with time acceleration."
        )
        time_exclusion_info.setStyleSheet("color: #888; font-size: 11px;")
        time_exclusion_info.setWordWrap(True)
        time_exclusion_layout.addWidget(time_exclusion_info)
        
        time_exclusion_layout.addSpacing(5)

        # Enable checkbox
        self.time_exclusion_enabled_check = QCheckBox("Enable night exclusion")
        time_exclusion_enabled = getattr(self.cfg.time_exclusion, 'enabled', False)
        self.time_exclusion_enabled_check.setChecked(time_exclusion_enabled)
        self.time_exclusion_enabled_check.setObjectName('time_exclusion_enabled')
        self.time_exclusion_enabled_check.setToolTip(
            "When enabled, AutoOrtho scenery will be automatically disabled at night\n"
            "based on the sun's elevation angle (sun_pitch_degrees dataref).\n"
            "X-Plane will fall back to default scenery with night lighting.\n"
            "Hysteresis prevents rapid toggling during twilight transitions."
        )
        self.time_exclusion_enabled_check.toggled.connect(self._on_time_exclusion_toggled)
        time_exclusion_layout.addWidget(self.time_exclusion_enabled_check)

        time_exclusion_layout.addSpacing(5)

        # Default to exclusion checkbox
        self.time_exclusion_default_check = QCheckBox("Start flight with exclusion active")
        default_to_exclusion = getattr(self.cfg.time_exclusion, 'default_to_exclusion', False)
        self.time_exclusion_default_check.setChecked(default_to_exclusion)
        self.time_exclusion_default_check.setObjectName('time_exclusion_default')
        self.time_exclusion_default_check.setToolTip(
            "When enabled, AutoOrtho will start with exclusion active until X-Plane starts\n"
            "sending sun position data. This ensures night flights start with default scenery.\n\n"
            "When disabled, AutoOrtho works normally until sun data confirms exclusion."
        )
        time_exclusion_layout.addWidget(self.time_exclusion_default_check)

        time_exclusion_layout.addSpacing(5)

        # Sun threshold inputs
        sun_threshold_widget = QWidget()
        sun_threshold_layout = QHBoxLayout(sun_threshold_widget)
        sun_threshold_layout.setContentsMargins(0, 0, 0, 0)

        night_threshold_label = QLabel("Night threshold:")
        sun_threshold_layout.addWidget(night_threshold_label)

        self.sun_night_threshold_spin = QDoubleSpinBox()
        self.sun_night_threshold_spin.setRange(-18.0, 0.0)
        self.sun_night_threshold_spin.setSingleStep(1.0)
        self.sun_night_threshold_spin.setSuffix("°")
        self.sun_night_threshold_spin.setValue(
            getattr(self.cfg.time_exclusion, 'sun_night_threshold', -12.0)
        )
        self.sun_night_threshold_spin.setObjectName('time_exclusion_sun_night')
        self.sun_night_threshold_spin.setToolTip(
            "Sun elevation angle to switch to night mode (exclusion active).\n"
            "-6° = civil twilight, -12° = nautical twilight, -18° = astronomical twilight"
        )
        self.sun_night_threshold_spin.setMaximumWidth(80)
        sun_threshold_layout.addWidget(self.sun_night_threshold_spin)

        sun_threshold_layout.addSpacing(20)

        day_threshold_label = QLabel("Day threshold:")
        sun_threshold_layout.addWidget(day_threshold_label)

        self.sun_day_threshold_spin = QDoubleSpinBox()
        self.sun_day_threshold_spin.setRange(-18.0, 0.0)
        self.sun_day_threshold_spin.setSingleStep(1.0)
        self.sun_day_threshold_spin.setSuffix("°")
        self.sun_day_threshold_spin.setValue(
            getattr(self.cfg.time_exclusion, 'sun_day_threshold', -10.0)
        )
        self.sun_day_threshold_spin.setObjectName('time_exclusion_sun_day')
        self.sun_day_threshold_spin.setToolTip(
            "Sun elevation angle to switch to day mode (ortho enabled).\n"
            "Should be higher than night threshold to provide hysteresis\n"
            "and prevent rapid toggling during twilight."
        )
        self.sun_day_threshold_spin.setMaximumWidth(80)
        sun_threshold_layout.addWidget(self.sun_day_threshold_spin)

        sun_threshold_layout.addStretch()
        time_exclusion_layout.addWidget(sun_threshold_widget)

        # Sun position info label
        sun_info_label = QLabel(
            "Nautical twilight (-12°) is when artificial lights dominate the landscape.\n"
            "The 2° gap between thresholds provides hysteresis to prevent flickering."
        )
        sun_info_label.setStyleSheet("color: #666; font-size: 10px; font-style: italic;")
        sun_info_label.setWordWrap(True)
        time_exclusion_layout.addWidget(sun_info_label)

        # Set initial enabled state for controls
        self._set_time_exclusion_controls_enabled(time_exclusion_enabled)

        self.settings_layout.addWidget(time_exclusion_group)

        self.settings_layout.addStretch()
        if self._settings_tracking_ready:
            self._hook_settings_widgets()

    def show_missing_color_dialog(self):
        color = QColorDialog.getColor(
            self.missing_color, self, "Select missing tile color"
        )
        if color.isValid():
            self.missing_color = color
            self.update_missing_color_button()
            self._on_settings_control_changed()

    def _get_missing_color_style(self):
        return f"""
                QPushButton {{
                    background-color: {self.missing_color.name()};
                    color: white;
                    border: 1px solid #555;
                    padding: 6px 12px;
                    border-radius: 4px;
                    font-size: 13px;
                }}
                QPushButton:hover {{
                    background-color: #4A4A4A;
                    border-color: #1d71d1;
                }}
                QPushButton:pressed {{
                    background-color: #2A2A2A;
                }}
                QPushButton:disabled {{
                    background-color: #2A2A2A;
                    color: #666;
                    border-color: #333;
                }}
            """

    def update_missing_color_button(self):
        self.missing_color_button.setStyleSheet(self._get_missing_color_style())

    def reset_missing_color(self):
        self.missing_color = QColor(66, 77, 55)
        self.update_missing_color_button()

    def on_seasons_enabled_toggled(self):
        try:
            enabled = self.seasons_enabled_check.isChecked()
            self._set_seasons_controls_enabled(enabled)
        except Exception:
            pass

    def _set_seasons_controls_enabled(self, enabled):
        try:
            for slider in (
                getattr(self, 'spr_sat_slider', None),
                getattr(self, 'sum_sat_slider', None),
                getattr(self, 'fal_sat_slider', None),
                getattr(self, 'win_sat_slider', None),
            ):
                if slider is not None:
                    slider.setEnabled(enabled)
            if self.compress_dsf_check is not None:
                self.compress_dsf_check.setEnabled(enabled)
        except Exception:
            pass

    def _on_time_exclusion_toggled(self):
        """Handle night exclusion checkbox toggle."""
        try:
            enabled = self.time_exclusion_enabled_check.isChecked()
            self._set_time_exclusion_controls_enabled(enabled)
        except Exception:
            pass

    def _set_time_exclusion_controls_enabled(self, enabled):
        """Enable/disable night exclusion controls."""
        try:
            if hasattr(self, 'time_exclusion_default_check'):
                self.time_exclusion_default_check.setEnabled(enabled)
            if hasattr(self, 'sun_night_threshold_spin'):
                self.sun_night_threshold_spin.setEnabled(enabled)
            if hasattr(self, 'sun_day_threshold_spin'):
                self.sun_day_threshold_spin.setEnabled(enabled)
        except Exception:
            pass

    def refresh_scenery_list(self):
        """Refresh the catalog asynchronously."""
        if (
            self.catalog_worker is not None
            and self.catalog_worker.isRunning()
        ):
            return
        worker = ServiceWorker(
            lambda cancel_event: self.catalog_service.fetch(
                cancel_event=cancel_event
            ),
            self,
        )
        self.catalog_worker = worker
        self.task_manager.create_task(
            "catalog-refresh",
            TaskType.CATALOG,
            "Refresh scenery catalog",
            stage="Checking releases",
            cancellable=True,
            cancel_callback=worker.cancel,
            retry_callback=self.refresh_scenery_list,
        )
        worker.completed.connect(self._on_catalog_refresh_result)
        worker.finished.connect(
            lambda current=worker: self._on_catalog_worker_finished(current)
        )
        worker.start()

    def _on_catalog_refresh_result(self, result):
        if isinstance(result, Exception):
            self.task_manager.fail_task(
                "catalog-refresh",
                str(result),
            )
            return
        if not result.success:
            if result.error.code.value == "cancelled":
                self.task_manager.mark_cancelled("catalog-refresh")
            else:
                self.task_manager.fail_task(
                    "catalog-refresh",
                    result.error.message,
                )
            return
        self.task_manager.complete_task(
            "catalog-refresh",
            stage="Catalog refreshed",
        )
        self._render_scenery_list()

    def _on_catalog_worker_finished(self, worker):
        if self.catalog_worker is worker:
            self.catalog_worker = None
        task = self.task_manager.task("catalog-refresh")
        if task is not None and task.state == TaskState.CANCELLING:
            self.task_manager.mark_cancelled("catalog-refresh")

    def _render_scenery_list(self):
        """Render the latest catalog snapshot without doing I/O."""
        # Clear existing widgets
        while self.scenery_layout.count():
            child = self.scenery_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()

        for r in self.dl.regions.values():
            # Parsed by the catalog worker (it reads from GitHub); not here,
            # on the window's thread. If that failed the release shows what
            # the release list says: its name and version.
            latest = r.get_latest_release()

            # Create scenery item frame
            item_frame = QFrame()
            item_frame.setFrameStyle(QFrame.Shape.Box)
            item_frame.setStyleSheet("""
                QFrame {
                    background-color: #2A2A2A;
                    border: 1px solid #3A3A3A;
                    border-radius: 4px;
                    padding: 10px;
                    margin: 5px;
                }
            """)

            item_layout = QVBoxLayout()
            item_frame.setLayout(item_layout)

            # Title
            title_label = QLabel(f"<b>{latest.name}</b>")
            title_label.setStyleSheet("color: #6da4e3; font-size: 16px;")
            item_layout.addWidget(title_label)

            pending_update = False
            if r.local_rel:
                self.installed_packages.append(r.region_id)
                version_label = QLabel(f"Current version: {r.local_rel.ver}")
                item_layout.addWidget(version_label)
                if version.parse(latest.ver) > version.parse(r.local_rel.ver):
                    pending_update = True
            else:
                version_label = QLabel("Not installed")
                version_label.setStyleSheet("color: #999;")
                item_layout.addWidget(version_label)
                pending_update = True

            if pending_update:
                info_label = QLabel(
                    f"Available: v{latest.ver} | "
                    f"Size: {latest.totalsize/1048576:.2f} MB | "
                    f"Downloads: {latest.download_count}"
                    if latest.parsed else f"Available: v{latest.ver}"
                )
                info_label.setStyleSheet("color: #BBB;")
                item_layout.addWidget(info_label)

                # Progress bars (hidden initially)
                progress_current = QProgressBar()
                progress_current.setVisible(False)
                progress_current.setObjectName(f"progress-current-{r.region_id}")
                progress_current.setToolTip("Current file download progress")
                item_layout.addWidget(progress_current)

                progress_overall = QProgressBar()
                progress_overall.setVisible(False)
                progress_overall.setObjectName(f"progress-overall-{r.region_id}")
                progress_overall.setToolTip("Overall download progress across all files")
                item_layout.addWidget(progress_overall)

                # Install button
                install_btn = StyledButton("Install", primary=True)
                install_btn.setFixedSize(150,35)
                install_btn.setStyleSheet(
                    """
                    background-color: #2d78ba;
                    font-size: 16px;
                    font-weight: bold;
                    text-align: center;
                    line-height: 30px;
                    """
                )
                install_btn.setObjectName(f"scenery-{r.region_id}")
                install_btn.clicked.connect(
                    lambda checked, rid=r.region_id: (
                        self.on_install_scenery(rid)
                    )
                )
                item_layout.addWidget(install_btn)

            else:
                status_label = QLabel("✓ Up to date")
                status_label.setStyleSheet("color: #4CAF50;")
                item_layout.addWidget(status_label)
                delete_btn = StyledButton("Uninstall", primary=False)
                delete_btn.setObjectName(f"uninstall-{r.region_id}")
                delete_btn.setToolTip(
                    f"Uninstall the scenery package {latest.name}.\n"
                    "This will remove the scenery package from your system."
                )
                delete_btn.setStyleSheet(
                    """
                    background-color: #ba0000;
                    color: white;
                    font-size: 16px;
                    font-weight: bold;
                    text-align: center;
                    line-height: 30px;
                    """
                )
                delete_btn.setFixedSize(150,35)
                delete_btn.clicked.connect(
                    lambda checked, rid=r.region_id: (
                        self.on_delete_scenery(rid)
                    )
                )
                seasons_apply_status = latest.seasons_apply_status
                roughness_apply_status = getattr(latest, 'roughness_apply_status', downloader.RoughnessApplyStatus.NOT_APPLIED)
                roughness_value = getattr(latest, 'roughness_value', None)

                package_name = os.path.basename(latest.subfolder_dir)
                if package_name not in self.installed_package_names:
                    self.installed_package_names.append(package_name)

                # Create the scenery patches status widget
                patches_widget = SceneryPatchesWidget(
                    parent=self,
                    seasons_status=seasons_apply_status,
                    roughness_status=roughness_apply_status,
                    roughness_value=roughness_value
                )
                patches_widget.setObjectName(f"patches-widget-{package_name}")

                # Scenery Options button - unified menu for all patch options
                scenery_options_btn = StyledButton("Scenery Options", primary=False)
                scenery_options_btn.setFixedSize(150, 35)
                scenery_options_btn.setStyleSheet(
                    """
                    background-color: #2d78ba;
                    font-size: 14px;
                    font-weight: bold;
                    text-align: center;
                    line-height: 30px;
                    """
                )
                scenery_options_btn.setObjectName(f"scenery-options-{package_name}")
                scenery_options_btn.clicked.connect(
                    lambda checked, rid=package_name, ss=seasons_apply_status, rs=roughness_apply_status, rv=roughness_value: (
                        self.on_scenery_options_clicked(rid, ss, rs, rv)
                    )
                )

                h_layout = QHBoxLayout()
                h_layout.setSpacing(10)
                h_layout.addWidget(patches_widget, 1)
                buttons_col = QVBoxLayout()
                buttons_col.addStretch()
                buttons_row = QHBoxLayout()
                buttons_row.setSpacing(10)
                buttons_row.addWidget(scenery_options_btn)
                buttons_row.addWidget(delete_btn)
                buttons_col.addLayout(buttons_row)
                buttons_col.addStretch()
                h_layout.addLayout(buttons_col)

                # Progress bar for patching operations (shared between seasons and roughness)
                patch_progress_bar = QProgressBar()
                patch_progress_bar.setVisible(False)
                patch_progress_bar.setObjectName(f"dsf-progress-bar-{package_name}")
                patch_progress_bar.setToolTip("Progress of patching operations")
                patch_progress_bar.setRange(0, 100)

                item_layout.addLayout(h_layout)
                item_layout.addWidget(patch_progress_bar)


            self.scenery_layout.addWidget(item_frame)

        self.scenery_layout.addStretch()
        if self.phase3_active:
            self.scenery_library_page.set_regions(
                self.dl.regions.values(),
                self.task_manager.tasks.values(),
            )
            self._refresh_region_checks()

    def on_restore_default_dsfs(self, region_id):
        """Handle restoring default DSFs"""
        self.task_manager.create_task(
            f"scenery-restore:{region_id}",
            TaskType.RESTORE,
            "Restore default scenery files",
            package=region_id,
            stage="Preparing",
            retry_callback=lambda rid=region_id: self.on_restore_default_dsfs(
                rid
            ),
        )
        # Button now is scenery-options, disable it while working
        button = self.findChild(QPushButton, f"scenery-options-{region_id}")
        if button:
            button.setEnabled(False)
            button.setText("Working...")

        dsf_progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
        if dsf_progress_bar:
            dsf_progress_bar.setVisible(True)

        # Create worker thread
        worker = RestoreDefaultDsfsWorker(self.dl, region_id)
        worker.finished.connect(self.on_restore_default_dsfs_finished)
        worker.error.connect(self.on_restore_default_dsfs_error)
        worker.progress.connect(self.on_restore_default_dsfs_progress)
        # Keep a strong reference so the thread isn't GC'd while running
        worker.setParent(self)
        self.restore_default_dsfs_workers[region_id] = worker
        worker.start()

    def on_restore_default_dsfs_error(self, region_id, error_msg):
        """Handle restore default DSFs error"""
        self.task_manager.fail_task(
            f"scenery-restore:{region_id}",
            error_msg,
        )
        self.show_error.emit(f"Failed to restore default DSFs to {region_id}:\n{error_msg}")
        self.on_restore_default_dsfs_finished(region_id, False)

    def on_restore_default_dsfs_finished(self, region_id, success):
        """Handle restore default DSFs completion"""
        # Drop the finished job first: a job left here counts as active work
        # and blocks Start Streaming and Quit for the rest of the session.
        worker = self.restore_default_dsfs_workers.pop(region_id, None)
        if worker is not None:
            try:
                # finished/error are emitted from run(), so this returns at once.
                worker.wait()
                worker.deleteLater()
            except Exception:
                pass
        button = self.findChild(QPushButton, f"scenery-options-{region_id}")
        if button:
            button.setEnabled(True)
            button.setText("Scenery Options")
        dsf_progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
        if dsf_progress_bar:
            dsf_progress_bar.setVisible(False)
        task_id = f"scenery-restore:{region_id}"
        task = self.task_manager.task(task_id)
        if success:
            self.task_manager.complete_task(task_id, stage="Restored")
        elif task is not None and task.state != TaskState.FAILED:
            self.task_manager.fail_task(
                task_id,
                f"Failed to restore {region_id}.",
            )
        # If this was part of a reapply flow, start add seasons next
        try:
            if success and region_id in self.reapply_after_restore:
                self.reapply_after_restore.discard(region_id)
                self._start_add_seasons_job(region_id)
                return
        except Exception:
            pass
        self.refresh_scenery_list()

    def on_restore_default_dsfs_progress(self, region_id, progress_data):
        """Update restore default DSFs progress"""
        self.task_manager.update_task(
            f"scenery-restore:{region_id}",
            stage=progress_data.get("status", "Restoring files"),
            progress=float(progress_data.get("pcnt_done", 0) or 0),
        )
        dsf_progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
        if dsf_progress_bar:
            dsf_progress_bar.setValue(progress_data["pcnt_done"])

    def on_scenery_options_clicked(self, region_id, seasons_status, roughness_status, roughness_value):
        """Show unified Scenery Options menu with Seasons and SUPER_ROUGHNESS options"""
        if getattr(self, 'running', False):
            QMessageBox.warning(
                self,
                "Operation Not Allowed While Running",
                "Cannot modify scenery patches while AutoOrtho is running. Please stop AutoOrtho first."
            )
            return

        # Build a styled, informative menu
        menu = QMenu(self)
        menu.setStyleSheet(
            """
            QMenu {
                background-color: #2A2A2A;
                border: 1px solid #3A3A3A;
                padding: 6px;
            }
            QMenu::item {
                color: #E0E0E0;
                padding: 8px 14px;
                background-color: transparent;
            }
            QMenu::icon {
                padding-left: 6px;
            }
            QMenu::item:selected {
                background-color: #3A3A3A;
                color: #ffffff;
            }
            QMenu::item:disabled {
                color: #666;
            }
            QMenu::separator {
                height: 1px;
                background: #3A3A3A;
                margin: 6px 8px;
            }
            """
        )

        # Use standard icons
        style = self.style()
        icon_add = style.standardIcon(QStyle.StandardPixmap.SP_DialogApplyButton)
        icon_repair = style.standardIcon(QStyle.StandardPixmap.SP_DialogResetButton)
        icon_reapply = style.standardIcon(QStyle.StandardPixmap.SP_BrowserReload)
        icon_restore = style.standardIcon(QStyle.StandardPixmap.SP_TrashIcon)
        icon_edit = style.standardIcon(QStyle.StandardPixmap.SP_FileDialogDetailedView)

        # === SEASONS SECTION ===
        seasons_header = menu.addAction("SEASONS")
        seasons_header.setEnabled(False)
        seasons_header_font = seasons_header.font()
        seasons_header_font.setBold(True)
        seasons_header.setFont(seasons_header_font)

        # Built with X-Plane 12's seasonal data (e.g. the XP12 set): nothing to add
        if seasons_status == downloader.SeasonsApplyStatus.INCLUDED:
            included = menu.addAction("Included in this scenery")
            included.setEnabled(False)
            included.setToolTip(
                "This scenery already has X-Plane 12's native seasons."
            )

        # Add Seasons - only if not applied
        add_seasons_action = None
        if seasons_status == downloader.SeasonsApplyStatus.NOT_APPLIED:
            add_seasons_action = menu.addAction(icon_add, "Add Native Seasons")

        # Repair - only if partially applied
        repair_seasons_action = None
        if seasons_status == downloader.SeasonsApplyStatus.PARTIALLY_APPLIED:
            repair_seasons_action = menu.addAction(icon_repair, "Repair Seasons")

        # Reapply and Restore - only if applied or partially applied
        reapply_seasons_action = None
        restore_seasons_action = None
        if seasons_status in (downloader.SeasonsApplyStatus.PARTIALLY_APPLIED, downloader.SeasonsApplyStatus.APPLIED):
            reapply_seasons_action = menu.addAction(icon_reapply, "Reapply Seasons")
            restore_seasons_action = menu.addAction(icon_restore, "Restore Default DSFs")

        menu.addSeparator()

        # === SUPER_ROUGHNESS SECTION ===
        roughness_header = menu.addAction(
            "TERRAIN REFLECTIVITY (SUPER_ROUGHNESS)"
        )
        roughness_header.setEnabled(False)
        roughness_header_font = roughness_header.font()
        roughness_header_font.setBold(True)
        roughness_header.setFont(roughness_header_font)

        # Apply SUPER_ROUGHNESS - only if not applied
        apply_roughness_action = None
        if roughness_status == downloader.RoughnessApplyStatus.NOT_APPLIED:
            apply_roughness_action = menu.addAction(
                icon_add,
                "Apply Terrain Reflectivity…",
            )

        # Change Value - only if applied or partially applied
        change_roughness_action = None
        remove_roughness_action = None
        if roughness_status in (downloader.RoughnessApplyStatus.PARTIALLY_APPLIED, downloader.RoughnessApplyStatus.APPLIED):
            current_val_text = f" (current: {roughness_value:.1f})" if roughness_value is not None else ""
            change_roughness_action = menu.addAction(
                icon_edit,
                f"Change Terrain Reflectivity{current_val_text}",
            )
            remove_roughness_action = menu.addAction(
                icon_restore,
                "Remove Terrain Reflectivity",
            )

        # Repair roughness - only if partially applied
        repair_roughness_action = None
        if roughness_status == downloader.RoughnessApplyStatus.PARTIALLY_APPLIED:
            repair_roughness_action = menu.addAction(
                icon_repair,
                "Repair Terrain Reflectivity",
            )

        # Position menu anchored to the triggering button, falling back to cursor
        btn = self.findChild(QPushButton, f"scenery-options-{region_id}")
        global_pos = QCursor.pos() if btn is None else btn.mapToGlobal(QPoint(0, btn.height()))
        chosen = menu.exec(global_pos)
        if not chosen:
            return

        # Handle chosen action
        if chosen == add_seasons_action:
            self.on_add_seasons(region_id, seasons_status)
        elif chosen == repair_seasons_action:
            self._start_add_seasons_job(region_id)
        elif chosen == reapply_seasons_action:
            msg = (
                "Reapply will first restore all DSFs to defaults (removing seasons), "
                "and then re-apply Native Seasons.\n\nProceed?"
            )
            reply = QMessageBox.question(
                self, "Confirm Reapply", msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if reply == QMessageBox.StandardButton.Yes:
                self.reapply_after_restore.add(region_id)
                self.on_restore_default_dsfs(region_id)
        elif chosen == restore_seasons_action:
            msg = "Restore will revert all DSFs to their original state and remove Native Seasons.\n\nProceed?"
            reply = QMessageBox.question(
                self, "Confirm Restore", msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if reply == QMessageBox.StandardButton.Yes:
                self.on_restore_default_dsfs(region_id)
        elif chosen == apply_roughness_action:
            self._show_roughness_dialog(region_id, is_update=False, current_value=1.0)
        elif chosen == change_roughness_action:
            current = roughness_value if roughness_value is not None else 1.0
            self._show_roughness_dialog(region_id, is_update=True, current_value=current)
        elif chosen == remove_roughness_action:
            msg = (
                "This will remove terrain reflectivity settings from all "
                ".ter files.\n\nProceed?"
            )
            reply = QMessageBox.question(
                self, "Confirm Remove", msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._start_remove_roughness_job(region_id)
        elif chosen == repair_roughness_action:
            # Re-apply with same value to fix partial application
            current = roughness_value if roughness_value is not None else 1.0
            self._start_add_roughness_job(region_id, current)

    def _show_roughness_dialog(self, region_id, is_update=False, current_value=1.0):
        """Show the SUPER_ROUGHNESS value selection dialog."""
        dialog = RoughnessValueDialog(self, current_value=current_value, is_update=is_update)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            value = dialog.get_value()
            self._start_add_roughness_job(region_id, value)

    def _start_add_roughness_job(self, region_id, roughness_value):
        """Start the SUPER_ROUGHNESS patching job."""
        self.task_manager.create_task(
            f"roughness:{region_id}",
            TaskType.ROUGHNESS,
            "Apply terrain reflectivity",
            package=region_id,
            stage="Scanning terrain files",
            retry_callback=lambda rid=region_id, value=roughness_value: (
                self._start_add_roughness_job(rid, value)
            ),
        )
        button = self.findChild(QPushButton, f"scenery-options-{region_id}")
        if button:
            button.setEnabled(False)
            button.setText("Scanning...")

        progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
        if progress_bar:
            progress_bar.setVisible(True)
            progress_bar.setRange(0, 0)  # indeterminate while scanning
            progress_bar.setFormat("Scanning for .ter files...")

        # Create worker thread
        worker = AddRoughnessWorker(region_id, self.cfg.paths.scenery_path, roughness_value)
        worker.progress.connect(self.on_add_roughness_progress)
        worker.finished.connect(self.on_add_roughness_finished)
        worker.error.connect(self.on_add_roughness_error)
        worker.setParent(self)
        
        # Store worker reference
        if not hasattr(self, 'add_roughness_workers'):
            self.add_roughness_workers = {}
        self.add_roughness_workers[region_id] = worker
        worker.start()
        self._update_run_button_for_seasons_state()

    def _start_remove_roughness_job(self, region_id):
        """Start the SUPER_ROUGHNESS removal job."""
        self.task_manager.create_task(
            f"roughness:{region_id}",
            TaskType.ROUGHNESS,
            "Remove terrain reflectivity",
            package=region_id,
            stage="Preparing",
            retry_callback=lambda rid=region_id: (
                self._start_remove_roughness_job(rid)
            ),
        )
        button = self.findChild(QPushButton, f"scenery-options-{region_id}")
        if button:
            button.setEnabled(False)
            button.setText("Removing...")

        progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
        if progress_bar:
            progress_bar.setVisible(True)
            progress_bar.setRange(0, 100)
            progress_bar.setValue(0)

        # Create worker thread
        worker = RestoreRoughnessWorker(region_id, self.cfg.paths.scenery_path)
        worker.progress.connect(self.on_add_roughness_progress)
        worker.finished.connect(self.on_add_roughness_finished)
        worker.error.connect(self.on_add_roughness_error)
        worker.setParent(self)
        
        # Store worker reference
        if not hasattr(self, 'restore_roughness_workers'):
            self.restore_roughness_workers = {}
        self.restore_roughness_workers[region_id] = worker
        worker.start()
        self._update_run_button_for_seasons_state()

    def on_add_roughness_progress(self, region_id, progress_data):
        """Update SUPER_ROUGHNESS patching progress."""
        stage = progress_data.get("stage")
        self.task_manager.update_task(
            f"roughness:{region_id}",
            stage=(
                "Scanning terrain files"
                if stage == "scanning"
                else progress_data.get("status", "Updating terrain files")
            ),
            progress=(
                None
                if stage == "scanning"
                else float(progress_data.get("pcnt_done", 0) or 0)
            ),
        )
        progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
        if not progress_bar:
            return

        stage = progress_data.get("stage")
        if stage == "scanning":
            # Show indeterminate progress while scanning for .ter files
            progress_bar.setVisible(True)
            progress_bar.setRange(0, 0)  # indeterminate / "busy" animation
            progress_bar.setFormat("Scanning for .ter files...")
            return

        if "pcnt_done" in progress_data:
            # Switch back to determinate mode once patching starts
            progress_bar.setRange(0, 100)
            progress_bar.setValue(progress_data["pcnt_done"])
            files_done = progress_data.get('files_done')
            files_total = progress_data.get('files_total')
            if files_done is not None and files_total:
                progress_bar.setFormat(f"{files_done}/{files_total}")
            else:
                progress_bar.setFormat("%p%")
            # Update button text from "Scanning..." to "Patching..."
            button = self.findChild(QPushButton, f"scenery-options-{region_id}")
            if button and button.text() == "Scanning...":
                button.setText("Patching...")

    def on_add_roughness_finished(self, region_id, success):
        """Handle SUPER_ROUGHNESS patching completion."""
        task_id = f"roughness:{region_id}"
        task = self.task_manager.task(task_id)
        if success:
            self.task_manager.complete_task(task_id, stage="Completed")
        elif task is not None and task.state != TaskState.FAILED:
            self.task_manager.fail_task(
                task_id,
                f"Terrain update failed for {region_id}.",
            )
        button = self.findChild(QPushButton, f"scenery-options-{region_id}")
        if button:
            button.setEnabled(True)
            button.setText("Scenery Options")

        progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
        if progress_bar:
            progress_bar.setVisible(False)

        # Clean up worker references
        if hasattr(self, 'add_roughness_workers') and region_id in self.add_roughness_workers:
            del self.add_roughness_workers[region_id]
        if hasattr(self, 'restore_roughness_workers') and region_id in self.restore_roughness_workers:
            del self.restore_roughness_workers[region_id]

        self._update_run_button_for_seasons_state()
        self.refresh_scenery_list()

        if success:
            log.info(f"SUPER_ROUGHNESS operation completed for {region_id}")
        else:
            log.error(f"SUPER_ROUGHNESS operation failed for {region_id}")

    def on_add_roughness_error(self, region_id, error_msg):
        """Handle SUPER_ROUGHNESS patching error."""
        self.task_manager.fail_task(
            f"roughness:{region_id}",
            error_msg,
        )
        self.show_error.emit(
            f"Failed terrain reflectivity operation on {region_id}:\n"
            f"{error_msg}"
        )
        self.on_add_roughness_finished(region_id, False)

    def on_seasons_options_clicked(self, region_id):
        """Show Seasons Options menu with Repair, Reapply, Restore (legacy - kept for compatibility)"""
        if getattr(self, 'running', False):
            QMessageBox.warning(
                self,
                "Operation Not Allowed While Running",
                "Cannot modify Native Seasons while AutoOrtho is running. Please stop AutoOrtho first."
            )
            return

        # Build a styled, informative menu
        menu = QMenu(self)
        menu.setStyleSheet(
            """
            QMenu {
                background-color: #2A2A2A;
                border: 1px solid #3A3A3A;
                padding: 6px;
            }
            QMenu::item {
                color: #E0E0E0;
                padding: 8px 14px;
                background-color: transparent;
            }
            QMenu::icon {
                padding-left: 6px;
            }
            QMenu::item:selected {
                background-color: #3A3A3A;
                color: #ffffff;
            }
            QMenu::separator {
                height: 1px;
                background: #3A3A3A;
                margin: 6px 8px;
            }
            """
        )

        # Use standard icons for better feedback
        style = self.style()
        icon_repair = style.standardIcon(QStyle.StandardPixmap.SP_DialogResetButton)
        icon_reapply = style.standardIcon(QStyle.StandardPixmap.SP_BrowserReload)
        icon_restore = style.standardIcon(QStyle.StandardPixmap.SP_TrashIcon)

        repair_action = menu.addAction(icon_repair, "Repair: Try to apply seasons to missing/failed tiles")
        reapply_action = menu.addAction(icon_reapply, "Reapply:  Restore then apply seasons again (clean install)")
        menu.addSeparator()
        restore_action = menu.addAction(icon_restore, "Restore Default DSFs: Uninstall seasons and revert to default DSFs")

        # Position menu anchored to the triggering button, falling back to cursor
        btn = self.findChild(QPushButton, f"seasons-options-{region_id}")
        global_pos = QCursor.pos() if btn is None else btn.mapToGlobal(QPoint(0, btn.height()))
        chosen = menu.exec(global_pos)
        if not chosen:
            return

        if chosen == repair_action:
            msg = (
                "Repair will scan the scenery and apply Native Seasons to any DSF tiles that are missing seasons.\n\n"
                "Proceed?"
            )
            reply = QMessageBox.question(
                self,
                "Confirm Repair",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if reply == QMessageBox.StandardButton.Yes:
                # Reuse existing flow to start add seasons
                self._start_add_seasons_job(region_id)
            return

        if chosen == reapply_action:
            msg = (
                "Reapply will first restore all DSFs to defaults (removing seasons), and then re-apply Native Seasons to all tiles (if any are missing/failed).\n\n"
                "This is a full clean and install process. Proceed?"
            )
            reply = QMessageBox.question(
                self,
                "Confirm Reapply",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if reply == QMessageBox.StandardButton.Yes:
                # Flag to auto-run add seasons after restore completes
                self.reapply_after_restore.add(region_id)
                self.on_restore_default_dsfs(region_id)
            return

        if chosen == restore_action:
            msg = (
                "Restore will revert all DSFs to their original state and remove Native Seasons.\n\n"
                "Proceed?"
            )
            reply = QMessageBox.question(
                self,
                "Confirm Restore",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if reply == QMessageBox.StandardButton.Yes:
                self.on_restore_default_dsfs(region_id)
            return

    # -- Scenery streaming ------------------------------------------------

    def _set_runtime_locked(self, locked):
        """Streaming settings and cache changes wait until AutoOrtho and
        X-Plane are stopped."""
        self.scenery_library_page.set_runtime_locked(locked)
        editor = getattr(self, "custom_map_editor", None)
        if editor is not None:
            editor.set_runtime_locked(locked)
        was_locked = getattr(self, "_runtime_locked", False)
        self._runtime_locked = bool(locked)
        if was_locked and not locked:
            # A migration put off while AutoOrtho or X-Plane ran.
            QTimer.singleShot(0, self._migrate_installed_regions)

    def _run_stream_job(self, operation, on_done):
        """Run a streaming setup job off the UI thread."""
        worker = ServiceWorker(lambda cancel_event: operation(), self)
        self._stream_workers.append(worker)

        def finished(result, current=worker):
            if current in self._stream_workers:
                self._stream_workers.remove(current)
            on_done(result)

        worker.completed.connect(finished)
        worker.start()
        return worker

    def _refresh_stream_panel(self):
        scenery_dir = self.cfg.ao_scenery_path
        xplane_dir = str(getattr(self.cfg.paths, "xplane_path", "") or "")

        def show(result):
            panel = self.scenery_library_page.stream_panel
            if isinstance(result, Exception):
                log.warning(f"Could not read streaming state: {result}")
                panel.restore()
                return
            panel.set_state(result)
            self._maybe_explain_scenery()

        def summary():
            # Which X-Plane runs decides the set the panel recommends.
            return dict(tile_stream.stream_summary(scenery_dir),
                        xplane_major=tile_stream.xplane_major_version(xplane_dir))

        self._run_stream_job(summary, show)

    def _maybe_explain_scenery(self):
        """Once, for someone who used AutoOrtho before tile-by-tile scenery
        (regions moved in, or the XP11 set): what changed. The Scenery
        Library's hint card then says what to do. Never blocks: the dialog
        isn't modal."""
        shown = str(getattr(self.cfg.general, "scenery_intro_shown", False))
        if shown.strip().lower() in ("1", "true", "yes", "on"):
            return
        if getattr(self, "_scenery_intro_box", None) is not None:
            return
        if (not getattr(self.cfg.general, "setup_complete", False)
                or getattr(self, "_migration_running", False)
                or region_adopt.needs_migration(self.cfg.ao_scenery_path)):
            return  # the first run, or regions still to move: ask again later
        panel = self.scenery_library_page.stream_panel
        if not panel.enabled:
            return
        hint = panel.current_hint()
        self.cfg.general.scenery_intro_shown = True
        self._persist_configuration()
        if hint is None:
            return  # set up the recommended way already: nothing to explain
        kept = panel.state.get("kept", (0, 0))[1]
        points = []
        if kept:
            points.append(
                f"Regions you installed before are now kept tiles ({kept:,}): "
                "they work offline, show on the map, and are never removed "
                "to make room.")
        points.append(
            "There are two scenery sets. X-Plane 12 is recommended for "
            "X-Plane 12: seasons built in, 3D water and mesh fixes. X-Plane 11 "
            "legacy is the set the old regions came from.")
        points.append(
            "Tiles can download automatically as you fly, usually in a second "
            "or two each, and stay on disk up to a limit you choose. You don't "
            "need whole regions on disk.")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("AutoOrtho Scenery Has Changed")
        box.setText("Scenery now comes tile by tile instead of by region.")
        box.setInformativeText(
            "\n\n".join(f"• {p}" for p in points)
            + "\n\nThe Scenery Library shows what's worth changing for your setup.")
        library = box.addButton("Open Scenery Library", QMessageBox.ButtonRole.AcceptRole)
        guide = box.addButton("Read the Guide", QMessageBox.ButtonRole.HelpRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.setDefaultButton(library)
        box.setWindowModality(Qt.WindowModality.NonModal)

        def clicked(button):
            if button is library:
                self.navigate_to("scenery-library")
            elif button is guide:
                webbrowser.open(CHOOSE_URL)
            self._scenery_intro_box = None

        box.buttonClicked.connect(clicked)
        self._scenery_intro_box = box
        box.show()

    def _dismissed_scenery_hints(self):
        raw = str(getattr(self.cfg.general, "dismissed_scenery_hints", "") or "")
        return {key for key in raw.split(",") if key}

    def _on_scenery_hint_dismissed(self, key):
        keys = self._dismissed_scenery_hints() | {key}
        self.cfg.general.dismissed_scenery_hints = ",".join(sorted(keys))
        self._persist_configuration()

    def _other_set_cells(self):
        """(package folder, {cell: set}) of the kept tiles of another set
        than the one in use."""
        scenery_dir = self.cfg.ao_scenery_path
        for name, marker in tile_stream.stream_packages(scenery_dir).items():
            if marker.get("kind", "ortho") != "ortho":
                continue
            root = os.path.join(scenery_dir, name)
            own = marker.get("source")
            cells = {cell: source for cell, source in
                     tile_stream.read_tile_sources(root).items() if source != own}
            return root, cells
        return "", {}

    def _on_other_set_tiles(self, action):
        """Replace (download the set in use's version) or remove the kept
        tiles of another set, from the Scenery Library's hint."""
        panel = self.scenery_library_page.stream_panel
        state = panel.state
        current = state.get("source")
        others = {k: v for k, v in (state.get("other_sets") or {}).items()
                  if k != current and v and v[0]}
        tiles = sum(v[0] for v in others.values())
        size = sum(v[1] for v in others.values())
        if not tiles:
            return
        label = set_title(current)
        old = " and ".join(set_title(k) for k in sorted(others))
        count = f"{tiles:,} tile{'s' if tiles != 1 else ''}"
        box = QMessageBox(self)
        if action == "replace":
            box.setIcon(QMessageBox.Icon.Question)
            tile_mb = tile_stream.SOURCES.get(current, {}).get("tile_mb")
            estimate = (f" (about {format_bytes(tiles * tile_mb * 1e6)})"
                        if tile_mb else "")
            box.setWindowTitle(f"Replace with {label}")
            box.setText(f"Replace {count} with the {label} version?")
            box.setInformativeText(
                f"Their {old} files ({format_bytes(size)}) are deleted and the "
                f"{label} version of each downloads{estimate} in the background. "
                f"They stay kept for offline flying. Tiles the {label} set "
                "doesn't have stay as they are.")
            ok = box.addButton(f"Replace with {label}", QMessageBox.ButtonRole.AcceptRole)
        else:
            box.setIcon(QMessageBox.Icon.Warning)
            then = (f"The {label} version downloads there as you fly."
                    if state.get("fetch_missing", True) else
                    "X-Plane shows its default scenery there unless you download "
                    "the tiles on the map again.")
            box.setWindowTitle("Remove Kept Tiles")
            box.setText(f"Remove {count} of the {old} set?")
            box.setInformativeText(
                f"Their files ({format_bytes(size)}) are deleted. {then}")
            ok = box.addButton("Remove Tiles", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(ok)
        box.exec()
        if box.clickedButton() is not ok:
            return
        scenery_dir = self.cfg.ao_scenery_path

        def work():
            root, cells = self._other_set_cells()
            if action == "remove":
                cache_inventory.delete_cells(scenery_dir, "", cells, mesh=True,
                                             imagery=False)
                return []
            # Only tiles the set in use has: the others would be lost.
            marker = tile_stream.read_marker(root) or {}
            path = marker.get("index", tile_stream.INDEX_NAME)
            if not os.path.isabs(path):
                path = os.path.join(root, path)
            have = tile_stream.TileIndex.load(path).cells()
            replace = sorted(c for c in cells if c in have)
            cache_inventory.switch_to_current_set(scenery_dir, replace)
            return replace

        def done(result):
            if isinstance(result, Exception):
                self.display_error(f"Could not change the kept tiles:\n{result}")
                panel.restore()
                self._refresh_stream_panel()
                return
            if result:
                self._download_kept(result)
            elif action == "remove":
                self.update_status_bar(f"Removed {count} of the {old} set.")
            self._after_stream_change()
            editor = getattr(self, "custom_map_editor", None)
            if editor is not None and editor.cache_panel is not None:
                editor.cache_panel.refresh()

        panel.set_busy(True, "Replacing kept tiles…" if action == "replace"
                       else "Removing kept tiles…")
        self._run_stream_job(work, done)

    def _after_stream_change(self):
        """New or removed streaming folders become mounts on the next start."""
        # Streaming folders count as scenery: the last readiness result may
        # say none is installed, so check again before the next start.
        self._readiness_signature = None
        try:
            self.cfg.refresh_derived_paths(create_missing=False)
        except Exception as exc:
            log.warning(f"Could not refresh scenery mounts: {exc}")
        # Whether installed regions can move depends on the scenery set.
        self._refresh_region_checks()
        try:
            tile_stream.ensure_all_pack_orders(
                self.cfg.ao_scenery_path, self.cfg.xplane_custom_scenery_path
            )
        except Exception as exc:
            log.warning(f"Could not order streaming packages: {exc}")
        self._refresh_stream_panel()

    def _confirm_stream_delete(self, title, text, accept_label, cancel_label="Cancel"):
        """Ask before a streaming change deletes stored tiles."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setText(title)
        box.setInformativeText(text)
        accept = box.addButton(accept_label, QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton(cancel_label, QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        return box.clickedButton() is accept

    def _apply_stream_change(self, operation, busy_message, done_message,
                             error_message, task_title=None, package="",
                             on_success=None):
        """Run a streaming change in the background and show the outcome.

        ``on_success`` runs after a change that worked (not after a failure).
        """
        panel = self.scenery_library_page.stream_panel
        task_id = "scenery-stream"
        if task_title:
            self.task_manager.create_task(
                task_id, TaskType.SCENERY_INSTALL, task_title,
                package=package, stage=busy_message.rstrip("…"),
            )
        panel.set_busy(True, busy_message)

        def done(result):
            if isinstance(result, Exception):
                if task_title:
                    self.task_manager.fail_task(task_id, str(result))
                self.display_error(f"{error_message}:\n{result}")
                panel.restore()
                self._refresh_stream_panel()
                return
            if task_title:
                self.task_manager.complete_task(task_id)
            self.update_status_bar(
                f"{done_message} It takes effect the next time AutoOrtho starts."
            )
            self._after_stream_change()
            if on_success is not None:
                QTimer.singleShot(0, on_success)

        self._run_stream_job(operation, done)

    @staticmethod
    def _stream_source_label(source):
        return tile_stream.SOURCES.get(source, {}).get("label", source or "")

    def _on_stream_enable(self, source, overlays, limit_gb, on_success=None):
        scenery_dir = self.cfg.ao_scenery_path
        if not scenery_dir:
            self.scenery_library_page.stream_panel.restore()
            self.display_error("Set the scenery folder before turning on streaming.")
            return
        os.makedirs(scenery_dir, exist_ok=True)
        self._apply_stream_change(
            lambda roughness=self.scenery_library_page.stream_panel.roughness,
            fetch=self.scenery_library_page.stream_panel.fetch_missing: (
                tile_stream.enable_streaming(
                    scenery_dir, source, overlays=overlays, disk_limit_gb=limit_gb,
                    roughness=roughness, fetch_missing=fetch,
                )
            ),
            "Downloading the tile index…",
            "Scenery streaming is on.",
            "Could not turn on scenery streaming",
            task_title="Turn on scenery streaming",
            package=self._stream_source_label(source),
            on_success=on_success,
        )

    def _migrate_installed_regions(self):
        """Move regions installed with an earlier version into AutoOrtho
        scenery (region_adopt.migrate): on start, or once AutoOrtho and
        X-Plane have stopped. Regions that can't move stay listed."""
        scenery_dir = self.cfg.ao_scenery_path
        if (getattr(self, "_migration_running", False)
                or getattr(self, "_runtime_locked", False)
                or not scenery_dir
                or not region_adopt.needs_migration(scenery_dir)):
            return
        if getattr(self, "_migration_failed", None) == scenery_dir:
            return  # tried this session; the next start tries again
        self._migration_running = True
        custom = self.cfg.xplane_custom_scenery_path
        task_id = "scenery-migrate"
        self.task_manager.create_task(
            task_id, TaskType.SCENERY_INSTALL,
            "Move installed regions into AutoOrtho scenery",
            stage="Setting up")

        def progress(region, done, total):
            self._adopt_progress.emit(str(region), int(done), int(total))

        def done(result):
            self._migration_running = False
            if isinstance(result, Exception):
                self._migration_failed = scenery_dir
                self.task_manager.fail_task(task_id, str(result))
                log.warning(f"Could not move the installed regions: {result}")
                self.set_notice(Notice(
                    "region_migration", "warning",
                    "Your installed regions couldn't be moved into AutoOrtho "
                    f"scenery yet ({result}). They still work; AutoOrtho tries "
                    "again on the next start.",
                    (("library", "Scenery Library"),)))
                return
            if result.errors:
                self.task_manager.fail_task(task_id, "; ".join(result.errors))
            else:
                self.task_manager.complete_task(
                    task_id, stage=str(result).capitalize())
            if result.regions:
                kept = (f" {len(result.kept)} couldn't move and stay installed."
                        if result.kept else "")
                fetch = (" Only tiles you download on the map are used, as "
                         "before; pick Automatically as you fly in the Scenery "
                         "Library to fly anywhere."
                         if result.created else "")
                self.set_notice(Notice(
                    "region_migration", "info",
                    f"Your installed regions ({', '.join(result.regions)}; "
                    f"{result.tiles:,} tiles) are now AutoOrtho scenery: manage "
                    f"them on the map like downloaded tiles.{kept}{fetch}",
                    (("map", "Open the map"), ("library", "Scenery Library"))))
            self._after_stream_change()
            self.refresh_scenery_list()
            editor = getattr(self, "custom_map_editor", None)
            if editor is not None and editor.cache_panel is not None:
                editor.cache_panel.refresh()

        self._run_stream_job(
            lambda: region_adopt.migrate(scenery_dir, custom, progress=progress),
            done)

    def _refresh_region_checks(self):
        """Check in the background which installed regions can move into the
        AutoOrtho scenery (lists and stats their files, ~10 s cold)."""
        page = self.scenery_library_page
        if self._region_check_running:
            self._region_check_again = True
            return
        scenery_dir = self.cfg.ao_scenery_path
        if not scenery_dir or not region_adopt.installed_regions(scenery_dir):
            page.set_adopt_checks([])
            return
        self._region_check_running = True
        page.set_adopt_checks(None)

        custom = self.cfg.xplane_custom_scenery_path

        def checks():
            try:
                return region_adopt.check_regions(scenery_dir, custom)
            except ValueError:  # no scenery set chosen
                return [region_adopt.RegionCheck(
                    name=name, region_id=name[len(region_adopt.REGION_PREFIX):],
                    reason="Choose a scenery set above to move it.")
                    for name in region_adopt.installed_regions(scenery_dir)]

        def show(result):
            self._region_check_running = False
            if isinstance(result, Exception):
                log.warning(f"Could not check the installed regions: {result}")
                result = []
            page.set_adopt_checks(result)
            if self._region_check_again:
                self._region_check_again = False
                self._refresh_region_checks()

        self._run_stream_job(checks, show)

    def _on_adopt_regions(self):
        page = self.scenery_library_page
        movable = page.movable_regions
        if not movable:
            return
        tiles = sum(len(c.tiles) for c in movable)
        size = sum(c.size for c in movable)
        names = ", ".join(sorted(c.region_id for c in movable))
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Move Installed Regions")
        box.setText(f"Move {len(movable)} installed region"
                    f"{'s' if len(movable) != 1 else ''} into AutoOrtho scenery?")
        box.setInformativeText(
            f"{names}: {tiles:,} tiles, {format_bytes(size)}. The files are moved, "
            "not downloaded again, and the tiles show on the map as downloaded. "
            "Their Seasons and terrain reflectivity patches are kept. The "
            "region folders are removed afterwards.")
        move = box.addButton("Move", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if box.clickedButton() is not move:
            return
        scenery_dir = self.cfg.ao_scenery_path
        custom = self.cfg.xplane_custom_scenery_path
        folders = [c.name for c in movable]
        task_id = "scenery-adopt"
        self.task_manager.create_task(
            task_id, TaskType.SCENERY_INSTALL, "Move installed regions",
            package=names, stage="Moving files")
        page.adopt_button.setEnabled(False)

        def progress(region, done, total):
            self._adopt_progress.emit(str(region), int(done), int(total))

        def done(result):
            if isinstance(result, Exception):
                self.task_manager.fail_task(task_id, str(result))
                self.display_error(f"Could not move the installed regions:\n{result}")
            elif result.errors:
                self.task_manager.fail_task(task_id, "; ".join(result.errors))
            else:
                self.task_manager.complete_task(task_id, stage=str(result).capitalize())
            if not isinstance(result, Exception):
                self.update_status_bar(f"Installed regions: {result}.")
            self._after_stream_change()
            self.refresh_scenery_list()
            self._refresh_region_checks()
            editor = getattr(self, "custom_map_editor", None)
            if editor is not None and editor.cache_panel is not None:
                editor.cache_panel.refresh()

        self._run_stream_job(
            lambda: region_adopt.adopt_regions(
                scenery_dir, folders, custom_scenery_dir=custom, progress=progress),
            done)

    def _on_adopt_progress(self, region, done, total):
        for task_id in ("scenery-adopt", "scenery-migrate"):
            task = self.task_manager.task(task_id)
            if task is not None and not task.state.terminal:
                self.task_manager.update_task(
                    task_id, progress=100.0 * done / max(1, total),
                    stage=f"Moving {region}: {done:,} of {total:,} files")

    def _streamed_bytes(self):
        state = self.scenery_library_page.stream_panel.state
        return state.get("ortho", (0, 0))[0] + state.get("overlay", (0, 0))[0]

    def _on_stream_disable(self):
        panel = self.scenery_library_page.stream_panel
        stored = self._streamed_bytes()
        if stored and not self._confirm_stream_delete(
            "Turn off scenery streaming?",
            f"The tiles streamed so far ({format_bytes(stored)}) will be deleted. "
            "Regions you have installed aren't affected.",
            "Turn off and delete tiles",
            "Keep streaming",
        ):
            panel.restore()
            return
        scenery_dir = self.cfg.ao_scenery_path
        self._apply_stream_change(
            lambda: tile_stream.disable_streaming(scenery_dir),
            "Removing streamed tiles…",
            "Scenery streaming is off.",
            "Could not turn off scenery streaming",
        )

    def _on_stream_overlays(self, enabled):
        panel = self.scenery_library_page.stream_panel
        stored = panel.state.get("overlay", (0, 0))[0]
        if not enabled and stored and not self._confirm_stream_delete(
            "Stop streaming overlays?",
            f"The overlay tiles streamed so far ({format_bytes(stored)}) will be "
            "deleted. Roads, forests and buildings then come only from your "
            "other scenery, such as simHeaven X-World.",
            "Remove overlays",
        ):
            panel.restore()
            return
        scenery_dir = self.cfg.ao_scenery_path
        self._apply_stream_change(
            lambda: tile_stream.set_stream_overlays(scenery_dir, enabled),
            "Downloading the overlay index…" if enabled else "Removing overlay tiles…",
            "Streamed overlays are on." if enabled else "Streamed overlays are off.",
            "Could not change streamed overlays",
        )

    def _kept_tiles(self):
        """Tiles downloaded on the map (pinned) in the ortho package."""
        scenery_dir = self.cfg.ao_scenery_path
        for name, marker in tile_stream.stream_packages(scenery_dir).items():
            if marker.get("kind", "ortho") == "ortho":
                return tile_stream.read_pins(os.path.join(scenery_dir, name))
        return set()

    def _ask_switch(self, label, old_label, kept, stored, source):
        """Ask how to switch sets: "keep" (kept tiles move along as they
        are), "replace" (they download again from the new set), or None."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(f"Switch to {label}")
        box.setText(f"Switch to {label}?")
        tile_mb = tile_stream.SOURCES.get(source, {}).get("tile_mb")
        size = (f" (about {format_bytes(len(kept) * tile_mb * 1e6)})"
                if tile_mb else "")
        if kept:
            box.setInformativeText(
                f"You have {len(kept):,} tiles downloaded on the map from "
                f"{old_label} (regions you installed earlier included).\n\n"
                f"Keep them: they move to {label} and look as they do now.\n"
                f"Replace them: {label}'s version of each downloads again"
                f"{size}, in the background, and the old files are deleted. "
                f"Tiles {label} doesn't have are kept as they are.\n\n"
                f"Tiles downloaded while flying are deleted either way.")
            keep = box.addButton("Keep My Tiles", QMessageBox.ButtonRole.AcceptRole)
            replace = box.addButton(f"Replace with {label}",
                                    QMessageBox.ButtonRole.DestructiveRole)
        else:
            box.setInformativeText(
                f"The tiles {old_label} downloaded while flying "
                f"({format_bytes(stored)}) are deleted once {label} is ready.")
            keep = box.addButton("Switch", QMessageBox.ButtonRole.AcceptRole)
            replace = None
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(keep)
        box.exec()
        clicked = box.clickedButton()
        if clicked is cancel or clicked is None:
            return None
        return "replace" if clicked is replace else "keep"

    def _on_stream_source(self, source):
        panel = self.scenery_library_page.stream_panel
        label = self._stream_source_label(source)
        old_label = self._stream_source_label(panel.state.get("source"))
        stored = self._streamed_bytes()
        kept = self._kept_tiles()
        choice = "keep"
        if kept or stored:
            choice = self._ask_switch(label, old_label, kept, stored, source)
            if choice is None:
                panel.restore()
                return
        replace = choice == "replace"
        scenery_dir = self.cfg.ao_scenery_path
        self._apply_stream_change(
            lambda: tile_stream.change_stream_source(
                scenery_dir, source, replace_kept=replace),
            "Downloading the tile index…",
            f"Now streaming {label}.",
            "Could not switch the streamed scenery set",
            task_title="Switch streamed scenery set",
            package=label,
            on_success=(lambda cells=sorted(kept): self._download_kept(cells))
            if replace and kept else None,
        )

    def _download_kept(self, cells):
        """Download kept tiles from the scenery set now in use (after
        switching with Replace); tiles already stored are skipped."""
        editor = getattr(self, "custom_map_editor", None)
        panel = editor.cache_panel if editor is not None else None
        if panel is None or not cells:
            return
        ao_dir, _cache, custom = panel.paths()
        panel._start_keep(ao_dir, custom, list(cells), 0, None)
        self.update_status_bar(
            f"Downloading {len(cells):,} tiles from the new scenery set (see "
            "Activity). Until a tile is done, X-Plane shows its default scenery "
            "there if downloading while flying is off.")

    def _on_stream_roughness(self, roughness):
        try:
            tile_stream.set_stream_roughness(self.cfg.ao_scenery_path, roughness)
        except Exception as exc:
            self.display_error(f"Could not change the terrain reflectivity:\n{exc}")
        else:
            self.update_status_bar(
                "Terrain reflectivity of streamed tiles changed. It takes effect "
                "the next time AutoOrtho starts."
            )
        self._refresh_stream_panel()

    def _on_stream_fetch_missing(self, enabled):
        try:
            tile_stream.set_fetch_missing(self.cfg.ao_scenery_path, enabled)
        except Exception as exc:
            self.display_error(f"Could not change downloading while flying:\n{exc}")
        else:
            self.update_status_bar(
                ("Tiles download as X-Plane needs them." if enabled else
                 "Only tiles you download on the map are used.")
                + " It takes effect the next time AutoOrtho starts."
            )
        self._refresh_stream_panel()

    def _on_stream_seasons(self, enabled):
        scenery_dir = self.cfg.ao_scenery_path
        try:
            name = tile_stream.set_stream_seasons(scenery_dir, enabled)
        except Exception as exc:
            self.display_error(f"Could not change seasons for downloaded tiles:\n{exc}")
            self._refresh_stream_panel()
            return
        self._refresh_stream_panel()
        if not enabled:
            self.update_status_bar(
                "Tiles you download from now on keep the XP11 set's look.")
            return
        root = os.path.join(scenery_dir, name)
        pending = stream_seasons.pending_tiles(root)
        if not pending:
            self.update_status_bar("Tiles you download on the map get seasons.")
            return
        reply = QMessageBox.question(
            self, "Add Seasons",
            f"Add seasons to the {len(pending):,} tiles you have already "
            f"downloaded? It takes a few seconds per tile and runs in the "
            f"background.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._patch_stream_seasons(root, pending)

    def _patch_stream_seasons(self, root, cells):
        import threading
        cancel = threading.Event()
        task_id = "scenery-stream-seasons"
        self.task_manager.create_task(
            task_id, TaskType.SEASONS, "Add seasons to downloaded tiles",
            package=f"{len(cells):,} tiles", stage="Patching DSFs",
            cancellable=True, cancel_callback=cancel.set)
        workers = int(getattr(self.cfg.seasons, "seasons_convert_workers", 2) or 2)

        def progress(done, total):
            self._seasons_progress.emit(int(done), int(total))

        def done(result):
            if isinstance(result, Exception):
                self.task_manager.fail_task(task_id, str(result))
                return
            patched, failed = result
            if cancel.is_set():
                self.task_manager.mark_cancelled(task_id)
            elif failed:
                self.task_manager.fail_task(
                    task_id, f"{failed} of {len(cells)} tiles could not be patched.")
            else:
                self.task_manager.complete_task(
                    task_id, stage=f"Added seasons to {patched:,} tiles")

        self._run_stream_job(
            lambda: stream_seasons.patch_tiles(
                root, cells, workers=workers, progress=progress,
                cancelled=cancel.is_set),
            done)

    def _on_seasons_progress(self, done, total):
        self.task_manager.update_task(
            "scenery-stream-seasons", progress=100.0 * done / max(1, total),
            stage=f"{done:,} of {total:,} tiles")

    def _imagery_options(self):
        """Provider choice for downloading imagery ahead (as getortho)."""
        override = str(getattr(self.cfg.autoortho, "maptype_override", "") or "")
        custom_map = None
        if override == "Custom Map":
            try:
                custom_map = get_custom_map_config()
            except Exception as exc:
                log.warning(f"Could not read the custom map: {exc}")
        return {"override": override, "custom_map": custom_map}

    def _open_scenery_map(self):
        """Show the map's Scenery & Cache view to download tiles."""
        self.navigate_to("flight-plan-map")
        editor = getattr(self, "custom_map_editor", None)
        if editor is not None:
            editor.set_view(CACHE_VIEW)

    def _on_stream_limit(self, limit_gb):
        try:
            tile_stream.update_stream_settings(self.cfg.ao_scenery_path, limit_gb)
        except Exception as exc:
            self.display_error(f"Could not change the streaming disk limit:\n{exc}")
        self._refresh_stream_panel()

    def on_delete_scenery(self, region_id):
        """Handle scenery deletion"""
        region = self.dl.regions.get(region_id)
        local_release = region.local_rel if region is not None else None
        install_path = (
            getattr(local_release, "subfolder_dir", None)
            or os.path.join(self.cfg.paths.scenery_path, "z_autoortho")
        )
        reply = QMessageBox.question(
            self,
            "Uninstall Scenery?",
            f"Uninstall {region_id}?\n\n"
            f"Files will be removed from:\n{install_path}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self.task_manager.create_task(
            f"scenery-uninstall:{region_id}",
            TaskType.SCENERY_UNINSTALL,
            "Uninstall scenery",
            package=region_id,
            stage="Removing files",
            retry_callback=lambda rid=region_id: self.on_delete_scenery(rid),
        )

        button = self.findChild(QPushButton, f"uninstall-{region_id}")
        if button:
            button.setEnabled(False)
            button.setText("Uninstalling...")
            self.update_status_bar(f"Uninstalling {region_id}...")

        # Create worker thread
        worker = SceneryUninstallWorker(self.dl, region_id)
        worker.finished.connect(self.on_uninstall_finished)
        worker.error.connect(self.on_uninstall_error)
        # Keep a strong reference so the thread isn't GC'd while running
        worker.setParent(self)
        self.uninstall_workers[region_id] = worker
        worker.start()

    def validate_max_zoom_near_airports(self):
        """Validate max zoom near airports value"""
        if self.max_zoom_near_airports_slider.value() < self.max_zoom_slider.value():
            QMessageBox.warning(
                self,
                "Invalid Zoom Settings",
                "Maximum zoom level to near airports must be greater or equal to maximum zoom level."
            )
            self.max_zoom_near_airports_slider.blockSignals(True)
            self.max_zoom_near_airports_slider.setValue(self.max_zoom_slider.value())
            self.max_zoom_near_airports_slider.blockSignals(False)
            self.max_zoom_near_airports_label.setText(f"{self.max_zoom_slider.value()}")

    def validate_min_and_max_zoom(
        self, instigator: str
    ):
        """Validate min and max zoom values"""
        if self.min_zoom_slider.value() >= self.max_zoom_slider.value():
            QMessageBox.warning(
                self,
                "Invalid Zoom Settings",
                "Minimum zoom level must be less than maximum zoom level."
            )
            if instigator == "min":
                current_value = int(self.min_zoom_label.text())
                self.min_zoom_slider.blockSignals(True)
                self.min_zoom_slider.setValue(current_value)
                self.min_zoom_slider.blockSignals(False)
            elif instigator == "max":
                current_value = int(self.max_zoom_label.text())
                self.max_zoom_slider.blockSignals(True)
                self.max_zoom_slider.setValue(current_value)
                self.max_zoom_slider.blockSignals(False)
            else:
                raise ValueError(f"Invalid instigator: {instigator}")
        else:
            if instigator == "min":
                self.min_zoom_label.setText(f"{self.min_zoom_slider.value()}")
            elif instigator == "max":
                self.max_zoom_label.setText(f"{self.max_zoom_slider.value()}")
                if self.max_zoom_near_airports_slider.value() < self.max_zoom_slider.value():
                    self.max_zoom_near_airports_slider.blockSignals(True)
                    self.max_zoom_near_airports_slider.setValue(self.max_zoom_slider.value())
                    self.max_zoom_near_airports_slider.blockSignals(False)
                    self.max_zoom_near_airports_label.setText(f"{self.max_zoom_slider.value()}")
            else:
                raise ValueError(f"Invalid instigator: {instigator}")

    def _update_prefetch_controls(self):
        """Update enabled state of prefetch controls based on enable checkbox."""
        enabled = self.prefetch_enabled_check.isChecked()
        self.prefetch_quality_mode_combo.setEnabled(enabled)
        self._update_quality_controls()
        
        # Existing controls
        self.prefetch_lookahead_slider.setEnabled(enabled)
        self.prefetch_lookahead_label.setEnabled(enabled)
        self.prefetch_lookahead_value.setEnabled(enabled)
        
        # New prefetch controls
        self.prefetch_interval_slider.setEnabled(enabled)
        self.prefetch_interval_label.setEnabled(enabled)
        self.prefetch_interval_value.setEnabled(enabled)
        
        self.prefetch_max_chunks_slider.setEnabled(enabled)
        self.prefetch_max_chunks_label.setEnabled(enabled)
        self.prefetch_max_chunks_value.setEnabled(enabled)
        self.prefetch_admission_burst_spinbox.setEnabled(enabled)
        self.prefetch_admission_burst_label.setEnabled(enabled)
        
        # Prefetch radius (unified setting for both methods)
        self.prefetch_radius_slider.setEnabled(enabled)
        self.prefetch_radius_label.setEnabled(enabled)
        self.prefetch_radius_value.setEnabled(enabled)
        
        # Predictive DDS controls depend on prefetch being enabled
        if not enabled and self.predictive_dds_enabled_check.isChecked():
            self.predictive_dds_enabled_check.setChecked(False)
        self.predictive_dds_enabled_check.setEnabled(enabled)
        self._update_predictive_dds_controls()

    def _update_wait_policy_text(self, *_args):
        """The sentence under "When scenery is not ready", and which waits
        apply under the chosen policy."""
        combo = getattr(self, "texture_wait_policy_combo", None)
        if combo is None:
            return
        policy = wait_policy.normalize(combo.currentData())
        text = wait_policy.DESCRIPTIONS[policy]
        keys = ["band_max_wait_seconds", "far_wait_seconds"]
        if policy == wait_policy.QUALITY:
            keys.append("prefetch_quality_mode")
        hand = [
            key for key in keys
            if wait_policy.hand_set(
                "autoortho" if key == "prefetch_quality_mode" else "streaming", key
            )
        ] if policy != wait_policy.BALANCED else []
        if hand:
            text += (
                " Set by hand, so kept as they are: "
                + ", ".join(hand) + "."
            )
        for label in (
            getattr(self, "texture_wait_policy_label", None),
            getattr(getattr(self, "essentials_page", None), "wait_policy_label", None),
        ):
            if label is not None:
                label.setText(text)
        # The in-flight wait slider only applies under Balanced (or when it
        # was set by hand).
        slider = getattr(self, "band_wait_slider", None)
        if slider is not None:
            slider.setEnabled(
                policy == wait_policy.BALANCED or "band_max_wait_seconds" in hand
            )

    def _update_quality_controls(self, *_args):
        enabled = self.prefetch_enabled_check.isChecked()
        mode = self.prefetch_quality_mode_combo.currentData()
        prefer = enabled and mode == "prefer_target"
        strict = enabled and mode == "strict_target"
        self.prefetch_quality_grace_spinbox.setEnabled(prefer)
        self.prefetch_quality_grace_label.setEnabled(prefer)
        self.strict_target_deadline_spinbox.setEnabled(strict)
        self.strict_target_deadline_label.setEnabled(strict)

    def _update_provider_status(self, *_args):
        adaptive = self.provider_adaptive_check.isChecked()
        controller = (
            "windowed v2"
            if self.provider_controller_v2_check.isChecked()
            else "legacy/conservative"
        )
        configured = self.provider_inflight_spinbox.value()
        connections = self.provider_connections_spinbox.value()
        initial = self.provider_initial_concurrency_spinbox.value()
        effective = min(
            configured,
            connections,
            initial if initial > 0 else connections,
        )
        warnings = []
        if adaptive and effective < max(1, connections // 2):
            warnings.append(
                "Warning: effective provider limit is below half the "
                "configured connection pool."
            )
        if int(
            getattr(
                self.cfg.autoortho,
                "partial_cache_promote_startup_max_tiles",
                0,
            )
        ) > 0:
            warnings.append(
                "Warning: startup MM0 promotion is enabled before flight gating."
            )
        status = (
            f"Adaptive status: {'enabled' if adaptive else 'disabled'} "
            f"({controller}); effective startup limit: {effective} / "
            f"{configured} requests."
        )
        if warnings:
            status += "\n" + "\n".join(warnings)
        self.provider_status_label.setText(status)

    def _update_prefetch_diagnostics(self, *_args):
        unsafe = (
            self.prefetch_lookahead_slider.value() == 61
            and self.prefetch_max_chunks_slider.value() >= 256
            and self.prefetch_radius_slider.value() >= 50
        )
        self.prefetch_defaults_warning.setText(
            "This legacy combination uses unlimited lookahead, at least 256 "
            "chunks per cycle, and a radius of 50 nm or more. It can cause "
            "candidate churn and sustained memory/network pressure."
            if unsafe
            else ""
        )
        self.prefetch_defaults_warning.setVisible(unsafe)
        self.apply_prefetch_defaults_button.setVisible(unsafe)

    def _apply_recommended_prefetch_defaults(self):
        self.prefetch_lookahead_slider.setValue(10)
        self.prefetch_max_chunks_slider.setValue(64)
        self.prefetch_admission_burst_spinbox.setValue(64)
        self.prefetch_radius_slider.setValue(30)
        self.background_workers_slider.setValue(2)
        self.live_concurrency_slider.setValue(8)
        self.prefetch_quality_mode_combo.setCurrentIndex(
            max(
                0,
                self.prefetch_quality_mode_combo.findData("prefer_target"),
            )
        )
        self.prefetch_quality_grace_spinbox.setValue(5.0)
        self.strict_target_deadline_spinbox.setValue(120.0)
        self.persist_partial_dds_cache_check.setChecked(True)
        self.provider_connections_spinbox.setValue(160)
        self.provider_inflight_spinbox.setValue(320)
        self.provider_initial_concurrency_spinbox.setValue(128)
        self.provider_controller_v2_check.setChecked(False)
        self._update_prefetch_diagnostics()
    
    def _update_predictive_dds_controls(self):
        """Update enabled state of predictive DDS controls."""
        # Predictive DDS requires prefetch to be enabled
        prefetch_enabled = self.prefetch_enabled_check.isChecked()
        predictive_enabled = self.predictive_dds_enabled_check.isChecked()
        
        enabled = prefetch_enabled and predictive_enabled
        
        self.predictive_interval_slider.setEnabled(enabled)
        self.predictive_interval_label.setEnabled(enabled)
        self.predictive_interval_value.setEnabled(enabled)
        
        self.predictive_use_fallbacks_check.setEnabled(enabled)
        if hasattr(self, "build_ahead_levels_check"):
            self.build_ahead_levels_check.setEnabled(enabled)

    def _update_buffer_pool_label(self):
        """Update buffer pool label with current memory estimate based on zoom settings."""
        if not hasattr(self, 'buffer_pool_slider') or not hasattr(self, 'buffer_pool_value_label'):
            return
        
        pool_count = self.buffer_pool_slider.value()
        pool_max = self.buffer_pool_slider.maximum()
        
        # Calculate buffer size based on current UI settings
        try:
            # Check current slider/combo values (not config, since user may have changed them)
            max_zoom = self.max_zoom_slider.value() if hasattr(self, 'max_zoom_slider') else 16
            max_zoom_airports = self.max_zoom_near_airports_slider.value() if hasattr(self, 'max_zoom_near_airports_slider') else 18
            using_custom = self.using_custom_tiles_check.isChecked() if hasattr(self, 'using_custom_tiles_check') else False
            is_dynamic = hasattr(self, 'max_zoom_mode_combo') and self.max_zoom_mode_combo.currentText() == "Dynamic"
            
            # For dynamic mode, check the manager's steps for max zoom
            max_step_zoom = 16
            max_step_zoom_airports = 18
            if is_dynamic and hasattr(self, '_dynamic_zoom_manager'):
                for step in self._dynamic_zoom_manager.get_steps():
                    max_step_zoom = max(max_step_zoom, step.zoom_level)
                    max_step_zoom_airports = max(max_step_zoom_airports, step.zoom_level_airports)
            
            # Determine if 8K needed
            if using_custom:
                buffer_mb = 43
            elif is_dynamic:
                needs_8k = (max_step_zoom > 16) or (max_step_zoom_airports > 18)
                buffer_mb = 43 if needs_8k else 11
            else:
                needs_8k = (max_zoom > 16) or (max_zoom_airports > 18)
                buffer_mb = 43 if needs_8k else 11
        except Exception:
            buffer_mb = 11  # Default to 4K estimate on error
        
        # Show buffer count, memory, and whether at optimal (max)
        total_mb = pool_count * buffer_mb
        if pool_count == pool_max:
            self.buffer_pool_value_label.setText(f"{pool_count}/{pool_max} (~{total_mb}MB) optimal")
        else:
            self.buffer_pool_value_label.setText(f"{pool_count}/{pool_max} (~{total_mb}MB)")

    def _update_builder_concurrency_labels(self):
        """Update tile build workers label, RAM estimate, and buffer pool cap."""
        # Get values from sliders (with defaults if not yet created)
        prefetch = 2
        tile_workers = 8
        
        if hasattr(self, 'background_workers_slider'):
            prefetch = self.background_workers_slider.value()
            if hasattr(self, 'prefetch_workers_value'):
                self.prefetch_workers_value.setText(str(prefetch))
        
        if hasattr(self, 'live_concurrency_slider'):
            tile_workers = self.live_concurrency_slider.value()
            if hasattr(self, 'live_concurrency_value'):
                self.live_concurrency_value.setText(str(tile_workers))
        
        total_builders = prefetch + tile_workers
        
        # ═══════════════════════════════════════════════════════════════════════
        # DYNAMIC BUFFER POOL CAP
        # ═══════════════════════════════════════════════════════════════════════
        # Maximum concurrent DDS builds = prefetch + live workers.
        # More buffers than this would never be used simultaneously (waste RAM).
        # Update the slider's maximum and clamp current value if needed.
        # ═══════════════════════════════════════════════════════════════════════
        if hasattr(self, 'buffer_pool_slider'):
            current_value = self.buffer_pool_slider.value()
            new_max = total_builders
            
            # Update the slider range
            self.buffer_pool_slider.setRange(2, new_max)
            self.buffer_pool_slider.setToolTip(f"Number of pre-allocated DDS buffers (2-{new_max})")
            
            # Clamp current value if it exceeds new maximum
            if current_value > new_max:
                self.buffer_pool_slider.setValue(new_max)
            
            # Update the label to reflect any changes
            self._update_buffer_pool_label()
        
        # Calculate decoder pool size: total_builders × CPU threads
        import os
        cpu_threads = os.cpu_count() or 1
        decoder_pool_size = total_builders * cpu_threads
        
        # Minimum of 1 (no upper limit)
        decoder_pool_size = max(1, decoder_pool_size)
        
        # Memory estimates:
        # - Decoder pool (peak): ~350KB per decoder during active decode
        # - Builder pool: ~10-40MB per builder (tile memory)
        decoder_memory_mb = (decoder_pool_size * 350) / 1024  # 350KB per active decoder
        builder_memory_mb = total_builders * 15  # ~15MB average per builder
        total_memory_mb = decoder_memory_mb + builder_memory_mb
        
        if hasattr(self, 'builder_ram_label'):
            self.builder_ram_label.setText(
                f"Builders: {tile_workers} + {prefetch} prefetch = {total_builders} total, "
                f"{decoder_pool_size} decoders (~{total_memory_mb:.0f}MB peak)"
            )

    def _update_pipeline_controls(self):
        """Update enabled state of pipeline controls based on pipeline mode."""
        mode = self.pipeline_mode_combo.currentText().lower()
        
        # Buffer pool is only relevant for native/hybrid modes
        buffer_pool_enabled = mode in ('auto', 'native', 'hybrid')
        
        self.buffer_pool_slider.setEnabled(buffer_pool_enabled)
        self.buffer_pool_label.setEnabled(buffer_pool_enabled)
        self.buffer_pool_value_label.setEnabled(buffer_pool_enabled)
        
        # Update styling for disabled state
        disabled_style = "color: #666;"
        enabled_style = ""
        
        self.buffer_pool_label.setStyleSheet(enabled_style if buffer_pool_enabled else disabled_style)
        self.buffer_pool_value_label.setStyleSheet(enabled_style if buffer_pool_enabled else disabled_style)
        
        # Update tooltip to explain why disabled
        if not buffer_pool_enabled:
            self.buffer_pool_label.setToolTip(
                "Buffer pool is only used in Native and Hybrid modes.\n"
                "Select a different pipeline mode to configure this setting."
            )

    def _init_dynamic_zoom_manager(self):
        """Initialize the dynamic zoom manager from config."""
        self._dynamic_zoom_manager = DynamicZoomManager()
        existing_steps = getattr(self.cfg.autoortho, 'dynamic_zoom_steps', [])
        
        if existing_steps and existing_steps != [] and existing_steps != "[]":
            self._dynamic_zoom_manager.load_from_config(existing_steps)
        else:
            # Initialize with current fixed max zoom values as base step
            max_zoom = int(self.cfg.autoortho.max_zoom)
            max_zoom_airports = int(self.cfg.autoortho.max_zoom_near_airports)
            self._dynamic_zoom_manager.set_base_zoom(max_zoom, max_zoom_airports)
        
        self._update_dynamic_summary()

    def _on_zoom_mode_changed(self, mode: str):
        """Handle zoom mode toggle between Fixed and Dynamic."""
        is_dynamic = mode == "Dynamic"
        
        # If switching to dynamic for first time and no steps configured
        if is_dynamic and self._dynamic_zoom_manager.is_empty():
            # Initialize with current fixed max zoom values
            max_zoom = int(self.cfg.autoortho.max_zoom)
            max_zoom_airports = int(self.cfg.autoortho.max_zoom_near_airports)
            self._dynamic_zoom_manager.set_base_zoom(max_zoom, max_zoom_airports)
            self._update_dynamic_summary()
        
        self._update_zoom_mode_visibility()
        self._update_buffer_pool_label()
        self._schedule_target_cost()

    def _update_zoom_mode_visibility(self):
        """Show/hide zoom controls based on selected mode."""
        is_dynamic = self.max_zoom_mode_combo.currentText() == "Dynamic"
        self.fixed_zoom_widget.setVisible(not is_dynamic)
        self.dynamic_zoom_widget.setVisible(is_dynamic)
        if hasattr(self, "dynamic_zoom_settings_group"):
            self.dynamic_zoom_settings_group.setVisible(is_dynamic)
        # Also hide/show the airport zoom slider (only visible in fixed mode AND not using custom tiles)
        if hasattr(self, 'max_zoom_near_airports_widget'):
            using_custom_tiles = self.cfg.autoortho.using_custom_tiles
            self.max_zoom_near_airports_widget.setVisible(not is_dynamic and not using_custom_tiles)

    def _open_quality_steps_dialog(self):
        """Open the quality steps configuration dialog."""
        dialog = QualityStepsDialog(
            self, 
            manager=self._dynamic_zoom_manager,
            current_max_zoom=int(self.cfg.autoortho.max_zoom)
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._dynamic_zoom_manager = dialog.get_manager()
            if self.phase3_active:
                self.dynamic_zoom_editor.set_manager(
                    self._dynamic_zoom_manager
                )
            self._update_dynamic_summary()
            self._update_buffer_pool_label()
            self._schedule_target_cost()
            self._on_settings_control_changed()

    def _update_dynamic_summary(self):
        """Update the summary label for dynamic zoom steps."""
        self._refresh_essentials_profile()
        if not hasattr(self, '_dynamic_zoom_manager') or not hasattr(self, 'dynamic_zoom_summary'):
            return
        
        steps = self._dynamic_zoom_manager.get_steps()
        if not steps:
            self.dynamic_zoom_summary.setText("No steps configured")
        else:
            # Show steps sorted by altitude (ascending for display)
            # Format: ZL{normal}/ZL{airports}@{altitude}ft
            sorted_steps = sorted(steps, key=lambda s: s.altitude_ft)
            text = ", ".join(
                f"ZL{s.zoom_level}/ZL{s.zoom_level_airports}@{s.altitude_ft:+}ft" 
                for s in sorted_steps[:3]
            )
            if len(sorted_steps) > 3:
                text += f" (+{len(sorted_steps)-3} more)"
            # The fixed-mode airport slider is hidden in dynamic mode; say so,
            # because each step's airport zoom silently replaces it.
            text += (
                "\nAirport zoom comes from each step's second value; the fixed-mode "
                "'Max zoom near airports' setting is not used in dynamic mode."
            )
            self.dynamic_zoom_summary.setText(text)

    def _update_cached_texture_controls(self, *_):
        """Native opens need native reads: grey the option out without them."""
        if hasattr(self, "native_open_check"):
            self.native_open_check.setEnabled(
                self.native_direct_reads_check.isChecked()
            )

    def _update_fallback_extends_control(self):
        """Update enabled state of fallback_extends_budget and timeout based on fallback level.
        
        The 'allow fallbacks to extend budget' option is only relevant when
        fallback_level is 'Full' (index 2), since that's the only level that
        does network fallbacks.
        
        The fallback timeout slider is only relevant when extends_budget is enabled.
        """
        is_full_fallback = self.fallback_level_combo.currentIndex() == 2
        extends_budget = self.fallback_extends_budget_check.isChecked()
        
        # Enable extends_budget checkbox only for Full fallback
        self.fallback_extends_budget_check.setEnabled(is_full_fallback)
        
        # Enable timeout slider only when Full fallback AND extends_budget is checked
        timeout_enabled = is_full_fallback and extends_budget
        self.fallback_timeout_slider.setEnabled(timeout_enabled)
        self.fallback_timeout_label.setEnabled(timeout_enabled)
        self.fallback_timeout_value_label.setEnabled(timeout_enabled)
        
        # Style for enabled/disabled labels
        enabled_style = ""
        disabled_style = "color: #666666;"
        self.fallback_timeout_label.setStyleSheet(enabled_style if timeout_enabled else disabled_style)
        self.fallback_timeout_value_label.setStyleSheet(enabled_style if timeout_enabled else disabled_style)
        
        # Update tooltips to explain why controls are disabled
        if is_full_fallback:
            self.fallback_extends_budget_check.setToolTip(
                "When enabled, adds EXTRA time after the main budget expires\n"
                "to recover missing chunks using lower-detail fallbacks.\n\n"
                "How it works:\n"
                "  • Main budget expires → 'Fallback Sweep' phase begins\n"
                "  • All missing chunks are processed with lower-zoom alternatives\n"
                "  • Maximum total time = Main budget + Extended fallback timeout\n\n"
                "• Enabled: Better quality, fewer gray patches (recommended)\n"
                "• Disabled: Strict timing, may have missing tiles"
            )
        else:
            self.fallback_extends_budget_check.setToolTip(
                "This option only applies when 'Full (Best Quality)' fallback is selected.\n"
                "Select 'Full' fallback level to enable this option."
            )
        
        if timeout_enabled:
            self.fallback_timeout_label.setToolTip(
                "TOTAL extra time for the fallback sweep phase.\n"
                "This time is added AFTER the main budget expires to recover\n"
                "all missing chunks using lower-detail alternatives.\n\n"
                "Maximum total tile time = Main budget + This value\n"
                "Example: 300s main + 30s fallback = 330s maximum\n\n"
                "The fallback sweep efficiently processes ALL missing chunks\n"
                "in batch, maximizing image quality within the extra time."
            )
        else:
            self.fallback_timeout_label.setToolTip(
                "Enable 'Allow fallbacks to extend time budget' to configure this setting."
            )

    def _fallback_str_to_index(self, value):
        """Convert fallback_level config value to combo box index.
        
        Handles both new string values (none, cache, full) and legacy integer values.
        """
        if isinstance(value, str):
            value_lower = value.lower().strip()
            if value_lower == 'none':
                return 0
            elif value_lower == 'cache':
                return 1
            elif value_lower == 'full':
                return 2
            else:
                # Try parsing as integer for backwards compatibility
                try:
                    return max(0, min(2, int(value)))
                except ValueError:
                    return 1  # Default to cache
        elif isinstance(value, bool):
            # Handle SectionParser converting '0' to False, '1' to True
            return 2 if value else 0
        elif isinstance(value, int):
            return max(0, min(2, value))
        else:
            return 1  # Default to cache
    
    def _fallback_index_to_str(self, index):
        """Convert combo box index to fallback_level config string."""
        return ['none', 'cache', 'full'][max(0, min(2, index))]

    def validate_threads(self, value):
        """Validate fetch threads value and show warning if too high"""
        max_threads = os.cpu_count() or 1
        if value > max_threads:
            QMessageBox.information(
                self,
                "Thread Limit",
                f"Number of threads cannot be greater than {max_threads} "
                f"(available CPU threads on this machine).\n"
                f"Value has been adjusted to {max_threads}."
            )
            self.fetch_threads_spinbox.setValue(max_threads)

    def on_simheaven_compat_check(self, state):
        """Handle SimHeaven compatibility check"""
        if state == Qt.CheckState.Checked:
            self.cfg.autoortho.simheaven_compat = True
        else:
            self.cfg.autoortho.simheaven_compat = False

    def _on_simbrief_userid_changed(self, text):
        """Handle SimBrief User ID text change"""
        self._update_simbrief_ui_state()
        # Update config
        if hasattr(self.cfg, 'simbrief'):
            self.cfg.simbrief.userid = text.strip()

    def _update_simbrief_ui_state(self):
        """Update SimBrief UI visibility based on current state"""
        userid = self.simbrief_userid_edit.text().strip()
        has_userid = bool(userid)
        
        # Show/hide fetch button based on whether we have a user ID
        self.simbrief_fetch_btn.setVisible(has_userid)
        
        # Hide error when user ID changes
        self.simbrief_error_label.hide()
        
        # If no user ID and we had flight data, clear it
        if not has_userid:
            self.simbrief_info_frame.hide()
            self.simbrief_use_flight_data_check.hide()
            self.simbrief_route_settings_frame.hide()
            self.simbrief_unload_btn.hide()
            self.simbrief_flight_data = None
            
            # Clear the flight manager
            simbrief_flight_manager.clear()
            self._publish_simbrief_to_workers(None, enabled=False)
        else:
            # If we have a userid and use_flight_data was previously enabled in config,
            # show the checkbox and route settings so user can see the current state
            use_flight_data = False
            if hasattr(self.cfg, 'simbrief'):
                use_flight_data = getattr(self.cfg.simbrief, 'use_flight_data', False)
                if isinstance(use_flight_data, str):
                    use_flight_data = use_flight_data.lower() in ('true', '1', 'yes', 'on')
            
            if use_flight_data or self.simbrief_use_flight_data_check.isChecked():
                # Show the checkbox so user can see the current state
                self.simbrief_use_flight_data_check.show()
                # Show route settings if the checkbox is checked
                if self.simbrief_use_flight_data_check.isChecked():
                    self.simbrief_route_settings_frame.show()

    def _on_simbrief_fetch(self):
        """Handle SimBrief fetch button click"""
        userid = self.simbrief_userid_edit.text().strip()
        if not userid:
            return
        
        # Disable button while fetching
        self.simbrief_fetch_btn.setEnabled(False)
        self.simbrief_fetch_btn.setText("Fetching...")
        self.simbrief_error_label.hide()
        
        # Create and start worker
        self.simbrief_fetch_worker = SimBriefFetchWorker(userid)
        self.task_manager.create_task(
            "simbrief-fetch",
            TaskType.SIMBRIEF,
            "Fetch SimBrief flight plan",
            stage="Connecting to SimBrief",
            cancellable=True,
            cancel_callback=self.simbrief_fetch_worker.cancel,
            retry_callback=self._on_simbrief_fetch,
        )
        self.simbrief_fetch_worker.success.connect(self._on_simbrief_fetch_success)
        self.simbrief_fetch_worker.error.connect(self._on_simbrief_fetch_error)
        self.simbrief_fetch_worker.finished.connect(self._on_simbrief_fetch_finished)
        self.simbrief_fetch_worker.start()

    def _on_simbrief_fetch_success(self, data):
        """Handle successful SimBrief fetch"""
        self.task_manager.complete_task(
            "simbrief-fetch",
            stage="Flight plan loaded",
        )
        self.simbrief_flight_data = data
        self._display_simbrief_flight_info(data)
        self.simbrief_info_frame.show()
        self.simbrief_error_label.hide()
        self.simbrief_use_flight_data_check.show()  # Show toggle when flight data loaded
        self.simbrief_unload_btn.show()  # Show unload button when flight is loaded
        
        # Load flight data into the global flight manager for use by dynamic zoom and prefetcher
        if simbrief_flight_manager.load_flight_data(data):
            log.info(f"SimBrief flight loaded into manager: {simbrief_flight_manager.origin} -> {simbrief_flight_manager.destination}")
            self._publish_simbrief_to_workers(
                data,
                enabled=self.simbrief_use_flight_data_check.isChecked(),
            )
        else:
            log.warning("Failed to load SimBrief flight data into manager")
        
        log.info("SimBrief flight data fetched successfully")

    def _on_simbrief_fetch_error(self, error_msg):
        """Handle SimBrief fetch error"""
        self.task_manager.fail_task("simbrief-fetch", error_msg)
        self.simbrief_error_label.setText(f"⚠ {error_msg}")
        self.simbrief_error_label.show()
        self.simbrief_info_frame.show()
        self.simbrief_route_label.setText("")
        self.simbrief_details_label.setText("")
        self.simbrief_use_flight_data_check.hide()  # Hide toggle on error
        self.simbrief_route_settings_frame.hide()  # Hide route settings on error
        self.simbrief_unload_btn.hide()  # Hide unload button on error
        self.simbrief_flight_data = None
        if self.phase3_active:
            self.flight_plan_page.clear_flight_data()
        
        # Clear the flight manager
        simbrief_flight_manager.clear()
        self._publish_simbrief_to_workers(None, enabled=False)
        
        log.warning(f"SimBrief fetch error: {error_msg}")

    def _on_simbrief_fetch_finished(self):
        """Handle SimBrief fetch completion (success or error)"""
        task = self.task_manager.task("simbrief-fetch")
        if task is not None and task.state == TaskState.CANCELLING:
            self.task_manager.mark_cancelled("simbrief-fetch")
        self.simbrief_fetch_btn.setEnabled(True)
        self.simbrief_fetch_btn.setText("Fetch Flight Data")

    def _on_simbrief_unload(self):
        """Handle SimBrief unload button click - clears flight data"""
        # Clear stored flight data
        self.simbrief_flight_data = None
        
        # Clear the global flight manager
        simbrief_flight_manager.clear()
        self._publish_simbrief_to_workers(None, enabled=False)
        
        # Hide flight info UI
        self.simbrief_info_frame.hide()
        self.simbrief_use_flight_data_check.hide()
        self.simbrief_route_settings_frame.hide()
        self.simbrief_unload_btn.hide()
        self.simbrief_error_label.hide()
        if self.phase3_active:
            self.flight_plan_page.clear_flight_data()
        
        # Uncheck the toggle since there's no flight data
        self.simbrief_use_flight_data_check.setChecked(False)
        
        log.info("SimBrief flight data unloaded")

    def _on_use_flight_data_changed(self, state):
        """
        Immediately update config when the 'Use Flight Data' toggle changes.
        
        This allows users to load SimBrief data after pressing Run and have
        it take effect immediately without needing to save config.
        """
        is_checked = (state == 2)  # Qt.CheckState.Checked has value 2
        
        # Show/hide route settings based on checkbox state
        self.simbrief_route_settings_frame.setVisible(is_checked)
        
        if hasattr(self.cfg, 'simbrief'):
            self.cfg.simbrief.use_flight_data = is_checked
            log.debug(f"SimBrief use_flight_data toggled: {self.cfg.simbrief.use_flight_data}")
        self._publish_simbrief_to_workers(
            self.simbrief_flight_data,
            enabled=is_checked,
        )
        if self.phase3_active:
            self.flight_plan_page.set_influence(
                is_checked and self.simbrief_flight_data is not None
            )

    def _on_route_consideration_radius_changed(self, value):
        """Handle route consideration radius spinbox change"""
        if hasattr(self.cfg, 'simbrief'):
            self.cfg.simbrief.route_consideration_radius_nm = value
            log.debug(f"SimBrief route_consideration_radius_nm changed: {value}")

    def _on_route_deviation_threshold_changed(self, value):
        """Handle route deviation threshold spinbox change"""
        if hasattr(self.cfg, 'simbrief'):
            self.cfg.simbrief.route_deviation_threshold_nm = value
            log.debug(f"SimBrief route_deviation_threshold_nm changed: {value}")
    
    def _on_prefetch_while_parked_changed(self, state):
        """Handle prefetch while parked checkbox change"""
        is_checked = (state == 2)  # Qt.CheckState.Checked has value 2
        if hasattr(self.cfg, 'simbrief'):
            self.cfg.simbrief.prefetch_while_parked = is_checked
            log.debug(f"SimBrief prefetch_while_parked changed: {is_checked}")

    def _display_simbrief_flight_info(self, data):
        """Display SimBrief flight information in the UI"""
        try:
            origin = data.get('origin', {})
            destination = data.get('destination', {})
            general = data.get('general', {})
            aircraft = data.get('aircraft', {})
            times = data.get('times', {})
            navlog = data.get('navlog', {})
            
            # Route header
            origin_icao = origin.get('icao_code', '????')
            dest_icao = destination.get('icao_code', '????')
            origin_name = origin.get('name', '')
            dest_name = destination.get('name', '')
            
            route_text = f"{origin_icao} → {dest_icao}"
            self.simbrief_route_label.setText(route_text)
            
            # Flight details
            flight_number = general.get('flight_number', 'N/A')
            aircraft_icao = aircraft.get('icaocode', 'N/A')
            aircraft_name = aircraft.get('name', '')
            
            # Calculate flight time
            est_time_enroute = times.get('est_time_enroute', '0')
            try:
                ete_seconds = int(est_time_enroute)
                hours = ete_seconds // 3600
                minutes = (ete_seconds % 3600) // 60
                flight_time = f"{hours}h {minutes:02d}m"
            except (ValueError, TypeError):
                flight_time = "N/A"
            
            # Get cruise altitude and format as flight level
            cruise_altitude_raw = general.get('initial_altitude', '')
            try:
                cruise_alt_ft = int(cruise_altitude_raw)
                # Flight level = altitude / 100 (e.g., 30000 ft = FL300)
                cruise_altitude = f"FL{cruise_alt_ft // 100}"
            except (ValueError, TypeError):
                cruise_altitude = cruise_altitude_raw if cruise_altitude_raw else "N/A"
            
            # Get number of waypoints
            fixes = navlog.get('fix', [])
            num_fixes = len(fixes) if isinstance(fixes, list) else 0
            
            # Get route
            route_str = general.get('route', '')
            # Truncate if too long
            if len(route_str) > 80:
                route_str = route_str[:77] + "..."
            
            details = (
                f"<b>Flight:</b> {flight_number}<br>"
                f"<b>Aircraft:</b> {aircraft_icao} ({aircraft_name})<br>"
                f"<b>Route:</b> {origin_name} → {dest_name}<br>"
                f"<b>Cruise Altitude:</b> {cruise_altitude}<br>"
                f"<b>Est. Flight Time:</b> {flight_time}<br>"
                f"<b>Waypoints:</b> {num_fixes} fixes"
            )
            
            if route_str:
                details += f"<br><b>Route:</b> <span style='color: #aaa; font-size: 11px;'>{route_str}</span>"
            
            self.simbrief_details_label.setText(details)
            if self.phase3_active:
                self.flight_plan_page.set_flight_data(data)
            
        except Exception as e:
            log.error(f"Error displaying SimBrief flight info: {e}")
            self.simbrief_error_label.setText(f"Error parsing flight data: {str(e)}")
            self.simbrief_error_label.show()

    def browse_folder(self, line_edit):
        """Open folder browser dialog"""
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select Directory",
            line_edit.text()
        )
        if folder:
            line_edit.setText(folder)

    def _current_configuration_input(self):
        return ConfigurationInput(
            xplane_path=self.xplane_path_edit.text(),
            scenery_path=self.scenery_path_edit.text(),
            cache_dir=self.cache_dir_edit.text(),
            long_term_cache_dir=self.lt_cache_dir_edit.text(),
            download_dir=self.download_dir_edit.text(),
            webui_port=self.webui_port_edit.text(),
            xplane_udp_port=self.xplane_udp_port_edit.text(),
        )

    def _validation_field_widgets(self):
        return {
            "xplane_path": self.xplane_path_edit,
            "scenery_path": self.scenery_path_edit,
            "cache_dir": self.cache_dir_edit,
            "long_term_cache_dir": self.lt_cache_dir_edit,
            "download_dir": self.download_dir_edit,
            "webui_port": self.webui_port_edit,
            "xplane_udp_port": self.xplane_udp_port_edit,
        }

    def _clear_validation_feedback(self):
        self.setup_validation_label.hide()
        self.setup_validation_label.clear()
        for widget in self._validation_field_widgets().values():
            widget.setProperty("validationError", False)
            original_tooltip = widget.property("validationOriginalToolTip")
            if original_tooltip is not None:
                widget.setToolTip(original_tooltip)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def _show_validation_issues(self, issues):
        self._clear_validation_feedback()
        errors = [
            issue for issue in issues
            if issue.severity == ValidationSeverity.ERROR
        ]
        if not errors:
            return

        widgets = self._validation_field_widgets()
        for issue in errors:
            widget = widgets.get(issue.field)
            if widget is not None:
                if widget.property("validationOriginalToolTip") is None:
                    widget.setProperty(
                        "validationOriginalToolTip",
                        widget.toolTip(),
                    )
                widget.setProperty("validationError", True)
                widget.setToolTip(issue.message)
                widget.style().unpolish(widget)
                widget.style().polish(widget)

        self.setup_validation_label.setText(
            "\n".join(f"• {issue.message}" for issue in errors)
        )
        self.setup_validation_label.show()
        announce_accessible(
            self.setup_validation_label,
            self.setup_validation_label.text(),
        )

        if errors[0].field == "scenery":
            self.navigate_to("scenery-library")
        elif errors[0].field in ("webui_port", "xplane_udp_port"):
            self.navigate_to("settings", "Connections & Integrations")
        else:
            self.navigate_to("settings", "Setup & Storage")
        first_widget = widgets.get(errors[0].field)
        if first_widget is not None:
            first_widget.setFocus()

    def _prepare_runtime_directories(self):
        issues = []
        paths = (
            ("scenery_path", "Scenery install folder", self.scenery_path_edit.text()),
            ("cache_dir", "Image cache folder", self.cache_dir_edit.text()),
            ("download_dir", "Temporary download folder", self.download_dir_edit.text()),
        )
        long_term = self.lt_cache_dir_edit.text().strip()
        if long_term:
            paths += (
                ("long_term_cache_dir", "Long-term cache folder", long_term),
            )

        for field, label, path in paths:
            try:
                os.makedirs(os.path.expanduser(path), exist_ok=True)
            except OSError as exc:
                issues.append(
                    ValidationIssue(
                        field,
                        ValidationSeverity.ERROR,
                        f"{label} could not be created: {exc}",
                    )
                )
        return issues

    @staticmethod
    def _thread_running(worker):
        try:
            return worker is not None and worker.isRunning()
        except RuntimeError:
            # The Qt object behind a stale entry was already deleted.
            return False

    def _has_active_ui_jobs(self):
        """True while a scenery or cache job thread is actually running.

        Counts running threads, not map entries: an entry a finished
        handler forgot to remove must not block Start Streaming and Quit
        until restart. Seasons jobs queue behind a running seasons worker
        and start from its finished handler, so a running thread covers
        the queue too.
        """
        if cache_actions.map_busy(self) or getattr(self, "_applying_cache", False):
            return True
        worker_maps = (
            self.download_workers,
            self.uninstall_workers,
            self.add_seasons_workers,
            self.restore_default_dsfs_workers,
            getattr(self, "add_roughness_workers", {}),
            getattr(self, "restore_roughness_workers", {}),
        )
        return any(
            self._thread_running(worker)
            for workers in worker_maps
            for worker in list(workers.values())
        ) or self._thread_running(self.cache_thread)

    def _set_runtime_state(self, state, message=None):
        self.runtime_state = RuntimeState(state)
        self.running = self.runtime_state == RuntimeState.RUNNING
        self._update_tray()
        panel = getattr(self, "connection_test_panel", None)
        if panel is not None:
            panel.set_blocked(
                ""
                if self.runtime_state in (RuntimeState.STOPPED, RuntimeState.ERROR)
                else "Stop streaming to run the test; it would share the connection."
            )

        labels = {
            RuntimeState.STOPPED: ("Start Streaming", True),
            RuntimeState.STARTING: ("Starting…", False),
            RuntimeState.RUNNING: ("Stop Streaming", True),
            RuntimeState.STOPPING: ("Stopping…", False),
            RuntimeState.ERROR: ("Retry Streaming", True),
        }
        button_text, button_enabled = labels[self.runtime_state]
        self.run_button.setText(button_text)
        action_enabled = button_enabled and not self._has_active_ui_jobs()
        self.run_button.setEnabled(action_enabled)

        editable = self.runtime_state in (
            RuntimeState.STOPPED,
            RuntimeState.ERROR,
        )
        transitioning = self.runtime_state in (
            RuntimeState.STARTING,
            RuntimeState.STOPPING,
        )

        self.tabs.setTabEnabled(
            self.tabs.indexOf(self.setup_widget),
            not transitioning,
        )
        self.tabs.setTabEnabled(
            self.tabs.indexOf(self.scenery_widget),
            editable,
        )
        self.tabs.setTabEnabled(
            self.tabs.indexOf(self.settings_widget),
            editable,
        )
        self.save_button.setEnabled(not transitioning)

        self.paths_group.setEnabled(editable)
        self.showconfig_check.setEnabled(editable)
        self.simheaven_compat_check.setEnabled(editable)
        self.using_custom_tiles_check.setEnabled(editable)
        self.maptype_combo.setEnabled(
            self.runtime_state in (
                RuntimeState.STOPPED,
                RuntimeState.RUNNING,
                RuntimeState.ERROR,
            )
        )
        self.simbrief_group.setEnabled(not transitioning)
        self._update_settings_actions()
        if self.phase3_active:
            self.shell.set_runtime_state(
                self.runtime_state,
                action_enabled=action_enabled,
            )
            self._set_runtime_locked(
                self.runtime_state != RuntimeState.STOPPED
                and self.runtime_state != RuntimeState.ERROR
            )

        if message:
            self.update_status_bar(message)

    def _start_mount_control(
        self,
        action,
        *,
        lingering_mounts=None,
        stop_target=RuntimeState.STOPPED,
    ):
        if (
            self.mount_control_worker is not None
            and self.mount_control_worker.isRunning()
        ):
            return False

        if action == "start":
            self._set_runtime_state(
                RuntimeState.STARTING,
                "Starting scenery streaming…",
            )
        else:
            self._stop_target_state = RuntimeState(stop_target)
            self._set_runtime_state(
                RuntimeState.STOPPING,
                "Stopping scenery streaming…",
            )

        self.task_manager.create_task(
            "mount-control",
            TaskType.MOUNT,
            (
                "Start scenery streaming"
                if action == "start"
                else "Stop scenery streaming"
            ),
            stage=("Starting mounts" if action == "start" else "Unmounting"),
            retry_callback=(
                self.on_run
                if action == "start"
                else lambda: self._start_mount_control(
                    "stop",
                    stop_target=RuntimeState.ERROR,
                )
            ),
        )

        worker = MountControlWorker(
            self,
            action,
            lingering_mounts=lingering_mounts,
        )
        worker.completed.connect(self._on_mount_control_completed)
        worker.finished.connect(
            lambda current=worker: self._on_mount_control_thread_finished(
                current
            )
        )
        self.mount_control_worker = worker
        worker.start()
        return True

    def _on_mount_control_completed(self, action, success, message):
        if success:
            self.task_manager.complete_task(
                "mount-control",
                stage=message,
            )
        else:
            self.task_manager.fail_task("mount-control", message)
        if action == "start":
            if success:
                self._runtime_error_message = ""
                self._restart_pending = False
                self._worker_restart_policy().reset()
                self._worker_restart_failure = None
                self._set_runtime_state(RuntimeState.RUNNING, message)
                self.mount_monitor_timer.start()
            else:
                self._close_after_stop = False
                self._runtime_error_message = message
                self._set_runtime_state(RuntimeState.ERROR, message)
                self.display_error(
                    f"AutoOrtho could not start streaming.\n\n{message}"
                )
            return

        self.mount_monitor_timer.stop()
        if success:
            target = self._stop_target_state
            target_message = (
                self._runtime_error_message
                if target == RuntimeState.ERROR
                else message
            )
            self._set_runtime_state(target, target_message)
            if self._close_after_stop:
                self._close_after_stop = False
                QTimer.singleShot(0, self.close)
        else:
            self._close_after_stop = False
            self._cancel_update_restart()
            self._runtime_error_message = message
            self._set_runtime_state(RuntimeState.ERROR, message)
            self.display_error(
                f"AutoOrtho could not stop streaming cleanly.\n\n{message}"
            )

    def _on_mount_control_thread_finished(self, worker):
        if self.mount_control_worker is worker:
            self.mount_control_worker = None

    def _worker_restart_policy(self):
        policy = getattr(self, "_restart_policy", None)
        if policy is None:
            policy = worker_restart.RestartPolicy()
            self._restart_policy = policy
        return policy

    def _try_restart_dead_workers(self, dead):
        """Remount regions whose worker died; True if every one is handled.

        The remount runs off the UI thread. A worker that cannot be restarted
        (too many restarts, or the remount failed) leaves streaming to stop
        with an error, as before.
        """
        restart = getattr(self, "restart_mount_worker", None)
        if restart is None or getattr(self, "_close_after_stop", False):
            return False
        restarting = self.__dict__.setdefault("_restarting_worker_pids", set())
        policy = self._worker_restart_policy()
        for handle, _exit_code in dead:
            if handle.pid in restarting:
                continue
            if not policy.allow(handle.mountpoint):
                log.error(
                    "Mount worker for %s died %d times in %.0f minutes; "
                    "not restarting it again",
                    handle.mountpoint,
                    policy.max_restarts,
                    policy.window_seconds / 60.0,
                )
                return False

        for handle, exit_code in dead:
            if handle.pid in restarting:
                continue
            restarting.add(handle.pid)
            self.update_status_bar(
                f"Scenery mount {handle.volname or handle.mountpoint} stopped "
                f"(code {exit_code}); remounting…"
            )

            def run(current=handle):
                try:
                    if restart(current) is None:
                        self._worker_restart_failure = (
                            f"Mount worker for {current.mountpoint} "
                            f"(PID {current.pid}) died and could not be remounted."
                        )
                finally:
                    restarting.discard(current.pid)

            threading.Thread(
                target=run, name="ao-remount", daemon=True
            ).start()
        return True

    def _check_mount_workers(self):
        if self.runtime_state != RuntimeState.RUNNING:
            return
        failure = getattr(self, "_worker_restart_failure", None)
        if failure:
            self._worker_restart_failure = None
            log.error("Streaming failed before cleanup: %s", failure)
            self.mount_monitor_timer.stop()
            self._runtime_error_message = failure
            self._start_mount_control("stop", stop_target=RuntimeState.ERROR)
            return
        restarting = getattr(self, "_restarting_worker_pids", set())
        handles = list(getattr(self, "mount_workers", []))
        dead = []
        for handle in handles:
            exit_code = handle.process.poll()
            if exit_code is not None:
                dead.append((handle, exit_code))
        if handles and not dead:
            return
        if not handles and restarting:
            return  # the replacement worker is starting
        if dead and self._try_restart_dead_workers(dead):
            return

        self.mount_monitor_timer.stop()
        if dead:
            # Record the initiating failure before cleanup changes the other
            # workers' state. The status-bar message is emitted after cleanup.
            for handle, exit_code in dead:
                log.error(
                    "Mount worker failed before streaming cleanup: "
                    "mount=%s pid=%s exit_code=%d (0x%08X)",
                    handle.mountpoint,
                    getattr(handle.process, "pid", "unknown"),
                    exit_code,
                    exit_code & 0xFFFFFFFF,
                )
            handle, exit_code = dead[0]
            detail = (
                f"Mount worker for {handle.mountpoint} "
                f"(PID {getattr(handle.process, 'pid', 'unknown')}) exited with "
                f"code {exit_code} (0x{exit_code & 0xFFFFFFFF:08X})."
            )
        else:
            detail = "No active mount workers remain."
            log.error("Streaming failed before cleanup: %s", detail)
        self._runtime_error_message = detail
        self._start_mount_control(
            "stop",
            stop_target=RuntimeState.ERROR,
        )

    def _request_stop_streaming(self, stop_target=RuntimeState.STOPPED):
        if self.runtime_state != RuntimeState.RUNNING:
            return
        self._start_mount_control("stop", stop_target=stop_target)

    def on_run(self):
        """Start or stop scenery streaming based on current runtime state."""
        if self.runtime_state == RuntimeState.RUNNING:
            self._request_stop_streaming()
            return
        if self.runtime_state not in (
            RuntimeState.STOPPED,
            RuntimeState.ERROR,
        ):
            return
        if getattr(self, "_migration_running", False):
            # Mounting now would see region folders vanish mid-move.
            self.update_status_bar(
                "Moving your installed regions into AutoOrtho scenery; start "
                "AutoOrtho once that has finished (see Activity).")
            return
        if not self._resolve_pending_settings(for_start=True):
            self.update_status_bar("Start cancelled.")
            return
        readiness = self._readiness_for_start()
        if readiness is None:
            return
        if not readiness.can_finish:
            blocking = [
                check for check in readiness.checks
                if check.status != ReadinessStatus.SUCCESS
            ]
            if any(check.id == "setup-scenery" for check in blocking):
                self.navigate_to("scenery-library")
            else:
                self.navigate_to("settings", "Setup & Storage")
            QMessageBox.warning(
                self,
                "AutoOrtho Is Not Ready",
                "\n".join(
                    f"• {check.title}: {check.message}"
                    for check in blocking
                ),
            )
            self.update_status_bar(
                "Streaming blocked: complete the readiness checks."
            )
            return
        if self._has_active_ui_jobs():
            QMessageBox.warning(
                self,
                "Operation In Progress",
                "Wait for active scenery or cache operations to finish before "
                "starting streaming.",
            )
            return
        if not self.verify():
            self.update_status_bar(
                "Streaming blocked: correct the highlighted configuration."
            )
            return

        directory_issues = self._prepare_runtime_directories()
        if directory_issues:
            self._show_validation_issues(directory_issues)
            self.update_status_bar(
                "Streaming blocked: required folders could not be created."
            )
            return

        lingering_mounts = self.preflight_mount_check_and_prompt()
        if lingering_mounts is None:
            self.update_status_bar("Start cancelled.")
            return

        self._start_mount_control(
            "start",
            lingering_mounts=lingering_mounts,
        )

    def _on_maptype_combo_changed(self, text):
        """Show the Switch button when maptype is changed while running."""
        if self.running and text != self.cfg.autoortho.maptype_override:
            self.maptype_switch_btn.setVisible(True)
        else:
            self.maptype_switch_btn.setVisible(False)

    def _on_maptype_switch(self):
        """Apply the new maptype to all live TileCacher instances."""
        import platform

        if self.settings_session.dirty and not self.on_save():
            return
        new_maptype = self.maptype_combo.currentText()
        self.cfg.autoortho.maptype_override = new_maptype

        if hasattr(self, 'mac_os_procs') and self.mac_os_procs:
            # TileCachers live in mount worker processes on all platforms.
            # Stats provides the cross-platform reload signal; SIGUSR1 is an
            # immediate POSIX nudge when available.
            try:
                try:
                    from autoortho import aostats
                    from autoortho.mount_worker import RELOAD_GENERATION_STAT
                except ImportError:
                    import aostats
                    from mount_worker import RELOAD_GENERATION_STAT
                import time
                aostats.set_stat(RELOAD_GENERATION_STAT, int(time.time() * 1000))
            except Exception as e:
                log.warning(f"Failed to publish worker reload signal: {e}")

            import signal
            sigusr1 = getattr(signal, "SIGUSR1", None)
            if sigusr1 is not None:
                for p in self.mac_os_procs:
                    try:
                        if p.poll() is None:
                            p.send_signal(sigusr1)
                            log.info(f"Sent SIGUSR1 to worker pid {p.pid}")
                    except Exception as e:
                        log.warning(f"Failed to signal worker pid {p.pid}: {e}")
        else:
            # Legacy in-process direct mount path.
            import gc
            import getortho
            for obj in gc.get_objects():
                try:
                    if isinstance(obj, getortho.TileCacher):
                        obj.maptype_override = new_maptype
                        if new_maptype == "Custom Map":
                            from utils.custom_map import get_custom_map_config
                            obj.custom_map = get_custom_map_config()
                        elif new_maptype == "APPLE":
                            from utils.apple_token_service import apple_token_service
                            apple_token_service.reset_apple_maps_token()
                        else:
                            obj.custom_map = None
                        log.info(f"Live-switched TileCacher maptype to {new_maptype}")
                except Exception:
                    pass

        self.maptype_switch_btn.setVisible(False)
        self.update_status_bar(f"Map type switched to {new_maptype}")

    def on_save(self):
        """Validate and apply the current settings session."""
        if self._settings_observe_scheduled:
            # Apply can run in the same event turn as the final edit.
            self._observe_settings()
        restart_required = self.settings_session.restart_required
        issues = validate_configuration(
            self._current_configuration_input(),
            scenery_mounts=self.cfg.scenery_mounts,
            require_installed_scenery=False,
        )
        errors = [
            issue for issue in issues
            if issue.severity == ValidationSeverity.ERROR
        ]
        if errors:
            self._show_validation_issues(errors)
            self.update_status_bar(
                "Save blocked: correct the highlighted configuration."
            )
            return False

        # Check if the directory exists
        scenery_path = self.scenery_path_edit.text()
        if not os.path.isdir(scenery_path):
            reply = QMessageBox.question(
                self,
                'Create Folder?',
                f"The directory '{scenery_path}' does not exist. Do you want to create it?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if reply == QMessageBox.StandardButton.No:
                self.update_status_bar("Apply cancelled.")
                return False
        directory_issues = self._prepare_runtime_directories()
        if directory_issues:
            self._show_validation_issues(directory_issues)
            self.update_status_bar(
                "Apply blocked: required folders could not be created."
            )
            return False
        # Check if program is already running
        if self.running:
            reply = QMessageBox.question(
                self,
                "Apply Settings While Running",
                "Some settings will not take effect until streaming is "
                "restarted.\n\nApply the settings anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            
            if reply == QMessageBox.StandardButton.No:
                self.update_status_bar("Apply cancelled")
                return False
        
        if not cache_actions.apply_budget(self):
            self.update_status_bar("Disk cache changes were not applied.")
            return False
        photo_changed = self.settings_session.changed_keys & {"photo_options", "xplane_path_edit"}
        cache_changed = self.settings_session.changed_keys & {"cache_dir_edit", "file_cache_slider", "photo_cache_gb"}
        if not self.save_config():
            self.update_status_bar(
                "Apply failed: configuration could not be saved."
            )
            return False
        if cache_changed:
            cache_actions.updated(self)
        if photo_changed and hasattr(self, "photo_settings"):
            self.photo_settings.apply_building_layer(self.cfg.photogrammetry)
        self.refresh_scenery_list()
        snapshot = self._snapshot_settings()
        self.settings_session.mark_applied(snapshot)
        self._restart_pending = bool(self.running and restart_required)
        self._update_settings_actions()

        if self._restart_pending:
            self.update_status_bar(
                "Configuration applied — restart streaming to apply all changes."
            )
            QMessageBox.information(
                self,
                "Settings Applied",
                "Settings were saved. Restart streaming to apply all changes.",
            )
        else:
            self.update_status_bar("Configuration applied")
        return True

    def on_delete_cache(self):
        cache_actions.delete_choice(self)

    def on_clean_jpegs(self):
        """Handle Clean JPEG Files button click - only deletes legacy JPEG files"""
        if self.running or cache_actions.map_busy(self) or self._thread_running(self.cache_thread):
            QMessageBox.warning(
                self,
                "Cannot clean cache while running",
                "Cannot clean JPEG files while AutoOrtho injection is running. Please stop AutoOrtho and try again."
            )
            return

        self.update_status_bar("Cleaning JPEG files...")
        self._set_cache_buttons_enabled(False)
        worker = CacheCleanupWorker(self, "jpeg")
        self.task_manager.create_task(
            "cache-cleanup",
            TaskType.CACHE,
            "Clean JPEG cache",
            stage="Scanning cache",
            cancellable=True,
            cancel_callback=worker.cancel,
            retry_callback=self.on_clean_jpegs,
        )
        worker.progress.connect(self._on_cache_cleanup_progress)
        worker.completed.connect(
            lambda success, message, cancelled: (
                self._on_cache_cleanup_completed(
                    success,
                    message,
                    cancelled,
                    False,
                )
            )
        )
        worker.finished.connect(
            lambda current=worker: self._on_cache_cleanup_thread_finished(
                current
            )
        )
        self.cache_thread = worker
        worker.start()

    def on_jpegs_cleaned(self):
        """Compatibility callback for older integrations."""
        self._on_cache_cleanup_completed(
            True,
            "JPEG file cleaning completed.",
            False,
            False,
        )

    def on_clean_cache(self, for_exit=False, delete_all=False, *, scope=None, reviewed=None, allow_kept=False):
        """Trim or explicitly delete only the selected categories."""
        if self.running or cache_actions.map_busy(self) or self._thread_running(self.cache_thread):
            QMessageBox.warning(
                self,
                "Cannot clean cache while running",
                "Stop scenery streaming before cleaning the cache.",
            )
            return

        self._closing = for_exit
        self.update_status_bar("Cleaning cache...")
        self._set_cache_buttons_enabled(False)
        scope = Scope(scope or (Scope.IMAGERY if delete_all else Scope.TRIM))
        deleting = scope != Scope.TRIM
        worker = CacheCleanupWorker(self, scope, reviewed=reviewed, allow_kept=allow_kept)
        self.task_manager.create_task(
            "cache-cleanup",
            TaskType.CACHE,
            {Scope.ALL: "Delete imagery and saved 3D", Scope.IMAGERY: "Delete imagery",
             Scope.PHOTO: "Delete saved 3D"}.get(scope, "Clean cache"),
            stage="Scanning cache",
            cancellable=not deleting,
            cancel_callback=worker.cancel if not deleting else None,
            retry_callback=((lambda: cache_actions.delete_choice(self, scope)) if deleting else self.on_clean_cache),
        )
        worker.progress.connect(self._on_cache_cleanup_progress)
        worker.completed.connect(
            lambda success, message, cancelled: (
                self._on_cache_cleanup_completed(
                    success,
                    message,
                    cancelled,
                    for_exit,
                )
            )
        )
        worker.finished.connect(
            lambda current=worker: self._on_cache_cleanup_thread_finished(
                current
            )
        )
        self.cache_thread = worker
        worker.start()

    def _on_cache_cleanup_progress(self, message):
        self.update_status_bar(message)
        self.task_manager.update_task(
            "cache-cleanup",
            stage=message,
        )

    def _on_cache_cleanup_completed(
        self,
        success,
        message,
        cancelled,
        for_exit,
    ):
        self._set_cache_buttons_enabled(True)
        if cancelled:
            self.task_manager.mark_cancelled("cache-cleanup")
        elif success:
            self.task_manager.complete_task(
                "cache-cleanup",
                stage=message or "Cache cleaned",
            )
            if not for_exit:
                QMessageBox.information(
                    self,
                    "Cache Cleaned",
                    message or "Cache cleaning completed.",
                )
        else:
            self.task_manager.fail_task("cache-cleanup", message)
            if not for_exit:
                self.display_error(f"Cache cleanup failed:\n{message}")
        self._cache_finalize_pending = for_exit
        if not for_exit:
            cache_actions.updated(self)

    def _on_cache_cleanup_thread_finished(self, worker):
        if self.cache_thread is worker:
            self.cache_thread = None
        worker.deleteLater()
        if getattr(self, "_cache_finalize_pending", False):
            self._cache_finalize_pending = False
            QTimer.singleShot(0, self._finalize_shutdown)

    def _set_cache_buttons_enabled(self, enabled):
        """Enable or disable all cache-related buttons"""
        for btn_name in ('clean_cache_btn', 'clean_jpegs_btn', 'delete_cache_btn', 'run_button'):
            if hasattr(self, btn_name):
                getattr(self, btn_name).setEnabled(enabled)

    def on_cache_cleaned(self, for_exit=False):
        """Compatibility callback for older integrations."""
        self._on_cache_cleanup_completed(
            True,
            "Cache cleaning completed.",
            False,
            for_exit,
        )

    def on_install_scenery(self, region_id, skip_confirmation=False):
        """Start a nonblocking scenery installation preflight."""
        storage_issues = [
            issue for issue in validate_configuration(
                self._current_configuration_input(),
                require_installed_scenery=False,
            )
            if issue.field in ("scenery_path", "download_dir")
            and issue.severity == ValidationSeverity.ERROR
        ]
        if storage_issues:
            self._show_validation_issues(storage_issues)
            return
        region = self.dl.regions.get(region_id)
        if region is None:
            self.display_error(
                f"Scenery region {region_id} is no longer available."
            )
            return
        latest = region.get_latest_release()
        latest.parse()
        size_bytes = int(getattr(latest, "totalsize", 0) or 0)
        temporary_required, final_required = (
            package_storage_requirements(
                size_bytes,
                safety_margin_gb=float(
                    getattr(
                        self.cfg.scenery,
                        "storage_safety_margin_gb",
                        2,
                    )
                ),
            )
        )
        destination = self.cfg.paths.scenery_path
        download_path = self.cfg.paths.download_dir
        existing = self.install_preflight_workers.get(region_id)
        if existing is not None and existing.isRunning():
            return

        worker = ServiceWorker(
            lambda cancel_event: (
                self.storage_service.check_installation_capacity(
                    download_path,
                    destination,
                    temporary_required,
                    final_required,
                    cancel_event=cancel_event,
                )
            ),
            self,
        )
        self.install_preflight_workers[region_id] = worker
        self.task_manager.create_task(
            f"scenery-install:{region_id}",
            TaskType.SCENERY_INSTALL,
            "Install scenery",
            package=latest.name,
            stage="Checking storage",
            cancellable=True,
            cancel_callback=worker.cancel,
            retry_callback=lambda rid=region_id: self.on_install_scenery(
                rid,
                skip_confirmation=True,
            ),
        )
        worker.completed.connect(
            lambda result, rid=region_id, name=latest.name, ver=latest.ver: (
                self._continue_scenery_install(
                    rid,
                    name,
                    ver,
                    size_bytes,
                    destination,
                    temporary_required,
                    final_required,
                    skip_confirmation,
                    result,
                )
            )
        )
        worker.finished.connect(
            lambda rid=region_id, current=worker: (
                self._install_preflight_finished(rid, current)
            )
        )
        worker.start()

    def _continue_scenery_install(
        self,
        region_id,
        name,
        version,
        size_bytes,
        destination,
        temporary_required,
        final_required,
        skip_confirmation,
        result,
    ):
        task_id = f"scenery-install:{region_id}"
        task = self.task_manager.task(task_id)
        if task is None or task.state in (
            TaskState.CANCELLING,
            TaskState.CANCELLED,
        ):
            return
        if isinstance(result, Exception) or not result.success:
            message = (
                str(result)
                if isinstance(result, Exception)
                else result.error.message
            )
            if (
                not isinstance(result, Exception)
                and result.error.code.value == "cancelled"
            ):
                self.task_manager.mark_cancelled(task_id)
            else:
                self.task_manager.fail_task(task_id, message)
                self.display_error(message)
            return

        capacity = result.value
        if not capacity.sufficient:
            message = (
                f"{name} needs approximately "
                f"{format_bytes(final_required)} of final scenery space "
                f"and {format_bytes(temporary_required)} of temporary "
                "download space."
            )
            self.task_manager.fail_task(task_id, message)
            QMessageBox.critical(
                self,
                "Not Enough Disk Space",
                f"{name} needs approximately:\n\n"
                f"Temporary download space: "
                f"{format_bytes(temporary_required)} "
                f"(available "
                f"{format_bytes(capacity.download_free_bytes)})\n"
                f"Final scenery space: {format_bytes(final_required)} "
                f"(available "
                f"{format_bytes(capacity.destination_free_bytes)})",
            )
            return

        if not skip_confirmation:
            dialog = InstallationDialog(
                InstallationReview(
                    name=name,
                    version=str(version),
                    download_bytes=size_bytes,
                    temporary_bytes=temporary_required,
                    final_bytes=final_required,
                    destination=destination,
                ),
                self,
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self.task_manager.mark_cancelled(task_id)
                return

        button = self.findChild(QPushButton, f"scenery-{region_id}")
        progress_current = self.findChild(QProgressBar, f"progress-current-{region_id}")
        progress_overall = self.findChild(QProgressBar, f"progress-overall-{region_id}")

        if button:
            button.setEnabled(False)
            button.setText("Downloading...")

        if progress_current:
            progress_current.setVisible(True)
        if progress_overall:
            progress_overall.setVisible(True)

        task = self.task_manager.update_task(
            task_id,
            stage="Downloading",
            cancellable=False,
        )
        if task is None or task.state.terminal:
            return
        task.bytes_total = size_bytes

        # Create worker thread
        worker = SceneryDownloadWorker(
            self.dl, region_id, self.cfg.paths.download_dir
        )
        worker.progress.connect(self.on_download_progress)
        worker.finished.connect(self.on_download_finished)
        worker.error.connect(self.on_download_error)

        self.download_workers[region_id] = worker
        worker.start()

    def _install_preflight_finished(self, region_id, worker):
        if self.install_preflight_workers.get(region_id) is worker:
            self.install_preflight_workers.pop(region_id, None)
        task = self.task_manager.task(
            f"scenery-install:{region_id}"
        )
        if task is not None and task.state == TaskState.CANCELLING:
            self.task_manager.mark_cancelled(task.id)

    def on_add_seasons(self, region_id, seasons_status: downloader.SeasonsApplyStatus):
        """Handle adding seasons"""
        # Block if AutoOrtho is running
        if getattr(self, 'running', False):
            QMessageBox.warning(
                self,
                "Operation Not Allowed While Running",
                "Cannot add Native Seasons while AutoOrtho is running. Please stop AutoOrtho first."
            )
            return

        # Legacy per-package buttons are optional in the scenery library.
        button = self.findChild(QPushButton, f"scenery-options-{region_id}")

        # If something is already processing, enqueue this request
        if self.add_seasons_current is not None:
            # Avoid duplicates in queue
            if region_id not in self.add_seasons_queue:
                self.add_seasons_queue.append(region_id)
                self.task_manager.create_task(
                    f"seasons:{region_id}",
                    TaskType.SEASONS,
                    "Apply native seasons",
                    package=region_id,
                    stage="Queued",
                    retry_callback=lambda rid=region_id, status=seasons_status: (
                        self.on_add_seasons(rid, status)
                    ),
                )
                if button is not None:
                    button.setEnabled(False)
                    button.setText("Queued for seasons…")
            return

        # Nothing processing; start immediately
        self._start_add_seasons_job(region_id)

    def on_add_seasons_error(self, region_id, error_msg):
        """Handle add seasons error"""
        self.task_manager.fail_task(
            f"seasons:{region_id}",
            error_msg,
        )
        self.show_error.emit(f"Failed to add seasons to {region_id}:\n{error_msg}")
        # Ensure current is cleared so queue can progress
        try:
            if self.add_seasons_current == region_id:
                self.add_seasons_current = None
        except Exception:
            pass
        self.on_add_seasons_finished(region_id, False)

    def on_add_seasons_finished(self, region_id, success):
        """Handle add seasons completion"""
        button = self.findChild(QPushButton, f"scenery-options-{region_id}")
        if button:
            button.setEnabled(not self.running)
            button.setText("Seasons Options")

        if success:
            self.update_status_bar(f"Successfully added seasons to {region_id}")
        else:
            self.update_status_bar(f"Failed to add seasons to {region_id}")

        dsf_progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
        if dsf_progress_bar:
            dsf_progress_bar.setVisible(False)
        task_id = f"seasons:{region_id}"
        task = self.task_manager.task(task_id)
        if success:
            self.task_manager.complete_task(
                task_id,
                stage="Seasons applied",
            )
        elif task is not None and task.state != TaskState.FAILED:
            self.task_manager.fail_task(
                task_id,
                f"Failed to apply seasons to {region_id}.",
            )

        # Clean up worker
        if region_id in self.add_seasons_workers:
            try:
                self.add_seasons_workers[region_id].wait()
            except Exception:
                pass
            del self.add_seasons_workers[region_id]
        # Clear current and process next in queue
        if self.add_seasons_current == region_id:
            self.add_seasons_current = None
        self._update_run_button_for_seasons_state()
        # Start next queued seasons job if any
        self._dequeue_and_start_next_seasons_job()
        self.refresh_scenery_list()

    def _has_active_seasons_jobs(self):
        try:
            return (self.add_seasons_current is not None) or (len(self.add_seasons_workers) > 0)
        except Exception:
            return False

    def _update_run_button_for_seasons_state(self):
        """Disable Run while seasons/roughness jobs are active; re-enable otherwise when not running"""
        try:
            has_active_jobs = self._has_active_seasons_jobs() or self._has_active_roughness_jobs()
            if has_active_jobs:
                if hasattr(self, 'run_button'):
                    self.run_button.setEnabled(False)
                    self.run_button.setToolTip("Disabled: Scenery patches are being applied")
                # Also disable Scenery Options buttons
                try:
                    for rid in getattr(self, 'installed_package_names', []):
                        btn = self.findChild(QPushButton, f"scenery-options-{rid}")
                        if btn:
                            btn.setEnabled(False)
                except Exception:
                    pass
            else:
                if hasattr(self, 'run_button') and not self.running:
                    self.run_button.setToolTip("")
                    self._set_runtime_state(self.runtime_state)
                # Re-enable Scenery Options buttons when idle
                try:
                    for rid in getattr(self, 'installed_package_names', []):
                        btn = self.findChild(QPushButton, f"scenery-options-{rid}")
                        if btn:
                            btn.setEnabled(True)
                except Exception:
                    pass
        except Exception:
            pass

    def _has_active_roughness_jobs(self):
        """Check if there are any active roughness patching jobs."""
        try:
            if hasattr(self, 'add_roughness_workers') and self.add_roughness_workers:
                return True
            if hasattr(self, 'restore_roughness_workers') and self.restore_roughness_workers:
                return True
        except Exception:
            pass
        return False

    def _start_add_seasons_job(self, region_id):
        """Internal helper to begin processing a single add-seasons job for region_id."""
        try:
            task = self.task_manager.create_task(
                f"seasons:{region_id}",
                TaskType.SEASONS,
                "Apply native seasons",
                package=region_id,
                stage="Preparing",
                retry_callback=lambda rid=region_id: (
                    self._start_add_seasons_job(rid)
                ),
            )
            self.task_manager.update_task(task.id, stage="Converting files")
            button = self.findChild(QPushButton, f"scenery-options-{region_id}")
            if button:
                button.setEnabled(False)
                button.setText("Adding seasons...")

            dsf_progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
            if dsf_progress_bar:
                dsf_progress_bar.setVisible(True)
                dsf_progress_bar.setRange(0, 100)
                dsf_progress_bar.setValue(0)

            # Create worker thread
            worker = AddSeasonsWorker(region_id, self.cfg.paths.scenery_path)
            worker.progress.connect(self.on_add_seasons_progress)
            worker.finished.connect(self.on_add_seasons_finished)
            worker.error.connect(self.on_add_seasons_error)
            # Keep a strong reference so the thread isn't GC'd while running
            self.add_seasons_workers[region_id] = worker
            worker.setParent(self)
            self.add_seasons_current = region_id
            worker.start()
            # Disable Run while any seasons job is active
            self._update_run_button_for_seasons_state()
        except Exception:
            pass

    def _dequeue_and_start_next_seasons_job(self):
        try:
            if self.add_seasons_current is None and self.add_seasons_queue:
                next_region_id = self.add_seasons_queue.pop(0)
                # Start next job and update its button
                self._start_add_seasons_job(next_region_id)
            else:
                # If nothing pending, re-enable all scenery options buttons
                if not self._has_active_seasons_jobs():
                    for rid in self.installed_packages:
                        btn = self.findChild(QPushButton, f"scenery-options-{rid}")
                        if btn:
                            btn.setEnabled(True)
        except Exception:
            pass

    def on_add_seasons_progress(self, region_id, progress_data):
        """Handle add seasons progress"""
        self.task_manager.update_task(
            f"seasons:{region_id}",
            stage=progress_data.get("status", "Converting files"),
            progress=float(progress_data.get("pcnt_done", 0) or 0),
        )

        dsf_progress_bar = self.findChild(QProgressBar, f"dsf-progress-bar-{region_id}")
        if dsf_progress_bar:
            dsf_progress_bar.setVisible(True)
            # Always use 0-100 range to match percent value
            try:
                dsf_progress_bar.setRange(0, 100)
                pcnt = int(progress_data.get('pcnt_done', 0))
                dsf_progress_bar.setValue(pcnt)
                files_done = progress_data.get('files_done')
                files_total = progress_data.get('files_total')
                if files_done is not None and files_total:
                    dsf_progress_bar.setFormat(f"{files_done}/{files_total}")
                else:
                    dsf_progress_bar.setFormat("%p%")
            except Exception:
                # Be resilient to unexpected payloads
                dsf_progress_bar.setRange(0, 100)
                dsf_progress_bar.setValue(0)
                dsf_progress_bar.setFormat("%p%")

        # While one is processing, show other packages as queued if they are in queue
        try:
            if self.add_seasons_queue:
                for rid in self.installed_packages:
                    if rid == self.add_seasons_current:
                        continue
                    btn = self.findChild(QPushButton, f"scenery-options-{rid}")
                    if not btn:
                        continue
                    if rid in self.add_seasons_queue:
                        btn.setEnabled(False)
                        btn.setText("Queued for seasons...")
                    else:
                        # If not queued and not current, ensure enabled state only if nothing running
                        if not self._has_active_seasons_jobs():
                            btn.setEnabled(True)
        except Exception:
            pass


    def on_uninstall_error(self, region_id, error_msg):
        """Handle uninstall error"""
        self.task_manager.fail_task(
            f"scenery-uninstall:{region_id}",
            error_msg,
        )
        self.show_error.emit(f"Failed to uninstall {region_id}:\n{error_msg}")
        self.on_uninstall_finished(region_id, False)

    def on_uninstall_finished(self, region_id, success):
        """Handle uninstall completion"""
        button = self.findChild(QPushButton, f"uninstall-{region_id}")
        if button:
            button.setEnabled(True)

        if success:
            self.task_manager.complete_task(
                f"scenery-uninstall:{region_id}",
                stage="Uninstalled",
            )
            self.update_status_bar(f"Successfully uninstalled {region_id}")
            self.refresh_scenery_list()
            if button:
                button.setText("Uninstalled")
        else:
            task = self.task_manager.task(
                f"scenery-uninstall:{region_id}"
            )
            if task is not None and task.state != TaskState.FAILED:
                self.task_manager.fail_task(
                    task.id,
                    f"Failed to uninstall {region_id}.",
                )
            self.update_status_bar(f"Failed to uninstall {region_id}")
            if button:
                button.setText("Uninstall")

        # Clean up worker
        if region_id in self.uninstall_workers:
            try:
                self.uninstall_workers[region_id].wait()
                self.uninstall_workers[region_id].deleteLater()
            except Exception:
                pass
            del self.uninstall_workers[region_id]
        if region_id in self.download_workers:
            del self.download_workers[region_id]
        if region_id in self.add_seasons_workers:
            try:
                self.add_seasons_workers[region_id].wait()
                self.add_seasons_workers[region_id].deleteLater()
            except Exception:
                pass
            del self.add_seasons_workers[region_id]

        if region_id in self.restore_default_dsfs_workers:
            try:
                self.restore_default_dsfs_workers[region_id].wait()
                self.restore_default_dsfs_workers[region_id].deleteLater()
            except Exception:
                pass
            del self.restore_default_dsfs_workers[region_id]

    def on_download_progress(self, region_id, progress_data):
        """Update download progress.

        Handles both aggregated progress (from ProgressAggregator, with
        'aggregate_MBps' / 'active_downloads' keys) and legacy per-file
        progress (with 'pcnt_done' / 'MBps' keys).
        """
        # Throttle UI updates to avoid freezing
        if not hasattr(self, '_last_ui_progress'):
            self._last_ui_progress = {}
        last = self._last_ui_progress.get(region_id, 0)
        now = time.time()
        if now - last < 0.1:
            return
        self._last_ui_progress[region_id] = now

        progress_current = self.findChild(QProgressBar, f"progress-current-{region_id}")
        progress_overall = self.findChild(QProgressBar, f"progress-overall-{region_id}")

        stage = progress_data.get('stage')
        task_id = f"scenery-install:{region_id}"
        if stage == 'verify':
            verify_progress = float(progress_data.get('verify_pcnt', 0) or 0)
            self.task_manager.update_task(
                task_id,
                stage=progress_data.get("status", "Installing"),
                progress=verify_progress,
                cancellable=False,
            )
            if progress_current:
                progress_current.setVisible(False)
            if progress_overall:
                progress_overall.setVisible(True)
                progress_overall.setValue(int(progress_data.get('verify_pcnt', 0)))
            button = self.findChild(QPushButton, f"scenery-{region_id}")
            if button:
                button.setText("Installing...")
            status = progress_data.get('status', 'Installing...')
            self.update_status_bar(f"{region_id}: {status}")
            return

        is_aggregate = 'aggregate_MBps' in progress_data
        overall_pcnt = progress_data.get('overall_pcnt', 0) or 0

        if is_aggregate:
            # Aggregated progress: hide the per-file bar, show only overall
            if progress_current:
                progress_current.setVisible(False)
            if progress_overall:
                progress_overall.setVisible(True)
                progress_overall.setValue(int(overall_pcnt))

            status = progress_data.get('status', 'Downloading...')
            task = self.task_manager.task(task_id)
            overall = float(overall_pcnt)
            total_bytes = task.bytes_total if task is not None else 0
            self.task_manager.update_task(
                task_id,
                stage=status,
                progress=overall,
                bytes_completed=int(total_bytes * overall / 100.0),
                rate=float(
                    progress_data.get("aggregate_MBps", 0) or 0
                ) * 1024 * 1024,
            )
            self.update_status_bar(f"{region_id}: {status}")
        else:
            # Legacy per-file progress (single-threaded fallback)
            pcnt_done = progress_data.get('pcnt_done', 0)
            files_done = progress_data.get('files_done')
            files_total = progress_data.get('files_total')

            if progress_current is not None:
                progress_current.setVisible(True)
                progress_current.setValue(int(pcnt_done))

            if progress_overall is not None:
                if overall_pcnt == 0 and files_done is not None and files_total:
                    try:
                        overall_pcnt = (float(files_done) / float(files_total)) * 100.0
                    except Exception:
                        overall_pcnt = 0
                progress_overall.setVisible(True)
                progress_overall.setValue(int(overall_pcnt))

            MBps = progress_data.get('MBps', 0)
            status = progress_data.get('status', 'Downloading...')
            if pcnt_done > 0:
                task = self.task_manager.task(task_id)
                total_bytes = task.bytes_total if task is not None else 0
                self.task_manager.update_task(
                    task_id,
                    stage=status,
                    progress=float(overall_pcnt or pcnt_done),
                    bytes_completed=int(
                        total_bytes * float(overall_pcnt or pcnt_done) / 100.0
                    ),
                    rate=float(MBps or 0) * 1024 * 1024,
                )
                self.update_status_bar(
                    f"{region_id}: {pcnt_done:.1f}% ({MBps:.1f} MB/s)"
                )
            else:
                self.update_status_bar(f"{region_id}: {status}")

    def on_download_finished(self, region_id, success):
        """Handle download completion"""
        button = self.findChild(QPushButton, f"scenery-{region_id}")
        progress_current = self.findChild(QProgressBar, f"progress-current-{region_id}")
        progress_overall = self.findChild(QProgressBar, f"progress-overall-{region_id}")

        if success:
            self.task_manager.complete_task(
                f"scenery-install:{region_id}",
                stage="Installed",
            )
            if button:
                button.setVisible(False)
            if progress_current:
                progress_current.setVisible(False)
            if progress_overall:
                progress_overall.setVisible(False)
            self.update_status_bar(f"Successfully installed {region_id}")
            # Refresh the scenery list
            self.refresh_scenery_list()
        else:
            task = self.task_manager.task(
                f"scenery-install:{region_id}"
            )
            if task is not None and task.state != TaskState.FAILED:
                self.task_manager.fail_task(
                    task.id,
                    f"Failed to install {region_id}.",
                )
            if button:
                button.setText("Retry?")
                button.setEnabled(True)
            if progress_current:
                progress_current.setVisible(False)
            if progress_overall:
                progress_overall.setVisible(False)
            self.update_status_bar(f"Failed to install {region_id}")

        # Clean up worker
        if region_id in self.download_workers:
            del self.download_workers[region_id]

    def on_download_error(self, region_id, error_msg):
        """Handle download error"""
        self.task_manager.fail_task(
            f"scenery-install:{region_id}",
            error_msg,
        )
        self.show_error.emit(f"Failed to install {region_id}:\n{error_msg}")
        self.on_download_finished(region_id, False)

    @staticmethod
    def _config_flag(section, key, default):
        """A boolean setting, whether the config holds it as text or bool."""
        value = getattr(section, key, default)
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes", "on")
        return bool(value)

    def _chunk_store_setting_changed(self):
        """Packed imagery turned on or off: stop or start the conversion.

        While a flight runs the conversion is paused anyway, and it is
        configured again after the flight. Otherwise a conversion must not
        go on moving files into a store that is no longer used.
        """
        if getattr(self, "running", False):
            return
        stop = getattr(self, "_stop_chunk_converter", None)
        start = getattr(self, "_start_chunk_converter", None)
        if stop is None or start is None:
            return
        try:
            stop()
            start()
        except Exception as exc:
            log.warning("Could not apply the packed imagery setting: %s", exc)

    def save_config(self, persist=True, refresh_scenery=True):
        """Copy UI values to config, optionally persisting them to disk."""
        self.ready.clear()
        self._changed_live_waits = []

        # Save paths
        self.cfg.paths.scenery_path = self.scenery_path_edit.text()
        self.cfg.paths.xplane_path = self.xplane_path_edit.text()
        self.cfg.paths.cache_dir = self.cache_dir_edit.text()
        self.cfg.paths.long_term_cache_dir = self.lt_cache_dir_edit.text()
        self.cfg.paths.download_dir = self.download_dir_edit.text()

        # Save options
        self.cfg.general.showconfig = self.showconfig_check.isChecked()
        self.cfg.autoortho.maptype_override = self.maptype_combo.currentText()
        if self.cfg.autoortho.simheaven_compat != self.simheaven_compat_check.isChecked():
            self.cfg.autoortho.simheaven_compat = self.simheaven_compat_check.isChecked()
            self.simheaven_config_changed_session = True

        self.cfg.cache.auto_clean_cache = self.auto_clean_cache_check.isChecked()
        if hasattr(self, "chunk_store_check"):
            chunk_store_was = self._config_flag(self.cfg.cache, "chunk_store", True)
            self.cfg.cache.chunk_store = self.chunk_store_check.isChecked()
            if chunk_store_was != self.cfg.cache.chunk_store:
                self._chunk_store_setting_changed()
        self.cfg.autoortho.using_custom_tiles = self.using_custom_tiles_check.isChecked()

        # Windows specific
        if self.system == 'windows' and hasattr(self, 'winfsp_check'):
            self.cfg.windows.prefer_winfsp = self.winfsp_check.isChecked()

        # Save Settings tab values
        if hasattr(self, "photo_settings"):
            for key, value in self.photo_settings.snapshot():
                self.cfg.set_value("photogrammetry", key, value)
        if hasattr(self, 'file_cache_slider'):
            # Cache settings
            self.cfg.cache.file_cache_size = str(
                self.file_cache_slider.value()
            )
            self.cfg.cache.cache_mem_limit = str(
                self.mem_cache_slider.value()
            )
            if hasattr(self, "limits_editor"):
                limit_values = self.limits_editor.values()
                self.cfg.limits.ram_gb = limit_values["ram_gb"]
                self.cfg.limits.vram_gb = limit_values["vram_gb"]
                self.cfg.limits.bandwidth_mbps = limit_values["bandwidth_mbps"]
                self.cfg.limits.cpu_cores = limit_values["cpu_cores"]
            if hasattr(self, "protect_sim_fps_check"):
                self.cfg.limits.protect_sim_fps = str(
                    self.protect_sim_fps_check.isChecked()
                )
            if hasattr(self, "allow_texture_cap_check"):
                self.cfg.governor.allow_texture_cap = str(
                    self.allow_texture_cap_check.isChecked()
                )
            if hasattr(self, "tuning_page"):
                self.cfg.governor.mode = (
                    self.tuning_page.mode_combo.currentData() or "auto"
                )

            # AutoOrtho settings
            self.cfg.autoortho.max_zoom_near_airports = str(self.max_zoom_near_airports_slider.value())
            self.cfg.autoortho.max_zoom = str(self.max_zoom_slider.value())
            
            # Dynamic zoom settings
            zoom_mode = "dynamic" if self.max_zoom_mode_combo.currentText() == "Dynamic" else "fixed"
            self.cfg.autoortho.max_zoom_mode = zoom_mode
            if hasattr(self, '_dynamic_zoom_manager'):
                self.cfg.autoortho.dynamic_zoom_steps = self._dynamic_zoom_manager.save_to_config()
            
            # Reset buffer pool so it will be recreated with correct size for new zoom settings
            try:
                from getortho import reset_dds_buffer_pool
                reset_dds_buffer_pool()
            except ImportError:
                pass  # Module not loaded yet, pool will be created correctly on first use
            
            policy_combo = getattr(self, "texture_wait_policy_combo", None)
            if policy_combo is not None:
                policy = wait_policy.normalize(policy_combo.currentData())
                before = wait_policy.normalize(
                    getattr(self.cfg.streaming, "texture_wait_policy", None)
                )
                self.cfg.streaming.texture_wait_policy = policy
                if policy != before:
                    self._changed_live_waits.append("streaming.texture_wait_policy")
            # Waits (the [streaming] bands): published live when changed.
            for key, slider in (
                ("band_max_wait_seconds", self.band_wait_slider),
                ("near_wait_seconds", self.near_wait_slider),
            ):
                try:
                    before = float(getattr(self.cfg.streaming, key))
                except (TypeError, ValueError):
                    before = None
                # A value between whole seconds (from the Expert table) is
                # kept unless the slider moved.
                if before is None or int(round(before)) != slider.value():
                    setattr(self.cfg.streaming, key, str(float(slider.value())))
                    self._changed_live_waits.append(f"streaming.{key}")
            self.cfg.autoortho.fallback_level = self._fallback_index_to_str(
                self.fallback_level_combo.currentIndex()
            )
            self.cfg.autoortho.fallback_extends_budget = self.fallback_extends_budget_check.isChecked()
            self.cfg.autoortho.fallback_timeout = str(
                self.fallback_timeout_slider.value()
            )
            self.cfg.autoortho.native_partial_allow_incomplete = (
                self.native_partial_allow_incomplete_check.isChecked()
            )
            self.cfg.autoortho.persist_partial_dds_cache = (
                self.persist_partial_dds_cache_check.isChecked()
            )
            self.cfg.streaming.native_direct_reads = (
                self.native_direct_reads_check.isChecked()
            )
            self.cfg.streaming.native_open = self.native_open_check.isChecked()
            self.cfg.streaming.partial_direct_reads = (
                self.partial_direct_reads_check.isChecked()
            )
            self.cfg.streaming.build_ahead_levels = (
                self.build_ahead_levels_check.isChecked()
            )
            self.cfg.autoortho.provider_broker_autoscale = (
                self.provider_broker_autoscale_check.isChecked()
            )
            
            # Prefetch settings
            self.cfg.autoortho.prefetch_enabled = self.prefetch_enabled_check.isChecked()
            self.cfg.autoortho.prefetch_quality_mode = (
                self.prefetch_quality_mode_combo.currentData()
            )
            self.cfg.autoortho.prefetch_quality_grace_sec = str(
                self.prefetch_quality_grace_spinbox.value()
            )
            self.cfg.autoortho.strict_target_deadline_sec = str(
                self.strict_target_deadline_spinbox.value()
            )
            # Slider value 61 = Unlimited, save as 0 to config
            lookahead_val = self.prefetch_lookahead_slider.value()
            self.cfg.autoortho.prefetch_lookahead = str(
                0 if lookahead_val == 61 else lookahead_val
            )
            self.cfg.autoortho.prefetch_interval = str(
                self.prefetch_interval_slider.value() / 10.0
            )
            self.cfg.autoortho.prefetch_max_chunks = str(
                self.prefetch_max_chunks_slider.value()
            )
            self.cfg.autoortho.prefetch_admission_burst = str(
                self.prefetch_admission_burst_spinbox.value()
            )
            self.cfg.autoortho.prefetch_radius_nm = str(
                self.prefetch_radius_slider.value()
            )
            
            # Predictive DDS settings
            self.cfg.autoortho.predictive_dds_enabled = (
                self.prefetch_enabled_check.isChecked()
                and self.predictive_dds_enabled_check.isChecked()
            )
            self.cfg.autoortho.predictive_dds_build_interval_ms = str(
                self.predictive_interval_slider.value()
            )
            self.cfg.autoortho.background_builder_workers = str(
                self.background_workers_slider.value()
            )
            self.cfg.autoortho.live_builder_concurrency = str(
                self.live_concurrency_slider.value()
            )
            self.cfg.autoortho.predictive_dds_use_fallbacks = self.predictive_use_fallbacks_check.isChecked()
            
            # Native pipeline settings
            self.cfg.autoortho.pipeline_mode = self.pipeline_mode_combo.currentText()
            self.cfg.autoortho.buffer_pool_size = str(self.buffer_pool_slider.value())

            self.cfg.autoortho.fetch_threads = str(
                self.fetch_threads_spinbox.value()
            )
            self.cfg.autoortho.provider_max_in_flight = str(
                self.provider_inflight_spinbox.value()
            )
            self.cfg.autoortho.provider_max_connections = str(
                self.provider_connections_spinbox.value()
            )
            self.cfg.autoortho.download_dispatch_workers = str(
                self.download_dispatch_workers_spinbox.value()
            )
            self.cfg.autoortho.provider_queue_timeout = str(
                self.provider_queue_timeout_spinbox.value()
            )
            self.cfg.autoortho.provider_adaptive_concurrency = (
                self.provider_adaptive_check.isChecked()
            )
            self.cfg.autoortho.provider_adaptive_controller_v2 = (
                self.provider_controller_v2_check.isChecked()
            )
            self.cfg.autoortho.provider_origin_initial_concurrency = str(
                self.provider_initial_concurrency_spinbox.value()
            )
            self.cfg.autoortho.provider_origin_decrease_factor = str(
                self.provider_decrease_factor_spinbox.value()
            )
            self.cfg.autoortho.provider_origin_cooldown_seconds = str(
                self.provider_cooldown_spinbox.value()
            )
            self.cfg.autoortho.live_tile_admission = str(
                self.live_tile_admission_spinbox.value()
            )
            self.cfg.autoortho.tile_image_cache_mb = str(
                self.tile_image_cache_mb_spinbox.value()
            )
            self.cfg.autoortho.missing_color = [self.missing_color.red(),
                                                self.missing_color.green(),
                                                self.missing_color.blue()]

            # DDS settings
            if not self.system == "darwin":
                self.cfg.pydds.compressor = self.compressor_combo.currentText()
            self.cfg.pydds.format = self.format_combo.currentText()

            # General settings
            self.cfg.general.gui = self.gui_check.isChecked()
            self.cfg.general.hide = self.hide_check.isChecked()
            self.cfg.general.update_check = self.update_check_check.isChecked()
            self.cfg.general.update_channel = self._update_channel_value()
            self.cfg.general.update_auto_download = (
                self.update_auto_download_check.isChecked()
            )
            self.cfg.general.console_log_level = self.console_log_level_combo.currentText()
            self.cfg.general.file_log_level = self.file_log_level_combo.currentText()

            # Performance diagnostics settings
            self.cfg.diagnostics.performance_profiling = (
                self.performance_profiling_check.isChecked()
            )
            self.cfg.diagnostics.sample_interval_seconds = str(
                self.performance_sample_interval_spin.value()
            )
            self.cfg.diagnostics.checkpoint_interval_seconds = str(
                self.performance_checkpoint_interval_spin.value()
            )
            self.cfg.diagnostics.python_allocation_tracing = (
                self.python_allocation_tracing_check.isChecked()
            )

            # Scenery settings
            self.cfg.scenery.noclean = self.noclean_check.isChecked()
            self.dl.noclean = self.cfg.scenery.noclean
            self.cfg.scenery.max_download_workers = self.max_download_workers_spin.value()
            self.cfg.scenery.storage_safety_margin_gb = str(
                self.storage_safety_margin_spin.value()
            )

            # FUSE settings
            self.cfg.fuse.threading = self.threading_check.isChecked()

            # Flight data settings
            self.cfg.flightdata.webui_port = str(
                self.webui_port_edit.text()
            )
            self.cfg.flightdata.xplane_udp_port = str(
                self.xplane_udp_port_edit.text()
            )

            # Seasons settings
            self.cfg.seasons.enabled = self.seasons_enabled_check.isChecked()
            self.cfg.seasons.compress_dsf = self.compress_dsf_check.isChecked()
            self.cfg.seasons.seasons_convert_workers = str(self.seasons_convert_workers_slider.value())
            self.cfg.seasons.spr_saturation = str(self.spr_sat_slider.value())
            self.cfg.seasons.sum_saturation = str(self.sum_sat_slider.value())
            self.cfg.seasons.fal_saturation = str(self.fal_sat_slider.value())
            self.cfg.seasons.win_saturation = str(self.win_sat_slider.value())

            # Night exclusion settings (sun-position based)
            if hasattr(self, 'time_exclusion_enabled_check'):
                self.cfg.time_exclusion.enabled = self.time_exclusion_enabled_check.isChecked()
            if hasattr(self, 'time_exclusion_default_check'):
                self.cfg.time_exclusion.default_to_exclusion = self.time_exclusion_default_check.isChecked()
            if hasattr(self, 'sun_night_threshold_spin'):
                self.cfg.time_exclusion.sun_night_threshold = self.sun_night_threshold_spin.value()
            if hasattr(self, 'sun_day_threshold_spin'):
                self.cfg.time_exclusion.sun_day_threshold = self.sun_day_threshold_spin.value()

        # SimBrief settings
        if hasattr(self.cfg, 'simbrief'):
            if hasattr(self, 'simbrief_userid_edit'):
                self.cfg.simbrief.userid = self.simbrief_userid_edit.text().strip()
            if hasattr(self, 'simbrief_use_flight_data_check'):
                self.cfg.simbrief.use_flight_data = self.simbrief_use_flight_data_check.isChecked()

        if persist:
            # Expert-table edits apply last: the keys it may edit have no
            # other control, so nothing above overwrites them.
            expert_page = getattr(self, "expert_settings_page", None)
            live_edits = tuple(self._changed_live_waits)
            if expert_page is not None:
                live_edits += tuple(
                    name for name, _value in self._expert_pending_split()[0]
                )
                expert_page.apply_to(self.cfg)
            if not self._persist_configuration(notify=True):
                self.ready.set()
                return False
            if expert_page is not None:
                expert_page.mark_saved()
            # min_zoom is edited in the Expert table; keep the hidden slider
            # that bounds the maximum zoom in step with it.
            self.min_zoom_slider.blockSignals(True)
            self.min_zoom_slider.setValue(int(self.cfg.autoortho.min_zoom))
            self.min_zoom_label.setText(str(self.cfg.autoortho.min_zoom))
            self.min_zoom_slider.blockSignals(False)
            self._refresh_resource_readiness()
            self._apply_limits_live()
            self._apply_expert_live(live_edits)
            # Auto-tuning just turned on, or a setting was set by hand.
            self._refresh_pinned_tuning_notice()
            service = getattr(self, "governor_service", None)
            if service is not None:
                service.set_mode(str(self.cfg.governor.mode))
                if hasattr(self, "protect_sim_fps_check"):
                    service.governor.protect_sim_fps = (
                        self.protect_sim_fps_check.isChecked()
                    )
                if hasattr(self, "allow_texture_cap_check"):
                    service.set_texture_cap_allowed(
                        self.allow_texture_cap_check.isChecked()
                    )
        else:
            self.cfg.set_config()
            self.cfg.refresh_derived_paths(create_missing=False)
        self.ready.set()
        if refresh_scenery:
            self.refresh_scenery()
        return True

    def preflight_mount_check_and_prompt(self):
        """Confirm cleanup of lingering mounts without blocking the UI."""
        lingering = []
        for scenery in self.cfg.scenery_mounts:
            mount = scenery.get("mount")
            if mount and safe_ismount(mount):
                lingering.append(mount)
        if not lingering:
            return []

        msg = (
            "Previous AutoOrtho mounts are still active:\n\n"
            + "\n".join(lingering)
            + "\n\nStop these mounts before starting?"
        )
        reply = QMessageBox.question(
            self,
            "Existing Mounts Detected",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return None
        return lingering

    def cleanup_lingering_mounts(self, lingering):
        """Unmount stale mountpoints from the mount-control worker thread."""
        import subprocess as _sp

        for mount in lingering:
            if safe_ismount(mount):
                if system_type == "darwin":
                    _sp.run(
                        ["diskutil", "unmount", "force", mount],
                        check=False,
                        stdout=_sp.DEVNULL,
                        stderr=_sp.DEVNULL,
                    )
                elif system_type == "linux":
                    command = (
                        ["fusermount", "-u", "-z", mount]
                        if shutil.which("fusermount")
                        else ["umount", "-l", mount]
                    )
                    _sp.run(
                        command,
                        check=False,
                        stdout=_sp.DEVNULL,
                        stderr=_sp.DEVNULL,
                    )
                elif system_type == "windows":
                    try:
                        from autoortho import winsetup
                    except ImportError:
                        import winsetup
                    winsetup.force_unmount(mount)

            if not safe_ismount(mount):
                cleanup_mountpoint(mount)

        deadline = time.time() + 10
        while time.time() < deadline:
            if not any(safe_ismount(path) for path in lingering):
                log.info("All lingering mounts cleaned up successfully")
                return
            time.sleep(0.3)

        remaining = [
            path for path in lingering if safe_ismount(path)
        ]
        raise RuntimeError(
            "These mounts could not be stopped automatically:\n"
            + "\n".join(remaining)
        )

    def on_using_custom_tiles_check(self, state):
        """Handle using custom tiles check"""
        snapshot = (
            self._snapshot_settings()
            if self._settings_tracking_ready
            else None
        )
        if not state: 
            if self.cfg.autoortho.using_custom_tiles and int(self.cfg.autoortho.max_zoom) > 17:
                log.info("Max zoom being capped to 17 after custom tiles disabled")
                self.cfg.autoortho.max_zoom = 17
                if snapshot is not None:
                    snapshot["max_zoom_slider"] = min(
                        17,
                        int(snapshot.get("max_zoom_slider", 17)),
                    )
            self.cfg.autoortho.using_custom_tiles = False
        else:
            self.cfg.autoortho.using_custom_tiles = True

        if self.phase3_active:
            self.max_zoom_slider.setMaximum(19 if state else 17)
            if not state and self.max_zoom_slider.value() > 17:
                self.max_zoom_slider.setValue(17)
            self._update_zoom_mode_visibility()
            self._on_settings_control_changed()
        else:
            self.refresh_settings_tab()
            if snapshot is not None:
                self._restore_settings_snapshot(snapshot)
                self.settings_session.observe(self._snapshot_settings())
        self._update_buffer_pool_label()

    def apply_simheaven_compat(self, use_simheaven_overlay=False):
        """
        Modify scenery_packs.ini to enable/disable AutoOrtho overlays based on SimHeaven compatibility
        
        Args:
            use_simheaven_overlay (bool): If True, disable AutoOrtho overlays (for SimHeaven compatibility)
                                        If False, enable AutoOrtho overlays (normal mode)
        """
        if use_simheaven_overlay:
            log.info("Applying SimHeaven compatibility overlay - disabling AutoOrtho overlays.")
        else:
            log.info("Applying included overlay - enabling AutoOrtho overlays.")
        
        # Get the scenery_packs.ini file path
        xplane_path = self.cfg.paths.xplane_path
        if not xplane_path:
            log.warning("X-Plane path not configured. Cannot modify scenery_packs.ini")
            return
        
        scenery_packs_path = os.path.join(xplane_path, "Custom Scenery", "scenery_packs.ini")
        
        if not os.path.exists(scenery_packs_path):
            log.warning(f"scenery_packs.ini not found at {scenery_packs_path}")
            return
        
        try:
            # Read the current content
            with open(scenery_packs_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            
            overlay_pattern = "Custom Scenery/yAutoOrtho_Overlays/"
            simheaven_overlay_pattern_xp11 = "Custom Scenery/simHeaven_X-{region_id}"
            simheaven_overlay_pattern_xp12 = "Custom Scenery/simHeaven_X-World_{region_id}"
            
            # First, check if SimHeaven overlay pattern exists
            simheaven_found_required_libs = {x: False for x in self.installed_packages}
            missing_simheaven_libs = []
            for line in lines:
                line_stripped = line.strip()
                for region_id in self.installed_packages:
                    simheaven_region = map_kubilus_region_to_simheaven_region(region_id)
                    if simheaven_overlay_pattern_xp11.format(region_id=simheaven_region) in line_stripped or simheaven_overlay_pattern_xp12.format(region_id=simheaven_region) in line_stripped:
                        simheaven_found_required_libs[region_id] = True
                        log.info(f"Found SimHeaven overlay entry: {line_stripped}")
                        continue

            for region_id, found in simheaven_found_required_libs.items():
                if not found:
                    simheaven_region = map_kubilus_region_to_simheaven_region(region_id)
                    missing_simheaven_libs.append(simheaven_region)
                    log.error(f"SimHeaven overlay entry not found for {region_id}")

            missing_simheaven_libs = set(missing_simheaven_libs) # Remove duplicates
            if missing_simheaven_libs:
                log.info("Required SimHeaven packages missing in scenery_packs.ini - skipping AutoOrtho overlay modifications")
                QMessageBox.information(
                    self,
                    "SimHeaven Compatibility",
                    "Missing SimHeaven scenery in scenery_packs.ini - skipping AutoOrtho overlay modifications, make sure to install required SimHeaven scenery and run X-Plane once."
                    f"Missing SimHeaven Packages: {', '.join(missing_simheaven_libs)}"
                )
                return
            
            modified = False
            
            # Process each line to modify AutoOrtho overlays
            for i, line in enumerate(lines):
                line_stripped = line.strip()
                
                if use_simheaven_overlay:
                    # Disable AutoOrtho overlays (for SimHeaven compatibility)
                    if line_stripped.startswith("SCENERY_PACK ") and overlay_pattern in line_stripped:
                        lines[i] = line.replace("SCENERY_PACK ", "SCENERY_PACK_DISABLED ", 1)
                        modified = True
                        log.info(f"Disabled AutoOrtho overlay: {line_stripped}")
                else:
                    # Enable AutoOrtho overlays (normal mode)
                    if line_stripped.startswith("SCENERY_PACK_DISABLED ") and overlay_pattern in line_stripped:
                        lines[i] = line.replace("SCENERY_PACK_DISABLED ", "SCENERY_PACK ", 1)
                        modified = True
                        log.info(f"Enabled AutoOrtho overlay: {line_stripped}")
            
            # Write back the modified content if changes were made
            if modified:
                with open(scenery_packs_path, 'w', encoding='utf-8') as f:
                    f.writelines(lines)
                log.info(f"Successfully updated scenery_packs.ini at {scenery_packs_path}")
            else:
                log.info("No AutoOrtho overlay found in scenery_packs.ini - skipping AutoOrtho overlay modifications")
                if not use_simheaven_overlay:
                    QMessageBox.information(
                        self,
                        "SimHeaven Compatibility",
                        "No AutoOrtho overlay entry found in scenery_packs.ini, therefore it was not activated.\n"
                        "If not using any external overlays, make sure to install AutoOrthoOverlays scenery and run X-Plane once."
                    )
                
        except Exception as e:
            log.error(f"Failed to modify scenery_packs.ini: {e}")
            raise

    def refresh_scenery(self):
        """Refresh scenery data"""
        self.dl.regions = {}
        self.dl.extract_dir = self.cfg.paths.scenery_path
        self.dl.download_dir = self.cfg.paths.download_dir
        if self.simheaven_config_changed_session:
            self.apply_simheaven_compat(self.cfg.autoortho.simheaven_compat)
            self.simheaven_config_changed_session = False

        
        self.refresh_scenery_list()

    # -- software updates ------------------------------------------------
    #
    # States of the header banner (self._update_ui_state):
    #   "offer"        a newer release exists ("Update Now" / "View release")
    #   "downloading"  UpdatePrepareWorker is downloading and unpacking
    #   "ready"        verified and staged; "Restart Now" hands over to the
    #                  update helper, which runs once AutoOrtho has quit

    def _parse_version(self, text):
        """Extract and parse a semantic version from arbitrary text.
        Returns packaging.version.Version or None if not found.
        """
        return parse_update_version(text)

    def _get_update_manager(self):
        if self._update_manager is None:
            self._update_manager = UpdateManager()
        return self._update_manager

    def _update_channel_value(self):
        combo = getattr(self, "update_channel_combo", None)
        if combo is None:
            return normalize_channel(
                getattr(self.cfg.general, "update_channel", CHANNEL_STABLE)
            )
        return CHANNEL_RC if combo.currentIndex() == 1 else CHANNEL_STABLE

    def _build_updates_settings_group(self):
        group = QGroupBox("Software Updates")
        self.updates_settings_group = group
        layout = QVBoxLayout(group)

        self.update_check_check = QCheckBox(
            "Check for a new AutoOrtho version when AutoOrtho starts"
        )
        self.update_check_check.setObjectName("update_check")
        self.update_check_check.setChecked(
            bool(getattr(self.cfg.general, "update_check", True))
        )
        self.update_check_check.setToolTip(
            "Ask GitHub for a newer release a moment after AutoOrtho starts.\n"
            "Check for Updates in the ⋮ menu works either way."
        )
        layout.addWidget(self.update_check_check)

        channel_row = QHBoxLayout()
        channel_label = QLabel("Versions to offer:")
        self.update_channel_combo = QComboBox()
        self.update_channel_combo.setObjectName("update_channel")
        self.update_channel_combo.setFocusPolicy(Qt.StrongFocus)
        self.update_channel_combo.addItems(
            ["Stable releases", "Release candidates"]
        )
        self.update_channel_combo.setAccessibleName("Versions to offer")
        self.update_channel_combo.setCurrentIndex(
            1
            if normalize_channel(
                getattr(self.cfg.general, "update_channel", CHANNEL_STABLE)
            ) == CHANNEL_RC
            else 0
        )
        self.update_channel_combo.setToolTip(
            "Release candidates are test builds of the next version, made "
            "before it is released.\nThey get fixes sooner but may have "
            "problems the stable release will not."
        )
        channel_label.setBuddy(self.update_channel_combo)
        channel_row.addWidget(channel_label)
        channel_row.addWidget(self.update_channel_combo)
        channel_row.addStretch()
        layout.addLayout(channel_row)

        self.update_auto_download_check = QCheckBox(
            "Download new versions in the background"
        )
        self.update_auto_download_check.setObjectName("update_auto_download")
        self.update_auto_download_check.setChecked(
            bool(getattr(self.cfg.general, "update_auto_download", False))
        )
        self.update_auto_download_check.setToolTip(
            "Download and check a new version as soon as it is found, so it "
            "is ready to install.\nNothing is installed until you choose "
            "Restart Now."
        )
        layout.addWidget(self.update_auto_download_check)

        self.update_install_label = QLabel("")
        self.update_install_label.setWordWrap(True)
        self.update_install_label.setProperty("textRole", "secondary")
        layout.addWidget(self.update_install_label)

        button_row = QHBoxLayout()
        self.update_check_now_button = QPushButton("Check Now")
        self.update_check_now_button.clicked.connect(
            lambda: self.start_update_check(manual=True)
        )
        self.update_rollback_button = QPushButton("Go Back to Previous Version")
        self.update_rollback_button.setVisible(False)
        self.update_rollback_button.clicked.connect(self._confirm_update_rollback)
        button_row.addWidget(self.update_check_now_button)
        button_row.addWidget(self.update_rollback_button)
        button_row.addStretch()
        layout.addLayout(button_row)

        self.settings_layout.addWidget(group)
        self._refresh_updates_settings()

    def _refresh_updates_settings(self):
        label = getattr(self, "update_install_label", None)
        if label is None:
            return
        try:
            manager = self._get_update_manager()
        except Exception:
            log.exception("Could not inspect this install for updates")
            label.setText("AutoOrtho could not tell how it was installed.")
            self.update_rollback_button.setVisible(False)
            return
        install = manager.install
        if not install.can_self_update:
            label.setText(
                f"{install.unsupported_reason} New versions open their "
                "release page instead."
            )
        elif install.kind == KIND_NSIS:
            label.setText(
                "New versions install with the AutoOrtho installer. Windows "
                "may ask for administrator rights."
            )
        else:
            label.setText(
                "New versions install in place. The previous version is kept "
                "so you can go back to it."
            )
        target = manager.rollback_target()
        if target is None:
            self.update_rollback_button.setVisible(False)
        else:
            self.update_rollback_button.setText(f"Go Back to {target[1]}")
            self.update_rollback_button.setAccessibleName(
                f"Go back to AutoOrtho {target[1]}"
            )
            self.update_rollback_button.setVisible(True)

    def _run_update_startup(self):
        """Report what the update helper did and tidy the updates folder.

        Runs once the window is up: for an update that just finished, this
        is what tells the helper the new version starts properly.
        """
        if not getattr(sys, "frozen", False):
            return  # source runs are never started by the update helper
        try:
            report = self._get_update_manager().startup(__version__)
        except Exception:
            log.exception("Update startup check failed")
            return
        started = report.started
        if started:
            if started.get("rollback"):
                title = f"Went back to AutoOrtho {__version__}"
            else:
                title = f"Updated to AutoOrtho {__version__}"
            log.info(title)
            self.task_manager.create_task(
                "update-installed",
                TaskType.UPDATE,
                title,
                stage="Installed",
            )
            self.task_manager.complete_task("update-installed", stage="Installed")
            self.update_status_bar(title)
        result = report.result
        if result and result.get("status") != "success":
            message = str(result.get("message") or "The update did not finish.")
            log.warning("Update helper reported: %s", message)
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("AutoOrtho Update")
            box.setText(message)
            box.setInformativeText(
                "Details are in ~/.autoortho-data/logs/updater.log."
            )
            box.setModal(False)
            box.show()
            self._update_result_box = box
        self._refresh_updates_settings()

    def start_update_check(self, manual=False):
        """Start background update check against GitHub releases"""
        if not manual and not getattr(self.cfg.general, "update_check", True):
            return
        worker = self._update_worker
        if worker is not None and worker.isRunning():
            return
        if manual and self._update_ui_state in ("downloading", "ready"):
            self._show_update_banner()
            return
        self._update_check_manual = bool(manual)
        current = self._parse_version(__version__)
        if current is None:
            if manual:
                self.update_status_bar(
                    "AutoOrtho cannot tell which version this is, so it "
                    "cannot check for updates."
                )
            return
        try:
            self._update_worker = UpdateCheckWorker(
                self._get_update_manager(),
                normalize_channel(
                    getattr(self.cfg.general, "update_channel", CHANNEL_STABLE)
                ),
                current,
            )
            self.task_manager.create_task(
                "update-check",
                TaskType.UPDATE,
                "Check for AutoOrtho updates",
                stage="Contacting GitHub",
                cancellable=True,
                cancel_callback=self._update_worker.cancel,
                retry_callback=lambda: self.start_update_check(manual=True),
            )
            self._update_worker.result.connect(self.on_update_check_result)
            self._update_worker.error.connect(self.on_update_check_error)
            self._update_worker.finished.connect(
                self.on_update_check_finished
            )
            self._update_worker.start()
        except Exception as exc:
            log.exception("Failed to start update check")
            if self._update_check_manual:
                self.task_manager.fail_task("update-check", str(exc))
            else:
                self.task_manager.complete_task(
                    "update-check",
                    stage="Update check unavailable",
                )
                self.task_manager.dismiss_task("update-check")

    def on_update_check_result(self, offer):
        """Handle result from update check worker (an UpdateOffer or None)"""
        self.task_manager.complete_task(
            "update-check",
            stage=("Update available" if offer else "Up to date"),
        )
        try:
            if offer is None:
                if self._update_check_manual:
                    self.update_status_bar("AutoOrtho is up to date.")
                return
            tag = offer.version_text
            self._update_offer = offer
            self._latest_update_version = tag
            self._latest_update_url = offer.release.html_url or releases_page()
            dismissed = str(
                getattr(self.cfg.general, "dismissed_update_version", "")
            )
            # Older versions stored the normalized form (3.5.0rc1).
            if not self._update_check_manual and dismissed in (
                tag,
                str(offer.release.version),
            ):
                return
            if self._update_ui_state not in ("downloading", "ready"):
                self._update_ui_state = "offer"
            self._show_update_banner()
            if (
                offer.can_install
                and self._update_ui_state == "offer"
                and getattr(self.cfg.general, "update_auto_download", False)
            ):
                self._start_update_download()
        except Exception:
            log.exception("Failed to process update check result")

    def on_update_check_error(self, error):
        if self._update_check_manual:
            self.task_manager.fail_task("update-check", error)
        else:
            self.task_manager.complete_task(
                "update-check",
                stage="Update check unavailable",
            )
            self.task_manager.dismiss_task("update-check")

    def _show_update_banner(self, percent=None):
        offer = self._update_offer
        if offer is None:
            return
        tag = offer.version_text
        has_notes = bool(offer.release.notes.strip())
        state = self._update_ui_state
        if state == "downloading":
            progress = "" if percent is None else f" {percent}%"
            self.shell.set_update_banner(
                tag,
                f"⇣ Downloading AutoOrtho {tag}…{progress}",
                primary_label="Cancel",
                primary_accessible="Cancel the update download",
                show_notes=has_notes,
                remind_label="Hide",
                show_dismiss=False,
            )
        elif state == "ready":
            self.shell.set_update_banner(
                tag,
                f"✓ AutoOrtho {tag} is ready. AutoOrtho restarts to finish "
                "installing it.",
                primary_label="Restart Now",
                primary_accessible=f"Restart and install AutoOrtho {tag}",
                show_notes=has_notes,
                remind_label="Later",
                show_dismiss=False,
            )
        elif offer.can_install:
            self.shell.set_update_banner(
                tag,
                f"ⓘ AutoOrtho {tag} is available.",
                primary_label="Update Now",
                primary_accessible=f"Download and install AutoOrtho {tag}",
                show_notes=has_notes,
            )
        else:
            self.shell.set_update_banner(
                tag,
                f"ⓘ Update available: {tag}",
                primary_label="View release",
                primary_accessible="View update release",
                show_notes=has_notes,
                tooltip=offer.reason,
            )

    def _open_available_update(self):
        """The banner's main button; what it does depends on the state."""
        state = self._update_ui_state
        offer = self._update_offer
        if state == "downloading":
            worker = self._update_prepare_worker
            if worker is not None:
                worker.cancel()
            return
        if state == "ready":
            self._restart_to_update()
            return
        if offer is not None and offer.can_install:
            self._start_update_download()
            return
        if self._latest_update_url:
            webbrowser.open(self._latest_update_url)

    def _show_update_notes(self):
        offer = self._update_offer
        if offer is None:
            return
        dialog = ReleaseNotesDialog(
            f"AutoOrtho {offer.version_text}",
            offer.release.notes,
            offer.release.html_url or releases_page(),
            self,
        )
        dialog.exec()

    def _remind_update_later(self):
        self.shell.clear_update_available()

    def _dismiss_available_update(self):
        if self._latest_update_version:
            self.cfg.general.dismissed_update_version = (
                self._latest_update_version
            )
            self._persist_configuration()
        self.shell.clear_update_available()

    def on_update_check_finished(self):
        task = self.task_manager.task("update-check")
        if task is not None and task.state == TaskState.CANCELLING:
            self.task_manager.mark_cancelled("update-check")

    def _start_update_download(self):
        offer = self._update_offer
        worker = self._update_prepare_worker
        if offer is None or not offer.can_install:
            return
        if worker is not None and worker.isRunning():
            return
        tag = offer.version_text
        worker = UpdatePrepareWorker(self._get_update_manager(), offer)
        self._update_prepare_worker = worker
        self._update_progress_percent = None
        self.task_manager.create_task(
            "update-download",
            TaskType.UPDATE,
            f"Download AutoOrtho {tag}",
            stage="Downloading",
            cancellable=True,
            cancel_callback=worker.cancel,
            retry_callback=self._start_update_download,
        )
        worker.progress.connect(self._on_update_download_progress)
        worker.stage.connect(
            lambda stage: self.task_manager.update_task(
                "update-download", stage=stage
            )
        )
        worker.prepared.connect(self._on_update_prepared)
        worker.failed.connect(self._on_update_prepare_failed)
        worker.cancelled.connect(self._on_update_prepare_cancelled)
        self._update_ui_state = "downloading"
        self._show_update_banner()
        worker.start()

    def _on_update_download_progress(self, done, total):
        total = int(total or 0)
        done = int(done or 0)
        percent = int(100 * done / total) if total else 0
        self.task_manager.update_task(
            "update-download",
            progress=float(percent),
            bytes_completed=done,
            bytes_total=total,
        )
        if percent != self._update_progress_percent:
            self._update_progress_percent = percent
            if self.shell.header.update_banner.isVisible():
                self._show_update_banner(percent)

    def _on_update_prepared(self, prepared):
        self._prepared_update = prepared
        self._update_ui_state = "ready"
        self.task_manager.complete_task(
            "update-download",
            stage="Ready to install",
        )
        self._show_update_banner()
        self.update_status_bar(
            f"AutoOrtho {prepared.version_text} is ready to install."
        )

    def _on_update_prepare_failed(self, message):
        self._update_ui_state = "offer"
        self.task_manager.fail_task("update-download", message)
        self._show_update_banner()
        self.update_status_bar(f"The update could not be downloaded: {message}")

    def _on_update_prepare_cancelled(self):
        self._update_ui_state = "offer"
        self.task_manager.mark_cancelled("update-download")
        self._show_update_banner()

    def _confirm_update_rollback(self):
        manager = self._get_update_manager()
        target = manager.rollback_target()
        if target is None:
            self._refresh_updates_settings()
            return
        reply = QMessageBox.question(
            self,
            "Go Back to Previous Version?",
            f"AutoOrtho restarts as version {target[1]}, the version you "
            f"used before {__version__}.\n\nYour settings and scenery stay "
            "as they are.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            prepared = manager.prepare_rollback()
        except Exception as exc:
            self.display_error(f"AutoOrtho could not go back:\n{exc}")
            return
        self._restart_to_update(prepared)

    def _restart_to_update(self, prepared=None):
        """Quit (stopping streaming first) and let the helper install."""
        prepared = prepared or self._prepared_update
        if prepared is None:
            return
        if self.runtime_state in (RuntimeState.STARTING, RuntimeState.STOPPING):
            QMessageBox.information(
                self,
                "Operation In Progress",
                "Wait for the streaming operation to finish, then try again.",
            )
            return
        if self._has_active_ui_jobs():
            QMessageBox.warning(
                self,
                "Background Operation In Progress",
                "Wait for active scenery or cache operations to finish, then "
                "restart to install the update.",
            )
            return
        if self.runtime_state == RuntimeState.RUNNING:
            reply = QMessageBox.question(
                self,
                "Stop Streaming and Restart?",
                "AutoOrtho is streaming scenery. Stop streaming and restart "
                f"to install AutoOrtho {prepared.version_text}?\n\nIf X-Plane "
                "is running, it loses the scenery until AutoOrtho is back.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self._update_handover = prepared
        self._update_close_confirmed = True
        self.close()

    def _cancel_update_restart(self):
        """A quit for an update was stopped: forget the hand-over."""
        if self._update_handover is None and not self._update_close_confirmed:
            return
        self._update_handover = None
        self._update_close_confirmed = False
        self.update_status_bar(
            "The update was not installed. Choose Restart Now to try again."
        )

    def _launch_update_handover(self):
        """Last step of closing: start the helper that installs the update."""
        prepared = self._update_handover
        self._update_handover = None
        self._update_close_confirmed = False
        if prepared is None:
            return
        try:
            self._get_update_manager().hand_over(prepared)
        except Exception as exc:
            log.exception("Could not start the update helper")
            QMessageBox.critical(
                self,
                "Update Not Started",
                f"AutoOrtho could not start installing version "
                f"{prepared.version_text}:\n{exc}\n\nStart AutoOrtho again "
                "to keep using this version.",
            )


    def update_status_bar(self, message):
        """Update status bar message"""
        self.status_bar.showMessage(message)
        self.status_bar.setAccessibleDescription(message)
        log.info(message)

    def append_log(self, message):
        """Append message to log display"""
        if self.ui_log_handler is not None:
            self.ui_log_handler._append_text(message, logging.INFO)
        else:
            self.log_text.append(message)

    def display_error(self, message):
        """Display error message dialog"""
        announce_accessible(self.status_bar, message)
        QMessageBox.critical(self, "Error", message)

    def verify(self):
        """Validate current form values without saving or exiting."""
        self.warnings = []
        self.errors = []
        issues = validate_configuration(
            self._current_configuration_input(),
            scenery_mounts=self.cfg.scenery_mounts,
            require_installed_scenery=True,
        )
        self.warnings = [
            issue.message for issue in issues
            if issue.severity == ValidationSeverity.WARNING
        ]
        self.errors = [
            issue.message for issue in issues
            if issue.severity == ValidationSeverity.ERROR
        ]

        for warning in self.warnings:
            log.warning(warning)
        for error in self.errors:
            log.error(error)

        self._show_validation_issues(issues)
        if self.errors:
            return False
        if self.warnings:
            reply = QMessageBox.question(
                self,
                "Configuration Warnings",
                "\n".join(f"• {warning}" for warning in self.warnings)
                + "\n\nStart streaming anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            return reply == QMessageBox.StandardButton.Yes
        return True

    def clean_cache(
        self,
        cache_dir,
        size_gb,
        *,
        delete_imagery=False,
        cancel_event=None,
        progress_callback=None,
    ):
        """Clean the imagery share. Deletion requires an explicit scope.
        1. JPEGs (always delete all)
        2. Dynamic DDS (LRU eviction if still over budget)
        3. Delete-all only: terrain index, seasons index and temp files
        """
        emit_progress = progress_callback or self.status_update.emit
        emit_progress(
            f"Cleaning up cache_dir {cache_dir}. Please wait..."
        )

        try:
            target_bytes = size_gb * (1024 ** 3)

            # --- Phase 1: JPEGs ---
            jpeg_count = 0
            for entry in os.scandir(cache_dir):
                if cancel_event is not None and cancel_event.is_set():
                    return True, "Cache cleanup cancelled safely.", True
                if entry.is_file() and entry.name.lower().endswith(('.jpg', '.jpeg')):
                    try:
                        os.remove(entry.path)
                        jpeg_count += 1
                    except OSError:
                        pass
            jpeg_count += self._clear_chunk_store(cache_dir)
            emit_progress(f"Phase 1: Deleted {jpeg_count} JPEG files.")

            # --- Phase 2: DDS cache (LRU, only if still over target) ---
            dds_root = os.path.join(cache_dir, "dds_cache")
            if cancel_event is not None and cancel_event.is_set():
                return True, "Cache cleanup cancelled safely.", True
            if delete_imagery:
                if os.path.isdir(dds_root):
                    shutil.rmtree(dds_root, ignore_errors=True)
                    emit_progress("Phase 2: Deleted all DDS cache files.")
                # --- Phase 3: everything else AutoOrtho keeps in the cache
                # (terrain index, seasons index, interrupted temp files) ---
                _, failures = delete_all_cache_contents(cache_dir)
                if failures:
                    emit_progress(
                        f"Phase 3: {failures} cache entries could not be "
                        "deleted (in use?)."
                    )
                    return (
                        False,
                        f"{failures} cache entries could not be deleted. "
                        "Close any program using the cache folder and "
                        "try again.",
                        False,
                    )
                emit_progress("Phase 3: Deleted remaining cache files.")
            else:
                temp_count = remove_stale_temp_files(cache_dir, cancel_event)
                if temp_count:
                    emit_progress(
                        f"Removed {temp_count} leftover temporary files."
                    )
                try:
                    from autoortho.getortho import dynamic_dds_cache
                except ImportError:
                    dynamic_dds_cache = None
                if dynamic_dds_cache is not None:
                    usage = dynamic_dds_cache.get_disk_usage()
                    remaining_budget = target_bytes
                    if usage > remaining_budget:
                        excess = usage - int(remaining_budget * 0.9)
                        freed = dynamic_dds_cache.evict_lru(excess)
                        emit_progress(
                            f"Phase 2: Evicted {freed // (1024*1024)} MB from DDS cache.")
                    else:
                        emit_progress("Phase 2: DDS cache within budget.")
                else:
                    emit_progress("Phase 2: DDS cache not initialized, skipping.")

            emit_progress("Cache cleanup done.")
            return True, "Cache cleaning completed.", False
        except Exception as e:
            emit_progress(f"Cache cleanup error: {str(e)}")
            return False, str(e), False

    def _clear_chunk_store(self, cache_dir):
        """Empty the packed chunk store (cache cleanup). Returns rows removed.

        Runs after the chunk files were deleted, so no old-layout file is
        left to convert either.
        """
        stop = getattr(self, "_stop_chunk_converter", None)
        if stop is not None:
            stop()
        try:
            from autoortho import chunk_store
        except ImportError:
            import chunk_store
        try:
            store = chunk_store.store_for(cache_dir)
            if store is None:
                return 0
            count = sum(1 for _ in store.iter_chunks())
            store.clear()
            store.set_legacy_pending(False)
            chunk_store.close_all()
            return count
        except Exception as exc:
            log.warning("Could not clear the chunk store: %s", exc)
            return 0

    def clean_jpegs_only(
        self,
        cache_dir,
        *,
        cancel_event=None,
        progress_callback=None,
    ):
        """Clean only JPEG files from cache directory, leaving DDS cache untouched."""
        emit_progress = progress_callback or self.status_update.emit
        emit_progress(
            f"Cleaning JPEG files from {cache_dir}. Please wait..."
        )

        try:
            jpeg_count = 0
            for entry in os.scandir(cache_dir):
                if cancel_event is not None and cancel_event.is_set():
                    return True, "JPEG cleanup cancelled safely.", True
                if entry.is_file() and entry.name.lower().endswith(('.jpg', '.jpeg')):
                    os.remove(entry.path)
                    jpeg_count += 1
            jpeg_count += self._clear_chunk_store(cache_dir)

            if jpeg_count > 0:
                emit_progress(f"Deleted {jpeg_count} JPEG files.")
            else:
                emit_progress("No JPEG files found to delete.")
            
            emit_progress("JPEG cleanup done.")
            return True, "JPEG file cleaning completed.", False
        except Exception as e:
            emit_progress(f"JPEG cleanup error: {str(e)}")
            return False, str(e), False

    def _check_ortho_dir(self, path):
        """Check if orthophoto directory is valid"""
        ret = True
        if not sorted(pathlib.Path(path).glob("Earth nav data/*/*.dsf")):
            self.warnings.append(
                f"Orthophoto dir {path} seems wrong. "
                "This may cause issues."
            )
            ret = False
        return ret

    def _check_xplane_dir(self, path):
        """Check if X-Plane directory is valid"""
        if not os.path.isdir(path):
            self.errors.append(
                f"XPlane install directory '{path}' is not a directory."
            )
            return False

        if "Custom Scenery" not in os.listdir(path):
            self.errors.append(
                f"XPlane install directory '{path}' seems wrong."
            )
            return False

        return True

    def closeEvent(self, event):
        """Handle window close event without freezing UI during cache clean"""
        # If we're in the second pass (ready to close), just accept and exit
        if self._ready_to_close:
            panel = getattr(self, "connection_test_panel", None)
            if panel is not None:
                panel.stop()
            self._launch_update_handover()
            event.accept()
            return

        if self._hidden_to_tray:
            # A dialog parented to a hidden window can open out of sight
            # (macOS), leaving the quit stuck behind it.
            self._restore_from_tray()

        if self.runtime_state == RuntimeState.RUNNING:
            if self._update_close_confirmed:
                # "Restart Now" already asked to stop streaming.
                reply = QMessageBox.StandardButton.Yes
            else:
                reply = QMessageBox.question(
                    self,
                    "Stop Streaming and Quit?",
                    "AutoOrtho is currently streaming scenery.\n\n"
                    "Stop streaming and quit the application?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._close_after_stop = True
            self._request_stop_streaming()
            event.ignore()
            return

        if self.runtime_state in (
            RuntimeState.STARTING,
            RuntimeState.STOPPING,
        ):
            QMessageBox.information(
                self,
                "Operation In Progress",
                "Wait for the streaming operation to finish before quitting.",
            )
            self._cancel_update_restart()
            event.ignore()
            return

        if self._has_active_ui_jobs():
            QMessageBox.warning(
                self,
                "Background Operation In Progress",
                "Wait for active scenery or cache operations to finish before "
                "quitting. This prevents partial installations and cache damage.",
            )
            self._cancel_update_restart()
            event.ignore()
            return

        if not self._resolve_pending_settings(for_start=False):
            self._cancel_update_restart()
            event.ignore()
            return

        self._closing = True
        self._persist_shell_state()

        self.running = False

        for worker in self.install_preflight_workers.values():
            if worker.isRunning():
                worker.cancel()
                worker.wait(2000)
        self.install_preflight_workers.clear()

        for attribute in (
            "catalog_worker",
            "readiness_worker",
            "setup_inference_worker",
        ):
            worker = getattr(self, attribute, None)
            if worker is not None and worker.isRunning():
                worker.cancel()
                worker.wait(2000)
            setattr(self, attribute, None)
        if hasattr(self, "diagnostics_page"):
            self.diagnostics_page.shutdown()

        if (
            self.storage_scan_worker is not None
            and self.storage_scan_worker.isRunning()
        ):
            self.storage_scan_worker.requestInterruption()
            self.storage_scan_worker.wait()
            self.storage_scan_worker = None

        if hasattr(self, "unmount_sceneries"):
            try:
                unmounted = self.unmount_sceneries()
            except Exception as exc:
                self._closing = False
                self._cancel_update_restart()
                self.display_error(
                    f"AutoOrtho could not stop all scenery mounts:\n{exc}"
                )
                event.ignore()
                return
            if unmounted is False:
                self._closing = False
                self._cancel_update_restart()
                self.display_error(
                    "AutoOrtho could not stop all scenery mounts. "
                    "The application will remain open to avoid leaving "
                    "active mounts behind."
                )
                event.ignore()
                return

        # Clean up UI logging handler
        try:
            if hasattr(self, 'ui_log_handler') and self.ui_log_handler:
                logging.getLogger().removeHandler(self.ui_log_handler)
                self.ui_log_handler = None
        except Exception:
            pass

        # Stop all background workers immediately
        try:
            for worker in self.download_workers.values():
                if worker.isRunning():
                    worker.wait()
        except Exception:
            pass
        try:
            for worker in self.uninstall_workers.values():
                if worker.isRunning():
                    worker.wait()
        except Exception:
            pass
        self.uninstall_workers.clear()

        # Stop update check worker if running
        try:
            if hasattr(self, '_update_worker') and self._update_worker:
                self._update_worker.cancel()
                self._update_worker.wait()
                self._update_worker = None
        except Exception:
            pass

        # Stop an update download (the partial file resumes next time)
        try:
            worker = getattr(self, "_update_prepare_worker", None)
            if worker is not None and worker.isRunning():
                worker.cancel()
                worker.wait()
            self._update_prepare_worker = None
        except Exception:
            pass

        # Stop SimBrief fetch worker if running
        try:
            if hasattr(self, 'simbrief_fetch_worker') and self.simbrief_fetch_worker:
                self.simbrief_fetch_worker.cancel()
                self.simbrief_fetch_worker.wait()
                self.simbrief_fetch_worker = None
        except Exception:
            pass

        # Stop cache thread if running
        try:
            if hasattr(self, 'cache_thread') and self.cache_thread:
                self.cache_thread.quit()
                self.cache_thread.wait(2000)
                self.cache_thread = None
        except Exception:
            pass

        # Stop any AddSeasons workers
        try:
            if hasattr(self, 'add_seasons_worker') and self.add_seasons_worker:
                self.add_seasons_worker.wait()
                self.add_seasons_worker = None
        except Exception:
            pass

        # Stop any RestoreDefaultDsfs workers
        try:
            if hasattr(self, 'restore_dsfs_worker') and self.restore_dsfs_worker:
                self.restore_dsfs_worker.wait()
                self.restore_dsfs_worker = None
        except Exception:
            pass

        # If auto-clean is enabled and we haven't started shutdown cleaning yet,
        # kick it off asynchronously and ignore this close event.
        if self.cfg.cache.auto_clean_cache and not self._shutdown_in_progress:
            self._shutdown_in_progress = True
            self.update_status_bar("Auto cleaning cache before exit...")
            # Fire off cleaning without blocking
            self.on_clean_cache(for_exit=True)
            # Prevent immediate close; we'll close when cleaning finishes
            event.ignore()
            # Optionally hide or disable the window to indicate shutdown
            try:
                self.setEnabled(False)
            except Exception:
                pass
            return

        # No auto-clean requested or already handled; proceed to close
        self._launch_update_handover()
        event.accept()

    def _finalize_shutdown(self):
        """Finalize app shutdown after async cache clean completes"""
        self._ready_to_close = True
        try:
            # Trigger close again; closeEvent will accept immediately
            self.close()
        except Exception:
            # As a fallback, force quit the application
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is not None:
                app.quit()


# This class needs to be imported from the parent module
# We'll create a stub here and modify autoortho.py to use the Qt version
class AOMountUI(ConfigUI):
    """Combined UI and mount functionality"""
    def __init__(self, cfg):
        super().__init__(cfg)
        self.mount_threads = []
        self.mounts_running = False

    def mount_sceneries(self, blocking=True):
        """Mount sceneries (stub - implemented in parent)"""
        pass

    def unmount_sceneries(self, force=False):
        """Unmount sceneries (stub - implemented in parent)"""
        pass
