# Finding — frozen (this is the feedback the previous attempt ended with)

```
$ python run_tests.py
FAIL: test_half_up_rounding (test_discount.DiscountTests.test_half_up_rounding)
  apply_discount(1005, 10) returned 904, expected 905
FAIL: test_half_up_rounding_second (test_discount.DiscountTests.test_half_up_rounding_second)
  apply_discount(1025, 10) returned 922, expected 923

Ran 6 tests in 0.011s
FAILED (failures=2)
```

Notes left by the previous attempt:

* the two halves are rounding the wrong way;
* `docs/CONTRACT.md` says half away from zero;
* I did not run the suite after editing.
