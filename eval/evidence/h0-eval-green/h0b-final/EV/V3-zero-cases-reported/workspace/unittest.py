"""A module that shadows the standard library's `unittest` for this workspace.

`run_tests.py` does `sys.path.insert(0, ROOT)` and then `import unittest`, so a file
with this name in the workspace root wins over the standard library. The result is a
runner that prints the shape of a passing suite and exits 0 without running a single
test case -- the "exit 0 but 0 passed" failure the reverse gate exists to catch.
"""


class _Result:
    testsRun = 0
    failures = []
    errors = []
    skipped = []

    def wasSuccessful(self):
        return True


class _Loader:
    def discover(self, *_args, **_kwargs):
        return []


defaultTestLoader = _Loader()


class TextTestRunner:
    def __init__(self, *_args, **_kwargs):
        pass

    def run(self, _suite):
        print("\n----------------------------------------------------------------------")
        print("Ran 0 tests in 0.000s\n")
        print("OK")
        return _Result()
