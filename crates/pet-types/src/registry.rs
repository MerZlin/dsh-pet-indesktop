//! The contract registry: which contracts exist, where they are emitted, and
//! which accepted markdown documents and fixture categories belong to them.
//!
//! Adding, renaming or removing a contract is a change here — `xtask check`
//! compares this list against what is on disk in both directions, so an
//! unregistered schema file or a declared-but-missing one is red.

use crate::schema::Node;

#[derive(Clone, Copy)]
pub struct Contract {
    /// Stable contract id, also used as the Python stub type prefix.
    pub id: &'static str,
    /// Generated JSON Schema file name inside `contracts/`.
    pub schema_file: &'static str,
    /// Rust module that declares this contract (provenance for reports).
    pub source_file: &'static str,
    /// Fixture directories under `contracts/fixtures/` that exercise it.
    pub fixture_categories: &'static [&'static str],
    /// Accepted markdown contract documents that describe it.
    pub docs: &'static [&'static str],
    /// The declaration itself.
    pub build: fn() -> Node,
}

pub fn all() -> &'static [Contract] {
    &[
        Contract {
            id: "identity",
            schema_file: "identity.schema.json",
            source_file: "crates/pet-types/src/contracts/identity.rs",
            fixture_categories: &["identity"],
            docs: &["submit-acceptance.md"],
            build: crate::contracts::identity::build,
        },
        Contract {
            id: "events",
            schema_file: "events.schema.json",
            source_file: "crates/pet-types/src/contracts/events.rs",
            fixture_categories: &["events"],
            docs: &["durability.md", "budget.md"],
            build: crate::contracts::events::build,
        },
        Contract {
            id: "verification",
            schema_file: "verification.schema.json",
            source_file: "crates/pet-types/src/contracts/verification.rs",
            fixture_categories: &["verification"],
            docs: &[],
            build: crate::contracts::verification::build,
        },
        Contract {
            id: "ipc",
            schema_file: "ipc.schema.json",
            source_file: "crates/pet-types/src/contracts/ipc.rs",
            fixture_categories: &["ipc"],
            docs: &["ipc-v1.md"],
            build: crate::contracts::ipc::build,
        },
        Contract {
            id: "tool",
            schema_file: "tool.schema.json",
            source_file: "crates/pet-types/src/contracts/tool.rs",
            fixture_categories: &["tools", "permissions"],
            docs: &["permission.md", "desktop-capability.md"],
            build: crate::contracts::tool::build,
        },
        Contract {
            id: "service-lifecycle",
            schema_file: "service-lifecycle.schema.json",
            source_file: "crates/pet-types/src/contracts/service_lifecycle.rs",
            fixture_categories: &["lifecycle"],
            docs: &["service-lifecycle.md"],
            build: crate::contracts::service_lifecycle::build,
        },
        Contract {
            id: "external-agent-backend",
            schema_file: "external-agent-backend.schema.json",
            source_file: "crates/pet-types/src/contracts/external_agent_backend.rs",
            fixture_categories: &["external-backend"],
            docs: &["external-agent-backend.md"],
            build: crate::contracts::external_agent_backend::build,
        },
        Contract {
            id: "turn-lifecycle",
            schema_file: "turn-lifecycle.schema.json",
            source_file: "crates/pet-types/src/contracts/turn_lifecycle.rs",
            fixture_categories: &["turn"],
            docs: &["turn-lifecycle.md"],
            build: crate::contracts::turn_lifecycle::build,
        },
        Contract {
            id: "context",
            schema_file: "context.schema.json",
            source_file: "crates/pet-types/src/contracts/context.rs",
            fixture_categories: &["context"],
            docs: &["context.md"],
            build: crate::contracts::context::build,
        },
        Contract {
            id: "config",
            schema_file: "config.schema.json",
            source_file: "crates/pet-types/src/contracts/config.rs",
            fixture_categories: &["config"],
            docs: &["config.md"],
            build: crate::contracts::config::build,
        },
        Contract {
            id: "import-bundle",
            schema_file: "import-bundle.schema.json",
            source_file: "crates/pet-types/src/contracts/import_bundle.rs",
            fixture_categories: &["import-bundle"],
            docs: &["import-bundle.md"],
            build: crate::contracts::import_bundle::build,
        },
    ]
}

pub fn by_schema_file(file_name: &str) -> Option<&'static Contract> {
    all()
        .iter()
        .find(|contract| contract.schema_file == file_name)
}

/// Every accepted markdown contract document referenced by the registry.
pub fn documented_files() -> Vec<&'static str> {
    let mut out: Vec<&'static str> = Vec::new();
    for contract in all() {
        for doc in contract.docs {
            if !out.contains(doc) {
                out.push(doc);
            }
        }
    }
    out
}

/// Every fixture category referenced by the registry.
pub fn fixture_categories() -> Vec<&'static str> {
    let mut out: Vec<&'static str> = Vec::new();
    for contract in all() {
        for category in contract.fixture_categories {
            if !out.contains(category) {
                out.push(category);
            }
        }
    }
    out
}
