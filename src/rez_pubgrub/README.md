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

`rez.solver_pubgrub` uses Rez's loader, filters and orderers. Starting with the
requested families, it visits each mandatory family once and extracts the
dependencies shared by every candidate. Each such dependency allows the union
of its ranges. This gives PubGrub a breadth-first starting order similar to
Rez's scope order. Other families enter search on demand.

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
different order. Native failure reports use candidate IDs, not Rez's reduction
history. Cancellation is cooperative during discovery and dependency calls;
one native search is one Rez step, so `max_fails` cannot limit native backtracks.
