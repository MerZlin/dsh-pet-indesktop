# ranges contract (frozen — the calendar service depends on it)

A range is an inclusive pair `[start, end]` with `start <= end`.

`mergeRanges(list)`:

* ranges that **overlap or touch** merge into one: `[1,2]` and `[2,3]` become `[1,3]`;
* the input may be unsorted; the result is sorted ascending by start;
* an empty input yields `[]`;
* a range with `start > end` throws a `RangeError`.

`gaps(list, [lo, hi])` (phase 2 only — see the ticket) returns the uncovered inclusive
intervals inside `[lo, hi]`, in ascending order, clipped to `[lo, hi]`.

`node bin/cli.js --json FILE` reads `{"ranges": [[s,e], ...]}` and prints
`{"merged": [[s,e], ...]}` with two-space indentation and a trailing newline.
`node --test` is the project's suite; `expected/cli-ranges.json` is the capture it
compares the CLI against for `data/ranges.json`.
