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


def test_overlapping_reads_with_headroom_do_not_keep_resetting_quiet():
    # A quarter second peak of 28 can be over before the sample arrives.
    observer = settled()
    observer.free_threads = 21
    for i in range(1, 41):
        at = 2 + i/4
        observer.observe(0, reading(at, 3+i, live_build=i%2, live_reads=4, building_now=4,
                                    native_peak=28, exact_rows=1, live_outstanding=39))
        assert not any(observer.blockers(at, share=True).values())
        assert observer.blockers(at)["cpu"]  # Strict replay is unchanged.


def test_reads_still_waiting_protect_disk_until_the_burst_drains():
    observer = settled()
    observer.free_threads = 21
    observer.observe(0, reading(2.25, 4, live_build=1, live_reads=7, building_now=7, native_peak=28))
    blocks = observer.blockers(2.25, share=True)
    assert blocks == {"cpu": set(), "disk": {"live_build"}, "network": set()}
    observer.observe(0, reading(2.5, 5, live_build=1, live_reads=5, native_peak=28))
    assert not any(observer.blockers(2.5, share=True).values())


def test_busy_native_teams_across_mounts_hold_cpu_but_not_the_disk():
    observer = settled(workers=2)
    observer.free_threads = 20
    observer.observe(0, reading(2.25, 4, native_threads=8, native_peak=8))
    observer.observe(1, reading(2.25, 4, live_build=1, native_threads=10, native_peak=10))
    blocks = observer.blockers(2.25, share=True)
    assert "live_build" in blocks["cpu"]
    assert not blocks["disk"] and not blocks["network"]
    observer.observe(0, reading(2.5, 5, native_peak=8))
    assert observer.blockers(2.5, share=True)["cpu"]
    observer.observe(1, reading(2.5, 5, live_build=1, native_peak=10))
    assert not any(observer.blockers(2.5, share=True).values())
    # A new capacity reading can revoke CPU before the next imagery sample.
    observer.free_threads = 8
    assert "live_build" in observer.blockers(2.6, share=True)["cpu"]


def test_a_stalled_writer_holds_disk_but_not_conversions():
    observer = settled()
    observer.free_threads = 20
    for i in range(2):
        observer.observe(0, reading(2.25+i/4, 4+i, live_build=1, row_writing=1,
                                    row_queue_bytes=(20+i) << 20))
    blocks = observer.blockers(2.5, share=True)
    assert blocks["disk"] and not blocks["cpu"] and not blocks["network"]
    observer.observe(0, reading(2.75, 6, live_build=1))
    assert observer.blockers(2.75, share=True)["disk"] == {"settling"}


def test_a_draining_writer_shares_until_the_existing_backlog_limit():
    observer = settled()
    observer.free_threads = 20
    for i, mib in enumerate((70, 60, 50)):
        at = 2.25+i/4
        observer.observe(0, reading(at, 4+i, live_build=1, row_writing=1, row_queue_bytes=mib << 20))
        assert not any(observer.blockers(at, share=True).values())
    observer.observe(0, reading(3, 7, live_build=1, row_queue_bytes=128 << 20))
    assert "row_queue_bytes" in observer.blockers(3, share=True)["disk"]


@pytest.mark.parametrize("threads", [0, 4, 8])
def test_no_measured_room_keeps_the_old_build_veto_and_settling(threads):
    observer = settled()
    observer.free_threads = threads
    observer.observe(0, reading(2.25, 4, live_build=1))
    observer.observe(0, reading(2.5, 5))
    assert all(observer.blockers(2.5, share=True)[k] == {"settling"} for k in ("cpu", "disk"))


@pytest.mark.parametrize("signal", ["startup", "stopping", "ram_brake", "disk_brake", "native_waiters",
                                    "admission_waiters", "deferred_repairs", "alternate_active"])
def test_spare_threads_do_not_override_a_real_wait(signal):
    observer = settled()
    observer.free_threads = 24
    observer.observe(0, reading(2.25, 4, live_build=1, **{signal: 1}))
    for key in VETOES[signal]:
        assert signal in observer.blockers(2.25, share=True)[key]
    observer.observe(0, reading(2.5, 5, live_build=1))
    for key in VETOES[signal]:
        assert observer.blockers(2.5, share=True)[key] == {"settling"}


def test_cpu_headroom_accounts_for_load_and_the_users_limit(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from autoortho.photogrammetry import supervisor

    mount = NS(cfg=NS(paths=NS(xplane_path=str(tmp_path)), photogrammetry={}), mount_workers=[])
    monkeypatch.setattr(supervisor.install, "xplane_root", lambda _: tmp_path)
    control = supervisor.Supervisor(mount)
    control.sock.close()
    control.child, control.observer = NS(pid=1), Observer(1)
    cap = control.capacity
    monkeypatch.setattr(cap, "measure", lambda *args: None)
    cap.last, cap.threads, cap.cpu, cap.system_free = 10, 28, 25., 4 << 30
    control._control(10, False)
    assert control.observer.free_threads == 21
    cap.used_cores = 20.
    control._control(11, False)
    assert control.observer.free_threads == 8
    cap.threads = 8
    control._control(12, False)
    assert control.observer.free_threads == 0
