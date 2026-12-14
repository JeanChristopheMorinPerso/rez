# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project


"""Test the optional Rust PubGrub solver."""

from importlib.util import find_spec
import unittest
from unittest.mock import patch

from rez.config import config
from rez.exceptions import PackageNotFoundError
from rez.package_repository import package_repository_manager
from rez.resolved_context import ResolvedContext
from rez.resolver import Resolver
from rez.solver import Solver, SolverCallbackReturn, SolverStatus
from rez.solver_pubgrub import PubGrubSolver
from rez.tests.util import TestBase
from rez.version import Requirement


@unittest.skipUnless(find_spec('_rez_pubgrub'), 'requires the optional rez-pubgrub extension')
class TestPubGrub(TestBase):
    @classmethod
    def setUpClass(cls):
        cls.paths = [cls.data_path('solver', 'packages')]
        cls.settings = dict(packages_path=cls.paths, package_filter=None,
                            implicit_packages=[], resolve_caching=False)

    def test_opt_in(self):
        self.assertEqual(config.solver_backend, 'rez')
        resolver = Resolver(None, [Requirement('pyfoo')], self.paths)
        default_key = resolver._memcache_key()
        config.override('solver_backend', 'pubgrub-rs')
        self.assertNotEqual(default_key, resolver._memcache_key())
        with patch.object(Solver, 'solve_step', side_effect=AssertionError('legacy search')):
            context = ResolvedContext(['pyfoo-3.0'])
            self.assertEqual([p.qualified_name for p in context.resolved_packages],
                             ['python-2.5.2[]', 'pyfoo-3.0.0[]'])
        with patch('_rez_pubgrub.solve', side_effect=RuntimeError('native search')):
            with self.assertRaisesRegex(RuntimeError, 'native search'):
                ResolvedContext(['pyfoo-3.0'])

    def test_lazy_ephemeral_and_optional_dependency(self):
        path = 'memory@pubgrub-ephemeral'
        package_repository_manager.get_repository(path).data = {
            'tool': {'2': dict(name='tool', version='2', requires=['.api-3+', '~other-2']),
                     '1': dict(name='tool', version='1', requires=['.api-1'])},
            'other': {'1': dict(name='other', version='1')},
        }
        config.override('solver_backend', 'pubgrub-rs')
        context = ResolvedContext(['tool', '.api-<5'], package_paths=[path])
        self.assertEqual([p.qualified_name for p in context.resolved_packages], ['tool-2[]'])
        self.assertEqual(list(map(str, context.resolved_ephemerals)), ['.api-3+<5'])
        context = ResolvedContext(['tool', 'other'], package_paths=[path])
        self.assertEqual(str(context.get_resolved_package('tool').version), '1')

    def test_dynamic_family_priority(self):
        path = 'memory@pubgrub-priority'
        releases = {
            'app': {'2': ['bridge'], '1': []},
            'bridge': {'1': ['a']},
            'a': {'2': ['b-1'], '1': []},
            'b': {'2': [], '1': []},
            'launcher': {'2': ['b'], '1': []},
            'tool': {'2': ['a'], '1': ['host-1']},
            'host': {'2': [], '1': []},
        }
        package_repository_manager.get_repository(path).data = {
            name: {v: dict(name=name, version=v, requires=deps) for v, deps in versions.items()}
            for name, versions in releases.items()
        }
        for backend in ('rez', 'pubgrub-rs'):
            config.override('solver_backend', backend)
            for request in (
                # Choosing app-2 makes weak a mandatory via bridge before deciding b.
                ['~a-1+', 'app', 'b'],
                # Eliminating tool-1 exposes a before launcher-2 introduces b.
                ['launcher', 'tool', 'host-2'],
            ):
                with self.subTest(backend=backend, request=request):
                    context = ResolvedContext(request, package_paths=[path])
                    self.assertEqual(str(context.get_resolved_package('a').version), '2')
                    self.assertEqual(str(context.get_resolved_package('b').version), '1')
            # Backtracking from app-2 must withdraw the inferred requirement on a.
            context = ResolvedContext(['app', '!a'], package_paths=[path])
            self.assertEqual([p.qualified_name for p in context.resolved_packages], ['app-1[]'])

    def test_missing_required_release(self):
        path = 'memory@pubgrub-missing-release'
        package_repository_manager.get_repository(path).data = {
            'app': {'1': dict(name='app', version='1', requires=['lib-9'])},
            'lib': {'1': dict(name='lib', version='1')},
        }
        for backend in ('rez', 'pubgrub-rs'):
            config.override('solver_backend', backend)
            with self.assertRaises(PackageNotFoundError):
                ResolvedContext(['app'], package_paths=[path])
            # A conflicting explicit request instead yields a failed context.
            self.assertFalse(ResolvedContext(['app', 'lib-1'], package_paths=[path]).success)

    def test_abort_then_reset(self):
        solver = PubGrubSolver([Requirement('pyfoo')], self.paths,
                               callback=lambda state: (SolverCallbackReturn.abort, 'stop'))
        solver.solve()
        self.assertEqual(solver.status, SolverStatus.unsolved)
        self.assertEqual(solver.abort_reason, 'stop')
        solver.reset()
        solver.callback = None
        solver.solve()
        self.assertEqual(solver.status, SolverStatus.solved)
