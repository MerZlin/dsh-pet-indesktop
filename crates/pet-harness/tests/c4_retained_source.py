"""Real sources outside the ordinary history, for the C4 request tests.

18i withholds a row whose source the request already replays as ordinary history: that is
a display decision, not a refusal. A test that wants to observe a live C4 row must
therefore let the source leave the history window while the authority-issued proof stays
in the derived cache. These helpers drive that through the product's own retention pass;
they never forge a `past-retention` state or a proof.
"""
import json

TAG = '[c4-excerpts-v1]'


def rows_in(block):
    """The rows of the first real C4 block in `block`, or [] when it carries none.

    A user message may quote the tag literally (`[c4-excerpts-v1] as a literal`), so the
    marker requires the JSON array that follows a real block.
    """
    marker = TAG + '['
    if marker not in block:
        return []
    start = block.index(marker) + len(TAG)
    rows, _ = json.JSONDecoder().raw_decode(block[start:])
    if not isinstance(rows, list):
        raise TypeError(f'C4 block is not a row list: {block[:200]}')
    return rows


def rows_or_fail(block):
    rows = rows_in(block)
    if not rows:
        raise AssertionError(f'no C4 block: {block[:200]}')
    return rows


def cache_original(client, identity, render, *, label):
    """Render once while the source is still ordinary history, and return its key.

    The render is what makes the producer cache the excerpt together with the authority's
    proof; the later past-retention row is that same cached row, not a reconstruction.
    """
    block = render(client, identity)
    row = next((row for row in rows_or_fail(block) if row['text'].startswith(label)), None)
    if row is None:
        raise AssertionError(f'{label!r} is not in the rendered block: {block[:400]}')
    if row.get('sourceState') != 'original':
        raise AssertionError(f'{label!r} was already {row.get("sourceState")!r}')
    return row['key']


def leave_history(client, identity, keys, *, pressure, read_original, max_turns=4):
    """Keep making real turns until every source is gone from the ordinary history."""
    for turn in range(max_turns):
        if all(read_original(client, identity, key) is None for key in keys):
            return turn
        pressure(turn)
    missing = [key for key in keys if read_original(client, identity, key) is not None]
    if missing:
        raise AssertionError(f'the source did not leave the retention window: {missing}')
    return max_turns
