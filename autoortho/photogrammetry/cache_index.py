"""The on-disk 3D catalog. One connection per owner thread.

Only the writer may move objects. A GUI snapshot holds a short WAL read
transaction and never opens a model. There are no filenames in the database.
"""
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass, field, fields, replace
from functools import lru_cache
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import NamedTuple

from .cache_paths import DB_FILES, Layout, ROOT, SetupError, allocation, plain, read_file, shards
from .cache_policy import policies, policy_for

APP = 0x414f5047
SCHEMA = 1
LIVE, RETIRING, QUARANTINE = range(3)
BLOCK = 4096
BATCH = 128


def area(lat, lon):
    """Exactly one degree and one smaller area own a model, by its centre."""
    if not math.isfinite(lon) or not -90 <= lat <= 90:
        raise ValueError("Invalid model position")
    lon = (lon + 180) % 360 - 180
    y, x = min(89, math.floor(lat)), math.floor(lon)
    return y, x, min(31, math.floor((lat-y)*32))*32 + min(31, math.floor((lon-x)*32))


def bounds(key):
    y, x, sub = key
    south, west = y + (sub//32)/32, x + (sub%32)/32
    return south, west, south+1/32, west+1/32


@dataclass(frozen=True, slots=True)
class Entry:
    id: bytes
    manifest: bytes
    provider: str
    dataset: str
    generation: int
    epoch: int
    cell: int
    lod: int
    family: int
    recipe: bytes
    product: bytes
    atlas: int
    lit: int
    lat: int
    lon: int
    sub: int
    south: float
    west: float
    north: float
    east: float
    stored: int
    allocated: int
    expanded: int
    created: int
    expires: int
    stamp: str = ""
    last_used: int = 0
    hits: int = 0
    protected: int = 0
    state: int = LIVE
    fit: bytes = bytes(32)  # Digest of the exact shared lift, including all edge knots.

    @property
    def tag(self):
        return self.cell, self.lod

    @property
    def asset(self):
        return self.manifest[:16]

    def current(self, now):
        policy = policy_for(self.provider, self.dataset)
        return (self.state == LIVE and self.generation == policy.generation
                and policy.accepts(self.created, self.expires, now))


_COLUMNS = ",".join(f.name for f in fields(Entry))
_VALUES = ",".join("?" for _ in fields(Entry))
_SQL = f"""
CREATE TABLE model(
    id BLOB PRIMARY KEY CHECK(length(id)=32),
    manifest BLOB NOT NULL CHECK(length(manifest)=32),
    provider TEXT NOT NULL, dataset TEXT NOT NULL, generation INTEGER NOT NULL,
    epoch INTEGER NOT NULL, cell INTEGER NOT NULL, lod INTEGER NOT NULL CHECK(lod BETWEEN 14 AND 22),
    family INTEGER NOT NULL, recipe BLOB NOT NULL CHECK(length(recipe)=32),
    product BLOB NOT NULL CHECK(length(product)=32), atlas INTEGER NOT NULL, lit INTEGER NOT NULL,
    lat INTEGER NOT NULL CHECK(lat BETWEEN -90 AND 89), lon INTEGER NOT NULL CHECK(lon BETWEEN -180 AND 179),
    sub INTEGER NOT NULL CHECK(sub BETWEEN 0 AND 1023),
    south REAL NOT NULL, west REAL NOT NULL, north REAL NOT NULL, east REAL NOT NULL,
    stored INTEGER NOT NULL CHECK(stored>0), allocated INTEGER NOT NULL CHECK(allocated>=0),
    expanded INTEGER NOT NULL CHECK(expanded>0), created INTEGER NOT NULL, expires INTEGER NOT NULL,
    stamp TEXT NOT NULL, last_used INTEGER NOT NULL, hits INTEGER NOT NULL,
    protected INTEGER NOT NULL CHECK(protected IN(0,1)), state INTEGER NOT NULL CHECK(state IN(0,1,2)),
    fit BLOB NOT NULL CHECK(length(fit)=32)
) STRICT, WITHOUT ROWID;
CREATE INDEX lookup ON model(provider,dataset,cell,lod,state,created DESC);
CREATE INDEX area ON model(lat,lon,sub,state,lod);
CREATE INDEX trim ON model(state,protected,last_used,created);
CREATE INDEX expiry ON model(state,expires);
CREATE INDEX pending ON model(id) WHERE state<>0;
CREATE INDEX policy ON model(provider,dataset,generation,product) WHERE state=0;
CREATE INDEX parent ON model((cell & 4294967295),fit,state) WHERE cell >= 1099511627776;
CREATE INDEX fitted ON model(cell,fit,state) WHERE lod=18 AND cell<4294967296;
CREATE TABLE overview(
    lat INTEGER, lon INTEGER, sub INTEGER, models INTEGER NOT NULL, allocated INTEGER NOT NULL,
    kept INTEGER NOT NULL, minimum INTEGER NOT NULL, maximum INTEGER NOT NULL, used INTEGER NOT NULL,
    expires INTEGER NOT NULL, PRIMARY KEY(lat,lon,sub)
) STRICT, WITHOUT ROWID;
CREATE TABLE degree(
    lat INTEGER, lon INTEGER, models INTEGER NOT NULL, allocated INTEGER NOT NULL,
    kept INTEGER NOT NULL, minimum INTEGER NOT NULL, maximum INTEGER NOT NULL, used INTEGER NOT NULL,
    expires INTEGER NOT NULL, PRIMARY KEY(lat,lon)
) STRICT, WITHOUT ROWID;
CREATE TABLE meta(
    root BLOB PRIMARY KEY, revision INTEGER NOT NULL, live INTEGER NOT NULL,
    retiring INTEGER NOT NULL, protected INTEGER NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE intent(
    id BLOB PRIMARY KEY CHECK(length(id)=32), reserved INTEGER NOT NULL, stamp TEXT NOT NULL
) STRICT, WITHOUT ROWID;
PRAGMA application_id={APP};
PRAGMA user_version={SCHEMA};
"""


DEGREE_SUMS = ("SELECT lat,lon,sum(models),sum(allocated),sum(kept),min(minimum),max(maximum),"
               "max(used),min(expires) FROM overview")


@lru_cache(maxsize=32)
def _lookup_sql(count, product):
    # Drive the join from the small set of wanted tags, even without ANALYZE.
    # Bound each seek to two compatible variants before ordering the batch.
    pairs = ",".join(["(?,?)"] * count)
    columns = ",".join("m." + field.name for field in fields(Entry))
    extra = " AND x.product=?" if product else ""
    return f"""WITH wanted(cell,lod) AS (VALUES {pairs})
        SELECT {columns} FROM wanted AS w CROSS JOIN model AS m
        WHERE m.id IN (
            SELECT x.id FROM model AS x
            WHERE x.provider=? AND x.dataset=? AND x.cell=w.cell AND x.lod=w.lod
                AND x.state=0 AND x.generation=? AND x.created<=? AND x.expires>?{extra}
            ORDER BY x.created DESC LIMIT 2)
        ORDER BY m.created DESC, m.id"""


class Usage(NamedTuple):
    count: int = 0
    size: int = 0
    kept: int = 0
    minimum: int = 0
    maximum: int = 0
    used: int = 0
    expires: int = 0
    expired: int = 0


@dataclass(frozen=True, slots=True)
class Totals:
    root: bytes = b""
    revision: int = 0
    live: int = 0
    retiring: int = 0
    protected: int = 0
    overhead: int = 0
    reserved: int = 0

    @property
    def disk(self):
        return self.live + self.retiring + self.overhead


@dataclass(frozen=True, slots=True)
class Selection:
    """None means the entire store. An empty set always means nothing."""
    cells: frozenset | None = None
    minimum: int = 14
    dependents: bool = False

    def __post_init__(self):
        if not 14 <= self.minimum <= 22:
            raise ValueError("Invalid detail cutoff")
        if self.cells:
            widths = {len(c) for c in self.cells}
            if widths not in ({2}, {3}) or any(
                    not (-90 <= c[0] < 90 and -180 <= c[1] < 180 and
                         (len(c) == 2 or 0 <= c[2] < 1024)) for c in self.cells):
                raise ValueError("Invalid saved 3D area")


@dataclass(frozen=True, slots=True)
class Preview:
    selection: Selection
    root: bytes
    revision: int
    digest: bytes
    count: int
    size: int
    kept: int
    protected: int
    outside: int
    dependents: int
    remaining: int
    expires: int
    pending: int = 0
    eligible: int = 0
    eligible_size: int = 0
    reserved: int = 0  # Unfinished writes. An upper bound, not a model size.
    empty_parts: tuple = ()  # Unstamped files seen during an explicit all-store review.

    @property
    def removable(self):
        return bool(self.count or self.pending or self.reserved)


@dataclass(slots=True)
class Result:
    attempted: int = 0
    changed: int = 0
    skipped: int = 0
    freed: int = 0
    pending: int = 0
    failed: int = 0
    cancelled: bool = False
    retry: list = field(default_factory=list, repr=False)


def file_id(st):
    return f"{st.st_dev:x}-{st.st_ino:x}"


def _check_model(path, info, ident, stamp, stored=None):
    """A file ID can change on allocation, a directory move or a new mount."""
    with read_file(path) as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise SetupError("Saved model changed while opening it.")
        if file_id(info) == stamp:
            # Allow cleanup of the original file with damaged magic or length
            # only if it still contains the exact 256-bit model ID.
            head = stream.read(64)
            if head[32:64] != ident:
                raise SetupError("Unrecognized saved model.")
            if head[:4] != b"AOPG" or (stored is not None and info.st_size != stored):
                return
            stream.seek(0)
        # Recompute the checksum and ID even if an inode has been reused.
        from .cache_format import verify_header
        try:
            verify_header(stream, ident, info.st_size if stored is None else stored)
        except ValueError as exc:
            raise SetupError("Changed saved model file.") from exc


def _initialize(loc):
    """Publish only a committed schema. A failed first write must be retryable."""
    with tempfile.NamedTemporaryFile(dir=loc.version, prefix=".catalog-", delete=False) as stream:
        path = Path(stream.name)
        created = os.fstat(stream.fileno())
    try:
        with closing(sqlite3.connect(path.as_uri()+"?mode=rw", uri=True, isolation_level=None)) as db:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.executescript("BEGIN IMMEDIATE;\n"+_SQL)
            db.execute("INSERT INTO meta VALUES(?,0,0,0,0)", (loc.identity,))
            db.execute("COMMIT")
        loc.check_root()
        plain(path, directory=False)
        if not os.path.samestat(created, path.lstat()) or any(os.path.lexists(loc.version/n) for n in DB_FILES):
            raise SetupError("The saved 3D catalog changed during creation.")
        path.rename(loc.db)
    except BaseException:
        if plain(path, directory=False, optional=True) and os.path.samestat(created, path.lstat()):
            path.unlink()
        raise


class Catalog:
    """Connections close on their creating thread, including on initialization failure."""

    def __init__(self, parent, *, write=False, create=False, exclude=()):
        if create and not write:
            raise ValueError("Only the writer may initialize a cache")
        self.layout = loc = Layout(parent, create=create, exclude=exclude)
        self.lease = self.db = None
        self._reclaim_after = b""
        self.can_retire = None  # Optional worker-side coordination with active read leases.
        try:
            if write:
                self.lease = loc.writer(create)
            new = not plain(loc.db, directory=False, optional=True)
            if new:
                # Staging never contains committed models. An unidentified part
                # left by reset stays untouched, including by start() below.
                if (not create or any(loc.trash.iterdir()) or any(os.path.lexists(loc.version/n) for n in DB_FILES)
                        or any(any(s.iterdir()) for key in shards(loc.objects) for s in shards(key))):
                    raise SetupError("The saved 3D catalog is missing. Restore the original catalog or reset saved 3D.")
                _initialize(loc)
            mode = "rw" if write else "ro"
            self.db = db = sqlite3.connect(loc.db.as_uri()+"?mode="+mode, uri=True,
                                            timeout=.1, isolation_level=None)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA cache_size=-2048")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1 << 20)
            db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            if not write:
                db.execute("PRAGMA query_only=ON")
            if (db.execute("PRAGMA application_id").fetchone()[0] != APP or
                    db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA or
                    db.execute("SELECT root FROM meta").fetchall() != [(loc.identity,)] or
                    db.execute("SELECT 1 FROM sqlite_schema WHERE type IN('trigger','view')").fetchone()):
                raise SetupError("Unsupported or mismatched saved 3D catalog.")
            # Early private v1 catalogs have just the fine summary. Do not
            # rebuild a world index synchronously on open.
            self.degrees = bool(db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' "
                                           "AND name='degree'").fetchone())
            # A missing table is repairable damage, unlike an unsupported schema.
            columns = tuple(c[0] for c in db.execute("SELECT * FROM model LIMIT 0").description)
            if columns != tuple(field.name for field in fields(Entry)):
                raise SetupError("Unsupported saved 3D schema.")
            if write:
                if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise SetupError("Saved 3D needs a local database with WAL support.")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA wal_autocheckpoint=256")
                db.execute("PRAGMA journal_size_limit=1048576")
                # Additive to private v1 catalogs. Models without a ground
                # record retain the original exact-only lookup semantics.
                db.execute("""CREATE TABLE IF NOT EXISTS ground(
                    id BLOB PRIMARY KEY, area INTEGER NOT NULL, created INTEGER NOT NULL,
                    priority INTEGER NOT NULL, data BLOB NOT NULL
                ) STRICT, WITHOUT ROWID""")
                db.execute("CREATE INDEX IF NOT EXISTS by_area ON ground(area,created DESC)")
            loc.check_database()
        except BaseException:
            self.close()
            raise

    def close(self):
        try:
            if self.db is not None:
                self.db.close()
                self.db = None
        finally:
            if self.lease:
                self.lease.close()
                self.lease = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @contextmanager
    def transaction(self, *, write=False):
        if write and not self.lease:
            raise SetupError("The 3D cache is read only.")
        self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self.db.execute("COMMIT")
        finally:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")

    def snapshot(self):
        return self.db.execute("SELECT root,revision FROM meta").fetchone()

    def totals(self):
        row = self.db.execute("SELECT * FROM meta").fetchone()
        reserved, = self.db.execute("SELECT coalesce(sum(reserved),0) FROM intent").fetchone()
        return Totals(*row, self.layout.overhead(), reserved)

    def overview(self, degrees=None, cancel=None, *, usage_type=Usage):
        """Group globally by degree, or select precise bins for visible degrees only."""
        now = int(time.time())
        result = {}
        fine = degrees is not None
        if cancel:
            self.db.set_progress_handler(lambda: int(bool(cancel())), 1000)
        try:
            if fine:
                query = "SELECT lat,lon,sub,models,allocated,kept,minimum,maximum,used,expires FROM overview"
            elif self.degrees:
                query = "SELECT lat,lon,models,allocated,kept,minimum,maximum,used,expires FROM degree"
            else:
                query = DEGREE_SUMS + " GROUP BY lat,lon"
            for clause, args in self._areas(degrees):
                for row in self.db.execute(query+(" WHERE "+clause if fine else ""), args):
                    n = 3 if fine else 2
                    result[row[:n]] = usage_type(*row[n:])
            # Expired models remain visible and charged until a writer reclaims them.
            if any(u.expires <= now for u in result.values()):
                key = "lat,lon,sub" if fine else "lat,lon"
                for clause, args in self._areas(degrees):
                    query = f"SELECT {key},count(*) FROM model WHERE state=0 AND expires<=? AND {clause} GROUP BY {key}"
                    for row in self.db.execute(query, (now, *args)):
                        if row[:-1] in result:
                            result[row[:-1]] = result[row[:-1]]._replace(expired=row[-1])
            return result
        finally:
            if cancel:
                self.db.set_progress_handler(None, 0)

    @staticmethod
    def _areas(cells):
        if cells is None:
            yield "1", ()
            return
        keys = sorted(cells)
        for start in range(0, len(keys), BATCH):
            batch = keys[start:start+BATCH]
            cols = "lat,lon,sub" if len(batch[0]) == 3 else "lat,lon"
            terms = "(" + ",".join("?" for _ in batch[0]) + ")"
            yield f"({cols}) IN (VALUES "+",".join([terms]*len(batch))+")", tuple(v for c in batch for v in c)

    def lookup(self, policy, tags, now=None, product=None):
        now = int(time.time()) if now is None else now
        result = dict.fromkeys(tags, ())
        if not policy.enabled or policy != policy_for(policy.provider, policy.dataset):
            return result
        keys = list(result)
        filters = (policy.provider, policy.dataset, policy.generation, now, now)
        if product is not None:
            filters += (product,)
        for start in range(0, len(keys), BATCH):
            batch = keys[start:start+BATCH]
            query = _lookup_sql(len(batch), product is not None)
            args = tuple(value for tag in batch for value in tag) + filters
            for row in self.db.execute(query, args):
                entry = Entry(*row)
                if entry.current(now):
                    result[entry.tag] += (entry,)
        return result

    def grounds(self, policy, product, areas):
        """One indexed seek per new footprint, including those saved only as quarters."""
        now = int(time.time())
        sql = """SELECT m.id,m.epoch,m.created,m.expires,m.fit,g.data
                 FROM ground AS g CROSS JOIN model AS m
                 WHERE g.area=? AND m.id=g.id AND m.state=0 AND m.product=?
                   AND m.provider=? AND m.dataset=? AND m.generation=?
                   AND m.created<=? AND m.expires>?
                 ORDER BY (m.cell=g.area) DESC,g.created DESC LIMIT 1"""
        args = product, policy.provider, policy.dataset, policy.generation, now, now
        for key in areas:
            row = self.db.execute(sql, (key, *args)).fetchone()
            if row and policy.accepts(row[2], row[3], now):
                yield key, row

    def get(self, ident):
        row = self.db.execute(f"SELECT {_COLUMNS} FROM model WHERE id=?", (ident,)).fetchone()
        return Entry(*row) if row else None

    def _change(self, areas, live=0, pending=0, kept=0):
        areas = set(areas)
        for key in areas:
            self.db.execute("DELETE FROM overview WHERE lat=? AND lon=? AND sub=?", key)
            self.db.execute("""
                INSERT INTO overview SELECT lat,lon,sub,count(*),sum(allocated),sum(protected*allocated),
                    min(lod),max(lod),max(last_used),min(expires)
                FROM model WHERE lat=? AND lon=? AND sub=? AND state=0 GROUP BY lat,lon,sub""", key)
        if self.degrees:
            # At most 1,024 rows per changed degree, once per transaction.
            for key in {cell[:2] for cell in areas}:
                self.db.execute("DELETE FROM degree WHERE lat=? AND lon=?", key)
                self.db.execute("INSERT INTO degree "+DEGREE_SUMS+" WHERE lat=? AND lon=? GROUP BY lat,lon", key)
        self.db.execute("""UPDATE meta SET revision=revision+1,live=live+?,
                            retiring=retiring+?,protected=protected+?""", (live, pending, kept))

    def touch(self, ids, now):
        with self.transaction(write=True):
            keys = set()
            for ident in set(ids):
                row = self.db.execute("""UPDATE model SET hits=hits+1,last_used=max(last_used,?)
                    WHERE id=? AND state=0 AND expires>? RETURNING lat,lon,sub""", (now, ident, now)).fetchone()
                if row:
                    keys.add(row)
            if keys:
                self._change(keys)

    def _part(self, ident):
        plain(self.layout.staging)
        return self.layout.staging/(ident.hex()+".part")

    def start(self, ident, reserve):
        """Journal the name before a file can appear, including before rename."""
        if not self.lease or len(ident) != 32 or reserve <= 0:
            raise SetupError("Invalid saved 3D reservation.")
        self.layout.check_root()
        if self.get(ident):
            raise FileExistsError("The saved model already exists")
        path = self._part(ident)
        if plain(path, directory=False, optional=True):
            raise FileExistsError("Unexpected staging file")
        self.db.execute("INSERT INTO intent VALUES(?,?,'')", (ident, reserve))
        stamp = None
        try:
            with path.open("xb") as stream:
                stamp = file_id(os.fstat(stream.fileno()))
            self.db.execute("UPDATE intent SET stamp=? WHERE id=?", (stamp, ident))
        except BaseException:
            if stamp is None:
                self.db.execute("DELETE FROM intent WHERE id=?", (ident,))
            else:
                self.abandon(ident, empty_stamp=stamp)
            raise
        return path

    def abandon(self, ident, *, empty_stamp=None):
        """Recover a staged or renamed file, never reconstruct a deleted row."""
        if not self.lease:
            raise SetupError("A writer lease is required.")
        row = self.db.execute("SELECT stamp FROM intent WHERE id=?", (ident,)).fetchone()
        if not row:
            return 0
        freed = 0
        self.layout.check_root()
        path = self._part(ident)
        if not plain(path, directory=False, optional=True) and row[0] and not self.get(ident):
            path = self.layout.path(ident, create=True)
        if plain(path, directory=False, optional=True):
            info = path.lstat()
            if not row[0]:
                # A crash before the stamp write leaves no automatic proof.
                # Only the creator or a review of this exact empty part can clear it.
                if info.st_size or file_id(info) != empty_stamp:
                    raise SetupError("Unidentified pending model.")
            elif file_id(info) != row[0]:
                # A matching intent can own even a short, interrupted write.
                # Across file ID changes only a complete header proves ownership.
                _check_model(path, info, ident, row[0])
            freed = allocation(path, info)
            current = path.lstat()
            if not os.path.samestat(info, current) or (not row[0] and current.st_size):
                raise SetupError("Changed pending model.")
            path.unlink()
        self.db.execute("DELETE FROM intent WHERE id=?", (ident,))
        return freed

    def publish(self, entry, *, check=lambda: None, ground=None, priority=0):
        loc = self.layout
        if not self.lease:
            raise SetupError("A writer lease is required.")
        loc.check_root()
        source = self._part(entry.id)
        plain(source, directory=False)
        info = source.lstat()
        size = allocation(source, info)
        row = self.db.execute("SELECT reserved,stamp FROM intent WHERE id=?", (entry.id,)).fetchone()
        if (not row or not row[1] or info.st_size != entry.stored or
                max(info.st_size, size) > row[0] or not entry.current(int(time.time()))):
            raise SetupError("Changed or expired saved 3D reservation.")
        if row[1] != file_id(info):
            _check_model(source, info, entry.id, row[1], entry.stored)
        dest = loc.path(entry.id, create=True)
        if plain(dest, directory=False, optional=True):
            raise FileExistsError("An unexpected file occupies this model's path.")
        check()
        source.rename(dest)
        plain(dest, directory=False)
        published = dest.lstat()
        if not os.path.samestat(info, published):
            _check_model(dest, published, entry.id, file_id(info), entry.stored)
        entry = replace(entry, allocated=size, stamp=file_id(published))
        with self.transaction(write=True):
            check()
            # Only transfer protection to a successfully committed equivalent.
            prior = self.db.execute(f"""SELECT {_COLUMNS} FROM model WHERE provider=? AND dataset=?
                AND cell=? AND lod=? AND state=0 AND family=? AND product=? AND atlas=? AND lit=?
                ORDER BY created DESC""", (entry.provider, entry.dataset, entry.cell, entry.lod, entry.family,
                                            entry.product, entry.atlas, entry.lit)).fetchall()
            retire = []
            for i, values in enumerate(prior):
                old = Entry(*values)
                if old.recipe == entry.recipe and old.fit == entry.fit:
                    if old.protected and old.current(int(time.time())):
                        entry = replace(entry, protected=1)
                    retire.append(old)
                elif i and not old.protected:
                    retire.append(old)
            self._retire(retire)
            self.db.execute(f"INSERT INTO model({_COLUMNS}) VALUES({_VALUES})", astuple(entry))
            if ground is not None:
                area = entry.cell & 0xffffffff if entry.cell >= 1 << 40 else entry.cell
                self.db.execute("INSERT INTO ground VALUES(?,?,?,?,?)",
                                (entry.id, area, entry.created, priority, ground))
            self.db.execute("DELETE FROM intent WHERE id=?", (entry.id,))
            self._change([(entry.lat, entry.lon, entry.sub)], size, kept=size*entry.protected)
        return entry

    def _retire(self, entries, state=RETIRING):
        areas = set()
        amount = kept = 0
        for entry in entries:
            if self.can_retire and not self.can_retire(entry):
                continue
            if self.db.execute("UPDATE model SET state=? WHERE id=? AND state=0", (state, entry.id)).rowcount:
                areas.add((entry.lat, entry.lon, entry.sub))
                amount += entry.allocated
                kept += entry.allocated*entry.protected
        if areas:
            self._change(areas, -amount, amount, -kept)

    def quarantine(self, ident):
        with self.transaction(write=True):
            entry = self.get(ident)
            if entry and entry.state == LIVE:
                self._retire([entry], QUARANTINE)
                return self.get(ident).state == QUARANTINE
            return True

    def _unlink(self, entry):
        """A durable tombstone precedes the move. A locked file stays charged."""
        loc = self.layout
        plain(loc.trash)
        target = loc.trash/(entry.id.hex()+".aopg")
        source = loc.objects/entry.id.hex()[:2]/entry.id.hex()[2:4]/target.name
        plain(loc.objects)
        parents = (plain(source.parent.parent, optional=True) and plain(source.parent, optional=True))
        if parents and plain(source, directory=False, optional=True):
            if plain(target, directory=False, optional=True):
                raise SetupError("Changed saved model file.")
            info = source.lstat()
            _check_model(source, info, entry.id, entry.stamp, entry.stored)
            source.rename(target)
            plain(target, directory=False)
            moved = target.lstat()
            if not os.path.samestat(info, moved):
                _check_model(target, moved, entry.id, file_id(info), entry.stored)
            info = moved
        elif plain(target, directory=False, optional=True):
            info = target.lstat()
            _check_model(target, info, entry.id, entry.stamp, entry.stored)
        else:
            return 0  # Missing before this pass, no physical bytes reclaimed.
        size = allocation(target, info)
        if not os.path.samestat(info, target.lstat()):
            raise SetupError("Changed saved model in trash.")
        target.unlink()
        return size

    def reclaim(self, limit=16, *, leased=(), ids=None, result=None):
        if not self.lease:
            raise SetupError("A writer lease is required.")
        self.layout.check_root()
        result = result or Result()
        if ids is None:
            # A batch of locked files must not starve every later tombstone.
            # Scan just the partial index and wrap once, retrying on later wakes.
            after = self._reclaim_after
            query = f"SELECT {_COLUMNS} FROM model WHERE state<>0 AND id"
            rows = self.db.execute(query+">? ORDER BY id LIMIT ?", (after, limit)).fetchall()
            if after and len(rows) < limit:
                rows.extend(self.db.execute(query+"<=? ORDER BY id LIMIT ?", (after, limit-len(rows))))
            self._reclaim_after = rows[-1][0] if rows and len(rows) == limit else b""
            entries = [Entry(*row) for row in rows]
        else:
            entries = [entry for key in ids if (entry := self.get(key)) and entry.state]
        done = []
        for entry in entries:
            if entry.id in leased:
                result.pending += entry.allocated
                continue
            try:
                result.freed += self._unlink(entry)
                done.append(entry)
            except (OSError, SetupError):
                result.pending += entry.allocated
                result.failed += 1
                if len(result.retry) < 1024:
                    result.retry.append(entry.id)
        if done:
            with self.transaction(write=True):
                self.db.executemany("DELETE FROM ground WHERE id=?", [(e.id,) for e in done])
                self.db.executemany("DELETE FROM model WHERE id=? AND state<>0", [(e.id,) for e in done])
                self._change((), pending=-sum(e.allocated for e in done))
        return result

    def _unfinished(self, result, *, limit=None, cancel=lambda: False, empty_parts=()):
        """Release only journaled files with a matching file identity.

        Advance past locked or replaced files, leaving their reservations
        intact. In flight one writer can have at most one new intent.
        """
        reviewed = dict(empty_parts)
        after = b""
        while limit is None or limit > 0:
            if cancel():
                result.cancelled = True
                break
            rows = self.db.execute("SELECT id,reserved FROM intent WHERE id>? ORDER BY id LIMIT ?",
                                   (after, BATCH if limit is None else min(BATCH, limit))).fetchall()
            if not rows:
                break
            for after, reserved in rows:
                try:
                    result.freed += self.abandon(after, empty_stamp=reviewed.get(after))
                except (SetupError, OSError):
                    result.failed += 1
                    result.pending += reserved
            if limit is not None:
                limit -= len(rows)

    def recover(self, limit=16):
        result = Result()
        self._unfinished(result, limit=limit)
        return self.reclaim(limit, result=result)

    def trim(self, budget, reserve=0, *, leased=(), limit=16, now=None, policy=None, product=None, priority=None):
        """One bounded expiry/LRU pass. The caller may defer a write instead of blocking."""
        if budget <= 0 or limit <= 0:
            return Result()
        now = int(time.time()) if now is None else now
        totals = self.totals()
        # Already retired bytes remain fully charged to admission until the
        # unlink succeeds. Do not evict the next healthy batch for a lock.
        need = totals.live + totals.overhead + totals.reserved + reserve
        target = budget*9//10 if need > budget else need
        selected = {}
        reclaimed = 0

        def choose(sql, args, expiry=False, index=""):
            nonlocal reclaimed
            if len(selected) >= limit or reclaimed >= 32 << 20 or (not expiry and need-reclaimed <= target):
                return
            hint = " INDEXED BY " + index if index else ""
            rows = self.db.execute(f"SELECT {_COLUMNS} FROM model{hint} WHERE state=0 AND "+sql, args)
            if index == "trim":
                # Rank only the bounded oldest batch. A speculative distant
                # save must not evict a close model from that batch.
                ranked = []
                for values in rows:
                    row = self.db.execute("SELECT priority FROM ground WHERE id=?", (values[0],)).fetchone()
                    rank = row[0] if row else 0
                    if priority is None or rank <= priority:
                        ranked.append((rank, values))
                ranked.sort(key=lambda pair: pair[0])
                rows = (values for _, values in ranked)
            for values in rows:
                if len(selected) >= limit or reclaimed >= 32 << 20:
                    break
                if not expiry and need-reclaimed <= target:
                    break
                entry = Entry(*values)
                if entry.id in leased or entry.id in selected:
                    continue
                if expiry and entry.current(now):
                    continue
                selected[entry.id] = entry
                reclaimed += entry.allocated

        choose("expires<=? ORDER BY expires LIMIT ?", (now, limit), True)
        # Check revoked policies in stopped maintenance too, even if there
        # can no longer be a running worker for the affected source. Seek
        # either side of the current generation to avoid a full index scan.
        for source in policies():
            scope = source.provider, source.dataset
            if not source.enabled:
                choose("provider=? AND dataset=? LIMIT ?", (*scope, limit), True, "policy")
            else:
                for op in ("<", ">"):
                    choose(f"provider=? AND dataset=? AND generation{op}? LIMIT ?",
                           (*scope, source.generation, limit), True, "policy")
        if need > target:
            # Keep a useful whole parent until its last split child leaves.
            # Unary + strips the column's affinity to match the expression
            # index. The stored key itself is always a STRICT integer.
            order = ("protected=0 AND NOT (lod=18 AND cell<4294967296 AND EXISTS "
                     "(SELECT 1 FROM model AS child INDEXED BY parent WHERE child.cell>=1099511627776 AND "
                     "(child.cell & 4294967295)=+model.cell AND child.state=0 AND child.fit=model.fit "
                     "AND child.provider=model.provider AND child.dataset=model.dataset "
                     "AND child.product=model.product AND child.epoch=model.epoch)) ")
            if product and policy:
                # A single product<>? sorted by age can read the entire LRU
                # on every save in a full cache. Seek on each side instead.
                for op in ("<", ">"):
                    choose(f"provider=? AND dataset=? AND generation=? AND product{op}? AND "
                           + order + "LIMIT ?", (policy.provider, policy.dataset, policy.generation,
                                                product, limit+len(leased)), index="policy")
            choose(order+"ORDER BY last_used,created LIMIT ?", (limit*2+len(leased),), index="trim")
        if selected:
            with self.transaction(write=True):
                self._retire(selected.values())
        return self.reclaim(limit, leased=leased)

    def entries(self, selection, *, all_levels=False):
        order = " ORDER BY id" if selection.cells is None else " ORDER BY lat,lon,sub,id"
        for clause, args in self._areas(selection.cells):
            sql = f"SELECT {_COLUMNS} FROM model WHERE state=0 AND lod>=? AND "+clause+order
            for raw in self.db.execute(sql, (14 if all_levels else selection.minimum, *args)):
                yield Entry(*raw)

    def footprints(self, degrees, limit=5000):
        result = []
        for e in self.entries(Selection(frozenset(degrees))):
            result.append((e.lat, e.lon, e.sub, e.south, e.west, e.north, e.east))
            if len(result) >= limit:
                break
        return result

    def _dependents(self, selection, cancel=None):
        """Parent and children may straddle the selected centre bin."""
        if not selection.cells or selection.minimum > 18:
            return {}
        parents = {}
        for n, entry in enumerate(self.entries(selection)):
            if cancel and n % BATCH == 0 and cancel():
                raise InterruptedError("Stopped reviewing saved 3D")
            if entry.lod == 18 and entry.cell < 1 << 32:
                # With degree ownership, an entire L16 parent usually lies
                # inside the selection. Only boundary parents can straddle it.
                if (entry.lat, entry.lon) in selection.cells:
                    south, west, north, east = entry.lat, entry.lon, entry.lat+1, entry.lon+1
                else:
                    south, west, north, east = bounds((entry.lat, entry.lon, entry.sub))
                if south <= entry.south and west <= entry.west and entry.north <= north and entry.east <= east:
                    continue
                key = (entry.cell, entry.fit, entry.provider, entry.dataset, entry.product, entry.epoch)
                parents.setdefault(key, set()).add(entry.id)
        others = {}
        for key, ids in parents.items():
            if cancel and cancel():
                raise InterruptedError("Stopped reviewing saved 3D")
            match = " AND fit=? AND provider=? AND dataset=? AND product=? AND epoch=?"
            if any(row[0] not in ids for row in self.db.execute(
                    "SELECT id FROM model WHERE state=0 AND cell=? AND cell<4294967296 AND lod=18"+match, key)):
                continue
            for raw in self.db.execute(f"""SELECT {_COLUMNS} FROM model INDEXED BY parent WHERE state=0
                    AND cell>=1099511627776 AND (cell & 4294967295)=?"""+match+" ORDER BY id", key):
                e = Entry(*raw)
                if (e.lat, e.lon) not in selection.cells and (e.lat, e.lon, e.sub) not in selection.cells:
                    others[e.id] = e
        return others

    def preview(self, selection, *, ids=None, cancel=None):
        now = int(time.time())
        eligible = eligible_size = 0
        digest = hashlib.sha256()
        count = size = kept = protected = outside = remaining = expires = 0
        reserved = 0
        empty_parts = []
        if selection.cells is None:
            # A crashed writer may have no live rows at all. Bind the exact
            # reviewed reservations to the all-store clear, even if a second
            # writer later creates an equally large file without a commit.
            for ident, amount, stamp in self.db.execute("SELECT id,reserved,stamp FROM intent ORDER BY id"):
                reserved += amount
                if not stamp:
                    part = self._part(ident)
                    if plain(part, directory=False, optional=True):
                        info = part.lstat()
                        if not info.st_size:
                            empty_parts.append((ident, file_id(info)))
                digest.update(ident)
                digest.update(f"{amount}/{stamp}\n".encode())
        others = self._dependents(selection, cancel)
        for group in (self.entries(selection, all_levels=True), others.values() if selection.dependents else ()):
            for e in group:
                if cancel and (count+remaining) % BATCH == 0 and cancel():
                    raise InterruptedError("Stopped reviewing saved 3D")
                if e.lod < selection.minimum:
                    remaining += 1
                    continue
                count += 1
                if ids is not None:
                    ids.write(e.id)
                if not e.protected and e.current(now) and policy_for(e.provider, e.dataset).protect:
                    eligible += 1
                    eligible_size += e.allocated
                size += e.allocated
                kept += e.allocated*e.protected
                protected += e.protected
                expires = min(expires or e.expires, e.expires)
                digest.update(e.id)
                digest.update(b"1" if e.protected else b"0")
                if selection.cells:
                    if (e.lat, e.lon) in selection.cells:
                        y, x, top, right = e.lat, e.lon, e.lat+1, e.lon+1
                    else:
                        y, x, top, right = bounds((e.lat, e.lon, e.sub))
                    outside += e.south < y or e.west < x or e.north > top or e.east > right
        return Preview(selection, *self.snapshot(), digest.digest(), count, size, kept, protected, outside,
                       len(others), remaining, expires, self.db.execute("SELECT retiring FROM meta").fetchone()[0],
                       eligible, eligible_size, reserved, tuple(empty_parts))

    def edit(self, preview, action, *, allow_kept=False, cancel=lambda: False):
        if action not in ("keep", "release", "delete") or not self.lease:
            raise SetupError("Invalid saved 3D operation.")
        self.layout.check_root()
        if action == "delete" and preview.protected and not allow_kept:
            raise SetupError("Confirm removal of kept 3D models first.")
        # A million models need 32 MB of immutable IDs. Spill large selections
        # to a private temporary file, avoiding a long-lived WAL reader.
        with tempfile.SpooledTemporaryFile(max_size=1 << 20) as ids:
            if self.snapshot() != (preview.root, preview.revision):
                raise SetupError("Saved 3D changed. Refresh the selection before editing it.")
            try:
                current = self.preview(preview.selection, ids=ids, cancel=cancel)
            except InterruptedError:
                return Result(cancelled=True)
            if current != preview:
                raise SetupError("Saved 3D changed. Refresh the selection before editing it.")
            ids.seek(0)
            return self._apply(ids, action, cancel)

    def _apply(self, ids, action, cancel):
        result = Result()
        while block := ids.read(BATCH*32):
            if cancel():
                result.cancelled = True
                break
            self.layout.check_root()
            batch = [self.get(block[i:i+32]) for i in range(0, len(block), 32)]
            if any(e is None or e.state != LIVE for e in batch):
                raise SetupError("Saved 3D changed during the edit.")
            result.attempted += len(batch)
            with self.transaction(write=True):
                if action == "delete":
                    self._retire(batch)
                    result.changed += len(batch)
                else:
                    want = int(action == "keep")
                    keys = set()
                    amount = 0
                    for e in batch:
                        if (e.protected == want or (want and (not e.current(int(time.time()))
                                or not policy_for(e.provider, e.dataset).protect))):
                            result.skipped += 1
                            continue
                        self.db.execute("UPDATE model SET protected=? WHERE id=?", (want, e.id))
                        amount += e.allocated if want else -e.allocated
                        keys.add((e.lat, e.lon, e.sub))
                        result.changed += 1
                    if keys:
                        self._change(keys, kept=amount)
            if action == "delete":
                self.reclaim(ids=[e.id for e in batch], result=result)
        return result


def summary(parent):
    if not parent or not os.path.lexists(Path(parent)/ROOT):
        return Totals()
    with Catalog(parent) as index, index.transaction():
        return index.totals()


def retry_pending(parent, root, identifiers, cancel=lambda: False):
    """Retry only reviewed tombstones. A newly live entry can never be removed."""
    result = Result()
    with Catalog(parent, write=True) as index:
        if index.layout.identity != root:
            raise SetupError("The saved 3D folder changed.")
        for start in range(0, len(identifiers), BATCH):
            if cancel():
                result.cancelled = True
                break
            batch = identifiers[start:start+BATCH]
            result.attempted += len(batch)
            index.reclaim(ids=batch, result=result)
        result.changed = result.attempted-result.failed
    return result


def review_all(parent):
    """None is a missing store, never a wildcard deletion instruction."""
    if parent and os.path.lexists(Path(parent)/ROOT):
        return preview(parent)
    return None


def _compact(index):
    # Bound work even after a large deletion. Existing databases without
    # incremental vacuum enabled still report their full allocated bytes.
    if index.db.execute("PRAGMA freelist_count").fetchone()[0]:
        index.db.execute("PRAGMA incremental_vacuum(512)").fetchall()


def clean(parent, budget, *, cancel=lambda: False):
    """Stopped maintenance. A zero budget never authorizes removal."""
    result = Result()
    if not parent or budget <= 0 or not os.path.lexists(Path(parent)/ROOT):
        return result
    with Catalog(parent, write=True) as index:
        index._unfinished(result, cancel=cancel)
        while not result.cancelled and not cancel():
            before = index.totals()
            step = index.trim(budget, limit=BATCH)
            after = index.totals()
            result.freed += step.freed
            result.failed += step.failed
            result.pending = after.retiring + after.reserved
            if step.failed or before.revision == after.revision:
                break
        result.cancelled |= cancel()
        if not result.cancelled:
            _compact(index)
    return result


def purge(parent, reviewed, *, allow_kept=False, cancel=lambda: False):
    """Delete only the reviewed store, including previously pending removals."""
    if not reviewed or reviewed.selection != Selection():
        raise SetupError("Review all saved 3D models before clearing them.")
    with Catalog(parent, write=True) as index:
        result = index.edit(reviewed, "delete", allow_kept=allow_kept, cancel=cancel)
        if reviewed.reserved and not result.cancelled:
            index._unfinished(result, cancel=cancel, empty_parts=reviewed.empty_parts)
        while not result.cancelled and not cancel() and not result.failed and index.totals().retiring:
            step = index.reclaim(limit=BATCH)
            result.freed += step.freed
            result.failed += step.failed
            if not step.failed and not step.freed and index.totals().retiring:
                # A missing file can advance the ledger without freeing bytes.
                if not index.db.execute("SELECT 1 FROM model WHERE state<>0 LIMIT 1").fetchone():
                    raise SetupError("The saved 3D catalog needs repair.")
        result.cancelled |= cancel()
        totals = index.totals()
        result.pending = totals.retiring + totals.reserved
        if not result.cancelled:
            _compact(index)
        return result


def inspect(parent, degrees=None, cancel=None, *, outlines=False, usage_type=Usage):
    """Read only. An absent cache must stay absent, including when scanning a map."""
    if not parent or not os.path.lexists(Path(parent)/ROOT):
        return Totals(), {}, []
    with Catalog(parent) as index, index.transaction():
        return (index.totals(), index.overview(degrees, cancel, usage_type=usage_type),
                index.footprints(degrees) if degrees and outlines else [])


def preview(parent, selection=Selection(), *, cancel=None):
    with Catalog(parent) as index, index.transaction():
        return index.preview(selection, cancel=cancel)


def edit(parent, reviewed, action, **options):
    with Catalog(parent, write=True) as index:
        return index.edit(reviewed, action, **options)
