"""An imagery veto can only close a resource, never grant a real job."""
from dataclasses import replace

import pytest

from autoortho.photogrammetry.admission import RESOURCES, VETOES, Observer, Sample


def reading(at, sequence, **values):
    return Sample(sequence, 1, at, at, {**dict.fromkeys(VETOES, 0), **values})


def settled(workers=1):
    observer = Observer(workers)
    for i in range(3):
        for worker in range(workers):
            observer.observe(worker, reading(i, i + 1, starting=1, load_ahead_waiting=100))
    return observer


def test_waits_for_every_worker_and_continuous_quiet_even_when_parked():
    observer = Observer(2)
    for i in range(3):
        observer.observe(0, reading(i, i + 1))
    assert all("missing_worker" in why for why in observer.blockers(2).values())
    for i in range(3):
        if i:
            observer.observe(0, reading(2 + i, 3 + i))
        observer.observe(1, reading(2 + i, i + 1, starting=1, load_ahead_waiting=150))
    assert not any(observer.blockers(4).values())
    observer.observe(0, reading(4.1, 6, startup=1))
    assert all(why == {"startup"} for why in observer.blockers(4.1).values())


@pytest.mark.parametrize("signal, affected", [
    ("live_network", {"network"}), ("alternate_eligible", {"network"}),
    ("alternate_active", {"network"}), ("probe_active", {"network"}),
    ("probe_due", {"network"}), ("stage_unknown", {"network"}),
    ("timeout_cluster", {"network"}), ("live_deferred", {"network"}),
    ("native_peak", {"cpu"}), ("native_waiters", {"cpu"}),
    ("row_queue_bytes", {"disk"}), ("row_writing", {"disk"}), ("disk_brake", {"disk"}),
    ("warm_images", set(RESOURCES)), ("warm_jobs", set(RESOURCES)),
    ("early_rows", set(RESOURCES)), ("ram_brake", set(RESOURCES)),
    ("stopping", set(RESOURCES)), ("exact_rows", {"cpu", "disk"}),
    ("admission_waiters", {"cpu", "disk"}),
    ("deferred_repairs", {"cpu", "disk"}),
])
def test_affected_resources_restart_quiet_period_independently(signal, affected):
    observer = settled(workers=2)
    observer.observe(1, reading(2.1, 4, **{signal: 1}))
    reasons = observer.blockers(2.1)
    assert {key for key, why in reasons.items() if why} == affected
    for i in range(3):
        for worker in (0, 1):
            observer.observe(worker, reading(2.25 + i, 4 + worker + i))
        reasons = observer.blockers(2.25 + i)
        for key in RESOURCES:
            assert reasons[key] == ({"settling"} if i < 2 and key in affected else set())


@pytest.mark.parametrize("sample", [
    reading(3.01, 4),  # stale with no request in the gap
    reading(2.25, 5),  # lost update
    replace(reading(2.25, 4), generation=2),  # scenery changed
    replace(reading(2.1, 4), recorded=3.1),  # delayed observation
])
def test_discontinuity_requires_new_evidence(sample):
    observer = settled()
    observer.observe(0, sample)
    assert all(why == {"settling"} for why in observer.blockers(sample.recorded).values())


def test_expiry_uses_source_time_and_rejects_future_or_reordered_samples():
    observer = settled()
    observer.observe(0, replace(reading(2.1, 4), recorded=2.9))
    assert not any(observer.blockers(3.1).values())
    assert all(why == {"stale_worker"} for why in observer.blockers(3.11).values())
    with pytest.raises(ValueError):
        observer.blockers(2.89)
    with pytest.raises(ValueError):
        observer.observe(0, reading(2.95, 4))
    with pytest.raises(ValueError):
        observer.observe(0, reading(2.8, 5))
    with pytest.raises(ValueError):
        observer.observe(1, reading(3, 1))


def test_missing_or_malformed_pressure_is_never_assumed_quiet():
    with pytest.raises(ValueError):
        Sample(1, 1, 0, 0, {})
    with pytest.raises(ValueError):
        reading(float("nan"), 1)
    with pytest.raises(ValueError):
        reading(0, 1, live_outstanding=-1)


def test_grace_only_releases_the_queue_veto_on_its_own_mount():
    observer = settled(workers=2)
    queued = replace(reading(2.25, 4, row_queue_bytes=22 << 20), row_queue_in_grace=True)
    observer.observe(0, queued)
    assert not observer.blockers(2.25)["disk"]
    observer.observe(1, reading(2.25, 4, row_queue_bytes=1))
    assert observer.blockers(2.25)["disk"] == {"row_queue_bytes"}
    observer.observe(1, replace(queued, sequence=5, at=2.5, recorded=2.5))
    assert observer.blockers(2.5)["disk"] == {"settling"}
    for key in ("ram_brake", "disk_brake", "exact_rows", "deferred_repairs", "live_build"):
        observer = settled()
        observer.observe(0, replace(queued, values={**queued.values, key: 1}))
        assert observer.blockers(2.25)["disk"] == {key}
    assert observer.blockers(3.5)["disk"] == {"stale_worker"}


def test_invalid_grace_evidence_cannot_clear_disk_pressure():
    with pytest.raises(ValueError):
        replace(reading(0, 1, row_queue_bytes=100), row_queue_in_grace=1)
    for values in ({}, {"row_queue_bytes": 1, "row_writing": 1}):
        with pytest.raises(ValueError):
            replace(reading(0, 1, **values), row_queue_in_grace=True)
