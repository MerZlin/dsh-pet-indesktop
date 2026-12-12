use super::{summary_message_text, BlobReader, SummaryDocument, SummarySections, SummarySource};
use pet_kernel::ports::{ChatMessage, Role};

// Only this writer version folds user history through the application-source projection.
// This distinguishes the writer policy, not an authentication claim about arbitrary store bytes.
pub(super) const PROJECTION_VERSION: u32 = 1;
pub(super) const WITHHELD: &str =
    "[stored compaction summary withheld: historical application provenance unavailable]";

#[derive(Default)]
pub(super) struct SummaryReadBack {
    pub text: String,
    pub scope_start: u64,
    pub folded_events: u64,
    pub folded_tokens: u64,
    pub summary_tokens: u64,
    pub tool_rounds_since_previous_cut: u64,
    pub sections: Option<SummarySections>,
    pub summary_source: SummarySource,
    pub summary_fallback: Option<String>,
}

pub(super) fn summary_from_blob(blobs: &dyn BlobReader, digest: &str) -> SummaryReadBack {
    let Some(bytes) = blobs.read_blob(digest) else {
        return SummaryReadBack {
            text: format!(
                "[the recorded summary could not be read back: {digest} is not reachable from \
                 this process; the folded records are still in the durable log]"
            ),
            ..Default::default()
        };
    };
    let document = serde_json::from_slice::<SummaryDocument>(&bytes).ok();
    let mut result = SummaryReadBack {
        text: WITHHELD.to_owned(),
        summary_tokens: super::one_message_tokens(&ChatMessage::new(
            Role::User,
            summary_message_text(WITHHELD),
        )),
        ..Default::default()
    };
    if let Some(document) = document {
        result.scope_start = document.scope.start_sequence;
        result.folded_events = document.tokens.folded_events;
        result.folded_tokens = document.tokens.folded_tokens;
        result.tool_rounds_since_previous_cut = document.tokens.tool_rounds_since_previous_cut;
        if document.kind == "context_compaction_summary"
            && document.schema_version == "g1-context-v1"
            && document.projection_version == PROJECTION_VERSION
        {
            result.text = document.text;
            result.summary_tokens = document.tokens.summary_tokens;
            result.sections = document.sections;
            result.summary_source = document.summary_source;
            result.summary_fallback = document.summary_fallback;
        }
    }
    result
}
