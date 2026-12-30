"""Assemble optional child meshes without modifying the retained base."""
from dataclasses import dataclass, field

import shapely

from . import rocktree
from .rocktree import matching, uncovered, Unavailable
from .scenery import ClippedReplacement


def _fits(parts):
    return (len(parts) <= rocktree.MAX_PARTS
            and sum(len(p.faces) for p in parts) <= rocktree.MAX_TRIANGLES
            and sum(len(p.xyz) for p in parts) <= rocktree.MAX_VERTICES
            and sum(len(p.jpeg) for p in parts) <= rocktree.MAX_CELL_JPEG)


@dataclass(slots=True)
class Replacements:
    branches: dict = field(default_factory=dict)
    target: tuple = ()
    leaves: dict = field(default_factory=dict)

    retained: dict = field(default_factory=dict)
    carry: tuple = ()
    finer: dict = field(default_factory=dict)
    extras: dict = field(default_factory=dict)
    neighbours: dict = field(default_factory=dict)
    restored_neighbours: bool = False
    weights: dict = field(default_factory=dict)
    spare: tuple = ()

    def restore(self, source, cell, detail, previous, leaves, base, reserved, adjacent=()):
        """Restore every displayed branch and leaf without starting any transfers."""
        if source.epoch != detail.epoch or source.clock() >= source.expires or not previous or not (leaves or adjacent):
            return False
        # A previous fill can also display sparse L19 neighbours outside
        # the two focal branches. Restore exactly those octants, including
        # any carried branch, before allocating the close-up budget.
        neighbours = {}
        for code, digit in adjacent:
            if code in previous:
                return False
            neighbours.setdefault(code, set()).add(digit)
        if len(neighbours) > 4 or len(adjacent) > 8:
            return False
        count = 0
        for code in (*previous, *neighbours):
            branch = detail.projected((code,))
            if not branch:
                return False
            wanted = neighbours.get(code)
            groups = {}
            for node in matching(base[branch.start:branch.stop], branch.children):
                digit = int(node.path[-1])
                if wanted is not None and digit not in wanted:
                    continue
                cached = source.nodes.get((node, 0, cell))
                if not cached or not cached[0]:
                    return False
                groups[digit] = cached[0]
                reserved.extend(cached[0])
            count += len(groups)
            if (not groups or count > 16 or (wanted and groups.keys() != wanted)
                    or not _fits([*base, *reserved])):
                return False
            target = self.extras if wanted else self.branches
            target[code] = branch, groups
        self.restored_neighbours = bool(neighbours)
        if not leaves:
            return True
        self.retain(source, cell, detail, leaves, base, reserved)
        if sum(map(len, self.retained.values())) != len(leaves):
            return False
        self.leaves, self.retained = self.retained, {}
        self.target = leaves[0][:2]
        reserved.extend(p for group in self.leaves.values() for parts in group.values() for p in parts)
        return True

    def restore_fine(self, source, cell, previous, groups, pages, base, reserved):
        """Rebuild a complete L21 layer for an L22-only visit from resident data."""
        restored, children, parts = {}, {}, []
        for tag in previous:
            if len(tag) != 4 or tag[:3] not in groups:
                return None
            key, digit = tag[:3], tag[3]
            node, parent = groups[key]
            page = source.bulks.get((node.path, node.bulk))
            child = page.get(node.path+str(digit)) if page else None
            if not child or not matching(parent, (child,)):
                return None
            cached = source.nodes.get((child, 0, cell))
            if not cached or not cached[0]:
                return None
            pages[node.path] = page
            parts.extend(cached[0])
            children.setdefault(key, {})[digit] = cached[0]
            if not child.flags & 4:
                restored[tag] = child, cached[0]
        if not restored or not _fits([*base, *reserved, *parts]):
            return None
        self.finer.update(children)
        reserved.extend(parts)
        return restored

    def carry_forward(self, source, cell, detail, previous, base, reserved, *, slots=16):
        """Keep one complete L19 footprint inside the existing octant budget.

        Any deeper selections must be reserved first. Never fetch a packet
        or displace a closer target to carry the old branch forward.
        """
        if not self.branches or self.retained or source.epoch != detail.epoch or source.clock() >= source.expires:
            return
        slots = min(slots, 16 - sum(len(groups) for _, groups in self.branches.values()))
        for code in previous:
            if code in self.branches:
                continue
            branch = detail.projected((code,))
            if not branch:
                continue
            nodes = matching(base[branch.start:branch.stop], branch.children)
            if not nodes or len(nodes) > slots:
                continue
            groups = {}
            for node in nodes:
                found = source.nodes.get((node, 0, cell))
                if not found or not found[0]:
                    break
                groups[int(node.path[-1])] = found[0]
            if len(groups) != len(nodes):
                continue
            pieces = [p for group in groups.values() for p in group]
            if _fits([*base, *reserved, *pieces]):
                self.carry = (code, branch, groups)
                return

    def retain(self, source, cell, detail, previous, base, reserved):
        """Continue drawing cached leaves under the still selected parents.

        No fetch or decode is allowed. The original eight-octant limit,
        peak conversion ceilings and texture density floors still apply.
        """
        if source.epoch != detail.epoch or source.clock() >= source.expires:
            return
        budget = 8 - sum(len(group) for group in self.leaves.values())
        parts = [*base, *reserved]
        for code, digit, child in previous:
            if budget <= 0:
                break
            key = code, digit
            if code not in self.branches or child in self.leaves.get(key, {}):
                continue
            group = self.branches[code][1].get(digit)
            if not group:
                continue
            nodes = matching(group, detail.deeper.get(key, ()))
            node = next((n for n in nodes if int(n.path[-1]) == child), None)
            cached = source.nodes.get((node, 0, cell)) if node else None
            if not cached or not cached[0]:
                continue
            combined = parts + cached[0]
            if not _fits(combined):
                continue
            self.retained.setdefault(key, {})[child] = cached[0]
            parts = combined
            budget -= 1

    def assemble(self, base, codes, rejected, deeper, retain=False, depth=20):
        # Splice backwards so the original spans remain valid. Always start
        # from the complete parent, including after a failed child fit.
        parts = list(base)
        tags, added = [], []
        accepted = []
        leaves = {}
        for code in sorted(codes, key=lambda k: -self.branches[k][0].start):
            branch, groups = self.branches[code]
            valid = {d: g for d, g in groups.items() if (code, d) not in rejected}
            if not valid:
                continue
            accepted.append((code, tuple(valid)))
            span = slice(branch.start, branch.stop)
            parts[span] = uncovered(parts[span], valid)
            for digit, pieces in valid.items():
                key = (code, digit)
                if deeper and (key in self.leaves or (retain and key in self.retained)):
                    choices = dict(self.leaves.get(key, {}))
                    if retain:
                        choices.update(self.retained.get(key, {}))
                    children = {d: g for d, g in choices.items() if (*key, d) not in rejected}
                    pieces = uncovered(pieces, children)
                    leaves.update({(*key, d): g for d, g in children.items()})
                tags.extend([key]*len(pieces))
                added.extend(pieces)
        parts.extend(added)
        deep = 0
        layer = leaves
        while layer:
            following = {}
            for key, group in layer.items():
                children = self.finer.get(key) if len(key)+17 < depth else None
                if children:
                    group = uncovered(group, children)
                    following.update({(*key, d): g for d, g in children.items()})
                tags.extend([key]*len(group))
                parts.extend(group)
                deep += len(group)
            layer = following
        return parts, tags, accepted, deep, tuple(leaves)

    def _accepted(self, outcome, accepted, tags, leaves):
        outcome.refinement = "refined"
        outcome.children = sum(len(digits) for _, digits in accepted)
        outcome.branches = len(accepted)
        outcome.applied = tuple(code for code, _ in accepted if code in self.branches)
        outcome.retained_branches = tuple(code for code, _ in accepted
                                          if self.carry and code == self.carry[0])
        outcome.extra_quadrants = tuple(tag for tag in dict.fromkeys(tags) if tag[0] in self.extras)
        outcome.adjacent = tuple((code, d) for code, digits in accepted if code not in self.branches
                                 for d in digits)
        outcome.fine_applied = tuple(dict.fromkeys(tag for tag in tags if len(tag) > 3))
        outcome.deep = len(leaves)
        outcome.deep_applied = leaves
        outcome.retained_leaves = sum(d in self.retained.get((c, k), {}) for c, k, d in leaves)
        if leaves:
            parents = {leaf[:2] for leaf in leaves}
            code, digit = self.target if self.target in parents else leaves[0][:2]
            outcome.deep_target = code, digit & 3
        outcome.pending_detail = None

    def _fit_restored(self, base, convert, outcome):
        """Keep every L19 section through a wider view or a closer inspection.

        All displayed branches were restored from the same source epoch.
        Never lose a neighbour to make room for a new centre leaf. On a
        clipped L20, retry once with its exact parent octant restored.
        """
        extended = Replacements({**self.branches, **self.extras}, self.target, self.leaves,
                                finer=self.finer)
        depth = max((len(k)+18 for k in self.finer), default=20)
        rejected = set()
        for _ in range(2):
            pieces, tags, accepted, deep, leaves = extended.assemble(
                base, tuple(extended.branches), rejected, True, depth=depth)
            if (self.leaves and not leaves) or (self.finer and depth < 21):
                break
            try:
                result = convert(pieces, tuple(tags), deep)
            except (Unavailable, ValueError, OSError, shapely.errors.GEOSException) as exc:
                outcome.fallback_reason = str(exc)[:96]
                if isinstance(exc, ClippedReplacement):
                    outcome.clipped += len(exc.indices)
                if depth > 20:
                    depth -= 1
                    continue
                if isinstance(exc, ClippedReplacement):
                    failed = {tags[i] for i in exc.indices}
                    for tag in failed:
                        rejected.update(leaf for leaf in leaves if leaf[:len(tag)] == tag)
                    if not rejected:
                        break
                else:
                    # Retain the groups with the most raised surface.
                    # An ordinary first pass without weights keeps its
                    # original projection order. Restore other parent bits.
                    if len(leaves) < 2:
                        break
                    selected = sorted(leaves, key=lambda k: -self.weights.get(k, 0.))
                    rejected.update(selected[len(selected)//2:])
                continue
            self._accepted(outcome, accepted, tags, leaves)
            return result
        return None

    def fit(self, base, convert, outcome):
        codes = tuple(self.branches)
        warm = {}
        if self.carry:
            code, branch, groups = self.carry
            warm[code] = branch, groups
        if self.restored_neighbours:
            return self._fit_restored(base, convert, outcome)
        if self.neighbours:
            # A spare group may fail independently. Retry without it once.
            # Never trade an active leaf or higher layer for a neighbour.
            extended = Replacements(self.branches, self.target, self.leaves,
                                    self.neighbours, finer=self.finer)
            depth = max((len(k)+18 for k in self.finer), default=20)
            for omit in (((), self.spare) if self.spare else ((),)):
                pieces, tags, accepted, deep, leaves = extended.assemble(
                    base, codes, omit, True, True, depth)
                try:
                    result = convert(pieces, tuple(tags), deep)
                except (Unavailable, ValueError, OSError, shapely.errors.GEOSException) as exc:
                    outcome.fallback_reason = str(exc)[:96]
                else:
                    self._accepted(outcome, accepted, tags, leaves)
                    outcome.adjacent_leaves = tuple(t for t in leaves if t[2] in self.neighbours.get(t[:2], {}))
                    return result
        # A fully clipped neighbour can restore its own parent bits.
        # Try that once before dropping the other valid neighbours. Never
        # weaken the previously displayed branch or a primary selection.
        for extra in (({**warm, **self.extras}, warm) if self.extras else (warm,)):
            if not extra:
                break
            extended = Replacements({**self.branches, **extra}, self.target, self.leaves, self.retained)
            rejected = set()
            for _ in range(2):
                pieces, tags, accepted, deep, leaves = extended.assemble(
                    base, (*codes, *extra), rejected, bool(self.leaves), bool(self.retained))
                try:
                    result = convert(pieces, tuple(tags), deep)
                except ClippedReplacement as exc:
                    if rejected or not self.extras or extra is warm:
                        break
                    failed = {tags[i] for i in exc.indices}
                    if (not failed or any(t[0] not in self.extras for t in failed)
                            or len(failed) >= sum(len(g) for _, g in self.extras.values())):
                        break
                    outcome.clipped += len(exc.indices)
                    rejected = failed
                    continue
                except (Unavailable, ValueError, OSError, shapely.errors.GEOSException):
                    break
                self._accepted(outcome, accepted, tags, leaves)
                return result
        choices = [codes] + ([(k,) for k in codes] if len(codes) == 2 else [])
        for choice in choices:
            deeper = bool(self.leaves and self.target[0] in choice)
            rejected = set()
            # At most one partial retry per depth. A fully failed pair can
            # still fall back to a single good branch without more I/O.
            retain = bool(deeper and self.retained)
            # At most two extra attempts. A failed depth restores its
            # untouched parent before the normal L20 fallback applies.
            depth = max((len(k)+18 for k in self.finer), default=20) if deeper and choice == codes else 20
            for _ in range(4 + int(retain) + depth-20):
                pieces, tags, accepted, deep, leaves = self.assemble(base, choice, rejected, deeper, retain, depth)
                if not tags:
                    break
                try:
                    result = convert(pieces, tuple(tags), deep)
                except ClippedReplacement as exc:
                    outcome.fallback_reason = str(exc)
                    outcome.clipped += len(exc.indices)
                    if depth > 20 and any(len(tags[i]) > 3 for i in exc.indices):
                        depth -= 1
                        continue
                    if retain:
                        retain = False
                        continue
                    failed = {tags[i] for i in exc.indices}
                    if deep:
                        # Restore only a failed parent, preserving upgrades
                        # in an adjacent quadrant and other branches.
                        for key in {leaf[:2] for leaf in leaves} & failed:
                            failed.remove(key)
                            failed.update(leaf for leaf in leaves if leaf[:2] == key)
                    rejected.update(failed)
                    continue
                except (Unavailable, ValueError, OSError, shapely.errors.GEOSException) as exc:
                    outcome.fallback_reason = str(exc)[:96]
                    if depth > 20:
                        depth -= 1
                        continue
                    if retain:
                        retain = False
                        continue
                    if deep:
                        deeper = False
                        continue
                    break
                self._accepted(outcome, accepted, tags, leaves)
                return result
        outcome.refinement = "fit fallback"
        return None
