# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project


"""Optional Rust PubGrub search over lazily discovered Rez package families."""

from __future__ import annotations

from rez.config import config
from rez.exceptions import PackageFamilyNotFoundError, PackageNotFoundError, RezSystemError
from rez.solver import (
    DependencyConflict, DependencyConflicts, IncompatibleDependencies,
    Solver as RezSolver, SolverStatus, TotalReduction, _PackageEntry, _PackageScope,
    _PackageVariantSlice,
)
from rez.version import Requirement, RequirementList, VersionRange


class _Refine(Exception):
    """New ephemeral boundaries require rebuilding earlier PubGrub terms."""


class _Cancelled(Exception):
    pass


class _Catalogue:
    def __init__(self, solver):
        self.solver = solver
        self.rank = {r.name: i for i, r in enumerate(solver.request_list)}
        self.groups = {}
        self.entries = {}
        self.extractions = {}
        self.implications = {}
        self.intersection_conflict = None
        self.cells = {}
        self.edges = {}
        self.missing = set()
        self.expanded = set()
        self.slices = {}
        self.root_failure = None
        # Rez finishes extraction before reducing. Interleaving the two
        # lets a newly exposed dependency jump ahead of earlier scopes.
        self.required = self._expand(solver.request_list, fixed=None)
        self.expanded.clear()
        if not self.root_failure:
            self.required = self._expand(self.required, fixed=self.required)

    def _common_dependencies(self, req, fixed, mandatory):
        # Reuse the exhausted slice when its range hasn't changed. Reduction
        # returns a fresh slice if it exposes anything else to extract.
        family = self.slices.get(req)
        if family is None:
            try:
                family = self.solver._get_variant_slice(req.name, req.range)
            except PackageFamilyNotFoundError:
                return  # _edge applies the configured missing-family policy.
        if not family:
            # Adding a missing scope raises; narrowing an existing root fails.
            if mandatory and self.solver.request_list.get(req.name) is None:
                raise PackageNotFoundError("Package could not be found: %s" % req)
            return

        # A reduction can expose additional shared dependencies. Skip it
        # when every possible target is already common or mandatory.
        if (fixed is not None and len(family) > 1
                and family.fam_requires - family.common_fams - fixed.names):
            for name in family.fam_requires:
                constraint = fixed.get(name)
                if constraint and name != req.name:
                    family, _ = family.reduce_by(constraint)
                    if not family:
                        return  # Leave the conflicting edges to PubGrub.
        while family.extractable:
            family, dep = family.extract()
            yield dep
        if fixed is None:
            self.slices[req] = family

    def _expand(self, requests, fixed, source=None):
        # Reserve priorities breadth-first, as Rez does after splitting a
        # scope. Only the first visit needs lookahead. Even on backtracking
        # every candidate still contributes all its direct dependencies.
        pending = requests
        while pending:
            extra = []
            for req in pending:
                if req.conflict or req.name.startswith('.') or req.name in self.expanded:
                    continue
                if not self.solver._do_callback():
                    raise _Cancelled
                self.expanded.add(req.name)
                self.rank.setdefault(req.name, len(self.rank))
                if source is None:
                    req = requests.get(req.name)
                else:
                    root = fixed.get(req.name)
                    if root:
                        req = root.merged(req)
                        if req is None:
                            continue
                for dep in self._common_dependencies(req, fixed, source is None):
                    if source is None:
                        self.extractions[req.name, dep.name] = dep
                    elif dep.name == source[0]:
                        continue
                    else:
                        # The native edge skips the intermediate family. Keep
                        # its original requirement for this candidate only.
                        self.implications.setdefault(source, []).append((req.name, dep))
                    extra.append(dep)
            if not extra:
                break
            pending = RequirementList(extra)
            if pending.conflict:
                if source is None:
                    self.root_failure = DependencyConflicts([DependencyConflict(*pending.conflict)])
                break
            merged = RequirementList(list(requests) + list(pending))
            if merged.conflict:
                if source is None:
                    self.intersection_conflict = merged.conflict[1]
                break
            requests = merged
        return requests

    def _load(self, name):
        # Only immutable root restrictions may shrink the domain. A different
        # branch may need versions outside the first transitive request.
        root = self.required.get(name)
        allowed = VersionRange()
        if root and root.range is not None:
            allowed = allowed - root.range if root.conflict else root.range
        family = self.slices.get(root)
        if family is None and allowed is not None:
            try:
                family = self.solver._get_variant_slice(name, allowed)
            except PackageFamilyNotFoundError:
                self.missing.add(name)
        groups = self.groups[name] = []
        values = self.entries[name] = [None]  # ID zero witnesses optional absence.
        if family:
            family.sort_versions()
            for entry in family.entries:
                start = len(values)
                values.extend([(entry, start)] * len(entry))
                groups.append((entry.version, start, len(values)))

    def _variant(self, name, candidate):
        # A requirement accepts entire releases. Sorting variants can wait
        # until the first decision inside that release's block of IDs.
        entry, start = self.entries[name][candidate]
        if len(entry) > 1:
            entry.sort()
        return entry.variants[candidate - start]

    def _ephemeral(self, req):
        # A cell may be disjoint. Membership is constant across the whole cell.
        cells = self.cells.get(req.name, [VersionRange()])
        parts = [part for cell in cells for part in (cell & req.range, cell - req.range)
                 if part is not None]
        restart = req.name in self.cells and len(parts) != len(cells)
        self.cells[req.name] = parts
        if restart:
            self.edges.clear()
            raise _Refine
        return [(i, i + 1) for i, cell in enumerate(parts, 1)
                if cell.intersects(req.range) != req.conflict]

    def _edge(self, req, source=None):
        if req in self.edges:
            return self.edges[req]
        name = req.name
        if name.startswith('.'):
            spans = self._ephemeral(req)
        else:
            if name not in self.groups:
                self._load(name)
            if name in self.missing and not req.conflict and config.error_on_missing_variant_requires:
                if source is None:
                    parents = [p for p, target in self.extractions if target == name]
                else:
                    parents = [p for p, dep in self.implications.get(source, ()) if dep.name == name]
                    if not parents:
                        parents = [source[0]]
                raise PackageFamilyNotFoundError(
                    'package family not found: %s, was required by: %s (searched: %s)'
                    % (name, ', '.join(parents), '; '.join(self.solver.package_paths)))
            spans = [(lo, hi) for version, lo, hi in self.groups[name]
                     if (version in req.range) != req.conflict]
        runs = [(0, 1)] if req.conflict else []
        for lo, hi in spans:
            if runs and runs[-1][1] == lo:
                runs[-1] = (runs[-1][0], hi)
            else:
                runs.append((lo, hi))
        edge = (name, self.rank.setdefault(name, len(self.rank)), runs)
        self.edges[req] = edge
        return edge

    def dependencies(self, name, candidate):
        """Called by PubGrub only the first time it tries a physical variant."""
        if not self.solver._do_callback():
            raise _Cancelled
        if not candidate or name.startswith('.'):
            return []
        if name == '<request>':
            self.expanded = set(self.required.names)
            return [self._edge(r) for r in self.required
                    if not r.conflict or r.name.startswith('.') and r.range is not None]
        variant = self._variant(name, candidate)
        deps = variant.requires_list
        # Reject a branch contradicted by a root before loading missing siblings.
        for req in deps:
            root = self.required.get(req.name)
            if root and req.conflicts_with(root):
                return [(req.name, self.rank[req.name], [])]
        # These implications belong only to this candidate, so PubGrub
        # retracts them together when it chooses another version or variant.
        source = (name, candidate)
        return [self._edge(r, source) for r in self._expand(deps, self.required, source) if r.range is not None]

    def _proof_paths(self, proof):
        # A proof can combine multiple physical variants into one range, even
        # when their original Rez requests differed but encoded the same set.
        for node in proof:
            if node.kind != 'dependency':
                continue
            (name, _, spans), (target, _, _) = node.terms
            if name == '<request>':
                continue
            for lo, hi in spans:
                for candidate in range(lo, hi + 1):
                    variant = self._variant(name, candidate)
                    # Recover the chain behind a propagated dependency. Each
                    # intermediate family was expanded once, breadth-first.
                    paths: dict[str, tuple[Requirement, ...]] = {r.name: (r,) for r in variant.requires_list}
                    if target in paths:
                        yield variant, paths[target]
                    for parent, dep in self.implications.get((name, candidate), ()):
                        path = paths[parent] + (dep,)
                        paths.setdefault(dep.name, path)
                        if dep.name == target:
                            yield variant, path

    def failure(self, phase, proof):
        # Restore the scopes and extraction edges only on failure. No legacy
        # phase search, splitting or replay of the native decisions is needed.
        scopes = {s.package_name: s for s in phase.scopes}
        unavailable = []
        for req in self.required:
            if not req.conflict and not req.name.startswith('.') and not self.groups[req.name]:
                unavailable.append(req)
                continue
            if req.name not in scopes or req != self.solver.request_list.get(req.name):
                scopes[req.name] = _PackageScope(req, self.solver)
        phase.scopes = list(scopes.values())
        phase.extractions = self.extractions
        for parent, target in self.extractions:
            if parent in scopes and scopes[parent].variant_slice:
                scopes[parent].variant_slice.extracted_fams.add(target)

        if self.root_failure:
            return self.root_failure
        if unavailable:
            return IncompatibleDependencies([], unavailable)
        dep = self.intersection_conflict
        if dep is not None:
            conflict = DependencyConflict(dep, scopes[dep.name].package_request)
            return DependencyConflicts([conflict])

        paths = sorted(self._proof_paths(proof), key=lambda item: (str(item[0]), str(item[1][-1])))
        # Check only family pairs cited in the proof. A reduction is a valid
        # explanation only if it rules out the entire source scope.
        pairs = dict.fromkeys((variant.name, path[0].name) for variant, path in paths if len(path) == 1)
        for parent, target in pairs:
            if parent in scopes and target in scopes and parent != target:
                remaining, reductions = scopes[parent].reduce_by(scopes[target].package_request)
                if remaining is None:
                    return TotalReduction(reductions)

        names = {r.name for _, path in paths for r in path}
        names.update(v.name for v, _ in paths)
        constraints = [r for r in self.solver.request_list if r.name in names]
        return IncompatibleDependencies(paths, constraints)

    def scopes(self, pins):
        # Follow positive edges only; optional decisions cannot install packages.
        work = list(self.solver.request_list)
        visited = set()
        for req in work:
            name = req.name
            if req.conflict or name.startswith('.') or name in visited:
                continue
            visited.add(name)
            variant = self._variant(name, pins[name])
            work.extend(variant.requires_list)
            exact = VersionRange.from_version(variant.version, '==')
            scope = _PackageScope(Requirement.construct(name, exact), self.solver)
            entry = _PackageEntry(variant.variant.parent, [variant], self.solver)
            chosen = _PackageVariantSlice(name, [entry], self.solver)
            chosen.extracted_fams.update(chosen.common_fams)
            scope.variant_slice = chosen
            scope._update()
            yield scope
        for req in RequirementList([r for r in work if r.name.startswith('.')]):
            if not req.conflict:
                yield _PackageScope(req, self.solver)


class PubGrubSolver(RezSolver):
    cache_version = 2  # Dynamic family priorities change the preferred solution.

    def reset(self):
        super().reset()
        self.abort_reason = self.callback_return = None

    def _do_callback(self):
        return self.abort_reason is None and super()._do_callback()

    def solve_step(self):
        if self.status != SolverStatus.unsolved:
            return
        try:
            import _rez_pubgrub
        except ImportError as exc:
            raise RezSystemError("Install src/rez_pubgrub to use solver_backend='pubgrub-rs'") from exc
        self.solve_begun = True
        try:
            catalogue = _Catalogue(self)
            while True:
                try:
                    pins, proof = _rez_pubgrub.solve(catalogue)
                    break
                except _Refine:
                    catalogue.implications.clear()
        except _Cancelled:
            return
        self.solve_count += 1
        phase = self.phase_stack[-1]
        if pins is None:
            phase.failure_reason = catalogue.failure(phase, proof)
            phase.status = SolverStatus.failed
        else:
            phase.scopes = list(catalogue.scopes(pins))
            phase.status = SolverStatus.solved
            self.phase_stack[-1] = phase.finalise()
