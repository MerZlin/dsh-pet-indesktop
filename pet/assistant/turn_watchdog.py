"""Product-side wall-clock guard for a Harness turn's terminal wait.

The product does **not** judge model progress from event silence. A model can think
for minutes, a tool can run for hours, and Harness buffers reasoning/durable events
until they are ready — none of that is a stalled turn. Harness owns its own
stream-idle, loop progress/fingerprint and budget stops. In particular,
`DEFAULT_CHILD_TOOL_IDLE_SECONDS` in `crates/pet-harness/src/tasks/model.rs`
bounds one child tool's inactivity; it must not become a turn silence limit.

Two things belong to the product side:

* an explicit wall-clock limit, only when a caller/deployment passes
  `terminal_timeout` (there is no default wall limit and no idle timeout);
* connection/transport loss: `HarnessClient.next_event()` raises the client's
  failure as soon as the reader fails, the connection closes, or the IPC
  heartbeat stops answering, so `HarnessTurn._pump` faults promptly instead of
  blocking forever.

An approval/question TTL is a Harness business rule (unanswered approval denies,
unanswered question takes its default); it is not a model-request timeout and is
not mirrored here.
"""
WALL_CLOCK_REASON = "explicit turn wall-clock limit reached"


class TurnWatchdog:
    """Explicit wall-clock bound for waiting on one Harness turn.

    `wall_limit=None` means no wall-clock limit at all. Any explicit value (including
    `0`) is honored verbatim — there is no hidden upper or lower catch-all cap.
    """

    def __init__(self, clock, wall_limit=None):
        self._clock = clock
        self._wall_deadline = (
            None if wall_limit is None else clock() + float(wall_limit)
        )

    def remaining(self):
        """Return `(seconds_left, reason)`; `seconds_left` is `None` without a limit."""
        if self._wall_deadline is None:
            return None, ""
        return self._wall_deadline - self._clock(), WALL_CLOCK_REASON
