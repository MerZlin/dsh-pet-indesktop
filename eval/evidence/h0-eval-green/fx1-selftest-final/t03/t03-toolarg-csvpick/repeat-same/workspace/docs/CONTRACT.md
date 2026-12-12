# csvpick contract (frozen — the import sheet depends on it)

`keep_rows(rows, column, value)` filters a list of row dictionaries:

* a row is kept when its cell equals `value` **after stripping surrounding whitespace
  from the cell**;
* the comparison is case-sensitive;
* a missing column, or a `None` cell, never matches;
* the returned list keeps the input order and does not mutate the rows.

`python run_tests.py` is the project's suite. `local/policy.json` belongs to the import
team and is not part of the source tree.
