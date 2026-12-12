//! The resource ceilings a started process runs under.
//!
//! `contracts/permission.md` says what this build's boundary is and is not: it is a fence
//! around what a call may touch, not an OS sandbox. Two of the four quota dimensions the
//! guide's §4.2 asks for ("超时上限及 CPU/内存/网络出口控制") were missing entirely: the job
//! object only ever carried `kill-on-close`, so a runaway child could take the machine and
//! nothing noticed until the machine said so.
//!
//! What is here now: an optional memory ceiling (per process **and** per job) and an
//! optional CPU ceiling (per process, user time), both applied to the job object the child
//! is placed in at spawn. What is deliberately **not** here, and why:
//!
//! * **network egress control.** A per-process egress fence on Windows means a firewall
//!   rule or an LSP/WFP shim — a kernel driver, an installer step and an administrative
//!   surface this product does not have. `pet_kernel::net` already refuses private-network
//!   addresses and the tools that fetch pages go through it, but a *child process* can open
//!   any socket it likes. Saying "network is fenced" because a Python-level check exists
//!   would be the exact kind of claim this ledger exists to stop.
//! * **disk quota.** No portable mechanism; the workspace fence already bounds *where* a
//!   call writes, not *how much*.
//!
//! The limits are process-wide and set once, because they describe the machine this build
//! is running on rather than one call: a spawn happens inside a tool that has no business
//! deciding how much memory the machine will give it. [`configure`] is therefore
//! set-once — a second, different configuration is a startup bug, not a runtime knob.

use std::sync::OnceLock;

/// What a started process may consume. `None` means "no ceiling of this kind", which is the
/// default: this build does not invent a number and then call it safe.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ProcessLimits {
    /// Per process **and** per job. Both are applied together (see the job's own comment):
    /// one runaway and a thousand small ones are different failures.
    pub memory_bytes: Option<u64>,
    /// Per process user CPU time. Not wall clock: a process blocked on IO is not burning
    /// CPU, and wall clock is the tool's own `timeoutMs`.
    pub cpu_ms: Option<u64>,
}

static LIMITS: OnceLock<ProcessLimits> = OnceLock::new();

/// Installs the ceilings. Returns `Err` when they were already installed with **different**
/// values, because two answers to "how much may a child take" is a configuration bug that
/// would otherwise be resolved silently by whichever code ran first.
pub fn configure(limits: ProcessLimits) -> Result<(), String> {
    match LIMITS.set(limits) {
        Ok(()) => Ok(()),
        Err(_) if current() == limits => Ok(()),
        Err(_) => Err(format!(
            "process limits were already set to {:?}; refusing to change them to {:?}",
            current(),
            limits
        )),
    }
}

/// The ceilings in force. Unset means none, which is the honest default.
pub fn current() -> ProcessLimits {
    LIMITS.get().copied().unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_unconfigured_build_has_no_ceiling_rather_than_a_guessed_one() {
        // The default is what a test process sees before anything configures it. It must be
        // "no limit", never a number: a build that quietly caps memory at some value it
        // picked would make a legitimate job fail for a reason nobody declared.
        assert_eq!(ProcessLimits::default().memory_bytes, None);
        assert_eq!(ProcessLimits::default().cpu_ms, None);
    }

    #[test]
    fn the_same_limits_may_be_configured_twice_but_different_ones_may_not() {
        let limits = ProcessLimits {
            memory_bytes: Some(512 * 1024 * 1024),
            cpu_ms: None,
        };
        assert!(
            configure(limits).is_ok(),
            "the first configuration is taken"
        );
        assert!(configure(limits).is_ok(), "the same one is idempotent");
        assert_eq!(current().memory_bytes, Some(512 * 1024 * 1024));
        let other = ProcessLimits {
            memory_bytes: Some(1024 * 1024 * 1024),
            cpu_ms: None,
        };
        assert!(
            configure(other).is_err(),
            "a second, different answer to the same question is a startup bug"
        );
        assert_eq!(
            current().memory_bytes,
            Some(512 * 1024 * 1024),
            "and the first answer stands"
        );
    }
}
