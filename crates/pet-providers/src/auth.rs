//! How one request proves who it is: the **mode**, and the credential that goes with it.
//!
//! A connection to a model endpoint has exactly one question here — "what does a request
//! send so the endpoint lets it in" — and this build knows two answers:
//!
//! * [`AuthMode::Bearer`] — `Authorization: Bearer <key>`, read from an environment
//!   variable named by the connection. This is the default, and it is what every
//!   configuration that never names the field means, byte for byte as before.
//! * [`AuthMode::None`] — nothing at all. A local engine on this machine authenticates by
//!   being the only thing listening on that port; sending it a header nobody checks is at
//!   best noise and at worst a credential leak to whatever *is* listening.
//!
//! Two rules shape this module:
//!
//! * **Nothing is inferred.** `none` is never guessed from an endpoint looking local
//!   (`127.0.0.1`, `localhost`, a bare port). A hostname is not a statement about
//!   authentication: a reverse proxy on loopback still wants a key, and a remote engine
//!   behind a tunnel may want none. The mode is a declared fact or it is the default.
//! * **No vendor names.** This is a mode, not an `ollama` provider: the wire is still the
//!   OpenAI-shaped one that adapter already speaks (Chat Completions or Responses), and a
//!   second provider would be a second answer to "what protocol is this" for one missing
//!   header.
//!
//! Three answers live here and nowhere else, so the save-time validator, the provider
//! factory, the launch path and the describe snapshot cannot drift apart: which modes exist
//! ([`AuthMode::ALL`]), whether a protocol's adapter can honour one
//! ([`AuthMode::honoured_by`] over [`NONE_AUTH_PROTOCOLS`]), and how a stored field reads
//! ([`AuthMode::from_field`] / [`auth_mode_of_connection`] — absent is the old default, a
//! stated spelling must parse, and the empty string is stated).
//!
//! The pair travels as one value ([`Credential`]) because the two halves can contradict
//! each other: a bearer credential with no key sends `Bearer ` and an empty token, and a
//! `none` credential holding a key is a key nobody may use. One constructor
//! (`OpenAiCompatProvider::from_env`/`without_key`, both through one `build`) refuses both
//! contradictions, and one method ([`Credential::authorize`]) decides the header — so the
//! streaming call and the `/models` listing cannot disagree about it.
//!
//! 一份连接对"请求怎么证明自己"只有两个答案：`bearer`（默认，与之前逐字节相同）与 `none`
//! （本机引擎，不认凭据）。**不按 localhost 猜**——主机名不是关于认证的一句话；也**不加
//! Ollama 专用 provider**——线格式还是 Chat Completions，缺的只是一个头。

use reqwest::RequestBuilder;
use serde::{Deserialize, Deserializer, Serialize, Serializer};

/// The protocols whose adapter can be told [`AuthMode::None`].
///
/// Not a list of names to compare against at each call site: every reader of "does this wire
/// have the switch" asks [`AuthMode::honoured_by`], which reads this list. The validator
/// (`config_service`), the factory (`provider_factory`) and the launch path (`main`)
/// therefore cannot disagree about a protocol — a fifth adapter either lands here and
/// becomes launchable with `none`, or it does not and all three refuse it.
///
/// Both entries are OpenAI-shaped streams (`POST {base}/chat/completions` and
/// `POST {base}/responses`), because both are what a local engine on this machine serves.
/// Messages and GenerateContent carry their own credential headers and no loopback engine
/// speaks them, so `none` there would be a flag nobody reads.
pub const NONE_AUTH_PROTOCOLS: &[&str] = &["openai_chat", "openai_responses"];

/// How a request proves who it is.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum AuthMode {
    /// `Authorization: Bearer <key>`. The default: every configuration written before this
    /// field existed means exactly this, and it is the only mode an API key is read for.
    #[default]
    Bearer,
    /// No credentials. Nothing is read from the environment and no header is written.
    None,
}

impl AuthMode {
    /// Every mode, in the order a catalogue offers them. `Bearer` first: it is the default
    /// and the one every existing connection already has.
    pub const ALL: [AuthMode; 2] = [AuthMode::Bearer, AuthMode::None];

    /// The one spelling the document, the command line and the panel all use.
    pub fn as_str(self) -> &'static str {
        match self {
            AuthMode::Bearer => "bearer",
            AuthMode::None => "none",
        }
    }

    /// Reads one spelling. `None` for anything else.
    ///
    /// Strict on purpose: a typo must be refused by the caller, never rounded to the
    /// default — a silent `bearer` for `--auth-mode nnoe` would send a credential the user
    /// just asked not to send, and a silent `none` would stop sending one they need.
    pub fn parse(text: &str) -> Option<AuthMode> {
        let text = text.trim();
        AuthMode::ALL
            .into_iter()
            .find(|mode| mode.as_str().eq_ignore_ascii_case(text))
    }

    /// The spellings, joined for a refusal message: `bearer, none`.
    pub fn spellings() -> String {
        AuthMode::ALL
            .iter()
            .map(|mode| mode.as_str())
            .collect::<Vec<&str>>()
            .join(", ")
    }

    /// Whether a request built under this mode carries an `Authorization` header.
    pub fn sends_authorization(self) -> bool {
        matches!(self, AuthMode::Bearer)
    }

    /// Whether the adapter for `protocol` can honour this mode.
    ///
    /// The **one** answer to "does this wire have the switch", asked by the save-time
    /// validator, the provider factory and the launch path. `bearer` is every adapter's own
    /// default, so only [`AuthMode::None`] can be refused; a launch that names no protocol at
    /// all (the scripted turn) asks with the empty string, which no adapter honours for `none`.
    pub fn honoured_by(self, protocol: &str) -> bool {
        match self {
            AuthMode::Bearer => true,
            AuthMode::None => NONE_AUTH_PROTOCOLS.contains(&protocol),
        }
    }

    /// The mode a stored `authMode` field names — **absent** is the old default.
    ///
    /// One reading rule for every seam that carries this field (a connection document, a
    /// frozen child snapshot, a describe reply): a field that was never written is
    /// [`AuthMode::Bearer`], because that is literally the only mode a row or document written
    /// before the field existed could have meant. Anything **stated** must be a spelling from
    /// [`AuthMode::ALL`], and the empty string is stated: a save that blanked the field is a
    /// question this build cannot answer, not a `bearer`. The `Err` carries the offending text
    /// so the caller's refusal can name it.
    pub fn from_field(stated: Option<&str>) -> Result<AuthMode, String> {
        let Some(text) = stated else {
            return Ok(AuthMode::Bearer);
        };
        AuthMode::parse(text).ok_or_else(|| text.to_string())
    }
}

/// One connection object's `authMode`, as a mode this build can honour.
///
/// The one reader of that field: the save-time validator, the provider factory and the
/// describe snapshot all call it, so a document cannot be valid, unreadable and honoured in
/// three different places. Absent or an explicit `null` (which is how a merge patch removes a
/// key) is [`AuthMode::Bearer`]; a stated value must be a string that names a mode — the empty
/// string and a non-string are both *stated* and both refused.
pub fn auth_mode_of_connection(
    connection: &serde_json::Map<String, serde_json::Value>,
) -> Result<AuthMode, String> {
    match connection.get("authMode") {
        None | Some(serde_json::Value::Null) => Ok(AuthMode::Bearer),
        Some(stated) => match stated.as_str() {
            Some(text) => AuthMode::from_field(Some(text)),
            // A number, object or array states something this build cannot read at all.
            // Quoting it is what lets the refusal name what was written.
            None => Err(stated.to_string()),
        },
    }
}

/// Serialized as its own spelling, so a frozen snapshot states the mode in the same word a
/// document and a command line do — and deserialization goes through the same
/// [`AuthMode::parse`], so no second vocabulary can exist.
impl Serialize for AuthMode {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

impl<'de> Deserialize<'de> for AuthMode {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<AuthMode, D::Error> {
        let text = String::deserialize(deserializer)?;
        AuthMode::parse(&text).ok_or_else(|| {
            serde::de::Error::custom(format!(
                "{text:?} is not an auth mode this build knows ({}); a row that cannot name \
                 how it authenticated cannot be resumed on a guess",
                AuthMode::spellings()
            ))
        })
    }
}

/// What one request sends: the mode, and the key the mode needs (empty when it needs none).
///
/// Borrowed rather than owned: the key belongs to the provider that read it, and a copy
/// that outlives its owner is one more place a secret can be written down.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Credential<'a> {
    mode: AuthMode,
    key: &'a str,
}

impl<'a> Credential<'a> {
    /// A key to send as a bearer token.
    pub fn bearer(key: &'a str) -> Credential<'a> {
        Credential {
            mode: AuthMode::Bearer,
            key,
        }
    }

    /// No credential at all.
    pub fn none() -> Credential<'a> {
        Credential {
            mode: AuthMode::None,
            key: "",
        }
    }

    /// The credential one mode allows, from the key the caller read (or deliberately did not).
    ///
    /// A key handed to `none` is dropped here rather than sent: the mode is the statement
    /// about whether anything may be transmitted, and the contradiction is refused wherever
    /// a provider is constructed (`OpenAiCompatProvider::from_env`/`without_key`).
    pub fn for_mode(mode: AuthMode, key: &'a str) -> Credential<'a> {
        Credential {
            mode,
            key: if mode.sends_authorization() { key } else { "" },
        }
    }

    pub fn mode(self) -> AuthMode {
        self.mode
    }

    pub fn key(self) -> &'a str {
        self.key
    }

    /// The **only** place an adapter decides whether to write a credential header.
    ///
    /// One place, because two call sites (the streaming request and the model listing) must
    /// not be able to disagree: a listing that leaks a header the answer omits is the same
    /// key going somewhere the mode said it would not go.
    pub fn authorize(self, builder: RequestBuilder) -> RequestBuilder {
        match self.mode {
            AuthMode::Bearer => builder.bearer_auth(self.key),
            AuthMode::None => builder,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_two_spellings_round_trip_and_a_typo_is_not_the_default() {
        for mode in AuthMode::ALL {
            assert_eq!(AuthMode::parse(mode.as_str()), Some(mode));
        }
        // Case and surrounding space are the same statement, not a second field.
        assert_eq!(AuthMode::parse("  Bearer "), Some(AuthMode::Bearer));
        assert_eq!(AuthMode::parse("NONE"), Some(AuthMode::None));
        // Everything else is refused: rounding a typo to `bearer` would send a credential
        // the user asked not to send, and rounding it to `none` would stop sending one.
        for typo in ["", "nnoe", "nonee", "apikey", "false", "bearer none"] {
            assert_eq!(
                AuthMode::parse(typo),
                None,
                "{typo:?} is not a mode and must not become one"
            );
        }
        assert_eq!(AuthMode::spellings(), "bearer, none");
    }

    #[test]
    fn the_default_is_the_unchanged_behaviour() {
        assert_eq!(AuthMode::default(), AuthMode::Bearer);
        assert_eq!(AuthMode::ALL[0], AuthMode::Bearer);
        assert!(AuthMode::Bearer.sends_authorization());
        assert!(!AuthMode::None.sends_authorization());
    }

    /// One judgement, three readers: the validator, the factory and the launch path all ask
    /// this, so a protocol cannot be accepted by one of them and refused by another.
    #[test]
    fn only_the_openai_shaped_wires_have_the_switch() {
        assert!(AuthMode::None.honoured_by("openai_chat"));
        assert!(AuthMode::None.honoured_by("openai_responses"));
        for protocol in [
            "anthropic_messages",
            "gemini_generate_content",
            // A protocol this build has no adapter for, and the scripted launch's empty
            // string: neither can honour "send nothing" because neither has a wire at all.
            "some_future_protocol",
            "",
        ] {
            assert!(
                !AuthMode::None.honoured_by(protocol),
                "{protocol:?} must not be told to send no credentials"
            );
        }
        // `bearer` is every adapter's own default, so it is never the refused one.
        for protocol in ["openai_chat", "openai_responses", "anthropic_messages", ""] {
            assert!(AuthMode::Bearer.honoured_by(protocol));
        }
        assert_eq!(NONE_AUTH_PROTOCOLS, ["openai_chat", "openai_responses"]);
    }

    /// The field's reading rule: absent is the old default, a stated spelling must parse, and
    /// the empty string is **stated** — a blanked field is a question, not a `bearer`.
    #[test]
    fn a_missing_field_is_the_old_default_and_a_blank_one_is_not() {
        assert_eq!(AuthMode::from_field(None), Ok(AuthMode::Bearer));
        assert_eq!(AuthMode::from_field(Some("none")), Ok(AuthMode::None));
        assert_eq!(AuthMode::from_field(Some("Bearer")), Ok(AuthMode::Bearer));
        for stated in ["", "   ", "nnoe"] {
            assert_eq!(
                AuthMode::from_field(Some(stated)),
                Err(stated.to_string()),
                "{stated:?} is stated and unreadable, so it must not become the default"
            );
        }
    }

    #[test]
    fn a_connection_object_reads_the_one_field_through_the_one_rule() {
        let read = |value: serde_json::Value| {
            let object = value.as_object().expect("a connection is an object");
            auth_mode_of_connection(object)
        };
        assert_eq!(
            read(serde_json::json!({"connectionId": "conn:old"})),
            Ok(AuthMode::Bearer),
            "a document saved before the field existed is `bearer`, not a guess"
        );
        // A merge patch removes a key with `null`, so a nulled field is an absent one.
        assert_eq!(
            read(serde_json::json!({"authMode": null})),
            Ok(AuthMode::Bearer)
        );
        assert_eq!(
            read(serde_json::json!({"authMode": "none"})),
            Ok(AuthMode::None)
        );
        assert_eq!(
            read(serde_json::json!({"authMode": ""})),
            Err(String::new())
        );
        // A value that is not even a string is stated and unreadable, and the refusal can
        // quote it because the reader hands back what was written.
        assert_eq!(
            read(serde_json::json!({"authMode": 5})),
            Err("5".to_string())
        );
    }

    #[test]
    fn a_key_given_to_none_is_dropped_rather_than_sent() {
        let smuggled = Credential::for_mode(AuthMode::None, "sk-should-not-travel");
        assert_eq!(smuggled.key(), "");
        assert_eq!(smuggled.mode(), AuthMode::None);
        let honest = Credential::for_mode(AuthMode::Bearer, "sk-goes");
        assert_eq!(honest.key(), "sk-goes");
    }

    #[test]
    fn the_mode_keeps_its_own_spelling_across_the_row() {
        for mode in AuthMode::ALL {
            let written = serde_json::to_value(mode).expect("serialize");
            assert_eq!(written, serde_json::json!(mode.as_str()));
            let read: AuthMode = serde_json::from_value(written).expect("readable");
            assert_eq!(read, mode);
        }
        let refused = serde_json::from_value::<AuthMode>(serde_json::json!("oauth"));
        assert!(
            refused.is_err(),
            "a mode this build cannot honour is not read as some other mode"
        );
    }
}
