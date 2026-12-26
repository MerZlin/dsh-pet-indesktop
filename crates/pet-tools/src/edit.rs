//! `fs.edit`: read-or-write-then-edit with a unique match and a revision check.
//!
//! Design follows dim's
//! `crates/dim-agent-capabilities/src/workspace_tools/files/edit.rs` (MIT,
//! Copyright the dim contributors; upstream checkout at
//! `D:/dsh-pet-4.5/research/upstream/dim`): the replacement is derived
//! from the bytes this session actually read or wrote, the old text must match
//! exactly once, and the file's revision is re-checked before the write so an edit
//! computed against stale content is refused instead of applied. It is not a
//! port: pet-harness has no per-file lock manager, so the same guarantees are
//! carried by the read ledger in [`crate::read_ledger`] plus the tool's own
//! exec-point recheck.

use std::path::Path;

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{EffectClass, ErrorClass, Outcome, RiskLevel, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, MismatchClass, PreparedCall, RecheckOutcome, Tool, ToolContext,
    ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::verify_on_write::{self, SyntaxVerdict};

use crate::read_ledger;
use crate::{
    absolute_argument, build_prepared, ensure_inside_workspace, observe_file, operation_id,
    short_digest, write_atomically_checked, ConditionalWriteError,
};

pub const FS_EDIT_VERSION: &str = "1";

/// Lines of context shown on each side of a change in the returned diff.
const DIFF_CONTEXT: usize = 1;
/// Lines of the removed/added block shown before the summary elides the rest.
const DIFF_MAX_LINES: usize = 5;

pub struct FsEdit;

impl Tool for FsEdit {
    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, ToolError> {
        prepared
            .observation
            .clone()
            .map(|target| vec![target])
            .ok_or_else(|| ToolError::invalid_input("no edit target observed"))
    }

    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "fs.edit".to_string(),
            implementation_version: FS_EDIT_VERSION.to_string(),
            effect_class: EffectClass::Write,
            risk_level: RiskLevel::Medium,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 10_000,
            max_output_bytes: 4 * 1024,
            approval_requirement: ApprovalRequirement::OnMutation,
            description: "Replace one exact piece of text in a file this session read with \
                          fs.read or wrote with fs.write. Old text must match exactly once and \
                          file must still match last read/write; outside change makes edit \
                          fail — re-check current content."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["path", "oldText", "newText"],
                "properties": {
                    "path": {"type": "string", "description": crate::PATH_PARAM_DESCRIPTION},
                    "oldText": {
                        "type": "string",
                        "description": "Exact text to replace. Must occur exactly once."
                    },
                    "newText": {"type": "string", "description": "Replacement text."}
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let path = absolute_argument(arguments, "path", ctx)?;
        ensure_inside_workspace(&path, ctx)?;
        let old_text = arguments
            .get("oldText")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ToolError::invalid_input("oldText must be a string"))?;
        let new_text = arguments
            .get("newText")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ToolError::invalid_input("newText must be a string"))?;
        if old_text.is_empty() {
            return Err(ToolError::invalid_input(
                "oldText must not be empty; an empty old text would insert at every position",
            ));
        }
        if old_text == new_text {
            return Err(ToolError::invalid_input(
                "oldText and newText are identical; this edit would change nothing",
            ));
        }
        let observation = observe_file(&path);
        if observation.version_state != VersionState::Present {
            return Err(ToolError::invalid_input(format!(
                "{} does not exist or is not readable; fs.edit only edits existing files (use \
                 fs.write to create one)",
                observation.normalized
            )));
        }
        // The read gate runs before authorization, so the model gets the
        // correction without an approval prompt for an edit that would be
        // refused anyway. The authoritative check repeats in `execute`.
        if read_ledger::lookup(ctx, &observation.normalized).is_none() {
            return Err(ToolError::invalid_input(format!(
                "fs.edit needs a prior fs.read or a successful fs.write of {} in this session: \
                 read the file or use the content this session wrote, then derive oldText from \
                 what it actually contains",
                observation.normalized
            )));
        }
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(observation) = &prepared.observation else {
            return Ok(RecheckOutcome::mismatch(MismatchClass::PathReplaced));
        };
        let now = observe_file(&observation.normalized);
        if now.version_state != VersionState::Present {
            return Ok(RecheckOutcome::mismatch(MismatchClass::TargetRemoved));
        }
        Ok(RecheckOutcome {
            matched: now.version == observation.version,
            mismatch_class: if now.version == observation.version {
                None
            } else {
                Some(MismatchClass::ContentChanged)
            },
            observed_version: now.version,
        })
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let Some(observation) = &prepared.observation else {
                return ToolExecution::not_started(ErrorClass::InvalidInput, "no target observed");
            };
            let old_text = prepared
                .arguments
                .get("oldText")
                .and_then(|value| value.as_str())
                .unwrap_or_default();
            let new_text = prepared
                .arguments
                .get("newText")
                .and_then(|value| value.as_str())
                .unwrap_or_default();
            let Some(record) = read_ledger::lookup(&ctx, &observation.normalized) else {
                return ToolExecution::not_started(
                    ErrorClass::InvalidInput,
                    "the file is no longer in this session's read or write record; read it again \
                     before editing",
                );
            };
            let bytes = match std::fs::read(&observation.normalized) {
                Ok(bytes) => bytes,
                Err(error) => {
                    return ToolExecution::not_started(
                        if error.kind() == std::io::ErrorKind::NotFound {
                            ErrorClass::NotFound
                        } else {
                            ErrorClass::ExternalError
                        },
                        format!("edit failed: {error}"),
                    )
                }
            };
            // Staleness is measured against the revision this session recorded
            // (from its read or its own write), not against the moment before
            // the write: a change made between the two makes the edit's premise
            // false, and the other writer's bytes must survive.
            let current = sha256_digest(&bytes);
            if current != record.revision {
                return ToolExecution {
                    outcome: Outcome::Failed,
                    summary: format!(
                        "{} changed since this session last read or wrote it ({} -> {}); nothing \
                         was written. Re-check the current content, read it again, and derive \
                         oldText from the new content.",
                        observation.normalized,
                        short_digest(&record.revision),
                        short_digest(&current)
                    ),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(ErrorClass::InvalidInput),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: false,
                    details: None,
                };
            }
            let Ok(content) = String::from_utf8(bytes) else {
                return ToolExecution {
                    outcome: Outcome::Failed,
                    summary: format!(
                        "{} is not UTF-8 text; fs.edit edits text files only",
                        observation.normalized
                    ),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(ErrorClass::InvalidInput),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: false,
                    details: None,
                };
            };
            let occurrences = content.matches(old_text).count();
            if occurrences != 1 {
                return ToolExecution {
                    outcome: Outcome::Failed,
                    summary: format!(
                        "oldText matches {occurrences} time(s) in {}; an edit needs exactly one \
                         match. Nothing was written.{}",
                        observation.normalized,
                        if occurrences == 0 {
                            " Check the exact spelling, spacing and line endings of the file you read."
                        } else {
                            " Include more surrounding text so the match is unique."
                        }
                    ),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(ErrorClass::InvalidInput),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: false,
                    details: None,
                };
            }
            let index = content.find(old_text).unwrap_or(0);
            let match_line = content[..index].matches('\n').count() + 1;
            let lines_before = content.lines().count();
            let mut updated = String::with_capacity(content.len() + new_text.len());
            updated.push_str(&content[..index]);
            updated.push_str(new_text);
            updated.push_str(&content[index + old_text.len()..]);
            let lines_after = updated.lines().count();
            let diff = diff_summary(&content, old_text, new_text, match_line);
            if let Err(error) = write_atomically_checked(
                Path::new(&observation.normalized),
                updated.as_bytes(),
                &record.revision,
            ) {
                let (summary, class) = match error {
                    ConditionalWriteError::Conflict { actual, .. } => {
                        let actual = actual
                            .as_deref()
                            .map(short_digest)
                            .unwrap_or_else(|| "absent".to_string());
                        (
                            format!(
                                "{} changed before the edit could be published ({} -> {}); the \
                                 newer version was preserved and nothing was written. Re-check \
                                 the current content, read it again, and derive oldText from the \
                                 new content.",
                                observation.normalized,
                                short_digest(&record.revision),
                                actual
                            ),
                            ErrorClass::InvalidInput,
                        )
                    }
                    ConditionalWriteError::Io(error) => {
                        (format!("write failed: {error}"), ErrorClass::ExternalError)
                    }
                };
                return ToolExecution {
                    outcome: Outcome::Failed,
                    summary,
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(class),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: false,
                    details: None,
                };
            }
            // Read back: a summary that claims a write nobody verified is the
            // cheapest lie a tool can tell.
            match std::fs::read(&observation.normalized) {
                Ok(written) if written == updated.as_bytes() => {}
                Ok(_) => {
                    return ToolExecution {
                        outcome: Outcome::OutcomeUnknown,
                        summary: format!(
                            "{} was written but reads back different; the file may be under \
                             another writer",
                            observation.normalized
                        ),
                        output: None,
                        output_digest: None,
                        exit_code: None,
                        error_class: Some(ErrorClass::ExternalError),
                        truncated: false,
                        execution_quiescent: true,
                        side_effect_started: true,
                        details: None,
                    }
                }
                Err(error) => {
                    return ToolExecution {
                        outcome: Outcome::OutcomeUnknown,
                        summary: format!(
                            "{} was written but cannot be read back: {error}",
                            observation.normalized
                        ),
                        output: None,
                        output_digest: None,
                        exit_code: None,
                        error_class: Some(ErrorClass::ExternalError),
                        truncated: false,
                        execution_quiescent: true,
                        side_effect_started: true,
                        details: None,
                    }
                }
            }
            read_ledger::rebind(&ctx, &observation.normalized, updated.as_bytes());
            // Verify-on-Write (guide §4.2), the shape this tool needs: its answer is a JSON
            // report, so the check goes **inside** the report where a reader expects it —
            // appending lines after the JSON would make the answer unparseable. The report
            // is serialized after the verdict is in, so `output_digest` describes exactly
            // the bytes the model was handed.
            let check = verify_on_write::check(
                Path::new(&observation.normalized),
                updated.as_bytes(),
                &ctx.workspace_root,
                &cancel,
            );
            let report = json!({
                "path": observation.normalized,
                "matchLine": match_line,
                "matchedBytes": old_text.len(),
                "linesBefore": lines_before,
                "linesAfter": lines_after,
                "revisionBefore": record.revision,
                "revisionAfter": sha256_digest(updated.as_bytes()),
                "diff": diff,
                "syntax": check.to_json(),
            });
            let output = serde_json::to_vec(&report).unwrap_or_default();
            let mut summary = format!(
                "replaced one match at line {match_line} of {} ({lines_before} -> {lines_after} lines)",
                observation.normalized
            );
            if record.truncated {
                summary.push_str(
                    "; the earlier read returned only a prefix, so check the part you did not see",
                );
            }
            if let SyntaxVerdict::Rejected(issues) = &check.verdict {
                summary.push_str(&format!(
                    "; the file it left behind does not parse ({} problem(s), first at line {})",
                    issues.len(),
                    issues.first().map(|issue| issue.line).unwrap_or(1)
                ));
            }
            let mut execution = ToolExecution::succeeded(summary, output);
            execution.side_effect_started = true;
            execution.details = Some(json!({(pet_kernel::ports::REWIND_COMMITS_KEY): [
                pet_kernel::ports::RewindCommit { path: observation.normalized.clone(), digest: Some(sha256_digest(updated.as_bytes())) }
            ]}));
            verify_on_write::record(&mut execution, &check);
            execution
        })
    }
}

/// A hunk that says *where* and *what*, not a full unified diff: the model
/// already knows what it asked for, and a large file's diff would blow past the
/// output budget.
fn diff_summary(content: &str, old_text: &str, new_text: &str, match_line: usize) -> String {
    let lines: Vec<&str> = content.lines().collect();
    let start = match_line.saturating_sub(1).min(lines.len());
    let mut out = format!("@@ line {match_line} @@");
    for line in lines[start.saturating_sub(DIFF_CONTEXT)..start].iter() {
        out.push_str(&format!("\n  {line}"));
    }
    let removed: Vec<&str> = old_text.split('\n').collect();
    for line in removed.iter().take(DIFF_MAX_LINES) {
        out.push_str(&format!("\n- {line}"));
    }
    if removed.len() > DIFF_MAX_LINES {
        out.push_str("\n- …");
    }
    let added: Vec<&str> = new_text.split('\n').collect();
    for line in added.iter().take(DIFF_MAX_LINES) {
        out.push_str(&format!("\n+ {line}"));
    }
    if added.len() > DIFF_MAX_LINES {
        out.push_str("\n+ …");
    }
    let end = match_line + old_text.matches('\n').count();
    for line in lines.iter().skip(end).take(DIFF_CONTEXT) {
        out.push_str(&format!("\n  {line}"));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::{context, normalized, temp_dir, write_file};
    use crate::FsRead;
    use pet_kernel::ports::Tool;

    fn read_through_fs_read(ctx: &ToolContext, path: &Path) {
        let tool = FsRead::default();
        let args = json!({"path": normalized(path)});
        let prepared = tool.prepare(&args, ctx).expect("prepare read");
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime")
            .block_on(tool.execute(&prepared, ctx.clone(), CancelToken::new()));
    }

    fn run_edit(args: Value, ctx: &ToolContext) -> Result<ToolExecution, ToolError> {
        let tool = FsEdit;
        let prepared = tool.prepare(&args, ctx)?;
        Ok(tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime")
            .block_on(tool.execute(&prepared, ctx.clone(), CancelToken::new())))
    }

    fn output_json(execution: &ToolExecution) -> Value {
        serde_json::from_slice(execution.output.as_deref().unwrap_or(b"{}"))
            .unwrap_or_else(|_| json!({}))
    }

    #[test]
    fn edit_replaces_a_unique_match_and_reports_the_delta() {
        let dir = temp_dir("edit-unique");
        let file = dir.join("note.txt");
        write_file(&file, "line one\nline two\nline three\n");
        let ctx = context(&dir, "operation:edit");
        read_through_fs_read(&ctx, &file);
        let execution = run_edit(
            json!({
                "path": normalized(&file),
                "oldText": "line two",
                "newText": "line 2"
            }),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert_eq!(
            std::fs::read_to_string(&file).expect("file"),
            "line one\nline 2\nline three\n"
        );
        let report = output_json(&execution);
        assert_eq!(report["matchLine"], 2);
        assert_eq!(report["linesBefore"], 3);
        assert_eq!(report["linesAfter"], 3);
        let diff = report["diff"].as_str().expect("diff");
        assert!(diff.contains("- line two"), "diff {diff:?}");
        assert!(diff.contains("+ line 2"), "diff {diff:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn absolute_write_relative_read_allows_edit_with_path_spelling_changes() {
        let dir = temp_dir("edit-path-identity");
        let file = dir.join("note.txt");
        write_file(&file, "before\n");
        let ctx = context(&dir, "operation:path-identity");
        let write = crate::FsWrite;
        let prepared = write
            .prepare(
                &json!({"path": normalized(&file), "content": "before\n"}),
                &ctx,
            )
            .expect("prepare absolute write");
        let result = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(write.execute(&prepared, ctx.clone(), CancelToken::new()));
        assert_eq!(result.outcome, Outcome::Succeeded, "{}", result.summary);
        let read = FsRead::default();
        let read_prepared = read
            .prepare(&json!({"path": "sub/../note.txt"}), &ctx)
            .expect("prepare relative read");
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(read.execute(&read_prepared, ctx.clone(), CancelToken::new()));
        let execution = run_edit(
            json!({"path": normalized(&file), "oldText": "before", "newText": "after"}),
            &ctx,
        )
        .expect("absolute edit after relative read");
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "after\n");
        assert!(FsEdit
            .prepare(
                &json!({"path": "../outside.txt", "oldText": "a", "newText": "b"}),
                &ctx
            )
            .is_err());
        assert!(FsEdit.prepare(&json!({"path": format!("{}/../outside.txt", normalized(&dir)), "oldText": "a", "newText": "b"}), &ctx).is_err());
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn fs_edit_rejects_a_read_symlink_that_resolves_outside_workspace() {
        let dir = temp_dir("edit-symlink-fence");
        let outside = temp_dir("edit-symlink-outside");
        let outside_file = outside.join("note.txt");
        write_file(&outside_file, "secret\n");
        assert!(
            crate::test_support::link_dir(&outside, &dir.join("external")),
            "external directory link fixture must be created"
        );
        let linked_file = dir.join("external/note.txt");
        let mut read_ctx = context(&dir, "operation:edit-symlink");
        read_ctx.outside_workspace = true;
        read_through_fs_read(&read_ctx, &linked_file);
        let ctx = context(&dir, "operation:edit-symlink");
        let error = FsEdit.prepare(&json!({"path": "external/note.txt", "oldText": "secret", "newText": "overwritten"}), &ctx)
            .expect_err("read through an external symlink must not grant an in-workspace edit");
        assert!(
            error.message.contains("outside the workspace"),
            "got {:?}",
            error.message
        );
        assert_eq!(std::fs::read_to_string(&outside_file).unwrap(), "secret\n");
        let _ = std::fs::remove_dir_all(dir);
        let _ = std::fs::remove_dir_all(outside);
    }

    #[test]
    fn edit_refuses_a_file_this_session_never_read() {
        let dir = temp_dir("edit-unread");
        let file = dir.join("note.txt");
        write_file(&file, "line one\nline two\n");
        let ctx = context(&dir, "operation:edit");
        let error = FsEdit
            .prepare(
                &json!({
                    "path": normalized(&file),
                    "oldText": "line two",
                    "newText": "x"
                }),
                &ctx,
            )
            .expect_err("an unread file must be refused");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(error.message.contains("fs.read"), "got {:?}", error.message);
        assert_eq!(
            std::fs::read_to_string(&file).expect("file"),
            "line one\nline two\n",
            "a refused edit must not touch the file"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn edit_refuses_a_match_that_is_not_unique_and_says_how_many_there_are() {
        let dir = temp_dir("edit-ambiguous");
        let file = dir.join("note.txt");
        write_file(&file, "target\ntarget\n");
        let ctx = context(&dir, "operation:edit");
        read_through_fs_read(&ctx, &file);
        let execution = run_edit(
            json!({
                "path": normalized(&file),
                "oldText": "target",
                "newText": "x"
            }),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains('2'),
            "the count must be reported: {:?}",
            execution.summary
        );
        assert_eq!(
            std::fs::read_to_string(&file).expect("file"),
            "target\ntarget\n"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn edit_refuses_a_match_that_is_not_there() {
        let dir = temp_dir("edit-missing");
        let file = dir.join("note.txt");
        write_file(&file, "line one\n");
        let ctx = context(&dir, "operation:edit");
        read_through_fs_read(&ctx, &file);
        let execution = run_edit(
            json!({
                "path": normalized(&file),
                "oldText": "not present",
                "newText": "x"
            }),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains('0'),
            "got {:?}",
            execution.summary
        );
        assert_eq!(std::fs::read_to_string(&file).expect("file"), "line one\n");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn edit_refuses_a_file_that_changed_after_it_was_read() {
        let dir = temp_dir("edit-stale");
        let file = dir.join("note.txt");
        write_file(&file, "line one\nline two\n");
        let ctx = context(&dir, "operation:edit");
        read_through_fs_read(&ctx, &file);
        // Somebody else writes in between; the edit computed from the old read
        // must not silently clobber that.
        write_file(&file, "line one\nline two\nadded by someone else\n");
        let execution = run_edit(
            json!({
                "path": normalized(&file),
                "oldText": "line two",
                "newText": "line 2"
            }),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert!(
            execution.summary.contains("changed") || execution.summary.contains("revision"),
            "got {:?}",
            execution.summary
        );
        assert_eq!(
            std::fs::read_to_string(&file).expect("file"),
            "line one\nline two\nadded by someone else\n",
            "the other writer's content must survive"
        );
        assert!(!execution.side_effect_started);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn edit_refuses_a_file_that_is_not_text() {
        let dir = temp_dir("edit-binary");
        let file = dir.join("blob.bin");
        std::fs::write(&file, [0xff_u8, 0xfe, 0x00]).expect("binary");
        let ctx = context(&dir, "operation:edit");
        read_through_fs_read(&ctx, &file);
        let execution = run_edit(
            json!({
                "path": normalized(&file),
                "oldText": "x",
                "newText": "y"
            }),
            &ctx,
        )
        .expect("prepare");
        assert_eq!(execution.outcome, Outcome::Failed);
        assert_eq!(execution.error_class, Some(ErrorClass::InvalidInput));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn edit_is_registered_as_a_write_tool_that_needs_an_approval() {
        let descriptor = FsEdit.descriptor();
        assert_eq!(descriptor.name, "fs.edit");
        assert_eq!(descriptor.effect_class, EffectClass::Write);
        assert!(descriptor.effect_class.is_mutating());
        assert!(!descriptor.read_only);
        assert!(!descriptor.concurrent_safe);
        assert_eq!(
            descriptor.approval_requirement,
            ApprovalRequirement::OnMutation
        );
        assert_eq!(descriptor.risk_level, RiskLevel::Medium);
    }

    #[test]
    fn a_second_edit_needs_no_second_read() {
        let dir = temp_dir("edit-twice");
        let file = dir.join("note.txt");
        write_file(&file, "alpha beta gamma\n");
        let ctx = context(&dir, "operation:edit");
        read_through_fs_read(&ctx, &file);
        for (old, new) in [("alpha", "ALPHA"), ("gamma", "GAMMA")] {
            let execution = run_edit(
                json!({
                    "path": normalized(&file),
                    "oldText": old,
                    "newText": new
                }),
                &ctx,
            )
            .expect("prepare");
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "{}",
                execution.summary
            );
        }
        assert_eq!(
            std::fs::read_to_string(&file).expect("file"),
            "ALPHA beta GAMMA\n"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn edit_refuses_a_file_that_does_not_exist() {
        let dir = temp_dir("edit-absent");
        let ctx = context(&dir, "operation:edit");
        let error = FsEdit
            .prepare(
                &json!({
                    "path": normalized(&dir.join("missing.txt")),
                    "oldText": "x",
                    "newText": "y"
                }),
                &ctx,
            )
            .expect_err("fs.edit does not create files");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn edit_refuses_an_empty_or_unchanged_replacement() {
        let dir = temp_dir("edit-noop");
        let file = dir.join("note.txt");
        write_file(&file, "text\n");
        let ctx = context(&dir, "operation:edit");
        read_through_fs_read(&ctx, &file);
        for (old, new) in [("", "x"), ("text", "text")] {
            let error = FsEdit
                .prepare(
                    &json!({
                        "path": normalized(&file),
                        "oldText": old,
                        "newText": new
                    }),
                    &ctx,
                )
                .expect_err("a no-op edit is a mistake in the call");
            assert_eq!(error.class, ErrorClass::InvalidInput);
        }
        let _ = std::fs::remove_dir_all(&dir);
    }
}
