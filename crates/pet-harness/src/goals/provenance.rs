//! Which bytes may stand as the authorization behind a model-created goal.
//!
//! `goal.create` is the one tool that turns a sentence into a standing commitment that
//! outlives the turn, so its `basis` has to be a quote of **this turn's request** and of
//! nothing else. A turn carries several texts that all look quotable from inside the
//! model's window, and only one of them is the person's own words:
//!
//! * `contentRef` — the user layer as it went on the wire: the host's background
//!   (earlier conversation, including the model's own past replies) followed by the
//!   current request. A model can quote its own earlier answer out of it, which is
//!   exactly the forged authorization this module exists to refuse.
//! * `committedTextRef` — the host's flattened surface text (system + history + request).
//! * `userTextRef` — the request's own bytes. It is written at admission from the host's
//!   `originalUserText` declaration, and that declaration is itself only accepted on an
//!   ordinary UI user submission whose `structured.userText` is the same sentence
//!   (`crate::original_user_text`). Attachments and skill text are appended after it, so
//!   quoting a file's contents is not quoting the person either.
//!
//! So the anchor is `userTextRef` whenever the turn declared one, and `contentRef` only
//! for the transports whose content *is* the request — CLI and friends, which submit no
//! host layers at all. A UI turn without a declared original is refused rather than
//! falling back to its content: there is no shape of the flattened context that proves
//! which sentence the person typed, and guessing is how the old `contains` check let a
//! previous reply authorize a new goal.
//!
//! Historical records are unaffected: a goal written before this rule keeps its
//! `basisEventId`, and every read path (`goals::attestation`, the card, `goal.update`)
//! resolves the goal without needing a `userTextRef` on that event.

use pet_kernel::SourceKind;
use pet_store::Store;
use serde_json::Value;

/// The one shape of the declared original this build reads.
pub(crate) const USER_TEXT_VERSION: u64 = 1;

const NO_ANCHOR: &str = "basis requires this turn's original user text";
const NOT_VERBATIM: &str = "basis must quote this turn's user message verbatim";
const MISSING_CONTENT: &str = "basis user message content is missing";

/// Where a basis quote is allowed to come from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Anchor {
    /// The request's own bytes (`userTextRef`), written from `originalUserText`.
    Request,
    /// The submission's whole content (`contentRef`), used only where the content is the
    /// request itself.
    Content,
}

impl Anchor {
    fn field(self) -> &'static str {
        match self {
            Anchor::Request => "userTextRef",
            Anchor::Content => "contentRef",
        }
    }
}

/// Decides the anchor from the recorded user-intent event.
///
/// The event payload is the harness's own record of the submission, so `sourceKind` here
/// is the transport the turn actually ran under (the process default when the submitter
/// said nothing), not a value the model can reach.
fn anchor(payload: &Value) -> Result<Anchor, String> {
    let source = payload["sourceKind"].as_str().and_then(SourceKind::parse);
    let declares_original =
        payload.get("userTextRef").is_some() || payload.get("userTextVersion").is_some();
    match (source, declares_original) {
        (Some(SourceKind::Ui), true) => {
            if payload["userTextVersion"].as_u64() != Some(USER_TEXT_VERSION)
                || !payload["userTextRef"].is_object()
            {
                return Err(NO_ANCHOR.into());
            }
            Ok(Anchor::Request)
        }
        // A UI turn with no declared original has no anchor it could prove. Its content is
        // background plus request, and a background quote is not a person's instruction.
        (Some(SourceKind::Ui), false) => Err(NO_ANCHOR.into()),
        // These transports submit the request itself; there is no host background for the
        // quote to hide in. A declared original on them is a contradiction, not a hint:
        // `original_user_text` already refuses it at admission.
        (
            Some(SourceKind::Cli | SourceKind::Headless | SourceKind::Dsh | SourceKind::Island),
            false,
        ) => Ok(Anchor::Content),
        // Scheduler, integration, an unknown transport, or a declaration on a transport
        // that cannot have one: every one of them is a machine-authored or unprovable
        // turn, and a machine-authored sentence cannot authorize continuous work.
        _ => Err(NO_ANCHOR.into()),
    }
}

/// Refuses `basis` unless it is quoted from the anchor this turn may offer.
pub(crate) fn verify(store: &Store, payload: &Value, basis: &str) -> Result<(), String> {
    let anchor = anchor(payload)?;
    let digest = payload[anchor.field()]["digest"]
        .as_str()
        .ok_or(MISSING_CONTENT)?;
    let content = store.get_blob(digest).map_err(|error| error.to_string())?;
    let text = std::str::from_utf8(&content).map_err(|error| error.to_string())?;
    // A content anchor that carries host background is a turn whose content is not the
    // request. It is refused on the shape, not on the quote: the background may contain a
    // verbatim quote of a previous model reply, and `contains` cannot tell the two apart.
    if anchor == Anchor::Content
        && (text.starts_with(pet_context::HOST_BACKGROUND) || text.starts_with(HEAD_CONTEXT))
    {
        return Err(NOT_VERBATIM.into());
    }
    if !text.contains(basis) {
        return Err(NOT_VERBATIM.into());
    }
    Ok(())
}

/// The product's own flattened-context header (`harness_context.HEAD_CONTEXT`).
///
/// It is checked here as well as the kernel's [`pet_context::HOST_BACKGROUND`] because a
/// pre-H0 host submits its whole surface text, not the structured layers: the header is
/// what says "history and standing rules are inside this string".
const HEAD_CONTEXT: &str = "【助手上下文】";

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn event(source: &str, original: Option<&str>, version: Option<u64>) -> Value {
        let mut payload = json!({"sourceKind": source, "contentRef": {"digest": "content"}});
        if let Some(text) = original {
            payload["userTextRef"] = json!({"digest": text});
        }
        if let Some(version) = version {
            payload["userTextVersion"] = json!(version);
        }
        payload
    }

    #[test]
    fn a_ui_turn_with_a_versioned_original_anchors_on_the_request() {
        assert_eq!(
            anchor(&event("ui", Some("request"), Some(USER_TEXT_VERSION))),
            Ok(Anchor::Request)
        );
    }

    #[test]
    fn a_ui_turn_without_an_original_is_refused() {
        for payload in [
            event("ui", None, None),
            event("ui", None, Some(USER_TEXT_VERSION)),
            event("ui", Some("request"), None),
        ] {
            assert_eq!(anchor(&payload), Err(NO_ANCHOR.to_string()), "{payload}");
        }
    }

    #[test]
    fn an_unknown_original_version_is_refused() {
        assert_eq!(
            anchor(&event("ui", Some("request"), Some(2))),
            Err(NO_ANCHOR.to_string())
        );
    }

    #[test]
    fn a_request_only_transport_anchors_on_its_content() {
        for source in ["cli", "headless", "dsh", "island"] {
            assert_eq!(
                anchor(&event(source, None, None)),
                Ok(Anchor::Content),
                "{source}"
            );
        }
    }

    #[test]
    fn machine_authored_transports_are_refused() {
        for source in ["scheduler", "integration"] {
            assert_eq!(
                anchor(&event(source, None, None)),
                Err(NO_ANCHOR.to_string()),
                "{source}"
            );
        }
        // A declaration on a transport that cannot have one is a contradiction.
        assert_eq!(
            anchor(&event("cli", Some("request"), Some(USER_TEXT_VERSION))),
            Err(NO_ANCHOR.to_string())
        );
    }
}
