"""OrthoStreamXP gap plan, the bench protocol's additions: a run's own
environment variables, the smoke run with the runs' settings, and the cache
bytes at the end of a run (tools/bench/b0.py)."""

import json
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "tools", "bench"))

import b0  # noqa: E402

PIN = {("streaming", "texture_wait_policy"): "balanced", ("autoortho", "max_zoom"): "17"}


def test_a_runs_environment_is_recorded_with_its_settings():
    run = b0.Run("04-ref1-cold-inproc", "P4", "ref1-cold", "P4-inproc", "ref1-cold",
                 overrides=dict(PIN), env={"AO_DOWNLOADER": "in_process"})
    assert b0.settings_of(run) == ["autoortho.max_zoom=17", "env.AO_DOWNLOADER=in_process",
                                   "streaming.texture_wait_policy=balanced"]
    plain = b0.Run("01-ref1-cold-on", "P4", "ref1-cold", "P4-on", "ref1-cold",
                   overrides=dict(PIN))
    assert b0.settings_of(plain) == ["autoortho.max_zoom=17",
                                     "streaming.texture_wait_policy=balanced"]
    entry = {"status": "done", "settings": b0.settings_of(plain)}
    assert b0.is_done(entry, plain) and not b0.is_done(entry, run)


def test_the_cache_bytes_split_the_image_store_the_textures_and_the_rest(tmp_path):
    (tmp_path / "chunks").mkdir()
    (tmp_path / "chunks" / "+20-110.sqlite").write_bytes(b"x" * 100)
    (tmp_path / "chunks" / "+20-110.sqlite-wal").write_bytes(b"x" * 20)
    (tmp_path / "chunks" / "notes.txt").write_bytes(b"x" * 3)
    (tmp_path / "dds_cache" / "+20-110").mkdir(parents=True)
    (tmp_path / "dds_cache" / "+20-110" / "a.dds").write_bytes(b"x" * 1000)
    (tmp_path / "terrain_index").mkdir()
    (tmp_path / "terrain_index" / "i.bin").write_bytes(b"x" * 7)
    (tmp_path / "log.txt").write_bytes(b"x" * 5)
    assert b0.cache_bytes(str(tmp_path)) == {
        "chunks": 120, "dds_cache": 1000, "terrain_index": 7, "other": 8, "total": 1135}
    assert b0.cache_bytes(str(tmp_path / "missing"))["total"] == 0


def test_the_smoke_run_takes_the_runs_settings_and_environment(tmp_path):
    config = tmp_path / "config"
    config.write_text("[paths]\ncache_dir = x\n", encoding="utf-8")
    bench = b0.Bench(str(tmp_path), {"config": str(config)})
    seen = []

    def fake_run_one(run):
        seen.append(run)
        return {"status": "done"}

    bench.run_one = fake_run_one
    assert bench.smoke("P4", overrides=PIN, env={"AO_DOWNLOADER": "in_process"}) == 0
    assert seen[0].overrides == PIN and seen[0].env == {"AO_DOWNLOADER": "in_process"}
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert "env.AO_DOWNLOADER=in_process" in state["smoke"][0]["settings"]
    assert bench.smoke("P4") == 0
    assert seen[1].overrides == {} and seen[1].env == {}


class _FakeApp:
    """The app's process: writes to its cache as it runs, exits when told."""

    started = []

    def __init__(self, cmd, cwd=None, env=None, stdout=None, stderr=None):
        self.cmd, self.env, self.pid, self.returncode = cmd, env, 4242, None
        _FakeApp.started.append(self)
        cache = None
        with open(os.path.join(env["HOME"], ".autoortho"), encoding="utf-8") as handle:
            cache = b0.get_option(handle.read(), "paths", "cache_dir")
        os.makedirs(os.path.join(cache, "chunks"), exist_ok=True)
        with open(os.path.join(cache, "chunks", "+20-110.sqlite"), "wb") as handle:
            handle.write(b"x" * 300)
        os.makedirs(os.path.join(cache, "dds_cache", "+20-110"), exist_ok=True)
        with open(os.path.join(cache, "dds_cache", "+20-110", "t.dds"), "wb") as handle:
            handle.write(b"x" * 4000)

    def poll(self):
        return self.returncode


def test_a_run_starts_the_app_with_its_environment_and_records_the_cache(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.write_text("[paths]\ncache_dir = x\n", encoding="utf-8")
    result_json = tmp_path / "results" / "ref1-cold-P4-inproc-1.json"
    result_json.parent.mkdir()
    result_json.write_text(json.dumps({"resources": {"total_cpu_s": 1.0}, "harness_cpu_s": 0.0}),
                           encoding="utf-8")
    settings = {"config": str(config), "python": str(tmp_path / "py" / "python.exe"),
                "root": str(tmp_path / "root"), "mountpoint": str(tmp_path / "mnt"),
                "checkouts": {"P4": str(tmp_path)}}
    bench = b0.Bench(str(tmp_path), settings)
    calls = {"mounted": 0}

    def mounted(_mountpoint):
        calls["mounted"] += 1
        return calls["mounted"] > 1  # not before the start, then mounted

    monkeypatch.setenv("AO_LEFT_OVER", "1")
    monkeypatch.setattr(b0, "xplane_running", lambda: False)
    monkeypatch.setattr(b0, "mounted", mounted)
    monkeypatch.setattr(b0, "cpu_busy_s", lambda: 0.0)
    monkeypatch.setattr(b0.subprocess, "Popen", _FakeApp)
    monkeypatch.setattr(b0.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, stdout=f"Wrote {result_json}\n", stderr=""))
    monkeypatch.setattr(bench, "harness_env", lambda: {})
    monkeypatch.setattr(bench, "stop_app", lambda app: True)
    run = b0.Run("04-ref1-cold-inproc", "P4", "smoke", "P4-inproc", "ref1-cold",
                 overrides=dict(PIN), env={"AO_DOWNLOADER": "in_process"})
    result = bench.run_one(run)
    assert result["status"] == "done", result
    env = _FakeApp.started[-1].env
    assert env["AO_DOWNLOADER"] == "in_process" and "AO_LEFT_OVER" not in env
    assert env["HOME"].endswith(os.path.join("04-ref1-cold-inproc", "home"))
    assert result["cache_bytes"]["chunks"] == 300 and result["cache_bytes"]["dds_cache"] == 4000
    assert result["cache_bytes"]["total"] == 4300
    with open(os.path.join(env["HOME"], ".autoortho"), encoding="utf-8") as handle:
        text = handle.read()
    assert b0.get_option(text, "autoortho", "max_zoom") == "17"
