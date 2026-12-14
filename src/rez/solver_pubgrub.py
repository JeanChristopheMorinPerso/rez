# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project


"""Optional Rust PubGrub search over lazily discovered Rez package families."""

from rez.config import config
from rez.exceptions import PackageFamilyNotFoundError, PackageNotFoundError, RezSystemError
from rez.solver import (
    DependencyConflict, DependencyConflicts,
    FailureReason, Solver as RezSolver, SolverStatus, _PackageEntry,
    _PackageScope, _PackageVariantSlice,
)
from rez.vendor.pygraph.classes.digraph import digraph
from rez.version import Requirement, RequirementList, VersionRange


class _NoSolution(FailureReason):
    def __init__(self, report, roots):
        self.report = report
        self.roots = roots

    def involved_requirements(self):
        return list(self.roots)

    def description(self):
        return self.report

    __str__ = description

    def __eq__(self, other):
        return isinstance(other, _NoSolution) and self.report == other.report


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
        self.conflicts = []
        self.cells = {}
        self.edges = {}
        self.missing = {}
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
                    if dep.name != source:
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
            except PackageFamilyNotFoundError as exc:
                self.missing[name] = exc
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

    def _edge(self, req):
        if req in self.edges:
            return self.edges[req]
        name = req.name
        if name.startswith('.'):
            spans = self._ephemeral(req)
        else:
            if name not in self.groups:
                self._load(name)
            if name in self.missing and not req.conflict and config.error_on_missing_variant_requires:
                raise self.missing[name]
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
                self.conflicts.append((variant, req, root))
                return [(req.name, self.rank[req.name], [])]
        # These implications belong only to this candidate, so PubGrub
        # retracts them together when it chooses another version or variant.
        return [self._edge(r) for r in self._expand(deps, self.required, name) if r.range is not None]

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
                    pins, report = _rez_pubgrub.solve(catalogue)
                    break
                except _Refine:
                    catalogue.conflicts.clear()
        except _Cancelled:
            return
        self.solve_count += 1
        phase = self.phase_stack[-1]
        if pins is None:
            if catalogue.conflicts:
                report += '\nRoot conflicts:\n' + '\n'.join(
                    '%s requires %s, incompatible with %s' % conflict
                    for conflict in catalogue.conflicts)
            phase.failure_reason = catalogue.root_failure or _NoSolution(report, self.request_list)
            phase.status = SolverStatus.failed
        else:
            phase.scopes = list(catalogue.scopes(pins))
            phase.status = SolverStatus.solved
            self.phase_stack[-1] = phase.finalise()

    def get_fail_graph(self, failure_index=None):
        reason = self.failure_reason(failure_index)
        if not isinstance(reason, _NoSolution):
            return super().get_fail_graph(failure_index)
        graph = digraph()
        graph.add_node('pubgrub', attrs=[('label', reason.description())])
        return graph
