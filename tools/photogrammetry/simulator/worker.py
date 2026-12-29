"""The normal worker loop with a private test Session and optional local inventory."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
from collections import deque
from contextlib import ExitStack
from unittest.mock import patch
import time

from autoortho.photogrammetry import protocol
from autoortho.photogrammetry.options import MiB
from autoortho.photogrammetry.session import Session
from autoortho.photogrammetry.worker import main


def offline(*args, **kwargs):
    raise RuntimeError("Provider creation forbidden in offline replay")


class MeasuredSession(Session):
    # The same generated-city harness can run an unmodified pre-cache worker.
    persistent = None

    def __init__(self, root, *args, **kwargs):
        self.lab_mode = os.environ["LAB_MODE"]
        if self.lab_mode not in ("fixture", "recorded", "live", "packets") or (self.lab_mode == "fixture") != kwargs["synthetic"]:
            raise ValueError("Inconsistent test mode")
        self.log = (root.parent/"worker.jsonl").open("x", encoding="utf-8", buffering=65536)
        self.waves = deque()  # appended by the receiver, logged by the control loop
        self.experiment = experiment if self.lab_mode == "packets" and saved_models else ""
        self.trim_delayed = self.direct_choices = 0
        self.restored_nodes, self.built_nodes = set(), set()
        super().__init__(root, *args, **kwargs)
        self.index_allowed = self.lab_mode == "packets" and os.environ.get("LAB_INDEX") == "1"
        if self.lab_mode in ("live", "recorded") or (
                self.lab_mode == "packets" and os.environ.get("LAB_PACKET_AIRPORTS") == "1"):
            # Only active_paths reads this root. All indices are built in Store(root).
            self.builder.xplane = Path(os.environ["LAB_AIRPORTS"])
        if self.lab_mode == "packets" and saved_models is not None:
            from autoortho.photogrammetry.cache_policy import LAB
            self.enable_cache(saved_models, 1 << 30, LAB, edition=edition)
        if self.lab_mode == "recorded":
            # No provider transport can be constructed, even on a cache miss
            # or a later scheduler change. The separate parent also denies grants.
            # Fresh, independently staged revisions belong to this test session.
            # The regular builder still checks terrain, protection and both hashes.
            self.builder._protection = self.recorded_protection
            for key, record in self.store.records.items():
                if record.valid:
                    self.cache[record.row.key, record.row.level] = key
                    self.store.unclaimed.discard(key)

    def recorded_protection(self, db, job):
        """Replay the exact clipping rule that produced a saved revision.

        Recompute the mask from current airport data in both cases. Changed
        scenery must still invalidate the copied asset. No live builds here.
        """
        from autoortho.photogrammetry.builder import CONVERSION_VERSION
        rec = self.store.records.get(job.cached)
        if rec and rec.version in (4, 5, 6):
            return rec.version, db.mask(job.pick.cell, margin=35.) if rec.version == 4 else db.mask(job.pick.cell)
        return CONVERSION_VERSION, db.mask(job.pick.cell)

    def watch_waves(self):
        tx = self.builder.transport
        if tx is None or "_wave" in vars(tx) or not hasattr(tx, "_wave"):
            return
        inner = tx._wave

        def measured(paths, *flight):
            began, before, window = time.monotonic(), self.gate.wait_s["credit"], tx.window
            try:
                return inner(paths, *flight)
            finally:
                job = self.builder.current
                ahead = self.builder._flight() is not None
                self.waves.append(dict(at=began, elapsed=round(time.monotonic()-began, 4),
                                       packets=flight[0].count if flight else len(paths),
                                       credit_wait=round(self.gate.wait_s["credit"]-before, 4),
                                       window=window, ahead=ahead, level=getattr(job, "level", 0)))
        tx._wave = measured

    def event(self, kind, **fields):
        self.log.write(json.dumps(dict(at=time.monotonic(), kind=kind, **fields),
                                  separators=(",", ":"), allow_nan=False)+"\n")

    def configure(self, control):
        if self.lab_mode == "recorded":
            control = dict(control, grant=0, blocks=dict(control["blocks"], network=["offline replay"]))
        super().configure(control)

    def _new_view(self, v, addr, now):
        accepted = super()._new_view(v, addr, now)
        if accepted:
            self.event("view", **asdict(v))
        return accepted

    def _send(self, data):
        super()._send(data)
        # Observe the actual SDK grant after dispatch. Do not call gate.check
        # or change credit, ranking, catalog or admission to explain the result.
        if data[:4] != b"APG1":
            return
        _, _, seq, _, revision, _, amount, graphics, _ = protocol.GRANT.unpack(data)
        v, state = self.view, self.state
        eligible = [r.texture for r in self.offered if state and state.active.get(r.key) != r.asset
                    and v.used_mb*MiB+r.weight <= graphics*MiB]
        if amount:
            reason = "granted"
        elif self.guard:
            reason = "guard"
        elif v.pending >= protocol.MAX_LOADS:
            reason = "load pending"
        elif self.mode != protocol.SHOW or not state or state.revision != v.snapshot:
            reason = "catalog transition"
        elif self.gate.blocks.get("disk"):
            reason = "disk pressure"
        elif not eligible:
            reason = "no eligible model"
        elif min(eligible) > self.credit:
            reason = "upload credit"
        else:
            reason = "held"
        self.event("display", seq=seq, revision=revision, amount=amount, remaining=int(self.credit),
                   reason=reason, candidates=len(eligible), smallest=min(eligible, default=0),
                   largest=max(eligible, default=0))

    def _state(self, now):
        pending = self.persistent and bool(self.store.unclaimed)
        super()._state(now)
        if pending and self.store.reconciled and not self.store.unclaimed and self.last_trim == now:
            self.trim_delayed += 1

    def _queued(self):
        amount = super()._queued()
        # Lab-only alternative. Change the choice of saved model in a
        # lightly loaded queue, never upload pace, SDK slots or the governor.
        if self.experiment in ("direct", "both") and self.persistent and amount < 8*MiB:
            if amount >= 4*MiB:
                self.direct_choices += 1
            return 0
        return amount

    def _publish(self, now):
        if not cache_trial:
            return super()._publish(now)
        previous, last = self.seq, self.last_publish
        early = (self.experiment in ("first", "both") and self.persistent and self.state
                 and self.state.applied == self.seq and self.mode == protocol.HOLD
                 and self.restored and not self.offered and now-last < .125
                 and not self.guard and self.credit > 0 and self.gate.clear("disk"))
        if early:
            self.last_publish = now-.126
        super()._publish(now)
        if previous != self.seq:
            # Record new arrivals only. An entire catalog can contain
            # thousands of unchanged rows in the same sequence.
            catalog = {r.asset for r in self.offered}
            before = getattr(self, "prior_assets", set())
            self.event("catalog", revision=self.seq, mode=self.mode, models=len(catalog),
                       assets=[asset.hex() for asset in sorted(catalog-before)], early=bool(early))
            self.prior_assets = catalog
        elif early:
            self.last_publish = last

    def _heights(self, data, addr):
        probe, ahead = self.probe, dict(self.ahead_probes)
        super()._heights(data, addr)
        done = [probe] if probe and self.probe is None else []
        done.extend((pick, 16, began) for serial, (pick, began) in ahead.items()
                    if serial not in self.ahead_probes)
        for pick, level, began in done:
            self.event("terrain", grid=pick.cell.key, level=level, hit=pick.key in self.terrain,
                       elapsed=time.monotonic()-began)

    def _schedule(self, now):
        previous = self.job
        super()._schedule(now)
        self.watch_waves()
        while self.waves:
            self.event("wave", began=(wave := self.waves.popleft()).pop("at"), **wave)
        job = self.job
        if job and job is not previous:
            self.event("job", grid=job.pick.cell.key, level=job.level, texture=job.texture, begin=job.created,
                       cached=bool(job.cached), promotion=bool(job.promotion), focus=job.focus,
                       preview=getattr(job, "preview", ()), fill=getattr(job, "expand", False),
                       deep=job.deep_target)

    def _completed(self, outcome):
        job = outcome.job
        prior = self.last_metrics
        super()._completed(outcome)
        accepted = self.last_metrics is not prior
        row = outcome.row
        if self.persistent:
            if measure_overlap and accepted:
                group = self.restored_nodes if outcome.cache_entry else self.built_nodes
                group.update(plans.get((job.pick.key, job.level), ()))
            self.event("cache_job", grid=job.pick.cell.key, level=job.level, begin=job.created,
                       origin=outcome.origin, error=outcome.error, cancelled=job.cancel.is_set(),
                       receipt=bool(outcome.receipt), identity=bool(outcome.identity),
                       share=float(job.pick.share), distance=float(job.pick.distance),
                       seen=bool(job.pick.seen), atlas=job.texture, queued_bytes=super()._queued(),
                       accepted=accepted, asset=row.asset.hex() if row else None,
                       queued_ms=outcome.cache_queue_s*1000, open_ms=outcome.cache_open_s*1000,
                       verify_write_ms=outcome.cache_write_s*1000, local_ms=outcome.local_s*1000)
        if accepted:
            # Use the exact row even for high-bit and split keys. Correlate with
            # the SDK request by asset and the worker job by monotonic start.
            self.event("ready", asset=row.asset.hex(), begin=job.created, **self.last_metrics)
            if self.lab_mode == "packets" and cache_trial:
                self.proof(job, row)

    def proof(self, job, row):
        """Only generated cities. Never write the provider's source plan to a report."""
        from hashlib import sha256
        from autoortho.photogrammetry.builder import _height_digest
        record = self.store.records[row.asset]
        self.event("proof", asset=row.asset.hex(), grid=job.pick.cell.key, level=row.level,
                   exact=_height_digest(job.terrain).hex(),
                   rounded=sha256(json.dumps([round(h, 2) for h in job.terrain.heights]).encode()).hexdigest(),
                   water=hex(job.terrain.water), airport=record.protection[0] if record.protection else None,
                   fit=sha256(record.lift).hexdigest(), context=record.context, epoch=record.source_epoch,
                   obj=record.obj_hash, day=record.dds_hash, night=record.lit_hash)

    def close(self):
        try:
            super().close()
            if self.persistent:
                from autoortho.photogrammetry import cache_format
                overlap = {}
                if measure_overlap:
                    fetched = city.requested & self.restored_nodes
                    overlap = dict(distinct_requested=len(city.requested), hit_plan_nodes=len(self.restored_nodes),
                                   requested_hit_nodes=len(fetched), shared_with_builds=len(fetched & self.built_nodes))
                self.event("saved_3d", **self.persistent.status(), **overlap, nodes=city.nodes,
                           node_bytes=city.node_bytes, requests=city.calls,
                           roots=city.roots, bulk=city.pages, metadata_bytes=city.metadata_bytes,
                           native_check=bool(cache_format._scanner()), experiment=self.experiment,
                           direct_choices=self.direct_choices, trim_delayed=self.trim_delayed)
            elif city:
                self.event("packet_cost", nodes=city.nodes, node_bytes=city.node_bytes, requests=city.calls,
                           roots=city.roots, bulk=city.pages, metadata_bytes=city.metadata_bytes)
        finally:
            self.log.close()


saved_models = city = None
cache_trial = measure_overlap = False
plans = {}
edition = experiment = ""


if __name__ == "__main__":
    with ExitStack() as contexts:
        folder = Path(os.environ["AO_PHOTO_XPLANE"])
        mode = os.environ["LAB_MODE"]
        if mode in ("fixture", "recorded"):
            contexts.enter_context(patch("autoortho.photogrammetry.builder.Transport", offline))
        elif mode == "packets":
            from .packets import server
            options = json.loads((folder/"local.json").read_bytes())
            os.environ["LAB_PACKET_AIRPORTS"] = "1" if options.pop("airport_layout", False) else "0"
            if options.get("charts"):
                from .night_study import install
                install(contexts, folder)
            elif options.pop("city_charts", False):
                # Independent UVs avoid pathological synthetic overdraw. Use
                # the unmodified production lighting path for cache trials.
                options["charts"] = True
            # A synthetic edition lives only in this SDK host. Never enable
            # the production trust root or a network transport for lab data.
            if key := options.pop("index_key", None):
                from functools import partial
                from types import SimpleNamespace
                from autoortho.photogrammetry import photo_index
                hints = folder/"index-fixture"/"hints.bin"
                base = photo_index.SurfaceIndex(hints.read_bytes(), baseline=True) if hints.exists() else None
                contexts.enter_context(patch.object(photo_index.SurfaceIndex, "bundled", return_value=base))
                isolated = partial(photo_index.Service, root=folder/"index-fixture",
                                   network=SimpleNamespace(received=0, get=offline),
                                   keys=(bytes.fromhex(key),))
                contexts.enter_context(patch.object(photo_index, "Service", isolated))
                os.environ["LAB_INDEX"] = "1"
            saved_models = options.pop("saved_models", None)
            if "cache_helper" in options:
                cache_trial = True
                # Use the helper built alongside this SDK stub. Never replace
                # a DLL in the real app or depend on a previous local build.
                from autoortho.photogrammetry import night
                helper = Path(options.pop("cache_helper"))
                if not helper.is_absolute() or helper.name != night.LIBRARY:
                    raise ValueError("Expected Photo Lab's compiled worker helper")
                if hasattr(night, "helper_path"):
                    contexts.enter_context(patch.object(night, "helper_path", return_value=helper))
                else:
                    # A pre-cache control loads its normal build location.
                    # Require the very same library compiled for this trial.
                    prior = night._data().parents[1]/"build"/"photogrammetry"/night.LIBRARY
                    if saved_models or prior.read_bytes() != helper.read_bytes():
                        raise ValueError("Control requires its matching prebuilt lighting helper")
            if saved_models:
                experiment = options.pop("cache_experiment", "")
                measure_overlap = options.pop("measure_overlap", False)
                from autoortho.photogrammetry.cache_paths import local_directory
                parent = Path(saved_models)
                if parent.name != "photo-lab" or not parent.is_absolute():
                    raise ValueError("Expected a private Photo Lab directory")
                parent.mkdir(exist_ok=True, parents=True)
                local_directory(parent, (folder,))
                edition = json.dumps({k: options.get(k) for k in (
                    "centre", "msl", "blocks", "closeup", "charts", "arrival")}, sort_keys=True)
            city = contexts.enter_context(server(folder, inside=bool(saved_models) or measure_overlap, **options))
            if measure_overlap:
                # Natural repeats can request geometry for other jobs. Compare
                # actual server requests with successful generated model plans.
                # Keep only counts, separate nodes shared with cold conversions.
                from autoortho.photogrammetry.rocktree import Source
                original_plan = Source.plan
                city.requested = set()

                def planned(owner, cell, level, *args, **kwargs):
                    work = original_plan(owner, cell, level, *args, **kwargs)
                    plans[cell.ident, level] = {node.resource() for node, _ in work}
                    return work

                contexts.enter_context(patch.object(Source, "plan", planned))
        if os.environ.get("LAB_MESH_AUDIT") == "1":
            from . import quality
            quality.install(contexts, folder.parent, json.loads(os.environ.get("LAB_AUDIT_CENTRE", "null")))
        sys.exit(main(session_factory=MeasuredSession))
