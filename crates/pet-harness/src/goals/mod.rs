pub mod acceptance;
mod attestation;
mod check;
pub(crate) mod conversation;
pub mod evaluator;
pub mod fold;
pub(crate) mod model_tools;
mod process_judge;
pub(crate) mod provenance;
pub(crate) mod recovery;
pub(crate) mod review;
mod rpc;
mod rubric_text;
pub(crate) mod runner;
pub mod service;

pub use acceptance::{
    AcceptanceSpec, Criterion, CriterionKind, Evidence, GoalJudge, Independence, ProofSource,
};
pub use fold::{
    GoalBudget, GoalDecision, GoalRecord, GoalStatus, ReviewFact, SpentBudget, TurnObservation,
};
pub use rpc::HarnessGoalPort;
pub use rubric_text::{RubricTextRefusal, RUBRIC_TEXT_MAX_BYTES};
// F3B C2: the goal's "new facts" digest includes this conversation's child results, and a
// test has to be able to compute the same number the runner writes.
pub use runner::goal_facts_digest;
pub use service::GoalService;
