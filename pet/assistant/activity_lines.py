# -*- coding: utf-8 -*-
"""The `activity` field of an assistant message: one write rule, one read rule.

`ChatMessage.activity` carries **two kinds of line at once** and nothing in the field
itself says which is which:

* thinking-panel progress lines (what `pet.chat.activity_view.ThinkingPanel.record`
  hands out), and
* step-broadcast lines (the lines the bubble shows in its own step strip).

:func:`records` is the only write side — it flattens both into the persisted list.
:func:`split` is the only read side — it puts every persisted line back on the surface
it came from, using `cards.line_is_step` as the classifier. That predicate is already
the single judge of "is this a step line" for the live bubble, so a line that looks
like a step on screen also reads back as a step after a restart. Neither direction
invents, drops, or reorders a line.

Two rules this module exists to keep:

1. **No line is lost.** An unrecognised line is not junk to drop: it goes back to the
   thinking panel, the one surface that can still show it. Dropping it would erase a
   whole turn's evidence on restart, which the user cannot notice until it matters.
2. **No second classifier.** A local copy of the predicate here would drift from the
   one the bubble uses; a drifted copy shows up as "the step strip is empty after
   restarting" long after the change that caused it.

Duck-typed on purpose: the callers are widgets, this module imports no Qt, so both
directions can be exercised without a `QApplication`.
"""

from __future__ import annotations

from . import cards


def records(bubble) -> tuple[str, list]:
    """A bubble's visible evidence → the two fields that get persisted.

    `bubble.thinking.record` is the thinking-panel record; `bubble.steps_text()` is the
    step strip's lines. Success, failure and stop all go through here, so the persisted
    evidence has exactly one shape regardless of how the turn ended.
    """
    thinking = getattr(bubble, "thinking", None)
    record = getattr(thinking, "record", None) if thinking is not None else None
    reasoning, activity = record if record is not None else ("", [])
    steps = bubble.steps_text() if bubble.steps_text is not None else ""
    return reasoning, list(activity) + [line for line in str(steps or "").splitlines()]


def split(activity) -> tuple[list, list]:
    """Persisted `activity` → `(step lines, thinking-panel lines)`.

    Reasoning is **not** in here and never was: the write side (:func:`records`) returns it
    as its own half, and it is stored on `ChatMessage.reasoning` — a separate field from
    `ChatMessage.activity`. A read side must take that field directly. This function used to
    hand back a permanently empty first slot for symmetry with :func:`records`, and the
    restart path restored the thinking panel from that slot: every reopened turn lost the
    thought text that was already on disk.

    Step lines additionally pass through `plan_mode.readable_step`: an older build may
    have persisted a bare reason code before the UI learned to translate it, and a
    restart must still show a human sentence rather than the internal identifier.
    """
    # Function-level import: `plan_mode` is a large module the panel itself loads
    # lazily, and it is only needed when a step line actually has to be translated --
    # not on `import pet.assistant.panel`.
    from . import plan_mode

    steps: list = []
    others: list = []
    for line in activity or ():
        text = str(line or "")
        if cards.line_is_step(text):
            steps.append(plan_mode.readable_step(text))
        elif text.strip():
            others.append(text)
    return steps, others
