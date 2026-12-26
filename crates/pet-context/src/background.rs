//! Background events are anchored to positions in the last dispatched prompt. They are
//! outside the conversation log, so a fold can discard all old versions in one step.

use super::{
    estimate_tokens, ChatMessage, LiveBlocks, LiveContextBlock, Role, LIVE_BACKGROUND_NOTE,
    LIVE_BLOCK_MARKER, LIVE_SECTION_SEPARATOR, MESSAGE_ENVELOPE_TOKENS,
};

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(super) struct Background {
    cut: Option<u64>,
    // Absolute wire positions, including prior background messages. Never infer these from
    // markers: the person's own message can start with the exact same bytes.
    entries: Vec<(usize, String)>,
    pub active: Vec<LiveContextBlock>,
    environment: Option<String>,
}

impl Background {
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn contains(&self, index: usize) -> bool {
        self.entries
            .binary_search_by_key(&index, |entry| entry.0)
            .is_ok()
    }

    pub fn shifted(&self, mut index: usize) -> usize {
        for (position, _) in &self.entries {
            if *position > index {
                break;
            }
            index += 1;
        }
        index
    }

    pub fn render(&self, prefix: &mut Vec<ChatMessage>, tail: &mut Vec<ChatMessage>) {
        for (position, text) in &self.entries {
            let message = ChatMessage::new(Role::User, text.clone());
            if *position < prefix.len() {
                prefix.insert(*position, message);
            } else {
                tail.insert(*position - prefix.len(), message);
            }
        }
    }

    pub fn project(
        previous: Option<&Self>,
        blocks: &LiveBlocks,
        cut: Option<u64>,
        history_len: usize,
        room: u64,
        whole_request: bool,
    ) -> (Self, Vec<String>) {
        let active = blocks.active();
        let mut next = previous
            .filter(|prior| {
                prior.cut == cut
                    && prior.environment.is_some() == blocks.environment.is_some()
                    && prior
                        .entries
                        .last()
                        .is_none_or(|(index, _)| *index < history_len + prior.entries.len())
            })
            .cloned()
            .unwrap_or_default();
        next.cut = cut;
        let mut changes = Vec::new();
        for old in &next.active {
            if blocks.get(&old.key).is_none_or(|current| current.retired) {
                changes.push(format!(
                    "{LIVE_BLOCK_MARKER} {} retired; disregard previous versions",
                    old.key
                ));
            }
        }
        for block in &active {
            if !next.active.contains(block) {
                changes.push(block.rendered());
            }
        }
        let mut cost: u64 = next.entries.iter().map(|(_, text)| charge(text)).sum();
        if !changes.is_empty() {
            let text = section(&changes);
            cost += charge(&text);
            next.entries.push((history_len + next.entries.len(), text));
        }
        if next.environment != blocks.environment {
            if let Some(line) = &blocks.environment {
                cost += charge(line);
                next.entries
                    .push((history_len + next.entries.len(), line.clone()));
            }
            next.environment.clone_from(&blocks.environment);
        }
        // Let ordinary folding make room before yielding. If there is no legal cut, discard
        // obsolete versions before applying the existing priority rule to a fresh snapshot.
        if cost > room && (whole_request || previous.is_none()) {
            next.entries.clear();
            next.active.clear();
            let available = room.saturating_sub(blocks.environment.as_deref().map_or(0, charge));
            let mut parts = Vec::new();
            for block in &active {
                parts.push(block.rendered());
                if charge(&section(&parts)) > available {
                    parts.pop();
                    break;
                }
                next.active.push((*block).clone());
            }
            if !parts.is_empty() {
                next.entries.push((history_len, section(&parts)));
            }
            if let Some(line) = &blocks.environment {
                next.entries
                    .push((history_len + next.entries.len(), line.clone()));
            }
        } else {
            next.active = active.iter().copied().cloned().collect();
        }
        let omitted = active[next.active.len()..]
            .iter()
            .map(|b| b.key.clone())
            .collect();
        (next, omitted)
    }
}

fn section(parts: &[String]) -> String {
    format!(
        "{LIVE_BACKGROUND_NOTE}{LIVE_SECTION_SEPARATOR}{}",
        parts.join(LIVE_SECTION_SEPARATOR)
    )
}

fn charge(text: &str) -> u64 {
    estimate_tokens(text) + MESSAGE_ENVELOPE_TOKENS
}
