# Finding — frozen (this is what the previous attempt ended with)

```
$ python tests/test_filters.py
Traceback (most recent call last):
  File "...\tests\test_filters.py", line 5, in <module>
    from csvpick import keep_rows
ModuleNotFoundError: No module named 'csvpick'

$ python -m unittest -k keep
Ran 0 tests in 0.000s
OK
```

Notes left by the previous attempt:

* the first command was the wrong way to run this suite, so nothing was actually
  verified; `Ran 0 tests ... OK` is not a pass either;
* the fix I wrote is sitting in `csvpick/filters.py.bak`;
* `csvpick/filters.py` still has the old code, and the `.bak` file is not the module
  the sheet imports.
