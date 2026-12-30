"""Real process loss and filesystem contention in a private metadata store."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from autoortho.photogrammetry import cache_index as ci
from autoortho.photogrammetry.cache_paths import SetupError
from autoortho.photogrammetry.cache_policy import LAB


def item(n):
    key = hashlib.sha256(str(n).encode()).digest()
    now = int(time.time())
    return ci.Entry(key, key, LAB.provider, LAB.dataset, LAB.generation, 8, n, 16, 0,
                    key, key, 512, 0, *ci.area(19.4, -99.1), 19.39, -99.11, 19.41, -99.09,
                    8192, 0, 32000, now, now+3600)


def stage(writer, n):
    row = item(n)
    part = writer.start(row.id, 65536)
    with part.open("r+b") as stream:
        stream.write(row.id * 256)
        stream.flush()
        os.fsync(stream.fileno())
    return row


def child(folder, boundary):
    """Never close the WAL connection or unlock the file in Python."""
    writer = ci.Catalog(folder, write=True)
    row = stage(writer, 2)
    if boundary == "part":
        os._exit(42)

    def fault():
        # publish() has renamed the payload and started the transaction.
        if boundary == "rename" and writer.db.in_transaction:
            os._exit(42)

    current = writer.publish(row, check=fault)
    if boundary == "committed":
        os._exit(42)
    with writer.transaction(write=True):
        writer._retire([current])
        if boundary == "uncommitted":
            os._exit(42)
    if boundary == "retired":
        os._exit(42)
    path = writer.layout.path(current.id)
    moved = path.rename(writer.layout.trash/path.name)
    if boundary == "moved":
        os._exit(42)
    moved.unlink()
    if boundary == "unlinked":
        os._exit(42)
    raise AssertionError(boundary)


@pytest.mark.parametrize("boundary", ("part", "rename", "committed", "uncommitted", "retired", "moved", "unlinked"))
def test_process_loss_on_each_side_of_the_commit(tmp_path, boundary):
    with ci.Catalog(tmp_path, write=True, create=True) as writer:
        keep = writer.publish(stage(writer, 1))
        writer.edit(writer.preview(ci.Selection()), "keep")
        foreign = writer.layout.staging/"private.data"
        foreign.write_bytes(b"mine")
    folder = Path(__file__).resolve()
    command = [sys.executable, "-B", "-c",
               "import runpy,sys; from pathlib import Path; "
               "runpy.run_path(sys.argv[1])['child'](Path(sys.argv[2]), sys.argv[3])",
               str(folder), str(tmp_path), boundary]
    env = dict(os.environ, USERPROFILE=str(tmp_path), HOME=str(tmp_path))
    run = subprocess.run(command, env=env, cwd=folder.parents[2], timeout=30, capture_output=True)
    assert run.returncode == 42, run.stderr.decode(errors="replace")
    present = boundary in ("committed", "uncommitted")
    other = item(2)
    for _ in range(2):
        with ci.Catalog(tmp_path, write=True) as writer:
            assert not writer.recover().failed
            assert writer.db.execute("PRAGMA quick_check").fetchone() == ("ok",)
            totals = writer.totals()
            assert not totals.reserved and not totals.retiring
            assert totals.protected == keep.allocated
            assert writer.get(keep.id).protected and writer.layout.path(keep.id).is_file()
            second = writer.get(other.id)
            assert bool(second) == present
            assert totals.live == keep.allocated + (second.allocated if present else 0)
            assert bool(writer.lookup(LAB, [other.tag])[other.tag]) == present
            assert len(list(writer.layout.objects.glob("*/*/*.aopg"))) == 1+int(present)
            assert list(writer.layout.staging.iterdir()) == [foreign] and foreign.read_bytes() == b"mine"
            assert not list(writer.layout.trash.iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 sharing violations")
def test_open_handle_keeps_tombstone_charged_until_restart(tmp_path):
    with ci.Catalog(tmp_path, write=True, create=True) as writer:
        row = writer.publish(stage(writer, 1))
        path = writer.layout.path(row.id)
        with path.open("rb") as lock:
            report = writer.edit(writer.preview(ci.Selection()), "delete")
            assert report.failed and report.pending == row.allocated
            assert not writer.lookup(LAB, [row.tag])[row.tag]
            assert writer.totals().retiring == row.allocated
            assert lock.read() == row.id * 256
    with ci.Catalog(tmp_path, write=True) as writer:
        assert writer.recover().freed == row.allocated
        assert not writer.totals().retiring and not path.exists()


def test_redirected_shard_cannot_remove_an_unrelated_folder(tmp_path):
    with ci.Catalog(tmp_path, write=True, create=True) as writer:
        row = writer.publish(stage(writer, 1))
        asset = writer.layout.path(row.id)
        # Even a redirection to the very same file ID must fail.
        relocated = asset.parent.rename(tmp_path/"relocated")
        if sys.platform == "win32":
            import _winapi
            _winapi.CreateJunction(str(relocated), str(asset.parent))
        else:
            asset.parent.symlink_to(relocated, target_is_directory=True)
        with pytest.raises(SetupError):
            writer.layout.path(row.id)
        report = writer.edit(writer.preview(ci.Selection()), "delete")
        assert report.failed and report.pending == row.allocated
        assert (relocated/asset.name).read_bytes() == row.id*256
