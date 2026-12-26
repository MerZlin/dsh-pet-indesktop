//! A rubric a person writes has to be stored before it can be pinned.
//!
//! W61 gave `rubric` criteria a product entry, but the entry asked for `rubricRef` — the
//! digest of bytes that had to exist in the store already — and `ipc/1` offers only
//! `blob.read`. So "set up a scoring rule from nothing" had no path: the page could only
//! take a digest from somewhere else. This module is that path, and it is deliberately
//! **not** a general blob write port: the only bytes a client may hand the store are the
//! rubric text of a criterion it is creating.
//!
//! Three properties are the whole design:
//!
//! * **The address is the bytes.** Landing goes through [`Store::put_blob_owned`], which names
//!   content by its sha256, so the same text submitted twice is the same address — a
//!   repeat is a verified duplicate, not a second copy — and `rubricSha` is not a second
//!   input a caller could get wrong: it *is* `rubricRef`, which is the value
//!   [`super::service`] recomputes from the stored bytes when it judges.
//! * **Every refusal is its own word.** "The rubric was refused" tells a person nothing
//!   to fix, so blank / oversized / unprintable / both-shapes / wrong-identity each get
//!   their own code and a sentence naming the fact.
//! * **Nothing is written until everything is checkable.** The checks run before
//!   [`Store::put_blob`], so a refused rubric leaves no bytes behind. That matters more
//!   than it looks: a refused create that had written anyway would leave readable
//!   content the goal log never mentions.

use pet_store::Store;
use serde_json::Value;

/// The ceiling on one rubric text, in bytes.
///
/// The judge receives the rubric as a single command-line argument inside a JSON envelope
/// ([`super::process_judge`]), and Windows caps a whole command line at 32 767 characters.
/// 16 KiB of text plus that envelope stays inside the cap even when every character takes
/// three bytes — so a rubric this size is judged by the same mechanism as a small one
/// rather than failing at the spawn. It is a bound on *this* field, not a judgement about
/// how long a scoring rule should be.
pub const RUBRIC_TEXT_MAX_BYTES: usize = 16_384;

/// The field that carries the text a person wrote. Removed from the evidence once the
/// bytes are at their address: the goal document holds the reference, not a second copy.
pub const RUBRIC_TEXT_FIELD: &str = "rubricText";

/// Why a rubric text was not landed. Each variant is one thing to fix.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RubricTextRefusal {
    /// Present, but nothing but whitespace.
    Empty,
    /// Over [`RUBRIC_TEXT_MAX_BYTES`].
    TooLarge { bytes: usize },
    /// A control character the judge would receive as part of an argv element.
    NotPrintable { offset: usize, character: char },
    /// `rubricText` and `rubricRef`/`rubricSha` together — the text would silently lose.
    Conflict,
    /// `rubricText` is not a string.
    NotText,
    /// Text was offered, and the call did not say who is asking.
    IdentityRequired,
    /// The identity offered is not this host's, and `detail` names which fact disagreed.
    IdentityMismatch(String),
    /// The store could not land the bytes.
    Storage(String),
}

impl RubricTextRefusal {
    /// The word a client reads. Stable, snake_case, and distinct per variant: a client
    /// that only switches on this must still be able to tell the five apart.
    pub fn code(&self) -> &'static str {
        match self {
            RubricTextRefusal::Empty => "rubric_text_empty",
            RubricTextRefusal::TooLarge { .. } => "rubric_text_too_large",
            RubricTextRefusal::NotPrintable { .. } => "rubric_text_not_printable",
            RubricTextRefusal::Conflict => "rubric_text_conflicts_with_reference",
            RubricTextRefusal::NotText => "rubric_text_is_not_a_string",
            RubricTextRefusal::IdentityRequired => "rubric_identity_required",
            RubricTextRefusal::IdentityMismatch(_) => "rubric_identity_mismatch",
            RubricTextRefusal::Storage(_) => "rubric_text_not_stored",
        }
    }

    /// The same refusal as a sentence. The engine speaks English; the product maps the
    /// code to the person's language, and a client that only has the sentence still learns
    /// which fact to fix.
    pub fn detail(&self) -> String {
        match self {
            RubricTextRefusal::Empty => {
                "the rubric text is blank: write what it has to judge, or turn the tier off".into()
            }
            RubricTextRefusal::TooLarge { bytes } => format!(
                "the rubric text is {bytes} bytes, over the {RUBRIC_TEXT_MAX_BYTES}-byte ceiling \
                 (the judge receives it as one command-line argument, and Windows caps a whole \
                 command line at 32767 characters)"
            ),
            RubricTextRefusal::NotPrintable { offset, character } => format!(
                "the rubric text carries the control character {name} at byte {offset}: it would \
                 travel into the judge's command line verbatim, so replace it with visible text",
                name = unicode_name(*character)
            ),
            RubricTextRefusal::Conflict => {
                "this submission carries both the rubric text and a rubric reference: offer one of \
                 them, because the text would be silently ignored"
                    .into()
            }
            RubricTextRefusal::NotText => "the rubric text must be a string".into(),
            RubricTextRefusal::IdentityRequired => {
                "writing a rubric has to say who is writing it (identity): these bytes land in the \
                 store and a content address with no author behind it is not evidence"
                    .into()
            }
            RubricTextRefusal::IdentityMismatch(fact) => format!(
                "the identity offering this rubric is not this host: {fact}. A rubric is \
                 content-addressed in this machine's store, so only this machine's identity may \
                 write one"
            ),
            RubricTextRefusal::Storage(reason) => format!("the rubric was not stored: {reason}"),
        }
    }
}

/// `U+0000`-style name, because "a control character" leaves the offset in the dark about
/// what to delete.
fn unicode_name(character: char) -> String {
    format!("U+{:04X}", character as u32)
}

/// Whether the judge (and anything reading the goal later) can receive this character.
///
/// Tab, line feed and carriage return are text; the rest of C0 and DEL are not, because
/// this string travels as one argv element and a stray `\0` is a truncated argument
/// rather than a scoring rule.
fn printable(character: char) -> bool {
    !matches!(character, '\u{0}'..='\u{8}' | '\u{b}' | '\u{c}' | '\u{e}'..='\u{1f}' | '\u{7f}')
}

/// Lands the rubric text in `evidence`, if it carries one, and rewrites the evidence into
/// the pinned shape (`rubricRef` + `rubricSha`, no text).
///
/// Returns `Ok(None)` when the evidence pins a reference already — the shape an older
/// client sends, which this path must leave exactly as it was.
///
/// The landed bytes come back as the caller's [`pet_store::BlobPut`], not just as a digest:
/// the goal record that will name `rubricRef` is written by the caller, so only the caller
/// knows when the reference is durable and the put's claim can end.
pub fn materialize(
    store: &Store,
    evidence: &mut Value,
) -> Result<Option<pet_store::BlobPut>, RubricTextRefusal> {
    let Some(offered) = evidence.get(RUBRIC_TEXT_FIELD) else {
        return Ok(None);
    };
    // Order matters and is pinned by the tests: conflict first (it is about the shape of
    // the request), then the text's own problems, and the store last.
    if evidence.get("rubricRef").is_some() || evidence.get("rubricSha").is_some() {
        return Err(RubricTextRefusal::Conflict);
    }
    let text = offered.as_str().ok_or(RubricTextRefusal::NotText)?;
    if text.trim().is_empty() {
        return Err(RubricTextRefusal::Empty);
    }
    if text.len() > RUBRIC_TEXT_MAX_BYTES {
        return Err(RubricTextRefusal::TooLarge { bytes: text.len() });
    }
    if let Some((offset, character)) = text
        .char_indices()
        .find(|(_, character)| !printable(*character))
    {
        return Err(RubricTextRefusal::NotPrintable { offset, character });
    }
    let landed = store
        .put_blob_owned(text.as_bytes())
        .map_err(|error| RubricTextRefusal::Storage(error.to_string()))?;
    let Some(row) = evidence.as_object_mut() else {
        return Err(RubricTextRefusal::NotText);
    };
    row.remove(RUBRIC_TEXT_FIELD);
    row.insert(
        "rubricRef".into(),
        Value::String(landed.digest().to_string()),
    );
    // The value `service.rs` recomputes from the stored bytes before judging. Derived here
    // from the same landing, so the two cannot disagree.
    row.insert(
        "rubricSha".into(),
        Value::String(landed.digest().to_string()),
    );
    Ok(Some(landed))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store(label: &str) -> Store {
        let root =
            std::env::temp_dir().join(format!("w69-rubric-unit-{label}-{}", std::process::id()));
        Store::open(pet_store::StoreOptions::new(
            root.join("store"),
            "profile:unit",
            "instance:unit",
            1,
        ))
        .unwrap()
    }

    #[test]
    fn tab_and_newline_are_text_and_other_controls_are_not() {
        assert!(printable('\t') && printable('\n') && printable('\r') && printable('规'));
        for character in ['\u{0}', '\u{1}', '\u{b}', '\u{1f}', '\u{7f}'] {
            assert!(!printable(character), "{character:?} should be refused");
        }
    }

    #[test]
    fn the_ceiling_is_the_documented_one() {
        // Changing this number changes what the product says, so it is pinned here rather
        // than only in prose.
        assert_eq!(RUBRIC_TEXT_MAX_BYTES, 16_384);
    }

    #[test]
    fn a_reference_only_evidence_is_left_alone() {
        let store = store("untouched");
        let mut evidence = serde_json::json!({
            "judgeRef":"judge:one","rubricRef":"sha256:aa","rubricSha":"sha256:aa"
        });
        let before = evidence.clone();
        assert!(matches!(materialize(&store, &mut evidence), Ok(None)));
        assert_eq!(evidence, before);
    }
}
