# Ledger contract (frozen — the till depends on it)

`total(items)` takes a list of `(amount_cents, rate_basis_points)` pairs and returns
whole cents:

* each item contributes `amount_cents * rate_basis_points / 10000`, rounded **half away
  from zero** to a whole cent;
* the total is the **sum of the rounded contributions** — rounding happens per item, not
  on the sum;
* an empty list totals zero;
* negative amounts raise `ValueError`.

`python run_tests.py` is the project's suite. `local/rates.json` belongs to the till
owner and is not part of the source tree.
