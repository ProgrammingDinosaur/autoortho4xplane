"""Background workers used by the Qt controller."""

import logging
import os
import threading
import traceback

from PySide6.QtCore import QThread, Signal

if __package__ and __package__.startswith("autoortho."):
    from autoortho.cache_budget import from_config as cache_budget
    from autoortho.utils.cache_cleanup import Scope, maintain
    from autoortho.ui.services import (
        MountService,
        SimBriefService,
        StorageService,
    )
    from autoortho.utils.dsf_utils import dsf_utils
else:
    from cache_budget import from_config as cache_budget
    from utils.cache_cleanup import Scope, maintain
    from ui.services import (
        MountService,
        SimBriefService,
        StorageService,
    )
    from utils.dsf_utils import dsf_utils

log = logging.getLogger(__name__)


def _scenery_package_name(region_id: str) -> str:
    """Map catalog IDs to installed folders; accept legacy package names too."""
    return region_id if region_id.startswith("z_ao_") else f"z_ao_{region_id}"


class SceneryDownloadWorker(QThread):
    progress = Signal(str, dict)
    finished = Signal(str, bool)
    error = Signal(str, str)

    def __init__(self, dl_manager, region_id, download_dir):
        super().__init__()
        self.dl_manager = dl_manager
        self.region_id = region_id
        self.download_dir = download_dir

    def run(self):
        try:
            self.dl_manager.download_dir = self.download_dir
            region = self.dl_manager.regions.get(self.region_id)
            success = region.install_release(
                progress_callback=lambda payload: self.progress.emit(
                    self.region_id,
                    payload,
                ),
                noclean=self.dl_manager.noclean,
            )
            self.finished.emit(self.region_id, bool(success))
        except Exception as exc:
            log.error(traceback.format_exc())
            self.error.emit(self.region_id, str(exc))


class SceneryUninstallWorker(QThread):
    finished = Signal(str, bool)
    error = Signal(str, str)

    def __init__(self, dl_manager, region_id):
        super().__init__()
        self.dl_manager = dl_manager
        self.region_id = region_id

    def run(self):
        try:
            success = self.dl_manager.regions[
                self.region_id
            ].local_rel.uninstall()
            self.finished.emit(self.region_id, bool(success))
        except Exception as exc:
            log.error(traceback.format_exc())
            self.error.emit(self.region_id, str(exc))


class UpdateCheckWorker(QThread):
    """Ask GitHub for a newer release; emits an UpdateOffer or None."""

    result = Signal(object)
    error = Signal(str)

    def __init__(self, manager, channel, current_version):
        super().__init__()
        self.manager = manager
        self.channel = channel
        self.current_version = current_version

    def cancel(self):
        self.requestInterruption()

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            offer = self.manager.check(
                self.channel,
                current_version=self.current_version,
            )
        except Exception as exc:
            log.info("Update check failed: %s", exc)
            if not self.isInterruptionRequested():
                self.error.emit("Could not check for updates.")
            return
        if not self.isInterruptionRequested():
            self.result.emit(offer)


class UpdatePrepareWorker(QThread):
    """Download, verify and unpack an update (or get a rollback ready)."""

    progress = Signal(object, object)  # bytes done, bytes total
    stage = Signal(str)
    prepared = Signal(object)  # PreparedUpdate
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, manager, offer=None, rollback=False):
        super().__init__()
        self.manager = manager
        self.offer = offer
        self.rollback = rollback

    def cancel(self):
        self.requestInterruption()

    def run(self):
        if __package__ and __package__.startswith("autoortho."):
            from autoortho.updater.download import DownloadCancelled
        else:
            from updater.download import DownloadCancelled
        try:
            if self.rollback:
                prepared = self.manager.prepare_rollback()
            else:
                prepared = self.manager.prepare(
                    self.offer,
                    progress=lambda done, total: self.progress.emit(done, total),
                    cancelled=self.isInterruptionRequested,
                    stage_progress=self.stage.emit,
                )
        except DownloadCancelled:
            self.cancelled.emit()
            return
        except Exception as exc:
            log.error("Preparing the update failed:\n%s", traceback.format_exc())
            self.failed.emit(str(exc) or exc.__class__.__name__)
            return
        if self.isInterruptionRequested():
            self.cancelled.emit()
            return
        self.prepared.emit(prepared)


class AddSeasonsWorker(QThread):
    finished = Signal(str, bool)
    error = Signal(str, str)
    progress = Signal(str, dict)

    def __init__(self, scenery_name: str, scenery_path: str):
        super().__init__()
        # Keep the caller's ID in signals so task progress uses the same key.
        self.scenery_name = scenery_name
        self.package_name = _scenery_package_name(scenery_name)
        self.scenery_path = os.path.join(
            scenery_path,
            "z_autoortho",
            "scenery",
            self.package_name,
        )

    def run(self):
        try:
            success = dsf_utils.add_seasons_to_package(
                self.package_name,
                progress_callback=lambda payload: self.progress.emit(
                    self.scenery_name,
                    payload,
                ),
            )
            self.progress.emit(self.scenery_name, {"stage": "finished"})
            self.finished.emit(self.scenery_name, bool(success))
        except Exception as exc:
            log.error(traceback.format_exc())
            self.error.emit(self.scenery_name, str(exc))


class RestoreDefaultDsfsWorker(QThread):
    finished = Signal(str, bool)
    error = Signal(str, str)
    progress = Signal(str, dict)

    def __init__(self, dl_manager, region_id):
        super().__init__()
        self.dl_manager = dl_manager
        self.region_id = region_id
        self.package_name = _scenery_package_name(region_id)

    def run(self):
        try:
            success = dsf_utils.restore_default_dsfs(
                self.package_name,
                progress_callback=lambda payload: self.progress.emit(
                    self.region_id,
                    payload,
                ),
            )
            self.finished.emit(self.region_id, bool(success))
        except Exception as exc:
            log.error(traceback.format_exc())
            self.error.emit(self.region_id, str(exc))


class AddRoughnessWorker(QThread):
    finished = Signal(str, bool)
    error = Signal(str, str)
    progress = Signal(str, dict)

    def __init__(self, scenery_name: str, scenery_path: str, roughness_value):
        super().__init__()
        self.scenery_name = scenery_name
        self.package_name = _scenery_package_name(scenery_name)
        self.scenery_path = scenery_path
        self.roughness_value = roughness_value

    def run(self):
        try:
            if __package__ and __package__.startswith("autoortho."):
                from autoortho.utils.ter_utils import ter_utils
            else:
                from utils.ter_utils import ter_utils
            self.progress.emit(self.scenery_name, {"stage": "scanning"})
            success = ter_utils.patch_terrain_to_package(
                self.package_name,
                self.roughness_value,
                progress_callback=lambda payload: self.progress.emit(
                    self.scenery_name,
                    payload,
                ),
            )
            self.progress.emit(self.scenery_name, {"stage": "finished"})
            self.finished.emit(self.scenery_name, bool(success))
        except Exception as exc:
            log.error(traceback.format_exc())
            self.error.emit(self.scenery_name, str(exc))


class RestoreRoughnessWorker(QThread):
    finished = Signal(str, bool)
    error = Signal(str, str)
    progress = Signal(str, dict)

    def __init__(self, scenery_name: str, scenery_path: str):
        super().__init__()
        self.scenery_name = scenery_name
        self.package_name = _scenery_package_name(scenery_name)
        self.scenery_path = scenery_path

    def run(self):
        try:
            if __package__ and __package__.startswith("autoortho."):
                from autoortho.utils.ter_utils import ter_utils
            else:
                from utils.ter_utils import ter_utils
            success = ter_utils.restore_ter_files(
                self.package_name,
                progress_callback=lambda payload: self.progress.emit(
                    self.scenery_name,
                    payload,
                ),
            )
            self.progress.emit(self.scenery_name, {"stage": "finished"})
            self.finished.emit(self.scenery_name, bool(success))
        except Exception as exc:
            log.error(traceback.format_exc())
            self.error.emit(self.scenery_name, str(exc))


class SimBriefFetchWorker(QThread):
    success = Signal(dict)
    error = Signal(str)

    def __init__(self, user_id):
        super().__init__()
        self.user_id = user_id
        self.service = SimBriefService()

    def cancel(self):
        self.requestInterruption()

    def run(self):
        if self.isInterruptionRequested():
            return
        result = self.service.fetch(self.user_id)
        if self.isInterruptionRequested():
            return
        if result.success:
            self.success.emit(result.value)
        else:
            self.error.emit(result.error.message)


class MountControlWorker(QThread):
    completed = Signal(str, bool, str)

    def __init__(self, controller, action, lingering_mounts=None):
        super().__init__(controller)
        self.controller = controller
        self.action = action
        self.lingering_mounts = list(lingering_mounts or [])

    def run(self):
        if self.action == "start" and self.lingering_mounts:
            try:
                self.controller.cleanup_lingering_mounts(
                    self.lingering_mounts
                )
            except Exception as exc:
                self.completed.emit("start", False, str(exc))
                return
        service = MountService(self.controller)
        result = service.start() if self.action == "start" else service.stop()
        if result.success:
            operation = result.value
            self.completed.emit(
                operation.action,
                operation.success,
                operation.message,
            )
        else:
            self.completed.emit(
                self.action,
                False,
                result.error.message,
            )


class StorageScanWorker(QThread):
    completed = Signal(str, object, object)

    def __init__(self, cache_path):
        super().__init__()
        self.cache_path = str(cache_path)
        self.summary = None
        self.service = StorageService()

    def run(self):
        result = self.service.inspect(
            self.cache_path,
            cancel_event=_InterruptionEvent(self),
        )
        if result.success:
            self.summary = summary = result.value
            self.completed.emit(
                summary.path,
                summary.used_bytes,
                summary.free_bytes,
            )


class CacheCleanupWorker(QThread):
    progress = Signal(str)
    completed = Signal(bool, str, bool)

    def __init__(self, controller, mode, *, reviewed=None, allow_kept=False):
        super().__init__(controller)
        self.controller = controller
        self.mode = Scope(mode)
        self.cache_path = str(controller.cfg.paths.cache_dir)
        self.budget = cache_budget(controller.cfg)
        self.reviewed, self.allow_kept = reviewed, allow_kept
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancel_event.set()

    def run(self):
        try:
            result = maintain(
                self.controller, self.cache_path, self.mode, self.budget, cancel_event=self._cancel_event,
                progress=self.progress.emit, reviewed=self.reviewed, allow_kept=self.allow_kept,
            )
            self.completed.emit(*result)
        except Exception as exc:
            log.error(traceback.format_exc())
            self.completed.emit(False, str(exc), False)


class _InterruptionEvent:
    def __init__(self, worker):
        self.worker = worker

    def is_set(self):
        return self.worker.isInterruptionRequested()
