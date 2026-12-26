//! Host-registered rubric judge (the process behind `goal-judges.json`).
//!
//! Two bounds here are mirrored by the product's `pet/assistant/goal_criteria.py`:
//! `timeout_ms <= 120_000` and `max_output_bytes <= 1_048_576`. If the judge timeout is
//! ever relaxed, both sides move together and the cross-language consistency test stays.
//! The 16 KiB rubric text bound (`rubric_text.rs::RUBRIC_TEXT_MAX_BYTES`) is a Windows
//! argv protocol boundary (a whole command line is capped at 32 767 characters), because
//! the rubric travels inside one command-line argument; it stays until the transport
//! itself changes.

use pet_kernel::{BoxFut, VerificationOutcome, Verifier, VerifyContext};
use serde::Deserialize;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct ProcessRubricJudge {
    command: Vec<String>,
    timeout_ms: u64,
    max_output_bytes: u64,
}

impl super::service::RubricJudge for ProcessRubricJudge {
    fn judge<'a>(
        &'a self,
        criterion: &'a super::Criterion,
        rubric: &'a [u8],
        mut context: VerifyContext,
    ) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        Box::pin(async move {
            let executable = self.command.first().ok_or("judge command is empty")?;
            if !std::path::Path::new(executable).is_absolute()
                || self.timeout_ms == 0
                || self.timeout_ms > 120_000
                || self.max_output_bytes == 0
                || self.max_output_bytes > 1_048_576
            {
                return Err(
                    "judge requires an absolute executable and bounded timeout/output".into(),
                );
            }
            context.spec.command = self.command.clone();
            context.spec.command.push(
                serde_json::to_string(&serde_json::json!({
                    "criterion":criterion,
                    "rubric":std::str::from_utf8(rubric).map_err(|error| error.to_string())?,
                    "identity":context.target.to_value(),
                    "workspace":pet_kernel::paths::display_path(&context.workspace_root),
                }))
                .map_err(|error| error.to_string())?,
            );
            pet_loop::ProcessVerifier::with_timeout_ms(self.timeout_ms)
                .with_max_output_bytes(self.max_output_bytes)
                .verify(context)
                .await
        })
    }
}
