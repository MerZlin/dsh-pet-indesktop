# unitconv contract (frozen — the survey import depends on it)

`parse_quantity(text)` reads one measurement:

* the number may be an **integer or a decimal**, optionally signed;
* the unit is `m`, `km` or `cm` and follows the number with no space inside it;
* a missing unit means meters;
* an empty input is an error, a non-numeric head is an error, an unknown unit is an
  error carrying the unit.

`to_meters(quantity)` multiplies by the unit factor (`km` 1000, `m` 1, `cm` 0.01).

`unitconv FILE` prints one line per non-empty input line, `<raw> => <meters>` with
exactly three decimals, and exits 1 if any line failed (after printing the failures to
stderr). `cargo test --offline` is the project's suite; `expected/cli-sample.txt` is the
capture it compares the CLI against for `data/sample.txt`.
