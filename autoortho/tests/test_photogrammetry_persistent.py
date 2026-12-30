"""No real provider, user profile, simulator or mount."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import time

import pytest

from autoortho.photogrammetry import bc1, cache_format as fmt, cache_index as ci
from autoortho.photogrammetry.cache_paths import SetupError, read_file
from autoortho.photogrammetry.cache_policy import LAB, EARTH
from autoortho.photogrammetry.elevation import LEVEL
from autoortho.photogrammetry.geo import Cell, below
from autoortho.photogrammetry.protocol import State
from autoortho.photogrammetry.scenery import Asset
from autoortho.photogrammetry.store import Store


def workspace(base):
    base.mkdir()
    store = Store(base, 240 << 20, free_space=0)
    store.reconcile(State(0, 1, 1, {}, {}, {}))
    return store


def model(folder, cell=None, lod=16, side=512, lit=0, transform=lambda obj: obj, raw=False):
    cell = cell or Cell.at(19.42, -99.12)
    details = dict(provider="Google Earth", grid=cell.key, version=10, level=lod, terrain=[2222.]*225,
                   water="0x0", airport=hashlib.sha256(b"").hexdigest())
    revision = hashlib.sha256(json.dumps(details, sort_keys=True).encode()).hexdigest()
    details.update(epoch=73, ground_dm=LEVEL.hex(), atlas=side)
    obj = (b"I\n800\nOBJ\n\nTEXTURE texture.dds\n"+(bc1.LIT_DIRECTIVE if lit else b"")+
           b"POINT_COUNTS 3 0 0 3\n" +
           b"".join(f"VT {x}.000 0.000 {z}.000 0.0000 1.0000 0.0000 0.000000 1.000000\n".encode()
                    for x, z in [(0, 0), (1, 0), (1, 1)])+
           b"IDX 0\nIDX 1\nIDX 2\nTRIS 0 3\n")
    tex = bc1._header(side)[0]
    if raw:
        tex[128:] = os.urandom(len(tex)-128)
    asset = Asset(transform(obj), bytes(tex), 2222., 1, 0, 0, lit=bytes(bc1._header(lit)[0]) if lit else b"")
    row = folder.write(cell, cell.ident, lod, asset, revision, details)
    now = int(time.time())
    identity = fmt.BuildIdentity(LAB.provider, LAB.dataset, LAB.generation, 73, cell.ident, lod,
                                 0, "f"*64, revision, "a"*64, "b"*64, 1, side, False, "", 2222.)
    receipt = fmt.BuildReceipt(identity, now, now+3600, "lit" if lit else "unlit")
    folder.release(row.asset)
    return fmt.from_folder(folder.folder(row.asset), receipt, folder.records[row.asset])


def save(index, folder, meta):
    path = index.start(meta.entry.id, meta.reserve+4096)
    entry = fmt.pack(folder.folder(meta.row.asset), meta, path)
    return index.publish(entry)


def restore(store, index, entry, identity, check=lambda: None):
    with read_file(index.layout.path(entry.id)) as stream:
        meta, descriptors = fmt.open_entry(stream, entry, identity)
        return store.restore(meta, fmt.members(stream, meta, descriptors, check), check)


def levels():
    cell = Cell.at(19.42, -99.12)
    for lod in [14, 15]:
        yield cell.parent(lod), lod
    yield cell, 16
    yield cell, 18
    for _ in range(4):
        cell = Cell.of(below(cell.ident)[3])
        yield cell, cell.base
        yield cell, cell.sharpest


@pytest.mark.parametrize("cell,lod", tuple(levels()))
def test_seed_new_catalog_new_workspace_round_trip(tmp_path, cell, lod):
    side = (512, 1024, 2048)[lod % 3]
    lit = 0 if lod % 2 else side//4
    with workspace(tmp_path/"write") as source, ci.Catalog(tmp_path, write=True, create=True) as writer:
        meta = model(source, cell, lod, side, lit)
        entry = save(writer, source, meta)
        rec = replace(source.records[entry.asset])
        files = {f: (source.folder(entry.asset)/f).read_bytes() for f in rec.files}
        source.trim(all_unused=True)
        assert not source.records
    with workspace(tmp_path/"read") as target, ci.Catalog(tmp_path) as reader:
        assert reader.lookup(LAB, [entry.tag])[entry.tag] == (entry,)
        assert not reader.lookup(EARTH, [entry.tag])[entry.tag]
        assert not reader.lookup(LAB, [entry.tag], now=entry.expires)[entry.tag]
        assert not reader.lookup(LAB, [entry.tag], now=entry.created-1)[entry.tag]
        assert restore(target, reader, entry, meta.receipt.identity) == (rec.row, False)
        assert target.records[entry.asset] == rec
        assert {f: (target.folder(entry.asset)/f).read_bytes() for f in rec.files} == files
        assert restore(target, reader, entry, meta.receipt.identity) == (rec.row, True)
        assert target.reserved == 0 and target.queued == {entry.asset}


@pytest.mark.parametrize("change", [
    lambda obj: obj.replace(b"IDX 2", b"IDX 3"),
    lambda obj: obj.replace(b"IDX 1", b"IDX -1"),
    lambda obj: obj.replace(b"texture.dds", b"../unsafe.dds"),
    lambda obj: obj.replace(b"0.000", b"NaN", 1),
    lambda obj: obj.replace(b"POINT_COUNTS 3", b"POINT_COUNTS 4"),
    lambda obj: obj + b"TRIS 0 3\n",
    lambda obj: obj.replace(b"IDX 1", b"LIGHT 1"),
])
def test_untrusted_bytes_rejected_even_with_correct_hashes(tmp_path, change):
    with workspace(tmp_path/"build") as source, workspace(tmp_path/"read") as target, \
            ci.Catalog(tmp_path, write=True, create=True) as index:
        meta = model(source, transform=change)
        entry = save(index, source, meta)
        with pytest.raises(ValueError):
            restore(target, index, entry, meta.receipt.identity)
        assert not target.records and not target.reserved and not list(target.tiles.iterdir())


def test_raw_corruption_identity_and_cancellation(tmp_path):
    with workspace(tmp_path/"build") as source, workspace(tmp_path/"read") as target, \
            ci.Catalog(tmp_path, write=True, create=True) as index:
        meta = model(source, raw=True)
        entry = save(index, source, meta)
        ident = meta.receipt.identity
        with pytest.raises(ValueError):
            restore(target, index, entry, replace(ident, heights="c"*64))
        with pytest.raises(ValueError):
            restore(target, index, entry, replace(ident, epoch=102))
        assert entry.stored > 130000
        calls = 0

        def stop():
            nonlocal calls
            calls += 1
            if calls >= 4:
                raise InterruptedError

        with pytest.raises(InterruptedError):
            restore(target, index, entry, ident, stop)
        path = index.layout.path(entry.id)
        original = path.read_bytes()
        for offset in (0, 4, 8, 14, 20, 32, 62, 95, 96, 98, 112, 149, 199, -1):
            bad = bytearray(original)
            bad[offset] ^= 1
            path.write_bytes(bad)
            with pytest.raises(ValueError):
                restore(target, index, entry, ident)
        for bad in (original[:-1], original+b"x"):
            path.write_bytes(bad)
            with pytest.raises(ValueError):
                restore(target, index, entry, ident)
        assert not target.records and not target.reserved and not list(target.tiles.iterdir())
        index.quarantine(entry.id)
        assert not index.lookup(LAB, [entry.tag])[entry.tag]
        assert index.reclaim().freed


def test_ownership_preview_and_edit(tmp_path):
    assert ci.inspect(tmp_path)[0] == ci.Totals()
    assert not list(tmp_path.iterdir())
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as writer:
        meta = model(source)
        first = save(writer, source, meta)
        assert source.borrow(first.asset) and source.borrow(first.asset)
        source.give_back(first.asset)
        source.trim(all_unused=True)
        assert first.asset in source.records
        source.give_back(first.asset)
        source.trim(all_unused=True)
        assert not source.records
        review = ci.preview(tmp_path)
        with pytest.raises(SetupError):
            ci.edit(tmp_path, review, "delete")
        writer.touch([first.id], int(time.time()))
        with pytest.raises(SetupError):
            writer.edit(review, "delete")
        second = save(writer, source, model(source, lod=18, lit=128))
        assert first.id != second.id
        totals, degrees, _ = ci.inspect(tmp_path)
        assert degrees[19, -100].count == 2 and totals.live == first.allocated + second.allocated
        assert ci.inspect(tmp_path, {(19, -100)})[1][19, -100, first.sub].size == totals.live
        fine = ci.Selection(frozenset({(19, -100, first.sub)}), 18)
        preview = ci.preview(tmp_path, fine)
        assert preview.count == preview.remaining == 1
        assert writer.edit(preview, "keep").changed == 1
        assert writer.totals().protected == second.allocated
        writer.trim(1)
        assert writer.get(first.id) is None and writer.get(second.id)
    review = ci.preview(tmp_path)
    with pytest.raises(SetupError):
        ci.edit(tmp_path, review, "delete")
    result = ci.edit(tmp_path, review, "delete", allow_kept=True)
    assert result.freed == second.allocated and ci.inspect(tmp_path)[0].live == 0


@pytest.mark.parametrize("renamed", (False, True))
def test_recovery_of_uncommitted_names(tmp_path, renamed):
    key = b"z"*32
    with ci.Catalog(tmp_path, write=True, create=True) as index:
        part = index.start(key, 4096)
        part.write_bytes(b"interrupted")
        foreign = index.layout.staging/"mine.txt"
        foreign.write_text("keep")
        if renamed:
            part = part.rename(index.layout.path(key, create=True))
    with ci.Catalog(tmp_path, write=True) as index:
        index.recover()
        assert not part.exists() and not index.get(key) and not index.totals().reserved
        assert foreign.read_text() == "keep"


def test_no_foreign_or_linked_file_is_removed(tmp_path):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        entry = save(index, source, model(source))
        file = index.layout.path(entry.id)
        os.link(file, tmp_path/"mine")
        result = index.edit(index.preview(ci.Selection()), "delete")
        assert result.failed == 1 and result.pending == entry.allocated
        assert index.totals().retiring == entry.allocated and not index.totals().live
        assert (tmp_path/"mine").exists() and file.exists()
        (tmp_path/"mine").unlink()
    with ci.Catalog(tmp_path, write=True) as index:
        index.recover()
        assert not index.get(entry.id) and not file.exists()


def test_unowned_cache_directory(tmp_path):
    root = tmp_path/"photogrammetry"
    root.mkdir()
    (root/"private").write_bytes(b"keep")
    with pytest.raises(SetupError):
        ci.Catalog(tmp_path, write=True, create=True)
    assert [p.name for p in root.iterdir()] == ["private"]


@pytest.mark.parametrize("saved", [False, True])
def test_short_first_marker_write_allows_a_clean_retry(tmp_path, monkeypatch, saved):
    original = Path.open

    def short_open(path, mode="r", *args, **kwargs):
        stream = original(path, mode, *args, **kwargs)
        if mode == "xb" and path.name.startswith(".autoortho-photo"):
            write = stream.write

            def partial(data):
                write(data[:3])
                raise OSError("disk full")
            stream.write = partial
        return stream

    def open_store():
        return ci.Catalog(tmp_path, write=True, create=True) if saved else Store(tmp_path, 64 << 20)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", short_open)
        with pytest.raises(OSError, match="disk full"):
            open_store()
    with open_store():
        pass


def test_full_disk_during_catalog_creation_does_not_poison_retry(tmp_path, monkeypatch):
    connect = ci.sqlite3.connect

    def one_page(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.execute("PRAGMA max_page_count=1")
        return db

    with monkeypatch.context() as patch:
        patch.setattr(ci.sqlite3, "connect", one_page)
        with pytest.raises(ci.sqlite3.OperationalError) as caught:
            ci.Catalog(tmp_path, write=True, create=True)
        assert caught.value.sqlite_errorcode == ci.sqlite3.SQLITE_FULL
    loc = ci.Layout(tmp_path)
    assert not loc.db.exists()
    with ci.Catalog(tmp_path, write=True, create=True) as writer:
        assert writer.totals().live == 0
    with ci.Catalog(tmp_path) as reader:
        assert reader.totals().root == loc.identity


@pytest.mark.parametrize("journaled", [True, False])
def test_reset_after_a_short_part_can_reopen_without_deleting_unknown_data(tmp_path, journaled):
    from autoortho.photogrammetry import cache_repair

    key = b"p"*32
    with ci.Catalog(tmp_path, write=True, create=True) as index:
        loc = index.layout
        part = index.start(key, 4096) if journaled else loc.staging/(key.hex()+".part")
        part.write_bytes(b"unfinished")
        index.db.execute("DROP TABLE overview")
    approved = cache_repair.review(tmp_path)
    result = cache_repair.reset(tmp_path, approved)
    assert not result.failed and result.changed == approved.files
    with ci.Catalog(tmp_path, write=True, create=True) as writer:
        assert not writer.totals().reserved
        if journaled:
            assert not part.exists()
            writer.start(key, 4096)
            writer.abandon(key)
        else:
            assert part.read_bytes() == b"unfinished"
            with pytest.raises(FileExistsError):
                writer.start(key, 4096)
    with ci.Catalog(tmp_path) as reader:
        assert reader.overview() == {}


@pytest.mark.parametrize("folder", ["objects", "trash"])
def test_reset_checks_for_unrecognized_blockers_before_removing_anything(tmp_path, folder):
    from autoortho.photogrammetry import cache_repair

    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        good = save(index, source, model(source))
        loc = index.layout
        index.db.execute("DROP TABLE overview")
    approved = cache_repair.review(tmp_path)
    foreign = getattr(loc, folder)/"private"
    foreign.write_bytes(b"keep")
    with pytest.raises(SetupError):
        cache_repair.reset(tmp_path, approved)
    assert loc.db.exists() and loc.path(good.id).exists() and foreign.read_bytes() == b"keep"


def test_missing_model_table_in_an_owned_v1_catalog_can_be_reset(tmp_path):
    from autoortho.photogrammetry import cache_repair

    with ci.Catalog(tmp_path, write=True, create=True) as index:
        index.db.execute("DROP TABLE model")
    approved = cache_repair.review(tmp_path)
    assert not cache_repair.reset(tmp_path, approved).failed
    with ci.Catalog(tmp_path, write=True, create=True) as index:
        assert index.totals().live == 0


def test_interrupted_reset_after_database_removal_can_reopen_empty_shards(tmp_path):
    with ci.Catalog(tmp_path, write=True, create=True) as index:
        loc = index.layout
        path = loc.path(b"x"*32, create=True)
    loc.db.unlink()
    # A file, even inside an otherwise empty shard, still needs review.
    path.write_bytes(b"keep")
    with pytest.raises(SetupError):
        ci.Catalog(tmp_path, write=True, create=True)
    assert path.read_bytes() == b"keep"
    path.unlink()
    with ci.Catalog(tmp_path, write=True, create=True) as index:
        assert index.totals().live == 0


def test_reset_stops_before_deleting_good_models_beside_an_orphan_journal(tmp_path):
    from autoortho.photogrammetry import cache_repair

    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        good = save(index, source, model(source))
        loc = index.layout
    loc.db.unlink()
    journal = loc.version/(loc.db.name+"-journal")
    journal.write_bytes(b"keep")
    with pytest.raises(SetupError):
        cache_repair.review(tmp_path)
    assert journal.read_bytes() == b"keep" and loc.path(good.id).exists()


def test_reset_cannot_bypass_protection_or_replace_newer_catalog(tmp_path):
    from autoortho.photogrammetry import cache_repair

    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        first = save(index, source, model(source))
        index.edit(index.preview(ci.Selection()), "keep")
        loc = index.layout
        extra = loc.version/"mine"
        extra.write_bytes(b"leave alone")
        with pytest.raises(SetupError):
            cache_repair.review(tmp_path)
    with pytest.raises(SetupError, match="readable"):
        cache_repair.review(tmp_path)
    with ci.Catalog(tmp_path, write=True) as index:
        index.db.execute("PRAGMA user_version=2")
    with pytest.raises(SetupError):
        cache_repair.review(tmp_path)
    assert loc.path(first.id).exists()
    with ci.sqlite3.connect(loc.db) as db:
        db.execute("PRAGMA user_version=1")
        db.execute("DROP TABLE overview")
    db.close()
    reviewed = cache_repair.review(tmp_path)
    assert reviewed.files >= 2
    path = loc.path(first.id)
    original = path.read_bytes()
    path.write_bytes(b"mine")
    with pytest.raises(SetupError):
        cache_repair.reset(tmp_path, reviewed)
    assert path.read_bytes() == b"mine"
    path.write_bytes(original)
    assert cache_repair.reset(tmp_path, cache_repair.review(tmp_path)).freed
    assert not loc.db.exists() and extra.read_bytes() == b"leave alone"
    with ci.Catalog(tmp_path, create=True, write=True) as index:
        assert index.totals().live == index.totals().protected == 0


def test_lease_quarantine_retry_and_expiry_override(tmp_path):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        first = save(index, source, model(source))
        index.can_retire = lambda entry: False
        assert not index.quarantine(first.id) and index.get(first.id).state == ci.LIVE
        index.can_retire = lambda entry: True
        assert index.quarantine(first.id)
        assert index.reclaim(leased={first.id}).pending == first.allocated
        assert index.reclaim().freed == first.allocated
        second = save(index, source, model(source, lod=18))
        index.edit(index.preview(ci.Selection()), "keep")
        assert not index.trim(1).freed
        assert index.trim(100 << 20, now=second.expires).freed == second.allocated
        assert not index.totals().protected


def test_reservation_interruption_never_adopts_empty_foreign_file(tmp_path):
    key = b"x"*32
    with ci.Catalog(tmp_path, write=True, create=True) as index:
        part = index.layout.staging/(key.hex()+".part")
        part.touch()
        with pytest.raises(FileExistsError):
            index.start(key, 8192)
        index.db.execute("INSERT INTO intent VALUES(?,8192,'')", (key,))
        index.recover()
        assert part.exists() and index.totals().reserved == 8192


def test_compressed_stream_rejects_tail_bomb_truncation_and_wrong_digest():
    from io import BytesIO
    payload = b"X"*(2*fmt.CHUNK+111)
    frame = fmt.zstd.compress(payload)
    sha = fmt.digest(payload)

    def read(data, length=len(payload), digest=sha):
        return b"".join(fmt._decode(BytesIO(data), (fmt.ZSTD, len(data), length, digest), lambda: None))

    assert read(frame) == payload
    for bad in (frame[:-1], frame+frame, frame+b"\0", b"not compressed"):
        with pytest.raises(ValueError):
            read(bad)
    for length in (1, len(payload)-1, len(payload)+1):
        with pytest.raises(ValueError):
            read(frame, length)
    with pytest.raises(ValueError):
        read(frame, digest=bytes(32))


def test_workspace_priority_and_generation_change(tmp_path):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        meta = model(source)
        stage = index.start(meta.entry.id, meta.reserve+4096)
        entry = fmt.pack(source.folder(meta.row.asset), meta, stage)
        calls = 0

        def check():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise InterruptedError

        with pytest.raises(InterruptedError):
            index.publish(entry, check=check)
        assert not index.get(entry.id)
        index.recover()
        assert not index.totals().reserved and not index.layout.path(entry.id).exists()
        source.cache_reserved = 1 << 62
        from autoortho.photogrammetry.store import Full
        with pytest.raises(Full):
            source.reserve(4096)
        assert source.cancel_save.is_set() and not source.reserved


def test_native_and_portable_scanners_agree_at_chunk_boundaries():
    if not (helper := os.environ.get("AO_TEST_PHOTO_CACHE_HELPER")):
        pytest.skip("Set AO_TEST_PHOTO_CACHE_HELPER to a newly built SDK-host lighting helper")
    scanner = fmt._bind_scanner(Path(helper))
    header = b"I\n800\nOBJ\n\nTEXTURE texture.dds\nPOINT_COUNTS 3 0 0 12\n"
    vertices = b"VT 1.000 -2.345 0.000 0.0000 1.0000 0.0000 0.000000 1.000000\n"*3
    indices = b"IDX10 1 2 0 2 1 0 2 0 1 0\nIDX 1\nIDX 2\nTRIS 0 12\n"
    obj = header+vertices+indices

    def valid(source, check, n):
        verifier = fmt.ObjectCheck(4, False)
        verifier.scanner = check
        try:
            for pos in range(0, len(source), n):
                verifier.feed(source[pos:pos+n])
            verifier.finish()
            return True
        except ValueError:
            return False

    for n in (1, 7, 31, 64, 160, 2048):
        assert valid(obj, scanner, n) and valid(obj, None, n)
        for bad in (obj[:-1], obj+b"TRIS 0 12\n", header+vertices+indices.replace(b" 0 2 ", b" 0 3 "),
                    obj.replace(b"-2.345", b"NaN"), obj.replace(b"1.0000 ", b"7.0000 "),
                    obj.replace(b"IDX 2", b"IDX -1"), obj.replace(b"0.000000", b"0.0\0"),
                    obj.replace(b"IDX10", b"IDX09"), obj.replace(b"VT", b"ATTR_texture")):
            assert not valid(bad, scanner, n) and not valid(bad, None, n)
    # Mutate every position separately. A change between valid numeric
    # values may still parse, but both validators must agree.
    for i in range(len(obj)):
        value = obj[:i]+bytes([obj[i]^1])+obj[i+1:]
        assert valid(value, scanner, 61) == valid(value, None, 61)


def test_status_packet_keeps_control_when_trace_samples_are_full():
    from autoortho.photogrammetry.worker import _status_packet
    from autoortho.photogrammetry.coordination import unpack, MAX_PACKET

    key = b"x"*16
    status = dict(camera=True, source_bytes=4200, provider_stop={"reason": "denied"},
                  saved_3d={"persistent": 82, "disk": 1024}, latest={"detail": list(range(4000))},
                  nearby_levels={"a": 22}, projected_levels={"a": [10, 9, 18, 18, 1024]})
    for extra in ("", "X"*9000):
        packet = _status_packet(key, dict(status, optional=extra), seq=42, request=123)
        assert len(packet) <= MAX_PACKET
        message = unpack(packet, key)
        assert (message["seq"], message["request"]) == (42, 123)
        for name in ("provider_stop", "camera", "source_bytes", "saved_3d"):
            assert message["status"][name] == status[name]


@pytest.mark.parametrize("renamed", [False, True])
def test_reviewed_clear_covers_only_the_same_interrupted_writes(tmp_path, renamed):
    first, second = b"a"*32, b"b"*32
    with ci.Catalog(tmp_path, create=True, write=True) as index:
        part = index.start(first, 16384)
        part.write_bytes(b"a"*8192)
    original = ci.review_all(tmp_path)
    assert original.removable and original.reserved == 16384
    assert not original.count and not original.size
    assert not ci.preview(tmp_path, ci.Selection(frozenset())).removable
    with ci.Catalog(tmp_path, write=True) as index:
        index.abandon(first)
        part = index.start(second, 16384)
        part.write_bytes(b"b"*8192)
        if renamed:
            final = index.layout.path(second, create=True)
            part.rename(final)
            part = final
    with pytest.raises(SetupError, match="changed"):
        ci.purge(tmp_path, original)
    assert part.exists()
    reviewed = ci.review_all(tmp_path)
    assert ci.purge(tmp_path, reviewed, cancel=lambda: True).cancelled and part.exists()
    result = ci.purge(tmp_path, reviewed)
    assert not part.exists() and not result.pending and not result.failed
    assert result.freed >= 8192
    assert not ci.review_all(tmp_path).removable


def test_clear_retains_ambiguous_staging_file_and_its_reservation(tmp_path):
    with ci.Catalog(tmp_path, create=True, write=True) as index:
        part = index.start(b"x"*32, 4096)
        part.rename(tmp_path/"aside")
        part.write_bytes(b"unrecognized")
    result = ci.purge(tmp_path, ci.review_all(tmp_path))
    assert result.failed == 1 and result.pending == 4096
    assert part.read_bytes() == b"unrecognized"
    assert ci.review_all(tmp_path).reserved == 4096


def test_pressure_prefers_incompatible_versions_and_preserves_fitted_parents(tmp_path):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, create=True, write=True) as index:
        normal = save(index, source, model(source))
        whole = save(index, source, model(source, lod=18))
        cell = Cell.of(below(whole.cell)[0])
        split = save(index, source, model(source, cell=cell, lod=cell.sharpest))
        old = save(index, source, model(source, cell=Cell.at(19.55, -99.14)))
        # Give the incompatible product the newest timestamp and the parent
        # the oldest one. Preserve the latter until the split child is gone.
        for key, rank in [(whole, 0), (normal, 1), (split, 2), (old, 3)]:
            product = bytes(32) if key is old else normal.product
            index.db.execute("UPDATE model SET product=?,fit=?,last_used=? WHERE id=?",
                             (product, normal.fit, rank, key.id))
        assert normal.product != bytes(32)

        def pressure(*leased):
            return index.trim(1, leased=leased, limit=1, policy=LAB, product=normal.product)

        assert pressure().freed == old.allocated
        assert not index.get(old.id)
        assert pressure(normal.id).freed == split.allocated
        assert not index.get(split.id) and index.get(whole.id)
        assert pressure().freed == whole.allocated
        assert not index.get(whole.id) and index.get(normal.id)


def test_locked_retirements_cannot_starve_or_evict_healthy_models(tmp_path, monkeypatch):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        stale = [save(index, source, model(source, cell=Cell.at(19+i, -99.)))
                 for i in range(3)]
        live = save(index, source, model(source, cell=Cell.at(23., -99.), raw=True))
        for e in stale:
            assert index.quarantine(e.id)
        blocked, second, third = sorted(stale, key=lambda e: e.id)
        original = index._unlink

        def locked(entry):
            if entry.id == blocked.id:
                raise PermissionError("Sharing violation")
            return original(entry)

        monkeypatch.setattr(index, "_unlink", locked)
        assert not index.trim(0).freed
        assert index.reclaim(limit=1).failed == 1
        pending = index.totals().retiring
        assert pending == sum(e.allocated for e in stale)
        assert index.reclaim(limit=1).freed == second.allocated
        assert index.reclaim(limit=1).freed == third.allocated
        room = index.totals().disk - blocked.allocated
        assert index.trim(room).failed == 1
        assert index.get(live.id) and index.get(live.id).state == ci.LIVE
        assert index.totals().retiring == blocked.allocated
    for _ in range(2):
        with ci.Catalog(tmp_path, write=True) as index:
            index.recover()
            assert not index.totals().retiring
            assert index.get(live.id) and index.layout.path(live.id).exists()
            assert not index.get(blocked.id)


@pytest.mark.parametrize("step", ("retire", "trash", "unlink"))
def test_restart_at_each_physical_deletion_boundary(tmp_path, step):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        entry = save(index, source, model(source))
        neighbor = save(index, source, model(source, lod=18))
        with index.transaction(write=True):
            index._retire([entry])
        original = index.layout.path(entry.id)
        trash = index.layout.trash/original.name
        if step != "retire":
            original.rename(trash)
        if step == "unlink":
            trash.unlink()
        assert index.totals().retiring == entry.allocated
    for _ in range(2):
        with ci.Catalog(tmp_path, write=True) as index:
            assert not index.lookup(LAB, [entry.tag])[entry.tag]
            index.recover()
            assert not index.totals().retiring and index.totals().live == neighbor.allocated
            assert index.get(neighbor.id) and index.layout.path(neighbor.id).is_file()
            assert not original.exists() and not trash.exists()


def test_lookup_batches_compatible_variants_before_limiting_each_tag(tmp_path):
    from dataclasses import astuple

    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, create=True, write=True) as index:
        now = int(time.time())
        entry = save(index, source, model(source))
        second = save(index, source, model(source, lod=18))

        # Private catalog fixtures only. No corresponding payload may be opened.
        def variant(offset, **versions):
            row = replace(entry, created=now+offset, id=hashlib.sha256(str(offset).encode()).digest(), **versions)
            index.db.execute(f"INSERT INTO model({ci._COLUMNS}) VALUES({ci._VALUES})", astuple(row))
            return row

        variant(1)
        older = variant(2)
        newer = variant(3)
        incompatible = variant(4, product=bytes(32))
        variant(5, generation=entry.generation+1)
        variant(6, expires=now+9)
        variant(7, state=ci.QUARANTINE)
        variant(11)
        wanted = [entry.tag] + [(i, 16) for i in range(ci.BATCH+3)] + [second.tag, entry.tag]
        rows = index.lookup(LAB, iter(wanted), now+10, entry.product)
        assert list(rows) == list(dict.fromkeys(wanted))
        assert [tag for tag, values in rows.items() if values] == [entry.tag, second.tag]
        assert rows[entry.tag] == (newer, older) and rows[second.tag] == (second,)
        assert index.lookup(LAB, [entry.tag], now+10)[entry.tag] == (incompatible, newer)
        assert not index.lookup(replace(LAB, lifetime=0), [entry.tag], now+10)[entry.tag]
        assert not index.lookup(EARTH, wanted, now+10)[entry.tag]
        assert index.lookup(LAB, []) == {}


def test_early_catalog_without_degree_summary_keeps_the_same_overview(tmp_path):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, create=True, write=True) as index:
        entry = save(index, source, model(source))
        neighbor = save(index, source, model(source, cell=Cell.at(19.57, -99.14), lod=18))
        snapshot = index.overview()
        key = entry.lat, entry.lon
        assert snapshot[key].count == 2
        assert snapshot[key].size == entry.allocated + neighbor.allocated
        index.db.execute("DROP TABLE degree")
    with ci.Catalog(tmp_path, write=True) as index:
        assert not index.degrees and index.overview() == snapshot
        now = int(time.time())+10
        index.touch([entry.id], now)
        assert index.overview()[key].used == now
        assert index.quarantine(entry.id)
        assert index.overview()[key].size == neighbor.allocated
        assert index.overview([key])[(key[0], key[1], neighbor.sub)].count == 1
    with ci.Catalog(tmp_path) as index:
        assert not index.degrees and index.overview()[key].count == 1


@pytest.mark.parametrize("change", ("generation", "disabled"))
def test_stopped_maintenance_retires_a_revoked_policy_even_if_kept(tmp_path, monkeypatch, change):
    from autoortho.photogrammetry import cache_policy

    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        entry = save(index, source, model(source))
        index.edit(index.preview(ci.Selection()), "keep")
        assert index.totals().protected == entry.allocated
    revoked = replace(LAB, generation=LAB.generation+1) if change == "generation" else replace(LAB, lifetime=0)
    monkeypatch.setattr(cache_policy, "LAB", revoked)
    with ci.Catalog(tmp_path) as index:
        assert not index.lookup(LAB, [entry.tag])[entry.tag]
        assert not index.lookup(revoked, [entry.tag])[entry.tag]
    assert not ci.clean(tmp_path, 0).freed
    assert ci.clean(tmp_path, 100 << 20).freed == entry.allocated
    assert not ci.summary(tmp_path).protected


def test_quota_keeps_close_detail_over_newer_far_models(tmp_path):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, create=True, write=True) as index:
        near = save(index, source, model(source, lod=18))
        far = save(index, source, model(source, cell=Cell.at(19.55, -99.14)))
        for entry, rank, age in [(near, 28, 1), (far, 16, 2)]:
            index.db.execute("INSERT INTO ground VALUES(?,?,?,?,?)",
                             (entry.id, entry.cell, entry.created, rank, b""))
            index.db.execute("UPDATE model SET last_used=? WHERE id=?", (age, entry.id))
        assert index.trim(1, limit=1).freed == far.allocated
        assert index.get(near.id) and not index.get(far.id)
        assert index.trim(1, priority=16).freed == 0
        assert index.get(near.id)
        assert index.trim(1, now=near.expires, priority=16).freed == near.allocated
        assert not index.db.execute("SELECT 1 FROM ground").fetchone()


def test_copy_reuses_every_model_and_allows_trim_and_clear(tmp_path):
    import shutil

    copied = tmp_path/"copy"
    models = {}
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        for lod in (16, 18):
            meta = model(source, lod=lod)
            row = save(index, source, meta)
            rec = source.records[row.asset]
            files = {name: (source.folder(row.asset)/name).read_bytes() for name in rec.files}
            models[row.id] = meta, rec.row, files
        # Include an original v1 dev-ino stamp, even if new saves change.
        index.db.execute("UPDATE model SET stamp=? WHERE id=?",
                         (ci.file_id(index.layout.path(row.id).lstat()), row.id))
    shutil.copytree(index.layout.root, copied/ci.ROOT)
    with workspace(tmp_path/"read") as target, ci.Catalog(copied, write=True) as moved:
        for key, (meta, original, files) in models.items():
            entry, = moved.lookup(LAB, [meta.entry.tag])[meta.entry.tag]
            assert entry.id == key
            assert not moved.layout.path(key).samefile(index.layout.path(key))
            assert restore(target, moved, entry, meta.receipt.identity) == (original, False)
            assert {name: (target.folder(entry.asset)/name).read_bytes() for name in files} == files
        assert moved.trim(1, limit=1).freed
        assert moved.preview(ci.Selection()).count == 1
    result = ci.purge(copied, ci.review_all(copied))
    assert result.freed and not result.failed and not result.pending
    assert not list(moved.layout.objects.glob("*/*/*.aopg"))
    assert ci.review_all(tmp_path).count == 2


@pytest.mark.parametrize("change", ["inplace", "other", "checksum", "inplace_checksum", "trash"])
def test_foreign_model_never_displayed_or_deleted(tmp_path, change):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        meta = model(source)
        entry = save(index, source, meta)
        path = index.layout.path(entry.id)
        data = path.read_bytes()
        if change == "other":
            other = save(index, source, model(source, lod=18))
            data = index.layout.path(other.id).read_bytes()
        elif change.endswith("checksum"):
            data = data[:64]+bytes(32)+data[96:]
        else:
            data = b"x"*len(data)
    if not change.startswith("inplace"):
        path.rename(tmp_path/"old")
    if change == "trash":
        path = index.layout.trash/path.name
    path.write_bytes(data)
    with workspace(tmp_path/"read") as target, ci.Catalog(tmp_path, write=True) as writer:
        if change != "trash":
            with pytest.raises(ValueError):
                restore(target, writer, entry, meta.receipt.identity)
            assert not target.records
        assert writer.quarantine(entry.id)
        result = writer.reclaim()
        assert result.failed and result.pending == entry.allocated
        assert path.read_bytes() == data


def test_publish_accepts_changed_file_ids_after_pack_and_rename(tmp_path, monkeypatch):
    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        meta = model(source)
        part = index.start(meta.entry.id, meta.reserve+4096)
        entry = fmt.pack(source.folder(meta.row.asset), meta, part)
        # Model allocation and cross-directory moves as new directory entries.
        part.rename(tmp_path/"allocated")
        part.write_bytes((tmp_path/"allocated").read_bytes())
        rename = Path.rename

        def relocate(path, dest):
            if path == part:
                rename(path, tmp_path/"moved")
                dest.write_bytes((tmp_path/"moved").read_bytes())
                return dest
            return rename(path, dest)

        monkeypatch.setattr(Path, "rename", relocate)
        saved = index.publish(entry)
        assert saved.stamp == ci.file_id(index.layout.path(entry.id).lstat())
        assert index.trim(1).freed


@pytest.mark.parametrize("where", ["part", "renamed", "trash"])
def test_copy_recovers_verified_interrupted_models(tmp_path, where):
    import shutil

    with workspace(tmp_path/"build") as source, ci.Catalog(tmp_path, write=True, create=True) as index:
        meta = model(source)
        part = index.start(meta.entry.id, meta.reserve+4096)
        row = fmt.pack(source.folder(meta.row.asset), meta, part)
        if where == "renamed":
            part.rename(index.layout.path(row.id, create=True))
        elif where == "trash":
            index.publish(row)
            assert index.quarantine(row.id)
            path = index.layout.path(row.id)
            path.rename(index.layout.trash/path.name)
    copied = tmp_path/"copy"
    shutil.copytree(index.layout.root, copied/ci.ROOT)
    with ci.Catalog(copied, write=True) as moved:
        result = moved.recover()
        assert result.freed and not result.failed
        assert not moved.totals().reserved and not moved.totals().retiring
        assert not list(moved.layout.root.rglob(row.id.hex()+".*"))


def test_failed_intent_stamp_rolls_back_own_empty_part(tmp_path):
    key = b"i"*32
    with ci.Catalog(tmp_path, write=True, create=True) as index:
        index.db.execute("""CREATE TEMP TRIGGER fail_stamp BEFORE UPDATE OF stamp ON intent
                            BEGIN SELECT RAISE(ABORT, 'stamp failed'); END""")
        with pytest.raises(ci.sqlite3.IntegrityError, match="stamp failed"):
            index.start(key, 8192)
        assert not index._part(key).exists() and not index.totals().reserved


@pytest.mark.parametrize("change", ["none", "replace", "fill"])
def test_reviewed_clear_of_zero_byte_unstamped_part(tmp_path, change):
    key = b"i"*32
    with ci.Catalog(tmp_path, write=True, create=True) as index:
        index.db.execute("INSERT INTO intent VALUES(?,8192,'')", (key,))
        part = index._part(key)
        part.touch()  # Process lost after exclusive creation, before recording the file ID.
    reviewed = ci.review_all(tmp_path)
    assert reviewed.reserved == 8192 and reviewed.removable
    if change == "none":
        assert ci.purge(tmp_path, reviewed, cancel=lambda: True).cancelled and part.exists()
        result = ci.purge(tmp_path, reviewed)
        assert not result.failed and not result.pending and not part.exists()
        with ci.Catalog(tmp_path, write=True) as index:
            assert index.start(key, 8192) == part
            index.abandon(key)
    else:
        if change == "replace":
            part.rename(tmp_path/"original")
            part.touch()
        else:
            part.write_bytes(b"private")
        with pytest.raises(SetupError, match="changed"):
            ci.purge(tmp_path, reviewed)
        assert part.exists() and ci.summary(tmp_path).reserved == 8192
        if change == "fill":
            result = ci.purge(tmp_path, ci.review_all(tmp_path))
            assert result.failed and result.pending == 8192 and part.read_bytes() == b"private"


@pytest.mark.skipif(os.name != "nt", reason="Windows opens a handle to query allocation")
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_overhead_tolerates_disappearing_sidecar(tmp_path, monkeypatch, suffix):
    from autoortho.photogrammetry import cache_paths

    with ci.Catalog(tmp_path, write=True, create=True) as index:
        layout = index.layout
    expected = layout.overhead()
    side = layout.db.with_name(layout.db.name+suffix)
    side.write_bytes(b"sidecar")
    original = cache_paths.read_file

    def disappear(path):
        if path == side:
            path.unlink()
        return original(path)

    monkeypatch.setattr(cache_paths, "read_file", disappear)
    assert layout.overhead() == expected
    assert not side.exists()
    foreign = tmp_path/"private"
    foreign.write_bytes(b"private")
    side.hardlink_to(foreign)
    with pytest.raises(SetupError):
        layout.overhead()
