use std::path::Path;

use pet_kernel::event::Verdict;
use pet_kernel::ports::{VerificationOutcome, Verifier, VerifyContext, VerifyMode, VerifySpec};
use pet_kernel::Identity;
use serde_json::{json, Value};

use super::Criterion;

pub(super) fn spec(criterion: &Criterion, workspace: &Path) -> Result<VerifySpec, String> {
    let spec = &criterion.evidence;
    let root = workspace
        .canonicalize()
        .map_err(|error| error.to_string())?;
    let cwd = root
        .join(spec["cwd"].as_str().ok_or("invalid check cwd")?)
        .canonicalize()
        .map_err(|error| error.to_string())?;
    if !cwd.starts_with(&root) {
        return Err("check cwd is outside this workspace".into());
    }
    Ok(VerifySpec {
        mode: VerifyMode::Command,
        command: serde_json::from_value(spec["command"].clone())
            .map_err(|error| error.to_string())?,
        cwd,
        expect_exit_code: spec["expectedExit"]
            .as_i64()
            .ok_or("invalid expectedExit")? as i32,
        expect_file: None,
        expect_digest: None,
        artifacts: vec![],
    })
}

pub(super) async fn run(
    criterion: &Criterion,
    workspace: &Path,
    identity: &Identity,
    verification_id: String,
    cancel: pet_kernel::CancelToken,
) -> Result<VerificationOutcome, String> {
    let context = VerifyContext {
        turn_id: identity.turn_id.clone().ok_or("missing turn")?,
        verification_id,
        workspace_root: workspace.to_path_buf(),
        target: identity.clone(),
        spec: spec(criterion, workspace)?,
        cancel,
    };
    let spec = &criterion.evidence;
    let mut outcome = pet_loop::ProcessVerifier::with_timeout_ms(
        spec["timeoutMs"].as_u64().ok_or("invalid timeout")?,
    )
    .with_max_output_bytes(
        spec["maxOutputBytes"]
            .as_u64()
            .ok_or("invalid output bound")?,
    )
    .verify(context)
    .await?;
    if let Some(expected) = spec.get("expectedStdoutSha") {
        let output = outcome.result["evidence"]
            .as_array()
            .and_then(|items| items.iter().find(|item| item["kind"] == "command_output"));
        if outcome.verdict == Verdict::Verified
            && !output.is_some_and(|item| &item["digest"] == expected)
        {
            outcome.verdict = Verdict::Failed;
            outcome.result["verdict"] = json!(outcome.verdict);
            outcome.result["notes"] = json!("command output digest did not match the criterion");
            outcome.result_digest = pet_kernel::canonical::payload_digest(&outcome.result)
                .map_err(|error| error.to_string())?;
        }
    }
    Ok(outcome)
}

pub(super) fn evidence(outcome: &VerificationOutcome) -> Value {
    json!({"passed":outcome.verdict == Verdict::Verified,
           "result":outcome.result,"independence":"separate_process"})
}
