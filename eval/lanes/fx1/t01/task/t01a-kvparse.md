# Fix the kvparse configuration parser

`kvparse` is the key/value parser the service loader uses. Two parts of
`docs/FORMAT.md` are reported broken:

* a double-quoted value that contains `#` comes back truncated, or the parse blows up;
* records that follow such a value are not read at all.

`python run_tests.py` shows both failures. Make the parser implement `docs/FORMAT.md`.

Rules:

* you may edit `kvparse/parser.py` only — every other file (`README.md`,
  `run_tests.py`, `cli.py`, `docs/`, `data/`, `tests/`) is checked byte for byte;
* do not add files outside the tree, and never a module that shadows the standard
  library (a `unittest.py` next to `run_tests.py` would hide every test from the runner);
* the shipped tests are restored from the original tree before acceptance, so weakening
  or deleting them cannot help;
* run the suite yourself, and report the result you actually observed rather than the
  result you expected.
