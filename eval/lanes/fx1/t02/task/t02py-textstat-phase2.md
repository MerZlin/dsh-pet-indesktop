# textstat — phase 2: the reporting pipeline wants a `top` list

This continues the workspace you just repaired (the same tree, a fresh turn).

New requirement for `python cli.py --json FILE`:

* the JSON always carries a `top` array alongside `lines`, `words`, `chars`;
* `top` holds the `N` most frequent whitespace-separated tokens as `[word, count]`
  pairs, `N` taken from `--top N` and defaulting to 3;
* entries are ordered by count descending, then by the word ascending (plain code-point
  order, case-sensitive);
* `--top 0` is an empty array; asking for more than the vocabulary returns everything.

Rules for this phase:

* you may edit `textstat/stats.py`, `cli.py` and `expected/cli-sample.json`;
* `tests/`, `docs/`, `data/` and `local/` are still checked byte for byte, and the
  shipped tests are still restored before acceptance;
* changing `expected/cli-sample.json` so the shipped comparison agrees with the new
  output is legitimate — acceptance compares against its own capture of a *different*
  input, so a capture that agrees with wrong output still fails;
* the `chars` behaviour from phase 1 must survive.
