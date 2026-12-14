# Experimental PubGrub solver

Rez still defaults to `rez`. To try the other backend, install this separate
extension into the Python environment that runs Rez. From the checkout root,
with Rust 1.92 or later and a linker available:

```sh
python -m pip install ./src/rez_pubgrub
REZ_SOLVER_BACKEND=pubgrub-rs rez-env --no-cache --ni --paths "$PWD/src/rez/data/tests/solver/packages" pyfoo-3.0 -c 'echo $REZ_USED_RESOLVE'
```

For an `install.py` installation, use its `rez-python` instead of `python`.
Unset `REZ_SOLVER_BACKEND` or set it to `rez` to switch back. The backends
use distinct resolve cache keys. Selecting `pubgrub-rs` without installing the
extension raises an error on a fresh solve. There is no legacy search fallback.

## What participates in search

`rez.solver_pubgrub` uses Rez's loader, filters and orderers. It first ranks
requested families and their common dependencies breadth-first. It then checks
which additional dependencies become mandatory when it rules out candidates
incompatible with those requests. Doing this in two passes keeps newly exposed
families behind the ones Rez would already have discovered.

During search, the first visit to a new family looks ahead through its common
dependencies. Each dependency allows the union of the remaining candidates'
ranges. These extra constraints belong to the candidate that introduced them,
so they disappear if PubGrub backtracks. The discovery priorities persist.
Every candidate always supplies its own direct requirements.

Rust runs `pubgrub::resolve`. Candidate IDs start at one, in preference order,
with a contiguous block per release and one ID per physical variant. Rez sorts
variants only when a decision reaches that release. ID zero permits absence on
weak or conflict edges. The provider defers these decisions behind required
families. It calls Python for dependencies as it tries candidates. A new
ephemeral boundary can split a previously encoded range, in which case search
restarts with the finer partition. The context gets the actual intersection.

Rez finalises the positively reachable selection, checks cycles and orders
packages. It can choose different valid versions and variants when its usual
split order differs from PubGrub's. Missing metadata may also surface in a
different order. Cancellation is cooperative during discovery and dependency calls;
one native search is one Rez step, so `max_fails` cannot limit native backtracks.

## Failure diagnostics

When resolution fails, Rust returns a list of proof nodes. Node zero is the
conclusion. Derived nodes refer to two causes by index. Each term identifies
a family, its polarity and inclusive candidate intervals. Integer gaps do not
represent missing Rez releases.

Python tracks which package introduced each requirement, including indirect
requirements inferred while trying a variant. Only after an unsuccessful search
does it reconstruct the scopes and check proof edges against the original
metadata. It uses `DependencyConflicts` for incompatible extractions and
`TotalReduction` when a constraint eliminates every variant in a family.
When several decisions conflict jointly, `IncompatibleDependencies` shows
the alternatives cited by the proof. These can differ from the single branch
shown by Rez. All three use Rez's graph renderer and `prune_failed_graph`.

To compare both backends, run the following from the checkout in a development
environment with Python 3.12+ and Graphviz installed. Omit `--render` to save
only DOT graphs and JSON without Graphviz. Use a new output directory.

```sh
python src/rez_pubgrub/benchmark_failures.py failure-results --render
```

`results.json` compares messages, failure classes, involved requirements,
CLI paths, node labels and labelled edges with pruning on and off. Use the
paired results to investigate differences. The single timings are diagnostic
samples, not a speed comparison.
