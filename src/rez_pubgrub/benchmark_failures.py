# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project
# ruff: noqa: INP001

"""Compare failed contexts and their graphs. Run with the extension installed."""

import argparse
import json
from pathlib import Path
import tarfile
from time import perf_counter

from rez import module_root_path
from rez.config import config
from rez.exceptions import PackageFamilyNotFoundError, PackageNotFoundError
from rez.package_repository import package_repository_manager
from rez.resolved_context import ResolvedContext
from rez.solver import Solver
from rez.solver_pubgrub import PubGrubSolver
from rez.utils.graph_utils import save_graph
from rez.utils.resolve_graph import failure_detail_from_graph
from rez.version import Requirement


def cases(out):
    data = Path(module_root_path) / 'data'
    fixtures = str(data / 'tests/solver/packages')
    for name, request in {
        'direct': 'python-2.5 python-2.6',
        'root': 'pyfoo-3.1 python-2.7+ nada',
        'transitive': 'pyodd<2 python-2.7 nada',
        'weak': 'pyfoo-3.1 ~python-2.5 nada',
        'excluded': 'pybah !python nada',
        'reduction': 'nopy python-2.5.2 nada',
        'alternatives': 'bahish pybah<5 nada',
        'ephemeral': 'pybah-4 pyfoo-3.0 nada',
        'cycle': 'pymum-1 nada',
        'missing': 'missing_variant_requires',
        'version': 'python-8',
    }.items():
        yield name, fixtures, request.split()

    memory = 'memory@failure-benchmark'
    releases = {
        'x': {'1': [], '2': [], '3': []}, 'y': {'1': [], '2': []},
        'left': {'1': ['x-1', 'y-1'], '2': ['x-2', 'y-2']},
        'right': {'1': ['x-1', 'y-2'], '2': ['x-2', 'y-1']},
        'app': {'1': ['plugin'], '2': ['bridge']},
        'plugin': {'1': ['x-1']}, 'bridge': {'1': ['x-2']},
    }
    noise = ['extra%d' % i for i in range(100)]
    releases.update({n: {'1': []} for n in noise})
    repo = package_repository_manager.get_repository(memory)
    repo.data = {name: {v: dict(name=name, version=v, requires=deps)
                        for v, deps in versions.items()} for name, versions in releases.items()}
    repo.data['tool'] = {'1': dict(name='tool', version='1', variants=[['x-1'], ['!x-2']])}
    yield 'variants', memory, ['tool', 'x-2', 'extra0']
    yield 'branches', memory, ['app', 'x-3', 'extra0']
    yield 'joint', memory, ['left', 'right', 'extra0']
    yield 'large', memory, ['tool', 'x-2'] + noise

    benchmark = data / 'benchmarking'
    with tarfile.open(benchmark / 'packages.tar.gz') as archive:
        archive.extractall(out, filter='data')
    yield 'benchmark', str(out / 'packages'), json.loads((benchmark / 'requests.json').read_text())[2]


def measure(request, path, backend, prune, stem, render):
    config.override('solver_backend', backend)
    config.override('prune_failed_graph', prune)
    start = perf_counter()
    try:
        ctx = ResolvedContext(request, package_paths=[path], add_implicit_packages=False, caching=False)
    except (PackageFamilyNotFoundError, PackageNotFoundError) as exc:
        return dict(status=type(exc).__name__, message=str(exc))
    seconds = perf_counter() - start
    assert ctx.status.name == 'failed', (request, ctx.status)
    graph = ctx.graph()
    dot = ctx.graph(as_dot=True)
    stem.with_suffix('.dot').write_text(dot)
    if render:
        save_graph(dot, str(stem.with_suffix('.png')))
    solver_cls = Solver if backend == 'rez' else PubGrubSolver
    solver = solver_cls([Requirement(r) for r in request], [path], prune_unfailed=prune)
    solver.solve()
    assert ctx.failure_description == solver.failure_description()
    labels = {n: dict(graph.node_attributes(n))['label'] for n in graph.nodes()}
    return dict(status=ctx.status.name, message=ctx.failure_description,
                kind=type(solver.failure_reason()).__name__, packages=list(map(str, solver.failure_packages())),
                paths=failure_detail_from_graph(graph), nodes=sorted(labels.values()),
                edges=sorted((labels[a], graph.edge_label((a, b)), labels[b]) for a, b in graph.edges()),
                seconds=seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out', type=Path)
    parser.add_argument('--render', action='store_true', help='Also write PNGs using Graphviz')
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True)
    config.override('package_filter', None)
    config.override('error_on_missing_variant_requires', True)
    results = []
    for name, path, request in cases(out):
        for prune in (True, False):
            pair = {}
            for backend in ('rez', 'pubgrub-rs'):
                stem = out / ('%s-%s-%d' % (name, backend, prune))
                pair[backend] = measure(request, path, backend, prune, stem, args.render)
            a, b = pair.values()
            differences = sorted(k for k in a.keys() | b.keys() if k != 'seconds' and a.get(k) != b.get(k))
            print(name, 'pruned' if prune else 'full', differences or 'match')
            results.append(dict(case=name, request=request, prune=prune, runs=pair, differences=differences))
    (out / 'results.json').write_text(json.dumps(results, indent=2))


if __name__ == '__main__':
    main()
