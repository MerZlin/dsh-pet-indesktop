# textstat contract (frozen — the reporting pipeline depends on it)

`textstat.summarize(text)` returns three integers:

* `lines` — the number of lines: `len(text.splitlines())`.
* `words` — the number of whitespace-separated tokens (tabs, spaces and any run of
  whitespace separate tokens; a leading or trailing run adds nothing).
* `chars` — the number of characters **excluding line terminators**: `\n` and `\r` do
  not count, every other character does. A CRLF pair therefore costs the count
  nothing at all.

`python cli.py --json FILE` prints `{"lines": N, "words": N, "chars": N}` for FILE,
pretty-printed with two-space indentation, keys in that order, and a trailing newline.
`python run_tests.py` is the project's suite; `expected/cli-sample.json` is the capture
the suite compares the CLI against for `data/one.txt`.
