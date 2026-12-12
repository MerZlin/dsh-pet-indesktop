use pet_kernel::ports::ModelLimits;
use pet_kernel::time::now_rfc3339_millis;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BudgetConfig {
    /// Ceiling on the tokens one **turn** may spend, and the caller's own when set.
    ///
    /// `None` is not "no ceiling": it means the ceiling is the one the turn's own
    /// request budget implies — `max_model_requests` requests, each of which must fit
    /// the model's declared `contextWindow` (see [`BudgetConfig::token_ceiling`]).
    /// There is deliberately **no round limit**, and no default number here either:
    /// a fixed 200 000 had nothing to do with the model in use — a real three-document
    /// turn finished its work and was then stopped at 243 620 tokens on a model whose
    /// own window is a megabyte.
    ///
    /// This is a **cross-request spend gate, not a context window.** One request must
    /// fit in `contextWindow`; the turn may make many requests, each re-sending the
    /// conversation, so what it spends adds up to a multiple of any single window.
    /// Defaulting the gate to the window made those two dimensions one, and the spend
    /// gate then won every race against compaction — see
    /// [`BudgetConfig::token_ceiling`]. A caller who knows the task is bigger states
    /// [`BudgetConfig::max_tokens`] itself.
    pub max_tokens: Option<u64>,
    /// Ceiling on model requests in one turn.
    ///
    /// A token ceiling alone does not bound a turn. Every request re-sends the whole
    /// context, so a loop that keeps taking small steps can run for a long time while
    /// each single answer stays small: the end-to-end document run took 11 requests and
    /// 217 000 prompt tokens on a 22-paragraph template, and only the token ceiling —
    /// three times over the task's own budget — stopped it. The request ceiling is the
    /// part of the budget a caller can predict from the task: list, read, a handful of
    /// edits, read back, answer.
    ///
    /// 32 is derived from that shape: the run above was still exploring when it hit 11
    /// requests, a full edit sequence needs roughly one request per position plus a few
    /// to read, so 32 is about twice the observed exploration — room for real work,
    /// without being a licence to burn a turn. Reaching it is an explicit
    /// `budget_exhausted` carrying `budget_user_limit` — the reason-code set in
    /// `contracts/turn-lifecycle` is closed, and a ceiling the caller asked for is what
    /// that code means — with the two numbers in the detail. Never a silent stop, and
    /// never the last word when the submission's own verification passes on what is
    /// already on disk: `TurnSession::budget_terminal` decides that.
    pub max_model_requests: u64,
    /// Wall-clock ceiling excluding time spent waiting for a human approval.
    pub max_wall_clock_ms: u64,
}

/// The wall-clock number a turn gets when the caller stated one as "the default": the
/// ceiling for an **explicit** ask. It is not a total a turn is silently given.
pub const DEFAULT_MAX_WALL_CLOCK_MS: u64 = 30 * 60 * 1000;

impl Default for BudgetConfig {
    fn default() -> Self {
        BudgetConfig {
            max_tokens: None,
            max_model_requests: 32,
            max_wall_clock_ms: DEFAULT_MAX_WALL_CLOCK_MS,
        }
    }
}

impl BudgetConfig {
    /// The token ceiling this turn runs against.
    ///
    /// A caller's own number wins. Unstated, the ceiling is what this turn can spend
    /// at most given the gates it already has: [`BudgetConfig::max_model_requests`]
    /// requests, each of which has to fit the model's declared `contextWindow`. That
    /// product is a fact about the turn, not a number about this build.
    ///
    /// It used to be the window alone, and that made two independent dimensions into
    /// one. A turn pays for **every** request's prompt, so a gate equal to one window
    /// is spent after the first request or two while each request was comfortably
    /// inside it: a real run ended at 8 960 tokens against an 8 000-token window
    /// (`evidence/45/D1-REAL-2026-11-13.md` §3d/§3f), and because the compaction
    /// trigger sits just *under* the window, `context_compaction` could never fire —
    /// the spend gate always fired first, and the turn stopped before the model said
    /// anything. `contracts/context.md` §7.3 already says the token budget is one of
    /// the independent dimensions of `contracts/budget.md`, "not derived from the
    /// window and not a replacement for it"; this is that rule.
    ///
    /// A value **above** the window is honoured rather than clamped: a multi-request
    /// turn legitimately spends more than any single request may hold, so clamping
    /// would turn a spend gate back into a window.
    pub fn token_ceiling(&self, limits: ModelLimits) -> u64 {
        self.max_tokens.unwrap_or_else(|| {
            limits
                .context_window
                .saturating_mul(self.max_model_requests.max(1))
        })
    }

    /// The ceilings a round runs under once one top-up has been granted (D3).
    ///
    /// A top-up is the **round's** second chance, not a second budget: the two ceilings
    /// that bound *work* grow by exactly what was granted, and the token gate keeps the
    /// number the caller stated. That last part is deliberate — the gate a caller set is
    /// not this function's to rewrite, and a grant that silently widened it would make
    /// "the caller asked for N tokens" untrue. When the caller stated no token gate the
    /// ceiling is derived from the request count, so it follows the grant on its own
    /// (see [`BudgetConfig::token_ceiling`]).
    pub fn topped_up(&self, grant: &BudgetTopUpGrant) -> BudgetConfig {
        BudgetConfig {
            max_tokens: self.max_tokens,
            max_model_requests: self.max_model_requests.saturating_add(grant.requests),
            max_wall_clock_ms: self.max_wall_clock_ms.saturating_add(grant.wall_clock_ms),
        }
    }
}

// ---------------------------------------------------------------------------
// Budget top-up (D3)
// ---------------------------------------------------------------------------

/// The default size of a budget top-up: what the product offers when a round has spent
/// its request budget.
///
/// Eight requests and ten minutes — enough to finish what the spent round was already
/// doing (one wrap-up plus a few tool rounds), and a quarter of the round's own 32. A
/// top-up bigger than the budget it extends is not a top-up.
pub const BUDGET_TOP_UP_REQUESTS: u64 = 8;

/// The default wall-clock part of a top-up, ten minutes.
pub const BUDGET_TOP_UP_WALL_CLOCK_MS: u64 = 10 * 60 * 1000;

/// The largest request grant this build will accept in one top-up.
///
/// Bounded for the same reason the round's own ceiling is: a number a caller may put on
/// the wire is a number somebody can put 10 000 there. One top-up may not exceed the
/// round's own default ceiling.
pub const BUDGET_TOP_UP_MAX_REQUESTS: u64 = 32;

/// The largest wall-clock grant this build will accept in one top-up: one round's ceiling.
pub const BUDGET_TOP_UP_MAX_WALL_CLOCK_MS: u64 = 30 * 60 * 1000;

/// How many top-ups one round may be granted.
///
/// **One.** This constant is the difference between "a spent round gets a second chance"
/// and "the budget is advisory": a second grant would make the ceiling a matter of how
/// often the person clicks, which is what the budget exists to prevent. It is a constant
/// rather than a config key on purpose — a configurable number here would be a switch
/// nobody could justify keeping at any value above one.
pub const BUDGET_TOP_UP_LIMIT: usize = 1;

/// The only principal allowed to grant a top-up.
///
/// Not a formatting rule: a top-up raises a resource ceiling, and the one who may raise
/// it is the person paying for the round. A process asking for itself would be a budget
/// it can lift, i.e. no budget.
pub const BUDGET_TOP_UP_REQUESTED_BY: &str = "user";

/// One top-up ask: how much more a spent round is being offered.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BudgetTopUpAsk {
    pub requests: u64,
    pub wall_clock_ms: u64,
}

impl BudgetTopUpAsk {
    pub fn new(requests: u64, wall_clock_ms: u64) -> BudgetTopUpAsk {
        BudgetTopUpAsk {
            requests,
            wall_clock_ms,
        }
    }

    /// What the product offers by default.
    pub fn standard() -> BudgetTopUpAsk {
        BudgetTopUpAsk::new(BUDGET_TOP_UP_REQUESTS, BUDGET_TOP_UP_WALL_CLOCK_MS)
    }

    /// Reads `{requests, wallClockMs}` off the wire.
    ///
    /// Present-but-wrong is refused by name rather than coerced: a grant of 0 requests
    /// would be a top-up that tops nothing up, and a negative or fractional number is not
    /// a count. Absent fields are also refused — the ask has to state its size, or the
    /// record would be the only place the number came from.
    pub fn parse(value: &Value) -> Result<BudgetTopUpAsk, String> {
        let object = value
            .as_object()
            .ok_or_else(|| "`budgetTopUp` must be an object".to_string())?;
        let number = |name: &str| -> Result<u64, String> {
            match object.get(name) {
                Some(Value::Number(number)) => number
                    .as_u64()
                    .ok_or_else(|| format!("`budgetTopUp.{name}` must be a whole number")),
                Some(_) => Err(format!("`budgetTopUp.{name}` must be a number")),
                None => Err(format!("`budgetTopUp.{name}` is missing")),
            }
        };
        Ok(BudgetTopUpAsk {
            requests: number("requests")?,
            wall_clock_ms: number("wallClockMs")?,
        })
    }

    pub fn to_value(&self) -> Value {
        json!({
            "requests": self.requests,
            "wallClockMs": self.wall_clock_ms,
        })
    }
}

/// What the round's own durable record says about why it stopped.
#[derive(Clone, Copy, Debug)]
pub struct StoppedRound<'a> {
    pub turn_id: &'a str,
    /// The terminal state spelling the record uses (`budget_exhausted`, …).
    pub terminal_state: &'a str,
    pub reason_codes: &'a [String],
}

impl StoppedRound<'_> {
    /// Whether the budget is what stopped this round.
    ///
    /// The terminal state is the criterion, not the reason codes: `budget_exhausted` is
    /// the only state whose meaning is "a resource ran out", and a code set is what the
    /// detail reads. A round that failed for another reason has no budget to extend.
    pub fn is_budget_stop(&self) -> bool {
        self.terminal_state == "budget_exhausted"
    }

    /// The budget code the record names, when it names one.
    pub fn budget_code(&self) -> Option<&str> {
        self.reason_codes
            .iter()
            .map(String::as_str)
            .find(|code| code.starts_with("budget_"))
    }
}

/// One granted top-up, as the durable record holds it.
///
/// Every field is there to answer a question a person asks afterwards: which round was
/// spent (`stoppedTurnId`), which round it is being spent on now (`grantedTurnId`), what
/// chain it belongs to (`rootTurnId` — the round the person originally asked for), who
/// granted it and when, how much, and what the ceilings became.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BudgetTopUpGrant {
    pub root_turn_id: String,
    pub stopped_turn_id: String,
    pub granted_turn_id: String,
    pub requested_by: String,
    pub granted_at: String,
    pub requests: u64,
    pub wall_clock_ms: u64,
    pub max_model_requests_before: u64,
    pub max_model_requests_after: u64,
    pub max_wall_clock_ms_before: u64,
    pub max_wall_clock_ms_after: u64,
    /// Whether the token gate is derived from the request count (and therefore moved with
    /// this grant) or was stated by the caller (and therefore did not).
    pub token_ceiling_derived: bool,
}

impl BudgetTopUpGrant {
    pub fn to_value(&self) -> Value {
        serde_json::to_value(self).unwrap_or(Value::Null)
    }

    pub fn from_value(value: &Value) -> Result<BudgetTopUpGrant, String> {
        serde_json::from_value(value.clone())
            .map_err(|error| format!("a budget top-up record did not parse: {error}"))
    }
}

/// Why a top-up ask was refused.
///
/// Every variant is a sentence the caller can show the person who clicked: a refusal that
/// cannot say *why* is indistinguishable from the switch being broken.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum BudgetTopUpRefusal {
    /// The round it names did not stop on the budget.
    NotBudgetStopped {
        terminal_state: String,
    },
    /// The person asking is not the person who may raise a ceiling.
    NotRequestedByUser {
        requested_by: String,
    },
    /// This round already used its one top-up.
    AlreadyGranted {
        root_turn_id: String,
        granted_at: String,
        requests: u64,
    },
    /// A top-up that states no size is not a top-up.
    EmptyAsk,
    RequestsTooLarge {
        requests: u64,
        max: u64,
    },
    WallClockTooLarge {
        wall_clock_ms: u64,
        max: u64,
    },
    /// The round was stopped by a token gate the caller stated, so more requests cannot
    /// help: the number that fired is not this build's to raise.
    TokenGateIsTheCallers {
        ceiling: u64,
    },
}

impl BudgetTopUpRefusal {
    /// The machine-readable reason. Closed set; the product maps each to one sentence.
    pub fn code(&self) -> &'static str {
        match self {
            BudgetTopUpRefusal::NotBudgetStopped { .. } => "not_budget_stopped",
            BudgetTopUpRefusal::NotRequestedByUser { .. } => "not_requested_by_user",
            BudgetTopUpRefusal::AlreadyGranted { .. } => "already_granted",
            BudgetTopUpRefusal::EmptyAsk => "empty_ask",
            BudgetTopUpRefusal::RequestsTooLarge { .. } => "requests_too_large",
            BudgetTopUpRefusal::WallClockTooLarge { .. } => "wall_clock_too_large",
            BudgetTopUpRefusal::TokenGateIsTheCallers { .. } => "token_gate_is_the_callers",
        }
    }

    /// The explanation, with the numbers that decided it.
    pub fn detail(&self) -> String {
        match self {
            BudgetTopUpRefusal::NotBudgetStopped { terminal_state } => format!(
                "this round ended {terminal_state:?}, not `budget_exhausted`: there is no \
                 spent budget to extend, so a top-up would be a new round wearing the old \
                 one's name"
            ),
            BudgetTopUpRefusal::NotRequestedByUser { requested_by } => format!(
                "a top-up raises a resource ceiling, so only the person paying for the round \
                 may grant one; this ask came from {requested_by:?}"
            ),
            BudgetTopUpRefusal::AlreadyGranted {
                root_turn_id,
                granted_at,
                requests,
            } => format!(
                "this round ({root_turn_id}) already got its one top-up at {granted_at} \
                 (+{requests} requests); more than one turns the budget into a suggestion. \
                 Start a new round if the work needs more than that"
            ),
            BudgetTopUpRefusal::EmptyAsk => {
                "a top-up has to state how much more it grants".to_string()
            }
            BudgetTopUpRefusal::RequestsTooLarge { requests, max } => format!(
                "{requests} requests is more than one top-up may grant ({max}); a grant \
                 larger than the round's own ceiling is a new budget, not a top-up"
            ),
            BudgetTopUpRefusal::WallClockTooLarge { wall_clock_ms, max } => {
                format!("{wall_clock_ms} ms is more than one top-up may grant ({max} ms)")
            }
            BudgetTopUpRefusal::TokenGateIsTheCallers { ceiling } => format!(
                "this round stopped on a {ceiling}-token gate that the caller stated; more \
                 requests and minutes do not raise it, so this top-up would change nothing"
            ),
        }
    }
}

/// Decides one top-up ask against the round's record and the durable ledger.
///
/// Pure on purpose: the harness persists the [`BudgetTopUpGrant`] this returns, and the
/// loop runs the next round with [`BudgetConfig::topped_up`]. Keeping the decision here
/// means the rule "one per round, at most once, only over a spent budget" has one
/// implementation rather than one per caller.
///
/// `prior` is any earlier grant in this round's chain — a grant whose `rootTurnId` is the
/// same round. The caller looks it up durably; this function only judges it.
pub fn decide_budget_top_up(
    stopped: &StoppedRound<'_>,
    granted_turn_id: &str,
    requested_by: &str,
    ask: &BudgetTopUpAsk,
    prior: Option<&BudgetTopUpGrant>,
    budget: &BudgetConfig,
) -> Result<BudgetTopUpGrant, BudgetTopUpRefusal> {
    if requested_by != BUDGET_TOP_UP_REQUESTED_BY {
        return Err(BudgetTopUpRefusal::NotRequestedByUser {
            requested_by: requested_by.to_string(),
        });
    }
    if !stopped.is_budget_stop() {
        return Err(BudgetTopUpRefusal::NotBudgetStopped {
            terminal_state: stopped.terminal_state.to_string(),
        });
    }
    // The chain closes here: a round gets one top-up, whether the round that is asking is
    // the original one or the turn the previous grant paid for.
    if let Some(prior) = prior {
        return Err(BudgetTopUpRefusal::AlreadyGranted {
            root_turn_id: prior.root_turn_id.clone(),
            granted_at: prior.granted_at.clone(),
            requests: prior.requests,
        });
    }
    if ask.requests == 0 || ask.wall_clock_ms == 0 {
        return Err(BudgetTopUpRefusal::EmptyAsk);
    }
    if ask.requests > BUDGET_TOP_UP_MAX_REQUESTS {
        return Err(BudgetTopUpRefusal::RequestsTooLarge {
            requests: ask.requests,
            max: BUDGET_TOP_UP_MAX_REQUESTS,
        });
    }
    if ask.wall_clock_ms > BUDGET_TOP_UP_MAX_WALL_CLOCK_MS {
        return Err(BudgetTopUpRefusal::WallClockTooLarge {
            wall_clock_ms: ask.wall_clock_ms,
            max: BUDGET_TOP_UP_MAX_WALL_CLOCK_MS,
        });
    }
    // A token gate the caller stated is theirs: raising the request count would leave the
    // round stopping at the same token a few steps later, which is a promise this build
    // cannot keep.
    if stopped.budget_code() == Some("budget_tokens") {
        if let Some(ceiling) = budget.max_tokens {
            return Err(BudgetTopUpRefusal::TokenGateIsTheCallers { ceiling });
        }
    }
    Ok(BudgetTopUpGrant {
        root_turn_id: stopped.turn_id.to_string(),
        stopped_turn_id: stopped.turn_id.to_string(),
        granted_turn_id: granted_turn_id.to_string(),
        requested_by: requested_by.to_string(),
        granted_at: now_rfc3339_millis(),
        requests: ask.requests,
        wall_clock_ms: ask.wall_clock_ms,
        max_model_requests_before: budget.max_model_requests,
        max_model_requests_after: budget.max_model_requests.saturating_add(ask.requests),
        max_wall_clock_ms_before: budget.max_wall_clock_ms,
        max_wall_clock_ms_after: budget.max_wall_clock_ms.saturating_add(ask.wall_clock_ms),
        token_ceiling_derived: budget.max_tokens.is_none(),
    })
}

#[cfg(test)]
mod budget_top_up_tests {
    use super::*;
    use crate::{base_system_prompt, BASE_PROMPT_VERSION};

    const SMALL_WINDOW: ModelLimits = ModelLimits {
        context_window: 1_000,
        max_output_tokens: 100,
    };

    fn stopped(codes: &[&str]) -> Vec<String> {
        codes.iter().map(|code| code.to_string()).collect()
    }

    fn round<'a>(turn_id: &'a str, state: &'a str, codes: &'a [String]) -> StoppedRound<'a> {
        StoppedRound {
            turn_id,
            terminal_state: state,
            reason_codes: codes,
        }
    }

    /// The base prompt names the wrapper the tools emit, in the module's own words.
    ///
    /// A marker the model has never been told about is decoration; a prompt explaining a
    /// marker nobody emits is worse. Both halves live in
    /// `pet_kernel::external_content`, and this pins that the prompt really carries them.
    #[test]
    fn the_base_prompt_explains_the_external_content_wrapper() {
        let prompt = base_system_prompt();
        let element = pet_kernel::external_content::ELEMENT;
        assert!(
            prompt.contains(&format!("<{element}")),
            "the prompt has to name the wrapper the tools emit: {prompt}"
        );
        assert!(
            prompt.contains("material"),
            "and say what the wrapper means for the model's behaviour"
        );
    }

    /// The base prompt, byte for byte, against the file that is the reference copy.
    ///
    /// A version string alone does not pin a prompt: `BASE_PROMPT_VERSION` can stay
    /// `pet-base-prompt-v3` while the sentences under it are rewritten, and then every record
    /// that names the version describes rules that were not in force. The golden file is the
    /// other half of the version — the bytes themselves.
    ///
    /// **Changing the prompt means changing the golden file in the same commit, and bumping
    /// [`BASE_PROMPT_VERSION`].** The failure below is the mechanism, not an obstacle: a
    /// prompt edit that leaves the version alone is exactly the record-corruption this check
    /// exists to catch, and an edit that updates both is one commit that says what it did.
    ///
    /// `include_str!` rather than a runtime read: the comparison is then made against the
    /// bytes the test binary was built with, so a check that passed cannot have read a
    /// different file than the one in the tree.
    #[test]
    fn the_base_prompt_matches_its_golden_file_byte_for_byte() {
        let golden = include_str!("../tests/fixtures/base_system_prompt.golden.txt");
        let prompt = base_system_prompt();
        if prompt != golden {
            let at = prompt
                .char_indices()
                .zip(golden.chars())
                .find(|((_, left), right)| left != right)
                .map(|((index, _), _)| index)
                .unwrap_or_else(|| prompt.len().min(golden.len()));
            panic!(
                "the base prompt no longer matches tests/fixtures/base_system_prompt.golden.txt \
                 at byte {at}: prompt {} bytes, golden {} bytes. Changing the prompt means \
                 updating the golden file and bumping BASE_PROMPT_VERSION ({BASE_PROMPT_VERSION}) \
                 in the same commit.",
                prompt.len(),
                golden.len()
            );
        }
        assert!(
            golden.contains(BASE_PROMPT_VERSION),
            "the golden file has to carry the version it was taken at, or a reader cannot tell \
             which rules it pinned"
        );
    }

    /// The grant moves exactly the two ceilings it names, and a **derived** token gate
    /// follows the request count on its own — that is the whole point of extending a
    /// round instead of opening a new one.
    #[test]
    fn a_top_up_raises_the_two_ceilings_it_names_and_a_derived_token_gate_follows() {
        let budget = BudgetConfig::default();
        assert!(budget.max_tokens.is_none(), "the default gate is derived");
        let codes = stopped(&["budget_user_limit"]);
        let grant = decide_budget_top_up(
            &round("turn:t1", "budget_exhausted", &codes),
            "turn:t2",
            BUDGET_TOP_UP_REQUESTED_BY,
            &BudgetTopUpAsk::standard(),
            None,
            &budget,
        )
        .expect("a spent round may be topped up once");
        assert_eq!(grant.root_turn_id, "turn:t1");
        assert_eq!(grant.granted_turn_id, "turn:t2");
        assert_eq!(grant.max_model_requests_before, 32);
        assert_eq!(grant.max_model_requests_after, 40);
        assert_eq!(grant.max_wall_clock_ms_before, 30 * 60 * 1000);
        assert_eq!(grant.max_wall_clock_ms_after, 40 * 60 * 1000);
        assert!(grant.token_ceiling_derived);
        let raised = budget.topped_up(&grant);
        assert_eq!(raised.max_model_requests, 40);
        assert_eq!(raised.max_wall_clock_ms, 40 * 60 * 1000);
        assert_eq!(raised.max_tokens, None);
        assert_eq!(budget.token_ceiling(SMALL_WINDOW), 32_000);
        assert_eq!(raised.token_ceiling(SMALL_WINDOW), 40_000);
    }

    /// A token gate the caller stated is theirs. The grant does not rewrite it, and a
    /// round stopped *by* that gate is refused instead of being handed a top-up that
    /// cannot work.
    #[test]
    fn an_explicit_token_gate_is_neither_rewritten_nor_promised_away() {
        let budget = BudgetConfig {
            max_tokens: Some(5_000),
            ..BudgetConfig::default()
        };
        let codes = stopped(&["budget_user_limit"]);
        let grant = decide_budget_top_up(
            &round("turn:t1", "budget_exhausted", &codes),
            "turn:t2",
            BUDGET_TOP_UP_REQUESTED_BY,
            &BudgetTopUpAsk::standard(),
            None,
            &budget,
        )
        .expect("a request-count stop is what a request top-up extends");
        assert!(!grant.token_ceiling_derived);
        assert_eq!(budget.topped_up(&grant).max_tokens, Some(5_000));

        let tokens = stopped(&["budget_tokens"]);
        let refusal = decide_budget_top_up(
            &round("turn:t1", "budget_exhausted", &tokens),
            "turn:t2",
            BUDGET_TOP_UP_REQUESTED_BY,
            &BudgetTopUpAsk::standard(),
            None,
            &budget,
        )
        .expect_err("a stated token gate cannot be lifted by more requests");
        assert_eq!(refusal.code(), "token_gate_is_the_callers");
        assert!(refusal.detail().contains("5000"), "{}", refusal.detail());
    }

    /// One per round, and the second refusal says when the first was granted.
    #[test]
    fn a_round_gets_one_top_up_and_the_second_ask_is_refused_with_the_first_named() {
        let budget = BudgetConfig::default();
        let codes = stopped(&["budget_user_limit"]);
        let first = decide_budget_top_up(
            &round("turn:t1", "budget_exhausted", &codes),
            "turn:t2",
            BUDGET_TOP_UP_REQUESTED_BY,
            &BudgetTopUpAsk::standard(),
            None,
            &budget,
        )
        .expect("first ask");
        // The next round of the same chain: asking again, with the first grant as prior.
        let second = decide_budget_top_up(
            &round("turn:t2", "budget_exhausted", &codes),
            "turn:t3",
            BUDGET_TOP_UP_REQUESTED_BY,
            &BudgetTopUpAsk::standard(),
            Some(&first),
            &budget.topped_up(&first),
        )
        .expect_err("the round's one top-up is spent");
        assert_eq!(second.code(), "already_granted");
        assert_eq!(
            BUDGET_TOP_UP_LIMIT, 1,
            "the ledger rule and this bound are the same fact"
        );
        let detail = second.detail();
        assert!(detail.contains("turn:t1"), "{detail}");
        assert!(detail.contains("+8"), "{detail}");
        assert!(detail.contains("Start a new round"), "{detail}");
    }

    #[test]
    fn an_ask_has_to_state_its_size_and_stay_within_one_top_up() {
        let budget = BudgetConfig::default();
        let codes = stopped(&["budget_user_limit"]);
        let decide = |ask: BudgetTopUpAsk| {
            decide_budget_top_up(
                &round("turn:t1", "budget_exhausted", &codes),
                "turn:t2",
                BUDGET_TOP_UP_REQUESTED_BY,
                &ask,
                None,
                &budget,
            )
        };
        assert_eq!(
            decide(BudgetTopUpAsk::new(0, 1_000)).unwrap_err().code(),
            "empty_ask"
        );
        assert_eq!(
            decide(BudgetTopUpAsk::new(1, 0)).unwrap_err().code(),
            "empty_ask"
        );
        assert_eq!(
            decide(BudgetTopUpAsk::new(BUDGET_TOP_UP_MAX_REQUESTS + 1, 1_000))
                .unwrap_err()
                .code(),
            "requests_too_large"
        );
        assert_eq!(
            decide(BudgetTopUpAsk::new(1, BUDGET_TOP_UP_MAX_WALL_CLOCK_MS + 1))
                .unwrap_err()
                .code(),
            "wall_clock_too_large"
        );
        assert!(decide(BudgetTopUpAsk::new(
            BUDGET_TOP_UP_MAX_REQUESTS,
            BUDGET_TOP_UP_MAX_WALL_CLOCK_MS
        ))
        .is_ok());
    }

    #[test]
    fn only_a_spent_budget_and_only_the_person_paying_may_be_topped_up() {
        let budget = BudgetConfig::default();
        let codes = stopped(&["budget_user_limit"]);
        let completed = decide_budget_top_up(
            &round("turn:t1", "completed", &codes),
            "turn:t2",
            BUDGET_TOP_UP_REQUESTED_BY,
            &BudgetTopUpAsk::standard(),
            None,
            &budget,
        )
        .expect_err("a finished round has no budget to extend");
        assert_eq!(completed.code(), "not_budget_stopped");
        assert!(completed.detail().contains("completed"));

        let by_process = decide_budget_top_up(
            &round("turn:t1", "budget_exhausted", &codes),
            "turn:t2",
            "harness",
            &BudgetTopUpAsk::standard(),
            None,
            &budget,
        )
        .expect_err("a process may not raise its own ceiling");
        assert_eq!(by_process.code(), "not_requested_by_user");
    }

    /// The record survives being written down: the durable row is the same object the
    /// decision produced, field for field.
    #[test]
    fn the_grant_round_trips_through_the_durable_shape() {
        let budget = BudgetConfig::default();
        let codes = stopped(&["budget_user_limit"]);
        let grant = decide_budget_top_up(
            &round("turn:t1", "budget_exhausted", &codes),
            "turn:t2",
            BUDGET_TOP_UP_REQUESTED_BY,
            &BudgetTopUpAsk::standard(),
            None,
            &budget,
        )
        .expect("grant");
        let value = grant.to_value();
        assert_eq!(value["rootTurnId"], "turn:t1");
        assert_eq!(value["stoppedTurnId"], "turn:t1");
        assert_eq!(value["grantedTurnId"], "turn:t2");
        assert_eq!(value["requestedBy"], "user");
        assert_eq!(value["requests"], 8);
        assert_eq!(value["maxModelRequestsAfter"], 40);
        assert_eq!(value["tokenCeilingDerived"], true);
        assert_eq!(BudgetTopUpGrant::from_value(&value).expect("parses"), grant);
    }

    /// The wire shape of the ask: named fields, and a wrong one refused by name.
    #[test]
    fn the_ask_is_read_by_name_and_wrong_shapes_are_refused() {
        let ask = BudgetTopUpAsk::parse(&json!({"requests": 4, "wallClockMs": 60_000}))
            .expect("a complete ask");
        assert_eq!(ask, BudgetTopUpAsk::new(4, 60_000));
        assert_eq!(ask.to_value()["wallClockMs"], 60_000);
        for bad in [
            json!(null),
            json!({}),
            json!({"requests": 4}),
            json!({"requests": -1, "wallClockMs": 60_000}),
            json!({"requests": "4", "wallClockMs": 60_000}),
        ] {
            assert!(
                BudgetTopUpAsk::parse(&bad).is_err(),
                "{bad} must be refused, not guessed at"
            );
        }
    }
}
