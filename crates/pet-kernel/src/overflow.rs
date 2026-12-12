//! Telling a context-length rejection apart from every other `400`.
//!
//! The one thing this module must never do is widen "retryable": a `400` is a verdict on
//! the request, and repeating the same bytes asks the same question again. The single
//! exception is a request the endpoint refused **because it did not fit** — that one has a
//! remedy the caller controls (make the prompt smaller), so it is classified as its own
//! fact and handed to a bounded recovery instead of the retry policy.
//!
//! Upstream reference, ported:
//!
//! * `zcode` `apps/zcode-cli/packages/core/src/runtime/helpers/model-errors.ts:252-260`
//!   — the marker set (`model_context_window_exceeded`, `context_length_exceeded`,
//!   `context_window_exceeded`, `prompt_too_long`, `context_exceeded`);
//! * the same file `:354-364` — the message predicates, for endpoints that carry no code
//!   at all: "context … exceed", "context … too long", "prompt … too long";
//! * the same file `:262-269` — a **separate** marker set for media that is too large,
//!   which is *not* the same remedy: dropping images is not compacting history.
//!
//! What is deliberately not borrowed: zcode walks a `cause` chain six deep and reads its
//! own `CoreError` types. Our provider hands the endpoint's status and body over as one
//! already-redacted string (`pet_providers::provider_failure_message`), so the
//! classification reads the *real* shape the endpoint sent — the code field, then the
//! message — and does not invent a second error taxonomy to walk.

use crate::ports::{ProviderError, ProviderErrorClass};

/// What a provider failure says about the prompt's size.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OverflowVerdict {
    /// The endpoint rejected the request because the prompt does not fit its window,
    /// whatever it declared. Shrinking the prompt is a remedy the caller owns.
    ContextWindow,
    /// The request was too large because of *media* (an image, a document). Compacting
    /// history does not fix this, and dropping the prompt's text would lose the task.
    MediaTooLarge,
    /// Not about size at all: the ordinary verdict this harness does not retry.
    NotOverflow,
}

/// The `code`/`type` values endpoints use for "the prompt does not fit".
const CONTEXT_MARKERS: &[&str] = &[
    "context_length_exceeded",
    "context_window_exceeded",
    "model_context_window_exceeded",
    "context_exceeded",
    "prompt_too_long",
    "input_too_long",
    "string_above_max_length",
    "request_too_large",
    "input_length_exceeded",
    "max_tokens_exceeded",
];

/// The markers that mean "this *media* is too large", not "this prompt is too long".
const MEDIA_MARKERS: &[&str] = &[
    "media_too_large",
    "media_payload_too_large",
    "image_too_large",
    "image_too_big",
    "document_too_large",
    "file_too_large",
];

/// Reads one failed request and says whether its size is what was wrong.
///
/// The class gate comes first and is not negotiable: 401/403/429/5xx/transport are
/// somebody else's problem, and `Protocol` is our own bug. Only a request the endpoint
/// *rejected* can be rejected for size.
pub fn classify(error: &ProviderError) -> OverflowVerdict {
    if !matches!(error.class, ProviderErrorClass::RequestRejected) {
        return OverflowVerdict::NotOverflow;
    }
    let text = error.message.to_ascii_lowercase();
    // Media first: a payload that is too large because of an image also reads as
    // "too large", and compacting the history would answer the wrong question.
    if MEDIA_MARKERS.iter().any(|marker| text.contains(marker)) {
        return OverflowVerdict::MediaTooLarge;
    }
    if CONTEXT_MARKERS.iter().any(|marker| text.contains(marker)) {
        return OverflowVerdict::ContextWindow;
    }
    if message_says_context_exceeded(&text) {
        return OverflowVerdict::ContextWindow;
    }
    OverflowVerdict::NotOverflow
}

/// The message half, for endpoints that answer with a prose sentence and no code.
///
/// Ported from zcode's `isModelContextExceededMessage`, plus the phrasing OpenAI-compatible
/// endpoints actually use ("This model's maximum context length is N tokens"). Only
/// combinations that cannot be about anything else are accepted: a bare "context" or a bare
/// "too long" is not a verdict.
fn message_says_context_exceeded(text: &str) -> bool {
    let has = |needle: &str| text.contains(needle);
    let context = has("context") || has("prompt") || has("messages");
    if !context {
        return false;
    }
    has("exceed")
        || has("too long")
        || has("too large")
        || has("maximum context length")
        || has("context length is")
        || has("reduce the length")
        || has("maximum length")
}

/// True only for the one shape a bounded shrink can answer.
pub fn is_context_overflow(error: &ProviderError) -> bool {
    classify(error) == OverflowVerdict::ContextWindow
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ports::ProviderError;

    fn rejected(message: &str) -> ProviderError {
        ProviderError::new(ProviderErrorClass::RequestRejected, message)
    }

    #[test]
    fn the_real_context_length_shapes_are_recognised() {
        // The shapes that reach this harness from OpenAI-compatible endpoints: a code, a
        // prose sentence, and a bare message without a code field.
        let cases = [
            "provider returned HTTP 400: {\"error\":{\"message\":\"This model's maximum context length is 12000 tokens. However, your messages resulted in 18421 tokens. Please reduce the length of the messages.\",\"type\":\"invalid_request_error\",\"code\": \"context_length_exceeded\"}}",
            "provider returned HTTP 400: {\"error\":{\"code\":\"context_window_exceeded\"}}",
            "provider returned HTTP 400: {\"error\":{\"code\":\"prompt_too_long\"}}",
            "provider returned HTTP 400: the prompt is too long for this model",
            "provider returned HTTP 413: request_too_large",
        ];
        for message in cases {
            assert_eq!(
                classify(&rejected(message)),
                OverflowVerdict::ContextWindow,
                "{message}"
            );
        }
    }

    #[test]
    fn media_that_is_too_large_is_a_different_remedy() {
        // Dropping images is not compacting history; classifying this as an overflow would
        // send the loop folding conversation that has nothing to do with the size.
        for message in [
            "provider returned HTTP 400: {\"error\":{\"code\":\"image_too_large\"}}",
            "provider returned HTTP 400: media_too_large",
        ] {
            assert_eq!(
                classify(&rejected(message)),
                OverflowVerdict::MediaTooLarge,
                "{message}"
            );
        }
    }

    #[test]
    fn only_a_rejected_request_can_be_a_size_problem() {
        // The class gate: a 5xx, a transport failure, an auth error and our own bug are not
        // "the prompt did not fit", whatever their text says.
        for class in [
            ProviderErrorClass::ServerError,
            ProviderErrorClass::Transport,
            ProviderErrorClass::Auth,
            ProviderErrorClass::RateLimited,
            ProviderErrorClass::Protocol,
            ProviderErrorClass::MalformedToolCall,
            ProviderErrorClass::Internal,
            ProviderErrorClass::Cancelled,
        ] {
            let error = ProviderError::new(class, "context_length_exceeded");
            assert_eq!(classify(&error), OverflowVerdict::NotOverflow, "{class:?}");
            assert!(!is_context_overflow(&error), "{class:?}");
        }
    }

    #[test]
    fn an_ordinary_rejection_is_not_an_overflow() {
        for message in [
            "provider returned HTTP 400: {\"error\":{\"code\":\"unsupported_parameter\", \"message\":\"Unsupported parameter: logprobs\"}}",
            "provider returned HTTP 400: context is required",
            "provider returned HTTP 400: the tool schema is invalid",
            "provider returned HTTP 404: no such model",
        ] {
            assert_eq!(
                classify(&rejected(message)),
                OverflowVerdict::NotOverflow,
                "{message}"
            );
        }
    }
}
