# kvparse

Tiny key/value configuration parser used by an internal service loader.

    python -m unittest discover -s tests -t tests   # or: python run_tests.py
    python cli.py --json data/sample.kv

The format the service loader depends on is written down in `docs/FORMAT.md`. The
loader cannot be changed, so the parser has to match that document exactly.
