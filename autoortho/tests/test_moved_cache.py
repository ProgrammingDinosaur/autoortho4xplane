"""Only the two user-selected cache locations may redirect to another folder."""

import os
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace

import pytest

from autoortho import cache_files, cache_inventory, chunk_store
from autoortho.aopipeline.disk_budget_manager import DiskBudgetManager
from autoortho.aopipeline.dynamic_dds_cache import DynamicDDSCache
from autoortho.ui.services.storage_service import StorageService
from autoortho.utils import cache_cleanup
from autoortho.utils.cache_paths import get_dds_cache_path


def _link(link, target, kind):
    if kind == "junction":
        if os.name != "nt":
            pytest.skip("Windows junction")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True)
    else:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"Cannot create directory symlink here: {exc}")


def _pair(root, col=14256):
    base = Path(get_dds_cache_path(str(root), 28720, col, "BI", 16, 17))
    base.parent.mkdir(parents=True, exist_ok=True)
    dds, ddm = base.with_suffix(".dds"), base.with_suffix(".ddm")
    dds.write_bytes(b"x" * 4096)
    ddm.write_bytes(b"meta")
    return dds, ddm


def _window(root):
    return StorageService().inspect(str(root)).value.managed


@pytest.mark.parametrize("kind", ["junction", "symlink"])
@pytest.mark.parametrize("moved", ["cache", "dds_cache"])
def test_moved_cache_size_and_eviction(tmp_path, monkeypatch, moved, kind):
    monkeypatch.setattr(chunk_store, "_enabled", False)
    target = tmp_path / "another drive"
    target.mkdir()
    root = tmp_path / "cache"
    if moved == "dds_cache":
        root.mkdir()
    link = root if moved == "cache" else root / moved
    _link(link, target, kind)
    tile = root / "27000_46000_17_BI.jpg"
    tile.write_bytes(b"jpeg")
    dds, ddm = _pair(root)
    backup = tmp_path / "backup"
    backup.hardlink_to(dds)
    photo = root / "birthday.jpg"
    photo.write_bytes(b"mine")
    # A redirect below the chosen root is never part of the cache.
    outside = tmp_path / "album"
    outside.mkdir()
    foreign = outside / dds.name
    foreign.write_bytes(b"keep")
    _link(dds.parent.with_name("GO2"), outside, kind)

    cache = DynamicDDSCache(str(root))
    try:
        budget = DiskBudgetManager(str(root), 0, dds_cache=cache)
        before = budget.scan_disk_usage()
        assert (before.jpeg_bytes, before.dds_bytes) == (4, 4100)
        assert _window(root) == before.total_bytes
        inventory = cache_inventory.scan("", str(root))
        assert sum(c.chunk_bytes + c.dds_bytes for c in inventory.cells.values()) == before.total_bytes
        cache.scan_existing()
        assert cache.get_disk_usage() == before.dds_bytes
        budget.check_and_evict()
        assert not any(path.exists() for path in (tile, dds, ddm))
        assert _window(root) == budget.scan_disk_usage().total_bytes == 0
        assert cache.get_disk_usage() == 0
    finally:
        cache.close()

    _pair(root)
    tile.write_bytes(b"jpeg")
    cache_cleanup.delete_all_cache_contents(str(root))
    assert not any(path.exists() for path in (tile, dds, ddm))
    assert link.samefile(target)
    assert backup.read_bytes() == b"x" * 4096
    assert photo.read_bytes() == b"mine" and foreign.read_bytes() == b"keep"


def test_eviction_does_not_follow_a_retargeted_dds_root(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "dds_cache"
    _link(link, first, "symlink")
    dds, _ = _pair(tmp_path)
    original = dds.resolve()
    cache = DynamicDDSCache(str(tmp_path))
    try:
        cache.scan_existing()
        link.unlink()
        _link(link, second, "symlink")
        _pair(tmp_path)
        assert cache.evict_lru(1) == 4100
        assert not original.exists() and dds.exists()
    finally:
        cache.close()


@pytest.mark.parametrize("tag,allowed", [(0x9000001A, True), (0xA000000C, False), (0xA0000003, False)])
def test_only_link_reparse_tags_redirect(monkeypatch, tag, allowed):
    info = SimpleNamespace(st_file_attributes=0x400, st_reparse_tag=tag, st_mode=stat.S_IFREG, st_nlink=1)
    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", lambda path: info)
        file_ok = cache_files.regular("tile") is info
        info.st_mode = stat.S_IFDIR
        folder_ok = cache_files.directory("folder")
    assert file_ok == folder_ok == allowed


def test_batch_rechecks_names_without_resolving_each_texture(tmp_path, monkeypatch):
    first, meta = _pair(tmp_path)
    second, other = _pair(tmp_path, 14257)
    assert first.parent == second.parent
    cache = DynamicDDSCache(str(tmp_path))
    calls = []
    realpath = os.path.realpath

    def record(path, **kwargs):
        if os.fspath(path).endswith((".dds", ".ddm")):
            calls.append(path)
        return realpath(path, **kwargs)

    try:
        monkeypatch.setattr(os.path, "realpath", record)
        assert cache.scan_existing() == 2
        assert _window(tmp_path) == 8200
        first.unlink()
        different = first.with_suffix(".DDS")
        different.write_bytes(b"private")
        cache.evict_lru(8200)
        assert different.read_bytes() == b"private"
        assert not any(path.exists() for path in (meta, second, other))
        assert not calls
    finally:
        cache.close()


def test_eviction_rejects_link_below_root_after_scan(tmp_path):
    dds, ddm = _pair(tmp_path)
    cache = DynamicDDSCache(str(tmp_path))
    try:
        assert cache.scan_existing() == 1
        album = tmp_path / "album"
        dds.parent.rename(album)
        _link(dds.parent, album, "junction" if os.name == "nt" else "symlink")
        cache.evict_lru(1)
        assert dds.read_bytes() == b"x" * 4096 and ddm.read_bytes() == b"meta"
    finally:
        cache.close()
