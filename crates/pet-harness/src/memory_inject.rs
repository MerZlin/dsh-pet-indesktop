//! What the assistant remembers, as the turn sees it.
//!
//! D5A built the authority (`pet-store`'s three tables, one writer, the two gates) and the
//! service around it. This module is the **read side of a turn**: it turns "what is visible
//! under this turn's identity" into the lines a model is given, and it decides what the section
//! is allowed to carry — which scopes, in which order, and how much of them fits.
//!
//! ## Why the line format is not decided here
//!
//! What a model is told *about* a fact is part of the fact. A remembered preference without
//! its scope is indistinguishable from a fact about another project; without its origin it is
//! indistinguishable from something the user said; without an observation time there is no way
//! to answer "how old is this belief". So every line carries `scope/kind`, the entry id and
//! revision (so it can be corrected), the origin, and when it was observed — and a workspace
//! fact whose source file moved on says 待复核 rather than pretending to be fresh.
//!
//! That format lives in `pet_tools::memory_read::render_line`, because the two channels that
//! show a remembered row — this section, and the `memory.query`/`memory.read` tools a model
//! calls when the section did not fit — must print it identically. One row described two ways
//! is two facts; `view_of` (this crate's `memory_read`) is likewise the only place a stored row
//! becomes the view both channels render.
//!
//! ## Scope is the turn's, not the model's
//!
//! `MemoryTurnScope` is filled by the host: the user profile is the store's own id, the
//! workspace id is the one the turn's runtime snapshot names, the persona id is the character
//! slot this process runs for. A scope nobody named contributes **nothing** — "I did not say
//! which project" is not "all projects", and it is not "the last project" either. Session
//! scope is never injected: a conversation's history belongs to the branch that is running,
//! and pulling other sessions' lines into this turn is exactly what §15.2 forbids. A query
//! adds this conversation only when the model asks for that scope by name.
//!
//! ## What can never be in here
//!
//! Permission, approval, budget and tool availability. The store refuses a line that claims
//! one, and `kind` is a closed set with no field to hold a grant — so the injection cannot
//! carry one even if an old row tried. The section the loop builds around these lines says so
//! in words as well, because a human-authored line can still *sound* like a grant.

use pet_kernel::memory::MemoryKind;
use pet_kernel::ports::{MemoryInjection, MemorySource, MemoryTurnScope};
use pet_store::memory::{MemoryEntry, MemoryQuery, MemoryScope, MemoryStatus};
use pet_store::Store;

use crate::memory_read::view_of;

/// Rows one turn's injection may carry, across every visible scope.
///
/// A memory section is context, not a database: past a couple of dozen lines the model starts
/// treating the list as the task. What does not fit is counted and said, never silently
/// dropped.
pub const MEMORY_INJECTION_MAX_ENTRIES: usize = 24;

/// Bytes the rendered lines may occupy. The prompt is paid for on every request of the turn,
/// so this is also a per-request cost bound.
pub const MEMORY_INJECTION_MAX_BYTES: usize = 4 * 1024;

/// Rows read per scope before ranking. Higher than the injection budget so the ranking has
/// something to choose from, low enough that the read stays a read.
const MEMORY_SCOPE_READ_LIMIT: u32 = 64;

/// The memory the assistant reads, over the store that owns it.
#[derive(Clone)]
pub struct StoreMemorySource {
    store: Store,
}

impl StoreMemorySource {
    pub fn new(store: Store) -> StoreMemorySource {
        StoreMemorySource { store }
    }

    /// Every entry visible under `scope`, best first, with the scopes that were looked at.
    ///
    /// Visibility is the store's answer, not this module's: each query names the scope it
    /// wants, and the store applies the rule that `user` is always visible while the other
    /// scopes are visible only when named. This code cannot widen that even by mistake —
    /// there is no unfiltered query here.
    fn visible(&self, scope: &MemoryTurnScope) -> (Vec<MemoryEntry>, Vec<String>) {
        let mut entries: Vec<MemoryEntry> = Vec::new();
        let mut looked_at: Vec<String> = Vec::new();
        let mut collect = |wanted: MemoryScope,
                           workspace: Option<String>,
                           persona: Option<String>,
                           into: &mut Vec<MemoryEntry>| {
            let Ok(result) = self.store.memory_query(MemoryQuery {
                user_profile_id: scope.profile_id.clone(),
                scope: Some(wanted),
                workspace_id: workspace,
                persona_id: persona,
                session_id: None,
                text: None,
                limit: MEMORY_SCOPE_READ_LIMIT,
                include_archived: false,
            }) else {
                return;
            };
            looked_at.push(wanted.as_str().to_string());
            into.extend(
                result
                    .entries
                    .into_iter()
                    .filter(|entry| entry.status == MemoryStatus::Active),
            );
        };
        collect(MemoryScope::User, None, None, &mut entries);
        if let Some(workspace) = scope.workspace_id.clone() {
            collect(MemoryScope::Workspace, Some(workspace), None, &mut entries);
        }
        if let Some(persona) = scope.persona_id.clone() {
            collect(MemoryScope::Persona, None, Some(persona), &mut entries);
        }
        (entries, looked_at)
    }
}

impl MemorySource for StoreMemorySource {
    fn injection_for_turn(&self, scope: &MemoryTurnScope) -> Option<MemoryInjection> {
        if scope.profile_id.trim().is_empty() {
            // No profile means no authority this turn could be reading under. Saying "no
            // memory" would be a claim about the user; saying nothing is the truth.
            return Some(MemoryInjection::default());
        }
        let (mut entries, scopes) = self.visible(scope);
        if entries.is_empty() {
            return Some(MemoryInjection {
                lines: Vec::new(),
                refs: Vec::new(),
                omitted: 0,
                scopes,
            });
        }
        // Pinned first, then what the user stated about themselves, then the rest; ties by
        // id so two runs of the same store inject the same order (a prompt that reshuffles
        // between turns is a cache miss and a model that cannot rely on it).
        entries.sort_by(|left, right| {
            right
                .pinned
                .cmp(&left.pinned)
                .then_with(|| kind_rank(left.kind).cmp(&kind_rank(right.kind)))
                .then_with(|| left.id.cmp(&right.id))
        });
        let mut lines: Vec<String> = Vec::new();
        let mut refs: Vec<String> = Vec::new();
        let mut bytes = 0usize;
        let mut omitted = 0u64;
        for entry in entries {
            if lines.len() >= MEMORY_INJECTION_MAX_ENTRIES {
                omitted += 1;
                continue;
            }
            let line = pet_tools::render_line(&view_of(&entry));
            let size = line.len();
            if bytes + size > MEMORY_INJECTION_MAX_BYTES && !lines.is_empty() {
                omitted += 1;
                continue;
            }
            bytes += size;
            refs.push(format!("{}@{}", entry.id, entry.revision));
            lines.push(line);
        }
        Some(MemoryInjection {
            lines,
            refs,
            omitted,
            scopes,
        })
    }
}

/// Preference lines first: a turn is more often shaped by "how the user likes things" than by
/// a topic it happens to know about.
fn kind_rank(kind: MemoryKind) -> u8 {
    match kind {
        MemoryKind::Preference => 0,
        MemoryKind::Fact => 1,
        MemoryKind::Lesson => 2,
        MemoryKind::Topic => 3,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::memory::{MemoryOrigin, ReviewState};
    use pet_kernel::ports::MemorySource;

    /// The line both channels print, for the row this test builds.
    fn line_for(entry: &MemoryEntry) -> String {
        pet_tools::render_line(&view_of(entry))
    }

    fn entry(id: &str, kind: MemoryKind, text: &str, pinned: bool) -> MemoryEntry {
        MemoryEntry {
            id: id.to_string(),
            user_profile_id: "profile:me".to_string(),
            scope: MemoryScope::User,
            scope_id: "profile:me".to_string(),
            kind,
            text: text.to_string(),
            normalized_hash: String::new(),
            subject_key: None,
            predicate_key: None,
            valid_from: None,
            valid_until: None,
            origin: MemoryOrigin::ExplicitUser,
            source_refs: Vec::new(),
            revision: 3,
            status: MemoryStatus::Active,
            supersedes_id: None,
            conflict_group_id: None,
            pinned,
            review: ReviewState::Fresh,
            review_reason: None,
            observed_at: Some("2026-11-16T07:00:00.000Z".to_string()),
            source_digest: None,
            source_path: None,
            import_key: None,
            legacy_hits: 0,
            created_at: "2026-11-16T07:00:00.000Z".to_string(),
            updated_at: "2026-11-16T07:00:00.000Z".to_string(),
            archived_at: None,
            retain_until: None,
        }
    }

    #[test]
    fn a_line_says_where_it_lives_and_how_it_is_known() {
        let line = line_for(&entry(
            "memory:one",
            MemoryKind::Preference,
            "用户偏好深色主题",
            false,
        ));
        assert!(line.contains("[user/preference]"), "{line}");
        assert!(line.contains("用户偏好深色主题"), "{line}");
        assert!(line.contains("id memory:one"), "{line}");
        assert!(line.contains("revision 3"), "{line}");
        assert!(line.contains("observed 2026-11-16T07:00:00.000Z"), "{line}");
        assert!(line.contains("source: explicit_user"), "{line}");
    }

    #[test]
    fn a_stale_fact_is_injected_as_pending_review_not_as_fresh() {
        let mut stale = entry("memory:two", MemoryKind::Fact, "构建用 pnpm", false);
        stale.review = ReviewState::Stale;
        let line = line_for(&stale);
        assert!(line.contains("待复核"), "{line}");
        assert!(line.contains("构建用 pnpm"), "the text is kept: {line}");
    }

    #[test]
    fn preferences_come_before_topics_and_pinned_comes_first() {
        let mut entries = [
            entry("memory:a", MemoryKind::Topic, "在做一个报告", false),
            entry("memory:b", MemoryKind::Preference, "喜欢简短回答", false),
            entry("memory:c", MemoryKind::Fact, "钉住的事实", true),
        ];
        entries.sort_by(|left, right| {
            right
                .pinned
                .cmp(&left.pinned)
                .then_with(|| kind_rank(left.kind).cmp(&kind_rank(right.kind)))
                .then_with(|| left.id.cmp(&right.id))
        });
        assert_eq!(entries[0].id, "memory:c");
        assert_eq!(entries[1].id, "memory:b");
        assert_eq!(entries[2].id, "memory:a");
    }

    #[test]
    fn a_turn_with_no_profile_is_told_nothing_and_claims_nothing() {
        // No profile id: the source returns an empty injection rather than inventing a
        // profile or reading somebody else's rows.
        let source = StoreMemorySource {
            store: unreachable_store(),
        };
        let injection = source
            .injection_for_turn(&MemoryTurnScope::default())
            .expect("a source answers");
        assert!(injection.lines.is_empty());
        assert!(injection.refs.is_empty());
    }

    /// A store handle that is never used, for the one case that returns before any read.
    fn unreachable_store() -> Store {
        let root = std::env::temp_dir().join(format!(
            "pet-memory-inject-unused-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::create_dir_all(&root);
        Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:memory-inject-unused",
            "instance:memory-inject-unused",
            1,
        ))
        .expect("store opens")
    }
}
