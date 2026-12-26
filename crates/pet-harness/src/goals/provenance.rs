//! Which bytes may stand as the authorization behind a model-created goal.
//!
//! `goal.create` is the one tool that turns a sentence into a standing commitment that
//! outlives the turn, so its `basis` has to be grounded in **this turn's request** and in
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
//!   (`crate::original_user_text`). A UI submission that carries no host layers at all has
//!   nothing else in it, so admission takes its `text` as the same declaration. Attachments
//!   and skill text are appended after it, so quoting a file's contents is not quoting the
//!   person either.
//!
//! So the anchor is `userTextRef` whenever the turn has one, and `contentRef` only for the
//! transports whose content *is* the request — CLI and friends, which submit no host
//! layers at all. A UI turn that carries host layers without a declared original is refused
//! rather than falling back to its content: there is no shape of the flattened context that
//! proves which sentence the person typed, and guessing is how the old `contains` check let
//! a previous reply authorize a new goal.
//!
//! **What counts as grounded.** The basis is checked word by word, not character for
//! character, because a model that understood the request restates it: it reorders
//! clauses, drops particles and compresses a paragraph into a line. Requiring the whole
//! basis to be one substring (`text.contains(basis)`) refused those restatements for five
//! turns in a row in the real-work evaluation and made `goal.create` unreachable.
//! [`audit`] therefore accepts a basis whose words are the request's words, and refuses
//! only what the request never said:
//!
//! * every ASCII word and number must occur in the request (case, width and whitespace
//!   are normalized away, so `ＣＳＶ 4.5` and `csv` + `4.5` compare equal);
//! * a run of two or more consecutive CJK characters that occur **nowhere** in the
//!   request is an unverifiable term — that is what an invented deliverable looks like.
//!   Grammar and light verbs ([`PARAPHRASE_FILLER`]) are set aside first, so `持续修改`
//!   may differ from the request's `一直改` while `年度预算` may not;
//! * one stray character is allowed (particles, measure words, a synonym's shared
//!   character), and the basis must share at least one real term with the request, so a
//!   basis of assorted single characters does not pass.
//!
//! The refusal names the offending terms, which is the difference between a model that
//! can fix its next call and one that retries the same sentence until the budget runs out.
//!
//! Historical records are unaffected: a goal written before this rule keeps its
//! `basisEventId`, and every read path (`goals::attestation`, the card, `goal.update`)
//! resolves the goal without needing a `userTextRef` on that event.

use pet_kernel::SourceKind;
use pet_store::Store;
use serde_json::Value;

/// The one shape of the declared original this build reads.
pub(crate) const USER_TEXT_VERSION: u64 = 1;

const NO_ORIGINAL: &str = "basis cannot be checked: this turn offers no original user text, so \
     there is nothing in the record to compare the basis against. Quote this turn's user message \
     in basis word for word, or do the work without goal.create.";
const INVALID_ORIGINAL: &str = "basis cannot be checked: this turn's original user text \
     declaration is not one this build reads (version 1, and the same sentence as the submitted \
     user message). Quote this turn's user message in basis word for word, or do the work \
     without goal.create.";
const NOT_THE_REQUEST: &str = "basis must be grounded in this turn's user message";
const MISSING_CONTENT: &str = "basis user message content is missing";

/// Grammar and light verbs: a restatement may phrase the request its own way without
/// asserting anything the person did not. These are removed from the basis before the
/// novel-run scan, so the scan compares the **things** the basis names, not its syntax.
///
/// A char is removed only in the basis; the request keeps its own wording. Single-char
/// entries matter because they break up a run (`之前` → neither char left), and multi-char
/// ones because a model substitutes its own verb for the request's (`持续修改`).
const PARAPHRASE_FILLER: &[&str] = &[
    // Particles, pronouns, prepositions, conjunctions, degree words.
    "的", "了", "着", "过", "地", "得", "和", "与", "及", "并", "而", "但", "就", "也", "都", "还",
    "又", "再", "才", "很", "请", "帮", "我", "你", "他", "她", "它", "这", "那", "些", "把", "被",
    "将", "对", "为", "从", "到", "给", "用", "做", "有", "没", "能", "会", "可", "以", "是", "在",
    "上", "下", "中", "里", "前", "后", "时", "让", "等", "呢", "吗", "吧", "啊", "之", "其", "此",
    "因", "所", "如", "若", "则", "即", "便", "更", "最", "太", "不", "无", "非", "每", "各", "另",
    "该", "本", "同", "共", "且", "或", "由", "向", "于", "尽量",
    // Connectives and light verbs a restatement substitutes for the request's phrasing.
    "持续", "继续", "保持", "进行", "完成", "确保", "务必", "需要", "应该", "能够", "可以", "整理",
    "修改", "检查", "确认", "核对", "反复", "一直", "直到", "之前", "之后", "同时", "以及", "并且",
    "而且", "虽然", "然而", "然后", "所以", "因此", "如果", "已经", "正在", "将要", "一起", "一下",
];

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
                return Err(INVALID_ORIGINAL.into());
            }
            Ok(Anchor::Request)
        }
        // A UI turn whose submission offered no provable original has no anchor. One that
        // carried no host layers at all was recorded with its `text` as the original at
        // admission, so what reaches here had layers around the request — and a background
        // quote is not a person's instruction.
        (Some(SourceKind::Ui), false) => Err(NO_ORIGINAL.into()),
        // These transports submit the request itself; there is no host background for the
        // quote to hide in.
        (
            Some(SourceKind::Cli | SourceKind::Headless | SourceKind::Dsh | SourceKind::Island),
            false,
        ) => Ok(Anchor::Content),
        // A declaration on a transport that cannot carry one is a contradiction, not a hint:
        // `original_user_text` already refuses it at admission.
        (
            Some(SourceKind::Cli | SourceKind::Headless | SourceKind::Dsh | SourceKind::Island),
            true,
        ) => Err(INVALID_ORIGINAL.into()),
        // Scheduler, integration, an unknown transport, or a turn that names none of them:
        // every one of them is a machine-authored or unprovable turn, and a machine-authored
        // sentence cannot authorize continuous work.
        _ => Err(NO_ORIGINAL.into()),
    }
}

/// The person's own words for this turn, read from the recorded user-intent event.
///
/// The anchor decides what counts: `userTextRef` on an ordinary UI submission, or the
/// submission's own content on a request-only transport. Machine-authored transports and a
/// UI turn whose content carries host background are refused rather than guessed at.
pub(crate) fn user_request_text(store: &Store, payload: &Value) -> Result<String, String> {
    let anchor = anchor(payload)?;
    let digest = payload[anchor.field()]["digest"]
        .as_str()
        .ok_or(MISSING_CONTENT)?;
    let content = store.get_blob(digest).map_err(|error| error.to_string())?;
    let text = String::from_utf8(content).map_err(|error| error.to_string())?;
    // A content anchor that carries host background is a turn whose content is not the
    // request. It is refused on the shape, not on the quote: the background may contain a
    // verbatim quote of a previous model reply, and `contains` cannot tell the two apart.
    if anchor == Anchor::Content && carries_host_surface(&text) {
        return Err(NOT_THE_REQUEST.into());
    }
    Ok(text)
}

/// Whether a proposed memory line copies the content the user asked to remember.
///
/// This is deliberately exact and explainable: only outer whitespace and explicit
/// sentence-final punctuation are trimmed from both sides, then the strings must be equal
/// character for character. No pronoun substitution, case folding, stemming, substring,
/// truncation, reordering or negation rewriting is allowed; the model copies the remembered
/// content verbatim.
pub(crate) fn memory_matches_request(remembered: &str, proposal: &str) -> bool {
    let remembered = canonical_memory_text(remembered);
    let proposal = canonical_memory_text(proposal);
    !remembered.is_empty() && remembered == proposal
}

fn canonical_memory_text(text: &str) -> String {
    let mut trimmed = text.trim();
    while let Some(last) = trimmed.chars().next_back() {
        if matches!(last, '。' | '.' | '!' | '！' | '?' | '？' | '；' | ';') {
            trimmed = trimmed[..trimmed.len() - last.len_utf8()].trim_end();
        } else {
            break;
        }
    }
    trimmed.to_string()
}

/// Refuses `basis` unless every word of it is grounded in the anchor this turn may offer.
pub(crate) fn verify(store: &Store, payload: &Value, basis: &str) -> Result<(), String> {
    let text = user_request_text(store, payload)?;
    audit(&normalize(&text), &normalize(basis))
}

/// Whether `text` is one of the person's own sentences, verbatim.
///
/// A verbatim quote cannot be a model's gloss: it is a substring of the admitted request once
/// width, case and whitespace are normalized away. `goal.create` uses this to let a caller
/// that was told the exact sentence keep it as the goal, while a paraphrase still has to rely
/// on the audited `basis` for its seat.
pub(crate) fn quotes_verbatim(store: &Store, payload: &Value, text: &str) -> Result<bool, String> {
    let request = user_request_text(store, payload)?;
    let request = normalize(&request);
    let text = normalize(text);
    Ok(!text.is_empty() && request.contains(&text))
}

/// Compares a normalized basis with a normalized request, term by term.
///
/// The rules are documented on the module: a whole-substring basis passes outright;
/// otherwise every ASCII word and number has to be said by the request, no run of two or
/// more consecutive CJK characters may be unknown to it once grammar and light verbs are
/// set aside, and the basis has to share at least one real term with it. The refusal names
/// what it could not find.
fn audit(request: &str, basis: &str) -> Result<(), String> {
    if basis.is_empty() {
        return Err("basis must name something this turn's user message says".into());
    }
    if request.contains(basis) {
        return Ok(());
    }
    let named = strip_filler(basis);
    let mut missing: Vec<String> = ascii_terms(basis)
        .into_iter()
        .filter(|term| !request.contains(term))
        .collect();
    let mut novel = String::new();
    for character in named.chars() {
        if is_cjk(character) && !request.contains(character) {
            novel.push(character);
        } else {
            flush_novel_term(&mut novel, &mut missing);
        }
    }
    flush_novel_term(&mut novel, &mut missing);
    if !missing.is_empty() {
        let named = missing
            .iter()
            .map(|term| format!("\"{term}\""))
            .collect::<Vec<_>>()
            .join(", ");
        return Err(format!(
            "basis is not grounded in this turn's user message: it never says {named}. \
             Quote the user's words for those terms, or drop them from the basis."
        ));
    }
    if !shares_a_term(request, &named) {
        return Err(
            "basis shares no word with this turn's user message; quote at least one phrase \
             the user actually wrote"
                .into(),
        );
    }
    Ok(())
}

/// Drops [`PARAPHRASE_FILLER`] from a basis. The request is never filtered: only the
/// model's own phrasing is what can be replaced without changing what it claims.
fn strip_filler(basis: &str) -> String {
    let mut stripped = String::with_capacity(basis.len());
    let mut rest = basis;
    let mut characters = basis.chars();
    'scan: while let Some(character) = characters.next() {
        for filler in PARAPHRASE_FILLER {
            if rest.starts_with(filler) {
                for _ in 1..filler.chars().count() {
                    characters.next();
                }
                rest = characters.as_str();
                continue 'scan;
            }
        }
        stripped.push(character);
        rest = characters.as_str();
    }
    stripped
}

/// Case, width and whitespace are typography, not meaning: the same sentence typed through
/// a Chinese IME or copied from a chat bubble differs only in those.
fn normalize(text: &str) -> String {
    let mut normalized = String::with_capacity(text.len());
    for character in text.chars() {
        let character = match character {
            '\u{3000}' => ' ',
            // Full-width forms of `!`..`~` are the same keys with IME width toggled on.
            '\u{FF01}'..='\u{FF5E}' => {
                char::from_u32(character as u32 - 0xFEE0).unwrap_or(character)
            }
            _ => character,
        };
        if character.is_whitespace() {
            continue;
        }
        for lower in character.to_lowercase() {
            normalized.push(lower);
        }
    }
    normalized
}

/// ASCII words and numbers. A term must carry meaning: two or more characters, or a
/// number of any length. `.`, `_` and `-` stay inside a term so `v1.2` and `a_b` are one
/// word rather than fragments that match anywhere.
fn ascii_terms(normalized: &str) -> Vec<String> {
    let mut terms = Vec::new();
    let mut current = String::new();
    for character in normalized.chars() {
        if character.is_ascii_alphanumeric()
            || (!current.is_empty() && matches!(character, '.' | '_' | '-'))
        {
            current.push(character);
        } else {
            push_ascii_term(&mut terms, &mut current);
        }
    }
    push_ascii_term(&mut terms, &mut current);
    terms
}

fn push_ascii_term(terms: &mut Vec<String>, current: &mut String) {
    let term = current.trim_end_matches(['.', '_', '-']);
    let meaningful = term.chars().count() >= 2 || term.chars().any(|c| c.is_ascii_digit());
    if meaningful {
        terms.push(term.to_string());
    }
    current.clear();
}

fn flush_novel_term(novel: &mut String, missing: &mut Vec<String>) {
    if novel.chars().count() >= 2 {
        missing.push(novel.clone());
    }
    novel.clear();
}

fn shares_a_term(request: &str, basis: &str) -> bool {
    if ascii_terms(basis)
        .iter()
        .any(|term| request.contains(term.as_str()))
    {
        return true;
    }
    let characters: Vec<char> = basis.chars().collect();
    characters
        .windows(2)
        .filter(|pair| is_cjk(pair[0]) && is_cjk(pair[1]))
        .any(|pair| request.contains(&pair.iter().collect::<String>()))
}

fn is_cjk(character: char) -> bool {
    matches!(
        character,
        '\u{3400}'..='\u{4DBF}' | '\u{4E00}'..='\u{9FFF}' | '\u{F900}'..='\u{FAFF}'
    )
}

/// The product's own flattened-context header (`harness_context.HEAD_CONTEXT`).
///
/// It is checked here as well as the kernel's [`pet_context::HOST_BACKGROUND`] because a
/// pre-H0 host submits its whole surface text, not the structured layers: the header is
/// what says "history and standing rules are inside this string".
const HEAD_CONTEXT: &str = "【助手上下文】";

/// Whether a submission's text is the host's flattened surface rather than the request.
///
/// Two markers say so: the kernel's [`pet_context::HOST_BACKGROUND`] and the product's own
/// header. When either one is at the front, the person's sentence is only somewhere inside
/// the string, so neither a `contentRef` anchor nor an admission-time original may use it.
pub(crate) fn carries_host_surface(text: &str) -> bool {
    text.starts_with(pet_context::HOST_BACKGROUND) || text.starts_with(HEAD_CONTEXT)
}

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
    fn a_ui_turn_without_an_original_is_refused_as_missing() {
        // Not "the basis is wrong": nothing this turn offers could check a basis at all.
        assert_eq!(
            anchor(&event("ui", None, None)),
            Err(NO_ORIGINAL.to_string())
        );
    }

    #[test]
    fn a_ui_turn_with_an_unreadable_declaration_is_refused_as_invalid() {
        for payload in [
            event("ui", None, Some(USER_TEXT_VERSION)),
            event("ui", Some("request"), None),
            event("ui", Some("request"), Some(2)),
        ] {
            assert_eq!(
                anchor(&payload),
                Err(INVALID_ORIGINAL.to_string()),
                "{payload}"
            );
        }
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
    fn machine_authored_transports_are_refused_as_missing() {
        for source in ["scheduler", "integration"] {
            assert_eq!(
                anchor(&event(source, None, None)),
                Err(NO_ORIGINAL.to_string()),
                "{source}"
            );
        }
        // A declaration on a transport that cannot have one is a contradiction.
        assert_eq!(
            anchor(&event("cli", Some("request"), Some(USER_TEXT_VERSION))),
            Err(INVALID_ORIGINAL.to_string())
        );
    }

    #[test]
    fn the_two_refusals_say_different_things() {
        // The model reads these: one says "there was nothing to check against", the other
        // names the terms the request never said. Saying the first in the second's words is
        // what made the model retry the same call four to eight times in the matrix run.
        let missing = anchor(&event("ui", None, None)).expect_err("no original");
        assert!(
            missing.contains("offers no original user text"),
            "{missing}"
        );
        assert!(
            !missing.contains("never says"),
            "a missing original is not a bad quote: {missing}"
        );
        let ungrounded = audit_basis("整理年度预算").expect_err("invented term");
        assert!(ungrounded.contains("never says"), "{ungrounded}");
        assert!(
            !ungrounded.contains("offers no original"),
            "an ungrounded basis is not a missing original: {ungrounded}"
        );
    }

    const REQUEST: &str = "帮我把这堆 CSV 数据清理干净，然后一直改到报告看起来没问题为止。";

    fn audit_basis(basis: &str) -> Result<(), String> {
        audit(&normalize(REQUEST), &normalize(basis))
    }

    #[test]
    fn a_verbatim_basis_passes() {
        assert_eq!(audit_basis(REQUEST), Ok(()));
    }

    #[test]
    fn a_restatement_that_keeps_the_requests_terms_passes() {
        // Reordered, compressed, particles dropped — the deliverable and the data survive.
        assert_eq!(audit_basis("清理 CSV 数据，修改报告直到没问题。"), Ok(()));
        assert_eq!(
            audit_basis("报告没问题之前一直修改，CSV 数据要清理"),
            Ok(())
        );
    }

    #[test]
    fn width_case_and_whitespace_are_not_meaning() {
        assert_eq!(audit_basis("ＣＳＶ 数据"), Ok(()));
        assert_eq!(audit_basis("csv数据"), Ok(()));
        assert_eq!(audit_basis("  CSV\u{3000}数据  "), Ok(()));
    }

    #[test]
    fn an_invented_noun_is_refused_and_named() {
        let refusal = audit_basis("整理年度预算，核对发票").expect_err("invented terms");
        assert!(refusal.contains("basis"), "{refusal}");
        for term in ["年度", "预算", "发票"] {
            assert!(
                refusal.contains(term),
                "the refusal has to name what the request never said ({term}): {refusal}"
            );
        }
    }

    #[test]
    fn an_invented_number_is_refused() {
        let refusal = audit_basis("清理 2027 年的 CSV 数据").expect_err("invented year");
        assert!(refusal.contains("2027"), "{refusal}");
    }

    #[test]
    fn memory_consistency_is_exact_verbatim_after_outer_trim() {
        assert!(memory_matches_request(
            "我的编号是 A-17",
            "  我的编号是 A-17。  "
        ));
        assert!(memory_matches_request(
            "我最喜欢的颜色是蓝色",
            "我最喜欢的颜色是蓝色。"
        ));
        assert!(memory_matches_request(
            "我喜欢简洁的回答",
            "我喜欢简洁的回答。"
        ));
        assert!(memory_matches_request(
            "我喜欢蓝色，也喜欢红色",
            "我喜欢蓝色，也喜欢红色。"
        ));
        assert!(memory_matches_request("我的编号是 -17", "我的编号是 -17。"));
        assert!(memory_matches_request(
            "我的编号是 ABCS",
            "我的编号是 ABCS。"
        ));
        assert!(memory_matches_request("我的编号是 C++", "我的编号是 C++。"));
        assert!(memory_matches_request("我不喜欢蓝色", "我不喜欢蓝色。"));
        assert!(memory_matches_request("别吃辣", "别吃辣。"));
        assert!(memory_matches_request(
            "我的编号是‘A-17’",
            "我的编号是‘A-17’。"
        ));
        assert!(!memory_matches_request(
            "我的编号是‘A-17’",
            "我的编号是 A-17。"
        ));

        assert!(!memory_matches_request(
            "我的编号是 A-17",
            "用户的编号是 A-17。"
        ));
        assert!(!memory_matches_request(
            "我的编号是 A-17",
            "我的编号是 a-17。"
        ));
        assert!(!memory_matches_request(
            "我的编号是 A-17",
            "我的编号是 B-99。"
        ));
        assert!(!memory_matches_request("我的编号是 A-17", "我住在杭州。"));
        assert!(!memory_matches_request("我的编号是 -17", "我的编号是 17。"));
        assert!(!memory_matches_request("我的编号是 A-17", "我的编号是 A。"));
        assert!(!memory_matches_request(
            "我的编号是 A-17",
            "我的编号是 17。"
        ));
        assert!(!memory_matches_request(
            "我的编号是 A-17",
            "我的编号是 A17。"
        ));
        assert!(!memory_matches_request(
            "我的编号是 A-170",
            "我的编号是 A-17。"
        ));
        assert!(!memory_matches_request(
            "我的编号是 ABCS",
            "我的编号是 ABC。"
        ));
        assert!(!memory_matches_request("我的编号是 C++", "我的编号是 C。"));
        assert!(!memory_matches_request(
            "我的编号是 A-17，我的爱好是蓝色",
            "我的编号是 A-17。"
        ));
        assert!(!memory_matches_request(
            "我喜欢蓝色，也喜欢红色",
            "我喜欢红色，也喜欢蓝色。"
        ));
        assert!(!memory_matches_request(
            "我喜欢蓝色但不喜欢红色",
            "我不喜欢红色但喜欢蓝色。"
        ));
        assert!(!memory_matches_request("我喜欢蓝色", "我不喜欢蓝色。"));
    }

    #[test]
    fn an_empty_basis_is_refused() {
        assert_eq!(
            audit("", ""),
            Err("basis must name something this turn's user message says".to_string())
        );
        assert_eq!(
            audit(&normalize(REQUEST), ""),
            Err("basis must name something this turn's user message says".to_string())
        );
    }

    #[test]
    fn loose_characters_without_a_shared_term_are_refused() {
        // Every character occurs somewhere in the request, but no two of them form a term
        // the person said; a basis assembled like that quotes nothing.
        let refusal = audit(&normalize(REQUEST), "净堆看").expect_err("no shared term");
        assert!(refusal.contains("shares no word"), "{refusal}");
    }
}
