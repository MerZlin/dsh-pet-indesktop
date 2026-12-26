//! The production assembly for the loop's runtime hook points.
//!
//! `pet_loop::HookRegistry` is the loop-side extension surface and `TurnRunner::with_hooks`
//! is how a runner consults it. Until this module existed nothing in the harness called
//! either: every production turn ran the runner's own default (an empty registry), so the
//! surface was reachable from a unit test and from nowhere else. This is the one place that
//! builds the registry, hands it to every runner the harness builds, and installs the
//! launch's builtins for each session.
//!
//! Two properties are load-bearing:
//!
//! 1. **A launch that states nothing gets an empty registry.** No builtin is installed
//!    unless its switch is on, and a session with no registration never enters the loop's
//!    hook machinery (`HookRegistry::is_empty_for` answers first), so the turn is the one
//!    the loop sent before hooks existed.
//! 2. **A builtin is installed per session, at the turn that uses it.** The registry is
//!    keyed by session, and a harness is opened before any session exists, so the builtins
//!    this launch enabled are held here and registered for a session the first time a turn
//!    of that session is built.

use std::sync::Arc;

use pet_loop::{HookRegistry, LoopHook, StepCeilingGuard};

use crate::HarnessConfig;

/// The registry every runner this harness builds shares, plus the builtins this launch
/// switched on.
pub(crate) struct HookWiring {
    registry: Arc<HookRegistry>,
    builtins: Vec<Arc<dyn LoopHook>>,
}

impl HookWiring {
    pub(crate) fn build(config: &HarnessConfig) -> HookWiring {
        let mut builtins: Vec<Arc<dyn LoopHook>> = Vec::new();
        if config.step_ceiling_hook {
            // The one builtin the loop ships. It is off unless the launch states the flag:
            // the inline guard already enforces the same ceiling, so opening it changes
            // where the decision is made, not what the turn ends with.
            builtins.push(Arc::new(StepCeilingGuard));
        }
        HookWiring {
            registry: Arc::new(HookRegistry::new()),
            builtins,
        }
    }

    pub(crate) fn registry(&self) -> &Arc<HookRegistry> {
        &self.registry
    }

    /// Installs this launch's builtins for one session.
    ///
    /// The only refusal `register` can produce for these hooks is a duplicate id, and a
    /// duplicate id means the same hook is already installed for that session — the state
    /// this method exists to reach, reached twice. No other registration exists here.
    pub(crate) fn install_builtins(&self, session_id: &str) {
        for hook in &self.builtins {
            let _ = self.registry.register(session_id, Arc::clone(hook));
        }
    }
}
