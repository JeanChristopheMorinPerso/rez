// SPDX-License-Identifier: Apache-2.0
// Copyright Contributors to the Rez Project

use pubgrub::{
    Dependencies, DependencyProvider, DerivationTree, External, PackageResolutionStatistics,
    PubGrubError, Ranges, Term, resolve,
};
use pyo3::prelude::*;
use std::{cell::RefCell, cmp::Reverse, collections::HashMap};

type Edge = (String, usize, Vec<(u32, u32)>);
type Solution = (Option<HashMap<String, u32>>, Option<Vec<ProofNode>>);
type Tree = DerivationTree<String, Ranges<u32>, String>;
type ProofTerm = (String, bool, Vec<(u32, u32)>);

// The root is node zero. References keep shared subproofs shared instead of
// recursively copying them into a potentially exponential Python tree.
#[pyclass(frozen, get_all)]
struct ProofNode {
    kind: &'static str,
    terms: Vec<ProofTerm>,
    causes: Option<(usize, usize)>,
}

fn first_id(lo: &std::ops::Bound<u32>) -> Option<u32> {
    use std::ops::Bound;
    match lo {
        Bound::Included(v) => Some(*v),
        Bound::Excluded(v) => v.checked_add(1),
        Bound::Unbounded => Some(0),
    }
}

fn term(name: &str, positive: bool, ranges: &Ranges<u32>) -> ProofTerm {
    use std::ops::Bound::*;
    // Intersections can leave open intervals between adjacent integer IDs.
    let spans = ranges
        .iter()
        .filter_map(|(lo, hi)| {
            let first = first_id(lo)?;
            let last = match hi {
                Included(v) => *v,
                Excluded(v) => v.checked_sub(1)?,
                Unbounded => u32::MAX,
            };
            (first <= last).then_some((first, last))
        })
        .collect();
    (name.to_owned(), positive, spans)
}

fn proof(tree: &Tree) -> Vec<ProofNode> {
    let mut pending = vec![tree];
    let mut ids = HashMap::new();
    let mut nodes = Vec::new();
    while let Some(&node) = pending.get(nodes.len()) {
        let mut causes = None;
        let (kind, terms) = match node {
            Tree::External(External::FromDependencyOf(p, versions, dep, allowed)) => (
                "dependency",
                vec![term(p, true, versions), term(dep, false, allowed)],
            ),
            Tree::External(External::NoVersions(p, versions)) => {
                ("unavailable", vec![term(p, true, versions)])
            }
            Tree::External(External::NotRoot(p, v)) => {
                ("root", vec![(p.clone(), false, vec![(*v, *v)])])
            }
            Tree::External(External::Custom(..)) => {
                unreachable!("provider only returns available dependencies")
            }
            Tree::Derived(derived) => {
                let [left, right] = [&derived.cause1, &derived.cause2].map(|child| {
                    *ids.entry(std::sync::Arc::as_ptr(child)).or_insert_with(|| {
                        pending.push(child.as_ref());
                        pending.len() - 1
                    })
                });
                causes = Some((left, right));
                (
                    "derived",
                    derived
                        .terms
                        .iter()
                        .map(|(name, t)| match t {
                            Term::Positive(vs) => term(name, true, vs),
                            Term::Negative(vs) => term(name, false, vs),
                        })
                        .collect(),
                )
            }
        };
        nodes.push(ProofNode {
            kind,
            terms,
            causes,
        });
    }
    nodes
}

struct Provider<'py> {
    catalogue: Bound<'py, PyAny>,
    order: RefCell<HashMap<String, usize>>,
}

impl DependencyProvider for Provider<'_> {
    type P = String;
    type V = u32;
    type VS = Ranges<u32>;
    type Priority = (bool, Reverse<usize>);
    type M = String;
    type Err = PyErr;

    fn prioritize(
        &self,
        name: &String,
        range: &Self::VS,
        _: &PackageResolutionStatistics,
    ) -> Self::Priority {
        // Delay optional absence decisions until positive dependencies propagate.
        (
            !range.contains(&0),
            Reverse(self.order.borrow().get(name).copied().unwrap_or_default()),
        )
    }

    fn choose_version(&self, _: &String, range: &Self::VS) -> PyResult<Option<u32>> {
        // All incoming dependency ranges are bounded by the physical catalogue.
        Ok(range.iter().find_map(|(lo, _)| {
            let id = first_id(lo)?;
            range.contains(&id).then_some(id)
        }))
    }

    fn get_dependencies(
        &self,
        name: &String,
        version: &u32,
    ) -> PyResult<Dependencies<String, Self::VS, String>> {
        let edges: Vec<Edge> = self
            .catalogue
            .call_method1("dependencies", (name, version))?
            .extract()?;
        let mut order = self.order.borrow_mut();
        Ok(Dependencies::Available(
            edges
                .into_iter()
                .map(|(target, rank, runs)| {
                    order.insert(target.clone(), rank);
                    use std::ops::Bound::Included;
                    let ranges = runs
                        .into_iter()
                        .map(|(start, end)| (Included(start), Included(end - 1)))
                        .collect();
                    (target, ranges)
                })
                .collect(),
        ))
    }
}

#[pyfunction]
fn solve(catalogue: Bound<'_, PyAny>) -> PyResult<Solution> {
    let provider = Provider {
        catalogue,
        order: RefCell::default(),
    };
    match resolve(&provider, "<request>".to_string(), 1u32) {
        Ok(pins) => Ok((Some(pins.into_iter().collect()), None)),
        Err(PubGrubError::NoSolution(tree)) => Ok((None, Some(proof(&tree)))),
        Err(
            PubGrubError::ErrorRetrievingDependencies { source, .. }
            | PubGrubError::ErrorChoosingVersion { source, .. },
        ) => Err(source),
        Err(PubGrubError::ErrorInShouldCancel(source)) => Err(source),
    }
}

#[pymodule]
fn _rez_pubgrub(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<ProofNode>()?;
    module.add_function(wrap_pyfunction!(solve, module)?)
}
