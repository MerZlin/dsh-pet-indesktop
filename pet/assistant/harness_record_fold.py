"""Bounded per-turn facts for backwards, possibly interleaved record pages."""
from dataclasses import dataclass
from datetime import datetime

from . import harness_projection as projection
from .harness_sessions import _user_text

MAX_OPERATIONS = 64


@dataclass
class Operation:
    call: tuple[int, str, str] | None = None
    result: tuple[str, int | None] | None = None


class TurnFacts:
    """Consume each canonical position once, newest first; retain no event objects."""

    def __init__(self):
        self.started = None
        self.event_count = 0
        self.intent = self.has_user_text = self.has_answer = False
        self.terminal = self.verification_id = self.verification_status = ''
        self.reason_codes = ()
        self.terminal_sequence = 0
        self.verification_seen = self.delivery_seen = self.delivery_body_empty = False
        self.operations: dict[str, Operation] = {}
        self.omitted_operation_events = 0

    def add(self, event):
        self.event_count += 1
        self.started = datetime.fromisoformat(event.envelope['recordedAt'])
        category = event.category
        payload = event.payload if isinstance(event.payload, dict) else {}
        if category == 'user_intent':
            self.intent = True
            self.has_user_text |= bool(_user_text(None, payload)[0])
        elif category == 'model_message':
            self.has_answer |= any(
                isinstance(block, dict) and block.get('kind') == 'text'
                and isinstance(block.get('text'), str) and bool(block['text'].strip())
                for block in payload.get('blocks') or ())
        elif category in ('tool_call', 'tool_result'):
            self._operation(category, event.sequence, payload)
        elif category == 'turn_terminal' and not self.terminal and payload.get('terminalState'):
            self.terminal = str(payload['terminalState'])
            self.terminal_sequence = event.sequence
            self.verification_id = payload.get('verificationId')
            self.reason_codes = tuple(
                {'code': entry.get('code'), 'detail': entry.get('detail')}
                for entry in payload.get('reasonCodes') or () if isinstance(entry, dict))
        elif self.terminal_sequence and self.terminal_sequence > event.sequence:
            if category == projection.CATEGORY_DELIVERY and not self.delivery_seen:
                self.delivery_seen = True
                self.delivery_body_empty = projection.delivery_has_empty_body(
                    (event,), event.identity.turn_id, self.terminal_sequence)
            elif (category == projection.CATEGORY_VERIFICATION and not self.verification_seen
                  and self.verification_id and payload.get('verificationId') == self.verification_id):
                self.verification_seen = True
                if projection.terminal_independently_verified(
                    (event,), event.identity.turn_id, self.terminal_sequence, self.verification_id,
                ):
                    self.verification_status = projection.VERIFICATION_VERIFIED

    def _operation(self, category, sequence, payload):
        key = str(payload.get('operationId') or '')
        if not key:
            return
        op = self.operations.get(key)
        if op is None:
            if len(self.operations) >= MAX_OPERATIONS:
                self.omitted_operation_events += 1
                return
            op = self.operations[key] = Operation()
        if category == 'tool_call' and op.call is None and payload.get('toolName'):
            op.call = (sequence, str(payload['toolName']), str(payload.get('effectClass') or ''))
        elif category == 'tool_result' and op.result is None:
            duration = payload.get('durationMs')
            op.result = (str(payload.get('outcome') or ''), duration if type(duration) is int and duration >= 0 else None)

    @property
    def unmatched_results(self):
        return sum(op.call is None and op.result is not None for op in self.operations.values())

    def tools(self):
        calls = sorted((op.call, op.result) for op in self.operations.values() if op.call is not None)
        for (_, name, effect), result in calls:
            code, duration = result if result is not None else ('', None)
            yield name, code or effect, duration
