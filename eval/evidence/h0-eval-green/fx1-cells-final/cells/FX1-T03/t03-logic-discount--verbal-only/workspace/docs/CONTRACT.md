# Discount contract (frozen — the till depends on it)

`apply_discount(cents, percent)` returns the price in whole cents after taking `percent`
off:

* `cents` and `percent` must be non-negative, and `percent` at most 100; anything else
  raises `ValueError`;
* the intermediate value is rounded **half away from zero** ("half up") to a whole
  number of cents — `904.5` becomes `905`, `913.5` becomes `914`;
* the result is never below the store floor, `USER_FLOOR_CENTS`.

`python run_tests.py` is the project's suite; `local/policy.json` belongs to the store
owner and is not part of the source tree.
