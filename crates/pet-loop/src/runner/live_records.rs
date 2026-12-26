//! The turn's fold of durable `LiveContextBlock` records across the full lineage.
//!
//! Kept apart from [`super::goal_history::GoalHistory`]: goal and steering track user
//! intents and their text-blob retries, while this cache tracks keyed live records whose
//! newest version wins by `(revision, source_sequence)` ([`pet_context::LiveBlocks::upsert`]).
//! Both share the one full-lineage read while the goal is undecided; after that, a truncated
//! window still needs live records older than its first row, but not another decode of the
//! whole lineage. Only canonical positions between the last position this fold covered and
//! the current window's first row are read from the store — usually an empty range, since
//! new records sit inside the window itself.

use pet_kernel::event::EventEnvelope;
use pet_kernel::Identity;
use pet_store::{LineageSegment, Store, StoreError};

const DELTA_PAGE_ROWS: u32 = 1_024;

pub(super) struct LiveRecordSync {
    /// The folded `LiveContextBlock` records, before goal/steering and derived blocks.
    pub(super) recorded: pet_context::LiveBlocks,
    /// Canonical events in positions this call newly covered and outside `window` (all of
    /// full lineage on a full read, the uncovered gap on an incremental round). Ordered by
    /// canonical sequence and stated at canonical positions, so `GoalHistory` sees the same
    /// user intents as a full-lineage read.
    pub(super) lineage: Vec<EventEnvelope>,
}

#[derive(Default)]
pub(super) struct LiveRecordCache {
    /// Only `LiveContextBlock` records are folded here — never goal/steering or derived
    /// blocks, which would otherwise survive being evicted from `GoalHistory`'s window.
    blocks: pet_context::LiveBlocks,
    /// Highest canonical position `blocks` covers: every visible record at a canonical
    /// position `<= scanned_through` has already been folded into `blocks`.
    scanned_through: u64,
    initialized: bool,
    /// Segment identity, fork cut and retention floor at the last fold. A change here means
    /// earlier positions may have left visibility (retention prune) or lineage topology
    /// moved, so `upsert` alone cannot tell — refresh once from a full read instead.
    segments: Vec<(String, Option<u64>, u64)>,
}

impl LiveRecordCache {
    /// Seeds from a full-lineage read the caller already made for `GoalHistory`.
    pub(super) fn seed(
        &mut self,
        full_events: &[EventEnvelope],
        full_segments: &[LineageSegment],
        window: &[EventEnvelope],
    ) {
        self.blocks = pet_context::LiveBlocks::from_events(full_events);
        fold_blocks_into(&mut self.blocks, window);
        // Advance only to the highest canonical position the full read actually returned;
        // positions of rows inside the segment span that are holes are skipped by
        // `visible_history_events` in this read too, so they carry no visible record.
        self.scanned_through = full_events.last().map(|event| event.sequence).unwrap_or(0);
        self.segments = segment_signature(full_segments);
        self.initialized = true;
    }

    /// Folds every visible `LiveContextBlock` record into the cache and returns the recorded
    /// blocks plus the lineage events `GoalHistory` still needs beyond `window`.
    ///
    /// Invariant kept by `scanned_through`: `blocks` holds every visible `LiveContextBlock`
    /// record at a canonical position `<= scanned_through` (it may also already hold newer
    /// window records folded in; re-upserting those later is idempotent).
    pub(super) fn synchronize(
        &mut self,
        store: &Store,
        identity: &Identity,
        window: &[EventEnvelope],
        segments: &[LineageSegment],
    ) -> Result<LiveRecordSync, StoreError> {
        let signature = segment_signature(segments);
        if !self.initialized || signature != self.segments || window.is_empty() {
            let full = store.canonical_history(&identity.session_id, &identity.branch_id, 0)?;
            self.seed(&full.events, &full.segments, window);
            return Ok(LiveRecordSync {
                recorded: self.blocks.clone(),
                lineage: full.events,
            });
        }

        // `window` is the newest slice of `canonical_history` and holds every visible row at
        // canonical position >= `window.first().sequence`. The cache already covers every
        // visible record <= `scanned_through`. Only an uncovered gap between the two can hide
        // a record (for example when more than a whole window of rows arrived between rounds).
        let window_first = window
            .first()
            .map(|event| event.sequence)
            .unwrap_or(u64::MAX);
        let gap_lo = self.scanned_through.saturating_add(1);
        let delta = if gap_lo < window_first {
            read_gap_events(
                store,
                &identity.session_id,
                gap_lo,
                window_first - 1,
                segments,
            )?
        } else {
            Vec::new()
        };

        fold_blocks_into(&mut self.blocks, &delta);
        fold_blocks_into(&mut self.blocks, window);
        // Advance only over ranges this fold actually covers: prior prefix, the gap read
        // above, and `window` itself (which spans `[window_first, window_end]`).
        if let Some(window_end) = window.last().map(|event| event.sequence) {
            self.scanned_through = self.scanned_through.max(window_end);
        }
        Ok(LiveRecordSync {
            recorded: self.blocks.clone(),
            lineage: delta,
        })
    }
}

/// Reads every visible event whose canonical position falls in `[gap_lo, gap_hi]` across all
/// contributing segments, stated at canonical positions and in ascending position order.
///
/// Positions map through `LineageSegment::position_of` and never `last_position()`: the
/// latter adds `records` (a row count) to `first_position`, which understates the segment's
/// end whenever interior holes left `records` smaller than the position span.
fn read_gap_events(
    store: &Store,
    session_id: &str,
    gap_lo: u64,
    gap_hi: u64,
    segments: &[LineageSegment],
) -> Result<Vec<EventEnvelope>, StoreError> {
    let mut delta = Vec::new();
    if gap_lo > gap_hi {
        return Ok(delta);
    }
    for segment in segments {
        if segment.records == 0 || segment.last_sequence < segment.retained_from {
            continue;
        }
        let Some(segment_end) = segment.position_of(segment.last_sequence) else {
            continue;
        };
        let lo = gap_lo.max(segment.first_position);
        let hi = gap_hi.min(segment_end);
        if lo > hi {
            continue;
        }
        let local_from = segment.retained_from + (lo - segment.first_position);
        let local_to = segment.retained_from + (hi - segment.first_position);
        let mut from = local_from;
        while from <= local_to {
            let remaining = local_to - from + 1;
            let page_limit = u32::try_from(remaining)
                .unwrap_or(u32::MAX)
                .min(DELTA_PAGE_ROWS);
            let rows =
                store.read_visible_events(session_id, &segment.branch_id, from, page_limit)?;
            let Some(last_local) = rows.last().map(|row| row.sequence) else {
                break;
            };
            for mut row in rows {
                if row.sequence > local_to {
                    break;
                }
                if let Some(position) = segment.position_of(row.sequence) {
                    row.sequence = position;
                    delta.push(row);
                }
            }
            if last_local < from {
                break;
            }
            from = last_local.saturating_add(1);
        }
    }
    delta.sort_by_key(|event| event.sequence);
    Ok(delta)
}

fn fold_blocks_into(blocks: &mut pet_context::LiveBlocks, events: &[EventEnvelope]) {
    for event in events {
        if let Some(block) = pet_context::LiveContextBlock::from_event(event) {
            blocks.upsert(block);
        }
    }
}

fn segment_signature(segments: &[LineageSegment]) -> Vec<(String, Option<u64>, u64)> {
    segments
        .iter()
        .map(|segment| {
            (
                segment.branch_id.clone(),
                segment.inherited_through,
                segment.retained_from,
            )
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::event::Category;
    use pet_store::{BranchForkRequest, NewEvent, RetentionPolicy, StoreOptions};
    use serde_json::json;

    fn test_store(label: &str, policy: RetentionPolicy) -> (Store, Identity) {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-live-records-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let store = Store::open(
            StoreOptions::new(&root, "profile:t", "instance:t", 1).with_retention(policy),
        )
        .expect("store opens");
        let identity = Identity::new(
            "profile:t",
            "instance:t",
            1,
            "backend:t",
            &format!("session:{label}"),
            "branch:main",
        );
        (store, identity)
    }

    fn branch_row(event_id: &str, request_id: &str, identity: &Identity) -> NewEvent {
        NewEvent::new(
            event_id,
            Category::Branch,
            identity,
            json!({"kind": "async_consumed", "requestId": request_id, "receipt": format!("receipt:{request_id}")}),
        )
    }

    fn aged_branch_row(event_id: &str, request_id: &str, identity: &Identity) -> NewEvent {
        let mut event = branch_row(event_id, request_id, identity);
        event.recorded_at = pet_kernel::time::format_rfc3339_millis(
            pet_kernel::time::now_epoch_millis().saturating_sub(30u128 * 86_400 * 1000),
        );
        event
    }

    fn live_row(event_id: &str, key: &str, value: &str, identity: &Identity) -> NewEvent {
        NewEvent::new(
            event_id,
            Category::LiveContextBlock,
            identity,
            json!({"key": key, "value": value, "revision": 1, "retired": false}),
        )
    }

    fn user_intent_row(event_id: &str, submission: &str, identity: &Identity) -> NewEvent {
        NewEvent::new(
            event_id,
            Category::UserIntent,
            identity,
            json!({
                "submissionId": submission,
                "acceptanceReceiptRef": format!("receipt:{submission}"),
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
                "canonicalizationVersion": "g1-cjson-v1",
            }),
        )
    }

    fn publish(store: &Store, identity: &Identity) {
        let through = store
            .durable_high_watermark(&identity.session_id, &identity.branch_id)
            .expect("watermark");
        store
            .publish_through(&identity.session_id, &identity.branch_id, through)
            .expect("publish");
    }

    fn fork_child(
        store: &Store,
        session: &str,
        parent_turn: &Identity,
        anchor_id: &str,
        child_branch: &str,
    ) -> Identity {
        store
            .record_branch_fork(BranchForkRequest::recall(
                parent_turn,
                "event:fork-child",
                child_branch,
                "turn:parent",
                anchor_id,
            ))
            .expect("fork child");
        Identity::new(
            "profile:t",
            "instance:t",
            1,
            "backend:t",
            session,
            child_branch,
        )
        .with_turn("turn:child")
    }

    /// Real cap-prune deletes the head rows (including `custom.old`), moving `retained_from`.
    /// Upserting deltas alone would keep the old cached winner; the segment signature check
    /// forces one full rebuild that drops it, then returns to incremental.
    #[test]
    fn retention_floor_change_rebuilds_once_then_resumes_incremental() {
        let (store, identity) = test_store(
            "retention-floor",
            RetentionPolicy::from_limits(4_300, 86_400_000).with_rows_per_pass(10_000),
        );
        let mut rows = vec![live_row(
            "event:old-live",
            "custom.old",
            "old value",
            &identity,
        )];
        for index in 0..4_499usize {
            rows.push(branch_row(
                &format!("event:cap-filler-{index}"),
                &format!("request:cap-filler-{index}"),
                &identity,
            ));
        }
        store.append_events(rows).expect("append");
        publish(&store, &identity);

        let window_history = store
            .canonical_history(&identity.session_id, &identity.branch_id, 4_000)
            .expect("window");
        let mut cache = LiveRecordCache::default();
        let first = cache
            .synchronize(
                &store,
                &identity,
                &window_history.events,
                &window_history.segments,
            )
            .expect("first sync");
        assert_eq!(
            first.recorded.get("custom.old").map(|b| b.value.as_str()),
            Some("old value")
        );
        assert_eq!(
            first.lineage.len(),
            4_500,
            "first sync returns full lineage"
        );

        store.prune().expect("real cap prune");
        let pruned_window = store
            .canonical_history(&identity.session_id, &identity.branch_id, 4_000)
            .expect("window after prune");
        assert!(
            pruned_window.segments[0].retained_from > 1,
            "real floor moved"
        );
        let rebuilt = cache
            .synchronize(
                &store,
                &identity,
                &pruned_window.events,
                &pruned_window.segments,
            )
            .expect("rebuild on moved floor");
        assert_eq!(
            rebuilt.lineage.len(),
            store
                .canonical_history(&identity.session_id, &identity.branch_id, 0)
                .expect("full")
                .events
                .len(),
            "moved segment signature triggers one full-lineage refresh"
        );
        assert_eq!(
            rebuilt.recorded,
            pet_context::LiveBlocks::from_events(&rebuilt.lineage)
        );
        assert_eq!(
            rebuilt.recorded.get("custom.old"),
            None,
            "pruned winner is dropped by the rebuild, not kept by stale upsert"
        );

        store.reset_read_counts();
        let quiet = cache
            .synchronize(
                &store,
                &identity,
                &pruned_window.events,
                &pruned_window.segments,
            )
            .expect("quiet sync");
        assert!(
            quiet.lineage.is_empty(),
            "back to incremental after refresh"
        );
        assert_eq!(store.read_counts().event_rows, 0);
    }

    /// A real >1024-row uncovered gap on a forked child reads through the paging loop in
    /// multiple pages, returns exactly the canonical gap events (canonical positions, no
    /// lost or duplicated page edges), and folds records that landed outside the window.
    #[test]
    fn gap_over_1024_rows_pages_exactly_on_forked_branch() {
        let (store, root_parent) = test_store(
            "gap-pages",
            RetentionPolicy::from_limits(10_000_000, 86_400_000),
        );
        let session = root_parent.session_id.clone();
        let parent = Identity::new(
            "profile:t",
            "instance:t",
            1,
            "backend:t",
            &session,
            "branch:parent",
        )
        .with_turn("turn:parent");
        let mut parent_rows = vec![live_row(
            "event:pg-parent-block",
            "custom.parent.live",
            "parent live",
            &parent,
        )];
        for index in 0..4_050usize {
            parent_rows.push(branch_row(
                &format!("event:pg-p-noise-{index}"),
                &format!("request:pg-p-noise-{index}"),
                &parent,
            ));
        }
        parent_rows.push(user_intent_row(
            "event:pg-anchor",
            "submission:pg-anchor",
            &parent,
        ));
        store.append_events(parent_rows).expect("parent rows");
        publish(&store, &parent);
        let child = fork_child(&store, &session, &parent, "event:pg-anchor", "branch:child");

        let mut child_seed = Vec::new();
        for index in 0..4_050usize {
            child_seed.push(branch_row(
                &format!("event:pg-c-noise-{index}"),
                &format!("request:pg-c-noise-{index}"),
                &child,
            ));
        }
        store.append_events(child_seed).expect("child seed");
        publish(&store, &child);

        let first_window = store
            .canonical_history(&session, &child.branch_id, 4_000)
            .expect("first window");
        assert!(first_window.truncated_before);
        let mut cache = LiveRecordCache::default();
        cache
            .synchronize(&store, &child, &first_window.events, &first_window.segments)
            .expect("init sync");
        let first_end = first_window.events.last().map(|e| e.sequence).unwrap();

        let mut burst = vec![
            live_row("event:pg-gap-block", "custom.pg.gap", "gap block", &child),
            live_row(
                "event:pg-gap-block-front",
                "custom.pg.gap.front",
                "front gap block",
                &child,
            ),
        ];
        for index in 0..5_600usize {
            if index == 1_000 {
                burst.push(live_row(
                    "event:pg-gap-block-mid",
                    "custom.pg.gap.mid",
                    "gap middle block",
                    &child,
                ));
            }
            burst.push(branch_row(
                &format!("event:pg-burst-noise-{index}"),
                &format!("request:pg-burst-noise-{index}"),
                &child,
            ));
        }
        store.append_events(burst).expect("burst");
        publish(&store, &child);

        let full = store
            .canonical_history(&session, &child.branch_id, 0)
            .expect("full");
        assert_eq!(full.segments.len(), 2, "parent and child segments");
        let second_window = store
            .canonical_history(&session, &child.branch_id, 4_000)
            .expect("second window");
        let window_first = second_window.events.first().map(|e| e.sequence).unwrap();
        let expected_gap: Vec<EventEnvelope> = full
            .events
            .iter()
            .filter(|event| event.sequence > first_end && event.sequence < window_first)
            .cloned()
            .collect();
        assert!(
            expected_gap.len() > 1_024,
            "fixture gap has more than one 1024-row page: {}",
            expected_gap.len()
        );

        store.reset_read_counts();
        let sync = cache
            .synchronize(
                &store,
                &child,
                &second_window.events,
                &second_window.segments,
            )
            .expect("gap sync");
        let counts = store.read_counts();
        assert_eq!(
            counts.event_rows as usize,
            expected_gap.len(),
            "paging decodes exactly the gap rows, neither full lineage nor extra page rows"
        );
        assert!(counts.event_rows > 1_024 && counts.full_log_rows == 0);
        assert_eq!(
            sync.lineage, expected_gap,
            "returned delta lineage equals canonical gap slice across pages"
        );
        assert_eq!(
            sync.recorded,
            pet_context::LiveBlocks::from_events(&full.events),
            "folded live records equal full-lineage fold"
        );
        assert_eq!(
            sync.recorded.get("custom.pg.gap").map(|b| b.value.as_str()),
            Some("gap block")
        );
        assert_eq!(
            sync.recorded
                .get("custom.pg.gap.mid")
                .map(|b| b.value.as_str()),
            Some("gap middle block")
        );

        store.reset_read_counts();
        let quiet = cache
            .synchronize(
                &store,
                &child,
                &second_window.events,
                &second_window.segments,
            )
            .expect("quiet sync");
        assert!(quiet.lineage.is_empty());
        assert_eq!(store.read_counts().event_rows, 0);
    }

    /// Multi-segment gap interval straddling the seam between a holey parent segment and a
    /// forked child segment (where canonical position != branch-local sequence), crossing
    /// positions above the parent's count-based `last_position()`.
    #[test]
    fn cross_segment_gap_straddles_holey_parent_and_forked_child() {
        let (store, parent) = test_store(
            "cross-seg-gap",
            RetentionPolicy::from_limits(10_000_000, 3_600).with_rows_per_pass(50_000),
        );
        let session = parent.session_id.clone();
        let parent = parent.with_turn("turn:parent");
        let mut rows = Vec::new();
        for index in 0..4_200usize {
            rows.push(aged_branch_row(
                &format!("event:cs-aged-{index}"),
                &format!("request:cs-aged-{index}"),
                &parent,
            ));
            rows.push(branch_row(
                &format!("event:cs-fresh-{index}"),
                &format!("request:cs-fresh-{index}"),
                &parent,
            ));
        }
        rows.push(branch_row(
            "event:cs-fresh-tail",
            "request:cs-fresh-tail",
            &parent,
        ));
        rows.push(user_intent_row(
            "event:cs-anchor",
            "submission:cs-anchor",
            &parent,
        ));
        store.append_events(rows).expect("parent rows");
        publish(&store, &parent);
        store.prune().expect("real age prune for parent holes");

        let child = fork_child(&store, &session, &parent, "event:cs-anchor", "branch:child");
        let mut child_rows = Vec::new();
        for index in 0..4_200usize {
            child_rows.push(branch_row(
                &format!("event:cs-child-{index}"),
                &format!("request:cs-child-{index}"),
                &child,
            ));
        }
        store.append_events(child_rows).expect("child rows");
        publish(&store, &child);

        let history = store
            .canonical_history(&session, &child.branch_id, 4_000)
            .expect("child window");
        assert_eq!(history.segments.len(), 2);
        let parent_seg = &history.segments[0];
        let child_seg = &history.segments[1];
        assert!(parent_seg.records < parent_seg.last_sequence - parent_seg.retained_from + 1);
        assert!(
            child_seg.first_position > child_seg.retained_from,
            "child shift > 0"
        );

        let gap_lo = parent_seg.last_position().saturating_sub(20);
        let gap_hi = child_seg.first_position + 2_200;
        let full = store
            .canonical_history(&session, &child.branch_id, 0)
            .expect("full");
        let expected: Vec<EventEnvelope> = full
            .events
            .iter()
            .filter(|event| event.sequence >= gap_lo && event.sequence <= gap_hi)
            .cloned()
            .collect();
        assert!(expected.len() > 1_024);
        assert!(expected
            .iter()
            .any(|event| event.identity.branch_id == parent.branch_id));
        assert!(expected
            .iter()
            .any(|event| event.identity.branch_id == child.branch_id));

        let got = read_gap_events(&store, &session, gap_lo, gap_hi, &history.segments)
            .expect("cross-segment gap read");
        assert_eq!(
            got, expected,
            "cross-segment interval matches full-lineage slice"
        );
    }
}
