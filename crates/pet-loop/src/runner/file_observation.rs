//! One-shot recovery of the tool-layer read ledger from durable history.
//!
//! The ledger is process-local and belongs to `pet-tools`; the durable projection belongs to
//! `pet-store`. This module only joins them: once per `(session, branch)` per process, at the
//! first turn that branch runs, it projects `ToolCall`/`ToolResult` records into the ledger.
//! Later turns do no store I/O. Restart is a new process, so it recovers once too; fork and
//! rewind are new branch ids, and the store projection already follows their ancestors only
//! through the effective cut.

use std::collections::{BTreeMap, HashSet};
use std::path::Path;
use std::sync::{Mutex, OnceLock};

use pet_kernel::Identity;
use pet_store::Store;

#[derive(Default)]
struct RecoveryState {
    recovered: HashSet<String>,
    runs: BTreeMap<String, u64>,
}

fn state() -> &'static Mutex<RecoveryState> {
    static STATE: OnceLock<Mutex<RecoveryState>> = OnceLock::new();
    STATE.get_or_init(|| Mutex::new(RecoveryState::default()))
}

fn key(session_id: &str, branch_id: &str) -> String {
    format!("{session_id}|{branch_id}")
}

/// Recovers durable file observations for this branch the first time it is seen in this
/// process. Returns the number of observations installed, or `None` when the branch was
/// already recovered in this process (no scan happens).
pub(crate) fn recover_once(
    store: &Store,
    identity: &Identity,
    workspace_root: &Path,
) -> Result<Option<usize>, String> {
    let key = key(&identity.session_id, &identity.branch_id);
    {
        let mut state = state()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if !state.recovered.insert(key.clone()) {
            return Ok(None);
        }
    }
    let observations =
        match store.durable_file_observations(&identity.session_id, &identity.branch_id) {
            Ok(observations) => observations,
            Err(error) => {
                let mut state = state()
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                state.recovered.remove(&key);
                return Err(error.to_string());
            }
        };
    let restored: Vec<pet_tools::RecoveredFileObservation> = observations
        .into_iter()
        .map(|observation| pet_tools::RecoveredFileObservation {
            normalized_path: observation.normalized_path,
            revision: observation.revision,
            truncated: observation.truncated,
        })
        .collect();
    let count = restored.len();
    pet_tools::restore_file_observations(
        &identity.session_id,
        &identity.branch_id,
        workspace_root,
        &restored,
    );
    let mut state = state()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    *state.runs.entry(key).or_default() += 1;
    Ok(Some(count))
}

/// How many times this process actually scanned durable history for a branch. Test-only.
#[doc(hidden)]
pub fn file_observation_recovery_runs(session_id: &str, branch_id: &str) -> u64 {
    state()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .runs
        .get(&key(session_id, branch_id))
        .copied()
        .unwrap_or(0)
}

/// Forgets this branch's one-shot marker and counter. Test-only: simulates a process restart.
#[doc(hidden)]
pub fn forget_file_observation_recovery_for_tests(session_id: &str, branch_id: &str) {
    let key = key(session_id, branch_id);
    let mut state = state()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    state.recovered.remove(&key);
    state.runs.remove(&key);
}
