//! One module per accepted contract. Each `build()` returns the typed schema IR
//! for that contract; the emitters turn it into the committed JSON Schema and
//! the generated Python stub.

pub mod config;
pub mod context;
pub mod events;
pub mod external_agent_backend;
pub mod identity;
pub mod import_bundle;
pub mod ipc;
pub mod service_lifecycle;
pub mod tool;
pub mod turn_lifecycle;
pub mod verification;
