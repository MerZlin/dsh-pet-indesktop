use std::sync::Arc;

use pet_kernel::event::{EffectClass, ErrorClass, Outcome, RiskLevel, TargetKind, VersionState};
use pet_kernel::memory::{authorization_claim_kind, credential_kind, normalize_memory_text};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution, ToolRegistry,
};
use pet_kernel::{CancelToken, Identity};
use serde_json::{json, Value};

use crate::{build_prepared, operation_id};

pub trait SchedulePort: Send + Sync {
    fn request<'a>(
        &'a self,
        identity: Identity,
        verb: &'static str,
        arguments: &'a Value,
        cancel: CancelToken,
    ) -> BoxFut<'a, Value>;
}

pub fn register(registry: &mut ToolRegistry, port: Arc<dyn SchedulePort>, timeout_ms: u64) {
    for (name, verb) in [
        ("schedule.create", "create"),
        ("schedule.list", "list"),
        ("schedule.cancel", "cancel"),
    ] {
        registry.register(Arc::new(Schedule {
            name,
            verb,
            port: port.clone(),
            timeout_ms,
        }));
    }
}

struct Schedule {
    name: &'static str,
    verb: &'static str,
    port: Arc<dyn SchedulePort>,
    timeout_ms: u64,
}

const MAX_PERIOD: i64 = 604800;
const MIN_PERIOD: i64 = 300;
const TITLE_CHARS: usize = 80;
const NOTIFY_CHARS: usize = 200;
const REMEMBER_CHARS: usize = 120;
const ABSOLUTE: &str =
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?(Z|[+-][0-9]{2}:[0-9]{2})$";
const TASK_ID: &str = r"^[0-9a-f]{32}$";

/// The most bytes one schedule receipt may weigh, as the descriptor's byte field counts them.
///
/// One answer is one delivery, so the receipt takes the crate's inline answer ceiling
/// ([`crate::EXEC_INLINE_BUDGET_BYTES`]) instead of a second 16 KiB literal: that is the number
/// `exec.run` already fits its preview block into.
///
/// It is the **host reply's** bound, not a delivery page. The RPC layer refuses a
/// `scheduleHost.respond` frame larger than its own `RESPONSE_BYTES` (16 384, in
/// `pet_rpc::schedule_host`), so a receipt this tool forwards is already under that bound — and a
/// `listed` receipt may carry up to 60 task summaries inside it. The `tool_delivery` page
/// constants are a different quantity: 6 000 is one page of **characters**, and declaring it here
/// would put the tool's ceiling below a receipt the host is allowed to send. The two bounds are
/// equal today, and the receipt relies on it: a declared ceiling above the RPC frame bound would
/// describe a reply the host cannot send, and one below it would cut a receipt the host is
/// allowed to send whole. Moving either number has to look at the other.
const RECEIPT_BYTES: u64 = crate::EXEC_INLINE_BUDGET_BYTES as u64;

pub fn parameters(verb: &str) -> Value {
    let obj = |properties: Value, required: Value| json!({"type": "object", "additionalProperties": false, "properties": properties, "required": required});
    match verb {
        "list" => obj(json!({}), json!([])),
        "cancel" => obj(
            json!({"taskId": {"type": "string", "pattern": TASK_ID}}),
            json!(["taskId"]),
        ),
        "create" => {
            let mut schema = obj(
                json!({
                    "action": {"enum": ["notify", "remember"], "type": "string"},
                    "scope": {"enum": ["workspace", "global"], "type": "string"},
                    "text": {"type": "string", "minLength": 1, "maxLength": NOTIFY_CHARS},
                    "title": {"type": "string", "minLength": 1, "maxLength": TITLE_CHARS},
                    "when": {"oneOf": [{"type": "integer", "minimum": -MAX_PERIOD, "maximum": MAX_PERIOD}, {"type": "string", "pattern": ABSOLUTE}]},
                    "every": {"oneOf": [
                        obj(json!({"period_s": {"type": "integer", "minimum": MIN_PERIOD, "maximum": MAX_PERIOD}}), json!(["period_s"])),
                        obj(json!({"anchor_local_hhmm": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"}, "days": {"oneOf": [{"const": "daily"}, {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 7}, "minItems": 1, "maxItems": 7}]}}), json!(["anchor_local_hhmm"]))
                    ]},
                }),
                json!(["action", "text"]),
            );
            schema["oneOf"] = json!([
                {"required": ["when"], "not": {"required": ["every"]}},
                {"type": "object", "required": ["every"], "not": {"required": ["when"]}, "properties": {"action": {"const": "notify"}}}
            ]);
            schema["allOf"] = json!([
                {"if": {"type": "object", "properties": {"action": {"const": "remember"}}}, "then": {"type": "object", "properties": {"text": {"maxLength": REMEMBER_CHARS}}}},
                {"if": {"type": "object", "properties": {"scope": {"const": "global"}}, "required": ["scope"]}, "then": {"type": "object", "properties": {"action": {"const": "notify"}}}}
            ]);
            schema
        }
        _ => unreachable!("schedule verb"),
    }
}

fn valid_when(value: &Value) -> bool {
    if let Some(seconds) = value.as_i64() {
        return (-MAX_PERIOD..=MAX_PERIOD).contains(&seconds);
    }
    let Some(s) = value.as_str() else {
        return false;
    };
    let bytes = s.as_bytes();
    let (time, offset) = match bytes.last() {
        Some(b'Z') => (&bytes[..bytes.len() - 1], true),
        _ if bytes.len() >= 6 => {
            let (time, zone) = bytes.split_at(bytes.len() - 6);
            (time, matches!(zone[0], b'+' | b'-') && hhmm(&zone[1..], 23))
        }
        _ => return false,
    };
    offset
        && matches!(time.len(), 16 | 19)
        && time[4] == b'-'
        && time[7] == b'-'
        && time[10] == b'T'
        && time[..4].iter().all(u8::is_ascii_digit)
        && number(&time[5..7]).is_some_and(|m| (1..=12).contains(&m))
        && number(&time[8..10]).is_some_and(|d| (1..=31).contains(&d))
        && hhmm(&time[11..16], 23)
        && (time.len() == 16 || (time[16] == b':' && number(&time[17..]).is_some_and(|s| s <= 59)))
}

fn number(pair: &[u8]) -> Option<u8> {
    (pair.len() == 2 && pair.iter().all(u8::is_ascii_digit))
        .then(|| (pair[0] - b'0') * 10 + pair[1] - b'0')
}

fn hhmm(bytes: &[u8], max_hour: u8) -> bool {
    bytes.len() == 5
        && bytes[2] == b':'
        && number(&bytes[..2]).is_some_and(|h| h <= max_hour)
        && number(&bytes[3..]).is_some_and(|m| m <= 59)
}

fn valid_every(value: &Value) -> bool {
    let Some(every) = value.as_object() else {
        return false;
    };
    if let Some(period) = every.get("period_s") {
        return every.len() == 1
            && period
                .as_i64()
                .is_some_and(|n| (MIN_PERIOD..=MAX_PERIOD).contains(&n));
    }
    every
        .keys()
        .all(|key| matches!(key.as_str(), "anchor_local_hhmm" | "days"))
        && value["anchor_local_hhmm"]
            .as_str()
            .is_some_and(|s| hhmm(s.as_bytes(), 23))
        && every.get("days").is_none_or(|days| {
            days == "daily"
                || days.as_array().is_some_and(|days| {
                    (1..=7).contains(&days.len())
                        && days
                            .iter()
                            .all(|d| d.as_u64().is_some_and(|day| (1..=7).contains(&day)))
                })
        })
}

fn text(value: &Value, cap: usize) -> bool {
    value.as_str().is_some_and(|s| {
        let normalized = normalize_memory_text(s);
        !s.trim().is_empty()
            && s.chars().count() <= cap
            && !s.chars().any(char::is_control)
            && credential_kind(&normalized).is_none()
            && authorization_claim_kind(&normalized).is_none()
    })
}

fn valid(verb: &str, args: &Value) -> bool {
    let Some(fields) = args.as_object() else {
        return false;
    };
    match verb {
        "list" => fields.is_empty(),
        "cancel" => {
            fields.len() == 1
                && args["taskId"].as_str().is_some_and(|id| {
                    id.len() == 32
                        && id
                            .bytes()
                            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                })
        }
        "create" => {
            let cap = match args["action"].as_str() {
                Some("notify") => NOTIFY_CHARS,
                Some("remember") => REMEMBER_CHARS,
                _ => return false,
            };
            let scope = fields.get("scope");
            let global = scope.is_some_and(|value| value.as_str() == Some("global"));
            fields.keys().all(|key| {
                matches!(
                    key.as_str(),
                    "action" | "scope" | "text" | "title" | "when" | "every"
                )
            }) && scope.is_none_or(|value| {
                value
                    .as_str()
                    .is_some_and(|name| matches!(name, "workspace" | "global"))
            }) && !(global && cap != NOTIFY_CHARS)
                && text(&args["text"], cap)
                && fields.get("title").is_none_or(|v| text(v, TITLE_CHARS))
                && match (fields.get("when"), fields.get("every")) {
                    (Some(when), None) => valid_when(when),
                    (None, Some(every)) => cap == NOTIFY_CHARS && valid_every(every),
                    _ => false,
                }
        }
        _ => false,
    }
}

impl Tool for Schedule {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: self.name.into(), implementation_version: "1".into(), effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low, read_only: self.verb == "list", concurrent_safe: false,
            timeout_ms: self.timeout_ms, max_output_bytes: RECEIPT_BYTES, approval_requirement: ApprovalRequirement::None,
            description: match self.verb {
                "create" => "Propose a reminder or a one-time workspace memory; a session without a workspace may only propose a notify reminder with scope \"global\". The host must confirm it. Do not repeat a request with an unknown outcome.",
                "list" => "List this workspace's scheduled tasks without their bodies.",
                _ => "Ask the host to cancel future occurrences of a task by its full ID.",
            }.into(), parameters: parameters(self.verb),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        if !valid(self.verb, arguments) {
            return Err(ToolError::invalid_input(
                "schedule arguments do not match the schema or contain protected text",
            ));
        }
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            TargetObservation {
                normalized: self.name.into(),
                target_kind: TargetKind::Unknown,
                version_state: VersionState::Unknown,
                version: None,
                object_identity: None,
            },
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
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            // A schedule tool is only in the registry on a turn whose host was bound, so
            // the host is what answers. `ctx.non_interactive` says whether this harness
            // turn may ask *its own* approval/question channel; the product shows the
            // confirmation card itself, and the fully-open tier is exactly that shape.
            // Refusing on it made "完全开放" silently unable to set a reminder.
            if !valid(self.verb, &prepared.arguments) {
                return ToolExecution::not_started(ErrorClass::InvalidInput, "invalid_arguments");
            }
            let value = self
                .port
                .request(ctx.identity, self.verb, &prepared.arguments, cancel)
                .await;
            let status = value["status"].as_str().unwrap_or("outcome_unknown");
            let mut result = ToolExecution::succeeded(status, value.to_string().into_bytes());
            match status {
                "created" | "cancelled" => {}
                "listed" => result.side_effect_started = false,
                "outcome_unknown" => {
                    result.outcome = Outcome::OutcomeUnknown;
                    result.execution_quiescent = false;
                }
                _ => {
                    result.outcome = Outcome::NotStarted;
                    result.side_effect_started = false;
                }
            }
            result
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The host is asked through `SchedulePort`, and a host answer is the only thing the
    /// tool needs: `ctx.non_interactive` describes whether *this harness turn* may ask for
    /// an approval/question, not whether the product can show its own confirmation card.
    /// In the fully-open tier the turn is non-interactive while the panel is very much on
    /// screen, so refusing here made "完全开放" silently unable to set a reminder.
    #[tokio::test]
    async fn a_bound_host_is_asked_even_when_the_turn_cannot_ask_the_harness() {
        use std::sync::Mutex;

        struct Recording(Mutex<Vec<&'static str>>);

        impl SchedulePort for Recording {
            fn request<'a>(
                &'a self,
                _identity: Identity,
                verb: &'static str,
                _arguments: &'a Value,
                _cancel: CancelToken,
            ) -> BoxFut<'a, Value> {
                self.0.lock().expect("port").push(verb);
                Box::pin(async {
                    json!({
                        "status": "created",
                        "task_id": "0123456789abcdef0123456789abcdef",
                        "next_at": "2027-01-03T07:01:00Z",
                    })
                })
            }
        }

        let port = Arc::new(Recording(Mutex::new(Vec::new())));
        let mut registry = ToolRegistry::default();
        register(&mut registry, port.clone(), 1_000);
        let tool = registry.get("schedule.create").expect("registered");
        let root = crate::test_support::temp_dir("schedule-non-interactive");
        let ctx = crate::test_support::context(&root, "operation:schedule");
        assert!(
            ctx.non_interactive,
            "the fixture states a turn that cannot ask"
        );
        let prepared = tool
            .prepare(
                &json!({"action": "notify", "text": "water", "when": 90}),
                &ctx,
            )
            .expect("a valid proposal");
        let result = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(port.0.lock().expect("port").as_slice(), ["create"]);
        assert_eq!(result.outcome, Outcome::Succeeded);
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn schedule_schemas_declare_types_for_the_strict_provider_subset() {
        fn check(schema: &Value) {
            let Some(object) = schema.as_object() else {
                return;
            };
            if object.contains_key("properties") {
                assert_eq!(object.get("type").and_then(Value::as_str), Some("object"));
            }
            if object.contains_key("items") {
                assert_eq!(object.get("type").and_then(Value::as_str), Some("array"));
            }
            if object.contains_key("enum") {
                assert!(object.contains_key("type"));
            }
            for (key, value) in object {
                match key.as_str() {
                    "properties" => {
                        for property in value.as_object().expect("properties").values() {
                            check(property);
                        }
                    }
                    "items" | "if" | "then" | "else" | "not" | "additionalProperties" => {
                        check(value);
                    }
                    "allOf" | "anyOf" | "oneOf" => {
                        for branch in value.as_array().expect("schema branches") {
                            check(branch);
                        }
                    }
                    _ => {}
                }
            }
        }
        for verb in ["create", "list", "cancel"] {
            check(&parameters(verb));
        }
    }

    #[test]
    fn schema_and_runtime_reject_extra_authority_and_invalid_shapes() {
        for (verb, args, expected) in [
            ("list", json!({}), true),
            ("list", json!({"workspace": "other"}), false),
            (
                "cancel",
                json!({"taskId": "0123456789abcdef0123456789abcdef"}),
                true,
            ),
            ("cancel", json!({"taskId": "task:1234567"}), false),
            (
                "create",
                json!({"action":"notify","text":"water","every":{"period_s":300}}),
                true,
            ),
            (
                "create",
                json!({"action":"notify","text":"water","every":{"period_s":299}}),
                false,
            ),
            (
                "create",
                json!({"action":"remember","text":"a fact","every":{"period_s":300}}),
                false,
            ),
            (
                "create",
                json!({"action":"remember","text":"a fact","when":"2027-01-03T07:01+08:00"}),
                true,
            ),
            (
                "create",
                json!({"action":"remember","text":"a fact","when":"2027-01-03T07:01"}),
                false,
            ),
            (
                "create",
                json!({"action":"notify","text":"water","when":300,"every":{"period_s":300}}),
                false,
            ),
            (
                "create",
                json!({"action":"notify","text":"water","when":300,"character":"other"}),
                false,
            ),
            (
                "create",
                json!({"action":"notify","text":"water","when":300,"scope":"global"}),
                true,
            ),
            (
                "create",
                json!({"action":"notify","text":"water","every":{"period_s":300},"scope":"global"}),
                true,
            ),
            (
                "create",
                json!({"action":"remember","text":"a fact","when":"2027-01-03T07:01+08:00","scope":"global"}),
                false,
            ),
            (
                "create",
                json!({"action":"notify","text":"water","when":300,"scope":"team"}),
                false,
            ),
        ] {
            assert_eq!(valid(verb, &args), expected, "{verb} {args}");
            assert_eq!(parameters(verb)["additionalProperties"], false);
        }
    }

    /// A global reminder is a notify-only proposal the host resolves without a workspace: the
    /// schema stops `remember` from naming that scope on its own, and nothing is rewritten on
    /// the way out — the host receives the arguments the model wrote.
    #[tokio::test]
    async fn a_global_reminder_is_notify_only_and_is_forwarded_verbatim() {
        use std::sync::Mutex;

        struct Recording(Mutex<Vec<Value>>);

        impl SchedulePort for Recording {
            fn request<'a>(
                &'a self,
                _identity: Identity,
                _verb: &'static str,
                arguments: &'a Value,
                _cancel: CancelToken,
            ) -> BoxFut<'a, Value> {
                self.0.lock().expect("port").push(arguments.clone());
                Box::pin(async {
                    json!({"status": "created", "task_id": "0123456789abcdef0123456789abcdef"})
                })
            }
        }

        let schema = parameters("create");
        assert_eq!(
            schema["properties"]["scope"]["enum"],
            json!(["workspace", "global"])
        );
        assert!(
            schema["allOf"]
                .as_array()
                .is_some_and(|rules| rules.iter().any(|rule| {
                    rule["if"]["properties"]["scope"]["const"] == json!("global")
                        && rule["then"]["properties"]["action"]["const"] == json!("notify")
                })),
            "the schema must forbid remember under scope=global"
        );
        let port = Arc::new(Recording(Mutex::new(Vec::new())));
        let mut registry = ToolRegistry::default();
        register(&mut registry, port.clone(), 1_000);
        let tool = registry.get("schedule.create").expect("registered");
        let root = crate::test_support::temp_dir("schedule-global");
        let ctx = crate::test_support::context(&root, "operation:schedule-global");
        let arguments =
            json!({"action": "notify", "text": "water the plants", "when": 600, "scope": "global"});
        let prepared = tool
            .prepare(&arguments, &ctx)
            .expect("a valid global proposal");
        let result = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(result.outcome, Outcome::Succeeded);
        let seen = port.0.lock().expect("port");
        assert_eq!(seen.len(), 1);
        assert_eq!(
            seen[0], arguments,
            "the host receives the model's scope unchanged"
        );
        drop(seen);
        let _ = std::fs::remove_dir_all(root);
    }

    /// The declared ceiling is the host reply's bound, not a delivery page: it is what the RPC
    /// layer already refuses to exceed, and it sits above one page because a `listed` receipt
    /// may carry sixty summaries.
    /// A tiny JSON Schema evaluator for the keywords the create schema uses, so the tests
    /// check what the schema accepts instead of inspecting its shape.
    fn schema_accepts(schema: &Value, instance: &Value) -> bool {
        match schema.get("type").and_then(Value::as_str) {
            Some("object") if !instance.is_object() => return false,
            Some("string") if !instance.is_string() => return false,
            Some("integer") if !instance.is_i64() => return false,
            _ => {}
        }
        if let Some(object) = instance.as_object() {
            if let Some(required) = schema.get("required").and_then(Value::as_array) {
                if !required
                    .iter()
                    .all(|key| key.as_str().is_some_and(|key| object.contains_key(key)))
                {
                    return false;
                }
            }
            if let Some(properties) = schema.get("properties").and_then(Value::as_object) {
                for (key, value) in object {
                    match properties.get(key) {
                        Some(subschema) => {
                            if !schema_accepts(subschema, value) {
                                return false;
                            }
                        }
                        None if schema.get("additionalProperties") == Some(&json!(false)) => {
                            return false
                        }
                        None => {}
                    }
                }
            }
        }
        if let Some(text) = instance.as_str() {
            if schema["minLength"]
                .as_u64()
                .is_some_and(|min| (text.chars().count() as u64) < min)
                || schema["maxLength"]
                    .as_u64()
                    .is_some_and(|max| (text.chars().count() as u64) > max)
            {
                return false;
            }
            if let Some(enumeration) = schema.get("enum").and_then(Value::as_array) {
                if !enumeration.contains(instance) {
                    return false;
                }
            }
        }
        if let Some(number) = instance.as_i64() {
            if schema["minimum"].as_i64().is_some_and(|min| number < min)
                || schema["maximum"].as_i64().is_some_and(|max| number > max)
            {
                return false;
            }
        }
        if let Some(expected) = schema.get("const") {
            if instance != expected {
                return false;
            }
        }
        if let Some(options) = schema["oneOf"].as_array() {
            let matches = options
                .iter()
                .filter(|option| schema_accepts(option, instance))
                .count();
            if matches != 1 {
                return false;
            }
        }
        if let Some(rules) = schema["allOf"].as_array() {
            for rule in rules {
                let applies = match rule.get("if") {
                    Some(condition) => schema_accepts(condition, instance),
                    None => true,
                };
                if applies
                    && rule
                        .get("then")
                        .is_some_and(|then| !schema_accepts(then, instance))
                {
                    return false;
                }
            }
        }
        if let Some(negated) = schema.get("not") {
            if schema_accepts(negated, instance) {
                return false;
            }
        }
        true
    }

    #[test]
    fn scope_defaults_allow_workspace_remember_but_global_stays_notify_only() {
        let schema = parameters("create");
        let cases = [
            (
                json!({"action":"remember","text":"a fact","when":300}),
                true,
            ),
            (
                json!({"action":"remember","text":"a fact","when":300,"scope":"global"}),
                false,
            ),
            (
                json!({"action":"notify","text":"water","when":300,"scope":"global"}),
                true,
            ),
            (
                json!({"action":"remember","text":"a fact","when":300,"scope":"workspace"}),
                true,
            ),
        ];
        for (arguments, accepted) in cases {
            assert_eq!(
                schema_accepts(&schema, &arguments),
                accepted,
                "schema {arguments}"
            );
            assert_eq!(valid("create", &arguments), accepted, "runtime {arguments}");
        }
    }

    #[test]
    fn the_declared_receipt_ceiling_is_the_host_reply_bound() {
        struct Unused;

        impl SchedulePort for Unused {
            fn request<'a>(
                &'a self,
                _identity: Identity,
                _verb: &'static str,
                _arguments: &'a Value,
                _cancel: CancelToken,
            ) -> BoxFut<'a, Value> {
                Box::pin(async { json!({"status": "listed"}) })
            }
        }

        let mut registry = ToolRegistry::default();
        register(&mut registry, Arc::new(Unused), 1_000);
        let descriptor = registry
            .get("schedule.list")
            .expect("registered")
            .descriptor();
        assert_eq!(
            descriptor.max_output_bytes,
            crate::EXEC_INLINE_BUDGET_BYTES as u64,
            "the descriptor declares the crate's one-answer inline ceiling — the same number \
             exec.run fits its preview into — not a separately written literal"
        );
        assert!(
            RECEIPT_BYTES > pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64,
            "a page-shaped ceiling would sit below a legal 60-summary receipt"
        );
    }
}
