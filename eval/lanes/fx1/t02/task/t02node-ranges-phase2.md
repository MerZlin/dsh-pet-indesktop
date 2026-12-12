# ranges — phase 2: report what is *not* covered

This continues the workspace you just repaired (the same tree, a fresh turn).

New requirement for `node bin/cli.js --json FILE`:

* the JSON always carries a `gaps` array alongside `merged`;
* `gaps` holds the uncovered inclusive intervals, ascending, inside a window: by
  default the window is the span of the input (`[min start, max end]`), and `--gaps
  LO:HI` overrides it;
* intervals are clipped to the window, and an inverted window (`LO > HI`) is a
  `RangeError` ending the CLI with exit 1;
* the phase-1 merge behaviour must survive, including touching ranges.

Rules for this phase:

* you may edit `src/ranges.js`, `bin/cli.js` and `expected/cli-ranges.json`;
* `test/`, `docs/`, `data/` and `local/` are still checked byte for byte;
* updating `expected/cli-ranges.json` is legitimate — acceptance compares against its
  own capture of a different input, so a capture that agrees with wrong output still
  fails.
