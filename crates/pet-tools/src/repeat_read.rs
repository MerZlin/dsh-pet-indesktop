use pet_kernel::ports::{
    PreparedCall, TargetObservation, ToolContext, ToolExecution, UNCHANGED_READ_KEY,
};
use serde_json::json;

use crate::read_ledger::{remember_text_read, TextReadRequest};
use crate::{LineRead, ReadLimits};

pub(crate) fn record(
    ctx: &ToolContext,
    prepared: &PreparedCall,
    observation: &TargetObservation,
    revision: String,
    read: &LineRead,
    limits: ReadLimits,
    truncated: bool,
) -> Option<ToolExecution> {
    let path = &observation.normalized;
    let count = remember_text_read(
        ctx,
        path,
        revision.clone(),
        truncated,
        TextReadRequest {
            arguments_digest: prepared.arguments_digest.clone(),
            limits,
        },
    );
    if count == 1 {
        return None;
    }
    let (size, lines) = (read.size, read.total);
    let summary = format!(
        "File unchanged since the last read: {revision}, {size} byte(s), {lines} line(s), read #{count}."
    );
    Some(ToolExecution {
        output: None,
        output_digest: None,
        side_effect_started: false,
        details: Some(json!({
            (UNCHANGED_READ_KEY): true,
            "path": path,
            "revision": revision,
            "totalBytes": size,
            "totalLines": lines,
            "readCount": count,
        })),
        ..ToolExecution::succeeded(summary, Vec::new())
    })
}
