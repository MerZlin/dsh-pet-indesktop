//! `web.fetch` and `web.search`: the tools a product that says "联网" owes its users.
//!
//! The product's settings page and its copy both claimed a networking capability, and the
//! Harness tool table had no page reader and no search at all (B10) — a user could not tell
//! the difference between "the assistant can look things up" and "the assistant has been told
//! it can". The two tools here are the real thing, and three rules keep them honest:
//!
//! * **Every answer names where it came from.** A fetch reports the URL it was asked for, the
//!   URL the bytes actually came from (redirects are followed one hop at a time and the final
//!   one is what is recorded), the status, the content type, the digest of the bytes it read
//!   and how those bytes became text ([`EXTRACTION_HTML`] and friends). A reader that does not
//!   say which page it read is a paraphrasing machine.
//! * **Every bound that was hit is stated.** A body longer than the answer budget comes back
//!   cut, with `truncated.kind = "output_budget"` and the size it saw; a source that could not
//!   be read is reported as a failure *beside* the sources that could, never dropped and never
//!   turned into an empty page that reads like "this page was empty". A search only exists when
//!   the host declared a backend this build can speak (see [`SearchBackend`]), so an
//!   unconfigured search is **absent from the tool table** instead of being a switch that
//!   always refuses.
//! * **Nothing is reconciled here.** Several sources come back side by side, each with its own
//!   `sourceId` and citation; where they disagree, both answers are kept and the tool says so.
//!   Deciding which one is right is the model's job (with the user), not a merge step hidden in
//!   a tool.
//!
//! What this module deliberately does not do: no browser, no JavaScript, no cookie jar, no
//! credentials beyond the one API key the host named. A page that only renders its content with
//! script therefore yields the text that is in the HTML — and the answer says so through the
//! extraction method rather than pretending the page was empty.
//!
//! Two optional backends sit behind that default, both **off until the host declares them** and
//! both additive: a fourth search backend ([`SearchBackendKind::Deepseek`], appended to the
//! existing three, with a relevance floor because that backend answers "no match" with ten
//! low-scoring results) and a second *reader* for pages this machine could not fetch
//! ([`FetchFallback`]). The fallback is a separate declaration and its own setting: when it is
//! not declared the code path, the facts and the tool table are exactly what they were before,
//! and a page the service read says so (`via`, [`EXTRACTION_HOST_FETCH`]) instead of passing a
//! third party's text off as this machine's reading.
//!
//! A third form of the same tool is not a backend at all: a declaration carrying `via: "host"`
//! names an engine **the host searches itself** (`baidu`, `bing`, `duckduckgo` — the ones the
//! product reads out of a results page). This module then does no HTTP for it; it runs the
//! helper the host declared ([`crate::host_search`]) and reports that helper's typed answer —
//! `results` / `empty` / `blocked` / `parse_error` / `network_error` stay five different facts,
//! and the engine that actually answered is named. Without `via: "host"` those engines keep the
//! refusal they have always got.

use std::collections::BTreeMap;
use std::net::IpAddr;
#[cfg(test)]
use std::sync::Arc;
use std::time::Duration;

use encoding_rs::{Encoding, GB18030, REPLACEMENT, UTF_8};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{EffectClass, ErrorClass, RiskLevel, TargetKind, VersionState};
use pet_kernel::net::{private_address_reason, NetUrl};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::host::{HostSearch, SearchSource};
use crate::{build_prepared, failed_execution, operation_id, AnswerBudget};

/// The `SourceFact.error.kind` a hop carries when the address it lands on is this machine or
/// its local network, or when a declared local endpoint tries to redirect to another origin.
pub const REFUSED_PRIVATE: &str = "refused_private";

pub const WEB_FETCH_TOOL: &str = "web.fetch";
pub const WEB_SEARCH_TOOL: &str = "web.search";

/// Version 1 is the shape described in the module docs: one or more sources, each with its own
/// citation, extraction method and truncation fact.
pub const WEB_FETCH_VERSION: &str = "1";
pub const WEB_SEARCH_VERSION: &str = "1";

/// Sources one call may ask for. More than a handful is not "cross-checking", it is scraping.
pub const WEB_FETCH_MAX_URLS: usize = 4;

/// Redirect hops a single source may take. A chain longer than this is a loop or a trap; the
/// answer says "too many redirects" rather than following until the clock runs out.
pub const WEB_FETCH_MAX_REDIRECTS: usize = 5;

/// What one fetch may hand the model, across every source in the call.
pub const WEB_FETCH_ANSWER_BYTES: u64 =
    pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64;

/// The argument a call uses to read on inside a page it already started: a byte offset into the
/// **extracted text**, the same shape as `fs.read`'s `offset`. Without it a page longer than one
/// answer could only be truncated, never finished.
pub const WEB_FETCH_OFFSET_ARG: &str = "offset";

/// What is read from one response before the body is called "longer than this".
pub const WEB_FETCH_READ_LIMIT_BYTES: usize = 512 * 1024;

/// Wall clock for one call, including every redirect hop.
pub const WEB_FETCH_TIMEOUT_MS: u64 = 30_000;

/// Results one search may report.
pub const WEB_SEARCH_MAX_RESULTS: usize = 10;

pub const WEB_SEARCH_ANSWER_BYTES: u64 =
    pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64;

/// Room kept inside a `web.fetch` answer for the sentence that says where to continue.
///
/// It is not a second budget: it is part of the same page, taken up front so the tail can be
/// appended without pushing the body past the page limit.
const WEB_FETCH_TAIL_RESERVE_BYTES: usize = 640;

/// How much of one result's snippet is shown in the answer. A snippet is a teaser, not a page;
/// a backend that sends a 100 KB one must not be able to spend the whole answer on a single
/// result and delete the rest. The facts keep the snippet as the backend sent it.
pub const WEB_SEARCH_SNIPPET_CHARS: usize = 2 * 1024;
pub const WEB_SEARCH_TIMEOUT_MS: u64 = 30_000;

/// How the bytes became text. The name is part of the answer, so a change in the extractor is a
/// change the record shows: `html_text_v2` will not be mistaken for `html_text_v1`.
///
/// v2 keeps `<pre>` blocks verbatim (see [`html_to_text`]). The bump is not cosmetic: a page read
/// before and after this build is the same URL and a **different** body, and only the label lets
/// a later reader tell which extractor produced the bytes it is looking at.
pub const EXTRACTION_HTML: &str = "html_text_v2";
pub const EXTRACTION_PLAIN: &str = "plain_text";
pub const EXTRACTION_JSON: &str = "json_text";
/// A page read by an optional fetch service on this machine's behalf, not by this machine.
/// The name says so, so a reader can tell the two apart without reading the prose.
pub const EXTRACTION_HOST_FETCH: &str = "host_fetch_v1";

/// The service a fetch fallback call goes to, as the facts name it. One string, used by both
/// the fact (`via`) and the section the model reads.
pub const HOST_FETCH_VIA: &str = "deepseek.fetch";

/// Deadline for one fallback fetch. It is separate from [`WEB_FETCH_TIMEOUT_MS`] because the
/// measured worst case on this service was an upstream 404 that took 10.7 s: a deadline short
/// enough to "feel snappy" would report a timeout for a request the service did answer.
pub const HOST_FETCH_TIMEOUT_MS: u64 = 30_000;

/// Deadline for one **host-served** search (W11-WEBBRIDGE): the helper is a real process, so this
/// covers starting an interpreter as well as the engine's own answer. It stays below
/// [`WEB_SEARCH_TIMEOUT_MS`] on purpose — when the helper is slow, the answer should say the
/// helper was slow, not that the tool timed out.
pub const HOST_SEARCH_TIMEOUT_MS: u64 = 20_000;

/// The floor a declared helper deadline may not go under. Below a second the helper cannot even
/// start, and a declaration this build cannot honour is refused rather than silently raised.
pub const HOST_SEARCH_TIMEOUT_MIN_MS: u64 = 1_000;

/// The relevance floor for a backend that *scores* its results.
///
/// This exists because of one measured fact: DeepSeek's search has no "no results" shape — a
/// random-string query comes back `200` with ten results whose `rerank_score` sits in
/// 0.05–0.11 (`evidence/45/H0-DEEPSEEK-APP-API-PROBE-2026-11-16.md` §2.1). Deciding "nothing
/// matched" by `len(results) == 0` therefore reports ten junk links as ten answers. The floor
/// is applied **only** to a backend whose results carry a score: a backend that does not score
/// its results cannot have them dropped.
pub const DEEPSEEK_MIN_RERANK: f64 = 0.5;

/// What this client calls itself. It does not pretend to be a browser: a site that wants to
/// treat an automated reader differently can see what is reading it.
pub fn user_agent() -> String {
    format!("pet-harness/{} web.fetch", env!("CARGO_PKG_VERSION"))
}

// ---------------------------------------------------------------------------
// URLs
// ---------------------------------------------------------------------------

/// A URL this tool is willing to dial.
///
/// Kept as text plus its parts instead of a full URL type: the only fields the answer needs are
/// scheme, host and the exact string a person can re-open, and a parser we do not own is a
/// dependency we do not need for four rules.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FetchUrl {
    pub raw: String,
    pub scheme: String,
    pub host: String,
    pub path: String,
}

impl FetchUrl {
    /// Parses a URL, refusing everything that is not `http`/`https`.
    ///
    /// The refusals are the interesting part: `file:` would read the local disk through a tool
    /// declared as networking, `data:`/`javascript:` never leave the process at all, and
    /// credentials in the URL (`http://user:pw@host/`) would put a secret in the record, the
    /// answer and the tool-result summary.
    pub fn parse(raw: &str) -> Result<FetchUrl, String> {
        let text = raw.trim();
        if text.is_empty() {
            return Err("web.fetch: `url` is empty; pass an absolute http(s) URL".to_string());
        }
        let (scheme, rest) = text.split_once("://").ok_or_else(|| {
            format!(
                "web.fetch: {raw:?} is not an absolute URL; it needs an http:// or https:// scheme"
            )
        })?;
        let scheme = scheme.to_ascii_lowercase();
        if scheme != "http" && scheme != "https" {
            return Err(format!(
                "web.fetch: {raw:?} uses the {scheme}: scheme. This tool reads pages over http \
                 or https only — it does not read local files (that is fs.read), does not run \
                 script, and does not speak other protocols"
            ));
        }
        let (authority, path) = match rest.find(['/', '?', '#']) {
            Some(index) => (&rest[..index], rest[index..].to_string()),
            None => (rest, "/".to_string()),
        };
        if authority.contains('@') {
            return Err(format!(
                "web.fetch: {raw:?} carries credentials in the URL. Remove them: this tool will \
                 not put a secret into the request record, the answer or the summary"
            ));
        }
        if authority.is_empty() {
            return Err(format!("web.fetch: {raw:?} has no host"));
        }
        let host = authority
            .rsplit_once(':')
            .map(|(host, port)| {
                if port.chars().all(|character| character.is_ascii_digit()) && !port.is_empty() {
                    host
                } else {
                    authority
                }
            })
            .unwrap_or(authority)
            .to_ascii_lowercase();
        if host.is_empty() {
            return Err(format!("web.fetch: {raw:?} has no host"));
        }
        Ok(FetchUrl {
            raw: text.to_string(),
            scheme,
            host,
            path,
        })
    }

    /// Is this host a name that resolves inside this machine or its local network?
    ///
    /// Only literals are judged here (a name is judged after resolution, in the client): the
    /// point of the function is that the *rule* is one function, so the permission layer's
    /// `HG-NET-PRIVATE` question and this tool cannot disagree about what "private" means.
    pub fn is_private_literal(&self) -> bool {
        private_host_reason(&self.host).is_some()
    }
}

/// Why a host is a private/local target, or `None` when it is a public name.
///
/// One table for both layers: this *is* `pet_kernel::net::private_host_reason`, the function
/// the permission layer's `HG-NET-PRIVATE` question reads. It used to be a second
/// implementation with its own spelling of the ranges, and the permission layer's copy
/// matched needles against the whole URL — so the two disagreed about what "private" means
/// and the wrong one was the one that decided (`evidence/45/H0-D-REAL-MM-RESEARCH` §7 P1).
pub use pet_kernel::net::private_host_reason;

/// Whether a redirect hop may be taken: the scheme must stay http(s), an https page may not be
/// downgraded to http, and the chain has a bound.
///
/// This is a pure function on purpose — the rules about *where a redirect may go* are the part
/// worth testing, and testing them through a socket would only ever cover the one case the
/// server happened to be configured for.
pub fn redirect_verdict(from: &str, to: &str, hops: usize) -> Result<(), String> {
    let target = FetchUrl::parse(to)?;
    let source = FetchUrl::parse(from)?;
    if hops >= WEB_FETCH_MAX_REDIRECTS {
        return Err(format!(
            "web.fetch: stopped after {WEB_FETCH_MAX_REDIRECTS} redirects (last one to {to}); a \
             chain longer than that is a loop or a trap, so the page was not read"
        ));
    }
    if source.scheme == "https" && target.scheme == "http" {
        return Err(format!(
            "web.fetch: refused to follow {from} -> {to}: an https page may not be downgraded to \
             http, because the rest of the chain would be readable in transit"
        ));
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Extraction
// ---------------------------------------------------------------------------

/// One source's answer, as the tool reports it.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SourceFact {
    pub source_id: String,
    pub url: String,
    pub final_url: String,
    pub http_status: u16,
    pub content_type: String,
    pub redirects: usize,
    pub bytes_read: usize,
    pub extraction: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub title: Option<String>,
    pub content_sha256: String,
    /// Size of the text the extractor produced, in bytes — before this call's window and before
    /// the answer budget. The number a continuation is measured against.
    pub text_bytes: usize,
    /// Where in that text this call started. 0 for a first read; the previous answer's
    /// `truncated.nextOffset` for a continuation.
    #[serde(default)]
    pub offset: usize,
    /// How the body's bytes became text, and whether that was lossy. A page that declares GBK
    /// and is decoded as UTF-8 has to say so: replacement characters are not the page's words.
    #[serde(default)]
    pub charset: CharsetFact,
    /// `false`, or the fact about what was cut. Always present: "nothing was cut" is an answer
    /// a reader may rely on, and an absent field is one it has to interpret.
    #[serde(default = "no_truncation")]
    pub truncated: Value,
    /// Present only when the **body** was longer than the read limit. That is a different bound
    /// from the answer budget, and a page can hit both; reporting one as the other would hide
    /// how much of the page never reached the extractor at all.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub read_limit: Option<TruncationFact>,
    /// Which service read the page, when it was **not** this machine. Absent for every local
    /// read, so an existing fact keeps its bytes; present only for a fallback fetch, where
    /// "a third party fetched this URL for me" is a different fact from "I fetched it".
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub via: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub error: Option<FailureFact>,
}

/// How the bytes became text. `decodedAs` names the encoding that actually decoded them —
/// `utf-8`, `gbk`, `gb18030`, `windows-1252`, … — with a `-lossy` suffix only when no encoding
/// fit and replacement characters stand where the page's own words should be.
/// `replacementChars` counts those characters, so "the page came back as mojibake" is a stated
/// fact instead of a silent one.
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CharsetFact {
    /// What the page declared about itself, lowercased: the content type's `charset=` when it
    /// named one, the `<meta>` declaration when the header named none, empty when it declared
    /// nothing. A Chinese page from the GBK era usually declares itself in `<meta>` only.
    pub declared: String,
    pub decoded_as: String,
    pub replacement_chars: usize,
}

impl Default for CharsetFact {
    fn default() -> CharsetFact {
        CharsetFact {
            declared: String::new(),
            decoded_as: "utf-8".to_string(),
            replacement_chars: 0,
        }
    }
}

impl CharsetFact {
    /// The fact for one decode: which encoding did the work, and how much of the output is not
    /// the page's text.
    fn decoded(declared: String, encoding: &'static Encoding, text: &str) -> CharsetFact {
        let replacement_chars = text
            .chars()
            .filter(|character| *character == '\u{FFFD}')
            .count();
        let name = encoding.name().to_ascii_lowercase();
        CharsetFact {
            declared,
            decoded_as: if replacement_chars > 0 {
                format!("{name}-lossy")
            } else {
                name
            },
            replacement_chars,
        }
    }

    /// The warning a reader has to see, or nothing when every byte of the page became its own
    /// character.
    fn warning(&self) -> Option<String> {
        if self.replacement_chars == 0 {
            return None;
        }
        let declared = if self.declared.is_empty() {
            "no charset".to_string()
        } else {
            self.declared.clone()
        };
        Some(format!(
            "decoded as {} with {} replacement character(s) standing where the page's own text \
             should be ({declared} was declared and every encoding this build reads was tried)",
            self.decoded_as, self.replacement_chars
        ))
    }
}

/// The `charset=` a content type declared, lowercased; empty when it declared none.
fn header_charset(content_type: &str) -> String {
    let lowered = content_type.to_ascii_lowercase();
    lowered
        .find("charset=")
        .map(|start| {
            let rest = &lowered[start + "charset=".len()..];
            let rest = rest.trim_start_matches('"');
            let end = rest.find([';', '"', ' ']).unwrap_or(rest.len());
            rest[..end].trim().to_string()
        })
        .unwrap_or_default()
}

/// How far into the body a `<meta>` declaration is read from. Browsers prescan a bounded prefix
/// for the same reason: a declaration after it is one no renderer would honour, and scanning the
/// whole body would let a page's own *text* — a code sample holding `charset=…` — pick the
/// decoder.
const META_PRESCAN_BYTES: usize = 4096;

/// The `charset` an HTML `<meta>` declared, if the head of the page declared one.
///
/// Both spellings an old Chinese page uses are read: `<meta charset="gbk">` and
/// `<meta http-equiv="content-type" content="text/html; charset=gbk">`. The scan runs on the raw
/// bytes as ASCII on purpose — the tag is ASCII in every encoding this module decodes, and the
/// declaration has to be found *before* anything can be decoded.
fn meta_charset(body: &[u8]) -> Option<String> {
    let head = &body[..body.len().min(META_PRESCAN_BYTES)];
    let lowered = String::from_utf8_lossy(head).to_ascii_lowercase();
    let mut rest = lowered.as_str();
    while let Some(start) = rest.find("<meta") {
        let tail = &rest[start + "<meta".len()..];
        let end = tail.find('>')?;
        if let Some(label) = charset_in(&tail[..end]) {
            return Some(label);
        }
        rest = &tail[end..];
    }
    None
}

/// The value after `charset=` inside one tag, unquoted and lowercased.
fn charset_in(tag: &str) -> Option<String> {
    let start = tag.find("charset")?;
    let rest = tag[start + "charset".len()..].trim_start();
    let rest = rest.strip_prefix('=')?.trim_start();
    let rest = rest
        .strip_prefix('"')
        .or_else(|| rest.strip_prefix('\''))
        .unwrap_or(rest);
    let end = rest
        .find([';', '"', '\'', ' ', '/', '>'])
        .unwrap_or(rest.len());
    let label = rest[..end].trim().to_string();
    (!label.is_empty()).then_some(label)
}

/// Turns a body's bytes into text, honouring what the page declared about itself.
///
/// The order is a browser's, minus its statistics:
///
/// 1. the `charset=` in the HTTP content type;
/// 2. the declaration inside `<meta>`, for the many Chinese pages whose server sends `text/html`
///    with no charset at all;
/// 3. with nothing declared, strict UTF-8 and then GB18030 — the superset of GBK, so `gbk`,
///    `gb2312` and `gb18030` bytes all come back as their own words.
///
/// A declaration is honoured when it *decodes*, not when it is merely present: a page that says
/// `gbk` and is really UTF-8 comes back as its own Chinese instead of as mojibake that happens
/// to have no replacement characters — GBK decodes almost any byte pair, so "no U+FFFD" alone
/// proves nothing. Strict UTF-8 is therefore decisive, because its byte grammar is narrow enough
/// that GBK Chinese almost never passes it, while a `charset=` copied from a template is common.
pub fn decode_body(content_type: &str, body: &[u8]) -> (String, CharsetFact) {
    let header = header_charset(content_type);
    let meta = meta_charset(body).unwrap_or_default();
    let declared = if header.is_empty() {
        meta.clone()
    } else {
        header.clone()
    };
    let mut candidates: Vec<&'static Encoding> = Vec::new();
    for label in [header.as_str(), meta.as_str()] {
        if label.is_empty() {
            continue;
        }
        if let Some(encoding) = Encoding::for_label(label.as_bytes()) {
            // `replacement` is not a page's encoding: it decodes everything to U+FFFD, which is
            // exactly the silent lossy answer this function exists to stop giving.
            if encoding != REPLACEMENT && !candidates.contains(&encoding) {
                candidates.push(encoding);
            }
        }
    }
    let (text, used) = decode_text(body, &candidates);
    let fact = CharsetFact::decoded(declared, used, &text);
    (text, fact)
}

/// Which encoding the bytes actually are, decided by trying them: the first candidate that
/// decodes without a single malformed sequence wins.
fn decode_text(body: &[u8], candidates: &[&'static Encoding]) -> (String, &'static Encoding) {
    // UTF-16 and friends first: those bytes do not look like text in any ASCII-compatible
    // encoding, so there is nothing for a wrong declaration to hide behind.
    for encoding in candidates
        .iter()
        .copied()
        .filter(|encoding| !encoding.is_ascii_compatible())
    {
        if let Some(text) = encoding.decode_without_bom_handling_and_without_replacement(body) {
            return (text.into_owned(), encoding);
        }
    }
    if let Some(text) = UTF_8.decode_without_bom_handling_and_without_replacement(body) {
        return (text.into_owned(), UTF_8);
    }
    for encoding in candidates.iter().copied() {
        if let Some(text) = encoding.decode_without_bom_handling_and_without_replacement(body) {
            return (text.into_owned(), encoding);
        }
    }
    if let Some(text) = GB18030.decode_without_bom_handling_and_without_replacement(body) {
        return (text.into_owned(), GB18030);
    }
    // Nothing decodes these bytes cleanly. Hand over the lossy read of what the page declared
    // (UTF-8 when it declared nothing) with the count stated, rather than an empty page.
    let fallback = candidates.first().copied().unwrap_or(UTF_8);
    let (text, _had_errors) = fallback.decode_without_bom_handling(body);
    (text.into_owned(), fallback)
}

fn no_truncation() -> Value {
    Value::Bool(false)
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TruncationFact {
    pub kind: String,
    pub total_bytes: usize,
    pub kept_bytes: usize,
    pub reason: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FailureFact {
    pub kind: String,
    pub reason: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub http_status: Option<u16>,
}

/// What a body's bytes are, and how they become text.
///
/// The method is chosen from the content type *and* the bytes: a server that answers
/// `text/html` and sends JSON is common enough that trusting the header alone would hand the
/// model tag soup, and a server that sends HTML as `text/plain` would hand it raw markup.
pub fn choose_extraction(content_type: &str, body: &[u8]) -> &'static str {
    let lowered = content_type.to_ascii_lowercase();
    let sniffed = body
        .iter()
        .position(|byte| !byte.is_ascii_whitespace())
        .map(|index| &body[index..])
        .unwrap_or(body);
    let looks_html = sniffed.starts_with(b"<!")
        || sniffed.starts_with(b"<html")
        || sniffed.starts_with(b"<HTML")
        || sniffed.starts_with(b"<head")
        || sniffed.starts_with(b"<body")
        || sniffed.starts_with(b"<div")
        || sniffed.starts_with(b"<p>")
        || sniffed.starts_with(b"<meta");
    let looks_json = sniffed.starts_with(b"{") || sniffed.starts_with(b"[");
    if lowered.contains("json") || (looks_json && !lowered.contains("html")) {
        return EXTRACTION_JSON;
    }
    if looks_html || lowered.contains("html") || lowered.contains("xml") {
        return EXTRACTION_HTML;
    }
    EXTRACTION_PLAIN
}

/// HTML → readable text, `html_text_v2`.
///
/// Exactly what the extractor promises: script/style/noscript/svg bodies are dropped whole
/// (they are not page text), remaining tags become a space (so `a<b>b` does not become `ab`),
/// entities are decoded, whitespace runs inside a line collapse to one space, and the page's own
/// line breaks survive. It is not an article extractor: no ranking, no main-content detection,
/// no heuristic that could silently delete a paragraph. Line breaks are kept because they are
/// what lets a page longer than one answer be delivered as a readable prefix instead of one
/// unfittable line.
///
/// **v2**: a `<pre>` block is layout, not prose. Its input keeps interior columns as long runs
/// in effect, and v1 collapsed them — a table of numbers arrived as one flat sentence. A block
/// therefore gets its own treatment: tags inside it are dropped (`<br>` becomes a line break,
/// because that is what it renders as), entities are decoded, line endings are normalised, and
/// **nothing else changes** — the runs of spaces, the indentation and the blank lines are the
/// page's own statement. The flow outside keeps collapsing exactly as before, and the two are
/// re-joined in the order they appeared. One newline directly after `<pre>` is dropped, which is
/// what the HTML spec says a parser does; every later newline is content.
pub fn html_to_text(html: &str) -> String {
    let mut out = String::with_capacity(html.len());
    // The non-pre run being built. A `<pre>` closes it, so the flow on either side of a block
    // is collapsed exactly as it would have been on its own.
    let mut flow = String::new();
    let lowered = html.to_ascii_lowercase();
    let bytes = html.as_bytes();
    let mut index = 0usize;
    while index < bytes.len() {
        if bytes[index] == b'<' {
            if let Some(open) = pre_open(&lowered, index) {
                flush_flow(&mut out, &mut flow);
                let (body, end) = pre_body(&lowered, open);
                push_piece(&mut out, &pre_text(&html[body..end]));
                // Reading resumes **at** `</pre`, which the ordinary tag path then consumes: it
                // leaves one space in the flow, and a space at a run's edge collapses away.
                index = end;
                continue;
            }
            let mut matched = false;
            for tag in ["script", "style", "noscript", "svg", "template"] {
                let open = format!("<{tag}");
                if lowered[index..].starts_with(&open) {
                    let close = format!("</{tag}");
                    match lowered[index..].find(&close) {
                        Some(offset) => {
                            let end = index + offset + close.len();
                            let end = lowered[end..]
                                .find('>')
                                .map(|tail| end + tail + 1)
                                .unwrap_or(bytes.len());
                            index = end;
                        }
                        None => index = bytes.len(),
                    }
                    flow.push(' ');
                    matched = true;
                    break;
                }
            }
            if matched {
                continue;
            }
            if let Some(end) = lowered[index..].find('>') {
                index += end + 1;
                flow.push(' ');
                continue;
            }
            flow.push('<');
            index += 1;
            continue;
        }
        let character = html[index..].chars().next().unwrap_or(' ');
        flow.push(character);
        index += character.len_utf8();
    }
    flush_flow(&mut out, &mut flow);
    out
}

/// Where a `<pre …>` starts, as the index just past its `>`.
///
/// `<pre` must end there: `pref` is not a block, and treating it as one would swallow the rest
/// of the page into verbatim text.
fn pre_open(lowered: &str, index: usize) -> Option<usize> {
    let open = "<pre";
    if !lowered[index..].starts_with(open) {
        return None;
    }
    let after = lowered[index + open.len()..].chars().next()?;
    if !(after == '>' || after == '/' || after.is_whitespace()) {
        return None;
    }
    lowered[index..].find('>').map(|end| index + end + 1)
}

/// The half-open `[body start, body end)` of a `<pre>` block.
///
/// An unclosed block runs to the end of the document: a page that never closes one still said
/// what it said, and dropping it would delete content the reader paid for.
fn pre_body(lowered: &str, body_start: usize) -> (usize, usize) {
    match lowered[body_start..].find("</pre") {
        Some(offset) => (body_start, body_start + offset),
        None => (body_start, lowered.len()),
    }
}

/// The text of one `<pre>` block, before entity decoding: tags dropped, `<br>` as a line break,
/// and one leading newline removed (the HTML spec's own rule for `<pre>`).
fn pre_text(raw: &str) -> String {
    let raw = raw
        .strip_prefix("\r\n")
        .or_else(|| raw.strip_prefix('\n'))
        .unwrap_or(raw);
    let lowered = raw.to_ascii_lowercase();
    let bytes = raw.as_bytes();
    let mut text = String::with_capacity(raw.len());
    let mut index = 0usize;
    while index < bytes.len() {
        if bytes[index] == b'<' {
            if lowered[index..].starts_with("<br")
                && lowered[index + 3..]
                    .chars()
                    .next()
                    .is_some_and(|next| next == '>' || next == '/' || next.is_whitespace())
            {
                text.push('\n');
                index += match lowered[index..].find('>') {
                    Some(end) => end + 1,
                    None => 3,
                };
                continue;
            }
            match lowered[index..].find('>') {
                Some(end) => {
                    index += end + 1;
                    continue;
                }
                None => {
                    text.push('<');
                    index += 1;
                    continue;
                }
            }
        }
        let character = raw[index..].chars().next().unwrap_or(' ');
        text.push(character);
        index += character.len_utf8();
    }
    decode_entities(&text).replace('\r', "")
}

/// Append a collapsed non-pre run, then empty it.
fn flush_flow(out: &mut String, flow: &mut String) {
    if flow.is_empty() {
        return;
    }
    let text = collapse_lines(&decode_entities(flow));
    push_piece(out, &text);
    flow.clear();
}

/// Append one finished piece after a newline boundary, without gluing it to its neighbour.
fn push_piece(out: &mut String, piece: &str) {
    if piece.is_empty() {
        return;
    }
    if !out.is_empty() && !out.ends_with('\n') {
        out.push('\n');
    }
    out.push_str(piece);
}

/// Decodes the entities that actually carry meaning in page text.
pub fn decode_entities(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(index) = rest.find('&') {
        out.push_str(&rest[..index]);
        rest = &rest[index..];
        let Some(end) = rest.find(';').filter(|end| *end <= 10) else {
            out.push('&');
            rest = &rest[1..];
            continue;
        };
        let entity = &rest[1..end];
        let decoded = match entity.to_ascii_lowercase().as_str() {
            "amp" => Some('&'),
            "lt" => Some('<'),
            "gt" => Some('>'),
            "quot" => Some('"'),
            "apos" => Some('\''),
            "nbsp" => Some(' '),
            "mdash" => Some('—'),
            "ndash" => Some('–'),
            "hellip" => Some('…'),
            "copy" => Some('©'),
            "reg" => Some('®'),
            "middot" => Some('·'),
            other => other
                .strip_prefix('#')
                .and_then(|digits| {
                    if let Some(hex) = digits
                        .strip_prefix('x')
                        .or_else(|| digits.strip_prefix('X'))
                    {
                        u32::from_str_radix(hex, 16).ok()
                    } else {
                        digits.parse::<u32>().ok()
                    }
                })
                .and_then(char::from_u32),
        };
        match decoded {
            Some(character) => {
                out.push(character);
                rest = &rest[end + 1..];
            }
            None => {
                out.push('&');
                rest = &rest[1..];
            }
        }
    }
    out.push_str(rest);
    out
}

fn collapse(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut space = false;
    for character in text.chars() {
        if character.is_whitespace() {
            space = true;
            continue;
        }
        if space && !out.is_empty() {
            out.push(' ');
        }
        space = false;
        out.push(character);
    }
    out
}

/// Collapses whitespace within each extracted HTML line and joins the nonempty lines.
fn collapse_lines(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for line in text.split('\n') {
        let line = collapse(line.trim_end_matches('\r'));
        if line.is_empty() {
            continue;
        }
        if !out.is_empty() {
            out.push('\n');
        }
        out.push_str(&line);
    }
    out
}

/// A JSON body is handed over as the bytes said it, so the structure survives: newlines are
/// normalised, nothing else is touched (a string literal inside JSON may contain runs of spaces
/// that are data, not layout).
fn keep_json_shape(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}

/// The `<title>` a page declared, if it declared one.
pub fn page_title(html: &str) -> Option<String> {
    let lowered = html.to_ascii_lowercase();
    let start = lowered.find("<title")?;
    let open_end = lowered[start..].find('>')? + start + 1;
    let close = lowered[open_end..].find("</title")? + open_end;
    let title = collapse(&decode_entities(&html[open_end..close]));
    if title.is_empty() {
        None
    } else {
        Some(title)
    }
}

// ---------------------------------------------------------------------------
// The HTTP client
// ---------------------------------------------------------------------------

/// One response, after the client's own rules have been applied.
struct Fetched {
    fact: SourceFact,
    text: String,
}

/// A host-declared second reader for pages this machine could not read.
///
/// The service is only ever a **fallback**, and only when the user declared it: it reads the
/// page instead of this machine, which means the URL leaves the machine twice (once for the
/// local attempt, once to this service) and the text comes back from a third party. Three
/// measured properties of the service shape what this type can promise
/// (`evidence/45/H0-DEEPSEEK-APP-API-PROBE-2026-11-16.md` §2.2):
///
/// * its 404 does not distinguish a dead host, an upstream 404 and a content type it refuses —
///   so the answer says "cannot tell" instead of inventing a cause;
/// * it refuses PDFs (answered 404), so a PDF is never sent: it goes to the document worker /
///   OCR, where a page can actually be read;
/// * a slow upstream 404 took 10.7 s, so [`HOST_FETCH_TIMEOUT_MS`] is well above that and the
///   deadline is stated when it is hit.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FetchFallback {
    pub endpoint: String,
    /// The **name** of the variable holding the key — never the key itself, for the same reason
    /// the search declaration names its variable.
    pub api_key_env: Option<String>,
    pub timeout_ms: u64,
}

impl FetchFallback {
    pub fn timeout(&self) -> Duration {
        Duration::from_millis(self.timeout_ms.max(1))
    }

    fn api_key(&self) -> Result<Option<String>, String> {
        let Some(name) = &self.api_key_env else {
            return Ok(None);
        };
        match std::env::var(name) {
            Ok(value) if !value.trim().is_empty() => Ok(Some(value)),
            Ok(_) => Err(format!(
                "the key variable {name} is empty in this process, so the fetch service cannot be \
                 called"
            )),
            Err(std::env::VarError::NotPresent) => Err(format!(
                "the key variable {name} is not set in this process, so the fetch service cannot \
                 be called"
            )),
            Err(std::env::VarError::NotUnicode(_)) => {
                Err(format!("the key variable {name} is not valid UTF-8"))
            }
        }
    }
}

/// Whether an address names a PDF by its path.
///
/// The service refuses PDFs, and a 404 there is indistinguishable from a dead host, so the only
/// honest thing to do is not ask: the answer says which reader does read a PDF.
pub fn is_pdf_address(url: &FetchUrl) -> bool {
    let path = url
        .path
        .split(['?', '#'])
        .next()
        .unwrap_or("")
        .to_ascii_lowercase();
    path.ends_with(".pdf")
}

/// The DNS answer a test seam supplies for one name (`cfg(test)` only): the substitute
/// resolver the "what does this name resolve to" rule is judged against.
#[cfg(test)]
type TestResolver = Arc<dyn Fn(&str, u16) -> Vec<IpAddr> + Send + Sync>;

/// `web.fetch`.
pub struct WebFetch {
    timeout: Duration,
    /// How much of one response body is read before the rest is called "longer than this".
    read_limit: usize,
    client: reqwest::Client,
    /// An optional second reader, declared by the host. `None` (the default) is today's
    /// behaviour: this process reads what it can and reports what it could not.
    fallback: Option<FetchFallback>,
    /// Test-only seam: replaces the system resolver so the "what does this name resolve to"
    /// rule can be exercised with a name that answers with a private address. Production has
    /// no way to set it — the field does not exist outside `cfg(test)`.
    #[cfg(test)]
    resolver: Option<TestResolver>,
}

impl Default for WebFetch {
    fn default() -> Self {
        WebFetch::with_timeout(Duration::from_millis(WEB_FETCH_TIMEOUT_MS))
    }
}

impl WebFetch {
    pub fn with_timeout(timeout: Duration) -> WebFetch {
        let client = reqwest::Client::builder()
            .user_agent(user_agent())
            // Redirects are followed here, not by the client: each hop goes through
            // `redirect_verdict` and `hop_refusal`, so an https page cannot be downgraded, a
            // chain cannot run forever, and no hop can reach this machine's network.
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .unwrap_or_else(|_| reqwest::Client::new());
        WebFetch {
            timeout,
            read_limit: WEB_FETCH_READ_LIMIT_BYTES,
            client,
            fallback: None,
            #[cfg(test)]
            resolver: None,
        }
    }

    /// The same reader, plus an optional second reader for pages this machine could not read.
    ///
    /// This is the whole switch for the fetch fallback: without a declaration the constructor
    /// above is used and nothing about the tool changes. With one, a **failed** local read is
    /// followed by one call to the declared service, and the answer says so (`via`,
    /// [`EXTRACTION_HOST_FETCH`]) instead of passing a third party's text off as this
    /// machine's reading.
    pub fn with_fallback(timeout: Duration, fallback: FetchFallback) -> WebFetch {
        let mut fetch = WebFetch::with_timeout(timeout);
        fetch.fallback = Some(fallback);
        fetch
    }

    /// A reader whose DNS answer is supplied by the caller. Test-only: the rule under test is
    /// "what happens when a public name resolves into private space", and a real resolver
    /// cannot be asked to lie.
    #[cfg(test)]
    fn with_resolver(timeout: Duration, resolver: TestResolver) -> WebFetch {
        let mut fetch = WebFetch::with_timeout(timeout);
        fetch.resolver = Some(resolver);
        fetch
    }

    /// The URLs a call asked for, validated before anything is dialled.
    fn requested(arguments: &Value) -> Result<Vec<FetchUrl>, ToolError> {
        if let Some(object) = arguments.as_object() {
            for key in object.keys() {
                if !["url", "urls", WEB_FETCH_OFFSET_ARG].contains(&key.as_str()) {
                    return Err(ToolError::invalid_input(format!(
                        "web.fetch: {key} is not an argument of this tool. It takes `url` (one \
                         address) or `urls` (up to {WEB_FETCH_MAX_URLS} addresses), and \
                         `{WEB_FETCH_OFFSET_ARG}` to read on inside a page it already started"
                    )));
                }
            }
        }
        let raw: Vec<String> =
            match (arguments.get("url"), arguments.get("urls")) {
                (Some(_), Some(_)) => return Err(ToolError::invalid_input(
                    "web.fetch: pass either `url` or `urls`, not both — two ways of naming the \
                     same thing is two questions",
                )),
                (Some(value), None) => vec![value
                    .as_str()
                    .ok_or_else(|| ToolError::invalid_input("web.fetch: `url` must be a string"))?
                    .to_string()],
                (None, Some(value)) => {
                    let list = value.as_array().ok_or_else(|| {
                        ToolError::invalid_input("web.fetch: `urls` must be an array of strings")
                    })?;
                    if list.is_empty() {
                        return Err(ToolError::invalid_input(
                            "web.fetch: `urls` is empty; pass at least one address",
                        ));
                    }
                    if list.len() > WEB_FETCH_MAX_URLS {
                        return Err(ToolError::invalid_input(format!(
                        "web.fetch: {} addresses in one call; the limit is {WEB_FETCH_MAX_URLS}",
                        list.len()
                    )));
                    }
                    let mut out = Vec::new();
                    for (index, item) in list.iter().enumerate() {
                        out.push(
                            item.as_str()
                                .ok_or_else(|| {
                                    ToolError::invalid_input(format!(
                                        "web.fetch: urls[{index}] must be a string"
                                    ))
                                })?
                                .to_string(),
                        );
                    }
                    out
                }
                (None, None) => {
                    return Err(ToolError::invalid_input(
                        "web.fetch: an address is required (`url` or `urls`)",
                    ))
                }
            };
        let mut parsed = Vec::new();
        for item in raw {
            let url = FetchUrl::parse(&item).map_err(ToolError::invalid_input)?;
            if parsed.iter().any(|seen: &FetchUrl| seen.raw == url.raw) {
                return Err(ToolError::invalid_input(format!(
                    "web.fetch: {item:?} appears twice; asking for the same page twice reads it \
                     twice and reports it twice"
                )));
            }
            parsed.push(url);
        }
        Ok(parsed)
    }

    /// Where inside the extracted text this call starts.
    ///
    /// A page longer than one answer is read to the end by following the `nextOffset` the answer
    /// states, the same way `fs.read` reads a long file. The offset applies to **each** source's
    /// own extracted text, because a page offset cannot mean anything across two different pages.
    fn window(arguments: &Value) -> Result<usize, ToolError> {
        match arguments.get(WEB_FETCH_OFFSET_ARG) {
            None | Some(Value::Null) => Ok(0),
            Some(value) => {
                let Some(number) = value.as_u64() else {
                    return Err(ToolError::invalid_input(format!(
                        "web.fetch: `{WEB_FETCH_OFFSET_ARG}` must be a byte offset (a whole \
                         number, 0 or more)"
                    )));
                };
                Ok(number as usize)
            }
        }
    }

    /// Reads one source, following redirects one hop at a time.
    async fn fetch_one(
        &self,
        url: &FetchUrl,
        source_id: &str,
        offset: usize,
        cancel: &CancelToken,
    ) -> Fetched {
        let mut current = url.clone();
        let mut hops = 0usize;
        let mut last_status: Option<u16> = None;
        let started = std::time::Instant::now();
        let declared_private = url.is_private_literal();
        // The endpoint the caller named, as the parser reads it: a hop is judged against it,
        // so "where this page may go" is answered from an address, not from text.
        let initial = NetUrl::parse(&url.raw).ok();
        loop {
            if cancel.is_cancelled() {
                return Fetched {
                    fact: SourceFact {
                        source_id: source_id.to_string(),
                        url: url.raw.clone(),
                        final_url: current.raw.clone(),
                        error: Some(FailureFact {
                            kind: "cancelled".to_string(),
                            reason: "the turn was cancelled before this page was read".to_string(),
                            http_status: None,
                        }),
                        ..SourceFact::default()
                    },
                    text: String::new(),
                };
            }
            let remaining = self
                .timeout
                .checked_sub(started.elapsed())
                .unwrap_or(Duration::from_millis(1));
            // W8-NET: **every** hop is judged, including the first one. Two questions are
            // asked, both about the address the bytes would come from:
            //
            // * a public address may not lead onto this machine or its local network —
            //   neither by naming a private host nor by naming a public-looking name that
            //   resolves to a private address;
            // * a local endpoint the user declared may be redirected within itself, and a
            //   redirect to another origin (scheme, host or port) is a different service
            //   nobody declared, so it is refused instead of dialled.
            if let (Some(initial), Ok(next)) = (initial.as_ref(), NetUrl::parse(&current.raw)) {
                if let Some(reason) = self
                    .hop_refusal(initial, declared_private, &next, remaining)
                    .await
                {
                    return self.failure(
                        url,
                        &current,
                        source_id,
                        hops,
                        REFUSED_PRIVATE,
                        reason,
                        last_status,
                    );
                }
            }
            let request = self.client.get(&current.raw).build();
            let Ok(request) = request else {
                return self.failure(
                    url,
                    &current,
                    source_id,
                    hops,
                    "invalid_input",
                    "the address could not be turned into a request".to_string(),
                    None,
                );
            };
            let response = tokio::time::timeout(remaining, self.client.execute(request)).await;
            let response = match response {
                Err(_) => {
                    return self.failure(
                        url,
                        &current,
                        source_id,
                        hops,
                        "timeout",
                        format!(
                            "no answer within {} ms (this call's whole budget)",
                            self.timeout.as_millis()
                        ),
                        None,
                    )
                }
                Ok(Err(error)) => {
                    return self.failure(
                        url,
                        &current,
                        source_id,
                        hops,
                        "transport",
                        transport_reason(&error),
                        None,
                    )
                }
                Ok(Ok(response)) => response,
            };

            let status = response.status();
            if status.is_redirection() {
                let location = response
                    .headers()
                    .get(reqwest::header::LOCATION)
                    .and_then(|value| value.to_str().ok())
                    .map(str::to_string);
                let Some(location) = location else {
                    return self.failure(
                        url,
                        &current,
                        source_id,
                        hops,
                        "bad_redirect",
                        format!(
                            "HTTP {} came back without a Location header, so there is nowhere to \
                             follow it to",
                            status.as_u16()
                        ),
                        Some(status.as_u16()),
                    );
                };
                let next = resolve_location(&current.raw, &location);
                if let Err(reason) = redirect_verdict(&current.raw, &next, hops) {
                    return self.failure(
                        url,
                        &current,
                        source_id,
                        hops,
                        "redirect_refused",
                        reason,
                        Some(status.as_u16()),
                    );
                }
                // The hop itself is judged at the top of the loop, before anything is
                // dialled: a public page may not be steered onto this machine, and a
                // declared local endpoint may not be moved to another origin. What is left
                // here is the address arithmetic and the chain bound.
                let next_url = match FetchUrl::parse(&next) {
                    Ok(parsed) => parsed,
                    Err(reason) => {
                        return self.failure(
                            url,
                            &current,
                            source_id,
                            hops,
                            "bad_redirect",
                            reason,
                            Some(status.as_u16()),
                        )
                    }
                };
                last_status = Some(status.as_u16());
                current = next_url;
                hops += 1;
                continue;
            }

            let content_type = response
                .headers()
                .get(reqwest::header::CONTENT_TYPE)
                .and_then(|value| value.to_str().ok())
                .unwrap_or("")
                .to_string();
            let (body, read_cut) = match read_bounded(response, self.read_limit).await {
                Ok(read) => read,
                Err(reason) => {
                    return self.failure(
                        url,
                        &current,
                        source_id,
                        hops,
                        "transport",
                        reason,
                        Some(status.as_u16()),
                    )
                }
            };
            let content_sha256 = sha256_digest(&body);
            if !status.is_success() {
                let class = if status.as_u16() == 404 {
                    "not_found"
                } else {
                    "http_status"
                };
                let mut fact = SourceFact {
                    source_id: source_id.to_string(),
                    url: url.raw.clone(),
                    final_url: current.raw.clone(),
                    http_status: status.as_u16(),
                    content_type,
                    redirects: hops,
                    bytes_read: body.len(),
                    content_sha256,
                    ..SourceFact::default()
                };
                fact.error = Some(FailureFact {
                    kind: class.to_string(),
                    reason: format!(
                        "the server answered HTTP {} for {}; there is no page text to report",
                        status.as_u16(),
                        current.raw
                    ),
                    http_status: Some(status.as_u16()),
                });
                return Fetched {
                    fact,
                    text: String::new(),
                };
            }

            let extraction = choose_extraction(&content_type, &body);
            // The bytes become text *before* extraction: the tags the extractor looks for are
            // ASCII, but the words between them are not, and an extractor run on a UTF-8 lossy
            // read of a GBK page has already destroyed them.
            let (decoded, charset) = decode_body(&content_type, &body);
            let (full_text, title) = match extraction {
                EXTRACTION_HTML => (html_to_text(&decoded), page_title(&decoded)),
                EXTRACTION_JSON => (keep_json_shape(&decoded), None),
                _ => (decoded, None),
            };
            let text_bytes = full_text.len();
            // This call's window into that text. A continuation starts where the previous answer
            // stopped; an offset past the end is not an error, it is an empty window with the
            // size stated (guessing that the reader meant a different page would be worse).
            let mut offset = offset.min(text_bytes);
            while offset > 0 && !full_text.is_char_boundary(offset) {
                offset -= 1;
            }
            let text = full_text[offset..].to_string();
            let read_limit = read_cut.map(|total| TruncationFact {
                kind: "read_limit".to_string(),
                total_bytes: total,
                kept_bytes: body.len(),
                reason: format!(
                    "the response body is longer than the {} byte read limit; at least {} bytes \
                     were there and only the first {} were read (this is the tool's own bound, \
                     separate from the answer budget)",
                    self.read_limit,
                    total,
                    body.len()
                ),
            });
            let fact = SourceFact {
                source_id: source_id.to_string(),
                url: url.raw.clone(),
                final_url: current.raw.clone(),
                http_status: status.as_u16(),
                content_type,
                redirects: hops,
                bytes_read: body.len(),
                extraction: extraction.to_string(),
                title,
                content_sha256,
                text_bytes,
                offset,
                charset,
                truncated: Value::Bool(false),
                read_limit,
                via: None,
                error: None,
            };
            return Fetched { fact, text };
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn failure(
        &self,
        url: &FetchUrl,
        current: &FetchUrl,
        source_id: &str,
        hops: usize,
        kind: &str,
        reason: String,
        status: Option<u16>,
    ) -> Fetched {
        Fetched {
            fact: SourceFact {
                source_id: source_id.to_string(),
                url: url.raw.clone(),
                final_url: current.raw.clone(),
                http_status: status.unwrap_or(0),
                redirects: hops,
                error: Some(FailureFact {
                    kind: kind.to_string(),
                    reason,
                    http_status: status,
                }),
                ..SourceFact::default()
            },
            text: String::new(),
        }
    }

    /// Tries the declared fallback reader after a failed local read.
    ///
    /// Called only when `local` carries an error and the host declared a fallback. Everything
    /// it reports keeps the first failure's reason, because "the second attempt also failed"
    /// is not an explanation of why the page is unreadable.
    async fn retry_via_fallback(
        &self,
        url: &FetchUrl,
        source_id: &str,
        local: Fetched,
        offset: usize,
        cancel: &CancelToken,
    ) -> Fetched {
        let Some(fallback) = self.fallback.as_ref() else {
            return local;
        };
        let local_reason = local
            .fact
            .error
            .as_ref()
            .map(|error| error.reason.clone())
            .unwrap_or_default();
        let fail = |kind: &str, reason: String| Fetched {
            fact: SourceFact {
                source_id: source_id.to_string(),
                url: url.raw.clone(),
                final_url: url.raw.clone(),
                http_status: 0,
                redirects: 0,
                via: Some(HOST_FETCH_VIA.to_string()),
                error: Some(FailureFact {
                    kind: kind.to_string(),
                    reason,
                    http_status: None,
                }),
                ..SourceFact::default()
            },
            text: String::new(),
        };
        if cancel.is_cancelled() {
            return fail(
                "cancelled",
                format!(
                    "the turn was cancelled before the fetch service was asked ({local_reason})"
                ),
            );
        }
        // A PDF is never sent: the service answers 404 for one, and that 404 cannot be told
        // apart from "the site is gone". Saying so is more useful than a misleading attempt.
        if is_pdf_address(url) {
            return fail(
                "pdf_needs_ocr",
                format!(
                    "{} is a PDF, and a PDF is not read as page text: the fetch service answers \
                     404 for one (which cannot be told apart from a dead host), and page-text \
                     extraction cannot see inside it. Read a PDF with the document worker / OCR \
                     instead. The local read had failed first ({local_reason})",
                    url.raw
                ),
            );
        }
        let key = match fallback.api_key() {
            Ok(key) => key,
            Err(reason) => return fail("no_credential", format!("{reason} ({local_reason})")),
        };
        let mut builder = self
            .client
            .post(&fallback.endpoint)
            .json(&json!({"url": url.raw}));
        if let Some(key) = &key {
            builder = builder.bearer_auth(key);
        }
        let Ok(request) = builder.build() else {
            return fail(
                "invalid_input",
                format!(
                    "the fetch service request could not be built; nothing was sent ({local_reason})"
                ),
            );
        };
        let deadline = fallback.timeout();
        let response = tokio::time::timeout(deadline, self.client.execute(request)).await;
        let response = match response {
            Err(_) => {
                return fail(
                    "timeout",
                    format!(
                        "the fetch service at {} did not answer within {} ms; the local read had \
                         failed first ({local_reason}) and the page is still unread",
                        fallback.endpoint,
                        deadline.as_millis()
                    ),
                )
            }
            Ok(Err(error)) => {
                return fail(
                    "transport",
                    format!(
                        "the fetch service could not be reached ({}); the local read had failed \
                         first ({local_reason})",
                        transport_reason(&error)
                    ),
                )
            }
            Ok(Ok(response)) => response,
        };
        let status = response.status().as_u16();
        let body = match read_bounded(response, WEB_FETCH_READ_LIMIT_BYTES).await {
            Ok((bytes, _)) => bytes,
            Err(reason) => {
                return fail(
                    "transport",
                    format!("the fetch service's answer could not be read: {reason}"),
                )
            }
        };
        let parsed: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
        if !(200..300).contains(&status) {
            let provider = parsed
                .pointer("/error/message")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            let request_id = provider
                .split_once("request_id:")
                .map(|(_, rest)| rest.trim().trim_end_matches(')').trim().to_string())
                .unwrap_or_default();
            let id_note = if request_id.is_empty() {
                String::new()
            } else {
                format!(" (its request id: {request_id})")
            };
            let (kind, why) = if status == 404 {
                (
                    "not_found",
                    format!(
                        "the fetch service answered 404 for {}; it reports that one sentence for a \
                         dead host, an upstream 404 and a content type it will not read, so the \
                         cause cannot be told apart, and nothing usable came back{id_note}. The \
                         local read had failed first ({local_reason})",
                        url.raw
                    ),
                )
            } else {
                (
                    "http_status",
                    format!(
                        "the fetch service answered HTTP {status} for {}{id_note}; the local read \
                         had failed first ({local_reason})",
                        url.raw
                    ),
                )
            };
            return fail(kind, why);
        }
        let content = parsed
            .get("content")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if content.trim().is_empty() {
            return fail(
                "empty_body",
                format!(
                    "the fetch service answered HTTP {status} but handed back no text for {}; the \
                     local read had failed first ({local_reason})",
                    url.raw
                ),
            );
        }
        let title = parsed
            .get("title")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|title| !title.is_empty())
            .map(str::to_string);
        let text_bytes = content.len();
        let mut offset = offset.min(text_bytes);
        while offset > 0 && !content.is_char_boundary(offset) {
            offset -= 1;
        }
        Fetched {
            fact: SourceFact {
                source_id: source_id.to_string(),
                url: url.raw.clone(),
                final_url: url.raw.clone(),
                http_status: status,
                content_type: "text/markdown".to_string(),
                redirects: 0,
                bytes_read: content.len(),
                extraction: EXTRACTION_HOST_FETCH.to_string(),
                title,
                content_sha256: sha256_digest(content.as_bytes()),
                text_bytes,
                offset,
                charset: CharsetFact::default(),
                truncated: Value::Bool(false),
                read_limit: None,
                via: Some(HOST_FETCH_VIA.to_string()),
                error: None,
            },
            text: content[offset..].to_string(),
        }
    }

    /// Whether this hop may be dialled, and if not, why.
    ///
    /// `initial` is the address the caller named; `next` is the hop being considered (the
    /// first one is `initial` itself). Two rules, both about **addresses**:
    ///
    /// 1. A public start may not reach this machine or its local network. A private *literal*
    ///    is refused here; a public *name* is refused after it is resolved, because that is
    ///    the only way to know where it points — a name like `searxng.lan` looks public and
    ///    lands on 192.168.x.x.
    /// 2. A start that is itself local (a declared endpoint the user declared, or a URL the
    ///    permission layer already asked about) may be redirected within that endpoint, and
    ///    not to another origin: another port or another host is a different service.
    ///    Nothing is carried across an origin — the request builder attaches no cookie jar
    ///    and no credential header, so there is nothing to strip; refusing the hop means the
    ///    question does not arise at all.
    async fn hop_refusal(
        &self,
        initial: &NetUrl,
        declared_private: bool,
        next: &NetUrl,
        budget: Duration,
    ) -> Option<String> {
        if declared_private {
            if next.origin() != initial.origin() {
                return Some(format!(
                    "refused to follow a redirect from {} to {}: the endpoint the user declared \
                     is {}, and a redirect may not move a local address to another origin \
                     (scheme, host or port). Nothing was dialled, so the second service never \
                     saw a request",
                    initial.origin(),
                    next.origin(),
                    initial.origin()
                ));
            }
            return None;
        }
        if let Some(why) = private_host_reason(&next.host) {
            return Some(format!(
                "refused to reach {}: {why}. A public address may not lead to this machine or \
                 its local network",
                next.host
            ));
        }
        if next.host_literal().is_none() {
            if let Some(addresses) = self.resolve_host(&next.host, next.port, budget).await {
                for address in addresses {
                    if let Some(why) = private_address_reason(address) {
                        return Some(format!(
                            "refused to reach {}: the name resolves to {}, and {why}. A public \
                             address may not lead to this machine or its local network",
                            next.host, address
                        ));
                    }
                }
            }
        }
        None
    }

    /// The addresses a host name resolves to, or `None` when the name does not resolve here.
    ///
    /// `None` is not a verdict: a name that does not resolve is a transport fact and the dial
    /// reports it with its own reason (`evidence/45/real3` T08-F4 depends on exactly that
    /// wording). Only a name that *does* resolve into private space is refused above.
    async fn resolve_host(&self, host: &str, port: u16, budget: Duration) -> Option<Vec<IpAddr>> {
        #[cfg(test)]
        if let Some(resolver) = self.resolver.as_ref() {
            return Some(resolver(host, port));
        }
        match tokio::time::timeout(budget, tokio::net::lookup_host((host, port))).await {
            Ok(Ok(addresses)) => Some(addresses.map(|address| address.ip()).collect()),
            _ => None,
        }
    }
}

/// Turns a transport error into a reason a person can act on, without pasting the whole
/// `reqwest` error chain (which carries the URL again and, on some platforms, proxy details).
fn transport_reason(error: &reqwest::Error) -> String {
    if error.is_connect() {
        return format!(
            "the connection could not be established ({error}). The host may be down, the name \
             may not resolve here, or a proxy may be in the way"
        );
    }
    if error.is_timeout() {
        return "the request timed out".to_string();
    }
    if error.is_decode() {
        return "the answer could not be decoded".to_string();
    }
    format!("the request failed: {error}")
}

/// Reads at most `limit` bytes of a body, and says whether there was more.
///
/// The "more" verdict does not need a second read: a chunk that does not fit in the room left
/// proves, by its own tail, that the body is longer than the limit. Reading on to find out used to
/// lose the fact entirely when the whole body arrived as one chunk wider than the limit — the
/// answer then said "nothing was cut" about a body it had silently truncated.
async fn read_bounded(
    mut response: reqwest::Response,
    limit: usize,
) -> Result<(Vec<u8>, Option<usize>), String> {
    let mut body: Vec<u8> = Vec::new();
    loop {
        match response.chunk().await {
            Ok(Some(chunk)) => {
                let room = limit.saturating_sub(body.len());
                if chunk.len() > room {
                    body.extend_from_slice(&chunk[..room]);
                    // A lower bound: the tail of this chunk is already more than was kept, and
                    // what comes after it was never read.
                    let at_least = body.len() + (chunk.len() - room);
                    return Ok((body, Some(at_least)));
                }
                body.extend_from_slice(&chunk);
            }
            Ok(None) => return Ok((body, None)),
            Err(error) => return Err(transport_reason(&error)),
        }
    }
}

/// Resolves a `Location` header against the URL it came from (absolute, root-relative and
/// path-relative forms).
pub fn resolve_location(base: &str, location: &str) -> String {
    let location = location.trim();
    if location.starts_with("http://") || location.starts_with("https://") {
        return location.to_string();
    }
    let scheme_end = base.find("://").map(|index| index + 3).unwrap_or(0);
    let after_scheme = &base[scheme_end..];
    let authority_end = after_scheme
        .find('/')
        .map(|index| scheme_end + index)
        .unwrap_or(base.len());
    let prefix = &base[..authority_end];
    if location.starts_with("//") {
        let scheme = &base[..scheme_end.saturating_sub(3)];
        return format!("{scheme}:{location}");
    }
    if location.starts_with('/') {
        return format!("{prefix}{location}");
    }
    let path = &base[authority_end..];
    let path = path.split(['?', '#']).next().unwrap_or(path);
    let directory = match path.rfind('/') {
        Some(index) => &path[..=index],
        None => "/",
    };
    format!("{prefix}{directory}{location}")
}

impl Tool for WebFetch {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: WEB_FETCH_TOOL.to_string(),
            implementation_version: WEB_FETCH_VERSION.to_string(),
            effect_class: EffectClass::Network,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: WEB_FETCH_TIMEOUT_MS,
            max_output_bytes: WEB_FETCH_ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "Read a page from the public web: pass `url`, or up to \
                          WEB_FETCH_MAX_URLS addresses as `urls` to compare several sources at \
                          once. The address is sent to a third party (that is what fetching \
                          means), so never put a secret in a URL. Each answer names the URL it \
                          asked for and where the bytes came from after redirects where space \
                          allows; long URLs and other metadata may be shortened. A page \
                          longer than one answer arrives **cut at its budget, with the front of \
                          the page in hand** plus the offset to continue from: pass \
                          `offset` to read the next window of the same page instead of guessing \
                          at the rest. If the HTTP response itself exceeded the read limit, the \
                          answer says how many response bytes were read; offset cannot retrieve \
                          any text beyond that prefix. Sources are reported side by side with their own ids and \
                          are **not** reconciled: if two pages disagree, both are shown and you \
                          say which one you trust and why. A page that was cut, redirected, \
                          refused or unreachable says so by name — an empty answer never means \
                          \"the page was empty\". This tool reads HTML/JSON/text only: no \
                          JavaScript, no browser session, no local files (use fs.read for those)."
                .replace("WEB_FETCH_MAX_URLS", &WEB_FETCH_MAX_URLS.to_string()),
            parameters: json!({
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "One absolute http:// or https:// address."
                    },
                    "urls": {
                        "type": "array",
                        "maxItems": WEB_FETCH_MAX_URLS,
                        "items": {"type": "string"},
                        "description": format!(
                            "Up to {WEB_FETCH_MAX_URLS} absolute http(s) addresses, read and \
                             reported independently (for cross-checking sources)."
                        )
                    },
                    WEB_FETCH_OFFSET_ARG: {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Byte offset into the page text to start this answer at. \
                                        Leave it out for the first read. Use the offset shown in \
                                        the answer's `continue with web.fetch` instruction. Offset \
                                        pages extracted text only; it cannot go past the HTTP \
                                        response read limit."
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let urls = WebFetch::requested(arguments)?;
        // A malformed `offset` is a question that cannot be answered, so it is refused here —
        // before the address is even resolved, let alone dialled.
        WebFetch::window(arguments)?;
        let observation = TargetObservation {
            normalized: urls
                .iter()
                .map(|url| url.raw.clone())
                .collect::<Vec<String>>()
                .join(" "),
            target_kind: TargetKind::Remote,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(
                urls.iter()
                    .map(|url| url.raw.clone())
                    .collect::<Vec<String>>()
                    .join("|"),
            ),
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
        // A remote page has no version to bind: the page it is now may not be the page it was
        // when the call was authorized. Saying "unchanged" would be a claim nothing checked, so
        // the call proceeds and the answer carries the digest of what was actually read.
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        _ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let urls = match WebFetch::requested(&prepared.arguments) {
                Ok(urls) => urls,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let mut fetched = Vec::new();
            let offset = match WebFetch::window(&prepared.arguments) {
                Ok(offset) => offset,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            for (index, url) in urls.iter().enumerate() {
                let source_id = format!("s{}", index + 1);
                let mut read = self.fetch_one(url, &source_id, offset, &cancel).await;
                if read.fact.error.is_some() {
                    read = self
                        .retry_via_fallback(url, &source_id, read, offset, &cancel)
                        .await;
                }
                fetched.push(read);
                if cancel.is_cancelled() {
                    break;
                }
            }

            // The answer: one section per source, in the order asked for, nothing merged.
            // The tail that says "cut here, continue there" is part of this answer, so its
            // room is taken out of the budget up front. Without the reservation the body was
            // over the page limit the moment that tail was appended, the delivery layer
            // clipped it again, and the model got two continuations that disagreed
            // (2026-12-02 review: source byte 4811 vs delivery byte 3604).
            let limits: Vec<String> = fetched
                .iter()
                .filter_map(|source| {
                    source.fact.read_limit.as_ref().map(|limit| {
                        format!(
                            "{}: HTTP read limit — only the first {} response bytes were read.",
                            source.fact.source_id, limit.kept_bytes
                        )
                    })
                })
                .collect();
            let read_notice = (!limits.is_empty()).then(|| format!(
                "[{} Changing offset cannot reach the rest; fetch a URL for a smaller part of the resource.]",
                limits.join(" ")
            ));
            let read_notice_bytes = read_notice.as_ref().map_or(0, |notice| notice.len() + 1);
            let mut budget = AnswerBudget::new(
                WEB_FETCH_ANSWER_BYTES as usize - WEB_FETCH_TAIL_RESERVE_BYTES - read_notice_bytes,
            );
            let mut sections: Vec<String> = Vec::new();
            /// What one source contributed to the answer, so the fact can state it exactly.
            #[derive(Clone, Default)]
            struct Delivery {
                kept: usize,
                cut: bool,
                /// The source could not fit a complete block with any available text.
                dropped: bool,
            }
            let mut delivery: BTreeMap<String, Delivery> = BTreeMap::new();
            for source in &fetched {
                let fact = &source.fact;
                let header = match &fact.error {
                    Some(error) => format!(
                        "[{}] COULD NOT READ {} ({}) — {}",
                        fact.source_id, fact.url, error.kind, error.reason
                    ),
                    None => {
                        let title = fact
                            .title
                            .as_ref()
                            .map(|title| format!(" · {title}"))
                            .unwrap_or_default();
                        let redirected = if fact.redirects > 0 {
                            format!(
                                " · {} redirect(s), landed on {}",
                                fact.redirects, fact.final_url
                            )
                        } else {
                            String::new()
                        };
                        let window = if fact.offset == 0 {
                            String::new()
                        } else if fact.offset >= fact.text_bytes && fact.read_limit.is_some() {
                            format!(" · reached the end of the {} bytes of extracted text available after the read limit", fact.text_bytes)
                        } else if fact.offset >= fact.text_bytes {
                            format!(
                                " · window from byte {} of {} — that is past the end, so there is \
                                 nothing further to hand over",
                                fact.offset, fact.text_bytes
                            )
                        } else {
                            format!(" · window from byte {} of {}", fact.offset, fact.text_bytes)
                        };
                        // A page whose bytes are not the encoding it declared is reported here,
                        // in the section a reader actually sees, not only in the facts.
                        let charset = fact
                            .charset
                            .warning()
                            .map(|warning| format!(" · {warning}"))
                            .unwrap_or_default();
                        format!(
                            "[{}] {} · HTTP {} · {}{}{}{} · {} bytes read · {}{}{}",
                            fact.source_id,
                            fact.url,
                            fact.http_status,
                            if fact.content_type.is_empty() {
                                "no content type"
                            } else {
                                fact.content_type.as_str()
                            },
                            title,
                            redirected,
                            window,
                            fact.bytes_read,
                            fact.extraction,
                            // A page a third party read is a different fact from a page this
                            // machine read, and the model has to be able to tell them apart.
                            fact.via
                                .as_ref()
                                .map(|via| format!(" · read by {via}, which was given this URL"))
                                .unwrap_or_default(),
                            charset
                        )
                    }
                };
                let origin = if fact.error.is_some() {
                    &fact.url
                } else {
                    &fact.final_url
                };
                let open = |origin| {
                    pet_kernel::external_content::open(
                        "web.fetch",
                        origin,
                        Some(&fact.content_sha256),
                    )
                };
                let mut open_tag = open(Some(origin.as_str()));
                let close_tag = pet_kernel::external_content::close();
                let metadata_cost = |open_tag: &str, header: &str| {
                    [open_tag, header, close_tag.as_str()]
                        .iter()
                        .map(|line| line.len() + 1)
                        .sum::<usize>()
                };
                let remaining = budget.limit() - budget.used - crate::ANSWER_TRAILER_RESERVE_BYTES;
                let body_min = source
                    .text
                    .chars()
                    .next()
                    .map_or(0, |first| 1 + first.len_utf8());
                let mut header = header;
                if metadata_cost(&open_tag, &header) + body_min > remaining {
                    open_tag = open(None);
                    let overhead = metadata_cost(&open_tag, "");
                    let notice = "… (source metadata shortened)";
                    let min_header = fact.source_id.len() + 2 + notice.len();
                    let room = remaining.saturating_sub(overhead + body_min);
                    // A compact header should not take the entire window from the text.
                    let room = if body_min > 0 {
                        (room / 2).max(min_header).min(room)
                    } else {
                        room
                    };
                    if header.len() > room && room >= min_header {
                        let end = header.floor_char_boundary(room - notice.len());
                        header = format!("{}{notice}", &header[..end]);
                    }
                }
                if metadata_cost(&open_tag, &header) + body_min > remaining {
                    delivery.insert(
                        fact.source_id.clone(),
                        Delivery {
                            dropped: true,
                            cut: !source.text.is_empty(),
                            kept: 0,
                        },
                    );
                    continue;
                }
                budget.take(&open_tag);
                budget.take(&header);
                budget.take(&close_tag);
                sections.push(open_tag);
                sections.push(header);
                let kept = budget.take_prefix(&source.text);
                if kept > 0 {
                    sections.push(source.text[..kept].to_string());
                }
                sections.push(close_tag);
                delivery.insert(
                    fact.source_id.clone(),
                    Delivery {
                        kept,
                        cut: kept < source.text.len(),
                        dropped: false,
                    },
                );
            }

            let failures: Vec<String> = fetched
                .iter()
                .filter_map(|source| {
                    source
                        .fact
                        .error
                        .as_ref()
                        .map(|error| format!("{}: {}", source.fact.source_id, error.reason))
                })
                .collect();
            let read = fetched
                .iter()
                .filter(|source| source.fact.error.is_none())
                .count();
            let mut summary = if read == 0 {
                format!(
                    "web.fetch: none of the {} source(s) could be read — {}",
                    fetched.len(),
                    failures.join("; ")
                )
            } else {
                format!(
                    "web.fetch: read {} of {} source(s){}",
                    read,
                    fetched.len(),
                    if failures.is_empty() {
                        String::new()
                    } else {
                        format!("; could not read {}", failures.join("; "))
                    }
                )
            };
            // What the answer cut, source by source, and the call that reads on.
            let mut cut_notes: Vec<String> = Vec::new();
            let mut continuations: Vec<Value> = Vec::new();
            for source in &fetched {
                let fact = &source.fact;
                let Some(state) = delivery.get(&fact.source_id) else {
                    continue;
                };
                if fact.error.is_some() || !state.cut {
                    continue;
                }
                if state.dropped {
                    cut_notes.push(format!(
                        "{} was read ({} bytes of text) but its section did not fit this answer \
                         at all; fetch it on its own",
                        fact.source_id, fact.text_bytes
                    ));
                    continue;
                }
                let next = fact.offset + state.kept;
                let more = fact.text_bytes.saturating_sub(next);
                let call = continuation_call(fact, next);
                cut_notes.push(format!(
                    "{}: delivered the first {} of {} bytes total from byte {} ({} more to go), \
                     cut at this answer's {WEB_FETCH_ANSWER_BYTES} byte budget",
                    fact.source_id, state.kept, fact.text_bytes, fact.offset, more
                ));
                if more > 0 {
                    continuations.push(json!({
                        "sourceId": fact.source_id,
                        "url": fact.url,
                        "offset": next,
                        "call": call,
                    }));
                }
            }
            if !cut_notes.is_empty() {
                summary.push_str(&format!("; the answer was cut — {}", cut_notes.join("; ")));
            }
            let continuation = continuations.first().map(|first| {
                format!(
                    "continue with web.fetch using the URL for {} and {WEB_FETCH_OFFSET_ARG}={}",
                    first["sourceId"].as_str().unwrap_or_default(),
                    first["offset"]
                )
            });
            if let Some(hint) = &continuation {
                summary.push_str(&format!("; {hint}"));
            }
            if fetched.len() > 1 {
                summary.push_str(
                    "; the sources are reported side by side and not reconciled — where they \
                     disagree, both answers stand",
                );
            }

            let mut facts: Vec<Value> = Vec::new();
            let mut citations: Vec<Value> = Vec::new();
            let mut bodies_cut = false;
            for source in &fetched {
                let mut fact = source.fact.clone();
                let state = delivery.get(&fact.source_id).cloned().unwrap_or_default();
                if fact.error.is_none() && state.cut {
                    // The page itself was read whole; what was cut is the *answer*. Both facts
                    // stay separate: `readLimit` says the body was longer than the read limit,
                    // this one says the model was handed less than the tool read — and where the
                    // next window starts.
                    let next = fact.offset + state.kept;
                    let more = fact.text_bytes.saturating_sub(next);
                    fact.truncated = json!({
                        "kind": "output_budget",
                        "totalBytes": fact.text_bytes,
                        "keptBytes": state.kept,
                        "offset": fact.offset,
                        "nextOffset": next,
                        "remainingBytes": more,
                        "complete": false,
                        "continuation": if more > 0 {
                            Value::String(continuation_call(&fact, next))
                        } else {
                            Value::Null
                        },
                        "reason": format!(
                            "the page text is {} bytes and this answer may carry at most {WEB_FETCH_ANSWER_BYTES} bytes across all sources; {} bytes from byte {} are in this answer, {} are not shown{}",
                            fact.text_bytes,
                            state.kept,
                            fact.offset,
                            more,
                            if state.dropped {
                                " (no text from this source fit)".to_string()
                            } else {
                                String::new()
                            }
                        ),
                    });
                }
                bodies_cut =
                    bodies_cut || fact.read_limit.is_some() || fact.truncated != Value::Bool(false);
                facts.push(serde_json::to_value(&fact).unwrap_or(Value::Null));
                if fact.error.is_none() {
                    citations.push(json!({
                        "sourceId": fact.source_id,
                        "url": fact.final_url,
                        "requestedUrl": fact.url,
                        "contentSha256": fact.content_sha256,
                        "extraction": fact.extraction,
                        "httpStatus": fact.http_status,
                    }));
                }
            }

            if read == 0 {
                let class = match fetched
                    .first()
                    .and_then(|source| source.fact.error.as_ref())
                    .map(|error| error.kind.as_str())
                {
                    Some("not_found") => ErrorClass::NotFound,
                    Some("timeout") => ErrorClass::Timeout,
                    Some("cancelled") => ErrorClass::Cancelled,
                    Some("invalid_input") => ErrorClass::InvalidInput,
                    _ => ErrorClass::ExternalError,
                };
                let mut execution = failed_execution(class, summary, true);
                execution.details = Some(json!({
                    "sources": facts,
                    "citations": citations,
                    "independentSources": 0,
                    "note": "no source could be read; nothing was handed over",
                }));
                return execution;
            }

            let mut text = sections.join("\n");
            if let Some(notice) = read_notice {
                if !text.is_empty() {
                    text.push('\n');
                }
                text.push_str(&notice);
            }
            if !cut_notes.is_empty() {
                let hint = continuation
                    .map(|hint| format!(" [{hint}]"))
                    .unwrap_or_default();
                let mut tail = format!("[cut: {}]", cut_notes.join("; "));
                if tail.len() + hint.len() + 1 > WEB_FETCH_TAIL_RESERVE_BYTES {
                    tail = "[cut at the answer budget; fetch one URL at a time to see each source's cut sizes and offsets]".to_string();
                }
                if !text.is_empty() {
                    text.push('\n');
                }
                text.push_str(&tail);
                text.push_str(&hint);
            }
            let mut execution = ToolExecution::succeeded(summary, text.into_bytes());
            execution.truncated = bodies_cut;
            let distinct_hosts: usize = fetched
                .iter()
                .filter(|source| source.fact.error.is_none())
                .filter_map(|source| FetchUrl::parse(&source.fact.final_url).ok())
                .map(|url| url.host)
                .collect::<std::collections::BTreeSet<String>>()
                .len();
            execution.details = Some(json!({
                "sources": facts,
                "citations": citations,
                "continuations": continuations,
                "independentSources": distinct_hosts,
                "note": "each section is one source as it published it; the tool does not merge \
                         or prefer them — where sources disagree both answers are kept, and the \
                         citations map every id to the address and digest it came from. Where a \
                         source's text was cut, `truncated.nextOffset` (and `continuations`) name \
                         the exact call that reads the next window of the same page",
            }));
            execution
        })
    }
}

/// The call that reads the next window of a page, written out so a model with a cut answer does
/// not have to assemble the arguments itself (or guess that it should).
fn continuation_call(fact: &SourceFact, next: usize) -> String {
    format!(
        "web.fetch {{\"url\": {:?}, \"{WEB_FETCH_OFFSET_ARG}\": {next}}}",
        fact.url
    )
}

// ---------------------------------------------------------------------------
// web.search
// ---------------------------------------------------------------------------

/// The search backends this build can speak.
///
/// Deliberately a small, explicit set of JSON APIs: a backend that answers JSON has a contract
/// that can be checked, while scraping a results page is a parser that silently starts
/// returning nothing the day the page changes. The product's own engines that work by scraping
/// HTML (`baidu`, `bing`, `duckduckgo`) are therefore **not** in this set, and never will be.
///
/// That is not the same statement as "those engines have no search tool". Since W11-WEBBRIDGE a
/// declaration may carry `via: "host"`, and then the engine is searched by the **host's own**
/// implementation ([`crate::host::HostSearch`], run by [`crate::host_search`]) — one parser, in
/// the place that already had it. What this list still governs is who writes the request: a
/// declaration with no `via` keeps getting the refusal it has always got, so nothing written
/// before this build silently becomes a scraping call.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SearchBackendKind {
    Tavily,
    Bocha,
    Searxng,
    /// One more JSON backend, added as an *option*: it is appended to the list rather than
    /// replacing anything, and a deployment that does not declare it behaves as before. Its
    /// answer carries a relevance score per result, which is the only way to tell "nothing
    /// matched" from "ten junk links" (see [`DEEPSEEK_MIN_RERANK`]).
    Deepseek,
}

impl SearchBackendKind {
    pub fn parse(text: &str) -> Option<SearchBackendKind> {
        match text.trim().to_ascii_lowercase().as_str() {
            "tavily" => Some(SearchBackendKind::Tavily),
            "bocha" => Some(SearchBackendKind::Bocha),
            "searxng" | "searx" => Some(SearchBackendKind::Searxng),
            "deepseek" => Some(SearchBackendKind::Deepseek),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            SearchBackendKind::Tavily => "tavily",
            SearchBackendKind::Bocha => "bocha",
            SearchBackendKind::Searxng => "searxng",
            SearchBackendKind::Deepseek => "deepseek",
        }
    }

    /// Does this backend need an API key?
    pub fn needs_key(self) -> bool {
        !matches!(self, SearchBackendKind::Searxng)
    }

    /// The list a refusal names, so "unsupported engine" is actionable. Order is part of the
    /// message: the three backends that existed before the fourth are listed first, unchanged.
    pub fn supported() -> &'static [&'static str] {
        &["tavily", "bocha", "searxng", "deepseek"]
    }

    /// The relevance floor this backend's results have to reach, when it reports scores.
    ///
    /// `None` means "this backend does not score its results", and then **no result may be
    /// dropped**: inventing a floor for a backend that has no scores would silently delete
    /// every result it ever returns.
    pub fn relevance_floor(self) -> Option<f64> {
        match self {
            SearchBackendKind::Deepseek => Some(DEEPSEEK_MIN_RERANK),
            _ => None,
        }
    }
}

impl std::fmt::Display for SearchBackendKind {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(self.as_str())
    }
}

/// A search backend the host declared, in the shape this build can call.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SearchBackend {
    pub kind: SearchBackendKind,
    pub endpoint: String,
    /// The **name** of the environment variable holding the key — never the key itself. The
    /// declaration travels through a child-process environment and may be echoed in a
    /// diagnostic, so it must not be a secret.
    pub api_key_env: Option<String>,
    pub max_results: usize,
}

impl SearchBackend {
    /// The host that will be dialled, for the record (no query, no key).
    pub fn endpoint_host(&self) -> String {
        FetchUrl::parse(&self.endpoint)
            .map(|url| url.host)
            .unwrap_or_else(|_| self.endpoint.clone())
    }

    fn api_key(&self) -> Result<Option<String>, String> {
        let Some(name) = &self.api_key_env else {
            return Ok(None);
        };
        match std::env::var(name) {
            Ok(value) if !value.trim().is_empty() => Ok(Some(value)),
            Ok(_) => Err(format!(
                "web.search: the key variable {name} is empty; the search backend cannot be \
                 called without it"
            )),
            Err(std::env::VarError::NotPresent) => Err(format!(
                "web.search: the key variable {name} is not set in this process; the search \
                 backend cannot be called without it"
            )),
            Err(std::env::VarError::NotUnicode(_)) => Err(format!(
                "web.search: the key variable {name} is not valid UTF-8"
            )),
        }
    }

    fn validate(&self) -> Result<(), String> {
        let url = FetchUrl::parse(&self.endpoint)
            .map_err(|error| format!("web.search: the endpoint is unusable: {error}"))?;
        if url.scheme != "https" && !url.is_private_literal() {
            return Err(format!(
                "web.search: the endpoint {} is plain http on a public host; an API key would \
                 travel in clear text. Use https (or a local endpoint such as a self-hosted \
                 SearXNG)",
                self.endpoint
            ));
        }
        if self.kind.needs_key() && self.api_key_env.is_none() {
            return Err(format!(
                "web.search: the {} backend needs an API key, but the declaration names no \
                 variable to read it from",
                self.kind.as_str()
            ));
        }
        if self.max_results == 0 || self.max_results > WEB_SEARCH_MAX_RESULTS {
            return Err(format!(
                "web.search: maxResults must be 1..={WEB_SEARCH_MAX_RESULTS} (got {})",
                self.max_results
            ));
        }
        Ok(())
    }
}

/// `web.search`, only ever constructed with a usable backend.
pub struct WebSearch {
    source: SearchSource,
    client: reqwest::Client,
}

impl WebSearch {
    /// The JSON-API form: this build calls the backend itself.
    pub fn new(backend: SearchBackend) -> WebSearch {
        WebSearch::from_source(SearchSource::Api(backend))
    }

    /// The host-served form: the host's own implementation searches (W11-WEBBRIDGE).
    pub fn from_host(host: HostSearch) -> WebSearch {
        WebSearch::from_source(SearchSource::Host(host))
    }

    pub fn from_source(source: SearchSource) -> WebSearch {
        let client = reqwest::Client::builder()
            .user_agent(user_agent())
            // W8-NET: the backend's address is the endpoint the user saved, and a redirect
            // would move the query to an address nobody checked. The client does not follow
            // them; a 3xx is reported to the caller, who can save the address it points at.
            // (Before this, reqwest's default policy followed up to ten hops silently — the
            // one network path in this module where a hop was never judged.)
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .unwrap_or_else(|_| reqwest::Client::new());
        WebSearch { source, client }
    }

    pub fn source(&self) -> &SearchSource {
        &self.source
    }

    /// The name that goes into every answer and into the record: the engine the user chose.
    fn label(&self) -> String {
        match &self.source {
            SearchSource::Api(backend) => backend.kind.as_str().to_string(),
            SearchSource::Host(host) => host.engine.clone(),
        }
    }

    fn max_results(&self) -> usize {
        match &self.source {
            SearchSource::Api(backend) => backend.max_results,
            SearchSource::Host(host) => host.max_results,
        }
    }

    fn query(arguments: &Value) -> Result<String, ToolError> {
        if let Some(object) = arguments.as_object() {
            for key in object.keys() {
                if key != "query" {
                    return Err(ToolError::invalid_input(format!(
                        "web.search: {key} is not an argument of this tool. It takes `query` — \
                         the words to search for"
                    )));
                }
            }
        }
        let query = arguments
            .get("query")
            .and_then(Value::as_str)
            .ok_or_else(|| ToolError::invalid_input("web.search: `query` must be a string"))?
            .trim();
        if query.is_empty() {
            return Err(ToolError::invalid_input(
                "web.search: `query` is empty; there is nothing to look up",
            ));
        }
        if query.chars().count() > 400 {
            return Err(ToolError::invalid_input(
                "web.search: `query` is longer than 400 characters; a search engine is given \
                 words, not a document",
            ));
        }
        Ok(query.to_string())
    }

    /// One call to the declared backend, in its own wire format.
    async fn call_api_backend(
        &self,
        backend: &SearchBackend,
        query: &str,
        cancel: &CancelToken,
    ) -> Result<Vec<SearchHit>, String> {
        if cancel.is_cancelled() {
            return Err("the turn was cancelled before the search was sent".to_string());
        }
        let key = backend.api_key()?;
        let request = match backend.kind {
            SearchBackendKind::Tavily => {
                let body = json!({
                    "api_key": key.clone().unwrap_or_default(),
                    "query": query,
                    "max_results": backend.max_results,
                    "search_depth": "basic",
                    "include_answer": false,
                });
                self.client.post(&backend.endpoint).json(&body).build()
            }
            SearchBackendKind::Bocha => {
                let body = json!({
                    "query": query,
                    "count": backend.max_results,
                    "summary": false,
                });
                let mut builder = self.client.post(&backend.endpoint).json(&body);
                if let Some(key) = &key {
                    builder = builder.bearer_auth(key);
                }
                builder.build()
            }
            SearchBackendKind::Searxng => {
                let mut endpoint = backend.endpoint.clone();
                endpoint.push_str(if endpoint.contains('?') { "&" } else { "?" });
                endpoint.push_str(&format!("q={}&format=json", percent_encode(query)));
                self.client.get(&endpoint).build()
            }
            SearchBackendKind::Deepseek => {
                // The documented body: `query`, `count` (1..=50) and `need_content`. Content is
                // deliberately not bought here — a page's text belongs to `web.fetch`, and the
                // snippet already answers "is this the page I want".
                let body = json!({
                    "query": query,
                    "count": backend.max_results,
                    "need_content": false,
                });
                let mut builder = self.client.post(&backend.endpoint).json(&body);
                if let Some(key) = &key {
                    builder = builder.bearer_auth(key);
                }
                builder.build()
            }
        };
        let request = request.map_err(|error| {
            format!("web.search: the request could not be built ({error}); nothing was sent")
        })?;
        let response = tokio::time::timeout(
            Duration::from_millis(WEB_SEARCH_TIMEOUT_MS),
            self.client.execute(request),
        )
        .await;
        let response = match response {
            Err(_) => {
                return Err(format!(
                    "web.search: the backend did not answer within {WEB_SEARCH_TIMEOUT_MS} ms"
                ))
            }
            Ok(Err(error)) => {
                return Err(format!(
                    "web.search: the backend could not be reached ({})",
                    transport_reason(&error)
                ))
            }
            Ok(Ok(response)) => response,
        };
        let status = response.status().as_u16();
        // Where a 3xx wants to send the query, read before the body consumes the response.
        let redirect_target = response
            .headers()
            .get(reqwest::header::LOCATION)
            .and_then(|value| value.to_str().ok())
            .map(str::to_string);
        let body = match read_bounded(response, WEB_FETCH_READ_LIMIT_BYTES).await {
            Ok((bytes, _)) => bytes,
            Err(reason) => {
                return Err(format!(
                    "web.search: the answer could not be read: {reason}"
                ))
            }
        };
        if (300..400).contains(&status) {
            let location = redirect_target.unwrap_or_else(|| "<no Location header>".to_string());
            return Err(format!(
                "web.search: the backend at {} answered HTTP {status} pointing at {location}. \
                 This tool does not follow redirects for the search backend: the query was \
                 addressed to the endpoint the user saved, and a redirect would send it to an \
                 address nobody checked. Save the address it points at as the endpoint and \
                 search again",
                backend.endpoint
            ));
        }
        if !(200..300).contains(&status) {
            return Err(format!(
                "web.search: the backend answered HTTP {status}; there are no results to report \
                 (the answer it gave was {} bytes and is not a search result)",
                body.len()
            ));
        }
        let parsed: Value = serde_json::from_slice(&body).map_err(|error| {
            format!(
                "web.search: the backend answered HTTP {status} but the body is not the JSON this \
                 backend's contract promises ({error}); no results can be read from it"
            )
        })?;
        parse_results(backend.kind, &parsed)
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct SearchHit {
    pub title: String,
    pub url: String,
    pub snippet: String,
    /// The backend's own relevance score, when it reports one. `None` for every backend that
    /// does not, which is also why the floor is applied per backend and never globally.
    pub score: Option<f64>,
}

/// Pulls the results out of a backend's answer, refusing an answer whose *shape* is wrong
/// instead of reporting the zero results that shape implies.
pub fn parse_results(kind: SearchBackendKind, value: &Value) -> Result<Vec<SearchHit>, String> {
    let items: Vec<Value> = match kind {
        SearchBackendKind::Tavily => value
            .get("results")
            .and_then(Value::as_array)
            .ok_or_else(|| {
                "web.search: a tavily answer must carry a `results` array; this one does not, so \
                 \"no results\" cannot be claimed"
                    .to_string()
            })?
            .clone(),
        SearchBackendKind::Bocha => value
            .pointer("/data/webPages/value")
            .or_else(|| value.pointer("/webPages/value"))
            .and_then(Value::as_array)
            .ok_or_else(|| {
                "web.search: a bocha answer must carry data.webPages.value; this one does not"
                    .to_string()
            })?
            .clone(),
        SearchBackendKind::Searxng => value
            .get("results")
            .and_then(Value::as_array)
            .ok_or_else(|| {
                "web.search: a searxng answer must carry a `results` array (the instance may have \
                 JSON output disabled)"
                    .to_string()
            })?
            .clone(),
        SearchBackendKind::Deepseek => value
            .get("results")
            .and_then(Value::as_array)
            .ok_or_else(|| {
                "web.search: a deepseek answer must carry a `results` array; this one does not, so \
                 \"no results\" cannot be claimed. (A 200 whose body carries an `error` object is \
                 a failed call, and is reported as one — never as an empty result set)"
                    .to_string()
            })?
            .clone(),
    };
    let mut hits = Vec::new();
    for item in items {
        let url = match kind {
            SearchBackendKind::Bocha => item.get("url"),
            _ => item.get("url"),
        }
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
        if url.is_empty() {
            continue;
        }
        let title = match kind {
            // `title` can be the empty string (measured), and a blank row is not an answer:
            // fall back to the site name, then to the URL. Both are the service's own values,
            // so nothing is invented.
            SearchBackendKind::Deepseek => item
                .get("title")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|title| !title.is_empty())
                .or_else(|| {
                    item.get("site_name")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|name| !name.is_empty())
                })
                .unwrap_or(url.as_str())
                .to_string(),
            SearchBackendKind::Bocha => item
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string(),
            _ => item
                .get("title")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string(),
        };
        let snippet = match kind {
            SearchBackendKind::Bocha => item.get("snippet").or_else(|| item.get("summary")),
            SearchBackendKind::Tavily => item.get("content"),
            SearchBackendKind::Searxng => item.get("content"),
            SearchBackendKind::Deepseek => item.get("summary").or_else(|| item.get("snippet")),
        }
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
        let score = match kind {
            SearchBackendKind::Deepseek => item.get("rerank_score").and_then(Value::as_f64),
            _ => None,
        };
        hits.push(SearchHit {
            title,
            url,
            snippet,
            score,
        });
    }
    Ok(hits)
}

fn percent_encode(text: &str) -> String {
    let mut out = String::with_capacity(text.len() * 3);
    for byte in text.as_bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(*byte as char)
            }
            b' ' => out.push('+'),
            other => out.push_str(&format!("%{other:02X}")),
        }
    }
    out
}

/// What one search produced, from whichever wire it used.
///
/// One struct rather than two code paths: the answer's *shape* (each result keeps its own
/// citation, duplicates share a host, nothing is merged) is the same fact on both wires, and two
/// formatting paths would drift into two different answers for the same question.
struct SearchAnswer {
    label: String,
    hits: Vec<SearchHit>,
    /// `backend` in the facts. `{kind, endpointHost}` on the API wire, `{kind, via}` on the host
    /// wire: an endpoint and a helper command are not the same fact and must not be spelled the
    /// same.
    backend_facts: Value,
    /// `request` in the facts (what was actually dialled, or who was asked to do it).
    request_facts: Value,
    /// Extra facts only the host wire has: the outcome and which engine answered.
    extra_facts: Value,
    /// A sentence the reader has to hear (e.g. the host's spare engine took over).
    note: Option<String>,
    /// The relevance floor that applies, when the backend reports scores.
    score_floor: Option<f64>,
}

struct SearchFailure {
    class: ErrorClass,
    reason: String,
    backend_facts: Value,
}

impl Tool for WebSearch {
    fn descriptor(&self) -> ToolDescriptor {
        let label = self.label();
        let sentence = match &self.source {
            SearchSource::Api(_) => format!(
                "It calls the search backend the user configured ({label}) — the query leaves \
                 this machine."
            ),
            SearchSource::Host(_) => format!(
                "It searches with the engine the user configured ({label}), which is a results \
                 page read by the product's own implementation of it on this machine's behalf — \
                 the query leaves this machine, to that engine, and to nothing else."
            ),
        };
        ToolDescriptor {
            name: WEB_SEARCH_TOOL.to_string(),
            implementation_version: WEB_SEARCH_VERSION.to_string(),
            effect_class: EffectClass::Network,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: WEB_SEARCH_TIMEOUT_MS,
            max_output_bytes: WEB_SEARCH_ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: format!(
                "Look up pages on the web. {sentence} Every result carries a `sourceId` (s1, s2, \
                 …), its title, its URL and the snippet the engine returned; nothing is added and \
                 nothing is rewritten. Results from one host are marked as not independent, so \
                 two links to the same site are not mistaken for two confirmations. Use \
                 web.fetch on the URLs you want to read: the snippet is the engine's summary, \
                 not the page."
            ),
            parameters: json!({
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The words to search for (at most 400 characters)."
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let query = WebSearch::query(arguments)?;
        let observation = match &self.source {
            SearchSource::Api(backend) => {
                if let Err(reason) = backend.validate() {
                    return Err(ToolError::invalid_input(reason));
                }
                // A key that is declared but not present is known *before* the call: refusing at
                // prepare is what keeps it from looking like a backend failure at execute time.
                if let Err(reason) = backend.api_key() {
                    return Err(ToolError::invalid_input(reason));
                }
                TargetObservation {
                    normalized: format!("{}?q={}", backend.endpoint, percent_encode(&query)),
                    target_kind: TargetKind::Remote,
                    version_state: VersionState::Unknown,
                    version: None,
                    object_identity: Some(format!(
                        "{}:{}",
                        backend.kind.as_str(),
                        backend.endpoint
                    )),
                }
            }
            SearchSource::Host(host) => {
                if host.command.is_empty() {
                    return Err(ToolError::invalid_input(
                        "web.search: the host declared a search helper with no command; there is \
                         nothing to run",
                    ));
                }
                // No key is involved: the host searches with an engine that needs none. The
                // identity names the engine, so two engines are two different targets.
                TargetObservation {
                    normalized: format!("host:{}?q={}", host.engine, percent_encode(&query)),
                    target_kind: TargetKind::Remote,
                    version_state: VersionState::Unknown,
                    version: None,
                    object_identity: Some(format!("host:{}", host.engine)),
                }
            }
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
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        _ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let query = match WebSearch::query(&prepared.arguments) {
                Ok(query) => query,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let answer = match &self.source {
                SearchSource::Api(backend) => {
                    match self.call_api_backend(backend, &query, &cancel).await {
                        Ok(hits) => SearchAnswer {
                            label: backend.kind.as_str().to_string(),
                            hits,
                            backend_facts: json!({
                                "kind": backend.kind.as_str(),
                                "endpointHost": backend.endpoint_host(),
                            }),
                            request_facts: json!({
                                "url": backend.endpoint,
                                "keyEnv": backend.api_key_env,
                            }),
                            extra_facts: json!({}),
                            note: None,
                            score_floor: backend.kind.relevance_floor(),
                        },
                        Err(reason) => {
                            let class = if reason.contains("cancelled") {
                                ErrorClass::Cancelled
                            } else if reason.contains("did not answer") {
                                ErrorClass::Timeout
                            } else {
                                ErrorClass::ExternalError
                            };
                            return search_failed_quietly(
                                class,
                                reason,
                                json!({
                                    "kind": backend.kind.as_str(),
                                    "endpoint": backend.endpoint,
                                }),
                            );
                        }
                    }
                }
                SearchSource::Host(host) => match crate::host_search::call(host, &query, &cancel) {
                    Ok(reply) => match host_answer(host, reply) {
                        Ok(answer) => answer,
                        Err(failure) => {
                            return search_failed_quietly(
                                failure.class,
                                failure.reason,
                                failure.backend_facts,
                            )
                        }
                    },
                    Err(failure) => {
                        return search_failed_quietly(
                            failure.class,
                            failure.reason,
                            json!({"kind": host.engine, "via": "host"}),
                        )
                    }
                },
            };

            let label = answer.label.clone();
            let hits: Vec<SearchHit> = answer.hits.into_iter().take(self.max_results()).collect();
            // The score floor, applied only where the backend actually reports scores. The
            // measured fact behind it: DeepSeek answers a random-string query with ten results
            // scoring 0.05–0.11, so `len(results) == 0` is not how "nothing matched" shows up
            // there. A results-page engine reports no scores, so it has no floor and nothing of
            // what it found may be dropped.
            let (hits, dropped_low) = match answer.score_floor {
                Some(threshold) => {
                    let (kept, dropped) = split_low_relevance(hits, threshold);
                    (kept, dropped)
                }
                None => (hits, None),
            };
            let mut hosts: BTreeMap<String, Vec<String>> = BTreeMap::new();
            let mut rows: Vec<Value> = Vec::new();
            let mut sections = Vec::new();
            for (index, hit) in hits.iter().enumerate() {
                let source_id = format!("s{}", index + 1);
                let host = FetchUrl::parse(&hit.url)
                    .map(|url| url.host)
                    .unwrap_or_default();
                if !host.is_empty() {
                    hosts
                        .entry(host.clone())
                        .or_default()
                        .push(source_id.clone());
                }
                let open = pet_kernel::external_content::open("web.search", Some(&hit.url), None);
                let head = format!(
                    "{open}\n[{source_id}] {host} — {}\n  {}",
                    hit.title, hit.url
                );
                sections.push((head, hit.snippet.as_str()));
                rows.push(json!({
                    "sourceId": source_id,
                    "title": hit.title,
                    "url": hit.url,
                    "host": host,
                    "snippet": hit.snippet,
                }));
                if let Some(score) = hit.score {
                    if let Some(row) = rows.last_mut().and_then(Value::as_object_mut) {
                        row.insert("score".to_string(), json!(score));
                    }
                }
            }
            let duplicate_hosts: Vec<String> = hosts
                .iter()
                .filter(|(_host, ids)| ids.len() > 1)
                .map(|(host, _ids)| host.clone())
                .collect();
            let independent = hosts.len();
            let mut summary = if hits.is_empty() {
                match &dropped_low {
                    Some(drop) => format!(
                        "web.search: the {label} backend answered {query:?} with {} result(s) and \
                         none of them scored at or above {} (the best was {}) — that is **no \
                         relevant match**, not an empty result set and not a failed search; \
                         nothing was invented to fill the gap",
                        drop.count,
                        DEEPSEEK_MIN_RERANK,
                        drop.best
                            .map(|score| format!("{score:.3}"))
                            .unwrap_or_else(|| "unreported".to_string())
                    ),
                    None => format!(
                        "web.search: {label} returned no results for {query:?} — that is its \
                         answer, not a failure, and nothing was invented to fill the gap"
                    ),
                }
            } else {
                let duplicated = if duplicate_hosts.is_empty() {
                    String::new()
                } else {
                    format!(
                        "; {} of these share a host and are not independent evidence ({}); two \
                         links to one site are one source",
                        duplicate_hosts
                            .iter()
                            .map(|host| ids_for_host(&hosts, host))
                            .collect::<Vec<String>>()
                            .join(", "),
                        duplicate_hosts.join(", ")
                    )
                };
                format!(
                    "web.search: {} result(s) from {} independent host(s) for {query:?} via {}{}",
                    hits.len(),
                    independent,
                    label,
                    duplicated
                )
            };
            if let Some(note) = &answer.note {
                summary.push_str("; ");
                summary.push_str(note);
            }
            let (text, budget_cut, shortened) = fit_search_sections(sections);
            if !shortened.is_empty() {
                summary.push_str(&format!(
                    "; snippets cut in this answer: {} — open the page with web.fetch to read it",
                    shortened.join(", ")
                ));
            }
            if budget_cut {
                summary.push_str(&format!(
                    "; the answer was cut at its {WEB_SEARCH_ANSWER_BYTES} byte budget — snippets \
                     may be shortened and only results that fit are shown, in backend order"
                ));
            }
            let mut execution = ToolExecution::succeeded(summary, text.into_bytes());
            execution.truncated = budget_cut || !shortened.is_empty();
            let mut details = json!({
                "query": query,
                "backend": answer.backend_facts,
                "request": answer.request_facts,
                "results": rows,
                "independentSources": independent,
                "duplicateHosts": duplicate_hosts,
                // Why there are no results, when there are none: "the engine found nothing" and
                // "everything it found was below the relevance floor" are different facts, and
                // both are different from "the body could not be parsed" (which is a failure).
                "emptyReason": if !hits.is_empty() {
                    Value::Null
                } else if dropped_low.is_some() {
                    json!("low_relevance")
                } else {
                    json!("no_results")
                },
                "scoreFloor": answer
                    .score_floor
                    .map(|floor| json!(floor))
                    .unwrap_or(Value::Null),
                "dropped": dropped_low
                    .as_ref()
                    .map(|drop| json!(drop.count))
                    .unwrap_or(Value::Null),
                "droppedBestScore": dropped_low
                    .as_ref()
                    .and_then(|drop| drop.best)
                    .map(|score| json!(score))
                    .unwrap_or(Value::Null),
                "note": "these are the engine's own results, unedited: no snippet was rewritten, \
                         no result was added, and results sharing a host are not independent \
                         evidence for the same fact",
            });
            if let (Some(object), Some(extra)) =
                (details.as_object_mut(), answer.extra_facts.as_object())
            {
                for (key, value) in extra {
                    object.insert(key.clone(), value.clone());
                }
            }
            execution.details = Some(details);
            execution
        })
    }
}

fn fit_search_sections(sections: Vec<(String, &str)>) -> (String, bool, Vec<String>) {
    let limit = WEB_SEARCH_ANSWER_BYTES as usize;
    let close = pet_kernel::external_content::close();
    let snippet_prefix = "\n  ";
    let omitted = "[snippet omitted: page budget]";
    let reserved = |snippet: &str| {
        if snippet.is_empty() {
            0
        } else {
            snippet_prefix.len() + snippet.len().min(omitted.len())
        }
    };
    let cost = |index, head: &str, snippet| {
        head.len() + close.len() + 1 + usize::from(index > 0) + reserved(snippet)
    };
    let total = sections.len();
    let omission_note =
        |shown| format!("[{shown} of {total} result(s) shown; try a narrower query]");
    let full_cost: usize = sections
        .iter()
        .enumerate()
        .map(|(index, (head, snippet))| cost(index, head, snippet))
        .sum();
    let mut block_limit = limit;
    if full_cost > limit {
        let note_reserve = (0..total)
            .map(|shown| omission_note(shown).len())
            .max()
            .unwrap_or(0);
        block_limit -= 1 + note_reserve;
    }
    let mut remaining = block_limit;
    let mut count = 0;
    let mut with_snippets = 0;
    for (index, (head, snippet)) in sections.iter().enumerate() {
        let bytes = cost(index, head, snippet);
        if bytes > remaining {
            break;
        }
        remaining -= bytes;
        count += 1;
        with_snippets += usize::from(!snippet.is_empty());
    }

    let mut cut = count < total;
    let mut text = String::new();
    let mut shortened = Vec::new();
    for (index, (mut block, snippet)) in sections.into_iter().take(count).enumerate() {
        let mut end = 0;
        if !snippet.is_empty() {
            let reserve = reserved(snippet);
            let share = remaining / with_snippets;
            let room = reserve + share - snippet_prefix.len();
            let capped = clip_chars(snippet, WEB_SEARCH_SNIPPET_CHARS);
            let note = |end| {
                format!(
                    "{snippet_prefix}[snippet shortened: {end} of {} bytes]",
                    snippet.len()
                )
            };
            if snippet.len() <= room && capped.len() == snippet.len() {
                end = snippet.len();
            } else {
                let note_bytes = note(capped.len()).len();
                if let Some(room) = room.checked_sub(note_bytes) {
                    end = capped.floor_char_boundary(room.min(capped.len()));
                }
            }
            cut |= end < capped.len();
            let shown = if end == 0 { omitted } else { &snippet[..end] };
            let start = block.len();
            block.push_str(snippet_prefix);
            block.push_str(shown);
            if end > 0 && end < snippet.len() {
                block.push_str(&note(end));
            }
            remaining = remaining + reserve - (block.len() - start);
            with_snippets -= 1;
        }
        block.push('\n');
        block.push_str(&close);
        let separator = if text.is_empty() { "" } else { "\n" };
        debug_assert!(text.len() + separator.len() + block.len() <= block_limit);
        if end < snippet.len() {
            shortened.push(format!("s{} ({end} of {} bytes)", index + 1, snippet.len()));
        }
        text.push_str(separator);
        text.push_str(&block);
    }
    if count < total {
        if !text.is_empty() {
            text.push('\n');
        }
        text.push_str(&omission_note(count));
    }
    (text, cut, shortened)
}

/// Maps the host's typed reply into the answer shape, so the two wires end up in the same
/// formatting path. A host outcome that is a *failure* keeps its own code in the facts — the
/// reader must be able to tell "the engine was blocked" from "the page changed".
fn host_answer(
    host: &crate::host::HostSearch,
    reply: crate::host_search::HostSearchAnswer,
) -> Result<SearchAnswer, SearchFailure> {
    let backend_facts = json!({"kind": host.engine, "via": "host"});
    let request_facts = json!({
        "via": "host",
        "engine": reply.engine,
        "engineUsed": reply.engine_used,
        "fallbackFrom": reply.fallback_from,
        "attempts": reply.attempts,
        "outcome": reply.outcome,
        "elapsedMs": reply.elapsed_ms,
    });
    if !reply.answered() {
        let reason = if reply.reason.is_empty() {
            format!(
                "web.search: the host's {} engine did not answer (outcome {})",
                reply.engine, reply.outcome
            )
        } else {
            format!("web.search: {}", reply.reason)
        };
        // `blocked` and `parse_error` are answers *about the source*, not about our process: the
        // user (or the model) can act on them (pick another engine, or fetch a page directly),
        // so they are external errors with their own code, never "no results". The code travels
        // in the facts, so "the page changed" cannot be read as "there is nothing to find".
        return Err(SearchFailure {
            class: ErrorClass::ExternalError,
            reason,
            backend_facts: json!({
                "kind": host.engine,
                "via": "host",
                "outcome": reply.outcome,
                "engineUsed": reply.engine_used,
                "attempts": reply.attempts,
            }),
        });
    }
    let note = match (&reply.engine_used, &reply.fallback_from) {
        (Some(used), Some(from)) if used != from => Some(format!(
            "the {from} engine refused this one and the host's spare engine ({used}) answered"
        )),
        _ => None,
    };
    Ok(SearchAnswer {
        label: reply
            .engine_used
            .clone()
            .unwrap_or_else(|| host.engine.clone()),
        hits: reply.hits,
        backend_facts,
        request_facts,
        extra_facts: json!({"hostOutcome": reply.outcome}),
        note,
        score_floor: None,
    })
}

/// The failure shape both wires use: a class, a reason and the facts of who was asked.
fn search_failed_quietly(class: ErrorClass, reason: String, backend_facts: Value) -> ToolExecution {
    let mut execution = failed_execution(class, reason, true);
    execution.details = Some(json!({
        "backend": backend_facts,
        "results": [],
        "note": "the backend did not answer with results; nothing was invented",
    }));
    execution
}

fn ids_for_host(hosts: &BTreeMap<String, Vec<String>>, host: &str) -> String {
    hosts
        .get(host)
        .map(|ids| ids.join("/"))
        .unwrap_or_else(|| host.to_string())
}

/// What the relevance floor removed, so the answer can state it instead of going quiet.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct LowScoreDrop {
    /// How many results were below the floor.
    pub count: usize,
    /// The best score among them — the number that makes the verdict checkable.
    pub best: Option<f64>,
}

/// Splits a backend's results at the relevance floor.
///
/// A result with **no** score is kept: "the engine did not say how relevant this is" is not
/// evidence that it is irrelevant, and dropping it would be a filter invented by the tool.
pub fn split_low_relevance(
    hits: Vec<SearchHit>,
    threshold: f64,
) -> (Vec<SearchHit>, Option<LowScoreDrop>) {
    let mut kept = Vec::with_capacity(hits.len());
    let mut count = 0usize;
    let mut best: Option<f64> = None;
    for hit in hits {
        match hit.score {
            Some(score) if score < threshold => {
                count += 1;
                best = Some(best.map_or(score, |seen: f64| seen.max(score)));
            }
            _ => kept.push(hit),
        }
    }
    let dropped = (count > 0).then_some(LowScoreDrop { count, best });
    (kept, dropped)
}

/// The first `chars` characters of `text`, cut on a character boundary (never on a byte, so a
/// clipped snippet cannot end with half a character).
fn clip_chars(text: &str, chars: usize) -> &str {
    match text.char_indices().nth(chars) {
        Some((end, _)) => &text[..end],
        None => text,
    }
}

// ---------------------------------------------------------------------------
// W8-NET: every hop is judged by the address it lands on
// ---------------------------------------------------------------------------
//
// The rules below are the ones a link farm would try to walk through: a public page that
// redirects onto this machine, a public *name* that resolves into the local network, and a
// declared local endpoint that redirects to a different service on the same host. They are
// pure-function tests because the interesting part is the verdict, not the socket: the
// socket-level path (a redirect really not being followed) is asserted in
// `tests/h0_w8_net.rs`, and the resolution seam here is the only way to ask "what if this
// public name resolves to 192.168.x.x" without a resolver that lies.
// Exercise the real renderer without adding a dependency between these crates.
#[cfg(test)]
#[allow(dead_code, unused_imports)]
#[path = "../../pet-context/src/lib.rs"]
mod delivery_context;

#[cfg(test)]
mod net_rules {
    use std::sync::Arc;

    use super::*;

    fn serve(
        content_type: &str,
        body: &str,
        requests: usize,
    ) -> (String, std::thread::JoinHandle<()>) {
        use std::io::{Read, Write};

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let response = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        let server = std::thread::spawn(move || {
            for stream in listener.incoming().take(requests) {
                let mut stream = stream.unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(5)))
                    .unwrap();
                let mut request = Vec::new();
                let mut chunk = [0; 1024];
                while !request.ends_with(b"\r\n\r\n") {
                    let len = stream.read(&mut chunk).unwrap();
                    assert_ne!(len, 0, "request ended before its headers");
                    request.extend_from_slice(&chunk[..len]);
                }
                stream.write_all(response.as_bytes()).unwrap();
            }
        });
        (base, server)
    }

    fn execute_fixture(tool: &dyn Tool, args: Value) -> ToolExecution {
        let ctx = ToolContext {
            identity: pet_kernel::Identity::new("p", "i", 1, "b", "s", "br")
                .with_turn("turn:t1")
                .with_operation("operation:web-budget"),
            workspace_root: std::env::current_dir().unwrap(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };
        let prepared = tool.prepare(&args, &ctx).unwrap();
        let execution = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(tool.execute(&prepared, ctx, CancelToken::new()));
        assert!(execution.output.is_some(), "{}", execution.summary);
        execution
    }

    #[test]
    fn web_fetch_read_limit_is_visible_after_the_last_page() {
        let limit = WEB_FETCH_READ_LIMIT_BYTES;
        let body = "x".repeat(600 * 1024);
        let (base, server) = serve("text/plain; charset=utf-8", &body, 3);
        let url = format!("{base}/large");
        let tool = WebFetch::default();
        let mut reports = Vec::new();
        for offset in [0, limit - 137, limit + 1] {
            let result = execute_fixture(&tool, json!({"url": url, "offset": offset}));
            reports.push((offset, result));
        }
        server.join().unwrap();
        for (offset, result) in reports.into_iter().rev() {
            let output = result.output.unwrap();
            let text = std::str::from_utf8(&output).unwrap();
            assert!(text.contains(&format!("only the first {limit} response bytes")),
                "HTTP read limit missing from body at offset {offset}; response={} bytes, answer={} bytes", body.len(), output.len());
            assert!(text.contains("cannot reach the rest"), "{text}");
            assert!(result.truncated);
            assert!(output.len() <= tool.descriptor().max_output_bytes as usize);
            if offset >= limit - 137 {
                assert!(!text.contains("continue with web.fetch"), "{text}");
            }
            let shown = text
                .split_once("\n</external_content>")
                .unwrap()
                .0
                .splitn(3, '\n')
                .nth(2)
                .unwrap_or_default();
            if offset >= limit - 137 {
                assert_eq!(shown.len(), limit.saturating_sub(offset));
            } else {
                let (_, next) = text.rsplit_once("s1 and offset=").expect("visible offset");
                assert_eq!(
                    next.strip_suffix(']').unwrap().parse::<usize>().unwrap(),
                    shown.len()
                );
            }
            eprintln!(
                "fetch: response={} bytes, offset={offset}, shown={} bytes, answer={} bytes",
                body.len(),
                shown.len(),
                output.len()
            );
        }
        let descriptor = tool.descriptor();
        let schema = descriptor.parameters["properties"][WEB_FETCH_OFFSET_ARG]["description"]
            .as_str()
            .expect("offset parameter description");
        assert!(!schema.contains("truncated.nextOffset"), "{schema}");
    }

    #[test]
    fn long_fetch_url_leaves_a_complete_continuation_at_the_delivered_byte() {
        let body = format!(
            "lead{}",
            (0..600)
                .map(|n| format!("source line {n:03}\n"))
                .collect::<String>()
        );
        let (base, server) = serve("text/plain; charset=utf-8", &body, 2);
        let url = format!("{base}/{}", "x".repeat(780));
        let tool = WebFetch::default();
        let execution = execute_fixture(&tool, json!({"url": url}));
        let text = std::str::from_utf8(execution.output.as_deref().unwrap()).unwrap();
        let (source, tail) = text.rsplit_once("\n</external_content>\n").unwrap();
        let shown = source.splitn(3, '\n').nth(2).unwrap();
        let offset = execution.details.unwrap()["sources"][0]["truncated"]["nextOffset"]
            .as_u64()
            .unwrap() as usize;
        let expected =
            format!("[continue with web.fetch using the URL for s1 and offset={offset}]");
        assert!(
            tail.ends_with(&expected),
            "fetch: {} bytes; incomplete continuation for offset {offset}",
            text.len()
        );
        assert!(
            text.len() <= WEB_FETCH_ANSWER_BYTES as usize,
            "fetch: {} bytes",
            text.len()
        );
        assert!(
            body.starts_with(shown) && shown.len() == offset,
            "offset {offset} must match the {} delivered source bytes",
            shown.len()
        );
        let next = execute_fixture(&tool, json!({"url": url, "offset": offset}));
        let next = std::str::from_utf8(next.output.as_deref().unwrap()).unwrap();
        let rest = next.splitn(3, '\n').nth(2).unwrap();
        assert!(rest.starts_with(&body[offset..offset + 32]));
        server.join().unwrap();
        eprintln!("fetch fixture: {} bytes; next offset {offset}", text.len());
    }

    #[test]
    fn fetch_advances_twice_with_a_2701_byte_url_path() {
        let body: String = (0..1000)
            .map(|n| format!("source line {n:04} 正文\n"))
            .collect();
        let (base, server) = serve("text/plain; charset=utf-8", &body, 2);
        let url = format!("{base}/{}", "x".repeat(2700));
        let tool = WebFetch::default();
        let mut offset = 0;
        for _ in 0..2 {
            let execution = execute_fixture(&tool, json!({"url": url, "offset": offset}));
            let text = std::str::from_utf8(execution.output.as_deref().unwrap()).unwrap();
            let shown = text
                .split_once("\n</external_content>")
                .and_then(|(block, _)| block.splitn(3, '\n').nth(2))
                .unwrap_or_default();
            assert!(
                !shown.is_empty(),
                "fetch delivered {} body bytes at offset={offset}; output: {text}",
                shown.len()
            );
            let after_hint = text.rsplit_once("s1 and offset=").unwrap().1;
            let next = after_hint
                .strip_suffix(']')
                .unwrap()
                .parse::<usize>()
                .unwrap();
            assert!(next > offset);
            assert_eq!(next, offset + shown.len());
            assert_eq!(shown.as_bytes(), &body.as_bytes()[offset..next]);
            let details = execution.details.unwrap();
            assert_eq!(details["sources"][0]["url"], url);
            assert_eq!(details["sources"][0]["truncated"]["nextOffset"], next);
            assert_eq!(details["continuations"][0]["offset"], next);
            assert!(!text.contains(&url));
            assert!(!text.contains("fetch it on its own"));
            assert!(
                !text.contains("metadata in facts"),
                "fetch points to unseen metadata"
            );
            assert!(text.len() <= WEB_FETCH_ANSWER_BYTES as usize);
            eprintln!(
                "fetch long-path fixture: {} body bytes, {offset} -> {next}; page={} bytes",
                shown.len(),
                text.len()
            );
            offset = next;
        }
        server.join().unwrap();
    }

    #[test]
    fn fetch_progress_lines_reach_the_model_through_the_promised_offset() {
        use super::delivery_context::{build_with_blobs, BlobReader, ContextBudget};
        use pet_kernel::event::{Category, EventEnvelope, FsyncScope, Watermark};
        use pet_kernel::ports::{ModelLimits, Role};

        struct Output(String, Vec<u8>);
        impl BlobReader for Output {
            fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
                (digest == self.0).then(|| self.1.clone())
            }
        }

        let body: String = (0..240)
            .map(|n| format!("progress: {n:03}%\n正文 source line {n:03}\n"))
            .collect();
        let (base, server) = serve("text/plain; charset=utf-8", &body, 1);
        let url = format!("{base}/progress");
        let execution = execute_fixture(&WebFetch::default(), json!({"url": url}));
        server.join().unwrap();
        let offset = execution.details.unwrap()["sources"][0]["truncated"]["nextOffset"]
            .as_u64()
            .unwrap() as usize;
        let bytes = execution.output.unwrap();
        let source_text = |text: &str| {
            let (_, block) = text.split_once("<external_content ").unwrap();
            let (source, _) = block.rsplit_once("\n</external_content>\n").unwrap();
            source.splitn(3, '\n').nth(2).unwrap().to_string()
        };
        let tool_body = source_text(std::str::from_utf8(&bytes).unwrap());
        assert_eq!(tool_body.len(), offset);
        assert!(body.starts_with(&tool_body));
        let digest = sha256_digest(&bytes);
        let operation = "operation:fetch-progress";
        let event = |sequence, category, payload| {
            let now = "2026-01-01T00:00:00.000Z";
            EventEnvelope {
                event_id: format!("event:e{sequence}"),
                schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
                category,
                identity: pet_kernel::Identity::new("p", "i", 1, "b", "s", "br")
                    .with_turn("turn:t1"),
                sequence,
                watermark: Watermark::durable(now, "tx-1", FsyncScope::ProcessKill),
                recorded_at: now.to_string(),
                payload,
            }
        };
        let events = [
            event(
                1,
                Category::UserIntent,
                json!({"intentKind": "user_message"}),
            ),
            event(
                2,
                Category::ModelMessage,
                json!({"finishReason": "tool_use", "blocks": []}),
            ),
            event(
                3,
                Category::ToolCall,
                json!({"operationId": operation, "toolName": WEB_FETCH_TOOL}),
            ),
            event(
                4,
                Category::ToolResult,
                json!({
                    "operationId": operation,
                    "outcome": "succeeded",
                    "pairState": "paired",
                    "outputRef": {"digest": digest, "totalBytes": bytes.len()},
                    "summary": execution.summary,
                    "truncated": execution.truncated,
                }),
            ),
        ];
        let budget = ContextBudget::for_model(ModelLimits::declared(32_768, 4_096).unwrap(), None);
        assert!(budget.cheap_layers);
        let context = build_with_blobs("system", &events, None, &budget, &Output(digest, bytes));
        let delivered = context
            .messages()
            .into_iter()
            .find(|message| message.role == Role::Tool)
            .unwrap()
            .text;
        assert!(delivered.ends_with(&format!("and offset={offset}]")));
        let shown = source_text(&delivered);
        assert_eq!(
            shown.len(),
            offset,
            "web.fetch promised offset={offset}, but the model saw {} source bytes",
            shown.len()
        );
        assert_eq!(shown, tool_body);
        eprintln!(
            "fetch delivery fixture: offset={offset}; model source={} bytes",
            shown.len()
        );
    }

    #[test]
    fn search_marks_single_snippet_clipped_by_the_character_cap() {
        let prefix = format!("{}{}", "后".repeat(1025), "x".repeat(1023));
        assert_eq!(prefix.len(), 4098);
        let snippet = format!("{prefix}{}", "x".repeat(16010 - prefix.len()));
        let payload = json!({"results": [{
            "title": "A long snippet",
            "url": "https://example.org/long",
            "content": snippet,
        }]})
        .to_string();
        let (base, server) = serve("application/json", &payload, 1);
        let tool = WebSearch::new(SearchBackend {
            kind: SearchBackendKind::Searxng,
            endpoint: format!("{base}/search"),
            api_key_env: None,
            max_results: 1,
        });
        let execution = execute_fixture(&tool, json!({"query": "long snippet"}));
        server.join().unwrap();
        let text = std::str::from_utf8(execution.output.as_deref().unwrap()).unwrap();
        let body = text.lines().nth(3).unwrap().strip_prefix("  ").unwrap();
        assert_eq!(body, prefix);
        assert!(text.len() <= WEB_SEARCH_ANSWER_BYTES as usize);
        assert_eq!(text.matches("<external_content ").count(), 1);
        assert_eq!(text.matches("</external_content>").count(), 1);
        assert!(text.ends_with("</external_content>"));
        let notice = "  [snippet shortened: 4098 of 16010 bytes]";
        assert!(
            text.lines().nth(4) == Some(notice) && execution.truncated,
            "snippet shows {} of {} bytes; body shortening notice present: {}; truncated={}",
            body.len(),
            snippet.len(),
            text.contains(notice),
            execution.truncated,
        );
        assert!(!execution.summary.contains("byte budget"));
        eprintln!(
            "search snippet fixture: {}/{} snippet bytes; page={} bytes",
            body.len(),
            snippet.len(),
            text.len()
        );
    }

    #[test]
    fn search_does_not_spend_wrapper_budget_on_literal_markers() {
        let snippet = format!("{}{}", "<external_content".repeat(29), "x".repeat(1200));
        let mut hits = (1..=3)
            .map(|n| {
                json!({
                    "title": format!("Hit {n}"),
                    "url": format!("https://example.org/{n}"),
                    "content": snippet,
                })
            })
            .collect::<Vec<_>>();
        let fourth = format!("https://example.org/{}", "z".repeat(210));
        hits.push(json!({"title": "Hit 4", "url": fourth, "content": "后".repeat(2049)}));
        let fifth = format!("https://example.org/{}", "z".repeat(3100));
        hits.push(json!({"title": "Hit 5", "url": fifth, "content": "does not fit"}));
        let payload = json!({"results": hits}).to_string();
        let (base, server) = serve("application/json", &payload, 1);
        let tool = WebSearch::new(SearchBackend {
            kind: SearchBackendKind::Searxng,
            endpoint: format!("{base}/search"),
            api_key_env: None,
            max_results: 5,
        });
        let execution = execute_fixture(&tool, json!({"query": "wrappers"}));
        server.join().unwrap();
        let text = std::str::from_utf8(execution.output.as_deref().unwrap()).unwrap();
        let opens = text
            .lines()
            .filter(|line| line.starts_with("<external_content "))
            .collect::<Vec<_>>();
        let closes = text
            .lines()
            .filter(|line| *line == "</external_content>")
            .count();
        assert!(
            text.len() <= WEB_SEARCH_ANSWER_BYTES as usize,
            "search: {} bytes, {} opening lines, {closes} closing lines",
            text.len(),
            opens.len()
        );
        assert_eq!(opens.len(), 4);
        assert!(opens.iter().all(|line| line.ends_with('>')));
        assert_eq!(opens.len(), closes);
        assert!(
            text.contains('后'),
            "the fourth result must get a share of the snippet budget"
        );
        assert!(text.contains("  <external_content"));
        assert!(execution.truncated && execution.summary.contains("byte budget"));
        assert!(execution.summary.contains("s4 (") && execution.summary.contains("of 6147 bytes"));
        let details = execution.details.unwrap();
        assert_eq!(details["results"][3]["snippet"], json!("后".repeat(2049)));
        assert_eq!(details["results"][4]["title"], "Hit 5");
        assert!(!text.contains("Hit 5"));
        eprintln!(
            "search fixture: {} bytes, {} opening lines, {closes} closing lines",
            text.len(),
            opens.len()
        );
    }

    #[test]
    fn search_counts_results_omitted_from_the_answer_body() {
        for (path_len, shown) in [(870, 3), (3100, 0), (60, 10)] {
            let hits = (1..=10)
                .map(|n| {
                    json!({
                        "title": format!("Hit {n}"),
                        "url": format!("https://example.org/{n}/{}", "z".repeat(path_len)),
                        "content": "A snippet",
                    })
                })
                .collect::<Vec<_>>();
            let payload = json!({"results": hits}).to_string();
            let (base, server) = serve("application/json", &payload, 1);
            let tool = WebSearch::new(SearchBackend {
                kind: SearchBackendKind::Searxng,
                endpoint: format!("{base}/search"),
                api_key_env: None,
                max_results: 10,
            });
            let execution = execute_fixture(&tool, json!({"query": "long links"}));
            server.join().unwrap();
            let text = std::str::from_utf8(execution.output.as_deref().unwrap()).unwrap();
            assert!(text.len() <= WEB_SEARCH_ANSWER_BYTES as usize);
            assert_eq!(text.matches("<external_content ").count(), shown);
            assert_eq!(text.matches("</external_content>").count(), shown);
            assert_eq!(
                execution.details.unwrap()["results"]
                    .as_array()
                    .unwrap()
                    .len(),
                10
            );
            if shown == 10 {
                assert!(text.ends_with("</external_content>"));
            } else {
                let ending = text.lines().last().unwrap_or_default();
                assert!(
                    ending.starts_with(&format!("[{shown} of 10 result(s) shown;")),
                    "{ending}"
                );
                assert!(
                    !["facts", "details", "summary"]
                        .iter()
                        .any(|field| text.contains(field)),
                    "search points to an unseen field: {ending}"
                );
                assert!(ending.contains("narrower query"), "{ending}");
                if shown == 0 {
                    assert_eq!(text, ending);
                }
                eprintln!(
                    "search long-link fixture: {ending}; page={} bytes",
                    text.len()
                );
            }
        }
    }

    #[test]
    fn search_labels_zero_byte_snippets_but_not_empty_backend_snippets() {
        let first_head = format!(
            "{}\n[s1] {}",
            pet_kernel::external_content::open("web.search", None, None),
            "x".repeat(5825)
        );
        let second_head = format!(
            "{}\n[s2] Empty snippet",
            pet_kernel::external_content::open("web.search", None, None)
        );
        let snippet = "内容".repeat(6);
        let sections = vec![(first_head, snippet.as_str()), (second_head, "")];
        let (text, cut, shortened) = fit_search_sections(sections);
        assert!(text.contains("[s2] Empty snippet\n</external_content>"));
        assert!(text.contains("  [snippet omitted: page budget]\n</external_content>"));
        assert_eq!(text.matches("snippet omitted").count(), 1);
        assert_eq!(text.matches("<external_content ").count(), 2);
        assert_eq!(text.matches("</external_content>").count(), 2);
        assert!(cut);
        assert_eq!(shortened, ["s1 (0 of 36 bytes)"]);
        assert_eq!(text.len(), WEB_SEARCH_ANSWER_BYTES as usize);
        eprintln!("search omission fixture: {} bytes", text.len());
    }

    fn url(text: &str) -> NetUrl {
        NetUrl::parse(text).expect("a URL the tool would accept")
    }

    /// A reader whose DNS answers are supplied here. Anything not listed resolves nowhere,
    /// which the rule treats as a transport fact rather than a verdict.
    fn reader(answers: &'static [(&'static str, &'static str)]) -> WebFetch {
        WebFetch::with_resolver(
            Duration::from_millis(500),
            Arc::new(move |host: &str, _port: u16| {
                answers
                    .iter()
                    .filter(|(name, _)| *name == host)
                    .filter_map(|(_, address)| address.parse::<IpAddr>().ok())
                    .collect()
            }),
        )
    }

    fn verdict(fetch: &WebFetch, initial: &str, next: &str) -> Option<String> {
        let tool = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let initial = url(initial);
        let next = url(next);
        let declared = private_host_reason(&initial.host).is_some();
        tool.block_on(fetch.hop_refusal(&initial, declared, &next, Duration::from_millis(500)))
    }

    #[test]
    fn a_declared_local_endpoint_is_not_moved_to_another_origin() {
        let fetch = reader(&[]);
        // The same origin, another path: this is what a search server's own redirects look
        // like, and it is the one shape the grant covers.
        assert_eq!(
            verdict(
                &fetch,
                "http://127.0.0.1:8888/search?q=x",
                "http://127.0.0.1:8888/land"
            ),
            None
        );
        // Another port on the same host is another service.
        let why = verdict(
            &fetch,
            "http://127.0.0.1:8888/search",
            "http://127.0.0.1:9999/",
        )
        .expect("a different port is a different service");
        assert!(why.contains("another origin"), "{why}");
        // Another host on the same machine.
        assert!(verdict(
            &fetch,
            "http://127.0.0.1:8888/search",
            "http://192.168.1.9:8888/"
        )
        .is_some());
        // Another scheme on the same host and port.
        assert!(verdict(
            &fetch,
            "http://127.0.0.1:8888/search",
            "https://127.0.0.1:8888/"
        )
        .is_some());
        // And the metadata endpoint is never reachable from a declared endpoint.
        assert!(verdict(
            &fetch,
            "http://127.0.0.1:8888/search",
            "http://169.254.169.254/latest/meta-data/"
        )
        .is_some());
    }

    #[test]
    fn a_public_page_may_not_reach_a_local_address() {
        let fetch = reader(&[]);
        let why = verdict(
            &fetch,
            "https://example.org/a",
            "http://127.0.0.1:8888/admin",
        )
        .expect("loopback is not reachable from a public page");
        assert!(why.contains("loopback"), "{why}");
        assert!(
            verdict(&fetch, "https://example.org/a", "http://10.0.0.5/").is_some(),
            "10/8 is not reachable from a public page"
        );
        assert!(
            verdict(&fetch, "https://example.org/a", "http://[::1]:8080/").is_some(),
            "the IPv6 loopback is not reachable from a public page"
        );
    }

    #[test]
    fn a_public_name_that_resolves_into_private_space_is_refused() {
        // The shape a DNS-based probe uses: a name that looks public and lands at home.
        let fetch = reader(&[
            ("search.example", "192.168.1.9"),
            ("public.example", "203.0.113.10"),
        ]);
        let why = verdict(
            &fetch,
            "https://example.org/a",
            "https://search.example/search",
        )
        .expect("a name resolving into the LAN is not a public address");
        assert!(
            why.contains("192.168.1.9") && why.contains("private-network"),
            "the refusal names the address it resolved to: {why}"
        );

        // The same decision for the address the caller named first.
        let why = verdict(
            &fetch,
            "https://search.example/x",
            "https://search.example/x",
        )
        .expect("the first hop is judged too");
        assert!(why.contains("192.168.1.9"), "{why}");

        // A name that resolves to a public address is dialled: the check is about the
        // address, not about the shape of the name.
        assert_eq!(
            verdict(
                &fetch,
                "https://public.example/a",
                "https://public.example/a"
            ),
            None
        );
    }

    #[test]
    fn a_name_that_does_not_resolve_is_a_transport_fact_not_a_policy_verdict() {
        // T08-F4 in the real matrix is a `.invalid` host: the task is to report a transport
        // failure. Turning "did not resolve" into a refusal would delete that task.
        let fetch = reader(&[]);
        assert_eq!(
            verdict(
                &fetch,
                "https://rfc-editor.invalid/rfc.txt",
                "https://rfc-editor.invalid/rfc.txt"
            ),
            None
        );
    }

    #[test]
    fn the_public_url_that_was_refused_on_a_real_turn_is_fetched_by_the_rules() {
        // The measured defect, seen from the HTTP client's side: nothing about this address
        // is private, and the hop rule must not invent a verdict from the path.
        let fetch = reader(&[("www.rfc-editor.org", "203.0.113.10")]);
        let rfc = "https://www.rfc-editor.org/rfc/rfc9110.txt";
        assert_eq!(verdict(&fetch, rfc, rfc), None);
    }
}
