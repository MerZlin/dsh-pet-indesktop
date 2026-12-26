use std::sync::Arc;
use std::time::Instant;

use pet_kernel::event::{Category, TerminalState};
use pet_kernel::ports::{ChatMessage, Role, Usage};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{TurnControl, TurnRunner};
use pet_rpc::{RpcCode, RpcFault};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::side_question::{
    self, ModelRequestSnapshot, PreparedSideQuestion, SideQuestionCache, SideQuestionResult,
    STATUS_CANCELLED, STATUS_COMPLETED, STATUS_FAILED,
};
use crate::Harness;

pub const SIDE_CONVERSATION_SYSTEM_REMINDER: &str = "This is an independent read-only side conversation alongside the main task. Continue from this conversation's own history when answering follow-ups. Use the offered read-only tools to inspect relevant files and evidence before claiming you read them. Do not write, edit, delete or execute anything, do not spawn work, and do not merge anything into the main task. Do not promise actions. The main task continues independently; it is not your job to finish it. Answer the current question directly and at the length it needs.";

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SideConversationTurn {
    pub question: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub answer: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub error: Option<String>,
    pub status: String,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SideConversationResult {
    #[serde(flatten)]
    pub result: SideQuestionResult,
    pub side_session_id: String,
    pub side_branch_id: String,
    pub history: Vec<SideConversationTurn>,
}

struct StoredConversation {
    snapshot: Arc<ModelRequestSnapshot>,
    side_session_id: String,
    side_branch_id: String,
    history: Vec<SideConversationTurn>,
    used_snapshot: bool,
    revision: u64,
}

fn side_key(side_id: &str) -> String {
    side_id.replace(':', "-")
}

struct PreparedConversation {
    prepared: PreparedSideQuestion,
    snapshot: Arc<ModelRequestSnapshot>,
    side_session_id: String,
    side_branch_id: String,
    history: Vec<SideConversationTurn>,
    used_snapshot: bool,
    revision: u64,
}

fn internal(error: impl std::fmt::Display) -> RpcFault {
    RpcFault::new(RpcCode::InternalError, error.to_string())
}

fn snapshot_ref<T: Serialize>(store: &pet_store::Store, snapshot: &T) -> Result<Value, RpcFault> {
    let bytes = serde_json::to_vec(snapshot).map_err(internal)?;
    serde_json::to_value(store.put_blob(&bytes).map_err(internal)?).map_err(internal)
}

fn read_only_seed_system(original: &str, tools: &pet_kernel::ports::ToolRegistry) -> String {
    let names = tools.names();
    let available = if names.is_empty() {
        "none".to_string()
    } else {
        names.join(", ")
    };
    let capability = format!(
        "{}\nThis is an independent read-only side conversation. Offered tools: {}. Only these tools are available; do not write, edit, delete or execute anything.",
        pet_loop::CAPABILITY_SNAPSHOT_MARKER,
        available,
    );
    let Some(start) = original.find(pet_loop::CAPABILITY_SNAPSHOT_MARKER) else {
        return format!("{original}\n\n{capability}");
    };
    let tail = &original[start..];
    let next = [pet_loop::MEMORY_MARKER, pet_loop::HOST_RULES_MARKER]
        .iter()
        .filter_map(|marker| tail.find(marker))
        .min()
        .unwrap_or(tail.len());
    let end = tail
        .find(pet_loop::CALLER_RULES_MARKER)
        .unwrap_or(tail.len());
    let suffix = tail.get(next..end).unwrap_or("");
    format!("{}{}{}", &original[..start], capability, suffix)
}

fn fresh_snapshot(
    harness: &Harness,
    session_id: &str,
    branch_id: &str,
    side_id: &str,
) -> Result<(Arc<ModelRequestSnapshot>, bool), RpcFault> {
    let identity = side_question::event_identity(harness, session_id, branch_id);
    if let Some(snapshot) = side_question::lookup_snapshot(
        &harness.inner.store,
        &harness.inner.side_snapshots,
        session_id,
        branch_id,
    ) {
        let mut snapshot = (*snapshot).clone();
        let tools = crate::tasks::runner::read_only_table(harness.inner.runner.tools().clone());
        snapshot.messages[0].text = read_only_seed_system(&snapshot.messages[0].text, &tools);
        snapshot.messages.push(ChatMessage::new(
            Role::User,
            SIDE_CONVERSATION_SYSTEM_REMINDER,
        ));
        return Ok((Arc::new(snapshot), true));
    }
    let mut request = side_question::build_request(harness, None, "side conversation", side_id);
    request.messages.pop();
    let tools = crate::tasks::runner::read_only_table(harness.inner.runner.tools().clone());
    request.messages[0].text = read_only_seed_system(&request.messages[0].text, &tools);
    request.messages.push(ChatMessage::new(
        Role::User,
        SIDE_CONVERSATION_SYSTEM_REMINDER,
    ));
    let (floor, deleted) = harness
        .inner
        .store
        .history_boundary(&identity)
        .map_err(internal)?;
    Ok((
        Arc::new(ModelRequestSnapshot {
            provider_id: request.provider_id,
            model_id: request.model_id,
            messages: request.messages,
            tools: request.tools,
            max_tokens: request.max_tokens,
            reasoning_enabled: request.reasoning_enabled,
            source_turn_id: None,
            identity,
            captured_at: pet_kernel::time::now_rfc3339_millis(),
            history_floor: floor.max(0) as u64,
            history_deleted: deleted,
        }),
        false,
    ))
}

fn load_conversation(
    harness: &Harness,
    session_id: &str,
    branch_id: &str,
    side_id: &str,
) -> Result<Option<StoredConversation>, RpcFault> {
    let identity = side_question::event_identity(harness, session_id, branch_id);
    let events = harness
        .inner
        .store
        .side_conversation_events(&identity, side_id)
        .map_err(internal)?;
    let Some(first) = events.first() else {
        return Ok(None);
    };
    let reference = first
        .payload
        .get("seedSnapshotRef")
        .and_then(|value| value.get("digest"))
        .and_then(Value::as_str)
        .ok_or_else(|| {
            RpcFault::new(
                RpcCode::InvalidParams,
                "side conversation has no seed snapshot; start a fresh side conversation",
            )
        })?;
    let snapshot: ModelRequestSnapshot =
        serde_json::from_slice(&harness.inner.store.get_blob(reference).map_err(internal)?)
            .map_err(internal)?;
    let (floor, deleted) = harness
        .inner
        .store
        .history_boundary(&snapshot.identity)
        .map_err(internal)?;
    if floor.max(0) as u64 != snapshot.history_floor || deleted != snapshot.history_deleted {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "the main history boundary changed; start a fresh side conversation",
        ));
    }
    let latest = events
        .iter()
        .rev()
        .filter(|event| event.status == STATUS_COMPLETED)
        .find_map(|event| event.payload.get("resultRef")?.get("digest")?.as_str());
    let Some(reference) = latest else {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "the side conversation has no completed turn to continue",
        ));
    };
    let previous: SideConversationResult =
        serde_json::from_slice(&harness.inner.store.get_blob(reference).map_err(internal)?)
            .map_err(internal)?;
    let side_session_id = first
        .payload
        .get("sideSessionId")
        .and_then(Value::as_str)
        .ok_or_else(|| internal("side conversation has no independent session id"))?
        .to_string();
    let side_branch_id = first
        .payload
        .get("sideBranchId")
        .and_then(Value::as_str)
        .ok_or_else(|| internal("side conversation has no independent branch id"))?
        .to_string();
    if previous.result.side_question_id != side_id
        || previous.side_session_id != side_session_id
        || previous.side_branch_id != side_branch_id
    {
        return Err(internal(
            "side conversation identity does not match its durable result",
        ));
    }
    let used_snapshot = first
        .payload
        .pointer("/cache/usedSnapshot")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let revision = harness
        .inner
        .store
        .next_side_conversation_revision(
            &side_question::event_identity(harness, &side_session_id, &side_branch_id),
            &format!("submission:side-{}-", side_key(side_id)),
        )
        .map_err(internal)?;
    Ok(Some(StoredConversation {
        snapshot: Arc::new(snapshot),
        side_session_id,
        side_branch_id,
        history: previous.history,
        used_snapshot,
        revision,
    }))
}

fn prepare(
    harness: &Harness,
    session_id: &str,
    branch_id: &str,
    question: &str,
    requested_id: Option<&str>,
    resume: bool,
) -> Result<PreparedConversation, RpcFault> {
    let previous = if resume {
        load_conversation(
            harness,
            session_id,
            branch_id,
            requested_id.unwrap_or_default(),
        )?
    } else {
        None
    };
    if resume && previous.is_none() {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "side conversation not found; start it before resuming",
        ));
    }
    let token = CancelToken::new();
    let prepared = side_question::prepare_side_conversation(
        harness,
        session_id,
        branch_id,
        question,
        token,
        requested_id,
        resume,
    )?;
    let side_id = prepared.side_question_id.clone();
    let (snapshot, side_session_id, side_branch_id, history, used_snapshot, revision) =
        match previous {
            Some(previous) => (
                previous.snapshot,
                previous.side_session_id,
                previous.side_branch_id,
                previous.history,
                previous.used_snapshot,
                previous.revision,
            ),
            None => {
                let (snapshot, used_snapshot) =
                    fresh_snapshot(harness, session_id, branch_id, &side_id)?;
                (
                    snapshot,
                    format!("session:side-{}", side_key(&side_id)),
                    format!("branch:side-{}", side_key(&side_id)),
                    Vec::new(),
                    used_snapshot,
                    1,
                )
            }
        };
    Ok(PreparedConversation {
        prepared,
        snapshot,
        side_session_id,
        side_branch_id,
        history,
        used_snapshot,
        revision,
    })
}

fn usage(report: &pet_loop::TurnReport) -> Option<Usage> {
    let mut input = 0_u64;
    let mut output = 0_u64;
    let mut cached = 0_u64;
    let mut cache_write = 0_u64;
    let mut has_cache_reading = false;
    let mut has_cache_write = false;
    let mut measured = false;
    for usage in report.request_usage.iter().map(|record| &record.usage) {
        if !usage.is_measured() {
            continue;
        }
        measured = true;
        input = input.saturating_add(usage.input_tokens);
        output = output.saturating_add(usage.output_tokens);
        cached = cached.saturating_add(usage.cached_input_tokens.unwrap_or(0));
        cache_write = cache_write.saturating_add(usage.cache_write_tokens.unwrap_or(0));
        has_cache_reading |= usage.cached_input_tokens.is_some();
        has_cache_write |= usage.cache_write_tokens.is_some();
    }
    measured.then(|| {
        Usage::reported(input, output)
            .with_cached(has_cache_reading.then_some(cached))
            .with_cache_write(has_cache_write.then_some(cache_write))
    })
}

fn runner(harness: &Harness, conversation: &PreparedConversation) -> TurnRunner {
    let tools = crate::tasks::runner::read_only_table(harness.inner.runner.tools().clone());
    let mut policy = harness.inner.config.policy.clone();
    policy.plan_mode = true;
    policy.allow_interpreters = false;
    let mut config = harness.inner.config.loop_config.clone();
    config.model_id = conversation.snapshot.model_id.clone();
    config.max_output_tokens = Some(conversation.snapshot.max_tokens.max(1));
    config.fish_school_enabled = false;
    config.interactive = false;
    config.ui_available = false;
    TurnRunner::new(
        harness.inner.store.clone(),
        Arc::clone(&harness.inner.provider),
        tools,
        policy,
        harness.inner.config.verifier(),
        config,
    )
    .with_seed_messages(conversation.snapshot.messages.clone())
}

async fn execute(harness: &Harness, conversation: PreparedConversation) -> SideConversationResult {
    let started = Instant::now();
    let mut conversation = conversation;
    let mut guard = conversation.prepared.take_run_guard(harness);
    let side_id = conversation.prepared.side_question_id.clone();
    let question = conversation.prepared.question.clone();
    let mut cache = SideQuestionCache {
        used_snapshot: conversation.used_snapshot,
        source_turn_id: conversation.snapshot.source_turn_id.clone(),
        cache_read_tokens: None,
        cache_write_tokens: None,
    };
    let identity = side_question::event_identity(
        harness,
        &conversation.prepared.session_id,
        &conversation.prepared.branch_id,
    );
    let mut seed_digest = String::new();
    if !conversation.prepared.pre_cancelled {
        let seed_ref = match snapshot_ref(&harness.inner.store, conversation.snapshot.as_ref()) {
            Ok(reference) => reference,
            Err(error) => {
                return SideConversationResult {
                    result: SideQuestionResult {
                        side_question_id: side_id,
                        status: STATUS_FAILED.into(),
                        question,
                        answer: None,
                        error: Some(error.message),
                        usage: None,
                        cache,
                    },
                    side_session_id: conversation.side_session_id,
                    side_branch_id: conversation.side_branch_id,
                    history: conversation.history,
                };
            }
        };
        seed_digest = seed_ref
            .get("digest")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        if let Err(error) = side_question::emit_event(
            harness,
            conversation.prepared.cleanup_epoch,
            &side_id,
            &identity,
            Category::SideQuestionStarted,
            json!({
                "sideQuestionId": side_id,
                "sideConversationId": side_id,
                "sideSessionId": conversation.side_session_id,
                "sideBranchId": conversation.side_branch_id,
                "seedSnapshotRef": seed_ref,
                "questionPreview": question.chars().take(512).collect::<String>(),
                "status": "started",
                "cache": {
                    "usedSnapshot": conversation.used_snapshot,
                    "sourceTurnId": conversation.snapshot.source_turn_id,
                    "cacheReadTokens": Value::Null,
                    "cacheWriteTokens": Value::Null,
                },
                "durationMs": 0,
            }),
        ) {
            return SideConversationResult {
                result: SideQuestionResult {
                    side_question_id: side_id,
                    status: STATUS_FAILED.into(),
                    question,
                    answer: None,
                    error: Some(error),
                    usage: None,
                    cache,
                },
                side_session_id: conversation.side_session_id,
                side_branch_id: conversation.side_branch_id,
                history: conversation.history,
            };
        }
    }

    let (status, answer, error, usage) = if conversation.prepared.pre_cancelled {
        (
            STATUS_CANCELLED.to_string(),
            None,
            Some("cancelled".to_string()),
            None,
        )
    } else {
        let revision = conversation.revision;
        let identity = harness
            .instance_identity()
            .with_turn(&format!("turn:side-{}-{revision}", side_key(&side_id)));
        let identity = Identity {
            session_id: conversation.side_session_id.clone(),
            branch_id: conversation.side_branch_id.clone(),
            ..identity
        };
        let submission = format!("submission:side-{}-{revision}", side_key(&side_id));
        let payload = json!({
            "text": question,
            "sideConversationId": side_id,
            "resume": !conversation.history.is_empty(),
            "seedDigest": seed_digest,
        });
        let dedup = pet_kernel::DedupKey::from_identity(&identity, &submission);
        let receipt = match harness.inner.store.accept_submission(
            &dedup,
            &payload,
            &pet_store::derive_receipt_id(&dedup),
            None,
        ) {
            Ok(pet_kernel::AcceptOutcome::New(receipt))
            | Ok(pet_kernel::AcceptOutcome::Duplicate(receipt)) => receipt,
            Ok(pet_kernel::AcceptOutcome::Conflict { .. }) => {
                guard.complete(STATUS_FAILED);
                return SideConversationResult {
                    result: SideQuestionResult {
                        side_question_id: side_id,
                        status: STATUS_FAILED.into(),
                        question,
                        answer: None,
                        error: Some(
                            "side conversation submission conflicts with its durable id".into(),
                        ),
                        usage: None,
                        cache,
                    },
                    side_session_id: conversation.side_session_id,
                    side_branch_id: conversation.side_branch_id,
                    history: conversation.history,
                };
            }
            Err(error) => {
                guard.complete(STATUS_FAILED);
                return SideConversationResult {
                    result: SideQuestionResult {
                        side_question_id: side_id,
                        status: STATUS_FAILED.into(),
                        question,
                        answer: None,
                        error: Some(error.to_string()),
                        usage: None,
                        cache,
                    },
                    side_session_id: conversation.side_session_id,
                    side_branch_id: conversation.side_branch_id,
                    history: conversation.history,
                };
            }
        };
        let request = match harness.turn_request(&identity, &submission, &payload) {
            Ok(mut request) => {
                request.receipt = receipt;
                request
            }
            Err(error) => {
                let result = SideConversationResult {
                    result: SideQuestionResult {
                        side_question_id: side_id,
                        status: STATUS_FAILED.into(),
                        question,
                        answer: None,
                        error: Some(error),
                        usage: None,
                        cache,
                    },
                    side_session_id: conversation.side_session_id,
                    side_branch_id: conversation.side_branch_id,
                    history: conversation.history,
                };
                guard.complete(STATUS_FAILED);
                return result;
            }
        };
        let report = runner(harness, &conversation)
            .run_turn(
                request,
                TurnControl::headless(conversation.prepared.token.child()),
            )
            .await;
        match report {
            Ok(report) => {
                let usage = usage(&report);
                if conversation.prepared.token.is_cancelled()
                    || report.terminal_state == TerminalState::Cancelled
                {
                    (
                        STATUS_CANCELLED.into(),
                        None,
                        Some("cancelled".into()),
                        usage,
                    )
                } else if report.answer.trim().is_empty() {
                    (
                        STATUS_FAILED.into(),
                        None,
                        Some("empty_answer".into()),
                        usage,
                    )
                } else if matches!(
                    report.terminal_state,
                    TerminalState::Completed | TerminalState::DeliveredUnverified
                ) {
                    (STATUS_COMPLETED.into(), Some(report.answer), None, usage)
                } else {
                    (
                        STATUS_FAILED.into(),
                        None,
                        Some(format!("{:?}", report.reason_codes)),
                        usage,
                    )
                }
            }
            Err(error) => (STATUS_FAILED.into(), None, Some(format!("{error:?}")), None),
        }
    };
    let status = side_question::decide_final_status(
        harness,
        &side_id,
        conversation.prepared.registration_id,
        &status,
    );
    let turn = SideConversationTurn {
        question: question.clone(),
        answer: answer.clone(),
        error: error.clone(),
        status: status.clone(),
    };
    conversation.history.push(turn);
    let result = SideConversationResult {
        result: SideQuestionResult {
            side_question_id: side_id,
            status,
            question,
            answer,
            error,
            usage,
            cache: cache.clone(),
        },
        side_session_id: conversation.side_session_id,
        side_branch_id: conversation.side_branch_id,
        history: conversation.history,
    };
    if let Some(usage) = &result.result.usage {
        cache.cache_read_tokens = usage.cached_input_tokens;
        cache.cache_write_tokens = usage.cache_write_tokens;
    }
    let mut result = result;
    result.result.cache = cache;
    let result_ref = match snapshot_ref(&harness.inner.store, &result) {
        Ok(reference) => reference,
        Err(error) => {
            result.result.status = STATUS_FAILED.into();
            result.result.error = Some(error.message);
            Value::Null
        }
    };
    if let Err(error) = side_question::emit_event(
        harness,
        conversation.prepared.cleanup_epoch,
        &result.result.side_question_id,
        &identity,
        side_question::category_for_status(&result.result.status),
        json!({
            "sideQuestionId": result.result.side_question_id,
            "sideConversationId": result.result.side_question_id,
            "sideSessionId": result.side_session_id,
            "sideBranchId": result.side_branch_id,
            "status": result.result.status,
            "questionPreview": result.result.question.chars().take(512).collect::<String>(),
            "answerPreview": result.result.answer.as_ref().map(|answer| answer.chars().take(512).collect::<String>()),
            "error": result.result.error,
            "usage": result.result.usage,
            "cache": {
                "usedSnapshot": result.result.cache.used_snapshot,
                "sourceTurnId": result.result.cache.source_turn_id,
                "cacheReadTokens": result.result.cache.cache_read_tokens,
                "cacheWriteTokens": result.result.cache.cache_write_tokens,
            },
            "resultRef": result_ref,
            "durationMs": started.elapsed().as_millis() as u64,
        }),
    ) {
        side_question::force_final_status(
            harness,
            &result.result.side_question_id,
            conversation.prepared.registration_id,
            STATUS_FAILED,
        );
        result.result.status = STATUS_FAILED.into();
        result.result.error = Some(error);
    }
    guard.complete(&result.result.status);
    result
}

pub(crate) fn begin(
    harness: &Harness,
    session_id: &str,
    branch_id: &str,
    question: &str,
    requested_id: Option<&str>,
    resume: bool,
) -> Result<pet_rpc::server::SideQuestionStart, RpcFault> {
    side_question::precheck_capacity(harness, session_id, Some(branch_id), requested_id)?;
    let prepared = prepare(
        harness,
        session_id,
        branch_id,
        question,
        requested_id,
        resume,
    )?;
    let registration_id = prepared.prepared.registration_id;
    let side_question_id = prepared.prepared.side_question_id.clone();
    let harness = harness.clone();
    let run: pet_rpc::BoxFut<'static, Result<Value, RpcFault>> = Box::pin(async move {
        let result = execute(&harness, prepared).await;
        let mut value = serde_json::to_value(result).map_err(internal)?;
        value["kind"] = json!("sideQuestion");
        Ok(value)
    });
    Ok(pet_rpc::server::SideQuestionStart {
        session_id: session_id.to_string(),
        branch_id: branch_id.to_string(),
        side_question_id,
        registration_id,
        run,
    })
}
