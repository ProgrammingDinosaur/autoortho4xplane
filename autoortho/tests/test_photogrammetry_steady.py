"""Exact reuse across control-loop passes, including same-size replacements."""
from autoortho.photogrammetry.demand import Demand
from autoortho.photogrammetry.geo import Cell, below


def test_coverage_reuse_tracks_quarters_voids_and_split_membership():
    d = Demand(False)
    home = Cell.at(19.43, -99.13).ident
    other = home+1
    children = below(home)
    d.ready.update(dict.fromkeys(children[:3]))
    d.void.add(children[3])
    d._refresh()
    assert d.under == {home} and not d.torn
    unchanged = d.under
    d._refresh()
    assert d.under is unchanged

    d.void.clear()
    d.void.add(below(other)[3])
    d._refresh()
    assert d.torn == {home}
    d.split.children[home] = children
    d._refresh()
    assert not d.torn
    d.split.children.clear()
    d.split.children[other] = below(other)
    d._refresh()
    assert d.torn == {home}
    del d.ready[children[0]]
    d.ready[below(other)[0]] = None
    d._refresh()
    assert d.under == {home, other} and d.torn == {home}


def test_join_families_follow_keys_and_order():
    from autoortho.photogrammetry.joins import _families

    home = Cell.at(19.43, -99.13).ident
    keys = below(home)
    first = _families(keys)
    assert _families(keys) is first
    leaves, groups = first
    assert leaves == keys and groups == ((home, keys),)
    assert _families(keys[::-1]) == (keys[::-1], ((home, keys[::-1]),))
    changed = (home, *keys[1:])
    assert _families(changed)[0] == keys[1:]
    assert _families(changed)[1][-1] == (home, keys[1:])
    assert _families(below(home+1))[1] == ((home+1, below(home+1)),)


def test_complete_quarters_skip_priority_check_until_one_goes_missing(monkeypatch):
    from types import SimpleNamespace
    from autoortho.photogrammetry.planner import Pick

    d = Demand(False)
    home = Cell.at(19.43, -99.13).ident
    children = below(home)
    d.fitted.add(home)
    d.split.children[home] = children
    d.picks = {k: Pick(Cell.of(k), k, 18, 1024, 70., 70., 30.) for k in children}
    d.ready = {k: SimpleNamespace(level=19) for k in children}
    d.validated.update(children)
    checks = []
    sharp = d.sharp
    monkeypatch.setattr(d, "sharp", lambda k: checks.append(k) or sharp(k))
    assert d.quarters(1.) == []
    assert not checks
    del d.ready[children[-1]]
    next_pick, = d.quarters(2.)
    assert next_pick.key == children[-1] and next_pick.distance == 0.
    d.validated.clear()
    assert [p.distance for p in d.quarters(3.)] == [70.]*4


def test_land_and_projected_shares_follow_entire_ordered_plan():
    from dataclasses import replace
    from autoortho.photogrammetry.planner import Pick

    d = Demand(False)
    home = Cell.at(19.43, -99.13).ident
    child = below(home)[0]
    a, b, c = (Pick(Cell.of(k), k, 18, 1024, 500., 70., 30.) for k in (home, home+1, child))
    d.picks = {p.key: p for p in (a, c, b)}
    d.planner.merging = True
    land, projected = d._landscape()
    assert land == (a, b) and projected == ((a, .01), (b, .01))
    assert d._landscape()[0] is land
    d.picks[child] = replace(c, share=.02)
    assert d._landscape()[1] == ((d.picks[child], .02),)
    d.picks = {p.key: p for p in (b, c, a)}
    assert d._landscape()[0] == (b, a)
    d.picks[b.key] = replace(b, seen=False)
    assert d._landscape()[1] == ((a, .01),)
    d.planner.merging = False
    assert not d._landscape()[1]


def test_quarter_candidates_recheck_display_and_same_size_plan_changes():
    from dataclasses import replace
    from types import SimpleNamespace
    from autoortho.photogrammetry.planner import Pick
    from autoortho.photogrammetry.protocol import Row

    d = Demand(False)
    home = Cell.at(19.43, -99.13).ident
    children = below(home)
    a, b = children[:2]
    d.fitted.add(home)
    d.split.children[home] = children
    d.picks = {k: Pick(Cell.of(k), k, 19, 2048, 70., 70., 30.) for k in children}
    d.ready = {k: Row(k, bytes([i+1])*16, 19., -99., 2000., 18, 1, 1, 1) for i, k in enumerate(children)}
    d.validated.update(children)
    d.split.sharp.add(a)
    first = d._quarter_candidates()
    assert d._quarter_candidates() is first
    display = SimpleNamespace(failed={}, displayed=lambda k, asset: False)
    assert [p.key for p in d.quarters(1.)] == [a]
    assert not d.quarters(1., display=display)
    display.failed[a] = d.ready[a].asset
    assert [p.key for p in d.quarters(2., display=display)] == [a]
    d.ready[a] = replace(d.ready[a], level=19)
    assert not d.quarters(3.)
    d.split.sharp = {b}
    d.picks[b] = replace(d.picks[b], distance=100.)
    assert d.quarters(4.) == [d.picks[b]]
    d.dull.add(b)
    assert not d.quarters(5.)
    d.validated.remove(a)
    assert [p.key for p in d.quarters(6.)] == [a]
    d.void.add(a)
    assert not d.quarters(7.)
    d.void.clear()
    d.fitted.clear()
    assert not d.quarters(8.)
    d.fitted.add(home)
    d.validated.clear()
    d.dull.clear()
    d.split.children[home] = children[::-1]
    assert [p.key for p in d.quarters(9.)] == list(children[::-1])
