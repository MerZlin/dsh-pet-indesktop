//! W8-NET: `HG-NET-PRIVATE` asks about the **address**, not about the letters in the URL.
//!
//! Measured on a real unattended turn (`evidence/45/H0-D-REAL-MM-RESEARCH` §7 P1): a
//! `web.fetch` of `https://www.rfc-editor.org/rfc/rfc9110.txt` was denied with
//! `HG-NET-PRIVATE`, because the guard looked for the needle `10.` in the whole URL string
//! and the document's *name* contains `9110.`. Every public address whose URL happens to
//! contain `10.`, `192.168.` or `172.16.` was unfetchable in a turn nobody was watching.
//!
//! The rule the contract states (`contracts/permission.md` §2) is that the guard asks when
//! the target **resolves to** loopback / private / link-local / metadata space. So the tests
//! below are pairs: a public URL whose *text* carries a private-looking run must stay
//! public, and the addresses that really are private must keep asking. Deleting the guard
//! to make the first half green is exactly the failure the second half exists to catch.

use serde_json::json;

use pet_kernel::event::{Decision, DecisionReason, EffectClass, RiskLevel, RuleSource, ToolTarget};
use pet_kernel::ports::{
    ApprovalRequirement, PermissionMode, PermissionRequest, PreparedCall, TargetObservation,
    ToolDescriptor,
};
use pet_kernel::{Identity, TargetKind, VersionState};

use crate::{evaluate, EndpointGrant, EvaluationInputs, PolicyConfig, ENDPOINT_PURPOSE_WEB_SEARCH};

fn network_descriptor(name: &str) -> ToolDescriptor {
    ToolDescriptor {
        name: name.to_string(),
        implementation_version: "1".to_string(),
        effect_class: EffectClass::Network,
        risk_level: RiskLevel::Low,
        read_only: true,
        concurrent_safe: true,
        timeout_ms: 30_000,
        max_output_bytes: 65_536,
        approval_requirement: ApprovalRequirement::None,
        description: "test network tool".to_string(),
        parameters: json!({"type": "object"}),
    }
}

fn network_prepared(url: &str) -> PreparedCall {
    PreparedCall {
        operation_id: "operation:op1".to_string(),
        tool_name: "web.fetch".to_string(),
        tool_implementation_version: "1".to_string(),
        arguments: json!({"url": url}),
        arguments_digest: pet_kernel::canonical::payload_digest(&json!({"url": url}))
            .expect("digest"),
        target: ToolTarget {
            target_kind: TargetKind::Remote,
            normalized_target: Some(url.to_string()),
            version_state: Some(VersionState::Unknown),
            target_version: None,
        },
        observation: Some(TargetObservation {
            normalized: url.to_string(),
            target_kind: TargetKind::Remote,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(url.to_string()),
        }),
        exec: None,
        question: None,
    }
}

fn request(
    descriptor: ToolDescriptor,
    prepared: PreparedCall,
    mode: PermissionMode,
    interactive: bool,
    ui_available: bool,
) -> PermissionRequest {
    PermissionRequest {
        identity: Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:br",
        ),
        request_id: "request:r1".to_string(),
        descriptor,
        prepared,
        permission_revision: 1,
        interactive,
        ui_available,
        mode,
    }
}

fn config() -> PolicyConfig {
    PolicyConfig::for_workspace("C:/work", 1)
}

fn rules(outcome: &pet_kernel::PermissionOutcome) -> Vec<String> {
    outcome.hard_guard.rule_ids.clone()
}

/// The decision for one network target, in an interactive turn where an ask would be a
/// real question to a person (so a wrong "ask" cannot hide behind the unattended deny).
fn decide(url: &str, config: &PolicyConfig) -> pet_kernel::PermissionOutcome {
    evaluate(&EvaluationInputs {
        request: &request(
            network_descriptor("web.fetch"),
            network_prepared(url),
            PermissionMode::Interactive,
            true,
            true,
        ),
        config,
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    })
}

/// The shape a real unattended turn runs as: `--approval allow` is `yolo`, the operator has
/// answered every *convenience* ask in advance, and a hard-guard ask has nobody to answer
/// it. This is the configuration the measured defect happened in.
fn decide_unattended(url: &str, config: &PolicyConfig) -> pet_kernel::PermissionOutcome {
    evaluate(&EvaluationInputs {
        request: &request(
            network_descriptor("web.fetch"),
            network_prepared(url),
            PermissionMode::Yolo,
            false,
            false,
        ),
        config,
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    })
}

// ---------------------------------------------------------------------------
// 1 · the defect: text that looks like a private address is not one
// ---------------------------------------------------------------------------

#[test]
fn a_public_url_is_not_private_because_of_the_letters_in_it() {
    // The exact address the real turn was refused on. `9110.` contains `10.`.
    let rfc = "https://www.rfc-editor.org/rfc/rfc9110.txt";
    let outcome = decide(rfc, &config());
    assert!(
        !rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
        "{rfc} is a public address; the guard must judge the host, not the path: {:?}",
        rules(&outcome)
    );
    // The real shape: an unattended turn reading a public page. Before the fix this was
    // `deny / NoninteractiveDefaultDeny / HG-NET-PRIVATE`.
    let unattended = decide_unattended(rfc, &config());
    assert_eq!(
        unattended.decision,
        Decision::Allow,
        "an unattended turn may not read a public page: {unattended:?}"
    );

    for url in [
        // A version number in the path.
        "https://example.org/v1.0/changelog",
        // A document whose name starts like a private range.
        "https://example.org/docs/10.pdf",
        // The same digits inside a query string.
        "https://example.org/search?q=rfc9110.txt",
        // A private-looking run inside a *hostname that is not an address*.
        "https://10.example.org/notes",
        "https://192.168.example.org/notes",
        "https://172.16.example.org/notes",
        // 172.16/12 ends at 172.31; 172.32 and 172.15 are ordinary public addresses.
        "https://172.32.0.1/",
        "https://172.15.255.255/",
        "https://11.0.0.1/",
        "https://192.169.1.1/",
        "https://8.8.8.8/",
    ] {
        let outcome = decide(url, &config());
        assert!(
            !rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
            "{url} is not on a private network: {:?}",
            rules(&outcome)
        );
    }
}

// ---------------------------------------------------------------------------
// 2 · the protection the fix must not delete
// ---------------------------------------------------------------------------

#[test]
fn every_private_address_family_still_asks() {
    for url in [
        // 127/8 — the whole block, not just 127.0.0.1.
        "http://127.0.0.1:8080/admin",
        "http://127.1.2.3/",
        "http://127.255.255.254/",
        // IPv6 loopback, in brackets because that is how a URL carries it.
        "http://[::1]:8080/",
        // The IPv4-mapped form of the same address.
        "http://[::ffff:127.0.0.1]/",
        // 10/8, 192.168/16, 172.16/12 (both ends of the /12).
        "http://10.0.0.5/",
        "http://10.255.255.255/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://172.31.255.255/",
        // 169.254/16 is where a cloud metadata endpoint lives.
        "http://169.254.169.254/latest/meta-data/",
        // The local names, and a name inside a local zone.
        "http://localhost:9000/",
        "http://api.localhost/",
        "http://printer.local/",
        "http://service.internal/",
        // IPv6 unique-local and link-local.
        "http://[fd00::1]/",
        "http://[fe80::1]/",
    ] {
        let outcome = decide(url, &config());
        assert_eq!(
            outcome.decision,
            Decision::Ask,
            "{url} is this machine or its local network and still needs an answer: {outcome:?}"
        );
        assert!(
            rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
            "{url} must name the private-network guard: {:?}",
            rules(&outcome)
        );
    }
}

#[test]
fn the_unattended_turn_still_denies_a_private_target() {
    // The same call with nobody to answer: the ask becomes a deny (permission.md §7).
    let outcome = evaluate(&EvaluationInputs {
        request: &request(
            network_descriptor("web.fetch"),
            network_prepared("http://127.0.0.1:8080/admin"),
            PermissionMode::NonInteractive,
            false,
            false,
        ),
        config: &config(),
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    });
    assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
    assert_eq!(
        outcome.decision_reason,
        DecisionReason::NoninteractiveDefaultDeny
    );
    assert!(
        rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
        "{:?}",
        rules(&outcome)
    );

    // `--approval allow` is `yolo`: it waives convenience asks, never a hard guard. This is
    // the shape the measured turn ran in, and it must stay a refusal.
    let yolo = decide_unattended("http://127.0.0.1:8080/admin", &config());
    assert_eq!(yolo.decision, Decision::Deny, "{yolo:?}");
    assert!(
        rules(&yolo).contains(&"HG-NET-PRIVATE".to_string()),
        "yolo must not waive the private-network ask: {:?}",
        rules(&yolo)
    );
}

#[test]
fn one_private_address_among_several_sources_still_asks() {
    // `web.fetch` accepts up to four addresses in one call and normalizes them into one
    // target string, so the judgement has to look at every address it carries.
    let mixed = "https://www.rfc-editor.org/rfc/rfc9110.txt http://127.0.0.1:8080/";
    let outcome = decide(mixed, &config());
    assert_eq!(outcome.decision, Decision::Ask, "{outcome:?}");
    assert!(
        rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
        "one private source is enough to ask: {:?}",
        rules(&outcome)
    );

    let both_public =
        "https://www.rfc-editor.org/rfc/rfc9110.txt https://www.rfc-editor.org/rfc/rfc9112.txt";
    let outcome = decide(both_public, &config());
    assert!(
        !rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
        "two public sources must not ask: {:?}",
        rules(&outcome)
    );
}

#[test]
fn a_target_that_is_not_an_address_is_not_called_private() {
    // `web.fetch` refuses a malformed address in `prepare`; the guard must not invent a
    // verdict from text it could not parse, and must not read a relative path as a network.
    let outcome = decide("not-a-url", &config());
    assert!(
        !rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
        "an unparseable target is refused by the tool, not by the network guard: {:?}",
        rules(&outcome)
    );
}
// ---------------------------------------------------------------------------
// 3 · the declared endpoint grant (Astra F §1: the relaxation this batch owes)
// ---------------------------------------------------------------------------

/// A self-hosted search endpoint the user saved, as the harness derives it from the host
/// declaration: scheme + host + port + base path + what it is for + the revision it was
/// made at.
fn searxng_grant() -> EndpointGrant {
    EndpointGrant::parse(
        "http://127.0.0.1:8888/search",
        ENDPOINT_PURPOSE_WEB_SEARCH,
        1,
    )
    .expect("a loopback endpoint is a valid declaration")
}

fn decide_with_grants(
    tool: &str,
    url: &str,
    grants: Vec<EndpointGrant>,
    revision: u64,
) -> pet_kernel::PermissionOutcome {
    let mut policy = PolicyConfig::for_workspace("C:/work", revision);
    policy.endpoint_grants = grants;
    evaluate(&EvaluationInputs {
        request: &request(
            network_descriptor(tool),
            network_prepared(url),
            PermissionMode::Interactive,
            true,
            true,
        ),
        config: &policy,
        grants: &[],
        approval: None,
        session_revocation_epoch: 0,
    })
}

#[test]
fn a_declared_search_endpoint_may_be_used_without_asking_every_time() {
    // The whole point of the relaxation: a backend the user configured is usable in a turn
    // nobody is watching. `web.search` sends the query to the endpoint it is bound to.
    let target = "http://127.0.0.1:8888/search?q=cancellation";
    let outcome = decide_with_grants("web.search", target, vec![searxng_grant()], 1);
    assert_ne!(
        outcome.decision,
        Decision::Ask,
        "a saved endpoint must not ask on every call: {outcome:?}"
    );
    assert_eq!(
        outcome.decision,
        Decision::Allow,
        "the configured policy answers this: {outcome:?}"
    );

    // The record still names the guard that asked and the source that answered, so the
    // allowance is auditable rather than invisible (permission.md P10).
    assert!(
        rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
        "the guard that asked is still named: {:?}",
        rules(&outcome)
    );
    assert_eq!(outcome.decision_reason, DecisionReason::ConfigAllow);
    assert_eq!(outcome.rule_source, RuleSource::PolicyConfig);
}

#[test]
fn the_grant_is_bound_to_its_scheme_host_port_path_purpose_and_revision() {
    // Every one of these is the same endpoint with **one** fact changed. None may inherit
    // the grant: a grant that survives a port change authorizes something nobody approved.
    let cases: [(&str, &str, &str, Vec<EndpointGrant>, u64); 8] = [
        // A different port on the same host.
        (
            "web.search",
            "http://127.0.0.1:9999/search?q=x",
            "another port",
            vec![searxng_grant()],
            1,
        ),
        // A different host.
        (
            "web.search",
            "http://192.168.1.9:8888/search?q=x",
            "another host",
            vec![searxng_grant()],
            1,
        ),
        // A different scheme.
        (
            "web.search",
            "https://127.0.0.1:8888/search?q=x",
            "another scheme",
            vec![searxng_grant()],
            1,
        ),
        // Outside the granted base path.
        (
            "web.search",
            "http://127.0.0.1:8888/admin?q=x",
            "another path",
            vec![searxng_grant()],
            1,
        ),
        // The same endpoint, used as a page reader instead of the search backend.
        (
            "web.fetch",
            "http://127.0.0.1:8888/search?q=x",
            "another purpose",
            vec![searxng_grant()],
            1,
        ),
        // A grant made at another policy revision is not a standing authorization (P19).
        (
            "web.search",
            "http://127.0.0.1:8888/search?q=x",
            "another revision",
            vec![searxng_grant()],
            2,
        ),
        // No grant at all: the ask is what an undeclared endpoint gets.
        (
            "web.search",
            "http://127.0.0.1:8888/search?q=x",
            "no grant",
            Vec::new(),
            1,
        ),
        // A grant for a public address is no grant at all for a private one.
        (
            "web.search",
            "http://10.1.2.3/search?q=x",
            "a different address",
            vec![searxng_grant()],
            1,
        ),
    ];
    for (tool, url, what, grants, revision) in cases {
        let outcome = decide_with_grants(tool, url, grants, revision);
        assert_eq!(
            outcome.decision,
            Decision::Ask,
            "{what} must not inherit the grant ({url}): {outcome:?}"
        );
        assert!(
            rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
            "{what}: {:?}",
            rules(&outcome)
        );
    }
}

#[test]
fn a_grant_covers_every_source_in_a_multi_address_call() {
    // `web.fetch` on two granted endpoints of the same service is one call.
    let grant = EndpointGrant::parse(
        "http://127.0.0.1:8888/search",
        ENDPOINT_PURPOSE_WEB_SEARCH,
        1,
    )
    .expect("grant");
    let one_inside = "http://127.0.0.1:8888/search?q=a http://127.0.0.1:9999/search?q=b";
    let outcome = decide_with_grants("web.search", one_inside, vec![grant.clone()], 1);
    assert_eq!(
        outcome.decision,
        Decision::Ask,
        "one address outside the grant is enough to ask: {outcome:?}"
    );

    let both_inside = "http://127.0.0.1:8888/search?q=a http://127.0.0.1:8888/search?q=b";
    let outcome = decide_with_grants("web.search", both_inside, vec![grant], 1);
    assert_eq!(outcome.decision, Decision::Allow, "{outcome:?}");
}

#[test]
fn a_grant_never_relaxes_a_public_target() {
    // The guard is about private space; a public address needs no grant and gains nothing.
    let grant = searxng_grant();
    let outcome = decide_with_grants(
        "web.search",
        "https://www.rfc-editor.org/rfc/rfc9110.txt",
        vec![grant],
        1,
    );
    assert!(
        !rules(&outcome).contains(&"HG-NET-PRIVATE".to_string()),
        "{:?}",
        rules(&outcome)
    );
}

#[test]
fn a_grant_survives_a_serialization_round_trip() {
    // The grant is a configuration fact: it is written by a client and read back by the
    // process that evaluates the call, so its shape has to be stable on the wire.
    let mut policy = PolicyConfig::for_workspace("C:/work", 1);
    policy.endpoint_grants = vec![searxng_grant()];
    let text = serde_json::to_string(&policy).expect("serialize");
    let read: PolicyConfig = serde_json::from_str(&text).expect("deserialize");
    assert_eq!(read.endpoint_grants, policy.endpoint_grants, "{text}");

    // A configuration written before this field existed still loads: no grant, no panic.
    let older = serde_json::to_string(&PolicyConfig::for_workspace("C:/work", 1)).expect("text");
    let mut value: serde_json::Value = serde_json::from_str(&older).expect("json");
    value
        .as_object_mut()
        .expect("object")
        .remove("endpointGrants");
    let read: PolicyConfig = serde_json::from_value(value).expect("an older config still loads");
    assert!(read.endpoint_grants.is_empty());
}
