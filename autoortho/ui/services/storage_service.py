"""Filesystem capacity and directory-size service."""

from dataclasses import dataclass
import sqlite3
import time
from threading import Event

if __package__ and __package__.startswith("autoortho."):
    from autoortho.photogrammetry import cache_index as photo
    from autoortho.ui.readiness import (
        free_space_bytes,
        recursive_directory_usage_bytes,
    )
else:
    from photogrammetry import cache_index as photo
    from ui.readiness import free_space_bytes, recursive_directory_usage_bytes

from .common import ServiceError, ServiceErrorCode, ServiceResult


@dataclass(frozen=True)
class StorageSummary:
    path: str
    used_bytes: int
    free_bytes: int
    saved: photo.Totals = photo.Totals()
    problem: str = ""
    checked: float = 0.
    dds: int = 0
    jpeg: int = 0
    other: int = 0

    @property
    def imagery(self):
        # Includes kept files and the packed store's pages. The imagery
        # manager reports the smaller, evictable subset independently.
        return self.dds + self.jpeg

    @property
    def managed(self):
        return self.imagery + self.saved.disk


@dataclass(frozen=True)
class InstallationCapacity:
    download_free_bytes: int
    destination_free_bytes: int
    temporary_required_bytes: int
    final_required_bytes: int

    @property
    def sufficient(self) -> bool:
        return (
            self.download_free_bytes >= self.temporary_required_bytes
            and self.destination_free_bytes >= self.final_required_bytes
        )


class StorageService:
    def inspect(
        self,
        path: str,
        *,
        cancel_event: Event | None = None,
    ) -> ServiceResult[StorageSummary]:
        try:
            if not path:
                return ServiceResult(StorageSummary(path, 0, 0))
            categories = {}
            used = recursive_directory_usage_bytes(
                path, physical=True, exclude_root=(photo.ROOT,), categories=categories,
                cancel_callback=(
                    cancel_event.is_set if cancel_event is not None else None
                ),
            )
            if cancel_event is not None and cancel_event.is_set():
                return ServiceResult(
                    error=ServiceError(
                        ServiceErrorCode.CANCELLED,
                        "Storage scan cancelled.",
                    )
                )
            free = free_space_bytes(path)
            try:
                saved = photo.summary(path)
                problem = ""
            except (OSError, TypeError, ValueError, photo.SetupError, sqlite3.Error):
                saved = photo.Totals()
                problem = "3D cache unavailable"
            return ServiceResult(StorageSummary(path, used+saved.disk, free, saved, problem, time.time(),
                                                **categories))
        except OSError as exc:
            return ServiceResult(
                error=ServiceError(
                    ServiceErrorCode.FILESYSTEM,
                    "Could not inspect storage.",
                    str(exc),
                )
            )

    def check_installation_capacity(
        self,
        download_path: str,
        destination_path: str,
        temporary_required: int,
        final_required: int,
        *,
        cancel_event: Event | None = None,
    ) -> ServiceResult[InstallationCapacity]:
        if cancel_event is not None and cancel_event.is_set():
            return ServiceResult(
                error=ServiceError(
                    ServiceErrorCode.CANCELLED,
                    "Installation storage check cancelled.",
                )
            )
        try:
            download_free = free_space_bytes(download_path)
            if cancel_event is not None and cancel_event.is_set():
                return ServiceResult(
                    error=ServiceError(
                        ServiceErrorCode.CANCELLED,
                        "Installation storage check cancelled.",
                    )
                )
            destination_free = free_space_bytes(destination_path)
            return ServiceResult(
                InstallationCapacity(
                    download_free_bytes=download_free,
                    destination_free_bytes=destination_free,
                    temporary_required_bytes=int(temporary_required),
                    final_required_bytes=int(final_required),
                )
            )
        except OSError as exc:
            return ServiceResult(
                error=ServiceError(
                    ServiceErrorCode.FILESYSTEM,
                    "Could not inspect installation storage.",
                    str(exc),
                )
            )
