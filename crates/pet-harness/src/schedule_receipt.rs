use pet_kernel::{time, Identity};
use pet_rpc::{RpcCode, RpcFault};
use pet_store::{
    schedule_receipt::{Origin, Receipt},
    Store,
};
use serde::Deserialize;
use serde_json::{json, Value};

pub(crate) fn bind(
    store: &Store,
    identity: &Identity,
    workspace: &str,
    deadline: &str,
    arguments: &Value,
) -> Option<String> {
    let latest = time::parse_rfc3339_millis(deadline)? + 30 * 24 * 60 * 60 * 1000;
    let token = random_proof()?;
    let origin = Origin {
        profile_id: identity.profile_id.clone(),
        backend_id: identity.backend_id.clone(),
        workspace_id: workspace.into(),
        session_id: identity.session_id.clone(),
        branch_id: identity.branch_id.clone(),
        turn_id: identity.turn_id.clone()?,
        operation_id: identity.operation_id.clone()?,
    };
    let text = if arguments["action"] == "remember" {
        arguments["text"].as_str()
    } else {
        None
    };
    store
        .bind_schedule_receipt_with_lifecycle(
            token.clone(),
            origin,
            time::format_rfc3339_millis(latest),
            text.map(str::to_owned),
            arguments.get("when").is_some(),
        )
        .ok()
        .filter(|stored| *stored)
        .map(|_| token)
}

fn random_proof() -> Option<String> {
    let mut bytes = [0u8; 32];
    getrandom::getrandom(&mut bytes).ok()?;
    Some(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

pub(crate) fn record_cancel(
    store: &Store,
    identity: &Identity,
    workspace: &str,
    task: &str,
) -> Option<String> {
    let proof = random_proof()?;
    store
        .record_schedule_cancel_dispatch(
            identity.clone(),
            workspace.into(),
            task.into(),
            proof.clone(),
        )
        .ok()
        .filter(|stored| *stored)
        .map(|_| proof)
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Publication {
    receipt_token: String,
    receipt: Receipt,
}

pub(crate) fn publish(store: &Store, value: &Value) -> Result<Value, RpcFault> {
    let invalid = || {
        RpcFault::new(
            RpcCode::InvalidParams,
            "invalid schedule receipt publication",
        )
    };
    if serde_json::to_vec(value).map_err(|_| invalid())?.len() > 4096 {
        return Err(invalid());
    }
    let publication: Publication = serde_json::from_value(value.clone()).map_err(|_| invalid())?;
    let outcome = store
        .publish_schedule_receipt(publication.receipt_token, publication.receipt)
        .map_err(|_| RpcFault::new(RpcCode::InternalError, "schedule receipt store unavailable"))?;
    Ok(json!({"kind": "scheduleReceipt", "outcome": outcome}))
}
