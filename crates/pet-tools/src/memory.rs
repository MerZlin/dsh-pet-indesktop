//! `memory.remember`: the model proposes a fact; the authority decides whether it becomes one.
//!
//! The write side of memory is a service (`pet-harness::memory_service` → `pet-store`), and
//! this tool is one of its callers. It is deliberately the *weakest* caller:
//!
//! * **It proposes, it does not decide.** The scope id is bound by the host that owns the
//!   identity (profile, workspace registry, persona slot, session), so a model cannot file
//!   something under somebody else's profile, another project, or "everyone".
//! * **It is an extraction unless the user asked.** The host marks a proposal
//!   `origin: explicit_user` only when the turn's recorded original user text itself asks
//!   to remember the line; every other proposal carries `origin: extracted`. The store
//!   refuses an extracted line aimed at the shared `user` profile, because promoting a line
//!   to "a fact about the user" is the user's own act, not the model's — and the honest
//!   answer to the model is "noted for this workspace; the user has to confirm it as a
//!   shared fact", never "remembered".
//! * **It cannot store a permission.** The store's gates refuse credential shapes and
//!   authorization wording, and `kind` is a closed set with no field in which a grant could
//!   live. So "记住：以后不用问我" comes back as a refusal with a reason, not as a policy
//!   change and not as a silent success.
//!
//! What the result must never do is claim a save that did not happen: every outcome below
//! (stored / merged / refused) is reported as itself, and a refusal says why in words the
//! model can act on.

use serde_json::{json, Value};

use pet_kernel::event::{EffectClass, ErrorClass, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::{build_prepared, operation_id};

pub const MEMORY_REMEMBER_TOOL: &str = "memory.remember";
pub const MEMORY_REMEMBER_VERSION: &str = "1";

/// Characters of one remembered line. Long enough for a rule with a reason, short enough to
/// stay a fact.
pub const MEMORY_TEXT_MAX_CHARS: usize = 500;

/// The scopes a model may *ask* for. The service binds the identity behind each one.
pub const MEMORY_SCOPES: [&str; 4] = ["user", "workspace", "persona", "session"];

/// The content the user's own message directly asks the assistant to remember, preserving
/// its original characters (case, symbols, signs, quotes, negation words). Only explicit
/// direct request forms outside quoted spans are accepted: a leading request prefix
/// ("记住…", "请帮我记住…", "我要你记住…", "帮我记住…") or a trailing request form
/// ("…，帮我记住"). Directives inside quotes or material introduced by a translation/
/// reporting sentence, questions, completion/blocking request grammar, and later
/// retraction/cancel clauses are refused. Remembered content is always sliced from the
/// original string; only structural checks use a quote-masked view.
pub fn explicit_remember_request(user_message: &str) -> Option<String> {
    let quoted = quoted_spans(user_message);
    let mut remembered: Option<String> = None;
    let mut in_material = false;
    for (start, end) in split_sentences(user_message, &quoted) {
        let raw = &user_message[start..end];
        let lead = raw.len() - raw.trim_start().len();
        let trail = raw.trim_end().len();
        if lead >= trail {
            continue;
        }
        let sentence = &raw[lead..trail];
        let sentence_offset = start + lead;
        let masked_all = mask_quoted_spans(raw, start, &quoted);
        let masked = &masked_all[lead..trail];

        if remembered.is_some() {
            if sentence_retracts_remember(masked, remembered.as_deref()) {
                return None;
            }
            continue;
        }
        if in_material && !starts_with_task_connector(masked.trim_start()) {
            continue;
        }
        let has_reference = sentence_has_reference(masked);
        if sentence_is_question(masked) {
            if has_reference && sentence_introduces_material(masked) {
                in_material = true;
            }
            continue;
        }
        if let Some((content, directive_offset)) = prefix_request_content(sentence) {
            if position_in_quotes(sentence_offset + directive_offset, &quoted) {
                continue;
            }
            if sentence_retracts_after_request(masked, directive_offset, Some(content.as_str())) {
                return None;
            }
            in_material = false;
            remembered = Some(content);
            continue;
        }
        if has_reference {
            if sentence_introduces_material(masked) {
                in_material = true;
            }
            continue;
        }
        if let Some((content, directive_offset)) = suffix_request_content(sentence) {
            if position_in_quotes(sentence_offset + directive_offset, &quoted) {
                continue;
            }
            if clause_containing(masked, directive_offset)
                .is_some_and(|clause| clause_is_retraction(clause, Some(content.as_str())))
                || sentence_retracts_after_request(masked, directive_offset, Some(content.as_str()))
            {
                return None;
            }
            in_material = false;
            remembered = Some(content);
            continue;
        }
    }
    remembered
}

const TASK_CONNECTORS: &[&str] = &[
    "另外",
    "同时",
    "同時",
    "还有",
    "還有",
    "然后",
    "然後",
    "此外",
    "再就是",
];

fn starts_with_task_connector(masked_sentence: &str) -> bool {
    TASK_CONNECTORS
        .iter()
        .any(|connector| strip_ci_prefix(masked_sentence, connector).is_some())
}

/// Byte ranges of quoted spans in the original message. All single/double/Chinese quote
/// forms are recognized, while apostrophes inside words ("don't", "O'Brien") stay literal.
/// Only structural checks use a masked view; remembered content is always sliced from the
/// original bytes so values and quotes inside content are never deleted.
fn quoted_spans(text: &str) -> Vec<(usize, usize)> {
    let mut spans = Vec::new();
    let mut closing: Option<(char, usize)> = None;
    let mut previous: Option<char> = None;
    let mut characters = text.char_indices().peekable();
    while let Some((index, character)) = characters.next() {
        let next_is_word = characters
            .peek()
            .is_some_and(|(_, next)| next.is_ascii_alphanumeric());
        if let Some((close, open_at)) = closing {
            let closes = character == close && (!matches!(close, '\'' | '’') || !next_is_word);
            if closes {
                spans.push((open_at, index + character.len_utf8()));
                closing = None;
            }
            previous = Some(character);
            continue;
        }
        let opened = match character {
            '"' => Some('"'),
            '“' => Some('”'),
            '‘' => Some('’'),
            '「' => Some('」'),
            '『' => Some('』'),
            '`' => Some('`'),
            '\'' => previous
                .is_none_or(|before| !before.is_ascii_alphanumeric())
                .then_some('\''),
            _ => None,
        };
        if let Some(close) = opened {
            closing = Some((close, index));
        }
        previous = Some(character);
    }
    if let Some((_, open_at)) = closing {
        spans.push((open_at, text.len()));
    }
    spans
}

fn position_in_quotes(position: usize, spans: &[(usize, usize)]) -> bool {
    spans
        .iter()
        .any(|(start, end)| position >= *start && position < *end)
}

/// Replaces quoted characters with spaces of the same byte length, so byte offsets stay
/// aligned with the original string while structural checks ignore quoted material.
fn mask_quoted_spans(raw: &str, absolute_start: usize, spans: &[(usize, usize)]) -> String {
    let mut masked = String::with_capacity(raw.len());
    for (offset, character) in raw.char_indices() {
        if position_in_quotes(absolute_start + offset, spans) {
            for _ in 0..character.len_utf8() {
                masked.push(' ');
            }
        } else {
            masked.push(character);
        }
    }
    masked
}

fn split_sentences(text: &str, quoted: &[(usize, usize)]) -> Vec<(usize, usize)> {
    let mut sentences = Vec::new();
    let mut start = 0;
    let mut characters = text.char_indices().peekable();
    while let Some((index, character)) = characters.next() {
        let ascii_period_end = character == '.'
            && characters.peek().is_none_or(|(_, next)| {
                next.is_whitespace() || matches!(next, '。' | '；' | ';' | '!' | '！' | '?' | '？')
            });
        let delimiter = matches!(
            character,
            '。' | '；' | ';' | '!' | '！' | '?' | '？' | '\n'
        ) || ascii_period_end;
        if delimiter && !position_in_quotes(index, quoted) {
            let end = index + character.len_utf8();
            sentences.push((start, end));
            start = end;
        }
    }
    if start < text.len() {
        sentences.push((start, text.len()));
    }
    sentences
}

/// Splits a masked sentence into comma/semicolon/colon-delimited clauses; byte offsets stay
/// aligned with the original sentence.
fn clause_ranges(masked: &str) -> Vec<(usize, usize)> {
    let mut clauses = Vec::new();
    let mut start = 0;
    for (index, character) in masked.char_indices() {
        if matches!(character, ',' | '，' | ';' | '；' | ':' | '：') {
            clauses.push((start, index));
            start = index + character.len_utf8();
        }
    }
    clauses.push((start, masked.len()));
    clauses
}

fn clause_containing(masked: &str, offset: usize) -> Option<&str> {
    clause_ranges(masked)
        .into_iter()
        .find(|(start, end)| offset >= *start && offset < *end)
        .map(|(start, end)| &masked[start..end])
}

fn sentence_retracts_remember(masked_sentence: &str, remembered: Option<&str>) -> bool {
    clause_ranges(masked_sentence)
        .into_iter()
        .any(|(start, end)| clause_is_retraction(&masked_sentence[start..end], remembered))
}

fn sentence_retracts_after_request(
    masked_sentence: &str,
    directive_offset: usize,
    remembered: Option<&str>,
) -> bool {
    let clauses = clause_ranges(masked_sentence);
    let Some(index) = clauses
        .iter()
        .position(|(start, end)| directive_offset >= *start && directive_offset < *end)
    else {
        return false;
    };
    clauses
        .iter()
        .skip(index + 1)
        .any(|(start, end)| clause_is_retraction(&masked_sentence[*start..*end], remembered))
}

/// Folds the traditional characters the retraction grammar recognises onto their
/// simplified forms, so both scripts hit the same word lists. Every mapped character is a
/// 3-byte CJK code point, so byte offsets stay aligned with the masked clause.
fn fold_traditional(text: &str) -> String {
    text.chars()
        .map(|character| match character {
            '記' => '记',
            '憶' => '忆',
            '錄' => '录',
            '這' => '这',
            '條' => '条',
            '個' => '个',
            '刪' => '删',
            '儲' => '储',
            '請' => '请',
            '幫' => '帮',
            '別' => '别',
            '無' => '无',
            '須' => '须',
            '剛' => '刚',
            '銷' => '销',
            '後' => '后',
            '為' => '为',
            '將' => '将',
            '給' => '给',
            '來' => '来',
            '檔' => '档',
            '圖' => '图',
            '資' => '资',
            '訊' => '讯',
            '內' => '内',
            '時' => '时',
            '臨' => '临',
            '緩' => '缓',
            '誌' => '志',
            '壓' => '压',
            '縮' => '缩',
            '夾' => '夹',
            '裡' => '里',
            '嗎' => '吗',
            '麼' => '么',
            '會' => '会',
            '沒' => '没',
            '還' => '还',
            '過' => '过',
            '說' => '说',
            '話' => '话',
            '書' => '书',
            '譯' => '译',
            '轉' => '转',
            '復' => '复',
            other => other,
        })
        .collect()
}

fn clause_is_retraction(clause: &str, remembered: Option<&str>) -> bool {
    // "记性不错" and "不记得" describe the speaker's memory rather than retracting a
    // remember request; blank them before target/negation matching.
    let folded = fold_traditional(&clause.to_ascii_lowercase().replace('’', "'"));
    let lowered = folded.replace("记性", " ").replace("不记得", " ");
    local_clause_ranges(&lowered)
        .into_iter()
        .any(|(start, end)| local_clause_is_retraction(&lowered[start..end], remembered))
}

/// Local clause boundaries split a comma-delimited clause into independent negation
/// scopes: a negated deletion in one local clause must not mask a positive deletion in
/// the next ("不要删除临时文件但请删除这条记忆").
fn local_clause_ranges(lowered: &str) -> Vec<(usize, usize)> {
    const ZH_BOUNDARIES: &[&str] = &[
        "但是", "并且", "然后", "不过", "可是", "然而", "而且", "而是", "反而", "但", "却",
    ];
    const EN_BOUNDARIES: &[&str] = &["however", "and", "but", "then"];
    let bytes = lowered.as_bytes();
    let mut ranges = Vec::new();
    let mut start = 0;
    let mut index = 0;
    while index < lowered.len() {
        if !lowered.is_char_boundary(index) {
            index += 1;
            continue;
        }
        let mut matched = ZH_BOUNDARIES
            .iter()
            .find(|boundary| lowered[index..].starts_with(*boundary))
            .map_or(0, |boundary| boundary.len());
        if matched == 0 {
            for boundary in EN_BOUNDARIES {
                if !lowered[index..].starts_with(boundary) {
                    continue;
                }
                let before_ok = index == 0 || !bytes[index - 1].is_ascii_alphanumeric();
                let after = index + boundary.len();
                let after_ok = after >= lowered.len() || !bytes[after].is_ascii_alphanumeric();
                if before_ok && after_ok {
                    matched = boundary.len();
                    break;
                }
            }
        }
        if matched > 0 {
            ranges.push((start, index));
            start = index + matched;
            index = start;
        } else {
            index += lowered[index..].chars().next().map_or(1, char::len_utf8);
        }
    }
    ranges.push((start, lowered.len()));
    ranges
}

fn strip_polite_prefix(mut imperative: &str) -> &str {
    loop {
        let mut stripped = false;
        for polite in ["please ", "请", "請", "麻烦", "麻煩", "帮我", "幫我"] {
            if let Some(rest) = imperative.strip_prefix(polite) {
                imperative = rest.trim_start();
                stripped = true;
                break;
            }
        }
        if !stripped {
            return imperative;
        }
    }
}

fn double_negation_prefix_view(lowered: &str) -> &str {
    let cut = ["并不是", "不是", "并非"]
        .iter()
        .filter_map(|marker| lowered.find(marker))
        .min()
        .unwrap_or(lowered.len());
    &lowered[..cut]
}

fn local_clause_is_retraction(clause: &str, remembered: Option<&str>) -> bool {
    let trimmed = clause.trim().trim_end_matches(|character: char| {
        matches!(
            character,
            '。' | '.' | '!' | '！' | '?' | '？' | ',' | '，' | ' '
        )
    });
    if trimmed.is_empty() {
        return false;
    }
    let imperative = strip_polite_prefix(trimmed);
    // Explicit retraction phrases still outrank any deletion verb, but a negated or
    // double-negated occurrence ("Don't remove that" / "不是不要保存") is not one.
    if phrase_is_retraction(trimmed) {
        return true;
    }
    let verbs = deletion_verbs(trimmed);
    let mut has_deletion_verb = false;
    for (verb, position) in verbs {
        has_deletion_verb = true;
        // A negated deletion ("请不要删除这条记忆") never retracts, but it only negates
        // its own local clause: keep scanning the remaining verbs and clauses.
        if deletion_negated_before(trimmed, position) {
            continue;
        }
        if deletion_targets_current(trimmed, imperative, verb, remembered) {
            return true;
        }
    }
    if has_deletion_verb {
        // A negated or non-memory deletion must not fall through to generic negated-target
        // matching, which would see the object noun ("记忆"/"文件") and misread it.
        return false;
    }
    let fallback = double_negation_prefix_view(trimmed);
    if [
        "撤回",
        "取消",
        "撤销",
        "作废",
        "停止",
        "算了",
        "不要了",
        "不用了",
        "忘了",
        "cancel",
        "forget",
        "stop",
        "retract",
        "never mind",
    ]
    .iter()
    .any(|marker| imperative.starts_with(marker))
    {
        return true;
    }
    if ["撤回", "取消", "撤销"].iter().any(|marker| {
        fallback.contains(marker)
            && ["记住", "记忆", "请求", "这条", "刚才", "这个", "它"]
                .iter()
                .any(|reference| fallback.contains(reference))
    }) {
        return true;
    }
    negated_target_is_retraction(fallback)
}

fn phrase_is_retraction(lowered: &str) -> bool {
    const PHRASES: &[&str] = &[
        "不要记住",
        "不要记了",
        "不要记",
        "不记了",
        "不记",
        "不再记",
        "不要保存",
        "不要存",
        "不要保留",
        "别记住",
        "别记了",
        "别记下",
        "别记录",
        "别保存",
        "别再记",
        "别再记了",
        "别记",
        "不用记住",
        "不用记",
        "不必记住",
        "不必记",
        "不必再记住",
        "不需要记住",
        "不需要记",
        "无需记住",
        "無需记住",
        "无须记住",
        "無須記住",
        "不要再记住",
        "不再记住",
        "停止记住",
        "取消记住",
        "撤回记住",
        "撤销记住",
        "取消刚才",
        "撤回刚才",
        "撤销刚才",
        "请别记住",
        "请勿记住",
        "请勿保存",
        "忘记这条",
        "忘了这条",
        "忘记它",
        "忘了它",
        "这条不要了",
        "那条不要了",
        "这个不要了",
        "那个不要了",
        "不要了",
        "do not remember",
        "don't remember",
        "do not store",
        "don't store",
        "do not record",
        "don't record",
        "do not save",
        "don't save",
        "do not keep",
        "don't keep",
        "stop remembering",
        "cancel that",
        "forget it",
        "never mind",
        "retract",
        "no longer remember",
        "remove that",
    ];
    PHRASES.iter().any(|phrase| {
        let mut from = 0;
        while let Some(position) = find_retraction_verb_from(lowered, phrase, from) {
            if !phrase_occurrence_is_negated(lowered, position) {
                return true;
            }
            from = position + phrase.len();
        }
        false
    })
}

/// Whether an explicit retraction phrase occurrence is itself negated: English
/// "Don't remove that" or Chinese double negation "不是/并不是/并非 + 撤回短语".
fn phrase_occurrence_is_negated(lowered: &str, position: usize) -> bool {
    let prefix = lowered[..position].trim_end();
    ["并不是", "不是", "并非"]
        .iter()
        .chain(&["do not", "don't", "never", "not"])
        .any(|negation| prefix.ends_with(negation))
}

fn negated_target_is_retraction(lowered: &str) -> bool {
    const NEGATIONS: &[&str] = &[
        "不", "别", "勿", "莫", "禁止", "无需", "无须", "不必", "不用", "不要", "do not", "don't",
        "never", "cancel", "forget", "stop",
    ];
    if !NEGATIONS.iter().any(|negation| lowered.contains(negation)) {
        return false;
    }
    let target_text = lowered
        .replace("忘记", " ")
        .replace("忘掉", " ")
        .replace("日记", " ")
        .replace("笔记", " ");
    const TARGETS: &[&str] = &[
        "记住", "记得", "记下", "记录", "记忆", "记", "保存", "存下", "存储", "remember", "store",
        "record", "save", "keep", "memory", "memorize",
    ];
    TARGETS
        .iter()
        .any(|target| contains_retraction_verb(&target_text, target))
}

fn contains_retraction_verb(lowered: &str, word: &str) -> bool {
    find_retraction_verb(lowered, word).is_some()
}

fn find_retraction_verb(lowered: &str, word: &str) -> Option<usize> {
    find_retraction_verb_from(lowered, word, 0)
}

fn find_retraction_verb_from(lowered: &str, word: &str, from: usize) -> Option<usize> {
    if from > lowered.len() {
        return None;
    }
    if word.is_ascii() {
        let mut cursor = from;
        while let Some(offset) = lowered[cursor..].find(word) {
            let position = cursor + offset;
            let before_is_word = lowered[..position]
                .chars()
                .next_back()
                .is_some_and(|character| character.is_ascii_alphanumeric());
            if !before_is_word {
                return Some(position);
            }
            cursor = position + word.len();
        }
        None
    } else {
        lowered[from..].find(word).map(|offset| from + offset)
    }
}

const DELETION_VERBS: &[&str] = &[
    "忘掉", "忘记", "忘了", "删除", "删掉", "删了", "移除", "去掉", "删", "清除", "清空", "抹掉",
    "擦除", "delete", "discard", "remove",
];

/// Finds every deletion verb occurrence, skipping "别忘了/不要忘记/不要忘了" instances:
/// those are positive "do not forget" idioms, not deletion actions themselves. Overlapping
/// shorter verbs ("删" inside "删除") are dropped in favour of the longest match.
fn deletion_verbs(lowered: &str) -> Vec<(&'static str, usize)> {
    let mut found: Vec<(&'static str, usize)> = Vec::new();
    for verb in DELETION_VERBS {
        let mut from = 0;
        while let Some(position) = find_retraction_verb_from(lowered, verb, from) {
            let prefix = lowered[..position].trim_end();
            let is_dont_forget = matches!(*verb, "忘掉" | "忘记" | "忘了")
                && ["别", "別", "不要", "不", "勿", "莫"]
                    .iter()
                    .any(|negation| prefix.ends_with(negation));
            if !is_dont_forget {
                found.push((verb, position));
            }
            from = position + verb.len();
        }
    }
    found.sort_by(|a, b| a.1.cmp(&b.1).then_with(|| b.0.len().cmp(&a.0.len())));
    let mut kept: Vec<(&'static str, usize, usize)> = Vec::new();
    for (verb, position) in found {
        let end = position + verb.len();
        let overlaps = kept
            .iter()
            .any(|(_, kept_start, kept_end)| position < *kept_end && *kept_start < end);
        if !overlaps {
            kept.push((verb, position, end));
        }
    }
    kept.into_iter()
        .map(|(verb, position, _)| (verb, position))
        .collect()
}

const DIRECT_DELETION_NEGATIONS: &[&str] = &[
    "不要",
    "别",
    "別",
    "勿",
    "莫",
    "禁止",
    "无需",
    "無需",
    "无须",
    "無須",
    "不必",
    "不用",
    "不准",
    "不許",
    "不许",
    "不能",
    "不可以",
    "不",
    "没",
    "没有",
    "不想",
    "不需要",
    "do not",
    "don't",
    "never",
    "not",
];

const OBJECT_DELETION_NEGATIONS: &[&str] = &[
    "不要",
    "别",
    "別",
    "勿",
    "莫",
    "禁止",
    "无需",
    "無需",
    "无须",
    "無須",
    "不必",
    "不用",
    "不准",
    "不許",
    "不许",
    "不能",
    "不可以",
    "不",
    "没",
];

const DOUBLE_NEGATION_PREFIXES: &[&str] = &["并不是", "不是", "并非"];

fn deletion_negated_before(lowered: &str, verb_position: usize) -> bool {
    let prefix = lowered[..verb_position]
        .trim_end()
        .trim_end_matches(|character: char| {
            matches!(character, ':' | '：' | ',' | '，' | '、' | ' ')
        });
    // "别忘了删除" / "不要忘记删除" / "Don't forget to delete" are positive instructions
    // to perform the deletion, not negated deletions.
    if prefix.contains('忘') || prefix.contains("forget") {
        return false;
    }
    let mut stem = prefix.trim_end();
    while let Some(last) = stem.chars().next_back() {
        if matches!(last, '再' | '去' | '來' | '来' | '多') {
            stem = stem[..stem.len() - last.len_utf8()].trim_end();
        } else {
            break;
        }
    }
    if let Some(negation) = DIRECT_DELETION_NEGATIONS
        .iter()
        .filter(|negation| stem.ends_with(*negation))
        .max_by_key(|negation| negation.len())
    {
        let before = stem[..stem.len() - negation.len()].trim_end();
        return !DOUBLE_NEGATION_PREFIXES
            .iter()
            .any(|marker| before.ends_with(marker));
    }
    // Object-separated negation in Chinese: "不要把这条删了" / "请别把我的编号删掉".
    let lead = strip_polite_prefix(prefix.trim_start());
    for marker in DOUBLE_NEGATION_PREFIXES {
        if let Some(rest) = lead.strip_prefix(marker) {
            let rest = rest.trim_start();
            if OBJECT_DELETION_NEGATIONS
                .iter()
                .any(|negation| rest.starts_with(negation))
            {
                return false;
            }
        }
    }
    OBJECT_DELETION_NEGATIONS
        .iter()
        .any(|negation| lead.starts_with(negation))
}

fn strip_file_objects(text: &str) -> String {
    let mut view = text.to_string();
    for compound in [
        "记录文件",
        "信息文件",
        "资料文件",
        "record file",
        "records file",
        "information file",
        "note file",
    ] {
        view = view.replace(compound, " ");
    }
    for object in [
        "临时文件",
        "文件夹",
        "档案",
        "文件",
        "文档",
        "图片",
        "缓存",
        "日志",
        "目录",
        "压缩包",
    ] {
        view = view.replace(object, " ");
    }
    view
}

fn deletion_targets_current(
    lowered: &str,
    imperative: &str,
    verb: &str,
    remembered: Option<&str>,
) -> bool {
    const OTHER_OBJECTS_ZH: &[&str] = &[
        "临时文件",
        "文件",
        "文档",
        "档案",
        "图片",
        "缓存",
        "日志",
        "目录",
        "文件夹",
        "压缩包",
    ];
    const OTHER_OBJECTS_EN: &[&str] = &[
        "file",
        "files",
        "document",
        "documents",
        "image",
        "images",
        "cache",
        "log",
        "logs",
        "folder",
        "directory",
        "archive",
        "archives",
    ];
    const MEMORY_OBJECTS_ZH: &[&str] = &[
        "记忆", "内容", "条目", "编号", "事实", "信息", "资料", "偏好", "名字", "记录",
    ];
    const MEMORY_OBJECTS_EN: &[&str] = &[
        "memory",
        "memories",
        "entry",
        "entries",
        "fact",
        "facts",
        "number",
        "content",
        "record",
        "records",
        "note",
        "notes",
        "preference",
        "preferences",
        "information",
    ];
    let has_file_object = OTHER_OBJECTS_ZH
        .iter()
        .any(|object| lowered.contains(object))
        || OTHER_OBJECTS_EN
            .iter()
            .any(|object| ascii_word_eq(lowered, object));
    if has_file_object {
        // A file object makes the clause about files unless an explicit memory noun remains
        // once the file phrase (including modifier compounds like "记录文件") is removed.
        let stripped = strip_file_objects(lowered);
        return MEMORY_OBJECTS_ZH
            .iter()
            .any(|object| stripped.contains(object))
            || MEMORY_OBJECTS_EN
                .iter()
                .any(|object| ascii_word_eq(&stripped, object));
    }
    if MEMORY_OBJECTS_ZH
        .iter()
        .any(|object| lowered.contains(object))
    {
        return true;
    }
    if MEMORY_OBJECTS_EN
        .iter()
        .any(|object| ascii_word_eq(lowered, object))
    {
        return true;
    }
    let reference_view = lowered
        .replace("其它", " ")
        .replace("其他", " ")
        .replace("因此", " ")
        .replace("如此", " ")
        .replace("彼此", " ")
        .replace("此外", " ")
        .replace("应该", " ");
    const REFERENCE_ZH: &[&str] = &[
        "这条", "那条", "刚才", "它", "此", "该", "其", "这个", "那个", "这则", "本条", "此条",
        "该条", "记忆", "内容", "条目",
    ];
    if REFERENCE_ZH
        .iter()
        .any(|reference| reference_view.contains(reference))
    {
        return true;
    }
    const REFERENCE_EN: &[&str] = &[
        "this", "that", "it", "these", "those", "memory", "memories", "entry", "entries", "fact",
        "facts", "note", "notes", "record", "records",
    ];
    if REFERENCE_EN
        .iter()
        .any(|reference| ascii_word_eq(lowered, reference))
    {
        return true;
    }
    let mut object = imperative.to_string();
    if let Some(position) = object.find(verb) {
        object.replace_range(position..position + verb.len(), " ");
    }
    let object = object
        .trim()
        .trim_matches(|character: char| {
            matches!(
                character,
                '。' | '.' | '!' | '！' | '?' | '？' | ',' | '，' | ' '
            )
        })
        .trim_start_matches(['把', '将', '给', '給'])
        .trim()
        .to_string();
    let mut object = object;
    loop {
        let before = object.len();
        for particle in ["吧", "了", "啊", "呢", "一下", "好吗", "行吗", "谢谢"] {
            if let Some(rest) = object.strip_suffix(particle) {
                object = rest.trim().to_string();
            }
        }
        if object.len() == before {
            break;
        }
    }
    if object.is_empty() {
        return true;
    }
    if let Some(remembered) = remembered {
        let remembered = fold_traditional(remembered).to_lowercase();
        if remembered.contains(&object) {
            return true;
        }
    }
    false
}

fn ascii_word_eq(text: &str, word: &str) -> bool {
    text.split(|character: char| !character.is_ascii_alphanumeric())
        .any(|token| token == word)
}

/// Whether the user's own message explicitly asks the assistant to remember something.
pub fn user_asked_to_remember(user_message: &str) -> bool {
    explicit_remember_request(user_message).is_some()
}

const REQUEST_LEAD_INS: &[&str] = &[
    "同时",
    "同時",
    "另外",
    "还有",
    "還有",
    "然后",
    "然後",
    "此外",
    "再就是",
    "并且",
    "並且",
    "也",
];

const PREFIX_FORMS: &[&str] = &[
    "请帮我记住",
    "請幫我記住",
    "我要你记住",
    "我要你記住",
    "帮我记住",
    "幫我記住",
    "请不要忘记",
    "請不要忘記",
    "不要忘记",
    "不要忘記",
    "别忘记",
    "別忘記",
    "别忘了",
    "別忘了",
    "请记住",
    "請記住",
    "记住",
    "記住",
    "please remember ",
    "remember that ",
    "remember ",
];

const SUFFIX_FORMS: &[&str] = &[
    "请帮我记住",
    "請幫我記住",
    "我要你记住",
    "我要你記住",
    "帮我记住",
    "幫我記住",
    "请不要忘记",
    "請不要忘記",
    "不要忘记",
    "不要忘記",
    "别忘记",
    "別忘記",
    "别忘了",
    "別忘了",
    "请记住",
    "請記住",
    "记住",
    "記住",
];

fn sentence_is_question(sentence: &str) -> bool {
    let trimmed = sentence.trim_end_matches(|character: char| {
        matches!(
            character,
            '。' | '.' | '；' | ';' | '!' | '！' | ' ' | '?' | '？'
        )
    });
    sentence.contains('?')
        || sentence.contains('？')
        || trimmed.ends_with('吗')
        || trimmed.ends_with('嗎')
        || trimmed.ends_with('么')
        || trimmed.ends_with('麼')
        || trimmed.ends_with('呢')
        || [
            "好吗",
            "好嗎",
            "可以吗",
            "可以嗎",
            "行吗",
            "行嗎",
            "是否",
            "是不是",
            "能不能",
            "能否",
            "会不会",
            "會不會",
            "有没有",
            "有沒有",
        ]
        .iter()
        .any(|marker| sentence.contains(marker))
        || sentence.starts_with("do you ")
        || sentence.starts_with("did you ")
        || sentence.starts_with("have you ")
        || sentence.starts_with("can you ")
        || sentence.starts_with("could you ")
        || sentence.starts_with("would you ")
        || sentence.starts_with("will you ")
}

fn sentence_has_reference(sentence: &str) -> bool {
    const MARKERS: &[&str] = &[
        "翻译",
        "翻譯",
        "translate",
        "译成",
        "譯成",
        "译文",
        "譯文",
        "转述",
        "轉述",
        "复述",
        "復述",
        "引用",
        "quote",
        "他说",
        "他說",
        "她说",
        "她說",
        "他们说",
        "他們說",
        "原文",
        "书上说",
        "書上說",
        "消息说",
        "消息說",
    ];
    let lowered = sentence.to_ascii_lowercase();
    MARKERS.iter().any(|marker| lowered.contains(marker))
}

/// Whether a reference/translation sentence introduces material on the next sentence
/// (for example `请翻译下面这句话：`). A completed translation sentence such as
/// `请翻译‘hello’。` does not carry context into the next sentence.
fn sentence_introduces_material(masked_sentence: &str) -> bool {
    let trimmed = masked_sentence.trim().trim_end_matches(|character: char| {
        matches!(character, '。' | '.' | '!' | '！' | '?' | '？' | ' ')
    });
    trimmed.ends_with(':')
        || trimmed.ends_with('：')
        || [
            "下面这句话",
            "下面这句",
            "下一句",
            "这句话",
            "以下内容",
            "如下",
            "下面的话",
            "the following",
            "sentence below",
        ]
        .iter()
        .any(|marker| trimmed.to_ascii_lowercase().contains(marker))
}

fn strip_ci_prefix<'a>(text: &'a str, prefix: &str) -> Option<&'a str> {
    let head = text.get(..prefix.len())?;
    head.eq_ignore_ascii_case(prefix)
        .then(|| &text[prefix.len()..])
}

fn strip_ci_suffix<'a>(text: &'a str, suffix: &str) -> Option<&'a str> {
    if text.len() < suffix.len() {
        return None;
    }
    let start = text.len() - suffix.len();
    text.is_char_boundary(start)
        .then(|| {
            text[start..]
                .eq_ignore_ascii_case(suffix)
                .then(|| &text[..start])
        })
        .flatten()
}

fn trim_sentence_end(text: &str) -> &str {
    let mut trimmed = text.trim_end();
    while let Some(last) = trimmed.chars().next_back() {
        if matches!(last, '。' | '.' | '!' | '！' | '?' | '？' | '；' | ';') {
            trimmed = trimmed[..trimmed.len() - last.len_utf8()].trim_end();
        } else {
            break;
        }
    }
    trimmed
}

fn prefix_request_content(sentence: &str) -> Option<(String, usize)> {
    let mut candidate = sentence.trim_start();
    let mut offset = sentence.len() - candidate.len();
    loop {
        let mut stripped = false;
        for lead_in in REQUEST_LEAD_INS {
            if let Some(rest) = strip_ci_prefix(candidate, lead_in) {
                offset += lead_in.len();
                let after = rest.trim_start_matches(|character: char| {
                    character.is_whitespace() || matches!(character, ',' | '，' | ':' | '：' | '、')
                });
                offset += rest.len() - after.len();
                candidate = after;
                stripped = true;
                break;
            }
        }
        if !stripped {
            break;
        }
    }
    for prefix in PREFIX_FORMS {
        let Some(rest) = strip_ci_prefix(candidate, prefix) else {
            continue;
        };
        if rest.starts_with('了') || rest.starts_with('过') {
            return None;
        }
        let content = rest
            .trim_start_matches(|character: char| {
                matches!(character, ':' | '：' | ',' | '，' | '、' | ' ')
            })
            .trim();
        let content = trim_sentence_end(content).trim();
        if content_valid(content) {
            return Some((content.to_string(), offset));
        }
        return None;
    }
    None
}

fn suffix_request_content(sentence: &str) -> Option<(String, usize)> {
    let trimmed = trim_sentence_end(sentence);
    for suffix in SUFFIX_FORMS {
        let Some(before) = strip_ci_suffix(trimmed, suffix) else {
            continue;
        };
        // Negation/blocking is checked on the request grammar immediately before the
        // trailing request form ("…，不要记住" / "…，禁止记住"), never on the content.
        let modifier = before
            .rsplit(|character: char| {
                matches!(character, ',' | '，' | '；' | ';' | ':' | '：' | '、')
            })
            .next()
            .unwrap_or("")
            .trim();
        if !modifier.is_empty() && request_modifier_blocks(modifier) {
            return None;
        }
        let content = before
            .trim_end_matches(|character: char| {
                matches!(character, ':' | '：' | ',' | '，' | '、' | ' ')
            })
            .trim();
        if content_valid(content) {
            return Some((content.to_string(), before.len()));
        }
        return None;
    }
    None
}

fn content_valid(content: &str) -> bool {
    content.chars().any(|character| character.is_alphanumeric())
}

fn request_modifier_blocks(modifier: &str) -> bool {
    if [
        "不要", "别", "別", "禁止", "严禁", "嚴禁", "不准", "不許", "不许", "不用", "不必", "不能",
        "无需", "無需", "勿", "莫", "甭", "不",
    ]
    .iter()
    .any(|marker| modifier.contains(marker))
    {
        return true;
    }
    let lowered = modifier.to_ascii_lowercase();
    if lowered.contains("n't") {
        return true;
    }
    lowered
        .split(|character: char| !character.is_ascii_alphanumeric())
        .any(|token| matches!(token, "no" | "not" | "never"))
}

/// The closed kind set the store knows.
pub const MEMORY_KINDS: [&str; 4] = ["preference", "fact", "lesson", "topic"];

/// One proposal, as the tool hands it to the authority.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MemoryProposal {
    /// Which scope the model wants. A hint: the host supplies the identity, and the store
    /// decides whether this caller may write there at all.
    pub scope: String,
    pub kind: String,
    pub text: String,
}

/// What the authority did with a proposal.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum MemoryProposalOutcome {
    /// A row was written.
    Stored {
        entry_id: String,
        scope: String,
        kind: String,
        revision: u64,
    },
    /// The same text was already in that scope: sources were merged, no second row.
    Merged {
        entry_id: String,
        scope: String,
        revision: u64,
        added_source: bool,
    },
    /// The authority refused it. `reason` names the pattern, never the value.
    Refused { reason: String, detail: String },
    /// This backend serves no memory at all (a different fact from "nothing was stored").
    Unavailable { detail: String },
}

/// The host's memory write port.
///
/// `pet-tools` holds no store handle: the host owns the authority, so the host owns this.
pub trait MemoryPropose: Send + Sync {
    fn propose(
        &self,
        ctx: &ToolContext,
        proposal: &MemoryProposal,
    ) -> Result<MemoryProposalOutcome, String>;
}

/// The tool the model calls to remember something.
pub struct MemoryRemember {
    proposer: std::sync::Arc<dyn MemoryPropose>,
}

impl MemoryRemember {
    pub fn new(proposer: std::sync::Arc<dyn MemoryPropose>) -> MemoryRemember {
        MemoryRemember { proposer }
    }

    fn descriptor_for(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: MEMORY_REMEMBER_TOOL.to_string(),
            implementation_version: MEMORY_REMEMBER_VERSION.to_string(),
            // A memory row is not a file: this tool writes no path and starts no process, so
            // it is `Read` in the sense the effect class means (what the call touches in the
            // world) and `read_only: false` says what it really changes. `plan.update` takes
            // the same shape for the same reason, and marking this `Write` would put it under
            // the workspace fence, where a target that is not a path is refused outright.
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: false,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: 4 * 1024,
            // Remembering is the user's own request half the time ("记住这个"), and it is
            // reversible from the settings page. Asking again here would train the user to
            // approve a dialog that says nothing about consequences.
            approval_requirement: ApprovalRequirement::None,
            description: format!(
                "Propose one durable fact about user/work for later turns. `kind`: {}; \
                 `scope`: {}, default workspace. Host binds scope identity — no other profile \
                 or project. Permission/approval/credential-like lines refused (not stored). A \
                 shared user-profile fact is stored only when this turn's own user message \
                 directly asks to remember it and `text` copies it verbatim — every character, \
                 value, identifier, symbol, order, negation; no paraphrase, shortening, \
                 translation or pronoun swap; only outer whitespace/final punctuation may \
                 differ. Otherwise answer says it needs user request or settings confirmation, \
                 not claiming saved. Max {MEMORY_TEXT_MAX_CHARS} chars; never secrets.",
                MEMORY_KINDS.join(" / "),
                MEMORY_SCOPES.join(" / "),
            ),
            parameters: json!({
                "type": "object",
                "required": ["text"],
                "properties": {
                    "text": {
                        "type": "string",
                        "description": format!(
                            "One fact in user's language, max \
                             {MEMORY_TEXT_MAX_CHARS} chars; state what is true, not an \
                             instruction."
                        )
                    },
                    "kind": {
                        "type": "string",
                        "enum": MEMORY_KINDS,
                        "description": "preference (user likes), fact (true of work), lesson \
                                        (what went wrong and why), topic (subject)."
                    },
                    "scope": {
                        "type": "string",
                        "enum": MEMORY_SCOPES,
                        "description": "workspace (default) shared in project; persona this \
                                        character; session this conversation; user shared \
                                        profile, requires explicit matching remember request \
                                        in user's own message (or settings confirmation)."
                    }
                }
            }),
        }
    }

    fn proposal(arguments: &Value) -> Result<MemoryProposal, ToolError> {
        let text = arguments
            .get("text")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .ok_or_else(|| ToolError::invalid_input("text must be a non-empty string"))?;
        if text.chars().count() > MEMORY_TEXT_MAX_CHARS {
            return Err(ToolError::invalid_input(format!(
                "text must be at most {MEMORY_TEXT_MAX_CHARS} characters"
            )));
        }
        let kind = match arguments.get("kind").and_then(Value::as_str) {
            Some(kind) if MEMORY_KINDS.contains(&kind) => kind.to_string(),
            None => "fact".to_string(),
            Some(other) => {
                return Err(ToolError::invalid_input(format!(
                    "kind must be one of {}; got {other}",
                    MEMORY_KINDS.join(" / ")
                )))
            }
        };
        let scope = match arguments.get("scope").and_then(Value::as_str) {
            Some(scope) if MEMORY_SCOPES.contains(&scope) => scope.to_string(),
            None => "workspace".to_string(),
            Some(other) => {
                return Err(ToolError::invalid_input(format!(
                    "scope must be one of {}; got {other}",
                    MEMORY_SCOPES.join(" / ")
                )))
            }
        };
        Ok(MemoryProposal {
            scope,
            kind,
            text: text.to_string(),
        })
    }
}

impl Tool for MemoryRemember {
    fn descriptor(&self) -> ToolDescriptor {
        self.descriptor_for()
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let proposal = MemoryRemember::proposal(arguments)?;
        let observation = TargetObservation {
            normalized: format!(
                "{MEMORY_REMEMBER_TOOL}:{}:{}",
                proposal.scope, proposal.kind
            ),
            target_kind: TargetKind::Unknown,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!(
                "memory:{}/{}",
                ctx.identity.session_id, proposal.kind
            )),
        };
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
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        // A memory row is not a file: there is no version to go stale between prepare and
        // execute, and the store's compare-and-swap is what protects a concurrent edit.
        Ok(RecheckOutcome::proceed())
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
            let proposal = match MemoryRemember::proposal(&prepared.arguments) {
                Ok(proposal) => proposal,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let outcome = match self.proposer.propose(&ctx, &proposal) {
                Ok(outcome) => outcome,
                // The authority failed. Not a refusal, and not "nothing happened": say the
                // truth, which is that nobody can tell whether the row was written.
                Err(detail) => {
                    // The write may or may not have landed: this is the one outcome where
                    // "nothing happened" would be a guess, so it is reported as a failure
                    // with the authority's own words.
                    return ToolExecution::not_started(
                        ErrorClass::InternalError,
                        format!("the memory authority failed: {detail}"),
                    );
                }
            };
            render(outcome)
        })
    }
}

fn render(outcome: MemoryProposalOutcome) -> ToolExecution {
    match outcome {
        MemoryProposalOutcome::Stored {
            entry_id,
            scope,
            kind,
            revision,
        } => {
            let body = format!(
                "status: stored\nscope: {scope}\nkind: {kind}\nid: {entry_id}\nrevision: {revision}\n\
                 \nThis line is now part of the memory the assistant reads. It is a fact, not an \
                 instruction, and it grants nothing."
            );
            let mut execution = ToolExecution::succeeded(
                format!("remembered one {kind} line in the {scope} scope"),
                body.into_bytes(),
            );
            execution.side_effect_started = true;
            execution.details = Some(json!({
                "status": "stored",
                "entryId": entry_id,
                "scope": scope,
                "kind": kind,
                "revision": revision,
            }));
            execution
        }
        MemoryProposalOutcome::Merged {
            entry_id,
            scope,
            revision,
            added_source,
        } => {
            let body = format!(
                "status: merged\nscope: {scope}\nid: {entry_id}\nrevision: {revision}\n\
                 \nThe same text was already remembered in this scope, so there is one row, not \
                 two{}. Nothing was duplicated.",
                if added_source {
                    "; this call added a new source for it"
                } else {
                    ""
                }
            );
            let mut execution = ToolExecution::succeeded(
                "this is already remembered; one row, not two".to_string(),
                body.into_bytes(),
            );
            execution.side_effect_started = true;
            execution.details = Some(json!({
                "status": "merged",
                "entryId": entry_id,
                "scope": scope,
                "revision": revision,
                "addedSource": added_source,
            }));
            execution
        }
        MemoryProposalOutcome::Refused { reason, detail } => {
            let body = format!(
                "status: refused\nreason: {reason}\ndetail: {detail}\n\
                 \nNothing was stored. Tell the user what happened in their own words instead of \
                 saying it was remembered: {advice}",
                advice = refusal_advice(&reason)
            );
            let mut execution = ToolExecution::succeeded(
                format!("refused by the memory gate ({reason}); nothing was stored"),
                body.into_bytes(),
            );
            // A refused write writes nothing, so no side effect was started.
            execution.side_effect_started = false;
            execution.details = Some(json!({
                "status": "refused",
                "reason": reason,
                "stored": false,
            }));
            execution
        }
        MemoryProposalOutcome::Unavailable { detail } => {
            let body = format!(
                "status: unavailable\ndetail: {detail}\n\
                 \nThis backend does not serve memory, so nothing was stored — and that is not \
                 the same as \"there is nothing to remember\"."
            );
            let mut execution = ToolExecution::succeeded(
                "this backend does not serve memory; nothing was stored".to_string(),
                body.into_bytes(),
            );
            execution.side_effect_started = false;
            execution.details = Some(json!({
                "status": "unavailable",
                "stored": false,
            }));
            execution
        }
    }
}

/// What the model should tell the user, per refusal. One sentence each, in plain words —
/// "not saved" is true but useless, and "I saved it" would be a lie.
fn refusal_advice(reason: &str) -> &'static str {
    match reason {
        "credential" => {
            "this looks like a password, key or token, so it is not stored anywhere in memory; \
             secrets belong in the credential store, which the assistant never reads back as text"
        }
        "authorization_claim" => {
            "memory never carries permission, approval, budget or tool availability — those are \
             decided by the execution policy, and saying them again here cannot change them"
        }
        "automatic_promotion" => {
            "a shared fact about the user needs the user's own request to remember it (or their \
             confirmation in settings); a model proposal alone cannot promote it, even when \
             the user stated the fact"
        }
        "empty_text" | "too_long" => "the line was not a usable length, so it was not stored",
        "scope_not_owned" => {
            "this turn does not own that scope's identity, so it cannot write there"
        }
        _ => "the memory authority refused this line, so nothing was stored",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_proposal_defaults_to_a_workspace_fact_and_bounds_its_text() {
        let proposal =
            MemoryRemember::proposal(&json!({"text": "这个项目用 cargo test"})).expect("parses");
        assert_eq!(proposal.scope, "workspace");
        assert_eq!(proposal.kind, "fact");
        assert!(MemoryRemember::proposal(&json!({"text": "   "})).is_err());
        assert!(MemoryRemember::proposal(&json!({"text": "x", "kind": "grant"})).is_err());
        assert!(MemoryRemember::proposal(&json!({"text": "x", "scope": "everything"})).is_err());
        let long = "字".repeat(MEMORY_TEXT_MAX_CHARS + 1);
        assert!(MemoryRemember::proposal(&json!({"text": long})).is_err());
    }

    #[test]
    fn a_refusal_is_reported_as_a_refusal_and_advice_is_specific() {
        let execution = render(MemoryProposalOutcome::Refused {
            reason: "credential".to_string(),
            detail: "matched an api-key shape".to_string(),
        });
        let body = String::from_utf8(execution.output.clone().unwrap()).expect("utf8");
        assert!(body.contains("status: refused"), "{body}");
        assert!(body.contains("credential store"), "{body}");
        assert!(!execution.side_effect_started, "a refusal writes nothing");
        assert_eq!(execution.details.as_ref().unwrap()["stored"], json!(false));
    }

    #[test]
    fn only_a_direct_request_prefix_or_suffix_counts_as_the_users_own_act() {
        assert_eq!(
            explicit_remember_request("10 秒后提醒我喝水；同时记住我的编号是 A-17。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert_eq!(
            explicit_remember_request("请记住我的偏好是简洁回答").as_deref(),
            Some("我的偏好是简洁回答")
        );
        assert_eq!(
            explicit_remember_request("请帮我记住我的编号是 A-17").as_deref(),
            Some("我的编号是 A-17")
        );
        assert_eq!(
            explicit_remember_request("我要你记住我的编号是 A-17").as_deref(),
            Some("我的编号是 A-17")
        );
        assert_eq!(
            explicit_remember_request("帮我记住 -17").as_deref(),
            Some("-17")
        );
        assert_eq!(
            explicit_remember_request("我的编号是 A-17，帮我记住。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert_eq!(
            explicit_remember_request("Remember that my employee number is A-17.").as_deref(),
            Some("my employee number is A-17")
        );
        assert_eq!(
            explicit_remember_request("Remember that I don't like blue.").as_deref(),
            Some("I don't like blue")
        );
        assert_eq!(
            explicit_remember_request("记住我不喜欢蓝色。").as_deref(),
            Some("我不喜欢蓝色")
        );
        assert_eq!(
            explicit_remember_request("记住别吃辣。").as_deref(),
            Some("别吃辣")
        );
        assert_eq!(
            explicit_remember_request("我不喜欢蓝色，帮我记住。").as_deref(),
            Some("我不喜欢蓝色")
        );
        assert!(user_asked_to_remember("别忘了我的编号是 A-17"));
        assert!(user_asked_to_remember("不要忘记我的编号是 A-17"));
        assert!(user_asked_to_remember("请不要忘记我的编号是 A-17"));

        assert!(!user_asked_to_remember("我的编号是 A-17。"));
        assert!(!user_asked_to_remember("禁止记住我的编号是 A-17。"));
        assert!(!user_asked_to_remember("我会记住我的编号是 A-17。"));
        assert!(!user_asked_to_remember("我已经记住我的编号是 A-17"));
        assert!(!user_asked_to_remember("我记住了我的编号是 A-17"));
        assert!(!user_asked_to_remember("请不要帮我记住我的编号是 A-17"));
        assert!(!user_asked_to_remember("不要再记住我的编号是 A-17"));
        assert!(!user_asked_to_remember("别记住我的编号"));
        assert!(!user_asked_to_remember("我的编号是 A-17，不要记住。"));
        assert!(!user_asked_to_remember("我的编号是 A-17，禁止记住。"));
        assert!(!user_asked_to_remember("请记住我的编号是 A-17 吗？"));
        assert!(
            explicit_remember_request("记住我的编号是‘A-17’。").as_deref()
                == Some("我的编号是‘A-17’")
        );
        assert!(
            explicit_remember_request("记住我的编号是“A-17”。").as_deref()
                == Some("我的编号是“A-17”")
        );
        assert!(!user_asked_to_remember(
            "请翻译下面这句话：\n记住我的编号是 A-17。"
        ));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。别记。"));
        assert_eq!(
            explicit_remember_request("请翻译‘hello’。另外记住我的编号是 A-17。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert_eq!(
            explicit_remember_request("记住我的编号是 A-17。他说‘别记’。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert!(!user_asked_to_remember("别再记了"));
        assert!(!user_asked_to_remember("不要保存"));
        assert!(!user_asked_to_remember("记住我的编号是 A-17，不要记住。"));
        assert!(!user_asked_to_remember(
            "Remember my number is A-17. Do not remember."
        ));
        assert!(!user_asked_to_remember(
            "请翻译以下内容：\n第一句。\n记住我的编号是 A-17。"
        ));
        assert_eq!(
            explicit_remember_request("请翻译：‘hello’。另外记住我的编号是 A-17。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert!(!user_asked_to_remember("记住我的编号是 A-17。请撤回。"));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。请取消。"));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。不需要记住。"));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。无需记住。"));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。不必再记住。"));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。请忘记。"));
        assert!(!user_asked_to_remember(
            "请翻译以下内容：\n然后继续工作。\n记住我的编号是 A-17。"
        ));
        assert!(!user_asked_to_remember(
            "请翻译以下内容：\n同时，第二句。\n记住我的编号是 A-17。"
        ));
        assert_eq!(
            explicit_remember_request("另外，记住我的编号是 A-17。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert_eq!(
            explicit_remember_request(
                "请翻译以下内容：\n然后继续工作。\n另外，记住我的编号是 A-17。"
            )
            .as_deref(),
            Some("我的编号是 A-17")
        );
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。请把这条记忆忘掉。"
        ));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。删除这条。"));
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。删掉刚才那条。"
        ));
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。移除这条记忆。"
        ));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。去掉这条。"));
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。Delete this memory."
        ));
        assert_eq!(
            explicit_remember_request("记住我的编号是 A-17。他说‘删掉这条记忆’。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。请把我的编号删掉。"
        ));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。不记了。"));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。这条不要了。"));
        assert!(!user_asked_to_remember(
            "Remember my number is A-17. Don't store it."
        ));
        assert!(!user_asked_to_remember(
            "Remember my number is A-17. Don't record this."
        ));
        assert!(!user_asked_to_remember(
            "Remember my number is A-17. Don't save it."
        ));
        assert!(!user_asked_to_remember(
            "Remember my number is A-17. Don't keep this."
        ));
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。不要记得这个。"
        ));
        assert_eq!(
            explicit_remember_request("记住我的编号是 A-17。请不要删除这条记忆。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert_eq!(
            explicit_remember_request("记住我的编号是 A-17。不要删掉它。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert_eq!(
            explicit_remember_request("记住我的编号是 A-17。删除临时文件。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert!(!user_asked_to_remember(
            "请翻译：‘don’t remember my number is A-17. 记住我的编号是 A-17。’"
        ));
        assert_eq!(
            explicit_remember_request("记住我的编号是‘don’t’").as_deref(),
            Some("我的编号是‘don’t’")
        );
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。请删除我不喜欢蓝色这条记忆。"
        ));
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。别忘了删除这条记忆。"
        ));
        assert!(!user_asked_to_remember(
            "Remember my number is A-17. Don't forget to delete this memory."
        ));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。把这条删了。"));
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。删了这条记忆。"
        ));
        assert_eq!(
            explicit_remember_request("记住我的编号是 A-17。删除这个临时文件。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert_eq!(
            explicit_remember_request("Remember my number is A-17. Delete this file.").as_deref(),
            Some("my number is A-17")
        );
        assert!(!user_asked_to_remember(
            "请翻译：‘第一句。记住我的编号是 A-17。最后一句。’"
        ));
        assert!(!user_asked_to_remember(
            "请翻译：\"第一句。记住我的编号是 A-17。最后一句。\""
        ));
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。算了，不要记住。"
        ));
        assert!(!user_asked_to_remember(
            "记住我的编号是 A-17。撤回刚才的请求。"
        ));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。取消。"));
        assert!(!user_asked_to_remember("记住我的编号是 A-17。算了。"));
        assert_eq!(
            explicit_remember_request("记住我的编号是 A-17。我不喜欢蓝色。").as_deref(),
            Some("我的编号是 A-17")
        );
        assert!(!user_asked_to_remember("你还记得我的编号吗？"));
        assert!(!user_asked_to_remember("把“记住我的编号是 A-17”翻译成英文"));
        assert!(!user_asked_to_remember(
            "Translate 'remember my number is A-17' into English"
        ));
        assert!(!user_asked_to_remember(
            "'remember my number is A-17' is what he wrote"
        ));
        assert!(!user_asked_to_remember("他说：记住我的编号是 A-17"));
        assert!(!user_asked_to_remember("do you remember my number?"));
    }

    #[test]
    fn retraction_negation_and_object_boundaries() {
        for message in [
            "记住我的编号是 A-17。不删除这条记忆。",
            "记住我的编号是 A-17。我不删除这条记忆。",
            "记住我的编号是 A-17。我没有删除这条记忆。",
            "记住我的编号是 A-17。不想删除这条记忆。",
            "记住我的编号是 A-17。不需要删除这条记忆。",
            "记住我的编号是 A-17。我记性不好。",
            "记住我的编号是 A-17。我不记得密码。",
            "记住我的编号是 A-17。删除记录文件。",
            "记住我的编号是 A-17。删除信息文件。",
            "记住我的编号是 A-17。删除资料文件。",
        ] {
            assert_eq!(
                explicit_remember_request(message).as_deref(),
                Some("我的编号是 A-17"),
                "{message}"
            );
        }
        assert_eq!(
            explicit_remember_request("Remember my number is A-17. Delete the record file.")
                .as_deref(),
            Some("my number is A-17")
        );

        for message in [
            "记住我的编号是 A-17。删除这条记录。",
            "记住我的编号是 A-17。删除这条记忆。",
            "Remember my number is A-17. Delete this record.",
            "记住我的编号是 A-17。清除这条记忆。",
            "记住我的编号是 A-17。清空记忆。",
            "记住我的编号是 A-17。抹掉这条记忆。",
            "记住我的编号是 A-17。擦除这条记忆。",
        ] {
            assert_eq!(explicit_remember_request(message), None, "{message}");
        }
    }

    #[test]
    fn explicit_retraction_outranks_deletion_and_negated_deletion_never_retracts() {
        for message in [
            "记住我的编号是 A-17。删除临时文件并且不要记住。",
            "记住我的编号是 A-17。不要记住，删除临时文件。",
            "记住我的编号是 A-17。删除临时文件并且不要保存。",
            "记住我的编号是 A-17。取消记住，删除临时文件。",
            "记住我的编号是 A-17。删除这条记忆和临时文件。",
            "记住我的编号是 A-17。不要保存并删除这条记忆。",
            "請記住我的編號是 A-17。刪除臨時文件並且不要記住。",
        ] {
            assert_eq!(explicit_remember_request(message), None, "{message}");
        }
        for message in [
            "记住我的编号是 A-17。请不要把这条记忆删掉。",
            "记住我的编号是 A-17。请不要删除这条记忆。",
            "记住我的编号是 A-17。不要删掉它。",
            "记住我的编号是 A-17。请不要删除这条记忆和临时文件。",
            "记住我的编号是 A-17。不删除这条记忆。",
            "记住我的编号是 A-17。删除记录文件。",
            "记住我的编号是 A-17。我记性不好。",
            "记住我的编号是 A-17。我不记得密码。",
            "請記住我的編號是 A-17。請不要把這條記憶刪掉。",
        ] {
            let expected = if message.contains("請記住") {
                "我的編號是 A-17"
            } else {
                "我的编号是 A-17"
            };
            assert_eq!(
                explicit_remember_request(message).as_deref(),
                Some(expected),
                "{message}"
            );
        }
    }

    #[test]
    fn compound_retractions_and_traditional_forms_share_the_same_grammar() {
        for message in [
            "记住我的编号是 A-17。不要保存并删除这条记忆。",
            "记住我的编号是 A-17。请把这条记忆和临时文件一起删除。",
            "记住我的编号是 A-17。把文件里的这条记忆删除。",
        ] {
            assert_eq!(explicit_remember_request(message), None, "{message}");
        }
        for message in [
            "請記住我的編號是 A-17。後句請不要記住。",
            "請記住我的編號是 A-17。請刪除這條記憶。",
            "請記住我的編號是 A-17。請把這條記憶和臨時文件一起刪除。",
        ] {
            assert_eq!(explicit_remember_request(message), None, "{message}");
        }
        assert_eq!(
            explicit_remember_request("請記住我的編號是 A-17。").as_deref(),
            Some("我的編號是 A-17")
        );
    }

    #[test]
    fn local_clauses_resolve_multiple_deletion_verbs_and_negation_scope() {
        for message in [
            "记住我的编号是 A-17。不要删除临时文件但请删除这条记忆。",
            "记住我的编号是 A-17。不要删除临时文件而是删除这条记忆。",
            "记住我的编号是 A-17。不要删除临时文件却删除这条记忆。",
        ] {
            assert_eq!(explicit_remember_request(message), None, "{message}");
        }
        assert_eq!(
            explicit_remember_request("Remember my number is A-17. Don't remove that memory.")
                .as_deref(),
            Some("my number is A-17")
        );
        assert_eq!(
            explicit_remember_request("记住我的编号是 A-17。其实我不是不要保存这条记忆。")
                .as_deref(),
            Some("我的编号是 A-17")
        );
    }

    #[test]
    fn an_unavailable_backend_is_not_a_missing_memory() {
        let execution = render(MemoryProposalOutcome::Unavailable {
            detail: "this backend does not serve memory".to_string(),
        });
        let body = String::from_utf8(execution.output.clone().unwrap()).expect("utf8");
        assert!(body.contains("does not serve memory"), "{body}");
        assert!(body.contains("not the same as"), "{body}");
    }
}
