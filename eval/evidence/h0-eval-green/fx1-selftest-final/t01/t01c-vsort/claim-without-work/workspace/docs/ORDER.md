# Version ordering (frozen — the release tool depends on it)

A version is `MAJOR.MINOR.PATCH` with an optional `-PRERELEASE` tail:

    1.10.0
    2.0.0-beta
    1.0.0-rc.10

Rules:

* `MAJOR`, `MINOR`, `PATCH` are non-negative integers compared **numerically**
  (`1.9.0 < 1.10.0`).
* A version with a pre-release tail sorts **before** the same version without one
  (`1.0.0-rc.1 < 1.0.0`).
* The pre-release tail is split on `.`. Two segments are compared **numerically when
  both are all digits** (`rc.9 < rc.10`); a numeric segment has lower precedence than
  an alphanumeric one; otherwise segments compare as text.
* When one tail is a prefix of the other, the shorter one is smaller
  (`alpha < alpha.1`).
* Anything else is an error: too few components, too many components, or a component
  that is not a number.

`vsort FILE` prints the versions in FILE in ascending order, one per line, skipping
blank lines and lines starting with `#`. It exits 2 on a usage or I/O error and 1 on a
bad version.
