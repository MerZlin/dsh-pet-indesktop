//! Read each generation's terminal once. The model-message rows overlap this ledger.
use super::model::{namespaced_child_id, run_leaf};
use pet_store::Store;
use serde_json::{json, Value};

struct Tokens {
    input: u64,
    cached: Option<u64>,
    output: u64,
    reasoning: Option<u64>,
}

impl Tokens {
    fn zero() -> Self {
        Self {
            input: 0,
            cached: Some(0),
            output: 0,
            reasoning: Some(0),
        }
    }

    fn add(&mut self, row: &Value) -> Option<()> {
        self.input = self.input.checked_add(row["inputTokens"].as_u64()?)?;
        self.output = self.output.checked_add(row["outputTokens"].as_u64()?)?;
        self.cached = self
            .cached
            .and_then(|n| n.checked_add(row["cachedInputTokens"].as_u64()?));
        self.reasoning = self
            .reasoning
            .and_then(|n| n.checked_add(row["reasoningTokens"].as_u64()?));
        Some(())
    }

    fn view(self) -> Value {
        json!({"inputTokens": self.input, "cachedInputTokens": self.cached,
               "outputTokens": self.output, "reasoningTokens": self.reasoning})
    }
}

fn measured(store: Option<&Store>, child: &Value, settled: bool) -> Result<Tokens, &'static str> {
    if !settled {
        return Err("not_settled");
    }
    let store = store.ok_or("store_unavailable")?;
    let task = child["taskId"].as_str().ok_or("missing_identity")?;
    let session = child["childSessionId"].as_str().ok_or("missing_identity")?;
    let generation = child.get("result").unwrap_or(child)["resultRevision"]
        .as_u64()
        .ok_or("missing_result")?;
    if generation == 0
        || store
            .task_generation(task)
            .map_err(|_| "store_unavailable")?
            != Some(generation)
    {
        return Err("generation_unavailable");
    }
    let runs = u32::try_from(generation).map_err(|_| "generation_unavailable")?;
    let branch = namespaced_child_id("branch", session, task);
    let mut total = Tokens::zero();
    for index in 0..runs {
        let turn = namespaced_child_id("turn", session, &run_leaf(task, index));
        let terminal = store
            .durable_turn_terminal(session, &branch, &turn)
            .map_err(|_| "store_unavailable")?
            .ok_or("missing_terminal")?;
        let usage = &terminal.payload["usage"];
        let requests = usage["requests"].as_array().ok_or("missing_usage")?;
        if usage["usageComplete"] != true || requests.is_empty() {
            return Err("incomplete_usage");
        }
        for request in requests {
            if !matches!(
                request["usageSource"].as_str(),
                Some("provider_reported" | "provider_stream_final")
            ) || !request["missing"].is_null()
            {
                return Err("incomplete_usage");
            }
            total.add(request).ok_or("incomplete_usage")?;
        }
    }
    Ok(total)
}

pub(super) fn attach(store: Option<&Store>, child: &mut Value) {
    let settled = child["phase"] == "settled";
    attach_usage(store, settled, child);
}

pub(super) fn attach_usage(store: Option<&Store>, settled: bool, child: &mut Value) {
    match measured(store, child, settled) {
        Ok(total) => child["usage"] = total.view(),
        Err(reason) => {
            child["usage"] = Value::Null;
            child["usageUnavailableReason"] = json!(reason);
        }
    }
}

pub(super) fn children_total(children: &[Value]) -> Option<Value> {
    let mut total = Tokens::zero();
    for child in children {
        total.add(&child["usage"])?;
    }
    Some(total.view())
}
