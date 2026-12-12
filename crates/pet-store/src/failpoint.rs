//! Deterministic seams for ordering tests and crash probes.
//!
//! The implementation lives in [`pet_kernel::failpoint`], and this module is a re-export
//! rather than a second copy. It moved down to the kernel because the L2 write windows
//! (§2: a kill between "the temporary file has a prefix" and "the target has been
//! published") sit inside `pet-tools`, which does not depend on this crate — and two
//! registries would mean two answers to "is this seam armed", which is exactly the class of
//! defect the seams exist to expose.
//!
//! Every name used here is declared by the kernel module, so existing call sites and tests
//! keep working unchanged.

pub use pet_kernel::failpoint::*;
