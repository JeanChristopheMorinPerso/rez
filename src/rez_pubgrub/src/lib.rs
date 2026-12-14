// SPDX-License-Identifier: Apache-2.0
use pubgrub::{
    DefaultStringReporter, Dependencies, DependencyProvider, PackageResolutionStatistics,
    PubGrubError, Ranges, Reporter, resolve,
};
use pyo3::prelude::*;
use std::{cell::RefCell, cmp::Reverse, collections::HashMap};

type Edge = (String, usize, Vec<(u32, u32)>);
type Solution = (Option<HashMap<String, u32>>, Option<String>);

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
        use std::ops::Bound::*;
        Ok(range.iter().find_map(|(lo, _)| {
            let id = match lo {
                Included(v) => *v,
                Excluded(v) => v.checked_add(1)?,
                Unbounded => 0,
            };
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
        Err(PubGrubError::NoSolution(tree)) => {
            Ok((None, Some(DefaultStringReporter::report(&tree))))
        }
        Err(
            PubGrubError::ErrorRetrievingDependencies { source, .. }
            | PubGrubError::ErrorChoosingVersion { source, .. },
        ) => Err(source),
        Err(PubGrubError::ErrorInShouldCancel(source)) => Err(source),
    }
}

#[pymodule]
fn _rez_pubgrub(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(solve, module)?)
}
