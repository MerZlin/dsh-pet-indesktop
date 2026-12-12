//! The Windows endpoint's DACL and its creation rules, checked against the real
//! security descriptor the endpoint is created with.
//!
//! `pipe_endpoint_is_narrowed_to_system_and_the_user` is the executable form of
//! rule E2: read the descriptor back, enumerate its ACEs, and fail if anything
//! besides `SYSTEM` and the current user SID is granted.
//!
//! `the_first_instance_owns_the_name_and_later_ones_join_it` is the executable
//! form of the revised E1: creation is unique (the second *endpoint* fails) while
//! the same endpoint may add instances for more clients.

#![cfg(windows)]

use std::time::Duration;

use pet_rpc::windows_pipe::{self, FORBIDDEN_SIDS, SYSTEM_SID};

fn unique_pipe_name(label: &str) -> String {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    format!(
        "\\\\.\\pipe\\pet-harness-test-{label}-{}-{nanos}",
        std::process::id()
    )
}

#[test]
fn pipe_endpoint_is_narrowed_to_system_and_the_user() {
    let user = windows_pipe::current_user_sid().expect("current user SID");
    assert!(user.starts_with("S-1-"), "unexpected SID shape: {user}");
    let acl = windows_pipe::PipeAcl::for_current_user().expect("acl");
    let report = acl.report().expect("read the descriptor back");

    assert!(
        report.protected,
        "the DACL must be protected (D:P): {report:?}"
    );
    assert_eq!(report.ace_count, 2, "{report:?}");
    assert_eq!(report.sids.len(), 2, "{report:?}");
    assert!(
        report.sids.iter().any(|sid| sid == SYSTEM_SID),
        "SYSTEM must keep access: {report:?}"
    );
    assert!(
        report.sids.iter().any(|sid| sid == &user),
        "the current user SID must be granted: {report:?}"
    );
    assert!(
        report.forbidden.is_empty(),
        "forbidden SIDs were granted: {report:?}"
    );
    assert!(report.is_narrowed_to(&user), "{report:?}");

    // The SDDL text itself must not mention the aliases the contract forbids.
    let sddl = acl.sddl();
    assert!(sddl.starts_with("D:P("), "{sddl}");
    for (alias, sid) in FORBIDDEN_SIDS {
        assert!(!sddl.contains(&format!(";;;{alias})")), "{alias} in {sddl}");
        assert!(
            !report.sids.iter().any(|found| found == sid),
            "{alias} in {sddl}"
        );
    }
    // And no OW shortcut either: owner rights are not "the current user".
    assert!(!sddl.contains(";;;OW)"), "{sddl}");
}

#[test]
fn a_wide_descriptor_is_detected_instead_of_served() {
    // A descriptor that grants Everyone must be reported as forbidden; the listener
    // refuses to serve anything that fails this check.
    let user = windows_pipe::current_user_sid().expect("current user SID");
    let wide =
        windows_pipe::PipeAcl::from_sddl(&format!("D:P(A;;GA;;;SY)(A;;GA;;;WD)(A;;GA;;;{user})"))
            .expect("acl");
    let report = wide.report().expect("read back");
    assert_eq!(report.forbidden, vec!["S-1-1-0".to_string()], "{report:?}");
    assert!(!report.is_narrowed_to(&user), "{report:?}");
}

#[tokio::test(flavor = "multi_thread")]
async fn the_first_instance_owns_the_name_and_later_ones_join_it() {
    let name = unique_pipe_name("ownership");
    let acl = windows_pipe::PipeAcl::for_current_user().expect("acl");

    let first = windows_pipe::create_instance(&name, true, 4, &acl).expect("first instance");
    // A second *endpoint* (same flag) must lose the name, not join it.
    let second_endpoint = windows_pipe::create_instance(&name, true, 4, &acl)
        .expect_err("a second endpoint must not own the same name");
    assert!(
        windows_pipe::is_name_taken(&second_endpoint),
        "expected ERROR_ACCESS_DENIED, got {second_endpoint:?}"
    );
    // The same endpoint may add instances for more clients.
    let extra = windows_pipe::create_instance(&name, false, 4, &acl).expect("additional instance");

    // Two clients can be connected at once through those instances.
    let name_for_client = name.clone();
    let connect = move || {
        let name = name_for_client.clone();
        async move {
            use tokio::net::windows::named_pipe::ClientOptions;
            let deadline = std::time::Instant::now() + Duration::from_secs(5);
            loop {
                match ClientOptions::new().open(&name) {
                    Ok(client) => return Ok::<_, std::io::Error>(client),
                    Err(error) if std::time::Instant::now() < deadline => {
                        let _ = error;
                        tokio::time::sleep(Duration::from_millis(10)).await;
                    }
                    Err(error) => return Err(error),
                }
            }
        }
    };
    let client_a = connect().await.expect("client a");
    let (server_a, _) = tokio::join!(first.connect(), async { Ok::<(), ()>(()) });
    assert!(server_a.is_ok(), "first instance accepts a client");
    let client_b = connect().await.expect("client b");
    let server_b = extra.connect().await;
    assert!(server_b.is_ok(), "additional instance accepts a client");
    drop((client_a, client_b));
}
