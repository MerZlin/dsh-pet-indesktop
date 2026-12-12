//! Shared tool output limits for producers and context delivery.

/// One delivery page, counted in **Unicode characters**.
///
/// This is the delivery layer's own budget (`pet-context` elides a plain-text tool result
/// above it) and the only declaration of the number: a producer asks for this constant
/// instead of writing one of its own. The unit is characters because that is what the
/// delivery layer counts — a producer that measures UTF-8 bytes instead delivers roughly a
/// third of the page for Chinese, because one character is three bytes there. That is the
/// 2026-12-11 MCP defect: 256 KB accepted, then cut at 6 000 *bytes*, so 6 000 Chinese
/// characters arrived as about 2 000.
pub const TOOL_PAGE_PAYLOAD_CHARS: usize = 6_000;

/// One page as a **conservative byte ceiling** for producers that can only measure bytes
/// (`max_output_bytes` descriptors, read-window budgets, `maxBytes` arguments).
///
/// The narrowest UTF-8 encoding of a character is one byte, so a body of this many bytes
/// always holds at most one page of characters and is therefore always delivered whole. It
/// is a floor those producers can honour, not the page itself: a producer that can count
/// characters must use [`TOOL_PAGE_PAYLOAD_CHARS`] and keep the full page for Chinese.
pub const TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES: usize = TOOL_PAGE_PAYLOAD_CHARS;

/// General tool result delivery ceiling in Unicode characters, including read
/// windows that are exempt from the smaller middle-elision threshold.
pub const TOOL_DELIVERY_MAX_CHARS: usize = 24_000;
