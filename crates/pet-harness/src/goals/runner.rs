use std::panic::AssertUnwindSafe;
use std::sync::Arc;

use futures_util::FutureExt;
use pet_kernel::ports::{
    BoxFut, Provider, ProviderError, ProviderErrorClass, ProviderOutcome, ProviderRequest,
    ProviderSink,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{SharedSteering, TurnControl};
use serde_json::{json, Value};
use tokio::sync::oneshot;

/// What this goal window's turn learned that the last one did not (F3B C2, §14.3).
///
/// The old digest was `sha256(answer + workspace digest)`, and that is blind to the one thing a
/// goal's turns increasingly produce: a child task's result. A detached child finishing between
/// two turns changed nothing the digest looked at, so the fold saw "no new facts" and answered a
/// pending replan with **Pause** — "the work produced results, the goal says nothing happened".
///
/// The coordinates of every result in this conversation are part of the digest now: a new result
/// (or a new revision of one) changes the set, and a window with no new result keeps the set —
/// and therefore the digest — identical. Summaries are deliberately **not** hashed: two results
/// with the same `taskId@revision` are the same result, and a summary is prose that must not
/// decide a goal's verdict.
pub fn goal_facts_digest(
    store: &pet_store::Store,
    identity: &Identity,
    answer: &str,
    workspace_digest: &str,
) -> String {
    let mut lines: Vec<String> = store
        .task_results_in_scope(&identity.session_id, &identity.branch_id)
        .unwrap_or_default()
        .into_iter()
        .map(|row| {
            format!(
                "{}@{}:{}:{}",
                row.task_id, row.result_revision, row.kind, row.recorded_at
            )
        })
        .collect();
    lines.sort();
    pet_kernel::canonical::sha256_digest(
        format!("{answer}:{workspace_digest}:{}", lines.join(",")).as_bytes(),
    )
}
use super::acceptance::AcceptanceMode;
use super::{
    AcceptanceSpec, CriterionKind, GoalDecision, GoalJudge, GoalRecord, GoalService, GoalStatus,
    Independence, TurnObservation,
};
use crate::Harness;

/// Did a question this turn put to a person reach nobody?
///
/// The answer is the loop's own durable record, not a guess about who is watching: the loop
/// writes `question_pending` before it waits and `question_answered` with
/// `unavailable` / `expired` when no answer came back — including the case where nobody was
/// attendable at all, which is why counting broker replies would miss it.
///
/// A goal that needed a person and got none must park (`waiting_user`) instead of quietly
/// continuing on the model's declared default: the default is what keeps a *turn* from
/// hanging, not permission for a *goal* to decide a person's question for them.
pub(super) fn nobody_answered(store: &pet_store::Store, identity: &Identity, turn_id: &str) -> u64 {
    let events = match store.read_recent_events(&identity.session_id, &identity.branch_id, 2_000) {
        Ok(events) => events,
        Err(_) => return 0,
    };
    events
        .iter()
        .filter(|event| {
            event.category == pet_kernel::event::Category::QuestionAnswered
                && event.identity.turn_id.as_deref() == Some(turn_id)
                && matches!(
                    event.payload["status"].as_str(),
                    Some("unavailable") | Some("expired")
                )
        })
        .count() as u64
}

/// Records the facts a goal turn may never have summarised away — what the goal **is** and what
/// it **must satisfy** — as durable live context blocks on the branch this turn runs on.
///
/// The blocks are what the assembler re-states **verbatim** above the conversation on every
/// request, so a fold can shorten the history without shortening the goal or its acceptance.
/// They are written before the turn starts — the loop publishes them together with the turn's
/// own intent — and once per goal revision: a replay of the same revision finds the event and
/// writes nothing.
///
/// The revision of each block is bumped past whatever this branch already carries **for that
/// key**, because two goals may share a session and the newest one has to supersede the older
/// one even when its own revision number is lower.
pub(super) fn record_goal_blocks(
    store: &pet_store::Store,
    target: &Identity,
    goal: &GoalRecord,
    goal_revision: u64,
) -> Result<(), String> {
    // An ended goal states nothing: writing its blocks again would revive a fact the retire
    // below withdrew, and no turn is bought for a terminal goal anyway.
    if is_terminal(goal.status) {
        return Ok(());
    }
    record_live_block(
        store,
        target,
        pet_context::LIVE_KEY_GOAL,
        &goal.objective,
        "live-goal",
        &goal.goal_id,
        goal_revision,
    )?;
    record_live_block(
        store,
        target,
        pet_context::LIVE_KEY_CONSTRAINTS,
        &acceptance_block(&goal.acceptance),
        "live-constraint",
        &goal.goal_id,
        goal_revision,
    )
}

/// Whether this status ends the goal for good.
pub(super) fn is_terminal(status: GoalStatus) -> bool {
    matches!(status, GoalStatus::Completed | GoalStatus::Cancelled)
}

/// Withdraws this goal's two blocks from `target`'s branch, if that branch still states them.
///
/// The blocks are what every request re-states verbatim, so a goal that ended and left them
/// behind keeps telling later turns that the work is still the one to do. Retirement is an
/// event, not a deletion: the earlier versions stay in the log with their value and their
/// provenance, and the newest version — same `key`, same value, `retired: true` — is what the
/// reader sees (`LiveBlocks::active` renders nothing for it).
///
/// Both blocks go through this one writer, and only the goal they name may withdraw them: a
/// block whose `source_event_id` is not this goal's own record belongs to another goal that
/// wrote the same keys later, and retiring it would erase work that is still running. The same
/// check makes retirement idempotent — a block already retired, or one that is not this goal's,
/// is skipped instead of written again.
pub(super) fn retire_goal_blocks(
    store: &pet_store::Store,
    target: &Identity,
    goal: &GoalRecord,
) -> Result<(), String> {
    if !is_terminal(goal.status) {
        return Ok(());
    }
    let blocks = current_blocks(store, target)?;
    withdraw_blocks(store, &blocks, target, goal).map(|_| ())
}

/// The same withdrawal over blocks a caller already read — the restart pass reads one branch
/// once for every goal whose turns ran there. Answers whether a record was written, so that
/// pass can tell "repaired" from "already withdrawn".
pub(super) fn withdraw_blocks(
    store: &pet_store::Store,
    blocks: &pet_context::LiveBlocks,
    target: &Identity,
    goal: &GoalRecord,
) -> Result<bool, String> {
    if !is_terminal(goal.status) {
        return Ok(false);
    }
    let mut written = retire_live_block(
        store,
        target,
        goal,
        blocks,
        pet_context::LIVE_KEY_GOAL,
        "live-goal",
    )?;
    written |= retire_live_block(
        store,
        target,
        goal,
        blocks,
        pet_context::LIVE_KEY_CONSTRAINTS,
        "live-constraint",
    )?;
    Ok(written)
}

/// The newest record of every key on one branch, which is what a request renders.
pub(super) fn current_blocks(
    store: &pet_store::Store,
    target: &Identity,
) -> Result<pet_context::LiveBlocks, String> {
    Ok(branch_snapshot(store, &target.session_id, &target.branch_id)?.blocks)
}

/// One branch's live blocks, and the identity a record written there belongs under.
///
/// The identity is the branch's own newest record: the store keeps who wrote it, and a writer
/// that invented one would claim an author it cannot know. The restart pass needs both, so the
/// one read that answers "what does this branch state" answers it here for every caller.
pub(super) struct BranchSnapshot {
    pub blocks: pet_context::LiveBlocks,
    pub identity: Option<Identity>,
}

pub(super) fn branch_snapshot(
    store: &pet_store::Store,
    session_id: &str,
    branch_id: &str,
) -> Result<BranchSnapshot, String> {
    let events = store
        .writer_history_events(session_id, branch_id)
        .map_err(|error| error.to_string())?;
    let identity = events
        .iter()
        .rev()
        .find(|event| {
            event.identity.session_id == session_id && event.identity.branch_id == branch_id
        })
        .map(|event| event.identity.clone());
    Ok(BranchSnapshot {
        blocks: pet_context::LiveBlocks::from_events(&events),
        identity,
    })
}

/// One key's retirement: the newest record, when it is still this goal's and not yet retired.
fn retire_live_block(
    store: &pet_store::Store,
    target: &Identity,
    goal: &GoalRecord,
    blocks: &pet_context::LiveBlocks,
    key: &str,
    kind: &str,
) -> Result<bool, String> {
    let Some(previous) = blocks.get(key).cloned() else {
        return Ok(false);
    };
    if previous.retired {
        return Ok(false);
    }
    if !owns_block_in_lineage(
        store,
        target,
        kind,
        &goal.goal_id,
        &previous.source_event_id,
    )? {
        // Another goal wrote this key after this one; that goal's block is still live.
        return Ok(false);
    }
    let revision = previous
        .revision
        .checked_add(1)
        .ok_or("live block revision exhausted")?;
    let event_id = format!(
        "{}retire-{revision}",
        live_event_prefix(target, kind, &goal.goal_id)
    );
    if store
        .event_by_id(&event_id)
        .map_err(|error| error.to_string())?
        .is_some()
    {
        return Ok(false);
    }
    let block = pet_context::LiveContextBlock {
        key: key.to_string(),
        // The text stays with the withdrawal: a reader of the log can still see what was
        // withdrawn without resolving the record that wrote it.
        value: previous.value,
        source_event_id: event_id.clone(),
        source_sequence: 0,
        revision,
        retired: true,
    };
    store
        .append_events(vec![pet_store::NewEvent::new(
            event_id,
            pet_kernel::event::Category::LiveContextBlock,
            target,
            block.payload(),
        )])
        .map_err(|error| error.to_string())?;
    Ok(true)
}

/// The event-id stem of one kind's records for one goal **on one branch**.
///
/// An event id is global to the store, so a branch-blind id made the same goal's record on a
/// second branch read as a replay of the first one's — the second branch's block was never
/// written. The scope is the session, the branch and the goal, digested once: the same goal on
/// the same branch keeps one idempotent id, and no other branch can collide with it.
fn live_event_prefix(target: &Identity, kind: &str, goal_id: &str) -> String {
    live_event_prefix_on(&target.session_id, &target.branch_id, kind, goal_id)
}

fn live_event_prefix_on(session_id: &str, branch_id: &str, kind: &str, goal_id: &str) -> String {
    let digest = pet_kernel::canonical::sha256_digest(
        format!("{session_id}:{branch_id}:{goal_id}").as_bytes(),
    );
    let hex = digest.strip_prefix("sha256:").unwrap_or(&digest);
    format!("event:{kind}-{}-", &hex[..hex.len().min(16)])
}

/// Whether `source_event_id` is a record this goal itself wrote.
///
/// Two shapes are its own: the branch-scoped stem this build writes, and the older
/// branch-blind `event:{kind}-{goal suffix}-{revision}` a previous build left in stores, whose
/// blocks would otherwise never be withdrawn because no reader could attribute them.
///
/// The remainder has to be a revision (optionally marked `retire-`), not just any suffix: a
/// goal whose id is a prefix of another's (`goal:abc` vs `goal:abc-def`) must not claim the
/// other's record by comparing strings alone.
fn owns_block(target: &Identity, kind: &str, goal_id: &str, source_event_id: &str) -> bool {
    owns_block_on_branch(
        &target.session_id,
        &target.branch_id,
        kind,
        goal_id,
        source_event_id,
    )
}

fn owns_block_on_branch(
    session_id: &str,
    branch_id: &str,
    kind: &str,
    goal_id: &str,
    source_event_id: &str,
) -> bool {
    let scoped = live_event_prefix_on(session_id, branch_id, kind, goal_id);
    let legacy = format!("event:{kind}-{}-", crate::suffix(goal_id));
    let owned = [scoped.as_str(), legacy.as_str()]
        .into_iter()
        .any(|prefix| revision_of(source_event_id, prefix).is_some());
    owned
}

/// Whether `source_event_id` is a record this goal wrote on the target branch or on an
/// ancestor branch whose history the target inherited. A child branch may withdraw a block it
/// inherited from its parent without touching the parent's own branch.
fn owns_block_in_lineage(
    store: &pet_store::Store,
    target: &Identity,
    kind: &str,
    goal_id: &str,
    source_event_id: &str,
) -> Result<bool, String> {
    if owns_block(target, kind, goal_id, source_event_id) {
        return Ok(true);
    }
    let mut current = target.branch_id.clone();
    let mut seen = std::collections::BTreeSet::new();
    while seen.insert(current.clone()) && seen.len() <= pet_store::branch::MAX_LINEAGE_DEPTH {
        let Some(fork) = store
            .branch_fork(&target.session_id, &current)
            .map_err(|error| error.to_string())?
        else {
            break;
        };
        let ancestor = fork.parent_branch_id;
        if owns_block_on_branch(
            &target.session_id,
            &ancestor,
            kind,
            goal_id,
            source_event_id,
        ) {
            return Ok(true);
        }
        current = ancestor;
    }
    Ok(false)
}

/// The revision an id states under `prefix`, when it states one at all.
fn revision_of(event_id: &str, prefix: &str) -> Option<u64> {
    let rest = event_id.strip_prefix(prefix)?;
    let rest = rest.strip_prefix("retire-").unwrap_or(rest);
    rest.parse::<u64>().ok()
}

/// The acceptance criterion as the block states it: **every** criterion, verbatim.
///
/// The turn's verifier runs one check — the first — while the goal is judged against all of
/// them, machine and attested alike. A block carrying only the command the verifier will run
/// would let a later round trade the rest for its own reading of "the tests pass", and after a
/// cut this text is the criterion.
fn acceptance_block(acceptance: &AcceptanceSpec) -> String {
    let mut lines = vec![
        format!(
            "mode: {}",
            match acceptance.mode {
                AcceptanceMode::All => "all",
            }
        ),
        format!(
            "judge: {}",
            match acceptance.judge {
                GoalJudge::Local => "local",
                GoalJudge::Evaluator => "evaluator",
            }
        ),
    ];
    for (index, criterion) in acceptance.criteria.iter().enumerate() {
        lines.push(format!(
            "{}. [{}] {} ({}, {}): {}",
            index + 1,
            if criterion.required {
                "required"
            } else {
                "optional"
            },
            criterion.id,
            criterion.kind.as_str(),
            match criterion.independence {
                Independence::Machine => "machine",
                Independence::UserAttested => "user attested",
            },
            criterion.statement,
        ));
        match criterion.kind {
            CriterionKind::Check => {
                if let Some(command) = criterion.evidence["command"].as_array() {
                    let command: Vec<&str> = command.iter().filter_map(Value::as_str).collect();
                    lines.push(format!("   command: {}", command.join(" ")));
                }
                if let Some(cwd) = criterion.evidence["cwd"].as_str() {
                    lines.push(format!("   cwd: {cwd}"));
                }
                if let Some(exit) = criterion.evidence["expectedExit"].as_i64() {
                    lines.push(format!("   expected exit code: {exit}"));
                }
                if let Some(digest) = criterion.evidence["expectedStdoutSha"].as_str() {
                    lines.push(format!("   expected stdout digest: {digest}"));
                }
            }
            CriterionKind::Artifact => {
                if let Some(path) = criterion.evidence["path"].as_str() {
                    lines.push(format!("   path: {path}"));
                }
                if let Some(expect) = criterion.evidence["expect"].as_object() {
                    for (field, value) in expect {
                        lines.push(format!("   expect {field}: {}", evidence_text(value)));
                    }
                }
            }
            CriterionKind::Rubric => {
                for field in ["rubricRef", "judgeRef"] {
                    if let Some(value) = criterion.evidence[field].as_str() {
                        lines.push(format!("   {field}: {value}"));
                    }
                }
            }
            CriterionKind::Manual => {}
        }
    }
    lines.join("\n")
}

/// One evidence value as the block states it: a string is its own text, anything else is the
/// JSON scalar it already is.
fn evidence_text(value: &Value) -> String {
    value
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| value.to_string())
}

/// Writes one key's newest version, once.
///
/// `event_id` is the record's identity: a replay of the same revision finds it and writes
/// nothing. A value the branch already states under this key is not written again either —
/// re-writing it would move the block's revision and sequence, and a cached prefix would be
/// lost to say exactly what it said before — **when that version is this goal's own record**.
/// Two goals can state the same objective, or acceptance bytes identical down to the last
/// character, and they are still two goals: the second one writes its own provenance, because
/// the first one's end may only withdraw what the first one wrote.
fn record_live_block(
    store: &pet_store::Store,
    target: &Identity,
    key: &str,
    value: &str,
    kind: &str,
    goal_id: &str,
    goal_revision: u64,
) -> Result<(), String> {
    let event_id = format!(
        "{}{goal_revision}",
        live_event_prefix(target, kind, goal_id)
    );
    if store
        .event_by_id(&event_id)
        .map_err(|error| error.to_string())?
        .is_some()
    {
        return Ok(());
    }
    // The newest version of **this key**, not the newest record of the category: goal,
    // acceptance and plan blocks share it, so the category's newest record is regularly another
    // key — a plan written after a goal would otherwise be read as "no previous version", and a
    // block that should supersede an older goal would be written with a lower revision.
    let previous = current_blocks(store, target)?.get(key).cloned();
    if let Some(block) = previous.as_ref() {
        if !block.retired
            && block.value == value
            && owns_block_in_lineage(store, target, kind, goal_id, &block.source_event_id)?
        {
            return Ok(());
        }
    }
    let previous_revision = previous.map(|block| block.revision).unwrap_or(0);
    let block = pet_context::LiveContextBlock {
        key: key.to_string(),
        value: value.to_string(),
        // Provenance is the envelope this record becomes, read back by the block's reader.
        source_event_id: event_id.clone(),
        source_sequence: 0,
        revision: goal_revision.max(previous_revision.saturating_add(1)),
        retired: false,
    };
    store
        .append_events(vec![pet_store::NewEvent::new(
            event_id,
            pet_kernel::event::Category::LiveContextBlock,
            target,
            block.payload(),
        )])
        .map_err(|error| error.to_string())?;
    Ok(())
}

/// Does this answer *claim* completion? Recorded, never trusted (§16.4 rule ⑦).
///
/// The structured fact is evidence: [`GoalRecord::finish_turn`] only completes on
/// acceptance coverage. This function exists for the other, weaker fact — "the model says
/// it is done" — and that claim must not be manufactured out of its negation. A token
/// match alone would read "not done yet" as a completion proposal, which is exactly the
/// false audit the goal card then shows to a person.
pub(crate) fn proposes_completion(answer: &str) -> bool {
    let mut start = 0;
    for (index, character) in answer.char_indices() {
        if matches!(
            character,
            '.' | '!' | '?' | '。' | '！' | '？' | '\n' | ';' | '；'
        ) {
            if claims_completion_in(&answer[start..index + character.len_utf8()]) {
                return true;
            }
            start = index + character.len_utf8();
        }
    }
    claims_completion_in(&answer[start..])
}

fn claims_completion_in(sentence: &str) -> bool {
    let sentence = sentence.trim();
    if sentence.is_empty() {
        return false;
    }
    // A question is a request for an answer, not a claim about the work.
    if sentence.ends_with('?') || sentence.ends_with('？') {
        return false;
    }
    if claims_completion_english(sentence) {
        return true;
    }
    claims_completion_chinese(sentence)
}

fn claims_completion_english(sentence: &str) -> bool {
    const NEGATIONS: &[&str] = &[
        "not",
        "no",
        "never",
        "none",
        "nor",
        "without",
        "cannot",
        "can't",
        "won't",
        "wouldn't",
        "shouldn't",
        "couldn't",
        "isn't",
        "aren't",
        "wasn't",
        "weren't",
        "don't",
        "doesn't",
        "didn't",
        "hasn't",
        "haven't",
        "hadn't",
        "unable",
        "yet",
        "almost",
        "nearly",
        "partly",
        "partially",
        "half",
        "mostly",
        "will",
        "would",
        "should",
        "could",
        "may",
        "might",
        "must",
        "until",
        "before",
        "unless",
        "when",
        "if",
        "once",
        "still",
    ];
    let lowered = sentence.to_lowercase();
    let tokens: Vec<&str> = lowered
        .split(|character: char| {
            !(character.is_alphanumeric() || character == '\'' || character == '’')
        })
        .filter(|token| !token.is_empty())
        .collect();
    for (index, token) in tokens.iter().enumerate() {
        let claims = matches!(*token, "done" | "completed" | "finished" | "complete");
        if !claims {
            continue;
        }
        // `complete` is also an adjective ("the complete report"); accept it only where it
        // reads as a state of the work.
        if *token == "complete"
            && !tokens.get(index.wrapping_sub(1)).is_some_and(|previous| {
                matches!(
                    *previous,
                    "is" | "are" | "am" | "was" | "were" | "now" | "all" | "fully" | "completely"
                )
            })
        {
            continue;
        }
        let from = index.saturating_sub(6);
        if tokens[from..index]
            .iter()
            .any(|word| NEGATIONS.contains(word))
        {
            continue;
        }
        return true;
    }
    false
}

fn claims_completion_chinese(sentence: &str) -> bool {
    const COMPLETIONS: &[&str] = &["完成", "做完", "搞定", "结束"];
    const NEGATIONS: &[&str] = &[
        "未",
        "没",
        "没有",
        "尚未",
        "还没",
        "未曾",
        "未能",
        "不能",
        "无法",
        "不到",
        "不了",
        "不成",
        "差点",
        "差一点",
        "将近",
        "即将",
        "将要",
        "快要",
        "如果",
        "一旦",
        "直到",
        "直到全部",
        "基本",
        "大体",
        "部分",
        "一半",
        "过半",
        "大半",
        "计划",
        "打算",
        "想要",
        "需要",
        "要",
    ];
    const SUFFIX_NEGATIONS: &[&str] = &["不了", "不成", "一半", "部分", "过半", "大半", "吗", "么"];
    let characters: Vec<char> = sentence.chars().collect();
    for completion in COMPLETIONS {
        let needle: Vec<char> = completion.chars().collect();
        if needle.is_empty() || characters.len() < needle.len() {
            continue;
        }
        for start in 0..=characters.len() - needle.len() {
            if characters[start..start + needle.len()] != needle[..] {
                continue;
            }
            let from = start.saturating_sub(6);
            let prefix: String = characters[from..start].iter().collect();
            if NEGATIONS.iter().any(|negation| prefix.contains(negation)) {
                continue;
            }
            let suffix: String = characters[start + needle.len()..].iter().take(4).collect();
            if SUFFIX_NEGATIONS
                .iter()
                .any(|negation| suffix.contains(negation))
            {
                continue;
            }
            return true;
        }
    }
    false
}

pub(crate) struct GoalProvider {
    pub inner: Arc<dyn Provider>,
    pub store: pet_store::Store,
    pub goal_id: String,
}

impl Provider for GoalProvider {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }
    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }
    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        self.inner.model_limits()
    }
    fn model_capabilities(&self) -> Option<pet_kernel::ports::ModelCapabilities> {
        self.inner.model_capabilities()
    }
    fn dispatch_accounting(&self) -> pet_kernel::ports::DispatchAccounting {
        self.inner.dispatch_accounting()
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.gated_stream(request, sink, cancel, false)
    }

    fn stream_parent_wrap_up<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.gated_stream(request, sink, cancel, true)
    }
}

impl GoalProvider {
    fn gated_stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
        wrap_up: bool,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            let service = GoalService::new(self.store.clone());
            let (revision, mut goal) = service
                .read(&self.goal_id)
                .map_err(rejected)?
                .ok_or_else(|| rejected("unknown goal"))?;
            if goal.status != GoalStatus::Active
                || goal
                    .budget
                    .max_work_requests
                    .is_some_and(|max| goal.budget_spent.work_requests >= max)
                || goal
                    .budget
                    .max_active_ms
                    .is_some_and(|max| goal.budget_spent.active_ms >= max)
            {
                return Err(rejected("goal request or active-time budget exhausted"));
            }
            goal.budget_spent.work_requests += 1;
            let mutation = format!("goal-request:{}:{}", self.goal_id, revision);
            service
                .save(goal, Some(revision), &mutation)
                .map_err(rejected)?;
            if wrap_up {
                self.inner
                    .stream_parent_wrap_up(request, sink, cancel)
                    .await
            } else {
                self.inner.stream(request, sink, cancel).await
            }
        })
    }
}

fn rejected(message: impl Into<String>) -> ProviderError {
    ProviderError::new(ProviderErrorClass::RequestRejected, message)
}

/// This turn's task pool, ended exactly once — after everything that could still spawn into it.
///
/// The independent evaluator is a child of the turn it reviews, so the pool has to outlive the
/// settlement: `end_turn` reclaims the state a child would reserve from, and an evaluator that
/// spawns after that finds no parent scope and silently judges nothing. It used to run right
/// after the turn's terminal, one statement before the review; that made `judge=evaluator` on a
/// goal turn a no-op. Every other exit — a `?` on a store read, a panicked runner — must still
/// end the pool, which a drop guard does and a line at the end of the happy path does not.
struct ParentPoolLifetime {
    tasks: Arc<crate::tasks::TaskService>,
    parent_turn_id: String,
    ended: bool,
}

impl ParentPoolLifetime {
    fn new(tasks: Arc<crate::tasks::TaskService>, parent_turn_id: String) -> ParentPoolLifetime {
        ParentPoolLifetime {
            tasks,
            parent_turn_id,
            ended: false,
        }
    }

    fn end(mut self) {
        self.ended = true;
        self.tasks.end_turn(&self.parent_turn_id);
    }
}

impl Drop for ParentPoolLifetime {
    fn drop(&mut self) {
        if !self.ended {
            self.tasks.end_turn(&self.parent_turn_id);
        }
    }
}

impl Harness {
    pub async fn run_goal(
        &self,
        goal_id: &str,
        identity: Identity,
        cancel: CancelToken,
    ) -> Result<GoalRecord, String> {
        self.run_goal_inner(goal_id, identity, cancel, None, None)
            .await
    }

    /// One scheduler window's continuation, delivered **at most once**.
    ///
    /// The clock is the product's (`pet/scheduler` — one QTimer for the whole app), so this is
    /// the receiving side of that clock, not a second one: it never polls, it is called, and the
    /// window key it is given is what makes a repeated delivery harmless. The same key twice —
    /// the app restarted between them, or a retry crossed a slow reply — finds the acceptance
    /// already recorded in `pet-store` and returns without buying a turn. Nothing is replayed,
    /// which is the property a "catch up on missed windows" loop must not be able to violate.
    ///
    /// A *different* window key is a different delivery: that is what lets a real schedule
    /// advance while a stale replay is dropped.
    pub async fn submit_goal_window(
        &self,
        goal_id: &str,
        window_key: &str,
        identity: Identity,
        cancel: CancelToken,
    ) -> Result<GoalRecord, String> {
        if window_key.trim().is_empty()
            || window_key.len() > 128
            || !window_key
                .chars()
                .all(|character| character.is_ascii_alphanumeric() || "-_:.".contains(character))
        {
            return Err("a scheduler window key must be a short stable token".into());
        }
        self.run_goal_inner(goal_id, identity, cancel, Some(window_key), None)
            .await
    }

    pub(super) async fn admit_goal_window(
        &self,
        goal_id: String,
        window: String,
        identity: Identity,
    ) -> Result<GoalStatus, String> {
        let (admitted, receipt) = oneshot::channel();
        let harness = self.clone();
        let run = tokio::spawn(async move {
            let result = harness
                .run_goal_inner(
                    &goal_id,
                    identity,
                    CancelToken::new(),
                    Some(&window),
                    Some(admitted),
                )
                .await;
            if let Err(reason) = &result {
                eprintln!("goal window {goal_id}/{window}: {reason}");
            }
            (window, result)
        });
        if let Ok(status) = receipt.await {
            return Ok(status);
        }
        let (window, result) = run.await.map_err(|error| error.to_string())?;
        let record = result?;
        if record.delivered_windows.contains(&window) {
            Ok(record.status)
        } else {
            Err("window_not_accepted".into())
        }
    }

    async fn run_goal_inner(
        &self,
        goal_id: &str,
        identity: Identity,
        cancel: CancelToken,
        window: Option<&str>,
        mut admitted: Option<oneshot::Sender<GoalStatus>>,
    ) -> Result<GoalRecord, String> {
        let _goal_claim = self.inner.goal_claims.take(goal_id)?;
        let service = self.goal_service();
        let (_, initial) = service.read(goal_id)?.ok_or("unknown goal")?;
        if initial.workspace_id != self.config().workspace_id
            || identity.profile_id != self.config().profile_id
            || identity.backend_id != self.config().backend_id
        {
            return Err("goal workspace or identity does not match this harness".into());
        }
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        if self
            .inner
            .settlement
            .branch(&key)
            .current()
            .is_some_and(|turn| !turn.takeable())
        {
            return Err("a turn already owns this session/branch".into());
        }
        let mut window_pending = window;
        let mut claim: Option<crate::RunningTurnGuard> = None;
        loop {
            let (version, mut goal) = service.read(goal_id)?.ok_or("unknown goal")?;
            // A window replay is answered before the status gate: "this delivery already
            // happened" is true whether the goal went on to pause, block or complete, and a
            // replay must not be able to start a stopped goal again.
            if let Some(window) = window_pending {
                if goal.delivered_windows.iter().any(|seen| seen == window) {
                    goal.next_action =
                        "this window was already accepted; nothing was replayed".into();
                    return Ok(goal);
                }
            }
            if goal.status != GoalStatus::Active {
                return Ok(goal);
            }
            if cancel.is_cancelled() {
                goal.status = GoalStatus::Cancelled;
                goal.last_decision = GoalDecision::Cancelled;
                goal.next_action = "cancelled by user".into();
                service.save(
                    goal.clone(),
                    Some(version),
                    &format!("goal-cancel:{goal_id}:{version}"),
                )?;
                // The status is durable before the facts it ends are withdrawn.
                retire_goal_blocks(self.store(), &identity, &goal)?;
                return Ok(goal);
            }
            if goal.exhausted() {
                goal.status = GoalStatus::Paused;
                goal.last_decision = GoalDecision::Pause;
                goal.next_action =
                    "budget exceeded; resume with a larger budget to keep this goal's evidence"
                        .into();
                service.save(
                    goal.clone(),
                    Some(version),
                    &format!("goal-budget:{goal_id}:{version}"),
                )?;
                return Ok(goal);
            }
            if goal.has_unsettled_attempts() {
                // A continuation bought a turn that no fold settled — a review that failed
                // after its turn finished, or a process that died before the fold. `attempt`
                // below counts *consumed* turns, so the next turn would be minted with the
                // unsettled turn's own id: the turn row is already there, `record_turn_start`
                // is a no-op, and a second terminal would overwrite the first. Refuse the new
                // turn and leave the record in the state the restart pass writes: the attempt
                // spent, the goal blocked with the reason, nothing judged.
                let mut settled = goal;
                if super::recovery::settle_pending_attempts(self.store(), &mut settled)? {
                    service.save(
                        settled.clone(),
                        Some(version),
                        &format!("goal-unsettled:{goal_id}:{version}"),
                    )?;
                }
                return Ok(settled);
            }
            let attempt = goal.consumed_turns.len() as u64 + 1;
            // A scheduler delivery names its own submission: the window key *is* the identity of
            // that delivery, so the store's existing acceptance dedupe is what makes a replay
            // free. Turns after the delivered one fall back to the per-attempt id.
            let submission = match window_pending {
                Some(window) => {
                    format!("submission:goal-window-{}-{window}", crate::suffix(goal_id))
                }
                _ => format!("submission:goal-{}-{attempt}", crate::suffix(goal_id)),
            };
            // Before the **first** turn of this invocation only: is the work already proven, or
            // is there nothing left that a turn could change? A crash between writing evidence
            // and writing the status leaves a goal that looks unfinished and is not, and a goal
            // whose remainder is a person's attestation must not buy a turn to ask again.
            //
            // Later iterations do not repeat the walk: the turn just finished judged the same
            // evidence, and a turn that had completed it would have left the loop already.
            if claim.is_none() {
                let state = service.workspace_state(&self.config().workspace)?;
                if goal.covered_on_resume(&self.config().workspace, &state.digest) {
                    let sentence = goal.covered_sentence();
                    goal.status = GoalStatus::Completed;
                    goal.last_decision = GoalDecision::Complete;
                    goal.uncovered.clear();
                    goal.next_action = sentence;
                    if let Some(note) = state.scope_note() {
                        goal.next_action.push_str(&format!("; {note}"));
                    }
                    service.save(
                        goal.clone(),
                        Some(version),
                        &format!("goal-resume-covered:{goal_id}:{version}"),
                    )?;
                    retire_goal_blocks(self.store(), &identity, &goal)?;
                    return Ok(goal);
                }
                // Nothing left that a turn could change (no required criterion, a deterministic
                // red finding no required criterion names, or only attested manual work): settle
                // instead of buying the same answer again. A goal an evaluator still has to
                // judge is *not* settled: its machine evidence can be complete while the
                // verdict that would let it complete has never been asked for.
                let uncovered = goal.acceptance.uncovered(&goal.evidence, goal.revision);
                let coverage_pending = goal.review_coverage_required()
                    && !goal.review_coverage_accepted(&self.config().workspace, &state.digest);
                if !coverage_pending {
                    if let Some((status, decision, next_action)) = goal.settled_verdict(&uncovered)
                    {
                        goal.status = status;
                        goal.last_decision = decision;
                        goal.next_action = next_action;
                        service.save(
                            goal.clone(),
                            Some(version),
                            &format!("goal-settled:{goal_id}:{version}"),
                        )?;
                        // A completed goal goes the way every other end does: the status is
                        // durable, then the blocks it makes false are withdrawn. The paused
                        // verdicts this branch also answers keep their blocks.
                        retire_goal_blocks(self.store(), &identity, &goal)?;
                        return Ok(goal);
                    }
                }
            }
            let backoff_ms = if attempt > 1 {
                100_u64
                    .saturating_mul(1_u64 << (attempt - 2).min(6))
                    .min(5_000)
            } else {
                0
            };
            let not_before_ms = (pet_kernel::time::now_epoch_millis().min(u128::from(u64::MAX))
                as u64)
                .saturating_add(backoff_ms);
            if backoff_ms > 0 {
                tokio::select! {
                    _ = tokio::time::sleep(std::time::Duration::from_millis(backoff_ms)) => {}
                    _ = cancel.cancelled() => { continue; }
                }
                let (current_version, current) = service.read(goal_id)?.ok_or("unknown goal")?;
                if current_version != version || current.status != GoalStatus::Active {
                    continue;
                }
            }
            let turn_id = format!("turn:goal-{}-{attempt}", crate::suffix(goal_id));
            let target = identity.clone().with_turn(&turn_id);
            // A goal work turn is machine-authored continuation text, not a person's
            // submission: state the machine transport so provenance and memory never treat
            // this prompt as the user's own request (the original request lives in the goal
            // record and its anchor event).
            let payload = json!({"sourceKind": "scheduler", "text":format!("Goal: {}\nAcceptance: {}\nNext action: {}\nPrevious turn: {:?}\nA DONE statement is only a completion proposal.", goal.objective,
                serde_json::to_string(&goal.acceptance).map_err(|error| error.to_string())?, goal.next_action, goal.last_turn_id)});
            let remaining_ms = goal
                .budget
                .max_active_ms
                .map(|max| max.saturating_sub(goal.budget_spent.active_ms));
            let mut request = self.turn_request(&target, &submission, &payload)?;
            // The goal and the acceptance it is judged against are the facts a fold may not
            // paraphrase. Recording them on this turn's branch *before* the request is
            // assembled is what lets the assembler re-state them verbatim above the
            // conversation on every round — and this turn buys no verification of its own, so
            // without the record the round would read no criterion at all.
            record_goal_blocks(self.store(), &target, &goal, version)?;
            let steering = Arc::new(SharedSteering::new());
            {
                let mut running = self.inner.settlement.branch(&key);
                if running.current().is_some_and(|turn| {
                    !turn.takeable()
                        && !claim.as_ref().is_some_and(|owner| {
                            owner.turn_id == turn.active.turn_id
                                && !turn.active()
                                && !turn.pending()
                        })
                }) {
                    return Err("a turn already owns this session/branch".into());
                }
                let dedup = pet_kernel::DedupKey::from_identity(&target, &submission);
                match self
                    .store()
                    .accept_submission(
                        &dedup,
                        &payload,
                        &pet_store::derive_receipt_id(&dedup),
                        None,
                    )
                    .map_err(|error| error.to_string())?
                {
                    pet_kernel::AcceptOutcome::New(receipt) => {
                        request.receipt = receipt;
                        if let Some(window) = window_pending.take() {
                            goal.delivered_windows.push(window.to_string());
                        }
                        // Every accepted turn is a goal work turn — the model-created goal's
                        // first hop included. It is reserved here, before the turn runs, and
                        // recorded in `continuation_attempts` so the fold cannot count it a
                        // second time. A duplicate submission returns below without reaching
                        // this line, which is the replay gate.
                        goal.budget_spent.continuations =
                            goal.budget_spent.continuations.saturating_add(1);
                        goal.continuation_attempts
                            .push(super::fold::ContinuationAttempt {
                                turn_id: turn_id.clone(),
                                backoff_ms,
                                not_before_ms,
                                started_at_ms: pet_kernel::time::now_epoch_millis()
                                    .min(u128::from(u64::MAX))
                                    as u64,
                            });
                        // The reservation and the turn row commit together, exactly like
                        // the page's continuation path: the runner's later
                        // `record_turn_start` is then an idempotent no-op, and a crash
                        // cannot leave a paid attempt with no turn to settle.
                        service.save_with_turn_start(
                            goal,
                            Some(version),
                            &format!("goal-start:{goal_id}:{turn_id}"),
                            &turn_id,
                            &target.session_id,
                            &target.branch_id,
                            Some(submission.as_str()),
                        )?;
                    }
                    pet_kernel::AcceptOutcome::Duplicate(_) if window.is_some() => {
                        // "Already delivered" is the normal answer to a replay, not a fault: the
                        // scheduler asked for this window before, the store says so, and the goal
                        // keeps whatever state that delivery left it in.
                        goal.next_action =
                            "this window was already accepted; nothing was replayed".into();
                        return Ok(goal);
                    }
                    pet_kernel::AcceptOutcome::Duplicate(_) => {
                        goal.status = GoalStatus::Blocked;
                        goal.next_action =
                            "inspect the accepted turn before resuming; no automatic replay".into();
                        service.save(
                            goal.clone(),
                            Some(version),
                            &format!("goal-recovery:{goal_id}:{version}"),
                        )?;
                        return Ok(goal);
                    }
                    pet_kernel::AcceptOutcome::Conflict { .. } => {
                        return Err("goal submission conflict".into());
                    }
                }
                let mut attempt = crate::RunningTurn::new(
                    turn_id.clone(),
                    cancel.clone(),
                    Some(steering.clone()),
                    Some(dedup),
                );
                attempt.goal_held = true;
                running.install(attempt);
            }
            if let Some(owner) = &mut claim {
                owner.turn_id.clone_from(&turn_id);
            } else {
                claim = Some(crate::RunningTurnGuard {
                    harness: self.clone(),
                    key: key.clone(),
                    turn_id: turn_id.clone(),
                });
            }
            if let Some(admitted) = admitted.take() {
                let _ = admitted.send(GoalStatus::Active);
            }
            // The pool has to outlive this attempt from the moment the request can start, not
            // from the moment the turn reports: `run_goal`'s own future is public, and a caller
            // that times it out, drops it, or aborts it never reaches a line at the end of this
            // body. A guard constructed here is dropped by every one of those exits, and
            // `end_turn` is safe when no pool was ever created, so the early construction costs
            // nothing and is the only thing that reclaims a pool the aborted turn left behind.
            // `catch_unwind` does not help: a dropped future is not a panic.
            let pool_lifetime =
                ParentPoolLifetime::new(self.inner.tasks.clone(), crate::task_pool_key(&target));
            let runner = self.goal_runner(&target, goal_id, remaining_ms);
            let runner = match runner {
                Ok(runner) => runner,
                Err(error) => {
                    crate::Settlement::finish_settlement_late(self.clone(), &target, error.clone());
                    return Err(error);
                }
            };
            let commit = self.inner.settlement.commit_port(&target);
            let report = AssertUnwindSafe(runner.run_turn_with_commit(
                request,
                TurnControl {
                    cancel: cancel.clone(),
                    display: Arc::new(crate::FanoutDisplay {
                        harness: self.clone(),
                        goal_attempt: true,
                    }),
                    approvals: self.workflow_broker(),
                    steering,
                },
                None,
                None,
                Some(&commit),
            ))
            .catch_unwind()
            .await;
            let report = match report {
                Ok(Ok(report)) => report,
                result => {
                    let (cause, detail) = match result {
                        Ok(Err(error)) => (
                            pet_loop::recovery::SettlementCause::StoreBusy,
                            error.to_string(),
                        ),
                        Err(_) => (
                            pet_loop::recovery::SettlementCause::RunnerPanicked,
                            "goal attempt panicked".into(),
                        ),
                        Ok(Ok(_)) => unreachable!(),
                    };
                    crate::Settlement::finish_interrupted(
                        self.clone(),
                        &target,
                        cause,
                        true,
                        detail.clone(),
                    );
                    return Err(detail);
                }
            };
            // The goal's children and its own bounded maintenance finish before returning the
            // attempt so no detached job keeps the store lease alive.
            let _ = self.store().prune();
            if cancel.is_cancelled()
                || report.terminal_state == pet_kernel::event::TerminalState::Cancelled
                || !report.execution_quiescent
                || report.side_effect_unknown
            {
                let (revision, mut stopped) = service.read(goal_id)?.ok_or("unknown goal")?;
                if stopped.status != GoalStatus::Active {
                    return Ok(stopped);
                }
                stopped.budget_spent.active_ms = stopped
                    .budget_spent
                    .active_ms
                    .saturating_add(report.active_ms);
                stopped.last_turn_id = Some(turn_id.clone());
                stopped.consumed_turns.push(turn_id.clone());
                stopped.status = if cancel.is_cancelled() {
                    GoalStatus::Cancelled
                } else {
                    GoalStatus::Blocked
                };
                stopped.last_decision = if cancel.is_cancelled() {
                    GoalDecision::Cancelled
                } else {
                    GoalDecision::Blocked
                };
                stopped.next_action = if cancel.is_cancelled() {
                    "cancelled by user"
                } else {
                    "reconcile unknown or nonquiescent execution"
                }
                .into();
                service.save(
                    stopped.clone(),
                    Some(revision),
                    &format!("goal-stopped:{goal_id}:{turn_id}"),
                )?;
                // A cancelled stop ends the goal; a blocked one does not, and the gate inside
                // the withdrawal leaves its blocks alone.
                retire_goal_blocks(self.store(), &identity, &stopped)?;
                return Ok(stopped);
            }
            // One walk for this instant, handed to the judgement below: re-walking here would
            // measure a second, later tree and call any difference "the acceptance changed it".
            let state = service.workspace_state(&self.config().workspace)?;
            let digest = state.digest;
            let content_digest = state.content_digest;
            let waiting_user = nobody_answered(self.store(), &target, &turn_id) > 0;
            let observation = TurnObservation {
                turn_id,
                attempt,
                workspace_digest: digest.clone(),
                content_digest,
                action_digest: pet_kernel::canonical::sha256_digest(report.answer.as_bytes()),
                artifact_digest: digest.clone(),
                // The child results of this conversation are part of "did anything new
                // happen" (F3B C2): a detached child that finished between two turns is
                // progress, even when the parent's own answer and the workspace are unchanged.
                // `target` is this turn's identity, so the scope is this conversation's own.
                new_facts_digest: goal_facts_digest(self.store(), &target, &report.answer, &digest),
                work_requests: 0,
                active_ms: report.active_ms,
                waiting_user,
                blocked: !report.execution_quiescent || report.side_effect_unknown,
                model_done: proposes_completion(&report.answer),
                evidence: vec![],
            };
            let (_, current) = service.read(goal_id)?.ok_or("unknown goal")?;
            let mut requests = super::review::requests(self.store(), &target, &report)?;
            let review = match requests.remove(goal_id) {
                Some(criterion_revision) => {
                    let ask = super::review::ReviewAsk {
                        goal: &current,
                        criterion_revision,
                        parent_turn_id: &report.turn_id,
                        count_turn: true,
                        judge: current.acceptance.judge,
                        cancel: cancel.clone(),
                        stopped: super::review::ReviewStop::Cancel,
                    };
                    match super::review::independent(self, &target, &digest, ask).await {
                        Ok(request) => Some(request),
                        Err(reason) => {
                            // A review that could not answer is not a verdict about the work,
                            // and it is not a reason to buy this turn again: the attempt is
                            // settled as spent and the goal is blocked with the cause, so the
                            // next delivery refuses instead of minting the same turn id.
                            return self.settle_unjudged_turn(
                                goal_id,
                                &report.turn_id,
                                &format!(
                                    "the independent review of this turn did not settle ({reason})"
                                ),
                            );
                        }
                    }
                }
                // An acceptance handed to the independent evaluator — or a Local goal whose
                // current revision already entered an effective coverage review — does not
                // fall back to skipping the review when the producer never asked: the request
                // is started here, against the tree this turn left, under the goal's declared
                // judge, and the fold waits for its verdict. A goal whose required remainder is
                // only attestations has nothing to send, and is left alone.
                None if current.review_coverage_required() => {
                    let ask = super::review::ReviewAsk {
                        goal: &current,
                        criterion_revision: current.revision,
                        parent_turn_id: &report.turn_id,
                        count_turn: true,
                        judge: current.acceptance.judge,
                        cancel: cancel.clone(),
                        stopped: super::review::ReviewStop::Cancel,
                    };
                    match super::review::independent(self, &target, &digest, ask).await {
                        Ok(request) => Some(request),
                        Err(reason) => {
                            return self.settle_unjudged_turn(
                                goal_id,
                                &report.turn_id,
                                &format!(
                                    "the independent evaluator did not settle this turn ({reason})"
                                ),
                            );
                        }
                    }
                }
                None => None,
            };
            let judged = service
                .judge_observation(
                    goal_id,
                    observation,
                    &self.config().workspace,
                    &target,
                    Some(&digest),
                    None,
                    review,
                )
                .await;
            // The evaluator, if this goal has one, has now settled and folded; the pool is only
            // still needed by a child that is running, which `end_turn` keeps.
            pool_lifetime.end();
            match judged {
                Ok(result) if result.status == GoalStatus::Active => {}
                Ok(result) => return Ok(result),
                Err(reason) => {
                    // The judgement refused the turn (a changed acceptance, another turn's
                    // review, a tree that moved under it): nothing folded, so the reservation
                    // is still open. Settle it rather than leave it to be re-minted.
                    return self.settle_unjudged_turn(goal_id, &report.turn_id, &reason);
                }
            }
        }
    }

    /// Settle the turn this invocation bought but no judgement settled, and answer the record
    /// that says so.
    ///
    /// Both `Err` exits after a turn has run — a review that could not answer, and a fold that
    /// refused the turn — leave the reservation entered and `consumed_turns` one short. Left
    /// alone, the next continuation counts that same list and mints the *same* turn id: the
    /// turn row already exists, `record_turn_start` is a no-op, and the new turn's terminal
    /// would overwrite the first one's. The attempt is settled the way
    /// `reconcile_after_restart` settles a process that died between the two: the budget stays
    /// spent, a terminal (when there is one) may become the previous business turn, and the
    /// goal is blocked with the cause on it. `last_review` and `evidence` are left exactly as
    /// the last judged turn left them — no verdict is invented for a turn nobody judged.
    fn settle_unjudged_turn(
        &self,
        goal_id: &str,
        turn_id: &str,
        cause: &str,
    ) -> Result<GoalRecord, String> {
        let service = self.goal_service();
        let (revision, mut goal) = service.read(goal_id)?.ok_or("unknown goal")?;
        if goal.status != GoalStatus::Active {
            return Ok(goal);
        }
        let has_terminal = self
            .store()
            .turn(turn_id)
            .map_err(|error| error.to_string())?
            .is_some_and(|turn| turn.terminal_event_id.is_some());
        let sentence = if has_terminal {
            format!(
                "{cause}; the turn's terminal is on record but no judgement settled it — inspect the recorded turn before resuming"
            )
        } else {
            format!(
                "{cause}; the turn has no recorded terminal and no judgement settled it — inspect the recorded turn before resuming"
            )
        };
        goal.settle_unsettled_attempt(turn_id, has_terminal, &sentence);
        service.save(
            goal.clone(),
            Some(revision),
            &format!("goal-unjudged:{goal_id}:{turn_id}"),
        )?;
        Ok(goal)
    }
}

#[cfg(test)]
mod tests {
    use super::{proposes_completion, record_goal_blocks, retire_goal_blocks};
    use crate::goals::evaluator::EvaluatorVerdict;
    use crate::goals::review::{ReviewRequest, ReviewStop};
    use crate::goals::{
        AcceptanceSpec, GoalBudget, GoalRecord, GoalService, GoalStatus, TurnObservation,
    };
    use pet_kernel::Identity;
    use serde_json::{json, Value};
    use std::collections::BTreeMap;
    use std::path::PathBuf;

    /// The directory the block writer's store lives in, so a test can reopen it.
    fn live_root(label: &str) -> std::path::PathBuf {
        let root =
            std::env::temp_dir().join(format!("live-goal-unit-{label}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        root
    }

    /// The store the block writer is exercised against, in its own directory per test.
    fn live_store(label: &str) -> pet_store::Store {
        open_store(&live_root(label))
    }

    fn open_store(root: &std::path::Path) -> pet_store::Store {
        pet_store::Store::open(pet_store::StoreOptions::new(
            root.join("store"),
            "profile:unit",
            "instance:unit",
            1,
        ))
        .expect("store opens")
    }

    fn live_target() -> Identity {
        Identity::new(
            "profile:unit",
            "instance:unit",
            1,
            "backend:unit",
            "session:unit",
            "branch:main",
        )
        .with_turn("turn:goal-1")
    }

    fn live_goal(objective: &str) -> super::GoalRecord {
        live_goal_with(
            objective,
            json!([{
                "id": "check:pass",
                "statement": "the workspace is intact",
                "required": true,
                "kind": "check",
                "evidence": {
                    "command": ["cmd.exe", "/D", "/C", "exit 0"],
                    "cwd": ".",
                    "timeoutMs": 5000,
                    "maxOutputBytes": 4096,
                    "expectedExit": 0
                },
                "independence": "machine"
            }]),
        )
    }

    fn live_goal_with(objective: &str, criteria: Value) -> super::GoalRecord {
        let acceptance: super::super::AcceptanceSpec =
            serde_json::from_value(json!({"mode": "all", "criteria": criteria}))
                .expect("acceptance parses");
        super::GoalRecord::create(
            "goal:live",
            objective,
            "workspace:unit",
            "config:unit",
            acceptance,
            super::super::GoalBudget::default(),
            true,
        )
        .expect("goal")
    }

    fn live_events(
        store: &pet_store::Store,
        target: &Identity,
    ) -> Vec<pet_context::LiveContextBlock> {
        store
            .read_all_events(&target.session_id, &target.branch_id)
            .expect("events read")
            .iter()
            .filter_map(pet_context::LiveContextBlock::from_event)
            .collect()
    }

    /// The newest version of every key, which is what a request renders.
    fn latest_blocks(store: &pet_store::Store, target: &Identity) -> pet_context::LiveBlocks {
        pet_context::LiveBlocks::from_events(
            &store
                .read_all_events(&target.session_id, &target.branch_id)
                .expect("events read"),
        )
    }

    /// How many records this branch holds for one key — versions, not renders.
    fn records_for(store: &pet_store::Store, target: &Identity, key: &str) -> usize {
        live_events(store, target)
            .iter()
            .filter(|block| block.key == key)
            .count()
    }

    /// The newest version of every key as a request on this branch renders it: the branch's
    /// canonical lineage, not only the leaf's own records.
    fn lineage_blocks(store: &pet_store::Store, target: &Identity) -> pet_context::LiveBlocks {
        let history = store
            .canonical_history(&target.session_id, &target.branch_id, 0)
            .expect("canonical history");
        pet_context::LiveBlocks::from_events(&history.events)
    }

    fn publish_branch(store: &pet_store::Store, target: &Identity) {
        let through = store
            .durable_high_watermark(&target.session_id, &target.branch_id)
            .expect("watermark");
        store
            .publish_through(&target.session_id, &target.branch_id, through)
            .expect("publish");
    }

    /// A published user message after the parent's blocks, so a fork cut in front of it
    /// inherits everything written before.
    fn append_anchor(store: &pet_store::Store, target: &Identity, event_id: &str) {
        store
            .append_events(vec![pet_store::NewEvent::new(
                event_id,
                pet_kernel::event::Category::UserIntent,
                target,
                json!({
                    "submissionId": format!("submission:{event_id}"),
                    "acceptanceReceiptRef": format!("receipt:{event_id}"),
                    "intentKind": "user_message",
                    "sourceKind": "cli",
                    "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
                    "canonicalizationVersion": "g1-cjson-v1",
                }),
            )])
            .expect("anchor event");
        publish_branch(store, target);
    }

    fn fork_from_parent(
        store: &pet_store::Store,
        parent: &Identity,
        child_branch: &str,
        fork_event_id: &str,
        anchor_event_id: &str,
    ) -> Identity {
        store
            .record_branch_fork(pet_store::BranchForkRequest::recall(
                parent,
                fork_event_id,
                child_branch,
                parent.turn_id.clone().unwrap_or_default(),
                anchor_event_id,
            ))
            .expect("fork");
        Identity {
            branch_id: child_branch.to_string(),
            ..parent.clone()
        }
    }

    /// One block written the way the plan writer writes: a record of the same category, for a
    /// different key.
    fn write_plan_block(store: &pet_store::Store, target: &Identity) {
        let block = pet_context::LiveContextBlock {
            key: pet_context::LIVE_KEY_PLAN.to_string(),
            value: "plan: first step".to_string(),
            source_event_id: "event:live-plan-1".to_string(),
            source_sequence: 0,
            revision: 1,
            retired: false,
        };
        store
            .append_events(vec![pet_store::NewEvent::new(
                "event:live-plan-1",
                pet_kernel::event::Category::LiveContextBlock,
                target,
                block.payload(),
            )])
            .expect("plan block");
    }

    /// The goal's revision is recorded once per key; a second attempt writes nothing, and the
    /// next revision supersedes it instead of appending a second copy to the prompt.
    #[test]
    fn a_goal_revision_is_recorded_once_and_the_newest_wins() {
        let store = live_store("record");
        let target = live_target();
        let first = live_goal("ship the parser");
        record_goal_blocks(&store, &target, &first, 1).expect("first record");
        record_goal_blocks(&store, &target, &first, 1).expect("replay");
        assert_eq!(
            records_for(&store, &target, pet_context::LIVE_KEY_GOAL),
            1,
            "a replay of the same goal revision writes no second record"
        );
        assert_eq!(
            records_for(&store, &target, pet_context::LIVE_KEY_CONSTRAINTS),
            1,
            "the same replay adds no second acceptance record either"
        );
        let through = store
            .durable_high_watermark(&target.session_id, &target.branch_id)
            .expect("watermark");
        store
            .publish_through(&target.session_id, &target.branch_id, through)
            .expect("publish");
        // The next goal revision still states the same objective and the same acceptance.
        // Recording either again would move the rendered bytes (revision and sequence) for no
        // change in what the model reads.
        record_goal_blocks(&store, &target, &first, 2).expect("unchanged objective");
        assert_eq!(
            records_for(&store, &target, pet_context::LIVE_KEY_GOAL),
            1,
            "the same objective is not re-written under a new revision"
        );
        assert_eq!(
            records_for(&store, &target, pet_context::LIVE_KEY_CONSTRAINTS),
            1,
            "the same acceptance is not re-written under a new revision"
        );
        let second = live_goal("ship the parser in Chinese");
        record_goal_blocks(&store, &target, &second, 3).expect("changed objective");
        let through = store
            .durable_high_watermark(&target.session_id, &target.branch_id)
            .expect("watermark");
        store
            .publish_through(&target.session_id, &target.branch_id, through)
            .expect("publish");
        let blocks = latest_blocks(&store, &target);
        let active = blocks.active();
        assert_eq!(active.len(), 2, "one rendered version per key");
        let goal = blocks
            .get(pet_context::LIVE_KEY_GOAL)
            .expect("the goal renders");
        assert_eq!(goal.value, "ship the parser in Chinese");
        assert_eq!(goal.revision, 3);
        assert!(
            goal.source_sequence > 0,
            "provenance names the record: {}",
            goal.source_sequence
        );
    }

    /// A goal that runs later in the same branch must supersede an older goal's block even
    /// when its own revision number is lower.
    #[test]
    fn a_later_goal_supersedes_an_older_one_on_the_same_branch() {
        let store = live_store("supersede");
        let target = live_target();
        record_goal_blocks(&store, &target, &live_goal("ship the parser"), 9).expect("older goal");
        let through = store
            .durable_high_watermark(&target.session_id, &target.branch_id)
            .expect("watermark");
        store
            .publish_through(&target.session_id, &target.branch_id, through)
            .expect("publish");
        let mut later = live_goal("translate the report");
        later.goal_id = "goal:later".into();
        record_goal_blocks(&store, &target, &later, 1).expect("later goal");
        let blocks = latest_blocks(&store, &target);
        let active = blocks.active();
        assert_eq!(active.len(), 2, "the goal and its acceptance");
        assert_eq!(
            blocks
                .get(pet_context::LIVE_KEY_GOAL)
                .map(|block| block.value.as_str()),
            Some("translate the report"),
            "the newest goal is the one the request re-states"
        );
        assert!(
            blocks
                .get(pet_context::LIVE_KEY_GOAL)
                .is_some_and(|block| block.revision > 9),
            "a lower goal revision still bumps past the block it replaces"
        );
    }

    /// Every criterion the goal is judged against is recorded, not only the one command the
    /// turn's verifier runs: after a cut, the block is all a later round has.
    #[test]
    fn every_acceptance_criterion_is_recorded_under_its_own_key() {
        let store = live_store("acceptance");
        let target = live_target();
        let goal = live_goal_with(
            "ship the parser",
            json!([
                {
                    "id": "check:build",
                    "statement": "the workspace builds",
                    "required": true,
                    "kind": "check",
                    "evidence": {
                        "command": ["cmd.exe", "/D", "/C", "cargo build"],
                        "cwd": ".",
                        "timeoutMs": 5000,
                        "maxOutputBytes": 4096,
                        "expectedExit": 0
                    },
                    "independence": "machine"
                },
                {
                    "id": "check:lint",
                    "statement": "the workspace lints",
                    "required": false,
                    "kind": "check",
                    "evidence": {
                        "command": ["cmd.exe", "/D", "/C", "cargo clippy"],
                        "cwd": ".",
                        "timeoutMs": 5000,
                        "maxOutputBytes": 4096,
                        "expectedExit": 0
                    },
                    "independence": "machine"
                },
                {
                    "id": "artifact:report",
                    "statement": "the report is on disk",
                    "required": true,
                    "kind": "artifact",
                    "evidence": {"path": "report.md", "expect": {"exists": true}},
                    "independence": "machine"
                },
                {
                    "id": "manual:review",
                    "statement": "a person signed the report off",
                    "required": true,
                    "kind": "manual",
                    "evidence": {},
                    "independence": "user_attested"
                }
            ]),
        );
        record_goal_blocks(&store, &target, &goal, 1).expect("record");
        let blocks = latest_blocks(&store, &target);
        let acceptance = blocks
            .get(pet_context::LIVE_KEY_CONSTRAINTS)
            .expect("the acceptance is a block of its own");
        for needle in [
            "check:build",
            "the workspace builds",
            "check:lint",
            "the workspace lints",
            "artifact:report",
            "the report is on disk",
            "manual:review",
            "a person signed the report off",
            "cargo build",
            "cargo clippy",
            "report.md",
        ] {
            assert!(
                acceptance.value.contains(needle),
                "the block states {needle}: {}",
                acceptance.value
            );
        }
        assert_eq!(acceptance.revision, 1);
        assert_eq!(
            blocks
                .get(pet_context::LIVE_KEY_GOAL)
                .map(|block| block.value.as_str()),
            Some("ship the parser"),
            "the objective keeps its own key"
        );
    }

    /// Neither goal block may be re-written for a replay of the same revision, and both are
    /// still there after the store is reopened — the block is a fact the next process reads.
    #[test]
    fn a_replayed_revision_writes_nothing_and_both_blocks_reopen() {
        let root = live_root("reopen");
        let target = live_target();
        let goal = live_goal("ship the parser");
        {
            let store = open_store(&root);
            record_goal_blocks(&store, &target, &goal, 1).expect("record");
            record_goal_blocks(&store, &target, &goal, 1).expect("replay");
            assert_eq!(records_for(&store, &target, pet_context::LIVE_KEY_GOAL), 1);
            assert_eq!(
                records_for(&store, &target, pet_context::LIVE_KEY_CONSTRAINTS),
                1
            );
        }
        let store = open_store(&root);
        let blocks = latest_blocks(&store, &target);
        assert_eq!(
            blocks
                .get(pet_context::LIVE_KEY_GOAL)
                .map(|block| block.value.as_str()),
            Some("ship the parser")
        );
        assert!(
            blocks
                .get(pet_context::LIVE_KEY_CONSTRAINTS)
                .is_some_and(|block| block.value.contains("check:pass")),
            "the acceptance survived the restart: {:?}",
            blocks.get(pet_context::LIVE_KEY_CONSTRAINTS)
        );
    }

    /// A plan written after a goal block is a newer record of the category, not of this key.
    /// Reading the category's newest record would reset the revision a goal block bumps past,
    /// and the older goal's text would keep rendering over the newer one.
    #[test]
    fn a_newer_plan_block_does_not_reset_the_revision_a_goal_block_bumps_past() {
        let store = live_store("plan-between");
        let target = live_target();
        record_goal_blocks(&store, &target, &live_goal("ship the parser"), 9).expect("older goal");
        let through = store
            .durable_high_watermark(&target.session_id, &target.branch_id)
            .expect("watermark");
        store
            .publish_through(&target.session_id, &target.branch_id, through)
            .expect("publish");
        write_plan_block(&store, &target);
        let later = live_goal_with(
            "translate the report",
            json!([{
                "id": "check:translated",
                "statement": "the report is translated",
                "required": true,
                "kind": "check",
                "evidence": {
                    "command": ["cmd.exe", "/D", "/C", "exit 0"],
                    "cwd": ".",
                    "timeoutMs": 5000,
                    "maxOutputBytes": 4096,
                    "expectedExit": 0
                },
                "independence": "machine"
            }]),
        );
        record_goal_blocks(&store, &target, &later, 1).expect("later goal");
        let blocks = latest_blocks(&store, &target);
        assert_eq!(
            blocks
                .get(pet_context::LIVE_KEY_GOAL)
                .map(|block| block.value.as_str()),
            Some("translate the report"),
            "the newer goal renders over the older one"
        );
        assert!(blocks
            .get(pet_context::LIVE_KEY_GOAL)
            .is_some_and(|block| block.revision > 9));
        assert!(
            blocks
                .get(pet_context::LIVE_KEY_CONSTRAINTS)
                .is_some_and(|block| block.revision > 9 && block.value.contains("check:translated")),
            "the acceptance bumps past its own previous version, not the plan's"
        );
        assert_eq!(
            blocks
                .get(pet_context::LIVE_KEY_PLAN)
                .map(|block| block.revision),
            Some(1)
        );
    }

    #[test]
    fn completion_is_claimed_by_a_plain_done() {
        for answer in [
            "DONE",
            "Done.",
            "done!",
            "I have completed the report.",
            "The task is complete.",
            "This is finished.",
            "任务已完成。",
            "做完了。",
        ] {
            assert!(proposes_completion(answer), "{answer:?} claims completion");
        }
    }

    #[test]
    fn negation_and_future_are_not_completion_claims() {
        for answer in [
            "not done yet",
            "This is not done.",
            "I have not finished.",
            "It is not complete.",
            "cannot be done",
            "almost done",
            "nearly finished",
            "I will finish it tomorrow.",
            "We should be done after the tests.",
            "Keep working until done.",
            "still working, not done",
            "未完成。",
            "还没有完成。",
            "尚未做完。",
            "没搞定。",
            "完成不了。",
            "不能完成。",
            "只完成了一半。",
            "即将完成。",
            "打算完成。",
            "完成了吗？",
        ] {
            assert!(
                !proposes_completion(answer),
                "{answer:?} is not a completion claim"
            );
        }
    }

    /// A goal, its service and the branch the blocks are written on: what a judgement needs.
    struct RetireSetup {
        root: PathBuf,
        store: pet_store::Store,
        service: GoalService,
        target: Identity,
        workspace: PathBuf,
        digest: String,
    }

    fn retire_setup(label: &str, criteria: Value) -> RetireSetup {
        let root = live_root(label);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = open_store(&root);
        let service = GoalService::new(store.clone());
        let acceptance: AcceptanceSpec =
            serde_json::from_value(json!({"mode": "all", "criteria": criteria}))
                .expect("acceptance");
        let goal = GoalRecord::create(
            "goal:live",
            "ship the parser",
            "workspace:unit",
            "config:unit",
            acceptance,
            GoalBudget::default(),
            true,
        )
        .expect("goal");
        service.save(goal, None, "create").expect("save");
        let digest = service.workspace_state(&workspace).expect("digest").digest;
        RetireSetup {
            root,
            store,
            service,
            target: live_target(),
            workspace,
            digest,
        }
    }

    /// Records the goal's blocks the way its turn would, from the row the service holds.
    fn record_current_blocks(setup: &RetireSetup) {
        let (revision, goal) = setup
            .service
            .read("goal:live")
            .expect("read")
            .expect("goal");
        record_goal_blocks(&setup.store, &setup.target, &goal, revision).expect("blocks");
    }

    fn observation() -> TurnObservation {
        TurnObservation {
            turn_id: "turn:goal-1".into(),
            attempt: 1,
            workspace_digest: String::new(),
            content_digest: String::new(),
            action_digest: "sha256:action".into(),
            artifact_digest: "sha256:artifact".into(),
            new_facts_digest: "sha256:facts".into(),
            work_requests: 0,
            active_ms: 1,
            waiting_user: false,
            blocked: false,
            model_done: true,
            evidence: vec![],
        }
    }

    fn assert_retired(store: &pet_store::Store, target: &Identity) {
        let blocks = latest_blocks(store, target);
        assert!(
            blocks.active().is_empty(),
            "an ended goal states nothing: {:?}",
            blocks.active()
        );
        for key in [
            pet_context::LIVE_KEY_GOAL,
            pet_context::LIVE_KEY_CONSTRAINTS,
        ] {
            let block = blocks
                .get(key)
                .unwrap_or_else(|| panic!("{key} lost its newest record"));
            assert!(block.retired, "{key} is withdrawn");
            assert_eq!(
                block.revision, 2,
                "{key}: one revision past the written one"
            );
            assert!(!block.value.is_empty(), "{key}: the withdrawn text stays");
        }
    }

    /// A judgement that completes the goal withdraws both blocks from the branch, so the next
    /// request no longer re-states work that is over.
    #[tokio::test]
    async fn a_completed_judgement_retires_the_goal_and_acceptance_blocks() {
        let setup = retire_setup(
            "retire-completed",
            json!([{
                "id": "check:pass",
                "statement": "the workspace is intact",
                "required": true,
                "kind": "check",
                "evidence": {
                    "command": ["cmd.exe", "/D", "/C", "exit 0"],
                    "cwd": ".",
                    "timeoutMs": 5000,
                    "maxOutputBytes": 4096,
                    "expectedExit": 0
                },
                "independence": "machine"
            }]),
        );
        record_current_blocks(&setup);
        let checks = BTreeMap::from([(
            "check:pass".to_string(),
            json!({
                "passed": true,
                "result": {
                    "verdict": "verified",
                    "verifier": {
                        "verifierId": pet_loop::verify::VERIFIER_ID,
                        "implementationVersion": pet_loop::verify::VERIFIER_VERSION
                    }
                },
                "independence": "separate_process"
            }),
        )]);
        let judged = setup
            .service
            .judge_observation(
                "goal:live",
                observation(),
                &setup.workspace,
                &setup.target,
                Some(&setup.digest),
                Some(checks),
                None,
            )
            .await
            .expect("judged");
        assert_eq!(judged.status, GoalStatus::Completed);
        assert_retired(&setup.store, &setup.target);
        let _ = std::fs::remove_dir_all(&setup.root);
    }

    /// The cancelled branch of the same judgement — a stop that landed before the save — ends
    /// the goal too, and its blocks go with it.
    #[tokio::test]
    async fn a_cancelled_judgement_retires_the_goal_and_acceptance_blocks() {
        let setup = retire_setup(
            "retire-cancelled",
            json!([{
                "id": "manual:review",
                "statement": "a person signed the report off",
                "required": true,
                "kind": "manual",
                "evidence": {},
                "independence": "user_attested"
            }]),
        );
        record_current_blocks(&setup);
        let review = ReviewRequest {
            criterion_revision: 1,
            count_turn: true,
            verdict: EvaluatorVerdict::Pass,
            coverage_judged: false,
            parent_turn_id: "turn:goal-1".into(),
            workspace_digest: setup.digest.clone(),
            subject_digest: setup.digest.clone(),
            progress_materials: Vec::new(),
            progress_rubrics: Vec::new(),
            reviewed_materials: Vec::new(),
            cancel: pet_kernel::CancelToken::new(),
            registration: None,
            stopped: ReviewStop::Cancel,
            reviewer_unavailable: false,
            evaluator_id: "evaluator:unit".into(),
            evaluator_evidence_ref: "blob:unit".into(),
            reason: None,
        };
        review.cancel.cancel(
            "user stopped the goal",
            &pet_kernel::time::now_rfc3339_millis(),
        );
        let judged = setup
            .service
            .judge_observation(
                "goal:live",
                observation(),
                &setup.workspace,
                &setup.target,
                Some(&setup.digest),
                None,
                Some(review),
            )
            .await
            .expect("judged");
        assert_eq!(judged.status, GoalStatus::Cancelled);
        assert_retired(&setup.store, &setup.target);
        let _ = std::fs::remove_dir_all(&setup.root);
    }

    /// Retirement is one event per key, not one per caller: a second retirement finds the
    /// newest record already retired and writes nothing.
    #[test]
    fn retiring_the_same_goal_twice_writes_one_record() {
        let store = live_store("retire-once");
        let target = live_target();
        let mut goal = live_goal("ship the parser");
        record_goal_blocks(&store, &target, &goal, 1).expect("record");
        goal.status = GoalStatus::Completed;
        retire_goal_blocks(&store, &target, &goal).expect("retire");
        retire_goal_blocks(&store, &target, &goal).expect("replay");
        for key in [
            pet_context::LIVE_KEY_GOAL,
            pet_context::LIVE_KEY_CONSTRAINTS,
        ] {
            assert_eq!(
                records_for(&store, &target, key),
                2,
                "{key}: the written version and one retirement"
            );
        }
        let blocks = latest_blocks(&store, &target);
        let block = blocks
            .get(pet_context::LIVE_KEY_GOAL)
            .expect("the withdrawal is the newest record");
        assert!(block.retired);
        assert_eq!(block.revision, 2);
        assert_eq!(block.value, "ship the parser", "the text is kept");
        assert!(
            block.source_event_id.contains("-retire-"),
            "the record says what it is: {}",
            block.source_event_id
        );
    }

    /// Another goal that wrote the same two keys owns them now. Completing the older goal must
    /// not withdraw work that is still running — the blocks belong to whoever wrote them last.
    #[test]
    fn another_goals_blocks_are_not_retired_by_a_completion() {
        let store = live_store("retire-other-goal");
        let target = live_target();
        let mut older = live_goal("ship the parser");
        older.goal_id = "goal:older".into();
        record_goal_blocks(&store, &target, &older, 1).expect("older goal");
        let mut later = live_goal_with(
            "translate the report",
            json!([{
                "id": "check:translated",
                "statement": "the report is translated",
                "required": true,
                "kind": "check",
                "evidence": {
                    "command": ["cmd.exe", "/D", "/C", "exit 0"],
                    "cwd": ".",
                    "timeoutMs": 5000,
                    "maxOutputBytes": 4096,
                    "expectedExit": 0
                },
                "independence": "machine"
            }]),
        );
        later.goal_id = "goal:later".into();
        record_goal_blocks(&store, &target, &later, 1).expect("later goal");
        let before = latest_blocks(&store, &target);

        let mut ended = older;
        ended.status = GoalStatus::Completed;
        retire_goal_blocks(&store, &target, &ended).expect("the older goal completes");

        let after = latest_blocks(&store, &target);
        for key in [
            pet_context::LIVE_KEY_GOAL,
            pet_context::LIVE_KEY_CONSTRAINTS,
        ] {
            assert_eq!(
                after.get(key),
                before.get(key),
                "{key}: the later goal's block is untouched"
            );
            assert!(!after.get(key).expect("block").retired);
        }
        assert_eq!(
            after.active().len(),
            2,
            "the later goal is still what every request states"
        );
        assert_eq!(
            records_for(&store, &target, pet_context::LIVE_KEY_GOAL),
            2,
            "no record was written for the older goal"
        );
    }

    /// An ended goal is never written back live: a late writer finds the terminal status and
    /// writes nothing, so a withdrawn block cannot be revived.
    #[test]
    fn a_terminal_goal_is_never_written_back_live() {
        let store = live_store("retire-terminal-writer");
        let target = live_target();
        let mut ended = live_goal("ship the parser");
        ended.status = GoalStatus::Completed;
        record_goal_blocks(&store, &target, &ended, 1).expect("terminal goal");
        assert_eq!(
            records_for(&store, &target, pet_context::LIVE_KEY_GOAL),
            0,
            "a terminal goal writes no block"
        );

        let mut live = live_goal("ship the parser");
        record_goal_blocks(&store, &target, &live, 1).expect("live goal");
        live.status = GoalStatus::Completed;
        retire_goal_blocks(&store, &target, &live).expect("retire");
        let mut late = live.clone();
        late.objective = "a later sentence".into();
        record_goal_blocks(&store, &target, &late, 2).expect("late write");
        let blocks = latest_blocks(&store, &target);
        assert!(
            blocks
                .get(pet_context::LIVE_KEY_GOAL)
                .is_some_and(|block| block.retired && block.value == "ship the parser"),
            "the withdrawn block stays withdrawn: {:?}",
            blocks.get(pet_context::LIVE_KEY_GOAL)
        );
        assert_eq!(
            records_for(&store, &target, pet_context::LIVE_KEY_GOAL),
            2,
            "the late writer added no record"
        );
    }

    /// A record id is global to the store, so the same goal on a second branch has to write a
    /// different id: a branch-blind one made the second write look like a replay, and the
    /// branch never got its block.
    #[test]
    fn the_same_goal_records_and_retires_per_branch() {
        let store = live_store("retire-branches");
        let left = live_target();
        let right = Identity {
            branch_id: "branch:side".into(),
            ..live_target()
        };
        let mut goal = live_goal("ship the parser");
        record_goal_blocks(&store, &left, &goal, 1).expect("left branch");
        record_goal_blocks(&store, &right, &goal, 1).expect("right branch");
        assert_eq!(
            records_for(&store, &left, pet_context::LIVE_KEY_GOAL),
            1,
            "the left branch records its own block"
        );
        assert_eq!(
            records_for(&store, &right, pet_context::LIVE_KEY_GOAL),
            1,
            "the right branch is not read as a replay of the left one"
        );

        goal.status = GoalStatus::Completed;
        retire_goal_blocks(&store, &left, &goal).expect("retire on the left branch");
        assert!(latest_blocks(&store, &left)
            .get(pet_context::LIVE_KEY_GOAL)
            .is_some_and(|block| block.retired));
        assert!(
            latest_blocks(&store, &right)
                .get(pet_context::LIVE_KEY_GOAL)
                .is_some_and(|block| !block.retired),
            "the other branch still states the goal"
        );
        assert_eq!(latest_blocks(&store, &right).active().len(), 2);
    }

    /// Writes one block the way the previous build did: a branch-blind id
    /// `event:{kind}-{goal suffix}-{revision}`, which no branch-scoped stem matches.
    fn append_legacy_block(
        store: &pet_store::Store,
        target: &Identity,
        key: &str,
        kind: &str,
        value: &str,
        goal: &super::GoalRecord,
        revision: u64,
    ) {
        let block = pet_context::LiveContextBlock {
            key: key.to_string(),
            value: value.to_string(),
            source_event_id: String::new(),
            source_sequence: 0,
            revision,
            retired: false,
        };
        let event_id = format!("event:{kind}-{}-{revision}", crate::suffix(&goal.goal_id));
        store
            .append_events(vec![pet_store::NewEvent::new(
                event_id,
                pet_kernel::event::Category::LiveContextBlock,
                target,
                block.payload(),
            )])
            .expect("legacy block");
    }

    /// Two goals can state the same objective — and an acceptance identical down to the byte.
    /// Each one's block has to be its own record: a value-only dedupe made the second goal's
    /// write a no-op, and the first goal's end then withdrew text the second one still needed.
    #[test]
    fn two_goals_with_the_same_text_each_own_their_block() {
        let store = live_store("same-text-two-goals");
        let target = live_target();
        let mut first = live_goal("ship the parser");
        first.goal_id = "goal:first".into();
        let mut second = live_goal("ship the parser");
        second.goal_id = "goal:second".into();
        assert_eq!(first.objective, second.objective);
        assert_eq!(
            super::acceptance_block(&first.acceptance),
            super::acceptance_block(&second.acceptance),
            "the two acceptances are the same bytes"
        );

        record_goal_blocks(&store, &target, &first, 1).expect("first goal");
        record_goal_blocks(&store, &target, &second, 1).expect("second goal");

        for key in [
            pet_context::LIVE_KEY_GOAL,
            pet_context::LIVE_KEY_CONSTRAINTS,
        ] {
            assert_eq!(
                records_for(&store, &target, key),
                2,
                "{key}: each goal wrote its own record, identical text or not"
            );
        }
        let before = latest_blocks(&store, &target);
        for (key, kind) in [
            (pet_context::LIVE_KEY_GOAL, "live-goal"),
            (pet_context::LIVE_KEY_CONSTRAINTS, "live-constraint"),
        ] {
            let block = before.get(key).expect("block");
            assert!(
                super::owns_block(&target, kind, &second.goal_id, &block.source_event_id),
                "{key}: the newest record is the second goal's own: {}",
                block.source_event_id
            );
        }

        first.status = GoalStatus::Completed;
        retire_goal_blocks(&store, &target, &first).expect("the first goal completes");

        let after = latest_blocks(&store, &target);
        for key in [
            pet_context::LIVE_KEY_GOAL,
            pet_context::LIVE_KEY_CONSTRAINTS,
        ] {
            let block = after.get(key).expect("block");
            assert_eq!(
                after.get(key),
                before.get(key),
                "{key}: the first goal's end withdrew nothing the second still states"
            );
            assert!(!block.retired, "{key}: still live for the second goal");
        }
        assert_eq!(after.active().len(), 2);

        second.status = GoalStatus::Completed;
        retire_goal_blocks(&store, &target, &second).expect("the second goal completes");
        assert!(
            latest_blocks(&store, &target).active().is_empty(),
            "the second goal's own end withdraws the shared text"
        );
    }

    /// A store written by the previous build holds `event:live-goal-{goal suffix}-{revision}`
    /// records. They state the same facts, so an end has to withdraw them too: an ownership
    /// test that only knew the branch-scoped stem would leave them rendered for good.
    #[test]
    fn a_legacy_record_is_withdrawn_by_its_goals_end() {
        let store = live_store("legacy-retire");
        let target = live_target();
        let mut goal = live_goal("ship the parser");
        goal.goal_id = "goal:abc".into();
        let constraints = super::acceptance_block(&goal.acceptance);
        append_legacy_block(
            &store,
            &target,
            pet_context::LIVE_KEY_GOAL,
            "live-goal",
            &goal.objective,
            &goal,
            7,
        );
        append_legacy_block(
            &store,
            &target,
            pet_context::LIVE_KEY_CONSTRAINTS,
            "live-constraint",
            &constraints,
            &goal,
            7,
        );
        assert_eq!(latest_blocks(&store, &target).active().len(), 2);

        // A goal whose id is this one plus a suffix must not be able to claim the record by
        // string prefix alone.
        let mut longer = goal.clone();
        longer.goal_id = "goal:abc-def".into();
        let claimed = latest_blocks(&store, &target)
            .get(pet_context::LIVE_KEY_GOAL)
            .is_some_and(|block| {
                super::owns_block(
                    &target,
                    "live-goal",
                    &longer.goal_id,
                    &block.source_event_id,
                )
            });
        assert!(!claimed, "goal:abc-def does not own goal:abc's record");

        goal.status = GoalStatus::Cancelled;
        retire_goal_blocks(&store, &target, &goal).expect("the goal ends");

        let blocks = latest_blocks(&store, &target);
        assert!(
            blocks.active().is_empty(),
            "the legacy record is withdrawn: {:?}",
            blocks.active()
        );
        for key in [
            pet_context::LIVE_KEY_GOAL,
            pet_context::LIVE_KEY_CONSTRAINTS,
        ] {
            let block = blocks
                .get(key)
                .expect("the withdrawal is the newest record");
            assert!(block.retired, "{key}");
            assert_eq!(
                block.revision, 8,
                "{key}: one revision past the legacy record"
            );
        }
    }

    /// A goal that only stopped for now still states what it is: pausing, blocking and waiting
    /// for a person are not ends, and withdrawing their blocks would hide unfinished work.
    #[test]
    fn a_paused_or_blocked_goal_keeps_its_blocks() {
        for (label, status) in [
            ("paused", GoalStatus::Paused),
            ("blocked", GoalStatus::Blocked),
            ("waiting", GoalStatus::WaitingUser),
        ] {
            let store = live_store(&format!("retire-stop-{label}"));
            let target = live_target();
            let goal = live_goal("ship the parser");
            record_goal_blocks(&store, &target, &goal, 1).expect("record");
            let mut stopping = goal;
            stopping.status = status;
            retire_goal_blocks(&store, &target, &stopping).expect("no withdrawal");
            let blocks = latest_blocks(&store, &target);
            assert_eq!(blocks.active().len(), 2, "{label}: the goal still renders");
            assert_eq!(
                records_for(&store, &target, pet_context::LIVE_KEY_GOAL),
                1,
                "{label}: no record was written"
            );
        }
    }

    /// A goal updated on a branch forked after its parent recorded revision 2 must supersede
    /// the inherited block, not be hidden by it, and its end must retire on the child branch
    /// while leaving the parent's block untouched.
    #[test]
    fn a_forked_goal_update_and_clear_reads_lineage_revision_and_keeps_branches_isolated() {
        let store = live_store("fork-goal-update-clear");
        let parent = live_target();
        let parent_goal = live_goal("parent objective");
        record_goal_blocks(&store, &parent, &parent_goal, 2).expect("parent blocks");
        append_anchor(&store, &parent, "event:anchor-update");
        let child = fork_from_parent(
            &store,
            &parent,
            "branch:child",
            "event:fork-update",
            "event:anchor-update",
        );

        let child_goal = live_goal("child objective");
        record_goal_blocks(&store, &child, &child_goal, 1).expect("child blocks");
        publish_branch(&store, &child);
        let blocks = lineage_blocks(&store, &child);
        let goal = blocks
            .get(pet_context::LIVE_KEY_GOAL)
            .expect("the child states the goal");
        assert_eq!(goal.value, "child objective");
        assert_eq!(
            goal.revision, 3,
            "the child's block bumps past the revision 2 block it inherited"
        );
        let constraints = blocks
            .get(pet_context::LIVE_KEY_CONSTRAINTS)
            .expect("the inherited acceptance still renders");
        assert!(
            !constraints.retired && constraints.value.contains("check:pass"),
            "the acceptance is still stated: {constraints:?}"
        );

        let mut ended = child_goal;
        ended.status = GoalStatus::Completed;
        retire_goal_blocks(&store, &child, &ended).expect("child retirement");
        retire_goal_blocks(&store, &child, &ended).expect("child retirement replay");
        publish_branch(&store, &child);
        let after = lineage_blocks(&store, &child);
        assert!(
            after.active().is_empty(),
            "the ended goal states nothing on the child: {:?}",
            after.active()
        );
        let retired_goal = after
            .get(pet_context::LIVE_KEY_GOAL)
            .expect("the child's retirement is newest");
        assert!(retired_goal.retired);
        assert_eq!(
            retired_goal.revision, 4,
            "one revision past the child's block"
        );
        let child_retire_records: Vec<_> = live_events(&store, &child)
            .into_iter()
            .filter(|block| {
                block.key == pet_context::LIVE_KEY_GOAL
                    && block.source_event_id.contains("-retire-")
            })
            .collect();
        assert_eq!(
            child_retire_records.len(),
            1,
            "the retirement replay wrote no second record"
        );

        let parent_blocks = lineage_blocks(&store, &parent);
        let parent_live = parent_blocks
            .get(pet_context::LIVE_KEY_GOAL)
            .expect("the parent keeps its goal");
        assert!(!parent_live.retired);
        assert_eq!(parent_live.value, "parent objective");
        assert_eq!(parent_live.revision, 2, "the parent's block is untouched");
        assert_eq!(parent_blocks.active().len(), 2);
    }

    /// A goal that ends on a child branch without first being updated still retires the block
    /// inherited from its parent, on the child's lineage only.
    #[test]
    fn a_forked_goal_clear_retires_the_inherited_block_without_touching_the_parent() {
        let store = live_store("fork-goal-direct-clear");
        let parent = live_target();
        let mut goal = live_goal("inherited objective");
        record_goal_blocks(&store, &parent, &goal, 2).expect("parent blocks");
        append_anchor(&store, &parent, "event:anchor-clear");
        let child = fork_from_parent(
            &store,
            &parent,
            "branch:child",
            "event:fork-clear",
            "event:anchor-clear",
        );
        assert_eq!(
            lineage_blocks(&store, &child)
                .get(pet_context::LIVE_KEY_GOAL)
                .map(|block| block.value.as_str()),
            Some("inherited objective"),
            "the child inherits the parent's goal before it ends"
        );

        goal.status = GoalStatus::Cancelled;
        retire_goal_blocks(&store, &child, &goal).expect("child retirement");
        retire_goal_blocks(&store, &child, &goal).expect("child retirement replay");
        publish_branch(&store, &child);
        let after = lineage_blocks(&store, &child);
        assert!(
            after.active().is_empty(),
            "the inherited blocks are withdrawn on the child: {:?}",
            after.active()
        );
        for key in [
            pet_context::LIVE_KEY_GOAL,
            pet_context::LIVE_KEY_CONSTRAINTS,
        ] {
            let block = after.get(key).expect("retirement record");
            assert!(block.retired, "{key} retired");
            assert_eq!(
                block.revision, 3,
                "{key}: one past the inherited revision 2"
            );
            assert_eq!(
                live_events(&store, &child)
                    .into_iter()
                    .filter(|entry| {
                        entry.key == key && entry.source_event_id.contains("-retire-")
                    })
                    .count(),
                1,
                "{key}: one retirement record"
            );
        }

        let parent_blocks = lineage_blocks(&store, &parent);
        assert_eq!(parent_blocks.active().len(), 2);
        assert!(parent_blocks
            .get(pet_context::LIVE_KEY_GOAL)
            .is_some_and(|block| !block.retired && block.revision == 2));
    }

    fn runner_command_fixture(
        label: &str,
        cwd: &str,
    ) -> (
        std::path::PathBuf,
        crate::Harness,
        crate::goals::GoalRecord,
        String,
    ) {
        let root = live_root(label);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let harness =
            crate::Harness::open(crate::HarnessConfig::new(&root, workspace)).expect("harness");
        let slow_py = root.join("runner_slow_check.py");
        let marker = root.join("runner-check.marker");
        std::fs::write(
            &slow_py,
            "import os, sys, time\n\
             with open(sys.argv[1], 'w') as f:\n\
             \x20   f.write(str(os.getpid()))\n\
             time.sleep(60)\n",
        )
        .expect("script");
        let command: Vec<String> = if cwd == "." {
            vec![
                "python".into(),
                "-B".into(),
                pet_kernel::paths::display_path(&slow_py),
                pet_kernel::paths::display_path(&marker),
            ]
        } else {
            vec!["python".into(), "-B".into(), "-c".into(), "exit 0".into()]
        };
        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "criteria": [{
                "id": "check:runner-slow",
                "statement": "runner command check",
                "required": true,
                "kind": "check",
                "evidence": {
                    "command": command,
                    "cwd": cwd,
                    "timeoutMs": 15000,
                    "maxOutputBytes": 4096,
                    "expectedExit": 0
                },
                "independence": "machine"
            }]
        }))
        .expect("acceptance");
        let goal_id = format!("goal:{label}");
        let goal = crate::goals::GoalRecord::create(
            &goal_id,
            "run goal command check",
            "workspace:unit",
            "config:goal-runner-test",
            acceptance,
            crate::goals::GoalBudget::default(),
            true,
        )
        .expect("goal");
        harness
            .goal_service()
            .save(goal.clone(), None, &format!("create:{label}"))
            .expect("save goal");
        let (rev, saved) = harness.goal_service().read(&goal_id).unwrap().unwrap();
        let target = harness.instance_identity().with_turn("turn:runner-judge");
        super::record_goal_blocks(harness.store(), &target, &saved, rev).expect("record blocks");
        assert!(!latest_blocks(harness.store(), &target).active().is_empty());
        (root, harness, saved, goal_id)
    }

    fn runner_review_request(
        goal: &crate::goals::GoalRecord,
        digest: &str,
        turn_id: &str,
        cancel: pet_kernel::CancelToken,
    ) -> super::super::review::ReviewRequest {
        super::super::review::ReviewRequest {
            criterion_revision: goal.revision,
            count_turn: false,
            verdict: EvaluatorVerdict::Pass,
            coverage_judged: false,
            parent_turn_id: turn_id.to_string(),
            workspace_digest: digest.to_string(),
            subject_digest: digest.to_string(),
            progress_materials: Vec::new(),
            progress_rubrics: Vec::new(),
            reviewed_materials: Vec::new(),
            cancel,
            registration: None,
            stopped: ReviewStop::Cancel,
            reviewer_unavailable: false,
            evaluator_id: "evaluator:runner-test".into(),
            evaluator_evidence_ref: "blob:runner-review".into(),
            reason: None,
        }
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_command_cancelled_mid_check_does_not_settle_runner_turn_as_blocked() {
        let (root, harness, goal, goal_id) = runner_command_fixture("runner-cancel-cmd", ".");
        let turn_id = "turn:runner-judge".to_string();
        let target = harness.instance_identity().with_turn(&turn_id);
        let workspace = harness.config().workspace.clone();
        let digest = harness
            .goal_service()
            .workspace_state(&workspace)
            .unwrap()
            .digest;
        let cancel = pet_kernel::CancelToken::new();
        let review = runner_review_request(&goal, &digest, &turn_id, cancel.clone());
        let marker = root.join("runner-check.marker");

        let stopper = tokio::spawn(async move {
            for _ in 0..500 {
                if let Ok(text) = std::fs::read_to_string(&marker) {
                    if text.trim().parse::<u32>().is_ok() {
                        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                        return;
                    }
                }
                tokio::time::sleep(std::time::Duration::from_millis(20)).await;
            }
            panic!("runner command never wrote marker");
        });

        let observation = TurnObservation {
            turn_id: turn_id.clone(),
            attempt: 1,
            workspace_digest: digest.clone(),
            content_digest: String::new(),
            action_digest: "sha256:action".into(),
            artifact_digest: digest.clone(),
            new_facts_digest: "sha256:facts".into(),
            work_requests: 0,
            active_ms: 1,
            waiting_user: false,
            blocked: false,
            model_done: true,
            evidence: vec![],
        };
        let judged = harness
            .goal_service()
            .judge_observation(
                &goal_id,
                observation,
                &workspace,
                &target,
                Some(&digest),
                None,
                Some(review),
            )
            .await;
        stopper.await.expect("stopper joins");

        // The runner's own dispatch at runner.rs:1419-1427.
        let settled = match judged {
            Ok(result) if result.status == crate::goals::GoalStatus::Active => Ok(result),
            Ok(result) => Ok(result),
            Err(reason) => harness.settle_unjudged_turn(&goal_id, &turn_id, &reason),
        }
        .expect("goal settles");
        assert_eq!(settled.status, crate::goals::GoalStatus::Cancelled);
        assert_eq!(settled.last_decision, super::GoalDecision::Cancelled);
        assert!(!settled.next_action.contains("no judgement settled it"));
        assert!(latest_blocks(harness.store(), &target).active().is_empty());

        drop(harness);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_non_cancel_command_error_still_settles_runner_turn_as_blocked() {
        let (root, harness, goal, goal_id) =
            runner_command_fixture("runner-noncancel-cmd", "missing-cwd-dir");
        let turn_id = "turn:runner-judge".to_string();
        let target = harness.instance_identity().with_turn(&turn_id);
        let workspace = harness.config().workspace.clone();
        let digest = harness
            .goal_service()
            .workspace_state(&workspace)
            .unwrap()
            .digest;
        let review =
            runner_review_request(&goal, &digest, &turn_id, pet_kernel::CancelToken::new());
        let observation = TurnObservation {
            turn_id: turn_id.clone(),
            attempt: 1,
            workspace_digest: digest.clone(),
            content_digest: String::new(),
            action_digest: "sha256:action".into(),
            artifact_digest: digest.clone(),
            new_facts_digest: "sha256:facts".into(),
            work_requests: 0,
            active_ms: 1,
            waiting_user: false,
            blocked: false,
            model_done: true,
            evidence: vec![],
        };

        let judged = harness
            .goal_service()
            .judge_observation(
                &goal_id,
                observation,
                &workspace,
                &target,
                Some(&digest),
                None,
                Some(review),
            )
            .await;
        assert!(
            judged.is_err(),
            "a non-cancel Err from check::run still propagates"
        );
        let settled = match judged {
            Ok(result) => Ok(result),
            Err(reason) => harness.settle_unjudged_turn(&goal_id, &turn_id, &reason),
        }
        .expect("settled");
        assert_eq!(settled.status, crate::goals::GoalStatus::Blocked);
        assert_eq!(settled.last_decision, super::GoalDecision::Blocked);
        assert!(settled.next_action.contains("no judgement settled it"));
        assert!(!latest_blocks(harness.store(), &target).active().is_empty());

        drop(harness);
        let _ = std::fs::remove_dir_all(&root);
    }
}
