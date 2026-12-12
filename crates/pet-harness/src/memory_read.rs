//! The read side of memory, over the store that owns it.
//!
//! `pet-tools` holds no store handle, so `memory.query` / `memory.read` are two tools over a
//! port (`pet_tools::MemoryReadSource`) and this is the only implementation of it. It does the
//! three things only the process that owns the store can do:
//!
//! * **Bind the identity.** The profile is the store's own id, the workspace and the character
//!   are the ones this harness was started with, the session is the turn's. None of the three
//!   comes from a tool argument.
//! * **Read with the store's own query.** `memory_query_page` is the same function the settings
//!   page and the RPC surface call, so paging, ordering and the bound marker behave identically
//!   on both channels; there is no second SQL statement here to drift.
//! * **Say what the store says.** `truncated` is the store's count and `scopes` are the scopes
//!   it actually looked at, so an empty page can explain itself ("no workspace was named")
//!   instead of claiming the user never said anything.
//!
//! Session scope is the one place this module is narrower than the RPC verb: a turn's memory
//! injection never carries another conversation's lines (§15.2), and a query is not a reason to
//! start. A default query therefore asks for `user` + this workspace + this character, and
//! `scope: "session"` adds this conversation only.

use pet_kernel::memory::ReviewState;
use pet_kernel::ports::ToolContext;
use pet_store::memory::{MemoryCursor, MemoryEntry, MemoryQuery, MemoryScope};
use pet_store::Store;
use pet_tools::{
    MemoryEntryView, MemoryQueryAnswer, MemoryQueryRequest, MemoryReadFault, MemoryReadScope,
    MemoryReadSource,
};

/// The model-facing view of one stored row.
///
/// This is the only place a `MemoryEntry` becomes a [`MemoryEntryView`], so the prompt section
/// (`memory_inject`) and a tool answer cannot describe one row two ways.
pub fn view_of(entry: &MemoryEntry) -> MemoryEntryView {
    MemoryEntryView {
        id: entry.id.clone(),
        scope: entry.scope.as_str().to_string(),
        scope_id: entry.scope_id.clone(),
        kind: entry.kind.as_str().to_string(),
        text: entry.text.clone(),
        revision: entry.revision,
        origin: entry.origin.as_str().to_string(),
        // A row with no explicit observation time is still a belief as of the last write; the
        // rendered line must not have a hole where "how old is this" belongs.
        observed_at: entry
            .observed_at
            .clone()
            .unwrap_or_else(|| entry.updated_at.clone()),
        pinned: entry.pinned,
        stale: entry.review == ReviewState::Stale,
        status: entry.status.as_str().to_string(),
    }
}

/// The read port over one profile's memory.
#[derive(Clone)]
pub struct StoreMemoryRead {
    store: Store,
    workspace_id: Option<String>,
    persona_id: Option<String>,
}

impl StoreMemoryRead {
    /// `workspace_id` and `persona_id` are the identities this process was started with; an
    /// empty one is `None`, because "not told which project" must not become "every project".
    pub fn new(
        store: Store,
        workspace_id: Option<&str>,
        persona_id: Option<&str>,
    ) -> StoreMemoryRead {
        StoreMemoryRead {
            store,
            workspace_id: named(workspace_id),
            persona_id: named(persona_id),
        }
    }

    /// The scope a turn runs under. Everything but the session id is the process's.
    fn scope_for(&self, ctx: &ToolContext) -> MemoryReadScope {
        MemoryReadScope {
            profile_id: self.store.profile_id().to_string(),
            workspace_id: self.workspace_id.clone(),
            persona_id: self.persona_id.clone(),
            session_id: ctx.identity.session_id.clone(),
        }
    }
}

fn named(id: Option<&str>) -> Option<String> {
    id.map(str::trim)
        .filter(|id| !id.is_empty())
        .map(str::to_string)
}

impl MemoryReadSource for StoreMemoryRead {
    fn scope(&self, ctx: &ToolContext) -> MemoryReadScope {
        self.scope_for(ctx)
    }

    fn query(
        &self,
        ctx: &ToolContext,
        request: &MemoryQueryRequest,
    ) -> Result<MemoryQueryAnswer, MemoryReadFault> {
        let scope = match request.scope.as_deref() {
            None => None,
            Some(text) => Some(MemoryScope::parse(text).ok_or_else(|| {
                MemoryReadFault::invalid(format!(
                    "scope {text} is not one of user|workspace|persona|session"
                ))
            })?),
        };
        let request_for_store = MemoryQuery {
            user_profile_id: self.store.profile_id().to_string(),
            scope,
            workspace_id: self.workspace_id.clone(),
            persona_id: self.persona_id.clone(),
            // Only an explicit session query adds this conversation; a default query is the
            // same three scopes the turn's own context was built from.
            session_id: match scope {
                Some(MemoryScope::Session) => Some(ctx.identity.session_id.clone()),
                _ => None,
            },
            text: request.text.clone(),
            limit: request.limit,
            include_archived: false,
        };
        let cursor = match request.cursor.as_deref() {
            None => None,
            Some(text) => Some(
                MemoryCursor::decode(text, &request_for_store)
                    .map_err(|error| MemoryReadFault::invalid(error.to_string()))?,
            ),
        };
        let page = self
            .store
            .memory_query_page(request_for_store, cursor)
            .map_err(|error| MemoryReadFault::failed(format!("memory store failed: {error}")))?;
        Ok(MemoryQueryAnswer {
            entries: page.entries.iter().map(view_of).collect(),
            more: page.truncated,
            next_cursor: page.next_cursor,
            scopes: page
                .scopes
                .iter()
                .map(|scope| scope.as_str().to_string())
                .collect(),
        })
    }

    fn read(
        &self,
        ctx: &ToolContext,
        entry_id: &str,
    ) -> Result<Option<MemoryEntryView>, MemoryReadFault> {
        let entry = self
            .store
            .memory_read(self.store.profile_id(), entry_id)
            .map_err(|error| MemoryReadFault::failed(format!("memory store failed: {error}")))?;
        // The store answers "another profile" as `None` already (`read_entry` filters by
        // profile). Its rows in another *scope* of the same profile are this module's answer to
        // give, and giving it here — rather than only in the tool — keeps the single-entry
        // path from depending on the caller checks it.
        let scope = self.scope_for(ctx);
        Ok(match entry {
            Some(entry) if scope.covers(entry.scope.as_str(), &entry.scope_id) => {
                Some(view_of(&entry))
            }
            _ => None,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::memory::{MemoryKind, MemoryOrigin};
    use pet_kernel::{Identity, ToolContext};
    use pet_store::memory::{MemoryDraft, MemoryMutation, MemoryMutationOutcome, MemoryOperation};
    use pet_store::StoreOptions;

    const PROFILE: &str = "profile:memory-read";

    struct Fixture {
        root: std::path::PathBuf,
        store: Store,
        read: StoreMemoryRead,
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    fn fixture(label: &str) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-memory-read-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).expect("root");
        let store = Store::open(StoreOptions::new(&root, PROFILE, "instance:memory-read", 1))
            .expect("store opens");
        let read =
            StoreMemoryRead::new(store.clone(), Some("workspace:one"), Some("persona:alpha"));
        Fixture { root, store, read }
    }

    fn context(session: &str) -> ToolContext {
        ToolContext {
            identity: Identity::new(
                PROFILE,
                "instance:memory-read",
                1,
                "backend:local-harness",
                session,
                "branch:main",
            )
            .with_turn("turn:memory-read")
            .with_operation("operation:memory-read"),
            workspace_root: std::path::PathBuf::from("/nowhere"),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        }
    }

    fn remember(
        fixture: &Fixture,
        mutation: &str,
        scope: MemoryScope,
        scope_id: &str,
        text: &str,
    ) -> String {
        let outcome = fixture
            .store
            .memory_mutate(MemoryMutation {
                mutation_id: format!("mutation:{mutation}"),
                user_profile_id: PROFILE.to_string(),
                expected_revision: None,
                operation: MemoryOperation::Add,
                draft: Some(MemoryDraft {
                    scope,
                    scope_id: scope_id.to_string(),
                    kind: MemoryKind::Fact,
                    text: text.to_string(),
                    origin: MemoryOrigin::ExplicitUser,
                    source_refs: Vec::new(),
                    subject_key: None,
                    predicate_key: None,
                    valid_from: None,
                    valid_until: None,
                    pinned: false,
                    observed_at: Some("2026-11-16T07:00:00.000Z".to_string()),
                    source_digest: None,
                    source_path: None,
                }),
            })
            .expect("memory write");
        match outcome {
            MemoryMutationOutcome::Applied(entry) => entry.id,
            other => panic!("memory write was not applied: {other:?}"),
        }
    }

    fn ids(answer: &MemoryQueryAnswer) -> Vec<String> {
        let mut ids: Vec<String> = answer
            .entries
            .iter()
            .map(|entry| entry.id.clone())
            .collect();
        ids.sort();
        ids
    }

    #[test]
    fn a_default_query_reads_the_bound_scopes_and_nothing_else() {
        let fixture = fixture("scopes");
        let user = remember(
            &fixture,
            "user",
            MemoryScope::User,
            PROFILE,
            "用户偏好深色主题",
        );
        let mine = remember(
            &fixture,
            "mine",
            MemoryScope::Workspace,
            "workspace:one",
            "构建用 pnpm",
        );
        let other = remember(
            &fixture,
            "other",
            MemoryScope::Workspace,
            "workspace:two",
            "另一个项目的规则",
        );
        let persona = remember(
            &fixture,
            "persona",
            MemoryScope::Persona,
            "persona:alpha",
            "这个角色的语气",
        );
        let session = remember(
            &fixture,
            "session",
            MemoryScope::Session,
            "session:this",
            "这个对话里说的事",
        );
        let answer = fixture
            .read
            .query(
                &context("session:this"),
                &MemoryQueryRequest {
                    scope: None,
                    text: None,
                    limit: 50,
                    cursor: None,
                },
            )
            .expect("query");
        let mut expected = vec![user, mine, persona];
        expected.sort();
        assert_eq!(
            ids(&answer),
            expected,
            "another workspace leaked into the page"
        );
        assert!(!ids(&answer).contains(&other));
        assert!(
            !ids(&answer).contains(&session),
            "a default query does not read a conversation's own scope"
        );
        assert_eq!(answer.scopes, vec!["user", "workspace", "persona"]);
    }

    #[test]
    fn an_explicit_session_query_reads_this_conversation_only() {
        let fixture = fixture("session");
        let here = remember(
            &fixture,
            "here",
            MemoryScope::Session,
            "session:this",
            "这个对话里说的事",
        );
        let elsewhere = remember(
            &fixture,
            "elsewhere",
            MemoryScope::Session,
            "session:other",
            "另一个对话里说的事",
        );
        let answer = fixture
            .read
            .query(
                &context("session:this"),
                &MemoryQueryRequest {
                    scope: Some("session".to_string()),
                    text: None,
                    limit: 50,
                    cursor: None,
                },
            )
            .expect("query");
        assert_eq!(ids(&answer), vec![here]);
        assert!(!ids(&answer).contains(&elsewhere));
    }

    #[test]
    fn a_keyword_keeps_only_rows_whose_text_contains_it() {
        let fixture = fixture("keyword");
        let matching = remember(
            &fixture,
            "matching",
            MemoryScope::Workspace,
            "workspace:one",
            "构建用 PNPM",
        );
        remember(
            &fixture,
            "other",
            MemoryScope::Workspace,
            "workspace:one",
            "测试用 cargo",
        );
        let answer = fixture
            .read
            .query(
                &context("session:this"),
                &MemoryQueryRequest {
                    scope: Some("workspace".to_string()),
                    text: Some("pnpm".to_string()),
                    limit: 50,
                    cursor: None,
                },
            )
            .expect("query");
        assert_eq!(
            ids(&answer),
            vec![matching],
            "the store's match is case-insensitive"
        );
        assert_eq!(answer.scopes, vec!["workspace"]);
    }

    #[test]
    fn reading_another_workspaces_row_answers_not_there() {
        let fixture = fixture("read-isolation");
        let other = remember(
            &fixture,
            "other",
            MemoryScope::Workspace,
            "workspace:two",
            "另一个项目的规则",
        );
        let mine = remember(
            &fixture,
            "mine",
            MemoryScope::Workspace,
            "workspace:one",
            "构建用 pnpm",
        );
        let ctx = context("session:this");
        assert!(
            fixture.read.read(&ctx, &other).expect("read").is_none(),
            "a row from another workspace is not this turn's to read"
        );
        let found = fixture
            .read
            .read(&ctx, &mine)
            .expect("read")
            .expect("this workspace's row is readable");
        assert_eq!(found.id, mine);
        assert_eq!(found.scope, "workspace");
    }

    #[test]
    fn a_page_carries_the_marker_that_continues_it() {
        let fixture = fixture("paging");
        for index in 0..5 {
            remember(
                &fixture,
                &format!("row-{index}"),
                MemoryScope::Workspace,
                "workspace:one",
                &format!("事实 {index}"),
            );
        }
        let ctx = context("session:this");
        let mut request = MemoryQueryRequest {
            scope: Some("workspace".to_string()),
            text: None,
            limit: 2,
            cursor: None,
        };
        let mut seen: Vec<String> = Vec::new();
        loop {
            let answer = fixture.read.query(&ctx, &request).expect("query");
            seen.extend(ids(&answer));
            match answer.next_cursor {
                Some(cursor) if answer.more > 0 => {
                    assert_eq!(
                        answer.more as usize,
                        5 - seen.len(),
                        "the count is what the page did not carry"
                    );
                    request.cursor = Some(cursor);
                }
                _ => break,
            }
        }
        seen.sort();
        seen.dedup();
        assert_eq!(seen.len(), 5, "paging neither repeated nor dropped a row");
    }

    #[test]
    fn a_view_keeps_the_observation_time_the_line_needs() {
        let fixture = fixture("view");
        let id = remember(
            &fixture,
            "observed",
            MemoryScope::Workspace,
            "workspace:one",
            "构建用 pnpm",
        );
        let entry = fixture
            .store
            .memory_read(PROFILE, &id)
            .expect("read")
            .expect("row");
        let view = view_of(&entry);
        assert_eq!(view.observed_at, "2026-11-16T07:00:00.000Z");
        assert_eq!(view.status, "active");
        assert!(!view.stale);
        assert_eq!(view.scope_id, "workspace:one");
    }
}
