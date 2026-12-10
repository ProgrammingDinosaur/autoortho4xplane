"""Python's own full collections in the mount worker (ready share plan, R19)."""

import gc

import pytest

from autoortho import collector, mount_worker


@pytest.fixture
def restored():
    """Leave the interpreter's collector as the test found it."""
    threshold = gc.get_threshold()
    frozen = gc.get_freeze_count()
    yield
    collector.untune()
    gc.set_threshold(*threshold)
    assert gc.get_freeze_count() <= frozen


@pytest.mark.parametrize("raw, every", [
    (None, collector.FULL_EVERY), ("", collector.FULL_EVERY), ("0", 0),
    ("250", 250), ("-3", 0), ("many", collector.FULL_EVERY),
])
def test_the_number_can_be_set_for_a_replay(raw, every):
    env = {} if raw is None else {"AO_GC_FULL_EVERY": raw}
    assert collector.full_every_from(env) == every


def test_full_collections_are_made_rare(restored):
    young, middle, old = gc.get_threshold()

    threshold = collector.tune_for_worker(env={})

    assert threshold == (young, middle, max(old, collector.FULL_EVERY))
    assert gc.get_freeze_count() > 0  # what the worker loaded is never walked again


def test_zero_keeps_pythons_own_setting(restored):
    before = gc.get_threshold()
    frozen = gc.get_freeze_count()

    assert collector.tune_for_worker(env={"AO_GC_FULL_EVERY": "0"}) == before
    assert gc.get_freeze_count() == frozen


def test_full_collections_are_counted(restored):
    counted = []
    collector.tune_for_worker(lambda key, n: counted.append((key, n)), env={"AO_GC_FULL_EVERY": "0"})
    sent = collector.flush(lambda key, n: None, [0, 0, 0, 0])  # what came before

    gc.collect(0)
    gc.collect(1)
    assert collector.flush(lambda key, n: counted.append((key, n)), list(sent)) == sent
    assert counted == []  # young and middle collections are not counted

    gc.collect()
    collector.flush(lambda key, n: counted.append((key, n)), sent)

    assert ("gc_full_collections", 1) in counted


def test_the_count_is_handed_on_once(restored):
    counted = []
    collector.tune_for_worker(env={"AO_GC_FULL_EVERY": "0"}, count=lambda key, n: None)
    sent = collector.flush(lambda key, n: None, [0, 0, 0, 0])
    gc.collect()

    collector.flush(lambda key, n: counted.append(key), sent)
    collector.flush(lambda key, n: counted.append(key), sent)

    assert counted.count("gc_full_collections") == 1


def test_the_worker_starts_without_it_when_it_fails(monkeypatch, caplog):
    def broken(count=None, env=None):
        raise RuntimeError("no collector")

    monkeypatch.setattr(collector, "tune_for_worker", broken)

    mount_worker._tune_collector()  # does not raise

    assert "Could not tune the garbage collector" in caplog.text
