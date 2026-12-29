"""Configuration and migration checks. UI round trips live in test_qt_ui.py."""
import os

import pytest

import aoconfig
from cache_budget import GIB, from_config


@pytest.fixture
def cfg(tmpdir):
    return aoconfig.AOConfig(os.path.join(tmpdir, '.aocfg'))


def test_cfg_init(cfg):
    assert cfg.ready
    assert os.path.isfile(cfg.conf_file)


def test_sections(cfg):
    assert cfg.paths
    assert cfg.paths.cache_dir
    assert cfg.autoortho
    assert cfg.pydds
    assert cfg.fuse
    assert cfg.general
    assert cfg.diagnostics
    assert cfg.diagnostics.performance_profiling is True
    assert cfg.diagnostics.python_allocation_tracing is False
    assert cfg.general.gui

    assert type(cfg.fuse.threading) == bool


def test_load(cfg):
    with open(cfg.conf_file, 'w') as h:
        h.write('[test]\n')
        h.write('foo=bar')

    cfg.load()
    assert cfg.test
    assert cfg.test.foo == 'bar'


def find_in_file(filename, line):
    lines = []
    with open(filename, 'r') as h:
        lines = h.readlines()

    found = False
    for l in lines:
        if l == line:
            found = True

    return found


def test_save(cfg):

    assert cfg.general.gui == True

    cfg.general.gui = False
    cfg.save()

    assert find_in_file(cfg.conf_file, "gui = False\n")


def test_legacy_config_keeps_roads_and_street_lamps(tmp_path):
    path = tmp_path / ".autoortho"
    path.write_text("[photogrammetry]\nenabled = True\nauto_buildings = False\nquality = high\n", encoding="utf-8")
    cfg = aoconfig.AOConfig(str(path))
    assert cfg.photogrammetry.hide_roads is False
    spec = aoconfig.settings_registry().get("photogrammetry", "hide_roads")
    assert spec.kind == "bool" and spec.default is False and spec.owner == "user" and not spec.live
    cfg.save()
    saved = aoconfig.AOConfig(str(path)).photogrammetry
    assert saved.enabled and saved.quality == "high" and saved.auto_buildings is False
    assert saved.hide_roads is False


def test_legacy_config_keeps_the_full_imagery_budget(tmp_path):
    path = tmp_path / ".autoortho"
    path.write_text("[cache]\nfile_cache_size = 30\n[photogrammetry]\nstorage_gb = 9\n", encoding="utf-8")
    for _ in range(2):
        cfg = aoconfig.AOConfig(str(path))
        assert int(cfg.photogrammetry.storage_gb) == 9
        budget = from_config(cfg)
        assert not budget.problem and budget.photo == 0 and budget.imagery == 30 * GIB
        cfg.save()